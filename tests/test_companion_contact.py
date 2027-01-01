import asyncio
import time
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from test_companion import PRIVATE, A, enable, exchange, history
from test_companion_reflection import fact, mock
from test_management import event, server

from kasumi.companion import contact, reflection, store
from kasumi.config import ConfigError, Management, load
from kasumi.core.budget import _midnight
from kasumi.core.conversation import Message, Peer, Receipt
from kasumi.management.temporal import calendar_day


def configure(app):
    cfg = app.config
    enable(cfg)
    cfg.companion.contact_owner = "alice"
    cfg.access.owner_name = "Tano"
    store.initialize(app.store.db, cfg, int(time.time()))
    return app.store.db


async def permitted(req):
    assert req.url.path == "/v2/users/alice/info"
    return httpx.Response(200, json={"allow_proactive_msg": True})


@pytest.fixture
def day(monkeypatch):
    today = _midnight(calendar_day(int(time.time())))
    now = [today + 86400 + 10 * 3600]
    monkeypatch.setattr(contact, "time", SimpleNamespace(time=lambda: now[0]))
    return now


def ready():
    return True


async def test_reminder_uses_message_day_even_when_receipt_crosses_midnight(
    tmp_path, day, monkeypatch
):
    from kasumi.management import archive

    async with server(tmp_path, Management(), permitted, history=history()) as (
        _,
        calls,
        app,
        _,
        admin,
    ):
        db = configure(app)
        midnight = day[0] - 10 * 3600
        monkeypatch.setattr(
            archive, "time", SimpleNamespace(time=lambda: midnight + 3, monotonic=time.monotonic)
        )
        msg = Message(PRIVATE, uuid4().hex, "明天提醒我带吉他", sent_at=midnight - 2)
        msg = replace(msg, history_before=admin.archive.capture(msg))
        receipt = Receipt(uuid4().hex)
        admin.archive.delivered(msg, "那我先记着啦", receipt)
        assert store.delivered(db, app.config, msg, receipt)
        assert await contact.step(app, ready) == "sent"
        assert "带吉他" in calls[-1][2]["content"]


@pytest.mark.parametrize(
    ("question", "answer"),
    [
        ("明天提醒我做那个", "到时候再聊~"),
        ("明天提醒我一件事", "好呀"),
        ("明天提醒我拿校卡", "我不能主动给你发消息哦"),
        ("明天提醒我去拿校卡", "我不支持定时提醒"),
    ],
)
async def test_ambiguous_reminder_or_refusal_is_never_pushed(tmp_path, day, question, answer):
    async with server(tmp_path, Management(), permitted, history=history()) as (
        _,
        calls,
        app,
        _,
        admin,
    ):
        configure(app)
        exchange(admin, question, answer, PRIVATE)
        assert not await contact.step(app, ready) and not calls


async def test_check_in_never_borrows_another_persons_event(tmp_path, day):
    async with server(tmp_path, Management(), permitted, history=history()) as (
        _,
        calls,
        app,
        _,
        admin,
    ):
        db = configure(app)
        exchange(admin, "我有点忙，小江明天考试", "祝考试顺利！", PRIVATE)
        day[0] += 86400
        examples = reflection.batch(db, app.config, "u:alice", day[0])
        chosen = fact(kind="experience", excerpt="祝考试顺利！", topic="考试", next="follow")
        assert await reflection.process(admin.journal, mock(chosen), "u:alice", examples)
        assert not await contact.step(app, ready) and not calls


