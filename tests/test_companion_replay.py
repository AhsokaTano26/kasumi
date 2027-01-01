import asyncio
import time
from types import SimpleNamespace

import httpx
import openai
import pytest
from test_companion import PRIVATE, A, exchange, history
from test_companion_reflection import body, fact, mock, prime
from test_management import server
from test_observer_worker import backend

from kasumi.companion import reflection, store
from kasumi.companion import review_passes as passes
from kasumi.config import ConfigError, load
from kasumi.runtime import pricing


def test_replay_requires_an_explicit_numeric_ledger_boundary(tmp_path):
    settings = {"KASUMI_HOME": str(tmp_path)}
    assert load(env=settings).companion.replay_through == 0
    settings["KASUMI_COMPANION_REPLAY_THROUGH"] = "21"
    assert load(env=settings).companion.replay_through == 21
    for bad in ("yes", "-1", str(2**63)):
        settings["KASUMI_COMPANION_REPLAY_THROUGH"] = bad
        with pytest.raises(ConfigError):
            load(env=settings)


def legacy(j, reply, *, state="reviewed"):
    # Prior releases created reviews but not v2 passes.
    charge = j.db.execute(
        "INSERT INTO memory_spend(bot,stamp,amount) VALUES(?,?,?)", ("123", int(time.time()), 10000)
    ).lastrowid
    j.db.execute(
        "INSERT INTO memory_extra VALUES(?,?,?,?)", (charge, "123", "companion", str(charge))
    )
    j.db.execute("INSERT INTO companion_reviews VALUES(?,?,?)", (reply, charge, state))
    return charge


def candidates(j, scope="g:g1"):
    return reflection.batch(j.db, j.cfg, scope, int(time.time()), passes.REPLAY)


async def test_freezes_legacy_successes_preserves_findings_and_never_enables_private_contact(
    tmp_path,
):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        for _ in range(4):
            exchange(admin, legacy=True)
        exchange(admin, "我明天要参加面试", "我会记得面试的。", PRIVATE, legacy=True)
        j = prime(app, admin)
        ids = [n for (n,) in j.db.execute("SELECT reply FROM companion_turns ORDER BY reply")]
        with j.db:
            legacy(j, ids[0])
            legacy(j, ids[1], state="skipped")
            legacy(j, ids[2], state="reserved")
            limit = legacy(j, ids[4])
            legacy(j, ids[3])
            j.db.execute(
                "INSERT INTO companion_findings VALUES(?,NULL,'interest','旧琴房','最后一拍','none',1)",
                (ids[0],),
            )
        assert not candidates(j)
        j.cfg.companion.replay_through = limit
        entries = candidates(j)
        assert [x.turn.reply for x in entries] == [ids[0]]
        assert not reflection.batch(j.db, j.cfg, "g:g1", int(time.time()))
        assert await reflection.process(j, mock(fact()), "g:g1", entries, passes.REPLAY)
        assert j.db.execute(
            "SELECT excerpt FROM companion_findings WHERE reply=?", (ids[0],)
        ).fetchone() == ("最后一拍",)
        new = fact(kind="commitment", excerpt="我会记得面试的。", topic="面试", next="follow")
        assert await reflection.Worker().step(j, mock(new))
        assert not j.db.execute("SELECT * FROM companion_intents").fetchall()
        assert not j.db.execute("SELECT * FROM companion_followups").fetchall()
        store.install(j.db)
        assert not candidates(j) and not candidates(j, "u:alice")
        assert not await reflection.process(j, mock(fact()), "g:g1", entries, passes.REPLAY)
        assert "旧版复盘 2/2" in reflection.status(j, int(time.time()))
        assert j.db.execute(
            "SELECT count(*) FROM memory_extra WHERE purpose='companion-replay'"
        ).fetchone() == (2,)
        assert not j.db.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.parametrize(
    "case",
    [
        "budget",
        "prior_month",
        "connect",
        "read",
        "scope",
        "cancel",
        "revoke",
        "after",
        "concurrent",
    ],
)
async def test_one_shot_nested_budget_transport_and_authorization(tmp_path, case):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        exchange(admin, legacy=True)
        j = prime(app, admin)
        reply = j.db.execute("SELECT reply FROM companion_turns").fetchone()[0]
        with j.db:
            j.cfg.companion.replay_through = legacy(j, reply)
            if case == "budget":
                j.db.execute("UPDATE memory_spend SET amount=?", (5 * pricing.USD - 1,))
            if case == "prior_month":
                c = j.db.execute(
                    "INSERT INTO memory_spend(bot,stamp,amount) VALUES('123',1,?)",
                    (passes.REPLAY_CAP - 1,),
                ).lastrowid
                j.db.execute(
                    "INSERT INTO memory_extra VALUES(?,'123','companion-replay','old')", (c,)
                )
        entries = candidates(j)
        assert entries
        if case == "scope":
            j.cfg.companion.groups.clear()
        if case == "revoke":
            j.cfg.companion.replay_through = 0
        calls = []

        async def api(req):
            calls.append(req)
            if case == "connect":
                await req.extensions["trace"]("connection.connect_tcp.started", {})
                raise httpx.ConnectTimeout("offline", request=req)
            if case == "read":
                raise httpx.ReadTimeout("offline", request=req)
            raise asyncio.CancelledError()

        async def custom(req):
            calls.append(req)
            if case == "after":
                admin.archive.clear(A)
            await asyncio.sleep(0)
            return body(fact()), {"input_tokens": 100, "output_tokens": 30}

        async def run(model):
            return await reflection.process(j, model, "g:g1", entries, passes.REPLAY)

        if case in ("connect", "read", "cancel"):
            async with backend(api) as model:
                with pytest.raises((openai.APITimeoutError, asyncio.CancelledError)):
                    await run(model)
        else:
            m = SimpleNamespace(observe=custom)
            if case == "concurrent":
                assert sorted(await asyncio.gather(run(m), run(m))) == [False, True]
            else:
                assert await run(m) == (case == "after")
        assert len(calls) == int(case not in ("scope", "revoke", "budget", "prior_month"))
        assert bool(candidates(j)) == (case in ("budget", "prior_month", "connect"))
        if case in ("connect", "read", "cancel"):
            expected = "released" if case == "connect" else "uncertain"
            assert j.db.execute("SELECT state FROM model_reservations").fetchone() == (expected,)
        if case != "concurrent":
            assert not j.db.execute("SELECT * FROM companion_findings").fetchone()
        assert not j.db.execute("PRAGMA foreign_key_check").fetchall()
