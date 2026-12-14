"""Owner-initiated messages only. The model has no route to this module."""

import time
from collections import OrderedDict

from kasumi.channels.qq import QQClient
from kasumi.config import Settings
from kasumi.core.conversation import Peer
from kasumi.core.local_images import folders, select
from kasumi.management.records import target, valid


class Outbound:
    def __init__(self, cfg: Settings, api: QQClient):
        self.cfg, self.api, self.opts = cfg, api, cfg.management
        self.recent: OrderedDict[tuple[str, str, str], tuple[float, Peer, str]] = OrderedDict()

    def _permitted(self, peer: Peer) -> bool:
        if not self.opts.enabled or peer.bot != self.cfg.qq.app_id:
            return False
        if peer.group:
            return peer.group in self.opts.send_groups and peer.group in self.opts.groups
        return peer.user in self.opts.send_users and peer.user not in self.cfg.access.ignored_users

    def remember(self, peer: Peer, mid: str, index: str, *, incoming: bool = False):
        if incoming:
            self.recent.pop((*target(peer), "last"), None)
        if not index or not self._permitted(peer):
            return
        now = time.monotonic()
        aliases = {mid, index} - {"last"}
        if incoming:
            aliases.add("last")
        for value in aliases:
            if value and len(value) <= 512:
                key = (*target(peer), value)
                self.recent[key] = (now + 3600, peer, index)
                self.recent.move_to_end(key)
        self._prune(now)

    def _prune(self, now: float):
        while self.recent and (
            len(self.recent) > 2048 or next(iter(self.recent.values()))[0] <= now
        ):
            self.recent.popitem(last=False)

    def forget(self, peer: Peer, *, whole: bool = False):
        for key, (_, source, _) in list(self.recent.items()):
            if peer == source or (whole and target(source) == target(peer)):
                del self.recent[key]

    def _reference(self, peer: Peer, raw: str) -> str:
        self._prune(time.monotonic())
        entry = self.recent.get((*target(peer), raw))
        return entry[2] if entry else ""

    async def send(self, actor: Peer, kind: str, params: str, *, image: bool = False) -> str:
        ident, _, body = params.partition(" ")
        body = body.strip()
        if kind not in {"user", "group"} or not valid(ident) or not body or len(body) > 1450:
            return "用法 /a qq send 或 send-image，后接 user 或 group、目标ID、可选的 reply=消息ID 和正文或图片。"
        peer = Peer(actor.bot, "bot", ident) if kind == "group" else Peer(actor.bot, ident)

        def permitted():
            return (
                actor.owner(self.cfg.access)
                and actor.allowed(self.cfg.access)
                and self._permitted(peer)
            )

        if not permitted():
            return "没有该目标的主动消息权限。"
        token = reference = ""
        if body.startswith("reply="):
            part, _, body = body.partition(" ")
            token = part[6:]
            reference = self._reference(peer, token)
            if not reference:
                return "没有找到本目标近期可引用的消息。"
        body = body.strip()
        if not body or len(body) > 900:
            return "正文或图片路径限 1 至 900 字。"

        def photo():
            granted = folders(self.cfg, peer)
            common = {
                alias: root
                for alias, root in folders(self.cfg, actor).items()
                if granted.get(alias) == root
            }
            return select(common, body)

        asset = photo() if image else None
        if image and not asset:
            return "图片路径无效，或主人和目标未同时获得目录权限。"

        def allowed():
            return (
                permitted()
                and (not image or photo() == asset)
                and (not token or self._reference(peer, token) == reference)
            )

        mid = await self.api.push(peer, asset or body, reference=reference, allowed=allowed)
        return f"已发送 {mid}"
