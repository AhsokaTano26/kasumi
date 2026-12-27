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

    from kasumi.config import Access, Chat, Settings
    from kasumi.core.engine import Engine
    from kasumi.core.sessions import Store

    async with client(enabled=enabled) as (api, calls, _):
        settings = Settings(
            home=tmp_path,
            qq=api.config,
            access=Access(owners=[ALICE.user]),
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


async def test_long_rich_answer_with_text_diagrams_keeps_markdown_for_all_bubbles(tmp_path):
    from test_engine import GROUP
    from test_management import server

    text = (
        "# 示例\n\n**第一段**\n"
        + "段落" * 260
        + "\n```text\nA -> B\nB -> C\n```\n\n## 第二段\n\n"
        + "```text\nA -> C\n```\n\n最后看 `value` 和 [1]，当 x < 5 时取 **小值**。"
        + "最后" * 270
    )
    async with server(tmp_path) as (_, calls, app, _, _):
        app.config.chat.bubble_delay_ms = 0
        app.config.chat.bubble_chars = 500
        app.submit(Message(GROUP, "initial", text))
        await app.drain()
        app.submit(Message(GROUP, "again", "/a last"))
        await app.drain()
    for mid in ("initial", "again"):
        sent = [b for _, _, b in calls if b and b.get("msg_id") == mid]
        assert len(sent) >= 3 and all(b["msg_type"] == 2 for b in sent)
        visible = "".join(b["markdown"]["content"] for b in sent)
        assert "**小值**" in visible and "**第一段**" in visible
        assert "> A -> B" in visible and "> A -> C" in visible
        assert "`" not in visible and "value" in visible and "＜ 5" in visible


async def test_program_code_is_literal_but_surrounding_rich_text_is_markdown(tmp_path):
    from test_engine import GROUP
    from test_management import server

    text = "**计算方法**\n```python\nprint(2 ** 3, 2 ** 4)\n```\n\n## 结果\n8 和 16"
    async with server(tmp_path) as (_, calls, app, _, _):
        app.config.chat.bubble_delay_ms = 0
        app.submit(Message(GROUP, "mixed", text))
        await app.drain()
    parts = [b for _, _, b in calls if b and b.get("msg_id") == "mixed"]
    assert [b["msg_type"] for b in parts] == [2, 0, 2]
    assert "**计算方法**" in parts[0]["markdown"]["content"]
    assert parts[1]["content"] == "print(2 ** 3, 2 ** 4)"
    assert parts[2]["markdown"]["content"].startswith("## 结果")


@pytest.mark.parametrize(
    "example",
    [
        "**步骤**\n先用 `uv run kasumi`，再看 [INFO] 的输出",
        "**第一条** [1] 看这里 [原文](https://example.org/abc)",
        "**限定范围** x < 2 &amp; y > 0",
        "### 今日安排\n\n- 第一步\n- 第二步",
        "参考 <https://example.org/abc> 和 **重点**",
    ],
)
async def test_convert_routine_formatting_instead_of_disabling_the_entire_bubble(example):
    msg = Message(Peer("123", "a"), "m", "q", markdown=True)
    async with client() as (api, calls, _):
        await api.send(msg, [example])
        assert calls[0][1]["msg_type"] == 2
        body = calls[0][1]["markdown"]["content"]
        assert "`" not in body and "###" not in body
        if "原文" in example:
            assert "[原文](https://example.org/abc)" in body


async def test_downgrade_logs_reason_only_and_strips_residual_formatting(caplog):
    msg = Message(Peer("123", "a"), "m", "q", markdown=True, log_id="#8")
    async with client(httpx.Response(400, json={"code": 40034124})) as (api, calls, _):
        await api.send(msg, ["## 私密标题\n\n> **仅供参考**\n\n- `示例`"])
        assert [b["msg_type"] for _, b in calls] == [2, 0]
        text = calls[-1][1]["content"]
        assert "仅供参考" in text and not any(s in text for s in ("**", "##", "`", "> "))
    assert "40034124" in caplog.text and "#8" in caplog.text and "私密标题" not in caplog.text
