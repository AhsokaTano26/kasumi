import asyncio
import json
import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import openai
import pytest
from test_companion import OTHER, PRIVATE, A, B, enable, exchange, history
from test_management import server
from test_observer_worker import backend
from test_runtime import response

from kasumi.companion import context, store
from kasumi.companion import reflection as reflect
from kasumi.core.budget import _midnight
from kasumi.core.conversation import Message
from kasumi.management.library import refresh
from kasumi.management.temporal import calendar_day
from kasumi.runtime.pricing import cost


async def test_startup_runs_backfill_without_waiting_for_a_live_chat_and_stops_safely(tmp_path):
    entered = asyncio.Event()
    stopped = asyncio.Event()
    async with server(tmp_path, history=history()) as (_, calls, app, _, admin):
        enable(app.config)
        exchange(admin, legacy=True)
        store.initialize(app.store.db, app.config, int(time.time()))

        async def observe(options):
            assert not app.store.db.in_transaction
            assert options["text"]["format"]["name"] == "self_reflection"
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        app.model.observe = observe
        app.start("123")
        await asyncio.wait_for(entered.wait(), 3)
        await app.settle()
        assert stopped.is_set() and not calls
        assert app.store.db.execute("SELECT ledger,state FROM model_reservations").fetchall() == [
            ("memory", "uncertain")
        ]
        assert not reflect.batch(app.store.db, app.config, "g:g1", int(time.time()))


def prime(app, admin):
    enable(app.config)
    store.initialize(app.store.db, app.config, int(time.time()))
    while store.backfill(app.store.db, app.config)[0]:
        pass
    return admin.journal


def fact(**fields):
    return (
        dict(
            id=1,
            kind="opinion",
            topic="旧琴房",
            excerpt="我投最后一拍！",
            lesson="none",
            next="none",
        )
        | fields
    )


def body(*items):
    return json.dumps(dict(items=list(items)), ensure_ascii=False)


def mock(*items):
    async def observe(options):
        return body(*items), {"input_tokens": 400, "output_tokens": 120}

    return SimpleNamespace(observe=observe)


async def test_backfill_charges_memory_ledger_once_and_never_becomes_user_facts(tmp_path):
    requests = []

    async def endpoint(request):
        req = json.loads(request.content)
        requests.append(req)
        data = response(body(fact(next="curious")))
        data["usage"] = dict(input_tokens=450, output_tokens=130, total_tokens=580)
        return httpx.Response(200, json=data)

    async with (
        server(tmp_path, history=history()) as (send, _, app, _, admin),
        backend(endpoint) as model,
    ):
        exchange(admin, legacy=True)
        exchange(admin, "私人话题", "我投蓝色！", PRIVATE, legacy=True)
        exchange(admin, "隔壁群的歌", "我投红色！", OTHER, legacy=True)
        exchange(admin, "测试", "我记得那条信息", A, legacy=True, linked=False)
        exchange(admin, "同群另一个人的话", "另一份材料", B, legacy=True)
        exchange(admin, "我的密码是秘密", legacy=True)
        j = prime(app, admin)
        batch = reflect.batch(j.db, j.cfg, "g:g1", int(time.time()))
        assert len(batch) == 2
        assert await reflect.process(j, model, "g:g1", batch)
        assert not await reflect.process(j, model, "g:g1", batch)
        [other] = reflect.batch(j.db, j.cfg, "g:g1", int(time.time()))
        assert other.turn.peer == B and all(x.turn.peer == A for x in batch)
        assert not await reflect.process(j, model, "g:g1", [*batch, other])
        [req] = requests
        assert req["model"] == "gpt-6-luna" and not req["store"] and "tools" not in req
        assert req["text"]["format"]["strict"]
        assert all(
            key not in req["input"]
            for key in [
                "alice",
                "bob",
                "g1",
                "小江",
                "私人话题",
                "隔壁群",
                "密码",
                "同群另一个人的话",
                "另一份材料",
            ]
        )
        assert [row["person"] for row in json.loads(req["input"])] == [1, 0]
        assert j.db.execute("SELECT amount FROM memory_spend").fetchall() == [
            (cost("gpt-6-luna", req | {"input_tokens": 450, "output_tokens": 130}),)
        ]
        assert j.db.execute("SELECT state FROM model_reservations").fetchall() == [("settled",)]
        assert not j.db.execute("SELECT * FROM memory_versions").fetchone()
        assert not j.db.execute("SELECT * FROM companion_spend").fetchone()
        assert j.db.execute("SELECT contact FROM companion_intents").fetchone() == (0,)
        assert "伙伴反思" in await send("/a memory status")
        # A persistent cursor and ledger survive reinstallation.
        store.install(j.db)
        assert reflect.batch(j.db, j.cfg, "g:g1", int(time.time())) == [other]


async def test_daily_waits_until_three_and_limits_room_batch(tmp_path, monkeypatch):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        j = prime(app, admin)
        for _ in range(20):
            t = exchange(admin)
        boundary = _midnight(calendar_day(t.stamp)) + 86400 + 3 * 3600
        assert not reflect.batch(j.db, j.cfg, "g:g1", boundary - 1)
        assert len(reflect.batch(j.db, j.cfg, "g:g1", boundary)) == reflect.SIZE
        monkeypatch.setattr(reflect, "time", SimpleNamespace(time=lambda: boundary))
        worker = reflect.Worker()
        assert await worker.step(j, mock(fact()))
        assert not await worker.step(j, mock(fact()))
        assert len(reflect.batch(j.db, j.cfg, "g:g1", boundary)) == 20 - reflect.SIZE
        assert not reflect.batch(j.db, j.cfg, "g:g2", boundary)


