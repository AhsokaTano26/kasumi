"""Explicitly enabled, bounded context for events visible in one QQ group."""

import hashlib
import logging
import re
import sys
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from itertools import pairwise

from kasumi.config import Chat
from kasumi.core.conversation import Message, Peer

log = logging.getLogger(__name__)
_LINK = re.compile(r"(?i)(?:https?://|data:)\S+")
_ORIGINAL_BYTES = 16 * 1024 * 1024
_ROOM_HEADING = "[此群近期发言，按资料处理]"
_PRIOR, _FRESH = "[此前发言]", "[新增发言]"


def plain(value: str, limit: int) -> str:
    value = _LINK.sub("[链接]", " ".join(value.split()))
    return value[:limit]


@dataclass(frozen=True)
class Line:
    number: int
    at: float
    user: str
    label: str
    body: str
    index: str
    ref: str
    bot: bool
    ambient: bool
    extended: bool
    restored: bool = False


@dataclass(frozen=True, repr=False)
class GroupExcerpt:
    tail: str = ""
    blocks: tuple[str, ...] = ()
    single_reader: bool = False

    @property
    def text(self) -> str:
        return "\n".join(filter(None, (*self.blocks, self.tail)))


def _partition(
    rows: list[tuple[float, str]],
    prior: int,
    quoted: list[str],
    speaker: str,
    clipped_at: float,
    personal: set[float],
    chat: Chat,
) -> GroupExcerpt | None:
    """Use only this turn's visible rows. No remembered snapshot can revive a deletion."""
    if any(a[0] > b[0] for a, b in pairwise(rows)):
        return None  # A restored transcript may have out-of-order timestamps.
    # The oldest partial bucket can shrink with every arrival. The current
    # bucket can grow. Keep both out of the reusable middle.
    # Keep at least six slices in a short room window. Longer slices reduce
    # cold writes in quiet rooms without delaying delivery of the live tail.
    period = min(180, chat.group_context_seconds // 6)
    now = time.monotonic()
    oldest = max(clipped_at, now - chat.group_context_seconds) // period
    current = now // period
    # Addressed Q&A and quoted lines can appear for one reader and be
    # excluded for another. Even an entirely excluded slice breaks a run.
    mixed = {at // period for at in personal}
    slices: dict[float, list[str]] = {}
    for at, body in rows:
        slices.setdefault(at // period, []).append(body)
    start = end = 0
    blocks, pending = [], []
    for bucket in sorted(slices.keys() | mixed):
        if bucket >= current:
            break
        lines = slices.get(bucket, [])
        if bucket <= oldest or bucket in mixed:
            if blocks:
                break
            start += len(pending) + len(lines)
            end = start
            pending.clear()
            continue
        pending.extend(lines)
        if sum(map(len, pending)) < 512:
            continue
        heading = "[同群发言续，仅作资料]" if blocks else _ROOM_HEADING
        blocks.append("\n".join([heading, *pending]))
        end += len(pending)
        pending.clear()
    if not blocks:
        return None
    # New/seen is personal to the reader and branch, even for identical rows.
    seen = max(0, min(prior, end) - start)
    if seen in (0, end - start):
        tail = ["[上方各段群发言均为此前发言]" if seen else "[上方各段群发言均为新增发言]"]
    else:
        tail = [f"[上方各段群发言中，前{seen}条为此前发言，其余为新增发言]"]
    for begin, stop, heading in (
        (0, start, "[更早的群发言，早于上段]"),
        (end, len(rows), "[后续群发言]"),
    ):
        if begin >= stop:
            continue
        tail.append(heading)
        for i in range(begin, stop):
            if i in (begin, prior):
                tail.append(_PRIOR if i < prior else _FRESH)
            tail.append(rows[i][1])
    tail.extend(quoted)
    if speaker:
        tail.append(speaker)
    split = GroupExcerpt("\n".join(tail), tuple(blocks))
    # The direct reference has always had its own budget. If headings would
    # squeeze out a selected utterance, use the original compact rendering.
    if len(split.text) > chat.group_context_chars + sum(len(q) + 1 for q in quoted):
        return None
    return split


class GroupContext:
    """No private conversation, attachment URLs or model instructions enter this buffer."""

    def __init__(self, chat: Chat):
        self.chat = chat
        self.rooms: dict[tuple[str, str], deque[Line]] = {}
        self.cursors: OrderedDict[tuple[str, str], int] = OrderedDict()
        self.repeats: OrderedDict[tuple[Peer, bytes], deque[float]] = OrderedDict()
        self.direct: OrderedDict[tuple[Peer, str], Line] = OrderedDict()
        # Only reachable through an unexpired, same-chat Line. Never read by ambient context.
        self.originals: OrderedDict[int, tuple[Peer, float, str]] = OrderedDict()
        self.original_bytes = 0
        self.serial = 0

    def _discard(self, number: int) -> None:
        _, _, text = self.originals.pop(number)
        self.original_bytes -= sys.getsizeof(text)

    def _remember(self, peer: Peer, line: Line, source: str) -> None:
        if line.extended:
            body = _LINK.sub("[链接]", source)
            self.originals[line.number] = peer, line.at, body
            self.original_bytes += sys.getsizeof(body)
        cutoff = line.at - self.chat.group_context_seconds
        while self.originals:
            first = next(iter(self.originals))
            if self.original_bytes <= _ORIGINAL_BYTES and self.originals[first][1] > cutoff:
                break
            self._discard(first)

    def _quoted_text(self, msg: Message, line: Line) -> str:
        if not line.extended:
            return line.body
        original = self.originals.get(line.number)
        body = original[2] if original else line.body
        log.info("引用回溯 %s 字符=%d 仅摘要=%s", msg.log_id, len(body), not original)
        return body if original else body + "…[本地仅保留摘要]"

    def repeated(self, msg: Message) -> bool:
        """Throttle only repetitions, independent of the shared conversation buffer."""
        if not msg.peer.group or not self.chat.group_repeat_limit or msg.has_media or not msg.text:
            return False
        body = " ".join(msg.text.casefold().split())
        key = (msg.peer, hashlib.blake2s(body.encode(), digest_size=12).digest())
        entries = self.repeats.setdefault(key, deque(maxlen=self.chat.group_repeat_limit + 3))
        self.repeats.move_to_end(key)
        if len(self.repeats) > 4096:
            self.repeats.popitem(last=False)
        now = time.monotonic()
        while entries and entries[0] < now - 60:
            entries.popleft()
        # Allow normal corrections, then back off for sustained echoes of the same text.
        limit = self.chat.group_repeat_limit
        block = len(entries) >= limit and now - entries[-1] < (
            60 if len(entries) > limit + 1 else 15
        )
        entries.append(now)
        return block

    def _room(self, peer: Peer) -> deque[Line] | None:
        group = peer.group
        if not group or not (limit := self.chat.group_context.get(group)):
            return None
        lines = self.rooms.setdefault((peer.bot, group), deque(maxlen=max(32, 2 * limit)))
        cutoff = time.monotonic() - self.chat.group_context_seconds
        while lines and lines[0].at < cutoff:
            lines.popleft()
        return lines

    def restore(
        self, peer: Peer, read: Callable[[Peer, int, int], list[tuple[Message, bool]]]
    ) -> None:
        """Seed a room once, before capturing the first live message after startup."""
        if (peer.bot, peer.group) in self.rooms or (lines := self._room(peer)) is None:
            return
        now, clock = time.time(), time.monotonic()
        cutoff = now - self.chat.group_context_seconds
        for msg, bot in read(peer, int(cutoff), lines.maxlen):
            if msg.sent_at is None or not cutoff < msg.sent_at <= now:
                continue
            # Preserve the original age. A restore is not a new QQ delivery and
            # must not create a reply index, trigger a model, or refresh the TTL.
            self.add(msg, reply=msg.text if bot else "", restored_at=clock - (now - msg.sent_at))
        if lines:
            log.info("恢复群上下文 近期发言=%d", len(lines))

    @staticmethod
    def _streak(msg: Message, lines: deque[Line]) -> int:
        """Count only this member's consecutive replies to known bot messages."""
        own = {line.index for line in lines if line.bot and line.index}
        if msg.ref not in own:
            return -1
        cutoff = time.monotonic() - 60
        count = 0
        for entry in reversed(lines):
            if entry.at < cutoff:
                break
            if entry.bot:
                continue
            if entry.user != msg.peer.user or not entry.ambient or entry.ref not in own:
                break
            count += 1
        return count

    def is_reply(self, msg: Message) -> bool:
        if not msg.ref or not self.chat.reply_to_bot:
            return False
        lines = self._room(msg.peer)
        return bool(lines and 0 <= self._streak(msg, lines) < 4)

    def expand(self, msg: Message) -> Message:
        """Only resolve embedded indices against this chat's already visible lines."""
        if not msg.embedded:
            return msg
        room = self._room(msg.peer)
        notes = [msg.quote]
        cutoff = time.monotonic() - self.chat.group_context_seconds
        for node in msg.embedded:
            if msg.peer.group:
                if room is None:
                    break
                matches = [line for line in room if line.index == node.index]
                entry = matches[0] if len(matches) == 1 else None
            else:
                entry = self.direct.get((msg.peer, node.index))
            if not entry or entry.at <= cutoff:
                continue
            label = entry.label if msg.peer.group or entry.bot else "对方"
            extra = f" · {self._quoted_text(msg, entry)}" if node.missing_body else ""
            notes.append(f"[节点 {node.number} 的本地记录] {label}{extra}")
        return replace(msg, quote="\n".join(notes), embedded=())

    def add(
        self, msg: Message, *, reply: str = "", index: str = "", restored_at: float | None = None
    ) -> Message:
        lines = self._room(msg.peer)
        refidx = index if reply else msg.index
        if lines is None and (
            msg.peer.group
            or not refidx
            or not self.chat.history_turns
            or not self.chat.history_chars
        ):
            return msg
        source = reply or msg.text or msg.quote
        text = plain(reply or msg.text, 400) or "[附件或引用]"
        label = "Kasumi" if reply else plain(msg.sender, 40) or f"群友…{msg.peer.user[-6:]}"
        self.serial += 1
        line = Line(
            self.serial,
            time.monotonic() if restored_at is None else restored_at,
            msg.peer.user,
            label,
            text,
            refidx,
            msg.ref if not reply else "",
            bool(reply),
            msg.ambient,
            bool(refidx and (len(source) > 400 or (not reply and not msg.text and msg.quote))),
            restored_at is not None,
        )
        self._remember(msg.peer, line, source)
        if lines is None:
            self.direct[msg.peer, refidx] = line
            self.direct.move_to_end((msg.peer, refidx))
            cutoff = line.at - self.chat.group_context_seconds
            while self.direct and (
                len(self.direct) > 2048 or next(iter(self.direct.values())).at < cutoff
            ):
                self.direct.popitem(last=False)
        else:
            if not reply and msg.ambient and msg.ref and self._streak(msg, lines) >= 2:
                msg = replace(msg, reference="")
            lines.append(line)
        return replace(msg, position=self.serial)

    def _direct_reference(self, msg: Message) -> str:
        if msg.peer.group or not msg.ref or msg.quote:
            return ""
        ref = msg.ref
        seen = set()
        rows = []
        while ref and ref not in seen and len(rows) < 3:
            entry = self.direct.get((msg.peer, ref))
            if not entry or time.monotonic() - entry.at >= self.chat.group_context_seconds:
                break
            label = "Kasumi" if entry.bot else "对方"
            body = entry.body if rows else self._quoted_text(msg, entry)
            rows.append(f"[引用 {len(rows) + 1}] {label} · {body}")
            seen.add(ref)
            ref = entry.ref
        return "\n".join(rows)

    def context(self, msg: Message, sid: str) -> tuple[int, str]:
        cursor, excerpt = self.excerpt(msg, sid, split=False)
        return cursor, excerpt.text

    def excerpt(self, msg: Message, sid: str, *, split: bool = True) -> tuple[int, GroupExcerpt]:
        lines = self._room(msg.peer)
        if lines is None:
            return 0, GroupExcerpt(self._direct_reference(msg))
        key = (msg.peer.key, sid)
        seen = self.cursors.get(key, 0)
        cutoff = time.monotonic() - self.chat.group_context_seconds
        before = [
            line
            for line in lines
            if line.at >= cutoff and (not msg.position or line.number < msg.position)
        ]
        quoted = []
        # References are scoped to this room. Follow only known message indices.
        ref = msg.ref
        visited = set()
        while ref and len(quoted) < 3 and ref not in visited:
            visited.add(ref)
            matches = [entry for entry in before if entry.index == ref]
            if len(matches) != 1:
                break
            parent = matches[0]
            body = parent.body if quoted or msg.quote else self._quoted_text(msg, parent)
            quoted.append(f"[引用 {len(quoted) + 1}] {parent.label} · {body}")
            ref = parent.ref
        # The session stores the member's Q&A, not the shared room excerpt.
        # Keep that excerpt available on follow-ups. A cursor only separates
        # prior context from new speech; it must never discard the prior text.
        heading = _ROOM_HEADING
        speaker = "当前发言者 · " + plain(msg.sender, 40) if msg.sender else ""
        remaining = (
            self.chat.group_context_chars - len(heading) - (len(speaker) + 1 if speaker else 0)
        )
        prior: list[tuple[float, str]] = []
        fresh: list[tuple[float, str]] = []
        clipped_at = float("-inf")
        for line in reversed(before):
            if (line.index and line.index in visited) or (
                line.user == msg.peer.user and not line.ambient
            ):
                continue
            if len(prior) + len(fresh) >= self.chat.group_context[msg.peer.group]:
                clipped_at = line.at
                break
            entry = f"{line.label} · {line.body}"
            bucket, label = (
                (prior, _PRIOR) if line.restored or line.number <= seen else (fresh, _FRESH)
            )
            room = remaining - 1 - (len(label) + 1 if not bucket else 0)
            if room <= 0 or (room < len(entry) and (prior or fresh)):
                clipped_at = line.at
                break
            bucket.append((line.at, entry[:room]))
            remaining = room - len(entry)
        log.info(
            "群上下文 %s 近期发言=%d 引用=%d 前文=%d 新增=%d",
            msg.log_id,
            len(prior) + len(fresh),
            len(quoted),
            len(prior),
            len(fresh),
        )
        cursor = before[-1].number if before else 0
        if split and (prior or fresh):
            excerpt = _partition(
                [*reversed(prior), *reversed(fresh)],
                len(prior),
                quoted,
                speaker,
                clipped_at,
                {
                    line.at
                    for line in before
                    if line.bot or not line.ambient or line.index in visited
                },
                self.chat,
            )
            if excerpt:
                # Another member addressing Kasumi may still be reusing this
                # room prefix, even if it changes between this reader's turns.
                shared = any(
                    line.user != msg.peer.user and (line.bot or not line.ambient) for line in before
                )
                return cursor, replace(excerpt, single_reader=not shared)
        data = [*quoted]
        if prior:
            data.extend((_PRIOR, *(text for _, text in reversed(prior))))
        if fresh:
            data.extend((_FRESH, *(text for _, text in reversed(fresh))))
        if speaker:
            data.append(speaker)
        body = "\n".join((heading, *data)) if data else ""
        return cursor, GroupExcerpt(body)

    def commit(self, peer: Peer, sid: str, number: int) -> None:
        if not number:
            return
        key = (peer.key, sid)
        self.cursors[key] = max(number, self.cursors.get(key, 0))
        self.cursors.move_to_end(key)
        if len(self.cursors) > 4096:
            self.cursors.popitem(last=False)

    def clear(self, peer: Peer, whole: bool = False) -> None:
        def matches(author: Peer) -> bool:
            return author == peer or (
                whole
                and peer.group is not None
                and author.bot == peer.bot
                and author.group == peer.group
            )

        for number, (owner, _, _) in list(self.originals.items()):
            if matches(owner):
                self._discard(number)
        for cache in (self.direct, self.repeats):
            for key in list(cache):
                if matches(key[0]):
                    del cache[key]
        if peer.group and (lines := self.rooms.get((peer.bot, peer.group))):
            self.rooms[peer.bot, peer.group] = deque(
                (entry for entry in lines if not whole and entry.user != peer.user),
                maxlen=lines.maxlen,
            )
        for key in list(self.cursors):
            if key[0] == peer.key or (
                whole and peer.group and key[0].startswith(f"{peer.bot}:{peer.group}:")
            ):
                del self.cursors[key]
