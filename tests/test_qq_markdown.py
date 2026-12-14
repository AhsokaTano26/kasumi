"""Check exactly what QQ receives, with no network calls or real credentials."""

import json
from contextlib import asynccontextmanager

import httpx
import pytest

from kasumi.channels import qq
from kasumi.config import QQ
from kasumi.core.conversation import Message, Peer

TEXT = "## 今天的练习\n\n先听 **节拍**！\n\n- 调弦\n- 跟着节拍器弹\n\n[曲谱](https://example.com/a)"


@asynccontextmanager
async def client(*errors, enabled=True):
    calls, saved = [], []

    def respond(req):
        if req.url.path.endswith("getAppAccessToken"):
            return httpx.Response(200, json={"access_token": "offline", "expires_in": 3600})
        body = json.loads(req.content)
        calls.append((req.url.path, body))
        if req.url.path.endswith("/files"):
            return httpx.Response(200, json={"file_info": "upload"})
        if len(calls) <= len(errors):
            response = errors[len(calls) - 1]
            if isinstance(response, Exception):
                raise response
            return response
        return httpx.Response(200, json={"id": "sent", "ext_info": {"ref_idx": "QQIDX"}})

    cfg = QQ(app_id="123", secret="dummy", markdown=enabled)
    async with qq.QQClient(cfg, transport=httpx.MockTransport(respond)) as api:
        api.on_sent = lambda peer, receipt: saved.append(receipt)
        yield api, calls, saved


@pytest.mark.parametrize("group, path", [(None, "/v2/users/a"), ("room", "/v2/groups/room")])
async def test_qq_markdown_reply_preserves_reference_media_and_order(tmp_path, group, path):
    image = tmp_path / "pic.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nTEST")
    msg = Message(Peer("123", "a", group), "mid", "hi", seq=2, reference="idx", markdown=True)
    async with client() as (api, calls, saved):
        receipts = await api.send(msg, [TEXT, image, "加油！"])
    assert calls[0] == (
        path + "/messages",
        {
            "msg_type": 2,
            "msg_id": "mid",
            "msg_seq": 2,
            "message_reference": {"message_id": "idx"},
            "markdown": {"content": TEXT},
        },
    )
    assert calls[1][0] == path + "/files"
    assert calls[2][1] == {
        "msg_type": 7,
        "msg_id": "mid",
        "msg_seq": 3,
        "media": {"file_info": "upload"},
    }
    assert calls[3][1] == {
        "msg_type": 2,
        "msg_id": "mid",
        "msg_seq": 4,
        "markdown": {"content": "加油！"},
    }
    assert receipts == saved and len(saved) == 3 and saved[0].reference == "idx"


@pytest.mark.parametrize(
    "status, field, code",
    [
        (200, "err_code", 40034011),
        (400, "code", "40034124"),
        (403, "code", 304036),
        (403, "err_code", 50056),
        (200, "code", 40034127),
    ],
)
async def test_only_explicit_markdown_rejection_gets_one_plain_fallback(
    status, field, code, caplog
):
    rejected = httpx.Response(status, json={field: code, "message": "private reason"})
    msg = Message(Peer("123", "a"), "mid", "hi", seq=3, reference="idx", markdown=True)
    async with client(rejected) as (api, calls, saved):
        await api.send(msg, [TEXT])
    assert len(calls) == 2 and len(saved) == 1
    assert calls[0][1]["msg_type"] == 2 and calls[1][1]["msg_type"] == 0
    plain = calls[1][1]
    assert "markdown" not in plain and "节拍" in plain["content"] and "**" not in plain["content"]
    assert "https://example.com/a" in plain["content"]
    for key in ("msg_seq", "msg_id", "message_reference"):
        assert plain[key] == calls[0][1][key]
    assert "private reason" not in caplog.text and "节拍" not in caplog.text


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadTimeout("unknown"),
        httpx.Response(500, json={"code": 40034011}),
        httpx.Response(429, json={"code": 40034011}),
        httpx.Response(403, json={"code": 40034006}),
        httpx.Response(403, text="private reason"),
        httpx.Response(200, json={"code": 40054005}),
        httpx.Response(200, json={"code": 40034005}),
        httpx.Response(200, json={"code": 40054010}),
        httpx.Response(200, json={"code": 40034011, "err_code": 40034006}),
    ],
)
async def test_ambiguous_or_non_format_failures_never_send_a_second_message(failure):
    async with client(failure) as (api, calls, saved):
        with pytest.raises((qq.QQError, httpx.ReadTimeout)):
            await api.send(Message(Peer("123", "a"), "mid", "", markdown=True), [TEXT])
    assert len(calls) == 1 and not saved


