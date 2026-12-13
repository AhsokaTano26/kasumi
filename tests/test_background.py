import re
from contextlib import closing
from dataclasses import replace

import pytest
from test_engine import ALICE, BOB, GROUP, running

from kasumi.config import Access
from kasumi.core.sessions import Store


def test_atomic_claim_leases_and_stale_write_protection(tmp_path):
    db = tmp_path / "kasumi.sqlite3"
    with closing(Store(db, 16, 4000)) as a, closing(Store(db, 16, 4000)) as b:
        one, two = a.background, b.background
        sid = a.active(ALICE.key)
        batch = one.submit(ALICE, sid, "m", "model", ["part"], max_pending=1)
        with pytest.raises(ValueError):
            two.submit(ALICE, sid, "m2", "model", ["other"], max_pending=1)
        assert not two.claim(BOB)
        job = one.claim(ALICE)
        assert job and not two.claim(ALICE)
        assert not two.finish(replace(job, token="old"), "unexpected", False)
        assert one.extend(job)
        b.db.execute("UPDATE job_parts SET lease=0")
        b.db.commit()
        newer = two.claim(ALICE)
        assert newer and newer.token != job.token
        assert not one.finish(job, "stale", False)
        assert two.finish(newer, "done", False)
        assert "done" in one.detail(ALICE, batch)
        assert "stale" not in one.detail(ALICE, batch)
        assert "done" not in one.detail(BOB, batch)
        assert not one.cancel(ALICE, batch)
        a.clear(ALICE.key)
        assert not two.listing(ALICE)


def test_expired_worker_retry_bound_and_retention(tmp_path):
    with closing(Store(tmp_path / "demo", 16, 4000)) as db:
        queue = db.background
        batch = queue.submit(ALICE, db.active(ALICE.key), "1", "model", ["one"], max_pending=3)
        for _ in range(2):
            assert queue.claim(ALICE)
            db.db.execute("UPDATE job_parts SET lease=0")
            db.db.commit()
        assert not queue.claim(ALICE)
        assert "失败" in queue.detail(ALICE, batch)
        assert not queue.retry(BOB, batch, max_pending=3)
        assert queue.retry(ALICE, batch, max_pending=3)
        assert queue.claim(ALICE)
        assert queue.cancel(ALICE, batch)
        assert "取消" in queue.detail(ALICE, batch)
        db.db.execute("UPDATE job_groups SET finished=1")
        db.db.commit()
        queue.purge(days=1)
        assert not queue.listing(ALICE)
        assert db.db.execute("SELECT COUNT(*) FROM job_parts").fetchone()[0] == 0


async def test_private_jobs_are_queued_in_parallel_and_independent_of_foreground(tmp_path):
    async with running(tmp_path, access=Access(owners=["alice"])) as (
        send,
        app,
        model,
        chat,
        store,
    ):
        for peer in (BOB, GROUP):
            send("/a bg hidden", peer)
        await app.drain()
        assert not model.prompts
        mid = send("/a bg slow || compose")
        await app.drain()
        await model.started.wait()
        batch = re.search(r"[a-f0-9]{12}", chat.answer(mid)[0])[0]
        send("/a new")
        send("foreground")
        await app.drain()
        assert any(p.text == "foreground" for p in model.prompts)
        assert any(p.text == "compose" for p in model.prompts)
        assert not model.cancelled.is_set()
        mid = send("/a jobs")
        guest = send("/a job " + batch, BOB)
        await app.drain()
        assert batch in chat.answer(mid)[0] and "compose" not in str(chat.answer(guest))
        model.release.set()
        await app.workers.wait()
        done = send("/a job " + batch)
        await app.drain()
        assert "答 slow" in str(chat.answer(done)) and "答 compose" in str(chat.answer(done))
        send("/a clear confirm")
        await app.drain()
        assert not store.background.listing(ALICE)


async def test_cancel_does_not_publish_even_if_provider_ignores_cancel(tmp_path):
    async with running(tmp_path, access=Access(owners=["alice"])) as (
        send,
        app,
        model,
        chat,
        store,
    ):
        mid = send("/a bg ignore cancel")
        await app.drain()
        await model.started.wait()
        batch = re.search(r"[a-f0-9]{12}", chat.answer(mid)[0])[0]
        send("/a job " + batch + " cancel")
        await app.drain()
        await app.workers.wait()
        assert model.cancelled.is_set()
        detail = store.background.detail(ALICE, batch)
        assert "已取消" in detail and "答 ignore cancel" not in detail


