"""The second historical review must never broaden the original opt-in."""

import asyncio
import time
from types import SimpleNamespace

import httpx
import openai
import pytest
from test_companion import PRIVATE, A, B, exchange, history
from test_companion_feedback import USEFUL, proposal, reaction
from test_companion_ideas import ASK, LINE, draft, review
from test_companion_reflection import fact, mock, prime
from test_companion_replay import candidates, legacy
from test_management import server
from test_observer_worker import backend

from kasumi.companion import context, features, ideas, reflection, store
from kasumi.companion import review_passes as passes
from kasumi.config import ConfigError, load
from kasumi.runtime import pricing


def test_explicit_idea_replay_boundary(tmp_path):
    settings = {"KASUMI_HOME": str(tmp_path)}
    key = "KASUMI_COMPANION_IDEA_REPLAY_THROUGH"
    assert not load(env=settings).companion.idea_replay_through
    assert load(env={**settings, key: "243"}).companion.idea_replay_through == 243
    for bad in ("on", "-1", str(2**63)):
        with pytest.raises(ConfigError):
            load(env={**settings, key: bad})


def next_rows(j, target="g:g1"):
    return reflection.batch(j.db, j.cfg, target, int(time.time()), passes.IDEAS)


async def setup(app, admin, *, peer=A, feedback=False):
    _, receipt = exchange(admin, peer=peer, legacy=True)
    if feedback:
        reaction(admin, receipt, USEFUL)
    j = prime(app, admin)
    target = "g:g1" if peer.group else "u:alice"
    n = j.db.execute("SELECT reply FROM companion_turns").fetchone()[0]
    with j.db:
        j.cfg.companion.replay_through = legacy(j, n)
    assert not next_rows(j, target)
    assert await reflection.process(
        j, mock(proposal() if feedback else fact()), target, candidates(j, target), passes.REPLAY
    )
    assert not next_rows(j, target)
    j.cfg.companion.idea_replay_through = j.db.execute(
        "SELECT charge FROM companion_passes"
    ).fetchone()[0]
    return j


async def test_reconsider_only_completed_replies_and_never_reopen_the_first_pass(tmp_path):
    async with server(tmp_path, history=history()) as (_, calls, app, _, admin):
        for peer in (A, B, PRIVATE):
            exchange(admin, peer=peer, legacy=True)
        j = prime(app, admin)
        ids = [r[0] for r in j.db.execute("SELECT reply FROM companion_turns ORDER BY reply")]
        with j.db:
            for n in ids:
                j.cfg.companion.replay_through = legacy(j, n)
        for target in ("g:g1", "g:g1", "u:alice"):
            assert await reflection.process(j, mock(), target, candidates(j, target), passes.REPLAY)
        last = j.db.execute("SELECT max(charge) FROM companion_passes").fetchone()[0]
        j.cfg.companion.idea_replay_through = last - 1
        assert not next_rows(j, "u:alice")
        with j.db:
            j.db.execute("UPDATE companion_passes SET state='skipped' WHERE reply=?", (ids[1],))
        assert [x.turn.reply for x in next_rows(j)] == [ids[0]]
        assert "想法复盘 0/1" in reflection.status(j, int(time.time()))
        j.cfg.companion.groups.clear()
        assert not next_rows(j)
        j.cfg.companion.groups = ["g1"]
        j.cfg.companion.replay_through = 0
        assert not next_rows(j)
        assert "想法复盘关" in features(j.cfg)
        assert not calls


