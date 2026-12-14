"""Bounded QQ member paging. Only fields needed for display survive a request."""

import asyncio
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field

from kasumi.channels.qq import QQClient, QQError
from kasumi.config import Settings
from kasumi.management.profiles import Profiles
from kasumi.management.records import short, valid


def number(text: str, maximum: int = 1000) -> int:
    if text and (not text.isdecimal() or len(text) > 5 or not 1 <= int(text) <= maximum):
        raise ValueError("无效页码。")
    return int(text or 1)


def query(text: str) -> tuple[str, int]:
    """Keep the old numeric page syntax. q= disambiguates a numeric keyword."""
    if text.isdecimal():
        return "", number(text)
    words = []
    page = 1
    for token in text.split():
        if token.startswith("page="):
            page = number(token[5:])
        else:
            words.append(token.removeprefix("q="))
    keyword = " ".join(words).strip()
    if len(keyword) > 100:
        raise ValueError("查询词限 100 字。")
    return keyword.casefold(), page


@dataclass(frozen=True)
class Member:
    oid: str
    name: str
    role: str
    bot: bool


@dataclass
class Snapshot:
    born: float
    pages: list[list[Member]] = field(default_factory=list)
    cursor: str = ""
    seen: set[str] = field(default_factory=set)

    @property
    def complete(self):
        return bool(self.pages) and not self.cursor


class Members:
    def __init__(self, cfg: Settings, api: QQClient, profiles: Profiles):
        self.cfg, self.api, self.profiles = cfg, api, profiles
        self.cache: OrderedDict[str, Snapshot] = OrderedDict()
        self.calls: deque[float] = deque()
        self.locks: dict[str, asyncio.Lock] = {}

    def forget(self, group: str):
        self.cache.pop(group, None)

    def _current(self, group: str) -> Snapshot:
        now = time.monotonic()
        while self.cache and now - next(iter(self.cache.values())).born >= 120:
            self.cache.popitem(last=False)
        if group not in self.cache:
            if len(self.cache) >= 16:
                self.cache.popitem(last=False)
            self.cache[group] = Snapshot(now)
        return self.cache[group]

    async def _next(self, group: str, snap: Snapshot):
        now = time.monotonic()
        while self.calls and now - self.calls[0] >= 60:
            self.calls.popleft()
        if len(self.calls) >= 60 or len(snap.pages) >= 1000:
            raise ValueError("本次成员查询已达上限，请稍后再试。")
        self.calls.append(now)
        result = await self.api.members(group, snap.cursor)
        people = result.get("members")
        cursor = result.get("next_cursor", "")
        if (
            result.get("group_openid", group) != group
            or not isinstance(people, list)
            or len(people) > 30
            or not isinstance(cursor, str)
            or len(cursor) > 2048
            or (cursor and cursor in snap.seen)
        ):
            self.forget(group)
            raise QQError("无效的成员页或游标")
        items = []
        for row in people:
            if not isinstance(row, dict) or not valid(oid := row.get("member_openid")):
                continue
            if oid in self.cfg.access.ignored_users:
                continue
            items.append(
                Member(
                    oid,
                    short(row.get("username"), 40),
                    short(row.get("member_role"), 14),
                    row.get("bot") is True,
                )
            )
        snap.pages.append(items)
        snap.seen.add(cursor)
        snap.cursor = cursor

    def _label(self, group: str, member: Member, word: str, public: bool) -> str:
        if member.oid in self.cfg.access.ignored_users:
            return ""
        card = self.profiles.card(group, member.oid)
        name = " / ".join(dict.fromkeys(filter(None, (card, member.name))))
        fields = [name or "未提供昵称", member.role, "机器人" if member.bot else ""]
        if not public:
            fields.append(member.oid)
        if word and not any(word in item.casefold() for item in fields):
            return ""
        if not public:
            fields[0] = fields[0][:38]
        return " · ".join(filter(None, fields))

    async def show(
        self,
        group: str,
        arg: str,
        *,
        public: bool = False,
        allowed: Callable[[], bool] | None = None,
    ) -> str:
        opts = self.cfg.management

        def granted():
            return (
                opts.enabled
                and group in opts.groups
                and (not public or group in opts.member_query_groups)
                and (not allowed or allowed())
            )

        if not granted():
            return "未开启该群的成员查询。"
        first, _, rest = arg.partition(" ")
        if first.isdecimal():
            word, page, part = "", number(first), number(rest.strip(), 5)
        else:
            word, page = query(arg)
            part = 1
        async with self.locks.setdefault(group, asyncio.Lock()):
            if not granted():
                return "未开启该群的成员查询。"
            snap = self._current(group)
            if not word and page - len(snap.pages) > 5:
                return "请按页查询，避免短时间大量请求。"
            rows = []
            for step in range(6):
                if word:
                    rows = [
                        label
                        for chunk in snap.pages
                        for m in chunk
                        if (label := self._label(group, m, word, public))
                    ]
                    if len(rows) > page * 6:
                        break
                elif len(snap.pages) >= page:
                    break
                if step == 5 or snap.complete:
                    break
                await self._next(group, snap)
                if not granted():
                    self.forget(group)
                    return "未开启该群的成员查询。"
                if self.cache.get(group) is not snap:
                    return "成员列表已变动，请重新查询。"
            if word:
                title = f"搜索第 {page} 页 · 已扫描 {len(snap.pages)} 个成员页"
                if len(rows) > page * 6:
                    title += f" · 还有结果，使用 page={page + 1}"
                elif not snap.complete:
                    title += " · 重复查询继续扫描"
                output = rows[(page - 1) * 6 : page * 6]
            else:
                if page > len(snap.pages):
                    return "已到末页。"
                rows = [
                    label
                    for m in snap.pages[page - 1]
                    if (label := self._label(group, m, "", public))
                ]
                count = max(1, (len(rows) + 5) // 6)
                if part > count:
                    return f"段号范围为 1 至 {count}。"
                title = f"第 {page} 页 · 第 {part}/{count} 段"
                if page < len(snap.pages) or not snap.complete:
                    title += " · 还有下一页"
                output = rows[(part - 1) * 6 : part * 6]
            return title + "\n" + ("\n".join(output) or "此页无匹配成员。")
