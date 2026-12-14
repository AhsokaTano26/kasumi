"""Only a stable prefix of the first private bubble may be shown before completion."""

import asyncio
import logging
import re
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Protocol

import regex

from kasumi.config import Settings
from kasumi.core.bubbles import Bubble, bubbles, fit_stream
from kasumi.core.conversation import Channel, Message, Receipt
from kasumi.core.turns import Job

log = logging.getLogger(__name__)
# A partial tag, formatting marker or URL may be consumed or rewritten by bubbles().
_UNSTABLE = re.compile(r"[<\[*`]|https?://", re.I)


class StreamUnavailable(Exception):
    """The channel explicitly declined the first fragment."""

    def __init__(self, *, markdown_rejected: bool = False):
        super().__init__()
        self.markdown_rejected = markdown_rejected


class StreamFailure(Exception):
    """Never re-create a model request to retry a channel operation."""


class Writer(Protocol):
    remaining: int | None
    closed: bool

    async def write(self, delta: str, *, final: bool = False) -> Receipt | None: ...


class LiveReply:
    def __init__(
        self,
        cfg: Settings,
        channel: Channel,
        job: Job,
        message: Message,
        style: str,
        active: Callable[[], bool],
    ):
        self.chat, self.job, self.message, self.style = cfg.chat, job, message, style
        self.markdown = message.markdown
        self.active = active
        self.open: Callable[[Message], Writer] | None = getattr(channel, "open_stream", None)
        self.writer: Writer | None = None
        self.prefix = self.raw = ""
        self.next_send = 0.0
        self.blocked = bool(
            not cfg.qq.stream_private
            or not cfg.openai.stream
            or not self.open
            or job.silent
            or message.peer.group
            or message.has_media
            or message.reference
            or (cfg.qq.quote_replies and message.index)
        )

    async def feed(self, delta: str):
        if self.blocked or not self.active() or self.job.silent:
            return
        size = self.chat.bubble_chars
        self.raw = (self.raw + delta).lstrip()[:size]
        if _UNSTABLE.search(self.raw) or (self.markdown and re.search(r"[!&~_]", self.raw)):
            self.blocked = True
            return
        if len(self.raw) == size:
            self.blocked = True
        if time.monotonic() < self.next_send or len(self.raw) < len(self.prefix) + 48:
            return
        initial = bubbles(self.raw, {}, self.chat, style=self.style, used=self.job.used)
        if not initial or not isinstance(initial[0], str):
            return
        # Keep a tail for formatting, split URLs, emoji sequences and final state.
        end = min(len(initial[0]) - 12, size - 20)
        if self.writer and self.writer.remaining is not None:
            end = min(end, len(self.prefix) + self.writer.remaining - 12)
        if end < len(self.prefix) + 24:
            return
        text = "".join(m[0] for m in regex.finditer(r"\X", initial[0]) if m.end() <= end).rstrip()
        if not text.startswith(self.prefix) or len(text) <= len(self.prefix):
            return
        try:
            if not self.writer:
                self.writer = self.open(replace(self.message, seq=1 + self.job.used))
                self.job.live = True
            await self.writer.write(text[len(self.prefix) :])
        except StreamUnavailable as error:
            if self.prefix:
                raise StreamFailure from None
            self.writer = None
            self.job.live = False
            self.blocked = True
            if error.markdown_rejected:
                self.markdown = False
            log.info(
                "结束流式尝试 %s 改为单次%s回复",
                self.message.log_id,
                " Markdown " if self.markdown else "纯文本",
            )
        except Exception as error:
            log.warning("流式分片未确认 %s", type(error).__name__)
            self.job.delivering = True
            raise StreamFailure from None
        else:
            self.prefix = text
            self.next_send = time.monotonic() + 0.35

    async def finish(self, parts: list[Bubble]) -> tuple[list[Bubble], Receipt]:
        if (
            not self.writer
            or not parts
            or not isinstance(parts[0], str)
            or not parts[0].startswith(self.prefix)
        ):
            await self.abort("输出中断")
            raise StreamFailure
        parts = fit_stream(parts, self.prefix, self.writer.remaining, self.chat, self.job.used)
        receipt = await self.writer.write(parts[0][len(self.prefix) :], final=True)
        if not receipt:
            raise StreamFailure
        return parts, receipt

    async def abort(self, reason: str):
        if not self.writer or self.writer.closed:
            return
        try:
            async with asyncio.timeout(2):
                await self.writer.write(
                    ("\n…（" + reason + "）")[: self.writer.remaining], final=True
                )
        except Exception as error:
            log.warning("结束流式消息未确认 %s", type(error).__name__)
