import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import pytest
from test_chime import ANSWER, ledger, line, setup, vote
from test_companion import OTHER, PRIVATE, A, B, enable, exchange, history
from test_companion_ideas import LINE, chatter, inspire
from test_management import server
from test_observer_worker import backend
from test_runtime import response

from kasumi.companion import actions
from kasumi.config import ConfigError, load
from kasumi.core import chime, quota
from kasumi.runtime import pricing

ROOM = ("今晚又从旧琴房门口经过了", "那台琴居然还在，搬走太可惜了", "刚好赶上最后一次排练啦！")
USAGE = {"input_tokens": 300, "output_tokens": 40}
REVIEW = "把最后一拍留给这间琴房吧（"


@pytest.fixture
def live(monkeypatch):
    now = [int(time.time())]
    monkeypatch.setattr(chime, "time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(chime, "QUIET_SECONDS", 0)
    return now


def ready(app, amount=1):
    enable(app.config)
    setup(app)
    app.config.companion.action_budget_usd = amount
    return app.store.db


def move(name="comment", body=ANSWER):
    return json.dumps({"move": name, "speak": name != "quiet", "reply": body}, ensure_ascii=False)


async def invite(app, live, lines=ROOM, **kwargs):
    for i, text in enumerate(lines):
        app.submit(line(text, i, sent_at=live[0] - 4 + 2 * i, **kwargs))
    await app.drain()


async def test_same_live_exchange_has_different_inputs_after_topic_boundary(tmp_path, live):
    samples = []
    for name, change in [("consent", False), ("blocked", True)]:
        async with server(tmp_path / name, history=history()) as (_, calls, app, _, admin):
            ready(app)
            exchange(admin, "咱们给旧琴房起个名字吧", "我投最后一拍！")
            for peer in [B, OTHER, PRIVATE]:
                exchange(admin, "给旧琴房起名", "我投隔壁房间！", peer)
            if change:
                exchange(admin, "琴房起名的事算啦，不想再聊这个了", "那就不聊名字啦。")

            async def decide(opts, log_id):
                samples.append(json.loads(opts["input"]))
                return move("quiet", ""), USAGE

            app.model.chime = decide
            await invite(app, live)
            assert not calls and ledger(app) == [("quiet", pricing.cost(chime.MODEL, USAGE))]
            assert not any(
                s in json.dumps(samples[-1], ensure_ascii=False)
                for s in ("隔壁房间", "alice", "bob", "g1")
            )
    assert samples[0]["messages"] == samples[1]["messages"]
    assert "最后一拍" in samples[0]["past_with_last_speaker"]
    assert "最后一拍" not in samples[1]["past_with_last_speaker"]
    assert "不要重提" in samples[1]["past_with_last_speaker"]


@pytest.mark.parametrize("returns", [False, True])
async def test_only_latest_sentence_can_bring_an_old_idea_into_a_live_group(
    tmp_path, live, returns
):
    async with server(tmp_path, history=history()) as (_, calls, app, _, admin):
        ready(app)
        j, _ = await inspire(app, admin)
        chatter(admin)
        samples = []

        async def decide(opts, log_id):
            samples.append(json.loads(opts["input"]))
            return move("quiet", ""), USAGE

        app.model.chime = decide
        last = "旧琴房的门牌怎么做呢" if returns else "晚饭我要去吃火锅了"
        await invite(app, live, ROOM[:2] + (last,))
        [sample] = samples
        notes = sample["past_with_last_speaker"]
        assert "最后一拍" in notes
        assert (LINE in notes) is returns
        assert not calls
        assert j.db.execute("SELECT misses FROM companion_ideas").fetchone() == (0,)


async def test_real_runtime_contract_splits_important_cost_and_requires_one_send(tmp_path, live):
    requests = []

    async def endpoint(req):
        opts = json.loads(req.content)
        requests.append(opts)
        output = response(move("important") if len(requests) == 1 else vote(REVIEW))
        output["usage"] = USAGE | {"total_tokens": 340}
        return httpx.Response(200, json=output)

    async with (
        server(tmp_path, history=history()) as (_, calls, app, _, _),
        backend(endpoint) as rt,
    ):
        db = ready(app)
        app.model.chime = rt.chime
        token = quota.current.set(object())
        try:
            await invite(app, live)
        finally:
            quota.current.reset(token)
        assert [req["model"] for req in requests] == [chime.MODEL, actions.ASTRA]
        assert all(not r["store"] and "tools" not in r for r in requests)
        assert len(calls) == 1 and calls[0][-1]["markdown"]["content"] == REVIEW
        assert ledger(app) == [("sent", pricing.cost(chime.MODEL, USAGE))]
        assert db.execute("SELECT purpose,amount FROM companion_spend").fetchall() == [
            ("important", pricing.cost(actions.ASTRA, USAGE))
        ]
        assert db.execute("SELECT ledger,state FROM model_reservations").fetchall() == [
            ("companion", "settled")
        ]
        assert not db.execute("SELECT 1 FROM memory_spend").fetchone()
        assert "1 笔" in actions.status(db, app.config, live[0])


@pytest.mark.parametrize(
    "case",
    [
        "decline",
        "no_funds",
        "withdraw",
        "stale",
        "failure",
        "cancel",
        "no_follow",
        "no_contact",
        "low_stakes",
    ],
)
async def test_decision_and_delivery_recheck_authorizations(tmp_path, live, case):
    async with server(tmp_path, history=history()) as (_, calls, app, _, admin):
        db = ready(app, 0.000001 if case == "no_funds" else 1)
        t = exchange(admin)
        if case == "no_contact":
            exchange(admin, "不要再主动联系我", "知道了", B)
        requests = []

        async def decide(opts, log_id):
            requests.append(opts)
            if opts["model"] == chime.MODEL:
                if case == "withdraw":
                    with db:
                        db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (t.reply,))
                return move("follow" if case == "no_follow" else "important"), USAGE
            if case == "stale":
                app.chimes.interrupt(A)
            if case == "failure":
                raise TimeoutError
            if case == "cancel":
                raise asyncio.CancelledError
            return vote(REVIEW, speak=case != "decline"), USAGE

        app.model.chime = decide
        routine = ROOM[:-1] + ("刚才听到了熟悉的旋律！",)
        await invite(app, live, routine if case == "low_stakes" else ROOM)
        state = db.execute(
            "SELECT state FROM model_reservations WHERE ledger='companion'"
        ).fetchall()
        if case == "no_contact":
            assert requests == [] and not calls and not ledger(app)
        elif case in ("low_stakes", "no_funds"):
            assert len(requests) == len(calls) == 1 and not state
        elif case in ("withdraw", "no_follow"):
            assert len(requests) == 1 and not calls and not state
        else:
            assert len(requests) == 2 and not calls
            assert state == [("uncertain" if case in ("failure", "cancel") else "settled",)]


