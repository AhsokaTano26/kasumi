"""Public terminal diagnostics must not expose QQ or provider payloads."""

import logging
import os
import re
import subprocess
import sys
from dataclasses import replace

import httpx
import pytest
from test_engine import running

from kasumi.channels.gateway import Gateway
from kasumi.channels.qq import QQClient, QQHTTPError, decode
from kasumi.config import QQ, Access, Chat, ConfigError, load
from kasumi.core.conversation import Message, Peer
from kasumi.runtime import ModelError


@pytest.mark.parametrize(
    "code,visible",
    [
        (40023, True),
        ("123456", True),
        ("private-code", False),
        ("123456789", False),
        ("１２３", False),
        (None, False),
    ],
)
async def test_qq_http_error_preserves_only_a_bounded_numeric_service_code(code, visible, caplog):
    caplog.set_level(logging.WARNING, logger="kasumi")

    def handler(req):
        if req.url.path.endswith("getAppAccessToken"):
            return httpx.Response(200, json={"access_token": "private-token", "expires_in": 300})
        return httpx.Response(400, json={"err_code": code, "message": "private-response"})

    async with QQClient(QQ_CONFIG, transport=httpx.MockTransport(handler)) as api:
        dm = Message(Peer(QQ_CONFIG.app_id, "private-user"), "private-mid", "private-input")
        with pytest.raises(QQHTTPError):
            await api.send(dm, ["private-text"])
    assert "HTTP 400" in caplog.text and "private-" not in caplog.text
    assert ("QQ错误码=" in caplog.text) == visible
    if visible:
        assert f"QQ错误码={code}" in caplog.text


