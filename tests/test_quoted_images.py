"""QQ may flatten a quoted forward into attachment rows inside msg_elements."""

import asyncio
import base64
import hashlib
import json
import logging
import time
from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest
from test_engine import ControlledModel, LocalChat
from test_full_history import ambient
from test_management import server
from test_runtime import response

from kasumi.channels.gateway import Gateway
from kasumi.channels.qq import QQClient, decode
from kasumi.config import QQ, Chat, HistoryOptions, Management, OpenAI, Settings
from kasumi.core.conversation import Peer
from kasumi.core.engine import Engine
from kasumi.core.image_errors import ImageFailure, image_notice
from kasumi.core.sessions import Store
from kasumi.management import archive
from kasumi.runtime.openai import Runtime

JPG = "https://multimedia.nt.qq.com.cn/download?appid=1&rkey=private-jpg"
PNG = "https://multimedia.nt.qq.com/download?appid=2&rkey=private-png"


def row(url, ext="jpg"):
    return f"[附件1] 类型:图片 文件名:example.{ext} 尺寸:1024x768 大小:32.8KB URL:{url}"


def quote(content, **extra):
    return {
        "t": "GROUP_AT_MESSAGE_CREATE",
        "op": 0,
        "d": {
            "id": "q",
            "group_openid": "room",
            "author": {"member_openid": "alice"},
            "content": "看看这两张图",
            "message_type": 103,
            "msg_elements": [{"message_type": 0, "content": content, **extra}],
        },
    }


def test_nested_attachment_rows_preserve_order_and_do_not_become_commands_or_text_links():
    text = f"第一条\n/a stop\n{row(JPG)}\n第二条\n    {row(PNG, 'png')}"
    msg = decode("42", quote(text))
    assert msg.images == (JPG, PNG)
    assert msg.text == "看看这两张图" and "/a stop" in msg.quote
    assert "第一条" in msg.quote and "第二条" in msg.quote and "图片" in msg.quote
    assert "rkey" not in msg.quote and "example.jpg" not in msg.quote
    structural = [{"url": JPG, "content_type": "image/jpeg"}]
    both = decode("42", quote(text, attachments=structural))
    assert both.images == (JPG, PNG)


@pytest.mark.parametrize(
    "url",
    [
        "https://example.org/download?rkey=private",
        "https://multimedia.nt.qq.com.evil.test/download?rkey=private",
        "http://multimedia.nt.qq.com/download?rkey=private",
        "https://multimedia.nt.qq.com:8080/download?rkey=private",
        "https://multimedia.nt.qq.com/other?rkey=private",
    ],
)
def test_untrusted_links_are_not_promoted_to_attachments(url):
    msg = decode("42", quote(row(url)))
    assert not msg.images and "rkey" not in msg.quote
    assert not decode("42", quote("网址 " + JPG)).images
    direct = quote("")
    direct["d"].update(content=row(JPG), message_type=0, msg_elements=[])
    assert not decode("42", direct).images


def test_old_session_attachment_rows_are_redacted_on_read_not_downloaded(tmp_path):
    with closing(Store(tmp_path / "history.db", 16, 18000)) as store:
        peer = "42:room:alice"
        sid = store.active(peer)
        old = "看看\n\n[引用的聊天内容]\n[第 1 层 · 节点 1 · 消息 · 群友] 转发\n    " + row(JPG)
        with store.db:
            store.db.execute(
                "UPDATE sessions SET history=? WHERE id=?", (json.dumps([[old, "好呀"]]), sid)
            )
        history = store.history(peer, sid)
        assert "rkey" not in str(history) and "图片" in history[0][0]
        assert "看看" in history[0][0] and "转发" in history[0][0]