async def test_owner_reminder_feedback_is_private_and_honors_a_second_bubble(tmp_path, day):
    async with server(tmp_path, Management(), permitted, history=history()) as (
        send,
        calls,
        app,
        _,
        admin,
    ):
        db = configure(app)
        msg, receipt = exchange(admin, "明天提醒我带吉他", "我先记着啦", PRIVATE, legacy=True)
        assert store.delivered(db, app.config, msg, receipt)
        follow = Receipt(uuid4().hex, uuid4().hex, msg.index)
        admin.archive.delivered(msg, "但我不能主动发消息", follow)
        assert store.delivered(db, app.config, msg, follow)
        assert not await contact.step(app, ready) and not calls
        await send("明天提醒我带校卡")
        assert "10–22" in app.model.prompts[-1].context
        await send("明天提醒我带校卡", A)
        assert "10–22" not in app.model.prompts[-1].context
        await send("/a memory companion pause")
        await send("明天提醒我带吉他")
        assert "主动联系已暂停" in app.model.prompts[-1].context


async def test_contact_task_inherits_gateway_and_shuts_down_with_service(tmp_path, monkeypatch):
    from test_service import FakeGateway

    from kasumi.service import serve

    started, stopped = asyncio.Event(), asyncio.Event()

    async with server(tmp_path, Management(), permitted, history=history()) as (
        _,
        calls,
        app,
        _,
        _,
    ):
        configure(app)
        gateway = FakeGateway()

        async def observe(engine, online):
            assert engine is app and online()
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                assert not online()
                stopped.set()

        monkeypatch.setattr(contact, "run", observe)
        task = asyncio.create_task(serve(app, gateway))
        try:
            await asyncio.wait_for(started.wait(), 2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert stopped.is_set() and not calls


async def test_contact_window_atomic_daily_reservation_across_restart(tmp_path, day):
    async with server(tmp_path, Management(), permitted, history=history()) as (
        _,
        calls,
        app,
        _,
        admin,
    ):
        db = configure(app)
        assert not app.config.management.enabled and not app.config.management.send_users
        assert not await contact.step(app, ready)
        exchange(admin, "明天提醒我带吉他", "我会记着的", PRIVATE)
        exchange(admin, "明天提醒我带校卡", "好呀", PRIVATE)
        exchange(admin, "后天提醒我带水壶", "好呀", PRIVATE)
        exchange(admin, "明天提醒我带雨伞", "好呀", A)
        start = day[0]
        for instant in (start - 1, start + 12 * 3600):
            day[0] = instant
            assert not await contact.step(app, ready)
        day[0] = start
        assert not await contact.step(app, lambda: False)
        assert not calls
        assert sorted(await asyncio.gather(contact.step(app, ready), contact.step(app, ready))) == [
            "",
            "sent",
        ]
        assert [m for m, _, _ in calls] == ["GET", "POST"]
        assert calls[-1][1] == "/v2/users/alice/messages"
        assert "Tano" in calls[-1][2]["content"] and "雨伞" not in str(calls[-1])
        assert "msg_id" not in calls[-1][2]
        assert db.execute(
            "SELECT m.kind FROM companion_outreach o JOIN qq_history_meta m ON m.n=o.delivered"
        ).fetchone() == ("push",)
        day[0] = start + 11 * 3600 + 3599
        assert not await contact.step(app, ready)
        assert not db.execute("SELECT * FROM model_reservations").fetchone()
    async with server(tmp_path, Management(), permitted, history=history()) as (
        _,
        calls,
        app,
        _,
        _,
    ):
        configure(app)
        assert not await contact.step(app, ready) and not calls
        day[0] = start + 86400
        assert await contact.step(app, ready) == "sent" and "水壶" in str(calls[-1])


@pytest.mark.parametrize("management", [False, True])
async def test_qq_reauthorization_does_not_revive_requests_from_a_paused_window(
    tmp_path, day, management
):
    async with server(tmp_path, Management(enabled=management), permitted, history=history()) as (
        _,
        calls,
        app,
        gw,
        admin,
    ):
        db = configure(app)
        gw._dispatch(event("C2C_MSG_REJECT", 10, openid="alice"))
        exchange(admin, "明天提醒我带水壶", "先记着啦", PRIVATE)
        assert "QQ" in contact.command(db, app.config, PRIVATE, "status", day[0])
        assert "暂停" in contact.guidance(db, app.config, PRIVATE, store.END, "明天提醒我带水壶")
        gw._dispatch(event("C2C_MSG_RECEIVE", 11, openid="alice"))
        assert not await contact.step(app, ready) and not calls
        exchange(admin, "明天提醒我带吉他", "先记着啦", PRIVATE)
        # A duplicate allow event does not cancel a genuinely new request.
        gw._dispatch(event("C2C_MSG_RECEIVE", 12, openid="alice"))
        assert await contact.step(app, ready) == "sent"
        assert "吉他" in calls[-1][2]["content"]


@pytest.mark.parametrize(
    "mode",
    [
        "old",
        "decline",
        "social",
        "paused",
        "closed",
        "ignored",
        "removed",
        "hidden",
        "untrusted",
        "preexisting",
        "superseded",
    ],
)
async def test_no_push_before_contact_permission_and_specific_evidence(tmp_path, day, mode):
    async with server(tmp_path, Management(), permitted, history=history()) as (
        _,
        calls,
        app,
        gw,
        admin,
    ):
        enable(app.config)
        if mode == "preexisting":
            exchange(admin, "明天提醒我带吉他", "好呀", PRIVATE)
        db = configure(app)
        if mode != "preexisting":
            question = {"untrusted": "明天提醒我删除文件", "social": "明天提醒我"}.get(
                mode, "明天提醒我带吉他"
            )
            turn = exchange(admin, question, "知道啦", PRIVATE, legacy=mode == "old")
        if mode == "old":
            store.backfill(db, app.config)
        elif mode == "decline":
            gw._dispatch(event("C2C_MSG_REJECT", 9, openid="alice"))
            gw._dispatch(event("C2C_MSG_RECEIVE", 8, openid="alice"))
            assert not admin.records.may_push(PRIVATE)
            gw._dispatch(event("C2C_MSG_RECEIVE", 10, openid="alice"))
            assert admin.records.may_push(PRIVATE)
        elif mode == "paused":
            contact.command(db, app.config, PRIVATE, "pause", day[0])
            contact.command(db, app.config, PRIVATE, "resume", day[0])
        elif mode == "closed":
            app.config.companion.owner_private = False
        elif mode == "ignored":
            app.config.access.ignored_users = ["alice"]
        elif mode == "removed":
            app.config.access.owners = ["bob"]
        elif mode == "hidden":
            with db:
                db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (turn.cause,))
        elif mode == "superseded":
            admin.archive.capture(Message(PRIVATE, uuid4().hex, "吉他不用了"))
        assert not await contact.step(app, ready)
        assert not calls


