import re
from contextlib import closing

import pytest
from test_cli import cli
from test_engine import ALICE, running

from kasumi.config import Access
from kasumi.core.sessions import Store


async def test_auto_wake_waits_for_idle_and_hands_off_only_once(tmp_path):
    async with running(tmp_path, access=Access(owners=["alice"])) as (
        send,
        app,
        model,
        chat,
        store,
    ):
        send("slow")
        await model.started.wait()
        mid = send("/a bg 标题 || 备选")
        await chat.wait_for(1)
        await app.workers.wait()
        assert len(chat.messages) == 1 and len(model.prompts) == 3
        model.release.set()
        await app.drain()
        await app.workers.wait()
        parts = [parts[0] for msg, parts in chat.messages if msg == mid]
        assert len(parts) == 2 and "答 标题" in parts[1] and "答 备选" in parts[1]
        send("接上刚才的任务")
        await app.drain()
        assert "答 标题" in model.prompts[-1].context
        send("下一轮")
        await app.drain()
        assert "答 标题" not in model.prompts[-1].context
    async with running(tmp_path, access=Access(owners=["alice"])) as (_, app, model, chat, _):
        app.start("123")
        await app.workers.wait()
        assert not chat.messages


async def test_ambiguous_notification_is_not_repeated_and_keeps_result(tmp_path):
    attempts = []
    async with running(tmp_path, access=Access(owners=["alice"])) as (
        send,
        app,
        model,
        chat,
        store,
    ):
        original = chat.send

        async def flaky(msg, parts):
            if msg.seq == 2:
                attempts.append(msg)
                raise TimeoutError()
            await original(msg, parts)

        chat.send = flaky
        mid = send("/a bg 会场")
        await app.drain()
        await app.workers.wait()
        batch = re.search(r"[a-f0-9]{12}", chat.answer(mid)[0])[0]
        assert len(attempts) == 1
        assert "送达未知" in store.background.detail(ALICE, batch)
    async with running(tmp_path, access=Access(owners=["alice"])) as (_, app, model, chat, store):
        app.start("123")
        await app.workers.wait()
        assert not chat.messages and "答 会场" in store.background.detail(ALICE, batch)


@pytest.mark.parametrize("opt_in", [False, True])
async def test_delayed_recovery_expired_reply_falls_back_to_pull_or_opted_in_push(tmp_path, opt_in):
    async with running(tmp_path, access=Access(owners=["alice"])) as (
        send,
        app,
        model,
        chat,
        store,
    ):
        mid = send("/a after 2h 复盘")
        await app.drain()
        await app.workers.wait()
        assert not model.prompts
        batch = re.search(r"[a-f0-9]{12}", chat.answer(mid)[0])[0]
        store.db.execute("UPDATE job_groups SET created=created-7201,due=due-7201")
        store.db.commit()
    async with running(tmp_path, access=Access(owners=["alice"])) as (_, app, model, chat, store):
        pushes = []

        async def push(peer, text):
            pushes.append((peer, text))

        chat.push = push
        app.config.background.active_notifications = opt_in
        app.start("123")
        await app.workers.wait()
        assert [p.text for p in model.prompts] == ["复盘"]
        assert bool(pushes) == opt_in and not chat.messages
        assert "答 复盘" in store.background.detail(ALICE, batch)
        if pushes:
            assert pushes[0][0] == ALICE and "答 复盘" in pushes[0][1]


def test_local_external_wake_cli_is_scoped_and_does_not_require_secrets(tmp_path):
    (tmp_path / "kasumi.toml").write_text('[qq]\napp_id="123"\n[access]\nowners=["alice"]')
    bad = cli(tmp_path, "wake", "--user", "bob", "hello")
    assert bad.returncode != 0
    assert cli(tmp_path, "wake", "--after", "-1h", "hello").returncode != 0
    result = cli(tmp_path, "wake", "--after", "5m", "--user", "alice", "复核部署")
    assert result.returncode == 0, result.stderr
    assert "复核部署" not in result.stdout
    with closing(Store(tmp_path / "state/state/kasumi.sqlite3", 16, 4000)) as store:
        assert "定时" in store.background.listing(ALICE)
        assert not store.background.claim(ALICE)


async def test_external_job_waits_for_foreground_history_and_never_changes_sessions(tmp_path):
    async with running(tmp_path, access=Access(owners=["alice"])) as (
        send,
        app,
        model,
        chat,
        store,
    ):
        send("slow")
        await model.started.wait()
        sid = store.active(ALICE.key)
        store.background.submit(ALICE, sid, "", app.config.openai.model, ["review"], max_pending=3)
        app.start("123")
        await app.workers.wait()
        assert len(model.prompts) == 1
        model.release.set()
        await app.drain()
        await app.workers.wait()
        assert model.prompts[-1].history == [("slow", "答 slow")]
        assert store.active(ALICE.key) == sid


def test_wake_reserved_once_and_only_in_the_source_session(tmp_path):
    with (
        closing(Store(tmp_path / "store", 16, 8000)) as a,
        closing(Store(tmp_path / "store", 16, 8000)) as b,
    ):
        sid = a.active(ALICE.key)
        a.background.submit(ALICE, sid, "msg", "model", ["task"], max_pending=1)
        other = a.start(ALICE.key)
        a.background.finish(a.background.claim(ALICE), "original", False)
        event = b.background.pending(ALICE)
        assert event and a.reserve_wake(event)
        assert not b.reserve_wake(event)
        assert not b.background.pending(ALICE)
        assert not b.notes(ALICE.key, other)[1]
        assert len(b.notes(ALICE.key, sid)[1]) == 1