@pytest.mark.parametrize(
    "case", ["normal", "expired", "limited", "disabled", "timeout", "large", "partial"]
)
async def test_qq_quote_reaches_vision_input_as_bytes_without_forwarding_the_download_ticket(
    tmp_path, caplog, case
):
    caplog.set_level(logging.DEBUG, logger="kasumi")
    cfg = Settings(
        home=tmp_path,
        qq=QQ(
            app_id="42",
            secret="private-secret",
            images=case != "disabled",
            max_images=1 if case == "limited" else 3,
            max_image_bytes=1024,
        ),
        chat=Chat(debounce_ms=0),
        openai=OpenAI(api_key="private-api"),
    )
    downloads, requests, replies = [], [], []
    blobs = {JPG: b"\xff\xd8\xffimage01", PNG: b"\x89PNG\r\n\x1a\nimage02"}
    if case in ("large", "partial"):
        blobs[JPG] += bytes(1024)
    if case == "large":
        blobs[PNG] += bytes(1024)

    def handle(req):
        if req.method == "GET":
            assert "authorization" not in req.headers and "x-union-appid" not in req.headers
            downloads.append(str(req.url))
            if case == "timeout" and str(req.url) == JPG and downloads.count(JPG) == 1:
                raise httpx.ReadTimeout("private-cdn " + JPG, request=req)
            return (
                httpx.Response(403)
                if case == "expired"
                else httpx.Response(200, content=blobs[str(req.url)])
            )
        if req.url.path.endswith("/responses"):
            requests.append(json.loads(req.content))
            return httpx.Response(200, json=response("收到"))
        if req.url.path.endswith("getAppAccessToken"):
            return httpx.Response(200, json={"access_token": "private-qq", "expires_in": 360})
        assert req.url.path.endswith("/messages")
        replies.append(json.loads(req.content))
        return httpx.Response(200, json={"id": "reply"})

    async with (
        QQClient(cfg.qq, transport=httpx.MockTransport(handle)) as qq,
        Runtime(cfg.openai, transport=httpx.MockTransport(handle)) as model,
    ):
        with closing(Store(cfg.database, 16, 18000)) as store:
            app = Engine(cfg, store, model, qq)
            try:
                Gateway(qq, app.submit)._dispatch(
                    quote("转发\n" + row(JPG) + "\n    " + row(PNG, "png"))
                )
                await app.drain()
                key = "42:room:alice"
                history = store.history(key, store.active(key))
            finally:
                await app.close()
    expected = [] if case == "disabled" else list(blobs)[: cfg.qq.max_images]
    retried = [JPG] if case == "timeout" else []
    assert sorted(downloads) == sorted(expected + retried)
    if case == "timeout":
        log_id = next(m.split()[1] for m in caplog.messages if m.startswith("收到消息 "))
        assert f"图片下载重试 {log_id}" in caplog.text and "读取超时" in caplog.text
        assert f"图片下载恢复 {log_id}" in caplog.text
        assert "private-cdn" not in caplog.text
    assert len(requests) == len(replies) == len(history) == 1
    assert "rkey" not in str((requests, replies, history, caplog.text))
    content = requests[0]["input"][-1]["content"]
    if case == "expired":
        assert "没能读取图片" in content and "链接无法访问" in content and "请勿推测" in content
    elif case == "large":
        assert "超过单张 1,024 字节" in content and "请压缩" in content
        assert "不要让对方重发同一张原图" in requests[0]["instructions"]
    elif case == "partial":
        assert [item["type"] for item in content] == ["input_text", "input_image"]
        assert "部分图片" in content[0]["text"] and "请压缩" in content[0]["text"]
        assert base64.b64decode(content[1]["image_url"].split(",")[1]) == blobs[PNG]
    elif case == "disabled":
        assert "未开启图片" in content
    else:
        assert [item["type"] for item in content] == ["input_text"] + ["input_image"] * len(
            expected
        )
        assert [base64.b64decode(item["image_url"].split(",")[1]) for item in content[1:]] == [
            blobs[u] for u in expected
        ]
        if case == "limited":
            assert "超过数量限制" in content[0]["text"]
    assert "data:image" not in str(history) and "data:image" not in caplog.text


