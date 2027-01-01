"""QQ OpenAPI v2. Keep event decoding, media and API credentials inside this adapter."""

import asyncio
import base64
import hashlib
import io
import logging
import struct
import time
import wave
from collections import deque
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import httpx

from kasumi import metrics
from kasumi.channels import markdown
from kasumi.channels.elements import INDEX
from kasumi.channels.elements import decode as decode
from kasumi.channels.inline import plain_text
from kasumi.config import QQ
from kasumi.core.attachments import DOCUMENTS, MOTION, DocumentError, extract
from kasumi.core.bubbles import LiteralCode
from kasumi.core.conversation import Attachment, Bubble, ImageRetrySource, Message, Peer, Receipt
from kasumi.core.drawing import GeneratedImage, ImageUploadError
from kasumi.core.image_errors import ImageFailure
from kasumi.core.live import StreamUnavailable
from kasumi.core.local_images import DIRECT_LIMIT, LocalImage
from kasumi.core.sticker_store import SavedSticker, Unavailable
from kasumi.core.stickers import MAX_BYTES as STICKER_BYTES

API = "https://api.bot.qq.com"
log = logging.getLogger(__name__)


class QQError(Exception):
    """Only numeric service codes and fixed messages may reach the log."""


class InvalidToken(QQError):
    pass


class QQHTTPError(QQError):
    def __init__(self, status: int, *, service_error: bool = False, code: str = ""):
        super().__init__(f"QQ HTTP {status}")
        self.status = status
        self.service_error = service_error
        self.code = code if code.isascii() and code.isdecimal() and len(code) <= 6 else ""


class PushDenied(QQError):
    """Fixed, local preflight messages, safe for the operator."""


class _MediaError(Exception):
    """Only local categories and HTTP status codes may reach the media log."""

    def __init__(self, reason: str, *, transient: bool = False):
        super().__init__(reason)
        self.transient = transient


_IMAGE_TIMEOUT = httpx.Timeout(12, connect=5, read=10, pool=5)
_NETWORK_FAILURES = {
    httpx.ConnectTimeout: "连接超时",
    httpx.ReadTimeout: "读取超时",
    httpx.WriteTimeout: "写入超时",
    httpx.PoolTimeout: "连接池等待超时",
    httpx.TimeoutException: "请求超时",
    httpx.ConnectError: "连接失败",
    httpx.ReadError: "读取中断",
    httpx.WriteError: "写入中断",
    httpx.RemoteProtocolError: "远端协议错误",
    TimeoutError: "下载超时",
}


class MarkdownRejected(QQError):
    """QQ explicitly rejected the Markdown format or permission."""

    def __init__(self, code: str):
        super().__init__("QQ 未接受 Markdown 消息")
        self.code = code


# Only explicit Markdown format/permission errors. Never retry moderation,
# quota, duplicate IDs or ambiguous delivery as a different message.
_MARKDOWN_ERRORS = {"50055", "50056", "304036", "40034011", "40034124", "40034127"}


def _check(response: httpx.Response, *, rich: bool = False) -> dict:
    if response.status_code == 401:
        raise InvalidToken("QQ HTTP 401")
    try:
        body = response.json()
    except ValueError:
        if not response.is_success:
            raise QQHTTPError(response.status_code) from None
        raise QQError("QQ 响应格式错误") from None
    codes = []
    if isinstance(body, dict):
        codes = [str(body[key]) for key in ("err_code", "code") if body.get(key, 0) not in (0, "0")]
    if (
        rich
        and response.status_code in (200, 400, 403, 422)
        and codes
        and set(codes) <= _MARKDOWN_ERRORS
    ):
        raise MarkdownRejected(codes[0])
    if not response.is_success:
        raise QQHTTPError(
            response.status_code, service_error=bool(codes), code=codes[0] if codes else ""
        )
    if not isinstance(body, dict):
        raise QQError("QQ 响应结构错误")
    if codes:
        code = codes[0]
        if code == "11243":
            raise InvalidToken("QQ API 错误 11243")
        raise QQError("QQ API 错误 " + (code if code.isdecimal() and len(code) <= 10 else "未知"))
    return body


