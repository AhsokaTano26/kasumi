import time
from uuid import uuid4

import pytest
from test_companion import OTHER, PRIVATE, A, B, enable, exchange, history
from test_management import server

from kasumi.companion import context, intents, store
from kasumi.core.conversation import Message
from kasumi.management.observations import Observation
from kasumi.management.temporal import calendar_day


async def test_idea_waits_for_the_right_person_time_and_topic(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        db, cfg = app.store.db, app.config
        enable(cfg)
        t = exchange(admin, "明天我要去面试了", "祝你顺利！")
        [(due, expires)] = db.execute("SELECT due,expires FROM companion_intents")
        assert (calendar_day(due) - calendar_day(t.stamp)).days == 2
        for peer in [B, OTHER, PRIVATE]:
            assert not intents.choose(db, cfg, peer, store.END, "面试", due)
        assert not intents.choose(db, cfg, A, store.END, "面试", due - 1)
        assert not intents.choose(db, cfg, A, t.reply, "面试", due)
        assert not intents.choose(db, cfg, A, store.END, "面试", expires)
        assert not intents.choose(db, cfg, A, store.END, "明天我准备练吉他", due)
        assert not intents.choose(db, cfg, A, store.END, "面试已经取消了", due)
        match = intents.choose(db, cfg, A, store.END, "面试那事", due)
        assert match.n == t.cause and match.kind == "follow" and not match.contact
        assert not intents.pending(db, cfg, A, store.END, due, contact=True)
        with db:
            db.execute("UPDATE companion_intents SET due=1")
        assert "关心进展" in context.hints(db, cfg, A, store.END, "面试那事")
        exchange(admin, "面试那事", "面试后来怎么样啦？")
        assert db.execute("SELECT state FROM companion_intents").fetchone() == ("addressed",)
        assert not intents.choose(db, cfg, A, store.END, "面试那事", due)


async def test_no_follow_up_after_closure_or_retraction(tmp_path):
    async with server(tmp_path, history=history()) as (send, _, app, _, admin):
        db, cfg = app.store.db, app.config
        enable(cfg)
        t = exchange(admin, "下次记得问问我旧琴房的进展", "我会记住旧琴房这事的")
        assert intents.choose(db, cfg, A, store.END, "旧琴房", t.stamp + 86400)
        await send("别再追问了", A)
        assert db.execute("SELECT state FROM companion_intents").fetchone() == ("retired",)
        await send("下次可以问问我", A)
        assert not intents.learn(db, t, suggested="curious", excerpt="旧琴房")
        with db:
            db.execute("DELETE FROM qq_history WHERE n=?", (t.reply,))
        assert not db.execute("SELECT 1 FROM companion_intents WHERE n=?", (t.cause,)).fetchone()


async def test_revision_of_a_verified_plan_prevents_future_prompts(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        db, cfg = app.store.db, app.config
        enable(cfg)

        def version(text, state, old=0):
            n = admin.archive.capture(Message(A, uuid4().hex, text, ambient=True))
            item = Observation(
                state=state,
                sources=[n],
                topic="海报",
                detail=text,
                subject=n,
                revises=old,
                until="",
            )
            with db:
                return admin.journal.record(A, item, sources={n}, offered={old}, through=n)

        cur = version("我在准备乐队海报", "open")
        now = int(time.time())
        with db:
            assert intents.plans(db, cfg, "g:g1", now) == 1
            assert intents.plans(db, cfg, "g:g1", now) == 0
        assert intents.choose(db, cfg, A, store.END, "海报", now + 86400)
        version("我已经完成海报了", "resolved", cur)
        assert not intents.choose(db, cfg, A, store.END, "海报", now + 86400)
        with db:
            assert not intents.plans(db, cfg, "g:g1", now)


@pytest.mark.parametrize(
    "text",
    [
        "明天提醒我",
        "假如我明天要考试",
        "明天提醒我去医院",
        "明天我同学要面试啦",
        "明天十点提醒我去上课",
        "他说我明天要面试",
        "明天帮我提醒他交作业",
        "明天提醒我联网查资料",
        "明天我的面试取消了",
    ],
)
async def test_ambiguous_or_sensitive_topics_are_never_scheduled(tmp_path, text):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        enable(app.config)
        exchange(admin, text, "好吧", PRIVATE)
        assert not app.store.db.execute("SELECT 1 FROM companion_intents").fetchone()


async def test_concrete_new_request_does_not_turn_backfill_into_an_outbox(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        db, cfg = app.store.db, app.config
        enable(cfg)
        exchange(admin, "明天提醒我交作业", "我会记住的", PRIVATE, legacy=True)
        store.initialize(db, cfg, int(time.time()))
        store.backfill(db, cfg)
        [old] = store.recent(db, cfg, PRIVATE, store.END)
        assert intents.learn(db, old)
        t = exchange(admin, "明天记得提醒我带吉他", "我会记住的", PRIVATE)
        now = int(time.time()) + 86400
        [contact] = intents.pending(db, cfg, PRIVATE, store.END, now, contact=True)
        assert contact.n == t.cause and contact.kind == "promise"
        assert not intents.pending(db, cfg, PRIVATE, store.END, contact.expires, contact=True)
        app.submit(Message(PRIVATE, uuid4().hex, "不用了，吉他已经带上啦"))
        await app.drain()
        assert not intents.pending(db, cfg, PRIVATE, store.END, now, contact=True)