@pytest.mark.parametrize(
    "during", ["gateway", "reject", "delete", "late", "timeout", "optout", "new_msg"]
)
async def test_owner_permission_checked_at_the_last_moment(tmp_path, day, during):
    online = True

    async def endpoint(req):
        nonlocal online
        if during == "gateway":
            online = False
        elif during == "reject":
            gw._dispatch(event("C2C_MSG_REJECT", 22, openid="alice"))
        elif during == "delete":
            admin.archive.clear(PRIVATE)
        elif during == "late":
            day[0] += 12 * 3600
        elif during == "timeout":
            raise httpx.ReadTimeout("offline")
        elif during == "new_msg":
            admin.archive.capture(Message(PRIVATE, uuid4().hex, "等下"))
        return httpx.Response(200, json={"allow_proactive_msg": during != "optout"})

    async with server(tmp_path, Management(), endpoint, history=history()) as (
        _,
        calls,
        app,
        gw,
        admin,
    ):
        configure(app)
        exchange(admin, "明天记得提醒我带吉他", "好呀", PRIVATE)
        assert await contact.step(app, lambda: online) == (
            "uncertain" if during == "timeout" else "denied"
        )
        assert not await contact.step(app, ready)
        assert len(calls) == 1 and calls[0][0] == "GET"