@pytest.mark.parametrize(
    "failure,reason,attempts",
    [
        (TimeoutError, "下载超时", 2),
        (httpx.ConnectTimeout, "连接超时", 2),
        (httpx.RemoteProtocolError, "协议错误", 2),
        (503, "HTTP=503", 2),
        (403, "HTTP=403", 1),
        (302, "HTTP=302", 1),
        (b"private-invalid", "格式不支持", 1),
        (b"x" * 1025, "超过大小上限", 1),
    ],
)
async def test_image_download_has_a_bound_and_a_safe_diagnosis(failure, reason, attempts, caplog):
    calls = []
    issues = []

    def serve(req):
        calls.append(req)
        if isinstance(failure, int):
            return httpx.Response(failure, headers={"location": PNG}, content=b"private-error")
        if isinstance(failure, bytes):
            return httpx.Response(200, content=failure)
        raise failure("private-error " + JPG)

    async with QQClient(QQ(max_image_bytes=1024), transport=httpx.MockTransport(serve)) as api:
        assert await api.load_images((JPG,), on_failure=issues.append) == ()
    assert len(issues) == 1 and issues[0].kind != "unknown"
    if failure is TimeoutError:
        assert "超时" in image_notice(issues, partial=False)
    if issues[0].kind == "format":
        assert "PNG" in image_notice(issues, partial=False)
    assert len(calls) == attempts and all(str(req.url) == JPG for req in calls)
    assert reason in caplog.text and "耗时=" in caplog.text
    assert "private" not in caplog.text and "rkey" not in caplog.text


async def test_ten_mb_inclusive_three_image_limit_and_early_stop(caplog):
    calls, issues = [], []

    class Stream(httpx.AsyncByteStream):
        def __init__(self, size):
            self.size = size

        async def __aiter__(self):
            yield b"\xff\xd8\xff" + bytes(self.size - 3)
            if self.size > 10_000_001:
                raise AssertionError("read beyond first oversize chunk")

    def serve(req):
        calls.append(str(req.url))
        if str(req.url) == JPG:
            return httpx.Response(200, stream=Stream(10_000_000))
        if str(req.url) == PNG:
            return httpx.Response(200, stream=Stream(10_000_001))
        return httpx.Response(
            200, stream=Stream(10_100_000), headers={"Content-Length": "20000000"}
        )

    qq = QQ(max_image_bytes=10_000_000, max_images=3)
    urls = (JPG, PNG, JPG + "&large=1", PNG + "&ignore=1")
    async with QQClient(qq, transport=httpx.MockTransport(serve)) as api:
        images = await api.load_images(urls, log_id="#4", on_failure=issues.append)
    assert sorted(calls) == sorted(urls[:3])
    assert len(images) == 1 and len(base64.b64decode(images[0].split(",")[1])) == 10_000_000
    assert len(issues) == 2 and ImageFailure("size", 10_000_000, 10_000_001) in issues
    declared = next(f for f in issues if f.declared_bytes)
    assert declared.declared_bytes == 20_000_000 and 10_000_000 < declared.read_bytes < 10_100_000
    assert "超过单张 10 MB" in image_notice(issues, partial=True)
    assert "声明=20000000B" in caplog.text and "rkey" not in caplog.text


async def test_cancelled_media_read_never_retries():
    entered = asyncio.Event()
    calls = []

    async def serve(req):
        calls.append(req)
        entered.set()
        await asyncio.Event().wait()

    async with QQClient(QQ(), transport=httpx.MockTransport(serve)) as api:
        task = asyncio.create_task(api.load_images((JPG,)))
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(calls) == 1


