"""When a room still has the floor, defer or discard without another paid vote."""

import asyncio
import json
import logging
from types import SimpleNamespace

import httpx
import pytest
from test_chime import ANSWER, START, fake, ledger, line, offer, setup, vote
from test_collection import msg
from test_collection import setup as sticker_setup
from test_management import server

from kasumi.core import chime


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    now = [START]
    monkeypatch.setattr(chime, "time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(chime, "QUIET_SECONDS", 0)
    return now


@pytest.mark.parametrize(
    "last,cue",
    [
        ("笑死了", "多人笑点"),
        ("太棒了！", "庆祝"),
        ("收工啦", "话题收尾"),
        ("大家还有什么灯光建议吗", "向群里征集想法"),
        ("一起放张唱片吧", "普通停顿"),
        ("收到", None),
        ("嗯嗯", None),
        ("哈哈？", None),
    ],
)
async def test_short_reactions_are_contextual_not_automatic_replies(tmp_path, last, cue, caplog):
    caplog.set_level(logging.INFO, logger="kasumi")
    async with server(tmp_path) as (_, calls, app, _, _):
        setup(app)
        prompts = fake(app, vote("", speak=False))
        for i, text in enumerate(
            ("昨晚的小剧场把舞台都搭好了", "哈哈最后出场的是吉祥物小熊", last)
        ):
            app.submit(line(text, i))
        await app.drain()
        assert len(prompts) == int(cue is not None)
        if cue:
            sample = json.loads(prompts[0]["input"])
            assert sample["moment"] == cue and len(sample["messages"]) == 3
            assert "小剧场" not in caplog.text and "吉祥物" not in caplog.text
            assert ledger(app) == [("quiet", 50000)]
        assert not calls


async def test_reactions_alone_never_create_context(tmp_path):
    async with server(tmp_path) as (_, calls, app, _, _):
        setup(app)
        prompts = fake(app)
        for i in range(8):
            app.submit(line("哈" * (i + 4), i))
        await app.drain()
        assert not calls and not prompts and not ledger(app)


@pytest.mark.parametrize(
    "tail,result",
    [
        (["好耶！"], "sent"),
        (["哈哈哈"], "stale"),
        (["好耶！但是搞错了"], "stale"),
        (["好耶？"], "stale"),
        (["好耶！", "太棒了"], "stale"),
        (["好耶！", "等一下我说错了"], "stale"),
    ],
)
async def test_only_one_compatible_followup_can_survive_without_rebilling(
    tmp_path, clock, tail, result
):
    async with server(tmp_path) as (_, calls, app, _, _):
        setup(app)
        prompts = []

        async def decide(job, _):
            prompts.append(job)
            clock[0] += 7
            for i, text in enumerate(tail, start=3):
                app.submit(line(text, i, sent_at=clock[0]))
            return vote(), {"input_tokens": 300, "output_tokens": 40}

        app.model.chime = decide
        offer(app)
        await app.drain()
        assert len(prompts) == 1 and len(json.loads(prompts[0]["input"])["messages"]) == 3
        assert ledger(app) == [(result, 50000)]
        assert len(calls) == int(result == "sent")
        if calls:
            assert calls[0][2]["msg_id"] == "m2"
        assert not app.chimes.voting and not app.chimes.waiting and not app.chimes.recent


@pytest.mark.parametrize(
    "reason",
    [
        "new-speaker",
        "revoke",
        "echoed",
        "duplicate",
        "over-window",
        "late",
        "direct",
        "excluded",
        "shutdown",
    ],
)
async def test_revalidation_cannot_bypass_permissions_or_repeat_recent_messages(
    tmp_path, clock, reason
):
    async with server(tmp_path) as (_, calls, app, _, _):
        setup(app)

        async def decide(*_):
            clock[0] += 7
            app.submit(
                line(
                    "好耶！",
                    3,
                    sent_at=clock[0],
                    user="other" if reason == "new-speaker" else "bob",
                    mentions_present=reason == "excluded",
                )
            )
            if reason == "revoke":
                app.config.access.ignored_users.append("bob")
            elif reason == "late":
                clock[0] += 30
            elif reason == "over-window":
                app.config.chat.group_context["g1"] = 3
            elif reason == "direct":
                app.chimes.interrupt(line("问", 0).peer, addressed=True)
            elif reason == "shutdown":
                app.chimes.stop()
            body = "好耶" if reason == "duplicate" else "太棒了" if reason == "echoed" else ANSWER
            return vote(body), {"input_tokens": 300, "output_tokens": 40}

        app.model.chime = decide
        offer(app)
        await app.drain()
        assert not calls
        outcome = "repeat" if reason == "echoed" else "quiet" if reason == "duplicate" else "stale"
        assert ledger(app) == [(outcome, 50000)]


async def test_followup_pause_interrupted_before_sending(tmp_path, monkeypatch):
    async with server(tmp_path) as (_, calls, app, _, _):
        setup(app)
        waits = []

        async def pause(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                app.submit(line("慢一下，刚才看错了", 4))
            await asyncio.sleep(0)

        monkeypatch.setattr(chime, "asyncio", SimpleNamespace(sleep=pause, timeout=asyncio.timeout))
        monkeypatch.setattr(chime, "QUIET_SECONDS", 6)

        async def decide(*_):
            app.submit(line("好耶", 3))
            return vote(), {"input_tokens": 300, "output_tokens": 40}

        app.model.chime = decide
        offer(app)
        await app.drain()
        assert waits == [6, 6] and not calls and ledger(app) == [("stale", 50000)]


async def test_proactive_reuses_primary_labels_without_seeing_an_image_and_spaces_repeats(
    tmp_path, clock, monkeypatch
):
    from kasumi.core import sticker_store

    monkeypatch.setattr(sticker_store, "time", chime.time)

    async def handler(req):
        return httpx.Response(200, json={"file_info": "sticker"})

    async with server(tmp_path, endpoint=handler) as (_, calls, app, _, _):
        setup(app)
        _, jobs = sticker_setup(app)
        app.submit(msg())
        await app.drain()
        calls.clear()
        prompts = fake(app, vote("[sticker:#1]"))
        for i, offset in enumerate((0, 900, 86400)):
            clock[0] = START + offset
            offer(app, tag=f"batch{i}", sent_at=clock[0])
            await app.drain()
        assert len(jobs) == 1 and jobs[0]["model"] == app.config.openai.model
        assert len(prompts) == 3 and all(p["model"] == "gpt-6-luna" for p in prompts)
        assert ["盼新作上线" in p["input"] for p in prompts] == [True, False, True]
        assert all(
            "image_url" not in p["input"] and "data:image" not in p["input"] for p in prompts
        )
        assert ledger(app) == [("sent", 50000), ("quiet", 50000), ("sent", 50000)]
        assert len([c for c in calls if c[1].endswith("/messages")]) == 2
