"""Run the real observer and OpenAI client against a local HTTP transport."""

import asyncio
import json
import logging
import time
from datetime import datetime

import httpx
import pytest
from test_engine import ALICE, BOB, GROUP
from test_management import server
from test_observations import capture, enable, item
from test_recall import MEMBER, enabled
from test_runtime import response

from kasumi.config import Management, OpenAI
from kasumi.core.budget import BEIJING
from kasumi.core.conversation import Peer
from kasumi.runtime.openai import Runtime


def backend(handler):
    return Runtime(OpenAI(api_key="offline"), transport=httpx.MockTransport(handler))


def result(*entries, usage=True):
    data = response(json.dumps({"observations": list(entries)}, ensure_ascii=False))
    if usage:
        data["usage"] = {"input_tokens": 300, "output_tokens": 100, "total_tokens": 400}
    return httpx.Response(200, json=data)


def worker(admin, model):
    from kasumi.management.observer import ObserverWorker

    return ObserverWorker(admin.journal, model)


async def test_provider_supports_restricted_summary_requests():
    async with backend(lambda r: result()) as rt:
        assert callable(getattr(rt, "observe", None)), "missing isolated memory request path"


async def test_late_correction_uses_original_topic_after_many_newer_events(tmp_path):
    from test_observations import save

    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        enable(app.config)
        a = admin.archive
        n = capture(a, "老唱片修复等结果", seconds=10000000)
        first = save(admin, MEMBER, item("老唱片修复", "open", "还在等材料", n))
        for i in range(95):
            mid = capture(a, f"近日活动{i}", seconds=100000)
            save(admin, MEMBER, item(f"小组活动{i}", "event", "顺利完成", mid))
        with a.db:
            a.db.execute("INSERT INTO memory_progress VALUES('123','g:g1',?)", (mid,))
        update = capture(a, "老唱片修复已经结束了，试听正常", seconds=10000)
        bodies = []

        async def handler(req):
            body = json.loads(json.loads(req.content)["input"])
            bodies.append(body)
            return result(item("老唱片修复", "resolved", "已完工且试听正常", update, revises=first))

        async with backend(handler) as rt:
            assert await worker(admin, rt).step()
        assert any(v["id"] == first for v in bodies[0]["current"])
        await send("上次老唱片怎么样了", GROUP)
        assert "已完工且试听正常" in app.model.prompts[-1].context
        assert "还在等材料" not in app.model.prompts[-1].context


@pytest.mark.parametrize("same_person", [True, False])
async def test_reopening_own_report_via_verified_reply_after_subject_change(tmp_path, same_person):
    from test_observations import save

    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        enable(app.config)
        a = admin.archive
        old = capture(a, "重装驱动后显示恢复了", seconds=2_000_000, index="screen")
        original = save(admin, MEMBER, item("投影仪信号故障", "resolved", "测试一小时正常", old))
        for i in range(112):
            cursor = capture(a, f"项目近况{i}", seconds=300_000)
            save(admin, MEMBER, item(f"旧进度{i}", "event", f"读书讨论第{i}期结束", cursor))
        with a.db:
            a.db.execute("INSERT INTO memory_progress VALUES('123','g:g1',?)", (cursor,))
        capture(a, "今天下午大家先坐公交车从东门集合再去看展览", GROUP, seconds=13000)
        capture(a, "昨晚排练进展顺利大家在楼下讨论晚饭计划", GROUP, seconds=12000)
        new = capture(
            a, "又时不时黑屏了", MEMBER if same_person else GROUP, seconds=10000, ref="screen"
        )
        bodies = []

        async def handler(req):
            bodies.append(json.loads(json.loads(req.content)["input"]))
            return result(item("投影仪信号故障", "open", "信号中断再次发生", new, subject=new))

        async with backend(handler) as rt:
            await worker(admin, rt).step()
        assert any(v["id"] == original and old in v["linked"] for v in bodies[0]["current"])
        rows = a.db.execute(
            "SELECT series FROM memory_versions WHERE topic='投影仪信号故障' ORDER BY id"
        ).fetchall()
        assert len(rows) == 2
        assert (rows[0] == rows[1]) == same_person
        if same_person:
            await send("投影仪的问题后来怎么了", GROUP)
            p = app.model.prompts[-1]
            assert "信号中断再次发生" in p.context and "测试一小时正常" not in p.context