async def test_restart_and_new_pass_do_not_replace_evidence_or_enable_contact(tmp_path):
    async with server(tmp_path, history=history()) as (send, calls, app, _, admin):
        j = await setup(app, admin, peer=PRIVATE)
        now = int(time.time())
        assert "想法复盘开" in features(j.cfg)
        assert "想法复盘 0/1" in reflection.status(j, now)
        old = j.db.execute("SELECT * FROM companion_findings").fetchall()
        request = review(draft(id=1), items=[fact(excerpt="最后一拍", next="follow")])
        assert await reflection.Worker().step(j, request)
        store.install(j.db)
        assert not await reflection.Worker().step(j, request)
        assert not next_rows(j, "u:alice")
        assert not candidates(j, "u:alice")
        assert old == j.db.execute("SELECT * FROM companion_findings").fetchall()
        assert j.db.execute("SELECT state FROM companion_ideas").fetchall() == [("waiting",)]
        assert j.db.execute(
            "SELECT count(distinct batch),count(*) FROM memory_extra WHERE purpose IN ('companion-replay','companion-ideas')"
        ).fetchone() == (1, 2)
        assert LINE not in context.hints(j.db, j.cfg, PRIVATE, store.END, ASK)
        assert LINE in context.hints(j.db, j.cfg, PRIVATE, store.END, "旧琴房")
        assert not calls and not app.edits
        assert not j.db.execute("SELECT * FROM companion_followups").fetchall()
        assert not j.db.execute("SELECT * FROM companion_intents").fetchall()
        assert not j.db.execute("PRAGMA foreign_key_check").fetchall()
        status = await send("/a memory status")
        assert "旧版复盘 1/1" in status and "想法复盘 1/1" in status
        assert "模型提议 1 个 · 存入 1 个 · 过滤 0 个" in status
        assert "等话题重现 1 条" in status and "/ $0.20" in status
        cost = j.db.execute("SELECT sum(amount) FROM memory_spend").fetchone()[0]
        assert f"本期反思 {cost / pricing.USD:.6f}" in status
        j.cfg.companion.backfill_days = 0
        assert not ideas.pending(j.db, j.cfg, PRIVATE, store.END, now, listing=True)


async def test_prior_feedback_retained_and_withdrawn_with_its_new_idea(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        j = await setup(app, admin, feedback=True)
        signal = j.db.execute("SELECT * FROM companion_signals").fetchone()
        assert signal
        request = review(
            draft(id=1, kind="improve"), items=[proposal(lesson="detail", effect="adjust")]
        )
        assert await reflection.Worker().step(j, request)
        assert signal == j.db.execute("SELECT * FROM companion_signals").fetchone()
        assert j.db.execute("SELECT state FROM companion_ideas").fetchall() == [("waiting",)]
        with j.db:
            j.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (signal[1],))
        assert not j.db.execute("SELECT * FROM companion_ideas").fetchall()
        assert not next_rows(j)


@pytest.mark.parametrize(
    "case",
    [
        "lifetime",
        "monthly",
        "concurrent",
        "revoke",
        "during",
        "ignored",
        "withdraw",
        "connect",
        "read",
    ],
)
async def test_second_review_uses_the_same_cap_and_reserves_atomically(tmp_path, case):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        j = await setup(app, admin)
        rows = next_rows(j)
        assert len(rows) == 1
        with j.db:
            if case == "lifetime":
                j.db.execute(
                    "UPDATE memory_spend SET stamp=1,amount=? WHERE id=?",
                    (passes.REPLAY_CAP - 1, j.cfg.companion.idea_replay_through),
                )
            if case == "monthly":
                j.db.execute(
                    "UPDATE memory_spend SET amount=? WHERE id=?",
                    (5 * pricing.USD, j.cfg.companion.replay_through),
                )
        if case == "revoke":
            j.cfg.companion.idea_replay_through -= 1
        if case == "ignored":
            j.cfg.access.ignored_users = [A.user]

        requests = []

        async def endpoint(req):
            requests.append(1)
            if case == "connect":
                await req.extensions["trace"]("connection.connect_tcp.started", {})
                raise httpx.ConnectTimeout("offline", request=req)
            raise httpx.ReadTimeout("offline", request=req)

        async def observe(options):
            requests.append(1)
            assert not j.db.in_transaction
            if case == "during":
                j.cfg.companion.idea_replay_through = 0
            if case == "withdraw":
                admin.archive.clear(A)
            await asyncio.sleep(0)
            return await review(draft(id=1)).observe(options)

        async def run(model):
            return await reflection.process(j, model, "g:g1", rows, passes.IDEAS)

        if case in ("connect", "read"):
            async with backend(endpoint) as model:
                with pytest.raises(openai.APITimeoutError):
                    await run(model)
            assert bool(next_rows(j)) == (case == "connect")
            assert j.db.execute(
                "SELECT state FROM model_reservations ORDER BY charge DESC LIMIT 1"
            ).fetchone() == ("released" if case == "connect" else "uncertain",)
        else:
            model = SimpleNamespace(observe=observe)
            if case == "concurrent":
                assert sorted(await asyncio.gather(run(model), run(model))) == [False, True]
            else:
                assert await run(model) == (case in ("withdraw", "during"))
        assert len(requests) == int(case not in ("revoke", "monthly", "lifetime", "ignored"))
        if case != "concurrent":
            assert not j.db.execute("SELECT * FROM companion_ideas").fetchall()
        assert not j.db.execute("PRAGMA foreign_key_check").fetchall()
