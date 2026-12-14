"""Ephemeral QQ labels. Never treat an author's self-description as a group name."""

import asyncio
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field

import httpx

from kasumi.channels.qq import QQClient, QQError
from kasumi.config import Settings
from kasumi.core.conversation import Message, Peer
from kasumi.management.records import short

ROLES = {"admin": "管理员", "owner": "群主", "member": "成员"}
DAY = 86400


@dataclass
class Entry:
    name: str = ""
    role: str = ""
    card: str = ""
    updated: float = 0
    retry: float = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class Profiles:
    now = staticmethod(time.monotonic)

    def __init__(self, cfg: Settings, api: QQClient):
        self.cfg, self.api = cfg, api
        # Keys are (group, member), (group, "") for group names or ("", user).
        self.cache: OrderedDict[tuple[str, str], Entry] = OrderedDict()
        self.calls: dict[str, deque[float]] = {k: deque() for k in ("user", "group", "member")}

    def _entry(self, group: str, user: str) -> Entry:
        key = (group, user)
        if key not in self.cache:
            self.cache[key] = Entry()
            if len(self.cache) > 2048:
                self.cache.popitem(last=False)
        self.cache.move_to_end(key)
        return self.cache[key]

    def clear(self, peer: Peer):
        self.cache.pop((peer.group or "", peer.user), None)

    def leave(self, group: str):
        for key in list(self.cache):
            if key[0] == group:
                del self.cache[key]

    def enabled(self, peer: Peer):
        opts = self.cfg.management
        return (
            opts.enabled
            and peer.bot == self.cfg.qq.app_id
            and peer.allowed(self.cfg.access)
            and (peer.group in opts.profile_groups if peer.group else opts.profile_private)
        )

    def observe(self, msg: Message):
        if (not self.enabled(msg.peer) and not msg.peer.group) or not msg.sender:
            return
        e = self._entry(msg.peer.group or "", msg.peer.user)
        e.name = short(msg.username, 40) or ("" if msg.peer.group else short(msg.sender, 40))
        e.card = short(msg.sender, 40) if msg.peer.group and msg.sender != msg.username else ""
        e.role = ROLES.get(msg.role, "")
        e.updated = self.now()

    def card(self, group: str, user: str) -> str:
        item = self.cache.get((group, user))
        return item.card if item and self.now() - item.updated < DAY else ""

    def group_name(self, peer: Peer) -> str:
        if not peer.group or not self.enabled(peer) or peer.group not in self.cfg.management.groups:
            return ""
        entry = self.cache.get((peer.group, ""))
        return entry.name if entry and self.now() - entry.updated < 60 else ""

    def _budget(self, kind: str, now: float) -> bool:
        recent = self.calls[kind]
        period, maximum = (1, 8) if kind == "user" else (60, 25)
        while recent and now - recent[0] >= period:
            recent.popleft()
        if len(recent) >= maximum:
            return False
        recent.append(now)
        return True

    async def _resolve(self, group: str, user: str) -> Entry:
        entry = self._entry(group, user)
        kind = "member" if group and user else "group" if group else "user"
        async with entry.lock:
            now = self.now()
            if now - entry.updated >= 2 * DAY:
                entry.name = entry.role = entry.card = ""
            matching = kind == "group" and any(
                repo.group_name_keywords for repo in self.cfg.tools.repositories.values()
            )
            ttl = 60 if matching else DAY
            if ((entry.name or entry.card) and now - entry.updated < ttl) or now < entry.retry:
                return entry
            if not self._budget(kind, now):
                return entry
            entry.retry = now + 60
            try:
                async with asyncio.timeout(1.5):
                    if kind == "group":
                        data = await self.api.group_info(group)
                    elif kind == "member":
                        data = await self.api.member(group, user)
                    else:
                        data = await self.api.user_info(user)
            except (TimeoutError, QQError, httpx.HTTPError):
                return entry
            if (
                data.get("group_openid", group) != group
                or data.get("member_openid", user) != user
                or (not group and data.get("user_openid", user) != user)
            ):
                return entry
            name = short(data.get("group_name" if kind == "group" else "username"), 40)
            if name and entry.updated <= now:
                entry.name = name
                entry.role = ROLES.get(short(data.get("member_role")), "")
                entry.card = ""
                entry.updated = self.now()
            return entry

    async def describe(self, msg: Message) -> str:
        group = msg.peer.group
        room, author = Entry(), Entry()
        if self.enabled(msg.peer):
            if group:
                room, author = await asyncio.gather(
                    self._resolve(group, ""), self._resolve(group, msg.peer.user)
                )
            else:
                author = await self._resolve("", msg.peer.user)
        name = short(msg.username, 40) or author.name
        card = short(msg.sender, 40) or author.card
        fields = ["群聊" if group else "单聊"]
        if room.name:
            fields.append("群名 " + room.name)
        if card and card != name and group:
            fields.append("群名片 " + card)
        if name or (not group and card):
            fields.append("昵称 " + (name or card))
        if group and (role := ROLES.get(msg.role) or author.role):
            fields.append("群内角色 " + role)
        if msg.scene and msg.scene != "default":
            fields.append("消息场景 " + msg.scene)
        return "[当前发言者资料，仅作背景] " + " · ".join(fields) if len(fields) > 1 else ""