def test_log_level_default_file_and_environment(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    env = {"KASUMI_HOME": str(tmp_path)}
    assert load(env=env).service.log_level == "INFO"
    (tmp_path / "kasumi.toml").write_text('[service]\nlog_level = "warning"\n')
    assert load(env=env).service.log_level == "WARNING"
    assert load(env={**env, "KASUMI_LOG_LEVEL": "debug"}).service.log_level == "DEBUG"
    with pytest.raises(ConfigError, match="service.log_level") as exc:
        load(env={**env, "KASUMI_LOG_LEVEL": "private-value"})
    assert "private-value" not in str(exc.value)


@pytest.mark.parametrize(
    "level, args, expected",
    [
        ("", [], "INFO"),
        ("warning", [], "WARNING"),
        ("error", ["--log-level", "debug"], "DEBUG"),
    ],
)
def test_cli_log_levels_only_expose_kasumi_diagnostics_on_stderr(tmp_path, level, args, expected):
    script = """
import logging, sys
from kasumi.cli import main
sys.argv = ["kasumi", "--check", *sys.argv[1:], "run"]
assert main() == 0
for name in ("kasumi.example", "openai", "httpx", "websockets", "asyncio"):
    for priority in ("DEBUG", "INFO", "WARNING"):
        logging.getLogger(name).log(getattr(logging, priority), "probe-%s-%s", name, priority)
"""
    env = {
        "PATH": os.environ["PATH"],
        "KASUMI_HOME": str(tmp_path),
        "QQ_BOT_ID": "42",
        "QQ_BOT_SECRET": "private-qq",
        "OPENAI_API_KEY": "private-key",
        "KASUMI_LOG_LEVEL": level,
    }
    p = subprocess.run(
        [sys.executable, "-c", script, *args],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )
    assert f"日志等级 {expected}" in p.stdout
    assert "整轮超时 60s" in p.stdout and "临时重试 0" in p.stdout
    assert "建连上限 8s" in p.stdout and "建连重试 1 次" in p.stdout
    assert "probe-" not in p.stdout and "private-" not in p.stderr + p.stdout
    for priority in ("DEBUG", "INFO", "WARNING"):
        assert (f"probe-kasumi.example-{priority}" in p.stderr) == (
            getattr(logging, priority) >= getattr(logging, expected)
        )
    for name in ("openai", "httpx", "websockets", "asyncio"):
        assert f"probe-{name}-DEBUG" not in p.stderr and f"probe-{name}-INFO" not in p.stderr


QQ_CONFIG = QQ(app_id="123456789", secret="private-secret", stream_private=True)


def group_frame(**fields):
    data = {
        "id": "private-message",
        "author": {"member_openid": "private-user", "member_nickname": "private-nickname"},
        "group_openid": "private-room",
        "content": "<@private-bot> private-body",
        "mentions": [{"member_openid": "private-bot", "is_you": True}],
        "message_scene": {"ext": ["auth_token=private-token"]},
    }
    return {"op": 0, "t": "GROUP_MESSAGE_CREATE", "d": {**data, **fields}}


async def test_gateway_reports_direct_and_filtered_events_without_payloads(caplog):
    caplog.set_level(logging.DEBUG, logger="kasumi")
    messages = []
    async with QQClient(QQ_CONFIG) as api:
        gateway = Gateway(api, messages.append)
        gateway._dispatch(group_frame())
        gateway._dispatch(group_frame(mentions=[]))
        gateway._dispatch(group_frame(author={"bot": True}))
        gateway._dispatch(group_frame(id=None))
        gateway._dispatch({"op": 0, "t": "private-other-event"})
        gateway._dispatch(
            {
                "op": 0,
                "t": "C2C_MESSAGE_CREATE",
                "d": {
                    "author": {"user_openid": "private-user"},
                    "id": "private-id",
                    "content": "private-dm",
                },
            }
        )
    assert len(messages) == 2
    assert caplog.text.count("收到消息") == 5
    assert "GROUP_MESSAGE_CREATE" in caplog.text and "C2C_MESSAGE_CREATE" in caplog.text
    assert "直接 @" in caplog.text and "私聊" in caplog.text
    assert "full_groups" in caplog.text and "机器人发言" in caplog.text
    assert "消息字段无效" in caplog.text
    assert "private-" not in caplog.text and QQ_CONFIG.app_id not in caplog.text


async def test_progress_and_failure_are_identifiable_without_logging_the_notice(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="kasumi")
    async with running(tmp_path) as (_, engine, model, channel, _):
        engine.config.chat.progress_seconds = 0.01
        engine.config.chat.max_bubbles = 2

        async def generate(request):
            await channel.wait_for(1)
            raise ModelError("private-error")

        model.generate = generate
        msg = decode(QQ_CONFIG.app_id, group_frame())
        engine.submit(msg)
        await engine.drain()
        assert len(channel.messages) == 2 and channel.messages[1][1] == ["private-error"]
    assert f"发送进度提示 {msg.log_id} seq=1" in caplog.text
    assert f"发送模型错误提示 {msg.log_id} seq=2" in caplog.text
    assert "private-" not in caplog.text


async def test_engine_reports_local_rejections_without_changing_delivery(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="kasumi")
    async with running(
        tmp_path,
        access=Access(ignored_users=["blocked"]),
        chat=Chat(debounce_ms=0, group_repeat_limit=1, max_per_minute=2),
    ) as (_, engine, model, channel, _):
        for fields in (
            {"author": {"member_openid": "blocked"}},
            {},
            {},
            {"id": "second"},
            {"id": "third"},
        ):
            engine.submit(decode(QQ_CONFIG.app_id, group_frame(**fields)))
        engine.submit(
            decode(
                QQ_CONFIG.app_id,
                group_frame(mentions=[], content="/a status"),
                full_groups=["private-room"],
            )
        )
        await engine.drain()
        assert len(channel.messages) == len(model.prompts) == 1
    for reason in ("忽略名单", "重复消息", "重复发言", "频率上限", "群命令未直接 @"):
        assert reason in caplog.text
    assert "private-" not in caplog.text and "blocked" not in caplog.text


async def test_delivery_logs_only_confirmed_bubbles_stream_end_and_push(caplog):
    caplog.set_level(logging.DEBUG, logger="kasumi")
    results = iter(
        [
            (400, {"code": 50055}),
            (200, {"id": "private-text"}),
            (200, {"id": "private-stream"}),
            (200, {"id": "private-final"}),
            (200, {"id": "private-push"}),
            (200, {}),
            (502, {"message": "private-reason"}),
        ]
    )

    def handler(req):
        if req.url.path.endswith("getAppAccessToken"):
            return httpx.Response(200, json={"access_token": "private-token", "expires_in": 300})
        if req.url.path.endswith("/info"):
            return httpx.Response(200, json={"allow_proactive_msg": True})
        status, body = next(results)
        return httpx.Response(status, json=body)

    async with QQClient(QQ_CONFIG, transport=httpx.MockTransport(handler)) as api:
        msg = decode(QQ_CONFIG.app_id, group_frame())
        await api.send(replace(msg, markdown=True), ["**private-output**"])
        dm = Message(Peer(QQ_CONFIG.app_id, "private-dm"), "private-mid", "private-input")
        stream = api.open_stream(dm)
        await stream.write("private-fragment")
        assert caplog.text.count("发送成功") == 1
        await stream.write("private-final", final=True)
        await api.push(dm.peer, "private-push")
        await api.send(dm, ["private-unconfirmed"])
        with pytest.raises(QQHTTPError):
            await api.send(dm, ["private-failed"])
    trace = re.search(r"收到消息 (#\d+)", caplog.text)[1]
    assert caplog.text.count("发送成功") == 3
    assert f"发送成功 {trace} 群聊 文本" in caplog.text
    assert "私聊 流式" in caplog.text and "主动推送" in caplog.text
    assert "发送未确认" in caplog.text and "502" in caplog.text
    assert "private-" not in caplog.text and QQ_CONFIG.app_id not in caplog.text