async def test_disabling_markdown_and_operational_messages_use_plain_text():
    async with client(enabled=False) as (api, calls, _):
        await api.send(Message(Peer("123", "a"), "mid", "", markdown=True), ["**你好**"])
    assert calls[0][1]["msg_type"] == 0 and calls[0][1]["content"] == "你好"
    async with client() as (api, calls, _):
        await api.send(Message(Peer("123", "a"), "mid", "/a status"), ["**字面**"])
    assert calls[0][1]["msg_type"] == 0 and calls[0][1]["content"] == "**字面**"


@pytest.mark.parametrize(
    "unsafe",
    [
        "<qqbot-at-everyone />",
        '<qqbot-at-user id="123" />',
        "<@all>",
        "<@123>",
        "[操作](mqqapi://aio/inlinecmd?command=x)",
        "![图片](https://example.org/pixel)",
        "[操作][x]\n\n[x]: mqqapi://action",
        "[跳转](javascript:evil)",
        "[链接](https://user@example.com)",
        "&lt;qqbot-at-everyone /&gt;",
    ],
)
async def test_model_cannot_emit_qq_actions_mentions_or_remote_images(unsafe):
    async with client() as (api, calls, _):
        msg = Message(Peer("123", "a", "room"), "mid", "hi", markdown=True)
        await api.send(msg, ["答复 " + unsafe])
    assert len(calls) == 1
    body = calls[0][1]
    visible = body.get("content", "") + body.get("markdown", {}).get("content", "")
    assert "答复" in visible and "<qqbot-" not in visible and "<@" not in visible
    assert body["msg_type"] == 0 or unsafe not in visible


async def test_plain_fallback_failure_stops_after_one_retry_and_records_no_receipt():
    error = httpx.Response(400, json={"code": 40034011, "message": "private detail"})
    async with client(error, error) as (api, calls, saved):
        with pytest.raises(qq.QQError) as raised:
            await api.send(Message(Peer("123", "a"), "mid", "", markdown=True), [TEXT, "later"])
    assert [body["msg_type"] for _, body in calls] == [2, 0] and not saved
    assert "private detail" not in str(raised.value)


async def test_qq_markdown_keeps_code_literal_and_has_no_active_urls_in_fallback():
    async with client() as (api, calls, _):
        msg = Message(Peer("123", "a", "g"), "mid", "hi", markdown=True)
        await api.send(
            msg,
            [
                "```python\nprint(2 ** 3, 2 ** 4)\n```",
                "[按钮](mqqapi://test)",
                "&#33;[图](https://example.org/pixel)",
            ],
        )
    assert calls[0][1]["content"] == "print(2 ** 3, 2 ** 4)"
    assert calls[1][1]["content"] == "按钮"
    assert calls[2][1]["msg_type"] == 0


@pytest.mark.parametrize("enabled", [False, True])
async def test_multibubble_code_is_literal_and_repeat_keeps_the_original_text(tmp_path, enabled):
    from contextlib import closing

    from test_engine import ALICE, ControlledModel

    from kasumi.config import Chat, Settings
    from kasumi.core.engine import Engine
    from kasumi.core.sessions import Store

    async with client(enabled=enabled) as (api, calls, _):
        settings = Settings(
            home=tmp_path,
            qq=api.config,
            chat=Chat(debounce_ms=0, bubble_chars=64, bubble_delay_ms=0),
        )
        with closing(Store(settings.database, 16, 18000)) as state:
            app = Engine(settings, state, ControlledModel(), api)
            code = "print(2 ** 3, 2 ** 4)\n" * 6
            app.submit(Message(ALICE, "a", "示例\n```python\n" + code + "```"))
            await app.drain()
            app.submit(Message(ALICE, "b", "/a last"))
            await app.drain()
            await app.close()
        for mid in ("a", "b"):
            parts = [body for _, body in calls if body["msg_id"] == mid]
            assert 1 < len(parts) <= 4
            assert all(body["msg_type"] == 0 for body in parts)
            visible = "\n".join(body["content"] for body in parts)
            assert visible.count("2 ** 3, 2 ** 4") == 6 and "```" not in visible