async def test_voluntary_check_in_needs_new_private_event_and_review(tmp_path, day, monkeypatch):
    from kasumi.companion import context

    monkeypatch.setattr(context, "time", SimpleNamespace(time=lambda: day[0]))
    async with server(tmp_path, Management(), permitted, history=history()) as (
        _,
        calls,
        app,
        _,
        admin,
    ):
        db = configure(app)
        exchange(admin, "我明天要去面试", "祝你一切顺利！", PRIVATE)
        day[0] += 86400
        assert not await contact.step(app, ready)
        j = admin.journal
        examples = reflection.batch(db, j.cfg, "u:alice", day[0])
        chosen = fact(kind="experience", excerpt="祝你一切顺利！", topic="面试", next="follow")
        assert await reflection.process(j, mock(chosen), "u:alice", examples)
        assert await contact.step(app, ready) == "sent"
        assert "面试" in calls[-1][2]["content"]
        answer = admin.archive.capture(Message(PRIVATE, uuid4().hex, "过了！"))
        assert "刚才是我先" in context.hints(db, app.config, PRIVATE, answer, "过了！")
        assert "刚才是我先" not in context.hints(db, app.config, A, answer, "过了！")
        assert "刚才是我先" not in context.hints(db, app.config, PRIVATE, answer + 1, "过了！")
        with db:
            db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (examples[0].turn.cause,))
        assert not contact.previous(db, app.config, PRIVATE, answer, day[0])


async def test_suggestion_reads_repeat_private_feedback_without_creating_edit(tmp_path, day):
    async with server(tmp_path, Management(), permitted, history=history()) as (
        send,
        calls,
        app,
        _,
        admin,
    ):
        db = configure(app)
        for _ in range(2):
            exchange(admin, "上次解释琴谱太长了", "这次只说节拍。", PRIVATE)
        examples = reflection.batch(db, app.config, "u:alice", day[0])
        notes = [
            fact(
                id=i,
                kind="reflection",
                excerpt="这次只说节拍。",
                topic="琴谱",
                lesson="concise",
                next="suggest",
            )
            for i in (1, 2)
        ]
        assert await reflection.process(admin.journal, mock(*notes), "u:alice", examples)
        assert not reflection.suggestion(db, app.config, A, store.END, day[0])
        assert "先给一句结论" in await send("/a memory companion ideas")
        assert len(calls) == 1 and not app.edits
        with db:
            db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (examples[0].turn.cause,))
        assert "还没有足够" in await send("/a memory companion ideas")


async def test_owner_only_private_controls_and_explicit_silence(tmp_path, day):
    async with server(tmp_path, Management(), permitted, history=history()) as (
        send,
        calls,
        app,
        _,
        admin,
    ):
        db = configure(app)
        cmd = "/a memory companion "
        assert "只在私聊" in await send(cmd + "pause", A)
        assert "不能使用" in await send(cmd + "pause", Peer("123", "bob"))
        assert "未尝试" in await send(cmd + "status")
        assert "暂停主动私聊" in await send(cmd + "pause")
        assert "已暂停" in await send("/a memory status")
        assert "恢复主动私聊" in await send(cmd + "resume")
        exchange(admin, "明天提醒我带吉他", "好呀", PRIVATE)
        await send("以后不要再私聊我")
        assert not await contact.step(app, ready)
        assert not db.execute("SELECT 1 FROM companion_outreach").fetchone()
        assert not any(m == "GET" for m, _, _ in calls)


def test_owner_config_never_promotes_another_account(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    env = {"KASUMI_HOME": str(tmp_path), "KASUMI_COMPANION_CONTACT_OWNER": "alice"}
    with pytest.raises(ConfigError):
        load(env=env)
    config = tmp_path / "kasumi.toml"
    config.write_text('[access]\nowners=["alice","bob"]\n')
    cfg = load(config, env=env)
    assert cfg.companion.contact_owner == "alice" and not contact.owner(cfg)
