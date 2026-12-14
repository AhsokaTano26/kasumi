import asyncio
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from test_engine import ALICE, GROUP, running

from kasumi import notice, service
from kasumi.channels.qq import QQClient
from kasumi.config import QQ, Access, Settings
from kasumi.core.conversation import Message, Receipt

SUCCESS = "⭐ 星光落回琴弦，香橙重新上线啦！我们从刚才那一拍接着唱吧♪"


@pytest.fixture
def cfg(tmp_path):
    return Settings(home=tmp_path, qq=QQ(app_id="123"), access=Access(owners=["alice"]))


def request(peer=GROUP):
    return notice.Ticket.from_message(
        Message(peer, "owner-command", "private-text", index="msg-index", quote="secret-quote")
    )


async def test_fixed_notice_is_one_shot_in_the_original_group_after_ready(tmp_path, monkeypatch):
    async with running(tmp_path, access=Access(owners=["alice"])) as (_, app, model, chat, _):
        app.config.qq.app_id = "123"
        sent = []
        delivered = asyncio.Event()

        async def deliver(message, parts):
            sent.append((message, parts))
            delivered.set()
            return [Receipt("sent")]

        monkeypatch.setattr(chat, "send", deliver)
        monkeypatch.setattr(service, "CONTROL_INTERVAL", 0.01)
        monkeypatch.setattr(service, "HEARTBEAT_SECONDS", 0.04)
        health = service.Health(app.config)
        health.launch = uuid4().hex
        gateway = SimpleNamespace(ready=False)
        with health.exclusive():
            path = notice.publish(app.config, health.instance, request(), "ready")
            assert path.stat().st_mode & 0o077 == 0
            assert "private-text" not in path.read_text() and "secret-quote" not in path.read_text()
            watch = asyncio.create_task(health.watch(app, gateway, parent=asyncio.current_task()))
            try:
                await asyncio.sleep(0.09)
                assert path.exists() and not sent
                gateway.ready = True
                await asyncio.wait_for(delivered.wait(), timeout=1)
                gateway.ready = False
                await asyncio.sleep(0.08)
                gateway.ready = True
                await asyncio.sleep(0.1)
                [(message, parts)] = sent
                assert message.peer == GROUP and message.id == "owner-command"
                assert message.index == "msg-index" and message.seq == 2
                assert parts == [SUCCESS]
                assert not path.exists() and not model.prompts
            finally:
                watch.cancel()
                await asyncio.gather(watch, return_exceptions=True)


@pytest.mark.parametrize("reason", ["other-app", "revoked", "denied", "expired", "bad", "link"])
def test_notice_requires_valid_recent_ticket_and_current_permission(cfg, reason):
    key = uuid4().hex
    ticket = request()
    if reason == "expired":
        ticket = ticket.model_copy(update={"issued": int(time.time()) - 3600})
    path = notice.publish(cfg, key, ticket, "ready")
    if reason == "other-app":
        cfg.qq.app_id = "456"
    elif reason == "revoked":
        cfg.access.owners = []
    elif reason == "denied":
        cfg.access.allowed_groups = ["g2"]
    elif reason == "bad":
        path.write_text(path.read_text().replace("ready", "injected"))
    elif reason == "link":
        other = path.with_suffix(".other")
        os.replace(path, other)
        path.symlink_to(other)
    assert notice.claim(cfg, key) is None
    if reason == "link":
        assert other.is_file()


def test_no_broadcast_for_private_restart_or_replay_by_other_instances(cfg):
    key = uuid4().hex
    assert notice.publish(cfg, key, request(ALICE), "ready") is None
    assert notice.claim(cfg, key) is None
    for result in ("recovered", "failed"):
        notice.publish(cfg, key, request(), result)
        assert notice.claim(cfg, uuid4().hex) is None
        message, text = notice.claim(cfg, key)
        assert "重新上线" not in text and message.peer == GROUP
        assert notice.claim(cfg, key) is None


@pytest.mark.parametrize("markdown", [True, False])
async def test_group_restart_uses_the_same_words_on_both_qq_message_types(cfg, markdown):
    cfg.qq.markdown = markdown
    cfg.qq.quote_replies = True
    key = uuid4().hex
    notice.publish(cfg, key, request(), "ready")
    async with QQClient(cfg.qq) as api:
        api._request = AsyncMock(return_value={"id": "confirmed"})
        await notice.deliver(api, *notice.claim(cfg, key))
        api._request.assert_awaited_once()
        path, payload = api._request.await_args.args
        assert path == "/v2/groups/g1/messages"
        assert payload["msg_id"] == "owner-command" and payload["msg_seq"] == 2
        assert payload["message_reference"] == {"message_id": "msg-index"}
        assert payload["msg_type"] == (2 if markdown else 0)
        assert payload.get("markdown", payload)["content"] == SUCCESS


async def test_failed_delivery_is_logged_without_retry_or_private_content(cfg, caplog):
    key = uuid4().hex
    notice.publish(cfg, key, request(), "ready")

    async def rejected(*args):
        raise OSError("private error detail")

    await notice.deliver(SimpleNamespace(send=rejected), *notice.claim(cfg, key))
    assert "未确认" in caplog.text and "private" not in caplog.text
    assert notice.claim(cfg, key) is None