def _image_type(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    return None


def _target(peer: Peer) -> str:
    return f"/v2/groups/{peer.group}" if peer.group else f"/v2/users/{peer.user}"


def _receipt_id(result: dict) -> str:
    mid = result.get("id")
    return mid if isinstance(mid, str) and 0 < len(mid) <= 512 else ""


class QQClient(AbstractAsyncContextManager):
    def __init__(self, config: QQ, *, transport: httpx.AsyncBaseTransport | None = None):
        self.config = config
        self.http = httpx.AsyncClient(transport=transport, timeout=12, follow_redirects=False)
        self._token = ""
        self._expires = 0.0
        self._lock = asyncio.Lock()
        self._uploads = asyncio.Semaphore(2)
        self._stream_times: deque[float] = deque(maxlen=50)
        self.on_sent: Callable[[Peer, Receipt], None] | None = None
        self.on_delivery: Callable[[Message, str, Receipt], None] | None = None
        self.may_push: Callable[[Peer], bool] | None = None
        self.reserve_push: Callable[[Peer], bool] | None = None

    async def __aexit__(self, *exc):
        await self.http.aclose()

    def invalidate(self, token: str) -> None:
        if self._token == token:
            self._expires = 0

    async def token(self) -> str:
        async with self._lock:
            if time.monotonic() >= self._expires:
                result = _check(
                    await self.http.post(
                        API + "/app/getAppAccessToken",
                        json={
                            "appId": self.config.app_id,
                            "clientSecret": self.config.secret.get_secret_value(),
                        },
                    )
                )
                token = result.get("access_token")
                seconds = str(result.get("expires_in", ""))
                if (
                    not isinstance(token, str)
                    or not token
                    or not seconds.isdecimal()
                    or len(seconds) > 9
                    or int(seconds) <= 0
                ):
                    raise QQError("QQ 未返回有效访问凭证")
                lifetime = int(seconds)
                self._token = token
                self._expires = time.monotonic() + lifetime - min(60, lifetime / 10)
            return self._token

    async def _request(
        self,
        path: str,
        data: dict | None = None,
        *,
        delete: bool = False,
        guard: Callable[[], None] | None = None,
    ) -> dict:
        for attempt in range(2):
            token = await self.token()
            if guard:
                guard()
            resp = await self.http.request(
                "DELETE" if delete else "GET" if data is None else "POST",
                API + path,
                json=data,
                headers={"Authorization": f"QQBot {token}", "X-Union-Appid": self.config.app_id},
            )
            try:
                if delete and resp.is_success and not resp.content:
                    return {}
                rich = bool(
                    data and (data.get("msg_type") == 2 or data.get("content_type") == "markdown")
                )
                return _check(resp, rich=rich)
            except InvalidToken:
                self.invalidate(token)
                if attempt:
                    raise
        raise QQError("QQ 鉴权失败")

    async def gateway(self) -> str:
        url = (await self._request("/gateway")).get("url")
        if not isinstance(url, str) or urlsplit(url).scheme != "wss" or not urlsplit(url).hostname:
            raise QQError("QQ 未提供有效的 WebSocket 网关地址")
        return url

    @staticmethod
    def _read_sticker(path: Path) -> bytes:
        if (
            path.parent.is_symlink()
            or path.is_symlink()
            or not path.is_file()
            or path.stat().st_size > STICKER_BYTES
        ):
            raise QQError("表情不可用")
        data = path.read_bytes()
        if not (_image_type(data) or data.startswith((b"GIF87a", b"GIF89a"))):
            raise QQError("无效表情")
        return data

    @staticmethod
    def _saved_sticker(sticker: SavedSticker) -> bytes:
        # The SQLite connection belongs to the event loop. No filesystem paths here.
        data = sticker.payload()
        if len(data) > STICKER_BYTES or not (
            _image_type(data) or data.startswith((b"GIF87a", b"GIF89a"))
        ):
            raise Unavailable
        return data

    async def _upload(
        self,
        target: str,
        path: Path | LocalImage | GeneratedImage | SavedSticker,
        *,
        guard: Callable[[], None] | None = None,
    ) -> str:
        async with self._uploads:
            if isinstance(path, GeneratedImage):
                data = path.data
                if len(data) > DIRECT_LIMIT or _image_type(data) not in ("jpeg", "png"):
                    raise QQError("生成图片不能上传")
            elif isinstance(path, LocalImage):
                data = await asyncio.to_thread(path.read)
            elif isinstance(path, SavedSticker):
                data = self._saved_sticker(path)
            else:
                data = await asyncio.to_thread(self._read_sticker, path)
            payload = {
                "file_type": 1,
                "srv_send_msg": False,
                "file_data": base64.b64encode(data).decode(),
            }
            info = (await self._request(target + "/files", payload, guard=guard)).get("file_info")
        if not isinstance(info, str) or not info:
            raise QQError("QQ 未返回图片上传结果")
        return info

    async def typing(self, message: Message, seconds: int) -> None:
        if message.peer.group or not 1 <= seconds <= 60:
            return
        await self._request(
            f"/v2/users/{message.peer.user}/messages",
            {
                "msg_id": message.id,
                "msg_seq": message.seq,
                "msg_type": 6,
                "input_notify": {"input_type": 1, "input_second": seconds},
            },
        )

    def open_stream(self, message: Message) -> "QQStream":
        if (
            not self.config.stream_private
            or message.peer.group
            or message.peer.bot != self.config.app_id
            or not message.id
            or not 1 <= message.seq <= 4
        ):
            raise StreamUnavailable
        return QQStream(self, message)

    async def _stream_slot(self):
        # One application shares the 50 requests/second limit across private chats.
        while len(self._stream_times) == self._stream_times.maxlen:
            delay = self._stream_times[0] + 1 - time.monotonic()
            if delay <= 0:
                break
            await asyncio.sleep(delay)
        self._stream_times.append(time.monotonic())

    async def user_info(self, user: str) -> dict:
        return await self._request(f"/v2/users/{user}/info")

    async def pending(self, group: str, cursor: str = "") -> dict:
        return await self._request(
            f"/v2/groups/{group}/join_request_list?" + urlencode({"limit": 50, "cursor": cursor})
        )

    async def review(
        self, group: str, member: str, request_id: str, action: str, reason: str
    ) -> None:
        if action not in {"approve", "decline"}:
            raise QQError("无效审批动作")
        body = {"op": action, "join_request_id": request_id}
        if action == "decline" and reason:
            body["reject_reason"] = reason
        await self._request(f"/v2/groups/{group}/approval_join_request/{member}", body)

    async def group_info(self, group: str, *, state: bool = False) -> dict:
        return await self._request(f"/v2/groups/{group}/" + ("bot_state" if state else "info"))

    async def member(self, group: str, user: str) -> dict:
        return await self._request(f"/v2/groups/{group}/members/{user}")

    async def members(self, group: str, cursor: str = "") -> dict:
        return await self._request(f"/v2/groups/{group}/members?" + urlencode({"cursor": cursor}))

    async def recall(self, kind: str, ident: str, msg_id: str) -> None:
        path = "groups" if kind == "group" else "users"
        await self._request(f"/v2/{path}/{ident}/messages/" + quote(msg_id, safe=""), delete=True)

    async def _post_message(
        self, peer: Peer, data: dict, *, log_id: str = "-", guard: Callable[[], None] | None = None
    ) -> dict:
        # Never log request paths, bodies, exception text or receipt identifiers.
        stream = "input_state" in data
        path = _target(peer) + ("/stream_messages" if stream else "/messages")
        kind = "流式" if stream else {0: "文本", 2: "Markdown", 7: "图片"}[data["msg_type"]]
        mode = "主动推送" if "msg_id" not in data else f"seq={data['msg_seq']}"
        label = f"{log_id} {'群聊' if peer.group else '私聊'} {kind} {mode}"
        try:
            result = await self._request(path, data, guard=guard)
        except MarkdownRejected as exc:
            log.warning("QQ 未接受 Markdown %s 错误码=%s", label, exc.code)
            raise
        except (QQError, httpx.HTTPError, OSError) as exc:
            reason = f"HTTP {exc.status}" if isinstance(exc, QQHTTPError) else type(exc).__name__
            if isinstance(exc, QQHTTPError) and exc.code:
                reason += f" QQ错误码={exc.code}"
            log.warning("发送未确认 %s %s", label, reason)
            raise
        if not _receipt_id(result):
            log.warning("发送未确认 %s 缺少回执", label)
        elif stream and data["input_state"] != 10:
            log.debug("分片已确认 %s index=%d", label, data["index"])
        else:
            if stats := metrics.current.get():
                stats.sent += 1
            log.info("发送成功 %s", label)
        return result

    def _record(self, message: Message, result: dict, body: str, reference: str = "") -> Receipt:
        detail = result.get("ext_info")
        idx = detail.get("ref_idx") if isinstance(detail, dict) else None
        receipt = Receipt(
            _receipt_id(result),
            idx if isinstance(idx, str) and INDEX.fullmatch(idx) else "",
            reference,
        )
        if self.on_sent:
            self.on_sent(message.peer, receipt)
        if self.on_delivery and receipt.id:
            self.on_delivery(message, body, receipt)
        return receipt

    async def push(
        self,
        peer: Peer,
        text: str | LocalImage,
        *,
        reference: str = "",
        allowed: Callable[[], bool] | None = None,
    ) -> str:
        if peer.bot != self.config.app_id or (reference and not INDEX.fullmatch(reference)):
            raise PushDenied("目标或引用不属于当前应用。")

        def check():
            if (self.may_push and not self.may_push(peer)) or (allowed and not allowed()):
                raise PushDenied("目标已拒绝主动推送或未获授权。")

        check()
        info = (
            await self.group_info(peer.group, state=True)
            if peer.group
            else await self.user_info(peer.user)
        )
        if info.get("allow_proactive_msg") is not True:
            raise PushDenied("目标拒绝或没有开启机器人主动消息。")
        check()
        if isinstance(text, LocalImage):
            try:
                image = await self._upload(_target(peer), text, guard=check)
            except (OSError, ValueError):
                raise PushDenied("图片不可读取或格式无效，未发送。") from None
            data = {"msg_type": 7, "media": {"file_info": image}}
        else:
            data = {"msg_type": 0, "content": plain_text(text)}
        if reference:
            data["message_reference"] = {"message_id": reference}
        reserved = False

        def before_send():
            nonlocal reserved
            check()
            if not reserved and self.reserve_push and not self.reserve_push(peer):
                raise PushDenied("主动消息达到本地频率上限，未发送。")
            reserved = True

        result = await self._post_message(peer, data, guard=before_send)
        receipt = self._record(
            Message(peer, "", ""), result, data.get("content", "[图片]"), reference
        )
        if not receipt.id:
            raise QQError("未收到消息回执")
        return receipt.id

    async def send(self, message: Message, parts: list[Bubble]) -> list[Receipt]:
        receipts = []
        peer = message.peer
        for seq, part in enumerate(parts, message.seq):
            if seq > message.seq and message.pause_ms:
                length = len(part) if isinstance(part, str) else 10
                await asyncio.sleep(message.pause_ms / 1000 * (1 + min(1, length / 100)))
            data: dict[str, Any] = {"msg_id": message.id, "msg_seq": seq}
            target_ref = message.reference
            if target_ref is None and self.config.quote_replies:
                target_ref = message.index
            if seq == message.seq and target_ref:
                data["message_reference"] = {"message_id": target_ref}
            guard = message.delivery_guard
            if isinstance(part, SavedSticker):
                if part.peer != peer or peer.bot != self.config.app_id:
                    raise QQError("表情不属于当前回复。")

                def guard(sticker=part):
                    if message.delivery_guard:
                        message.delivery_guard()
                    sticker.check()

            if isinstance(part, (Path, LocalImage, GeneratedImage, SavedSticker)):
                try:
                    info = await self._upload(_target(peer), part, guard=guard)
                except Unavailable:
                    receipts.append(Receipt())
                    continue
                except (QQError, httpx.HTTPError, OSError, ValueError) as exc:
                    if isinstance(part, GeneratedImage):
                        log.warning("QQ 生成图片上传失败 %s %s", message.log_id, type(exc).__name__)
                        raise ImageUploadError from None
                    if isinstance(part, SavedSticker) and (
                        len(parts) > 1 or message.delivery_guard
                    ):
                        log.warning("QQ 表情上传失败 %s，跳过配图", message.log_id)
                        receipts.append(Receipt())
                        continue
                    log.warning("QQ 图片上传失败，改用文字")
                    data.update(
                        msg_type=0,
                        content=f"[表情 {part.stem}]" if isinstance(part, Path) else "[图片不可用]",
                    )
                else:
                    data.update(msg_type=7, media={"file_info": info})
            elif isinstance(part, LiteralCode):
                log.info("使用纯文本 %s seq=%d 保留代码原文", message.log_id, seq)
                data.update(msg_type=0, content=plain_text(part))
            elif message.markdown and self.config.markdown:
                content = markdown.prepare(part)
                if content is not None:
                    data.update(msg_type=2, markdown={"content": content})
                else:
                    log.info("改发纯文本 %s seq=%d 不支持的 Markdown 标记", message.log_id, seq)
                    data.update(msg_type=0, content=markdown.fallback(part))
            else:
                data.update(
                    msg_type=0,
                    content=markdown.fallback(part) if message.markdown else plain_text(part),
                )
            try:
                result = await self._post_message(peer, data, log_id=message.log_id, guard=guard)
            except Unavailable:
                receipts.append(Receipt())
                continue
            except MarkdownRejected:
                body = data.pop("markdown")["content"]
                log.info("改发纯文本 %s seq=%d QQ 拒绝 Markdown", message.log_id, seq)
                data.update(msg_type=0, content=markdown.fallback(body))
                result = await self._post_message(
                    peer, data, log_id=message.log_id, guard=message.delivery_guard
                )
            body = data.get("markdown", data).get(
                "content", "[表情]" if isinstance(part, (Path, SavedSticker)) else "[图片]"
            )
            receipts.append(
                self._record(
                    message, result, body, data.get("message_reference", {}).get("message_id", "")
                )
            )
            if isinstance(part, SavedSticker) and data["msg_type"] == 7 and receipts[-1].id:
                part.delivered()
        return receipts

    async def _read_media(
        self, url: str, limit: int, *, image: bool = False, document: bool = False
    ) -> bytes:
        if url.startswith("//"):
            url = "https:" + url
        try:
            parsed = urlsplit(url)
            if (
                parsed.scheme != "https"
                or parsed.hostname not in self.config.image_hosts
                or parsed.username is not None
                or parsed.port not in (None, 443)
            ):
                raise _MediaError("地址未获允许")
            buf = bytearray()
            # No bot authorization header, no redirects, no local files.
            timeout = _IMAGE_TIMEOUT if image else 12
            async with (
                asyncio.timeout(12),
                self.http.stream(
                    "GET",
                    url,
                    timeout=timeout,
                    follow_redirects=False,
                    headers={"Accept-Encoding": "identity"} if document else None,
                ) as response,
            ):
                status = response.status_code
                if status != 200:
                    raise _MediaError(
                        f"HTTP={status}", transient=status in {408, 500, 502, 503, 504}
                    )
                if document:
                    if response.headers.get("content-encoding", "identity").lower() != "identity":
                        raise _MediaError("文件传输编码不受支持")
                    declared = response.headers.get("content-length", "")
                    if (
                        declared.isascii()
                        and declared.isdigit()
                        and (len(declared) > 12 or int(declared) > limit)
                    ):
                        raise _MediaError("超过大小上限")
                async for chunk in response.aiter_bytes(65536):
                    if len(buf) + len(chunk) > limit:
                        reason = f"超过大小上限 上限={limit}B"
                        if image:
                            reason += f" 已读={len(buf) + len(chunk)}B"
                            size = response.headers.get("content-length", "")
                            if (
                                not response.headers.get("content-encoding")
                                and size.isascii()
                                and size.isdigit()
                                and len(size) <= 12
                                and int(size) >= len(buf) + len(chunk)
                            ):
                                reason += f" 声明={int(size)}B"
                        raise _MediaError(reason)
                    buf.extend(chunk)
            if not buf:
                raise _MediaError("响应为空")
            return bytes(buf)
        except (ValueError, httpx.InvalidURL):
            raise _MediaError("地址无效") from None
        except (httpx.HTTPError, TimeoutError) as error:
            for kind, label in _NETWORK_FAILURES.items():
                if isinstance(error, kind):
                    raise _MediaError(label, transient=True) from None
            raise _MediaError("请求异常") from None

    async def _download(self, url: str, limit: int) -> bytes | None:
        try:
            return await self._read_media(url, limit)
        except _MediaError as error:
            log.warning("QQ 附件读取失败 原因=%s", error)
            return None

    async def load_sticker(self, file: Attachment) -> bytes | None:
        """Only an explicitly selected image, including a GIF in its original form."""
        limit = min(self.config.max_image_bytes, STICKER_BYTES)
        if not self.config.images or file.kind not in {"image", "gif"} or file.size > limit:
            return None
        try:
            return await self._read_media(file.url, limit, image=True, document=True)
        except _MediaError as error:
            log.warning("QQ 收藏图片读取失败 原因=%s", error)
            return None

    async def _load_image(
        self,
        url: str,
        log_id: str,
        index: int,
        retry_source: ImageRetrySource | None,
        on_failure: Callable[[ImageFailure], None] | None = None,
    ) -> str | None:
        for attempt in (1, 2):
            original = retry_source(url) if attempt > 1 and retry_source else None
            start = time.monotonic()
            try:
                data = await self._read_media(
                    original.url if original else url, self.config.max_image_bytes, image=True
                )
                if original:
                    # Filename hints are insufficient. Check actual bytes and ensure the
                    # source hasn't expired or been cleared during the second download.
                    if (
                        len(data) != original.size
                        or hashlib.md5(data, usedforsecurity=False).hexdigest()
                        != original.name.partition(".")[0].lower()
                        or retry_source(url) != original
                    ):
                        raise _MediaError("同群原图校验失败")
                # Forwarded image rows sometimes omit the original GIF type.
                if self.config.gif_as_image and data.startswith((b"GIF87a", b"GIF89a")):
                    data = await extract("gif", data)
                    log.info("读取动图 %s 序号=%d 成功=%d", log_id, index, bool(data))
                if not (mime := _image_type(data)):
                    raise _MediaError("格式不支持")
            except _MediaError as error:
                retry = error.transient and attempt == 1
                log.warning(
                    "图片下载%s %s 序号=%d 尝试=%d 耗时=%dms 原因=%s",
                    "重试" if retry else "失败",
                    log_id,
                    index,
                    attempt,
                    round((time.monotonic() - start) * 1000),
                    error,
                )
                if not retry:
                    if on_failure:
                        on_failure(ImageFailure.parse(str(error)))
                    return None
                await asyncio.sleep(0.2)
                continue
            if attempt > 1:
                log.info(
                    "图片下载恢复 %s 序号=%d 尝试=%d 来源=%s",
                    log_id,
                    index,
                    attempt,
                    "同群原图" if original else "当前附件",
                )
            return f"data:image/{mime};base64,{base64.b64encode(data).decode()}"
        return None

    async def load_images(
        self,
        urls: tuple[str, ...],
        *,
        log_id: str = "-",
        retry_source: ImageRetrySource | None = None,
        on_failure: Callable[[ImageFailure], None] | None = None,
    ) -> tuple[str, ...]:
        if not self.config.images:
            return ()
        images = await asyncio.gather(
            *(
                self._load_image(url, log_id, index, retry_source, on_failure)
                for index, url in enumerate(urls[: self.config.max_images], start=1)
            )
        )
        return tuple(image for image in images if image)

    async def load_pdf(self, url: str) -> str | None:
        if self.config.pdf == "off":
            return None
        data = await self._download(url, self.config.max_pdf_bytes)
        if data and data.startswith(b"%PDF-"):
            return "data:application/pdf;base64," + base64.b64encode(data).decode()
        return None

    async def load_voice(self, url: str) -> bytes | None:
        if self.config.voice == "off":
            return None
        data = await self._download(url, self.config.max_voice_bytes)
        if not data:
            return None
        try:
            with wave.open(io.BytesIO(data), "rb") as clip:
                rate, frames = clip.getframerate(), clip.getnframes()
                if (
                    8000 <= rate <= 48000
                    and 0 < frames <= rate * 120
                    and clip.getnchannels() in (1, 2)
                    and clip.getsampwidth() in (1, 2, 3, 4)
                    and frames * clip.getnchannels() * clip.getsampwidth() <= len(data)
                    and clip.getcomptype() == "NONE"
                ):
                    return data
        except (
            wave.Error,
            EOFError,
            ValueError,
            ZeroDivisionError,
            struct.error,
            RuntimeError,
            OSError,
        ):
            pass
        return None

    async def load_attachment(self, file: Attachment) -> str | None:
        cfg = self.config
        if file.kind in MOTION:
            scope, limit = (
                cfg.motion_scope(file.kind),
                cfg.max_video_bytes if file.kind == "mp4" else cfg.max_image_bytes,
            )
        elif file.kind == "pdf":
            scope, limit = cfg.pdf, cfg.max_pdf_bytes
        else:
            scope, limit = cfg.documents, cfg.max_document_bytes
        if (
            scope == "off"
            or file.size > limit
            or not (data := await self._download(file.url, limit))
        ):
            return None
        # QQ may serve only a still preview for a sticker marked as GIF.
        if file.kind == "gif" and cfg.gif_as_image and (mime := _image_type(data)):
            return f"data:image/{mime};base64,{base64.b64encode(data).decode()}"
        result = await extract(file.kind, data)
        if not result:
            return None
        if file.kind in MOTION:
            return "data:image/jpeg;base64," + base64.b64encode(result).decode()
        return result.decode()[: cfg.document_chars]

    async def load_group_file(self, group: str, file: Attachment) -> str:
        """Scoped extraction only. Never send original files through the PDF model path."""
        if group not in self.config.group_file_groups or file.kind not in DOCUMENTS:
            raise DocumentError("本群未开启此类文件阅读。")
        limit = self.config.max_group_file_bytes
        too_large = f"单份群文件不能超过 {limit / 1_000_000:g} MB，请拆分后再发。"
        if file.size > limit:
            raise DocumentError(too_large)
        try:
            data = await self._read_media(file.url, limit, document=True)
        except _MediaError as exc:
            if str(exc).startswith("超过大小上限"):
                raise DocumentError(too_large) from None
            log.warning("群文件下载失败 原因=%s", exc)
            if str(exc) in {"HTTP=401", "HTTP=403", "HTTP=404", "HTTP=410"}:
                raise DocumentError("群文件链接已失效或无权读取，请重新发送文件并 @ 我。") from None
            raise DocumentError("没能下载这份群文件，请重新发送文件并 @ 我。") from None
        result = await extract(file.kind, data)
        if not result:
            if file.kind == "pdf":
                raise DocumentError(
                    "PDF 没提取到文字。扫描件请把需要的页面转成图片再发，或提供未加密的文字版。"
                )
            raise DocumentError("没提取到可读文字，请检查文件格式或转成 TXT 后再发。")
        # An extra character allows an honest truncation notice without storing the file.
        return result.decode()[: self.config.group_file_chars + 1]


class QQStream:
    """One private passive message. Advance only on an acknowledged fragment."""

    def __init__(self, api: QQClient, message: Message):
        self.api, self.message = api, message
        self.index = 0
        self.previous = ""
        self.remaining: int | None = None
        self.closed = False
        self.fragments: list[str] = []

    async def write(self, delta: str, *, final: bool = False) -> Receipt | None:
        rich = self.message.markdown and self.api.config.markdown
        delta = plain_text(delta)
        if rich:
            # Acknowledged Markdown streams cannot switch types.
            delta = markdown.prepare(delta) or delta.translate(str.maketrans("<[]&`", "＜［］＆｀"))
        if self.closed or (self.remaining is not None and len(delta) > self.remaining):
            raise QQError("流式消息已结束或长度超限")
        data = {
            "msg_id": self.message.id,
            "msg_seq": self.message.seq,
            "input_mode": "append",
            "input_state": 10 if final else 1,
            "index": self.index,
            "content_type": "markdown" if rich else "text",
            "content_raw": delta,
        }
        if self.previous:
            data["stream_msg_id"] = self.previous
        peer = self.message.peer
        # An interrupted POST leaves the delivery outcome unknown. Never reuse its index.
        await self.api._stream_slot()
        self.closed = True
        try:
            result = await self.api._post_message(peer, data, log_id=self.message.log_id)
        except MarkdownRejected:
            if not self.index:
                raise StreamUnavailable(markdown_rejected=True) from None
            raise
        except QQHTTPError as error:
            if not self.index and not error.service_error and error.status in {403, 404}:
                raise StreamUnavailable from None
            raise
        mid = _receipt_id(result)
        if not mid:
            raise QQError("流式消息缺少回执")
        self.previous = mid
        self.index += 1
        if self.api.on_delivery:
            self.fragments.append(delta)
        remaining = result.get("remain_msg_len")
        if type(remaining) is int and remaining >= 0:
            self.remaining = remaining
        elif self.remaining is not None:
            self.remaining -= len(delta)
        if final:
            return self.api._record(self.message, result, "".join(self.fragments))
        self.closed = False
        return None
