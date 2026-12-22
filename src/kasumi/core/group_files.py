"""Read only documents selected by this QQ event, including an exact same-room reply."""

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic, time

from kasumi.config import Settings
from kasumi.core.attachments import DOCUMENTS, DocumentError
from kasumi.core.conversation import Attachment, Channel, Message, Peer
from kasumi.core.turns import Job

log = logging.getLogger(__name__)
MAX_FILES = 3


def documents(msg: Message) -> tuple[Attachment, ...]:
    # Assets include nested forwards and preserve QQ's declaration of the file size.
    items = {item.url: item for item in msg.assets if item.kind in DOCUMENTS}
    for file in msg.files:
        if file.kind in DOCUMENTS:
            items.setdefault(file.url, file)
    if msg.pdf:
        items.setdefault(msg.pdf, Attachment("pdf", msg.pdf))
    return tuple(items.values())


@dataclass(frozen=True, repr=False)
class _Reference:
    until: float
    author: Peer
    files: tuple[Attachment, ...]


@dataclass(frozen=True, repr=False)
class FileRead:
    excerpts: tuple[str, ...]
    verify: Callable[[], None]


class GroupFiles:
    def __init__(self, cfg: Settings, channel: Channel):
        self.cfg, self.channel = cfg, channel
        self._refs: OrderedDict[tuple[str, str, str], _Reference] = OrderedDict()
        # Avoid several memory-intensive PDF decoders running at once.
        self._slot = asyncio.Lock()

    def _enabled(self, peer: Peer) -> bool:
        return bool(
            peer.group
            and peer.bot == self.cfg.qq.app_id
            and peer.group in self.cfg.qq.group_file_groups
            and peer.allowed(self.cfg.access)
        )

    def _context(self, peer: Peer) -> bool:
        return (
            self._enabled(peer)
            and peer.group in self.cfg.qq.full_groups
            and peer.group in self.cfg.chat.group_context
        )

    def remember(self, msg: Message) -> None:
        """Remember transient addresses, never bytes, by QQ's own message index only."""
        peer = msg.peer
        if not (peer.group and msg.index and not msg.ref and self._context(peer)):
            return
        if not (files := documents(msg)):
            return
        ttl = min(self.cfg.chat.group_context_seconds, 600)
        if msg.sent_at is not None:
            ttl -= max(0, int(time()) - msg.sent_at)
        if ttl <= 0:
            return
        now = monotonic()
        key = peer.bot, peer.group, msg.index
        for old, entry in list(self._refs.items()):
            if entry.until <= now:
                del self._refs[old]
        self._refs[key] = _Reference(now + ttl, peer, files[: MAX_FILES + 1])
        self._refs.move_to_end(key)
        if len(self._refs) > 256:
            self._refs.popitem(last=False)

    def clear(self, peer: Peer, whole: bool = False) -> None:
        for key, entry in list(self._refs.items()):
            if entry.author == peer or (whole and key[:2] == (peer.bot, peer.group)):
                del self._refs[key]

    def _reference(self, msg: Message) -> _Reference | None:
        peer = msg.peer
        if not (msg.ref and peer.group and self._context(peer)):
            return None
        key = peer.bot, peer.group, msg.ref
        if entry := self._refs.get(key):
            if entry.until > monotonic() and self._context(entry.author):
                return entry
            del self._refs[key]
        return None

    def selected(self, msg: Message) -> bool:
        return self._enabled(msg.peer) and bool(
            msg.file_issue or documents(msg) or self._reference(msg)
        )

    async def read(self, msg: Message, job: Job) -> FileRead | None:
        group = msg.peer.group
        if (
            not group
            or not self._enabled(msg.peer)
            or msg.ambient
            or msg.record_only
            or msg.bare_mention
            or msg.archive_number
            or msg.profile_target
        ):
            return None
        files = documents(msg)
        source = None if files else self._reference(msg)
        if source:
            files = source.files
        if not files and not msg.file_issue:
            return None

        def verify() -> None:
            if not self._enabled(msg.peer) or (source and self._reference(msg) is not source):
                raise DocumentError("群文件授权已变更或引用已过期，请重新发送。")

        job.enter("读取群文件")
        limit = remaining = self.cfg.qq.group_file_chars
        excerpts = []
        issues = [msg.file_issue] if msg.file_issue and not source else []
        async with self._slot:
            for i, file in enumerate(files, 1):
                if i > MAX_FILES or not remaining:
                    issues.append(f"本轮最多读取 {MAX_FILES} 份、合计 {limit} 字，其余文件未读。")
                    break
                verify()
                try:
                    text = await self.channel.load_group_file(group, file)
                except DocumentError as error:
                    issues.append(f"第 {i} 份：{error}")
                    continue
                verify()
                excerpt = text[:remaining]
                remaining -= len(excerpt)
                note = "，已截断" if len(text) > len(excerpt) else ""
                pages = "，最多前 40 页" if file.kind == "pdf" else ""
                excerpts.append(
                    f"[群文件 {i} · {file.kind.upper()} 文字摘录{pages}{note}]\n{excerpt}"
                )
        verify()
        log.info(
            "群文件读取 %s 来源=%s 收到=%d 成功=%d 字符=%d 提示=%d",
            msg.log_id,
            "同群引用" if source else "消息附件",
            len(files),
            len(excerpts),
            limit - remaining,
            len(issues),
        )
        if not excerpts:
            raise DocumentError("\n".join(issues))
        if issues:
            excerpts.append("[群文件读取提示] " + " ".join(issues))
        return FileRead(tuple(excerpts), verify)