async def test_same_month_spend_is_shared_across_groups_and_restarts(tmp_path, live):
    async with server(tmp_path, history=history()) as (send, _, app, _, _):
        db = ready(app)
        cfg = app.config
        cfg.chat.proactive_groups.append("g2")
        cfg.memory.observer.reset_day = 11
        opts = {
            "model": actions.ASTRA,
            "max_output_tokens": 80,
            "store": False,
            "input": "公开材料",
        }
        held = actions.maximum(opts)
        cfg.companion.action_budget_usd = (held + 1) / pricing.USD
        first = asyncio.Event()
        done = asyncio.Event()

        async def call():
            first.set()
            await done.wait()
            return "", {}

        task = asyncio.create_task(actions.run(db, cfg, A, live[0], "important", opts, call))
        await first.wait()
        done.set()
        assert await actions.run(db, cfg, OTHER, live[0], "important", opts, call) is None
        await task
        assert await actions.run(db, cfg, OTHER, live[0], "important", opts, call) is None
        start, end = actions.period(cfg, live[0])
        from kasumi.core.budget import _midnight

        assert actions.period(cfg, _midnight(end) - 1)[0] == start
        assert await actions.run(db, cfg, OTHER, _midnight(end), "important", opts, call) == ""
        assert "额外行动" in await send("/a memory status")


def test_action_budget_opt_in_and_limit(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    env = {"KASUMI_HOME": str(tmp_path)}
    assert not load(env=env).companion.action_budget_usd
    for value in ["1.01", "nan", "-1", "inf", "?"]:
        with pytest.raises(ConfigError):
            load(env=env | {"KASUMI_COMPANION_ACTION_BUDGET_USD": value})
    assert (
        load(env=env | {"KASUMI_COMPANION_ACTION_BUDGET_USD": "1"}).companion.action_budget_usd == 1
    )