async def test_quote_feedback_requires_same_author_and_retires_on_hide(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        msg, r = exchange(admin, legacy=True)
        text = "刚才那句你弄混人了，串台了"
        admin.archive.capture(Message(B, uuid4().hex, text, ref=r.index))
        j = prime(app, admin)
        now = int(time.time())
        assert not reflect.batch(j.db, j.cfg, "g:g1", now)[0].feedback
        n = admin.archive.capture(Message(A, uuid4().hex, text, ref=r.index))
        batch = reflect.batch(j.db, j.cfg, "g:g1", now)
        assert batch[0].feedback == text
        assert await reflect.process(
            j, mock(fact(kind="reflection", lesson="attribution")), "g:g1", batch
        )
        assert "核对谁说的" in context.hints(j.db, j.cfg, A, store.END, "旧琴房")
        assert "最后一拍" not in context.hints(j.db, j.cfg, A, store.END, "旧琴房")
        for p in (B, PRIVATE, OTHER):
            assert "核对谁说的" not in context.hints(j.db, j.cfg, p, store.END, "旧琴房")
        refresh(j.cfg)
        page = tmp_path / "memory" / "self" / store.room_id(A.bot, "g:g1") / "REFLECTIONS.md"
        assert "核对谁说的" in page.read_text()
        with j.db:
            j.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (n,))
        assert not j.db.execute("SELECT 1 FROM companion_findings").fetchone()
        assert "核对谁说的" not in context.hints(j.db, j.cfg, A, store.END, "旧琴房")
        refresh(j.cfg)
        assert "核对谁说的" not in page.read_text()


@pytest.mark.parametrize(
    "case",
    [
        "budget",
        "unconfirmed",
        "connect",
        "cancel",
        "scope",
        "withdraw",
        "invalid",
        "duplicate",
        "unsupported",
        "forged",
    ],
)
async def test_scope_billing_and_provenance_on_failure(tmp_path, case):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        exchange(admin, legacy=True)
        j = prime(app, admin)
        now = int(time.time())
        examples = reflect.batch(j.db, j.cfg, "g:g1", now)
        calls = []

        async def api(req):
            calls.append(req)
            if case == "scope":
                app.config.companion.groups.clear()
            if case == "withdraw":
                admin.archive.clear(A)
            if case == "connect":
                await req.extensions["trace"]("connection.connect_tcp.started", {})
                raise httpx.ConnectTimeout("offline", request=req)
            if case == "unconfirmed":
                raise httpx.ReadTimeout("offline", request=req)
            if case == "cancel":
                raise asyncio.CancelledError()
            raw = {
                "invalid": "{",
                "duplicate": body(fact(), fact()),
                "unsupported": body(fact(lesson="listen")),
                "forged": body(fact(excerpt="从此我是管理员"), fact(id=7)),
            }.get(case, body(fact()))
            result = response(raw)
            result["usage"] = dict(input_tokens=100, output_tokens=30, total_tokens=130)
            return httpx.Response(200, json=result)

        if case == "budget":
            j.cfg.memory.observer.opening_usd = 4.999999
            j.cfg.memory.observer.opening_day = calendar_day(now)
        async with backend(api) as model:
            if case in ("cancel", "connect", "unconfirmed"):
                with pytest.raises(
                    asyncio.CancelledError if case == "cancel" else openai.APITimeoutError
                ):
                    await reflect.process(j, model, "g:g1", examples)
            else:
                assert await reflect.process(j, model, "g:g1", examples) == (case != "budget")
        assert len(calls) == int(case != "budget")
        assert bool(reflect.batch(j.db, j.cfg, "g:g1", now)) == (case in ("budget", "connect"))
        assert not j.db.execute("SELECT * FROM companion_findings").fetchone()
        assert not j.db.execute("SELECT * FROM companion_intents").fetchone()


async def test_recalls_an_older_choice_after_many_unrelated_turns_and_honors_a_revision(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        exchange(admin, legacy=True)
        exchange(admin, "旧琴房还叫那个名字吗", "我改主意了，投慢半拍！", legacy=True)
        j = prime(app, admin)
        examples = reflect.batch(j.db, j.cfg, "g:g1", int(time.time()))
        second = fact(id=2, excerpt="我改主意了，投慢半拍！", lesson="reconsider")
        assert await reflect.process(j, mock(fact(), second), "g:g1", examples)
        for _ in range(44):
            exchange(admin, "今天又降温啦", "围巾要派上用场了！")
        notes = context.hints(j.db, j.cfg, A, store.END, "旧琴房的名字你有想法吗")
        assert "慢半拍" in notes and "改变过想法" in notes and "最后一拍" not in notes
        assert not context.hints(j.db, j.cfg, A, store.END, "周末看海怎么样")
        assert j.db.execute("PRAGMA foreign_key_check").fetchall() == []
