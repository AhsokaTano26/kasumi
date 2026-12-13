"""QQ OpenAPI v2. Keep event decoding, media and API credentials inside this adapter."""

import asyncio
import base64
import logging
import time
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from kasumi.config import QQ
from kasumi.core.conversation import Bubble, Message, Peer

API = "https://api.bot.qq.com"
log = logging.getLogger(__name__)


class QQError(Exception):
    """Only numeric service codes and fixed messages may reach the log."""


class InvalidToken(QQError):
    pass


def _pdf_url(data: dict) -> str | None:
    # Never auto-submit a document that was merely quoted by the user.
    files = data.get("attachments")
    if isinstance(files, list):
        for item in files[:6]:
            if not isinstance(item, dict):
                continue
            mime = item.get("content_type")
            if mime == "application/pdf" or (
                mime == "file" and str(item.get("filename", "")).lower().endswith(".pdf")
            ):
                url = item.get("url")
                if isinstance(url, str) and 0 < len(url) <= 8192:
                    return url
    return None


def _extract(data: dict) -> tuple[tuple[str, ...], str]:
    # Nested quoted messages and forwards are context, never command input.
    images, quotes = [], []
    todo = [data]
    for _ in range(32):
        if not todo:
            break
        obj = todo.pop()
        if not isinstance(obj, dict):
            continue
        if obj is not data and isinstance(body := obj.get("content"), str):
            quotes.append(body[:2000])
        files = obj.get("attachments")
        if isinstance(files, list):
            for file in files[:6]:
                if (
                    isinstance(file, dict)
                    and str(file.get("content_type", "")).startswith("image/")
                    and isinstance(url := file.get("url"), str)
                    and url
                    and len(url) <= 8192
                ):
                    images.append(url)
        if isinstance(children := obj.get("msg_elements"), list):
            todo.extend(reversed(children[:32]))
    return tuple(dict.fromkeys(images))[:6], "\n".join(quotes)[:3000].strip()


def decode(app_id: str, frame: dict[str, Any]) -> Message | None:
    kind = frame.get("t")
    if frame.get("op") != 0 or kind not in ("C2C_MESSAGE_CREATE", "GROUP_AT_MESSAGE_CREATE"):
        return None
    data = frame.get("d")
    if not isinstance(data, dict) or not isinstance(author := data.get("author"), dict):
        return None
    if author.get("bot"):
        return None
    group = kind == "GROUP_AT_MESSAGE_CREATE"
    gid = data.get("group_openid") if group else None
    if group and (not isinstance(gid, str) or not gid):
        return None
    user = author.get("member_openid" if group else "user_openid") or author.get("id")
    msg_id, content = data.get("id"), data.get("content", "")
    if (
        not isinstance(user, str)
        or not isinstance(msg_id, str)
        or not msg_id.strip()
        or not isinstance(content, str)
    ):
        return None
    try:
        peer = Peer(app_id, user, gid)
    except ValueError:
        return None
    images, quote = _extract(data)
    text = content.strip()
    pdf = _pdf_url(data)
    if not (text or images or quote or pdf):
        return None
    return Message(peer, msg_id, text, images, quote, pdf)


def _check(response: httpx.Response) -> dict:
    if response.status_code == 401:
        raise InvalidToken("QQ HTTP 401")
    if not response.is_success:
        raise QQError(f"QQ HTTP {response.status_code}")
    try:
        body = response.json()
    except ValueError:
        raise QQError("QQ 响应格式错误") from None
    if not isinstance(body, dict):
        raise QQError("QQ 响应结构错误")
    for key in ("err_code", "code"):
        if body.get(key, 0) not in (0, "0"):
            code = str(body[key])
            if code == "11243":
                raise InvalidToken("QQ API 错误 11243")
            raise QQError("QQ API 错误 " + (code if code.isdecimal() else "未知"))
    return body


def _image_type(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    return None


class QQClient(AbstractAsyncContextManager):
    def __init__(self, config: QQ, *, transport: httpx.AsyncBaseTransport | None = None):
        self.config = config
        self.http = httpx.AsyncClient(transport=transport, timeout=12, follow_redirects=False)
        self._token = ""
        self._expires = 0.0
        self._lock = asyncio.Lock()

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

    async def _request(self, path: str, data: dict | None = None) -> dict:
        for attempt in range(2):
            token = await self.token()
            resp = await self.http.request(
                "GET" if data is None else "POST",
                API + path,
                json=data,
                headers={"Authorization": f"QQBot {token}", "X-Union-Appid": self.config.app_id},
            )
            try:
                return _check(resp)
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
        if path.is_symlink() or path.stat().st_size > 4_000_000:
            raise QQError("表情不可用")
        return path.read_bytes()

    async def _upload(self, target: str, path: Path) -> str:
        data = await asyncio.to_thread(self._read_sticker, path)
        payload = {
            "file_type": 1,
            "srv_send_msg": False,
            "file_data": base64.b64encode(data).decode(),
        }
        info = (await self._request(target + "/files", payload)).get("file_info")
        if not isinstance(info, str) or not info:
            raise QQError("QQ 未返回表情上传结果")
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

    async def send(self, message: Message, parts: list[Bubble]) -> None:
        peer = message.peer
        target = f"/v2/groups/{peer.group}" if peer.group else f"/v2/users/{peer.user}"
        for seq, part in enumerate(parts, message.seq):
            if seq > message.seq and message.pause_ms:
                length = len(part) if isinstance(part, str) else 10
                await asyncio.sleep(message.pause_ms / 1000 * (1 + min(1, length / 100)))
            data: dict[str, Any] = {"msg_id": message.id, "msg_seq": seq}
            if isinstance(part, Path):
                try:
                    info = await self._upload(target, part)
                except (QQError, httpx.HTTPError, OSError):
                    log.warning("QQ 表情上传失败，改用文字")
                    data.update(msg_type=0, content=f"[表情 {part.stem}]")
                else:
                    data.update(msg_type=7, media={"file_info": info})
            else:
                data.update(msg_type=0, content=part)
            await self._request(target + "/messages", data)

    async def _download(self, url: str, limit: int) -> bytes | None:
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
                return None
            buf = bytearray()
            # No bot authorization header, no redirects, no local files.
            async with asyncio.timeout(12), self.http.stream("GET", url) as response:
                if response.status_code != 200:
                    return None
                async for chunk in response.aiter_bytes(65536):
                    if len(buf) + len(chunk) > limit:
                        return None
                    buf.extend(chunk)
            return bytes(buf)
        except (ValueError, httpx.HTTPError, httpx.InvalidURL, TimeoutError):
            log.warning("QQ 附件读取失败")
        return None

    async def load_images(self, urls: tuple[str, ...]) -> tuple[str, ...]:
        if not self.config.images:
            return ()
        images = await asyncio.gather(
            *(
                self._download(u, self.config.max_image_bytes)
                for u in urls[: self.config.max_images]
            )
        )
        return tuple(
            f"data:image/{mime};base64,{base64.b64encode(data).decode()}"
            for data in images
            if data and (mime := _image_type(data))
        )

    async def load_pdf(self, url: str) -> str | None:
        if self.config.pdf == "off":
            return None
        data = await self._download(url, self.config.max_pdf_bytes)
        if data and data.startswith(b"%PDF-"):
            return "data:application/pdf;base64," + base64.b64encode(data).decode()
        return None