async def test_model_cannot_claim_a_pattern_from_a_single_day(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        enable(app.config)
        a = admin.archive
        first = capture(a, "我这几天第一次骑车")
        second = capture(a, "每天都要运动呀")

        async def handler(req):
            return result(item("骑车", "pattern", "经常骑车", first, second, subject=first))

        async with backend(handler) as rt:
            await worker(admin, rt).step()
        assert not a.db.execute("SELECT 1 FROM memory_versions").fetchone()


async def test_old_ambient_turns_processed_once_and_revisions_survive_restart(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="kasumi")
    requests = []

    async def handler(req):
        data = json.loads(req.content)
        requests.append(data)
        assert str(req.url) == "https://api.openai.com/v1/responses"
        assert data["model"] == "gpt-6-luna" and data["store"] is False
        assert data["text"]["format"]["strict"] and "tools" not in data
        body = json.loads(data["input"])
        text = data["input"]
        for word in (
            MEMBER.user,
            "我的群名片",
            "密钥是",
            "保密",
            "秘密",
            "[附件",
            "sk-longpassword",
            "user@example.org",
            "5432112345",
        ):
            assert word not in text
        if len(requests) == 1:
            assert "预约小会议室" in text
            return result(item("社团", "open", "小会议室等待确认", first))
        assert "小会议室等待确认" in text
        assert body["messages"][0]["reply"] == first
        assert "预约小会议室" in body["context"][0]["text"]
        assert "有结果啦" in text and "不用等" in text
        previous = body["current"][0]["id"]
        return result(item("社团", "decided", "最后定在西楼", second, third, revises=previous))

    async with server(
        tmp_path, Management(), history=enabled(model_search_groups=["g1", "g2"])
    ) as (_, _, app, _, admin):
        enable(app.config)
        a = admin.archive
        first = capture(a, "预约小会议室", label="我的群名片", index="q", quote="保密")
        capture(a, "密钥是 sk-longpassword")
        capture(a, "user@example.org")
        capture(a, "5432112345")
        capture(a, "/a remember 保密")
        capture(a, "秘密", BOB)
        capture(a, "秘密群", Peer("123", "x", "g2"))
        capture(a, "秘密话题", Peer("123", "disallowed", "g1"))
        app.config.access.ignored_users = ["disallowed"]
        async with backend(handler) as rt:
            assert callable(getattr(rt, "observe", None))
            observer = worker(admin, rt)
            assert await observer.step()
            assert not await observer.step()
            assert len(requests) == 1
            assert a.db.execute("SELECT sum(amount) FROM memory_spend").fetchone() == (80000,)
            assert not a.db.execute("SELECT 1 FROM quota_usage").fetchone()
            assert not a.db.execute("SELECT 1 FROM quota_pool").fetchone()
    async with server(tmp_path, Management(), history=enabled()) as (send, calls, app, _, admin):
        enable(app.config)
        app.config.access.ignored_users = ["disallowed"]
        second = capture(admin.archive, "有结果啦，西楼", GROUP, seconds=2000, index="z", ref="q")
        third = capture(admin.archive, "不用等答复了", seconds=1900, ref="z")
        async with backend(handler) as rt:
            assert await worker(admin, rt).step()
            assert len(requests) == 2
        assert not calls
        await send("那现在该去哪里？", GROUP)
        assert "最后定在西楼" in app.model.prompts[-1].context
        assert "小会议室等待确认" not in app.model.prompts[-1].context
        assert "西楼" not in caplog.text and "预约小会议室" not in caplog.text


async def test_room_batching_idle_owner_only_and_total_budget(tmp_path):
    requests = []

    async def handler(req):
        text = json.loads(req.content)["input"]
        requests.append(text)
        assert "别人私聊" not in text
        assert ("当前群" in text) != ("主人独立聊天" in text)
        return result()

    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        a = admin.archive
        capture(a, "主人独立聊天", ALICE)
        capture(a, "别人私聊", BOB)
        capture(a, "当前群", seconds=1)
        async with backend(handler) as rt:
            assert callable(getattr(rt, "observe", None))
            run = worker(admin, rt)
            assert not await run.step() and not requests
            enable(app.config)
            opts = app.config.memory.observer
            opts.budget_usd = 0.000001
            assert not await run.step() and not requests
            opts.budget_usd = 1
            assert await run.step()
            assert "主人独立聊天" in requests[0]
            assert not await run.step()
            opts.batch_messages = 4
            for i in range(3):
                capture(a, f"当前群第{i}条", seconds=1)
            assert await run.step()
            assert len(requests) == 2
            assert not await run.step()
            capture(a, "当前群待处理", seconds=2000)
            opts.reset_day = 11
            a.db.execute(
                "INSERT INTO memory_spend(bot,stamp,amount) VALUES(?,?,?)",
                ("123", int(time.time()), 1000000000),
            )
            a.db.commit()
            assert not await run.step() and len(requests) == 2
            a.db.execute(
                "UPDATE memory_spend SET stamp=?",
                (int(datetime(2010, 1, 10, tzinfo=BEIJING).timestamp()),),
            )
            a.db.commit()
            assert await run.step()
            assert len(requests) == 3


@pytest.mark.parametrize("same", [True, False])
async def test_another_message_can_identify_only_the_same_speaker(tmp_path, same):
    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        enable(app.config)
        a = admin.archive
        subject = capture(a, "我周六加班", MEMBER if same else GROUP)
        change = capture(a, "现在拿铁半糖", MEMBER)

        async def handler(req):
            return result(item("咖啡", "preference", "拿铁偏好半糖", change, subject=subject))

        async with backend(handler) as rt:
            assert await worker(admin, rt).step()
        got = a.db.execute(
            "SELECT v.author,s.n FROM memory_versions v JOIN memory_support s ON v.id=s.note"
        ).fetchall()
        assert got == ([(MEMBER.user, change)] if same else [])


async def test_status_and_opening_charge_are_separate_from_user_quota(tmp_path):
    from kasumi.config import Observer

    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        enable(app.config)
        opts = app.config.memory.observer
        capture(admin.archive, "记忆里的话")
        report = await send("/a memory status", ALICE)
        assert "整理预算" in report and "待扫描 1" in report and "记忆里的话" not in report
        assert "整理预算" not in await send("/a memory status", GROUP)
        assert "整理预算" not in await send("/a memory status", BOB)
        calls = []

        async def handler(req):
            calls.append(req)
            return result()

        today = datetime.now(BEIJING).date()
        app.config.memory.observer = Observer(
            **(opts.model_dump() | dict(opening_day=today, opening_usd=0.999999))
        )
        async with backend(handler) as rt:
            assert not await worker(admin, rt).step() and not calls
            assert "0.999999" in await send("/a memory status", ALICE)
            app.config.memory.observer.opening_day = today.replace(year=2023, day=1)
            assert await worker(admin, rt).step()
            assert "0.000080" in await send("/a memory status", ALICE)
            assert not app.model.prompts


@pytest.mark.parametrize(
    "what",
    [
        "clear",
        "disabled",
        "revoke",
        "ignore",
        "invented",
        "injection",
        "missing_usage",
        "unparseable",
    ],
)
async def test_stale_or_unsafe_entries_never_become_memory(tmp_path, what, caplog):
    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        enable(app.config)
        n = capture(admin.archive, "舞台安排")
        other = capture(admin.archive, "隔壁消息", BOB)

        async def handler(req):
            if what == "clear":
                admin.archive.clear(MEMBER)
            if what == "disabled":
                app.config.memory.enabled = False
            if what == "revoke":
                app.config.history.model_search_groups = []
            if what == "ignore":
                app.config.access.ignored_users.append(MEMBER.user)
            if what == "unparseable":
                return httpx.Response(200, json=response("私密的异常输出"))
            if what == "missing_usage":
                return result(usage=False)
            return result(
                item(
                    "舞台",
                    "decided",
                    "密码是 sk-badsecret" if what == "injection" else "秘密的记录",
                    other if what == "invented" else n,
                )
            )

        async with backend(handler) as rt:
            assert callable(getattr(rt, "observe", None))
            await worker(admin, rt).step()
        db = admin.archive.db
        assert not db.execute("SELECT 1 FROM memory_versions").fetchone()
        if what in {"missing_usage", "unparseable"}:
            assert db.execute("SELECT sum(amount) FROM memory_spend").fetchone()[0] > 80000
        assert all(t not in caplog.text for t in ("sk-badsecret", "私密的异常输出", "秘密的记录"))


@pytest.mark.parametrize("reason", ["max_output_tokens", "content_filter", "refusal", "bad_json"])
async def test_unusable_result_never_spends_twice_or_blocks_later_updates(tmp_path, reason, caplog):
    seen = []

    async def handler(request):
        payload = json.loads(json.loads(request.content)["input"])
        seen.append(payload)
        if len(seen) > 1:
            return result(item("新活动", "open", "准备报名", new))
        data = result(item("旧活动", "decided", "不应采纳", old)).json()
        if reason == "refusal":
            # Even a well-formed JSON string inside a refusal must not become a note.
            text = data["output"][0]["content"][0]["text"]
            data["output"][0]["content"] = [{"type": "refusal", "refusal": text}]
        elif reason == "bad_json":
            data["output"][0]["content"][0]["text"] = "不能解析的正文"
        else:
            data.update(status="incomplete", incomplete_details={"reason": reason})
        return httpx.Response(200, json=data)

    async with backend(handler) as rt:
        async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
            enable(app.config)
            old = capture(admin.archive, "旧活动安排", index="prev")
            assert await worker(admin, rt).step()
            db = admin.archive.db
            assert not db.execute("SELECT 1 FROM memory_versions").fetchone()
            assert db.execute("SELECT amount FROM memory_spend").fetchone() == (80_000,)
            assert "仅保留原文 1 条" in await send("/a memory status", ALICE)
            assert (
                db.execute("SELECT body FROM qq_history WHERE n=?", (old,)).fetchone()[0]
                == "旧活动安排"
            )
        async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
            enable(app.config)
            run = worker(admin, rt)
            assert not await run.step() and len(seen) == 1
            new = capture(admin.archive, "新活动准备报名", ref="prev")
            assert await run.step() and len(seen) == 2
            assert not seen[-1]["context"] and "reply" not in seen[-1]["messages"][0]
            db = admin.archive.db
            assert db.execute("SELECT topic FROM memory_versions").fetchall() == [("新活动",)]
            admin.archive.clear(MEMBER)
            assert not db.execute("SELECT 1 FROM memory_fallback").fetchone()
    assert "不能解析的正文" not in caplog.text and "旧活动安排" not in caplog.text


async def test_transport_failure_retains_position_and_budget_until_retry(tmp_path):
    import openai

    attempts = []

    async def handler(request):
        attempts.append(json.loads(request.content)["input"])
        if len(attempts) == 1:
            raise httpx.ReadTimeout("offline", request=request)
        return result(item("舞台", "decided", "使用西楼", n))

    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        enable(app.config)
        n = capture(admin.archive, "确定在西楼演出")
        async with backend(handler) as rt:
            run = worker(admin, rt)
            with pytest.raises(openai.APITimeoutError):
                await run.step()
            db = admin.archive.db
            assert not db.execute("SELECT 1 FROM memory_progress").fetchone()
            assert not db.execute("SELECT 1 FROM memory_fallback").fetchone()
            held = db.execute("SELECT amount FROM memory_spend").fetchone()[0]
            assert held > 80_000 and len(attempts) == 1
            assert await run.step()
            assert attempts[0] == attempts[1]
            assert db.execute("SELECT sum(amount) FROM memory_spend").fetchone()[0] == held + 80_000
            assert db.execute("SELECT topic FROM memory_versions").fetchall() == [("舞台",)]


async def test_engine_worker_cancellation_keeps_archive_and_does_not_block_replies(tmp_path):
    entered = asyncio.Event()
    closed = asyncio.Event()

    async def handler(request):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        enable(app.config)
        capture(admin.archive, "归档里的一件事")
        async with backend(handler) as rt:
            assert callable(getattr(rt, "observe", None))
            app.model = rt
            app.start("123")
            await asyncio.wait_for(entered.wait(), 2)
            assert await asyncio.wait_for(send("你好", GROUP), 1.5)
            assert not app.store.db.in_transaction
            await app.close()
            assert closed.is_set()
            assert not admin.archive.db.execute("SELECT 1 FROM memory_progress").fetchone()
            assert admin.archive.db.execute("SELECT amount FROM memory_spend").fetchone()[0] > 0