@pytest.mark.parametrize(
    "case",
    [
        "recover",
        "merged",
        "foreign",
        "disabled",
        "cleared",
        "cleared-during-retry",
        "expired",
        "ignored",
        "different-size",
        "generic-name",
        "different-content",
        "forbidden",
    ],
)
async def test_quoted_photo_retry_requires_the_same_recent_group_image(
    case, tmp_path, caplog, monkeypatch
):
    """QQ may issue a different parent index and download URL when quoting a PNG."""
    caplog.set_level(logging.INFO, logger="kasumi")
    now = [1000]
    monkeypatch.setattr(archive, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time))
    photo = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    name = hashlib.md5(photo, usedforsecurity=False).hexdigest() + ".png"
    if case == "generic-name":
        name = "screenshot.png"
    source_url = "https://multimedia.nt.qq.com.cn/download?rkey=private-original"
    original = {
        "content_type": "image/png",
        "url": source_url,
        "filename": name,
        "size": len(photo),
    }
    quoted = {**original, "url": PNG, "size": len(photo) + int(case == "different-size")}
    reads = []

    async def endpoint(req):
        assert not req.headers.get("authorization") and not req.headers.get("x-union-appid")
        reads.append(str(req.url))
        if str(req.url) == PNG:
            if case == "forbidden":
                return httpx.Response(403)
            raise httpx.ConnectTimeout("private-network", request=req)
        assert str(req.url) == source_url
        if case == "cleared-during-retry":
            admin.clear(Peer("123", "bob", "room"))
        payload = photo[:-1] + b"!" if case == "different-content" else photo
        return httpx.Response(200, content=payload)

    async with server(
        tmp_path, Management(), endpoint, history=HistoryOptions(record_all=True)
    ) as (_, _, app, gateway, admin):
        app.config.qq.full_groups = ["g1", "room"]
        app.config.chat.group_context = {"g1": 12, "room": 12}
        first = ambient(
            "",
            "first",
            user="bob",
            attachments=[original],
            message_scene={"ext": ["msg_idx=original-index"]},
        )
        if case != "foreign":
            first["d"]["group_openid"] = "room"
        gateway._dispatch(first)
        assert not reads and not app.model.prompts and not admin.archive.media
        if case == "disabled":
            app.config.chat.group_context.clear()
        elif case == "ignored":
            app.config.access.ignored_users = ["bob"]
        elif case == "cleared":
            admin.clear(Peer("123", "bob", "room"))
        elif case == "expired":
            now[0] += 601
        elif case == "merged":
            app.config.chat.debounce_ms = 40

        frame = quote("", msg_idx="changed-index", attachments=[quoted])
        gateway._dispatch(frame)
        if case == "merged":
            gateway._dispatch(
                {
                    **frame,
                    "d": {
                        **frame["d"],
                        "id": "caption",
                        "message_type": 0,
                        "content": "补充说明",
                        "msg_elements": [],
                    },
                }
            )
        await app.drain()
        [prompt] = app.model.prompts
        if case in {"recover", "merged", "different-content", "cleared-during-retry"}:
            assert reads == [PNG, source_url]
        elif case == "forbidden":
            assert reads == [PNG]
        else:
            assert reads == [PNG, PNG]
        if case in {"recover", "merged"}:
            [image] = prompt.images
            assert base64.b64decode(image.split(",")[1]) == photo
            assert "没能读取图片" not in prompt.text and "原图" not in prompt.instructions
            assert "同群原图" in caplog.text
        else:
            assert not prompt.images
            # An absent attachment and a failed download require different advice.
            assert "没能读取图片" in prompt.text and "链接可能已过期" not in prompt.text
            assert "直接发送原图" not in prompt.instructions
        if case == "different-content":
            assert "原图校验失败" in caplog.text
        saved = str(list(app.store.db.execute("SELECT body FROM qq_history")))
        for secret in ("private-", "rkey", "data:image"):
            assert secret not in saved + prompt.text + prompt.context + caplog.text


async def test_attachment_without_data_or_index_only_does_not_guess_or_fetch_original(tmp_path):
    cfg = Settings(home=tmp_path, chat=Chat(debounce_ms=0))
    model, channel = ControlledModel(), LocalChat()
    with closing(Store(cfg.database, 16, 18000)) as store:
        app = Engine(cfg, store, model, channel)
        try:
            for i, element in enumerate(
                (
                    {"msg_idx": "ref1"},
                    {"msg_idx": "ref2", "attachments": [{"content_type": "image/jpeg"}]},
                )
            ):
                frame = quote("")
                frame["d"].update(id=str(i), msg_elements=[element])
                app.submit(decode("42", frame))
                await app.drain()
                prompt = model.prompts[-1]
                assert not prompt.images and not channel.downloaded
                assert "原图" in (prompt.instructions + prompt.text)
        finally:
            await app.close()


def test_forwarded_rows_after_long_text_resolve_but_arbitrary_links_stay_inert():
    text = "很长的正文" * 15_000
    frame = quote(text + "\n" + row(JPG))
    msg = decode("42", frame)
    assert msg.images == (JPG,) and text in msg.quote
    assert "rkey" not in msg.quote and "截断" not in msg.quote
    assert not decode("42", quote("这只是别人打的字 " + row(JPG))).images
    assert not decode("42", quote("普通网址 " + PNG)).images
    frame["d"].update(message_type=102, content=row(JPG), msg_elements=[{"content": row(PNG)}])
    assert decode("42", frame).images == (JPG, PNG)
