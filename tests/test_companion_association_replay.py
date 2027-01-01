"""A third opt-in run is limited to the frozen set and existing shared spend."""

import asyncio
import time
from types import SimpleNamespace

import httpx
import openai
import pytest
from test_companion import A, history
from test_companion_associations import FREE
from test_companion_idea_replay import next_rows, setup
from test_companion_ideas import ASK, LINE, draft, review
from test_companion_reflection import mock
from test_management import server
from test_observer_worker import backend

from kasumi.companion import context, features, reflection, store
from kasumi.companion import review_passes as passes
from kasumi.config import ConfigError, load
from kasumi.runtime import pricing

KEY = "KASUMI_COMPANION_ASSOCIATION_REPLAY_THROUGH"


def test_association_switch_requires_a_prior_charge(tmp_path):
    env = {"KASUMI_HOME": str(tmp_path)}
    assert not load(env=env).companion.association_replay_through
    cfg = load(env=env | {KEY: "2500"})
    assert cfg.companion.association_replay_through == 2500
    for value in ("y", "-1", str(2**63)):
        with pytest.raises(ConfigError):
            load(env=env | {KEY: value})


def eligible(j):
    return reflection.batch(j.db, j.cfg, "g:g1", int(time.time()), passes.ASSOCIATIONS)


async def stage(app, admin, *, saved=False):
    j = await setup(app, admin)
    assert not eligible(j)
    old = review(draft(id=1)) if saved else mock()
    assert await reflection.process(j, old, "g:g1", next_rows(j), passes.IDEAS)
    assert not eligible(j)
    j.cfg.companion.association_replay_through = j.db.execute(
        "SELECT max(charge) FROM companion_passes"
    ).fetchone()[0]
    assert len(eligible(j)) == 1
    return j


@pytest.mark.parametrize("saved", [True, False])
async def test_frozen_set_survives_restart_and_preserves_original_ideas(tmp_path, saved):
    async with server(tmp_path, history=history()) as (send, calls, app, _, admin):
        j = await stage(app, admin, saved=saved)
        assert "联想复盘开" in features(j.cfg)
        now = int(time.time())
        assert "联想复盘 0/1" in reflection.status(j, now)
        earlier = j.db.execute("SELECT * FROM companion_ideas").fetchall()
        rows = eligible(j)
        new = review(draft(id=1, thought=FREE, related_id=0, spark="给旧琴房起个名字"))
        assert await reflection.Worker().step(j, new)
        store.install(j.db)
        assert not await reflection.Worker().step(j, new)
        assert not eligible(j) and not next_rows(j)
        assert not await reflection.process(j, new, "g:g1", rows, passes.ASSOCIATIONS)
        if saved:
            assert j.db.execute("SELECT * FROM companion_ideas").fetchall() == earlier
        expected = LINE if saved else FREE
        assert expected in context.hints(j.db, j.cfg, A, store.END, "旧琴房")
        assert expected not in context.hints(j.db, j.cfg, A, store.END, ASK)
        assert not j.db.execute("SELECT * FROM companion_followups").fetchall()
        assert not j.db.execute("SELECT * FROM companion_intents").fetchall()
        assert not j.db.execute("PRAGMA foreign_key_check").fetchall()
        assert not calls
        receipt = await send("/a memory status")
        assert "旧版复盘 1/1" in receipt and "想法复盘 1/1" in receipt and "联想复盘 1/1" in receipt
        total = j.db.execute(
            "SELECT sum(s.amount) FROM memory_spend s JOIN companion_passes p ON p.charge=s.id"
        ).fetchone()[0]
        assert f"复盘累计 ${total / pricing.USD:.6f} / $0.20" in receipt
        assert (FREE in await send("/a memory companion audit")) == saved


@pytest.mark.parametrize(
    "case",
    [
        "off",
        "older",
        "first",
        "skipped",
        "permission",
        "monthly",
        "lifetime",
        "concurrent",
        "withdraw",
        "connect",
        "read",
    ],
)
async def test_third_pass_permission_budget_and_transport(tmp_path, case):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        j = await stage(app, admin)
        rows = eligible(j)
        opts = j.cfg.companion
        requests = []

        async def observe(options):
            requests.append(1)
            if case == "withdraw":
                admin.archive.clear(A)
            await asyncio.sleep(0)
            return await review(draft(id=1, seed="无关")).observe(options)

        async def execute(model):
            return await reflection.process(j, model, "g:g1", rows, passes.ASSOCIATIONS)

        with j.db:
            if case == "off":
                opts.association_replay_through = 0
            if case == "older":
                opts.association_replay_through -= 1
            if case == "first":
                opts.replay_through = 0
            if case == "skipped":
                j.db.execute(
                    "UPDATE companion_passes SET state='skipped' WHERE mode='companion-ideas'"
                )
            if case == "permission":
                opts.groups.clear()
            if case == "lifetime":
                j.db.execute(
                    "UPDATE memory_spend SET amount=?,stamp=1 WHERE id=?",
                    (passes.REPLAY_CAP - 1, opts.association_replay_through),
                )
            if case == "monthly":
                j.db.execute("UPDATE memory_spend SET amount=?", (5 * pricing.USD,))
        if case in ("off", "older", "first", "skipped", "permission"):
            assert not eligible(j)
        if case in ("connect", "read"):

            async def endpoint(request):
                requests.append(1)
                if case == "connect":
                    await request.extensions["trace"]("connection.connect_tcp.started", {})
                    raise httpx.ConnectError("offline", request=request)
                raise httpx.ReadTimeout("offline", request=request)

            async with backend(endpoint) as model:
                with pytest.raises(openai.APIConnectionError):
                    await execute(model)
            assert bool(eligible(j)) == (case == "connect")
        else:
            model = SimpleNamespace(observe=observe)
            if case == "concurrent":
                assert sorted(await asyncio.gather(execute(model), execute(model))) == [False, True]
            else:
                assert await execute(model) == (case == "withdraw")
        assert len(requests) == int(case in ("concurrent", "withdraw", "connect", "read"))
        assert not j.db.execute("SELECT * FROM companion_ideas").fetchall()
        count = j.db.execute("SELECT count(*) FROM companion_idea_audit").fetchone()[0]
        assert count == int(case == "concurrent")
        assert not j.db.execute("PRAGMA foreign_key_check").fetchall()