async def test_retry_only_failed_part_and_enforce_login_permissions_after_restart(tmp_path):
    async with running(tmp_path, access=Access(owners=["alice"])) as (
        send,
        app,
        model,
        chat,
        store,
    ):
        mid = send("/a bg failure || ok")
        await app.drain()
        await app.workers.wait()
        batch = re.search(r"[a-f0-9]{12}", chat.answer(mid)[0])[0]
        send(f"/a job {batch} retry")
        await app.drain()
        await app.workers.wait()
        assert [p.text for p in model.prompts].count("ok") == 1
        assert [p.text for p in model.prompts].count("failure") == 2
        store.background.submit(
            ALICE,
            store.active(ALICE.key),
            "m",
            app.config.openai.model,
            ["after restart"],
            max_pending=4,
        )
    async with running(tmp_path) as (_, app, model, chat, store):
        app.start("123")
        await app.workers.wait()
        assert not model.prompts
    async with running(tmp_path, access=Access(owners=["alice"])) as (_, app, model, chat, store):
        app.start("123")
        await app.workers.wait()
        assert any(p.text == "after restart" for p in model.prompts)


async def test_stop_requeues_on_shutdown_and_invalid_model_is_not_called(tmp_path):
    async with running(tmp_path, access=Access(owners=["alice"])) as (
        send,
        app,
        model,
        chat,
        store,
    ):
        send("/a bg slow")
        await app.drain()
        await model.started.wait()
    async with running(tmp_path, access=Access(owners=["alice"])) as (_, app, model, chat, store):
        gid = store.background.submit(
            ALICE, store.active(ALICE.key), "2", "disabled", ["secret"], max_pending=2
        )
        model.release.set()
        app.start("123")
        await app.workers.wait()
        assert [p.text for p in model.prompts] == ["slow"]
        assert "权限或模型" in store.background.detail(ALICE, gid)


async def test_background_validation_and_paged_result(tmp_path):
    async with running(tmp_path, access=Access(owners=["alice"])) as (
        send,
        app,
        model,
        chat,
        store,
    ):
        errors = [
            send("/a bg 1 || || 2"),
            send("/a bg 1 || 2 || 3 || 4 || 5"),
            send("/a bg a", images=("ok",)),
        ]
        await app.drain()
        assert all(chat.answer(mid) for mid in errors) and not model.prompts
        mid = send("/a bg " + "长" * 1000 + "收尾")
        await app.drain()
        await app.workers.wait()
        batch = re.search(r"[a-f0-9]{12}", chat.answer(mid)[0])[0]
        first = send(f"/a job {batch}")
        second = send(f"/a job {batch} 2")
        await app.drain()
        assert "收尾" not in str(chat.answer(first)) and "收尾" in str(chat.answer(second))


async def test_jobs_retrieve_same_private_notes_and_compaction_without_consuming_foreground_notes(
    tmp_path,
):
    async with running(tmp_path, access=Access(owners=["alice"])) as (
        send,
        app,
        model,
        chat,
        store,
    ):
        sid = store.active(ALICE.key)
        store.turns = 1
        store.save(ALICE.key, sid, "旧问题", "春季安排", summary_chars=500)
        store.save(ALICE.key, sid, "最近提问", "回答", summary_chars=500)
        store.memory.command(ALICE.key, "remember", "排练在周四")
        store.memory.command(BOB.key, "remember", "其他人备注")
        with store.db:
            store._handoff(ALICE.key, sid, "待前台处理")
        send("/a bg 排练时间")
        await app.settle()
        prompt = model.prompts[-1]
        assert "排练在周四" in prompt.context and "春季安排" in prompt.context
        assert "其他人备注" not in prompt.context and "待前台处理" not in prompt.context
        assert prompt.history == [("最近提问", "回答")]
        assert "待前台处理" in store.notes(ALICE.key, sid)[1]
        app.config.memory.enabled = False
        send("/a bg 排练时间")
        await app.settle()
        assert not model.prompts[-1].context


def test_lease_heartbeat_preserves_real_tool_progress(tmp_path):
    with closing(Store(tmp_path / "jobs", 2, 500)) as store:
        queue = store.background
        batch = queue.submit(ALICE, store.active(ALICE.key), "m", "model", ["问题"], max_pending=1)
        task = queue.claim(ALICE)
        assert queue.extend(task, "读取文档") and queue.extend(task)
        assert "读取文档" in queue.detail(ALICE, batch)
