"""Owner-selected QQ stickers. No passive downloads and no model-controlled mutations."""

import asyncio
import logging
import re
import sqlite3
import time
from collections import OrderedDict
from dataclasses import dataclass, replace

from kasumi.config import Settings
from kasumi.core import sticker_images, sticker_labels, sticker_store
from kasumi.core.conversation import Attachment, Channel, Message, Peer
from kasumi.core.sticker_labels import CollectionError
from kasumi.core.sticker_match import Traits
from kasumi.core.sticker_store import MAX_ITEMS, MAX_TOTAL_BYTES, SavedSticker
from kasumi.core.stickers import MAX_BYTES
from kasumi.runtime import Backend

log = logging.getLogger(__name__)
_HELP = """表情收藏 · 所有聊天可用
附图或引用图片说「收藏这张表情包」，多张用 /a sticker add 2 选第 2 张
/a sticker list [页码] · /a sticker show #编号
/a sticker relabel #编号  让主模型重新理解一张已启用的表情，计入标注预算
/a sticker disable #编号 · /a sticker enable #编号
/a sticker remove #编号 confirm 永久移除
/a sticker status 查看标注预算"""


def images(msg: Message) -> tuple[Attachment, ...]:
    # QQ assets preserve the order of mixed image/GIF nodes, including forwarded ones.
    ordered = {}
    for asset in (*msg.assets, *msg.files):
        if asset.kind in ("image", "gif"):
            ordered.setdefault(asset.url, asset)
    for url in msg.images:
        ordered.setdefault(url, Attachment("image", url))
    return tuple(ordered.values())


@dataclass(frozen=True, repr=False)
class Reference:
    author: Peer
    expires: float
    files: tuple[Attachment, ...]


class Collection:
    def __init__(self, cfg: Settings, db: sqlite3.Connection, channel: Channel, backend: Backend):
        self.cfg, self.db, self.channel, self.backend = cfg, db, channel, backend
        self._lock = asyncio.Lock()
        self._refs: OrderedDict[tuple[str, str, str], Reference] = OrderedDict()

    def _scope(self, peer: Peer) -> bool:
        return bool(
            peer.bot == self.cfg.qq.app_id
            and peer.allowed(self.cfg.access)
            and self.cfg.qq.images
            and self.cfg.chat.sticker_budget_usd
            and (
                peer.owner(self.cfg.access)
                or (
                    peer.group in self.cfg.qq.full_groups
                    and peer.group in self.cfg.chat.group_context
                )
            )
        )

    @staticmethod
    def _key(peer: Peer, index: str) -> tuple[str, str, str]:
        return peer.bot, "g:" + peer.group if peer.group else "u:" + peer.user, index

    def remember(self, msg: Message) -> None:
        """QQ sometimes sends only a reply index. Cache exact references, never picture bytes."""
        if not msg.index or msg.ref or msg.quote or not self._scope(msg.peer):
            return
        if not (files := images(msg)):
            return
        now = time.monotonic()
        age = max(0, time.time() - msg.sent_at) if msg.sent_at else 0
        ttl = min(600, self.cfg.chat.group_context_seconds) - age
        if ttl <= 0:
            return
        key = self._key(msg.peer, msg.index)
        self._refs[key] = Reference(msg.peer, now + ttl, files)
        self._refs.move_to_end(key)
        while len(self._refs) > 256 or (
            self._refs and next(iter(self._refs.values())).expires <= now
        ):
            self._refs.popitem(last=False)

    def clear(self, peer: Peer, whole: bool) -> None:
        for key, ref in list(self._refs.items()):
            if ref.author == peer or (whole and key[:2] == self._key(peer, "")[:2]):
                del self._refs[key]

    def allowed(self, msg: Message) -> bool:
        return bool(
            msg.id.strip()
            and not (msg.ambient or msg.record_only or msg.archive_number or msg.handoff)
            and msg.peer.bot == self.cfg.qq.app_id
            and msg.peer.allowed(self.cfg.access)
            and msg.peer.command_owner(self.cfg.qq.app_id, self.cfg.access)
        )

    def _check(self, msg: Message, ref: Reference | None) -> None:
        if not self.allowed(msg):
            raise CollectionError("当前账号没有收藏权限。")
        if not self.cfg.qq.images or not self.cfg.chat.sticker_budget_usd:
            raise CollectionError("尚未开启表情标注预算或图片读取。")
        ai = self.cfg.openai
        if ai.protocol != "responses" or ai.base_url != "https://api.openai.com/v1":
            raise CollectionError("表情标注需要 OpenAI Responses。")
        if ref and (
            self._refs.get(self._key(msg.peer, msg.ref)) is not ref
            or time.monotonic() >= ref.expires
            or not self._scope(ref.author)
        ):
            raise CollectionError("引用已失效，请重新附图。")

    async def _add(self, msg: Message, index: int | None) -> str:
        files, ref = images(msg), None
        cached = self._refs.get(self._key(msg.peer, msg.ref)) if msg.ref else None
        if not files and cached:
            ref = cached
            files = cached.files
        self._check(msg, ref)
        if not files:
            raise CollectionError("没收到图片。请附图或引用一张图说「收藏这张表情包」。")
        if index is None and len(files) > 1:
            raise CollectionError(
                f"有 {len(files)} 张图。请引用原消息，用 /a sticker add 2 指定第 2 张。"
            )
        if index is not None and not 1 <= index <= len(files):
            raise CollectionError(f"这条消息只有 {len(files)} 张图，请从 1 开始选。")
        selected = files[(index or 1) - 1]
        if selected.size > min(MAX_BYTES, self.cfg.qq.max_image_bytes):
            raise CollectionError("表情图超过读取上限，请压缩到 4 MB 以内再试。")
        data = await self.channel.load_sticker(selected)
        if not data and not ref and cached and msg.quote:
            # A quoted URL can expire before QQ's original URL. Never substitute by order.
            originals = [
                f
                for f in cached.files
                if f.kind == selected.kind
                and f.url != selected.url
                and f.size == selected.size > 0
                and f.name.lower() == selected.name.lower()
                and re.fullmatch(r"[a-f0-9]{32}\.(png|jpe?g|webp|gif)", f.name, re.I)
            ]
            if len(originals) == 1:
                ref = cached
                self._check(msg, ref)
                data = await self.channel.load_sticker(originals[0])
        if not data:
            raise CollectionError("QQ 图片读取失败，请重新附图。")
        try:
            picture = await asyncio.to_thread(sticker_images.prepare, data)
        except ValueError:
            raise CollectionError(
                "图片损坏、过大或动画过长，请换一张较小的 PNG、JPEG、GIF 或 WebP。"
            ) from None
        self._check(msg, ref)
        bot, digest = msg.peer.bot, picture.digest
        previous = self.db.execute(
            "SELECT id,title,enabled FROM sticker_library WHERE bot=? AND digest=?",
            (bot, digest),
        ).fetchone()
        if previous:
            n, title, enabled = previous
            hint = "" if enabled else f"（已停用，可用 /a sticker enable #{n} 恢复）"
            return f"已收藏过 #{n}「{title}」{hint}，没有重复标注。"
        self._capacity(bot, len(picture.data))
        label = await sticker_labels.describe(
            self.cfg, self.db, self.backend, picture.preview, msg.log_id
        )
        self._check(msg, ref)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._capacity(bot, len(picture.data))
            n = self.db.execute(
                "INSERT INTO sticker_library(bot,digest,data,title,description) VALUES(?,?,?,?,?)",
                (bot, digest, picture.data, label.title, label.description),
            ).lastrowid
            sticker_store.save_traits(self.db, n, label)
        log.info("表情收藏 %s 编号=%d 大小=%d", msg.log_id, n, len(picture.data))
        return f"已收藏 #{n}「{label.title}」· 所有聊天可用\n{label.description}"

    async def _relabel(self, msg: Message, n: int) -> str:
        """Never resubmit existing images on startup, ordinary use, or duplicate collection."""
        self._check(msg, None)
        item = SavedSticker(n, msg.peer, self.cfg, self.db, repeat=True)
        try:
            picture = await asyncio.to_thread(sticker_images.prepare, item.payload())
            self._check(msg, None)
            item.check()
        except (sticker_store.Unavailable, ValueError):
            raise CollectionError("这张表情不可用，未重新标注。") from None
        label = await sticker_labels.describe(
            self.cfg, self.db, self.backend, picture.preview, msg.log_id
        )
        self._check(msg, None)
        with self.db:
            write = self.db.execute(
                """UPDATE sticker_library SET title=?,description=?
                    WHERE bot=? AND id=? AND enabled=1""",
                (label.title, label.description, msg.peer.bot, n),
            )
            if not write.rowcount:
                raise CollectionError("表情已停用或移除，没有保存新标注。")
            sticker_store.save_traits(self.db, n, label)
        return f"已重新标注 #{n}「{label.title}」\n{label.description}"

    def _capacity(self, bot: str, size: int):
        count, total = sticker_store.space(self.db, bot)
        if count >= MAX_ITEMS or total + size > MAX_TOTAL_BYTES:
            raise CollectionError("收藏库已满。请先用 /a sticker list 查看并移除不需要的表情。")

    def _manage(self, peer: Peer, arg: str) -> str | SavedSticker:
        bot = peer.bot
        if arg == "status":
            count, total = sticker_store.space(self.db, bot)
            enabled, uses = self.db.execute(
                "SELECT count(*) FILTER(WHERE enabled),coalesce(sum(uses),0) FROM sticker_library WHERE bot=?",
                (bot,),
            ).fetchone()
            return (
                f"收藏 {count}/{MAX_ITEMS} 张 · 已启用 {enabled} 张 · 已发 {uses} 次 · {total / 1e6:.2f}/{MAX_TOTAL_BYTES / 1e6:g} MB\n"
                + sticker_labels.status(self.cfg, self.db)
            )
        if match := re.fullmatch(r"list(?:\s+([1-9][0-9]?))?", arg):
            page = int(match[1] or 1)
            count, _ = sticker_store.space(self.db, bot)
            rows = self.db.execute(
                """SELECT id,title,description,enabled,uses,emotion,scene,tone,intensity,keywords
                   FROM sticker_library LEFT JOIN sticker_traits ON id=sticker
                   WHERE bot=? ORDER BY id DESC LIMIT 6 OFFSET ?""",
                (bot, (page - 1) * 6),
            ).fetchall()
            if not rows:
                return "这一页没有表情。" if count else "还没有收藏。\n" + _HELP
            lines = [f"表情收藏 · 第 {page}/{(count + 5) // 6} 页"]
            for n, title, description, enabled, uses, *tags in rows:
                state = f"已发 {uses} 次" if enabled else "已停用"
                hint = Traits(*tags).hint() if tags[0] is not None else "旧版简介"
                lines.append(f"#{n} {title} · {state}\n{description}（{hint}）")
            return "\n".join(lines)
        if not (
            match := re.fullmatch(
                r"(show|enable|disable|remove)\s+#?([1-9][0-9]{0,14})( confirm)?", arg
            )
        ):
            return _HELP
        op, n = match[1], int(match[2])
        row = self.db.execute(
            "SELECT enabled FROM sticker_library WHERE bot=? AND id=?", (bot, n)
        ).fetchone()
        if not row:
            return "找不到这张收藏。"
        if op == "show":
            return (
                SavedSticker(n, peer, self.cfg, self.db, repeat=True)
                if row[0]
                else "这张表情已停用。"
            )
        with self.db:
            if op == "remove":
                if not match[3]:
                    return f"要永久移除这张表情，请发送 /a sticker remove #{n} confirm"
                self.db.execute("DELETE FROM sticker_library WHERE bot=? AND id=?", (bot, n))
                return f"已移除表情 #{n}。"
            self.db.execute(
                "UPDATE sticker_library SET enabled=? WHERE bot=? AND id=?",
                (op == "enable", bot, n),
            )
        return f"表情 #{n} 已" + ("启用。" if op == "enable" else "停用。")

    async def handle(self, msg: Message, argument: str) -> None:
        if not self.allowed(msg):
            return
        arg = argument.strip().lower()
        try:
            if match := re.fullmatch(r"add(?:\s+([0-9]{1,2}))?", arg):
                async with self._lock:
                    answer = await self._add(msg, int(match[1]) if match[1] else None)
            elif match := re.fullmatch(r"relabel\s+#?([1-9][0-9]{0,14})", arg):
                async with self._lock:
                    answer = await self._relabel(msg, int(match[1]))
            else:
                answer = self._manage(msg.peer, arg)
        except CollectionError as error:
            answer = str(error)
        except Exception as error:
            log.warning("处理表情收藏失败 %s 类型=%s", msg.log_id, type(error).__name__)
            answer = "表情库暂时不可用，请稍后查看 /a sticker list。"
        if self.allowed(msg):
            await self.channel.send(replace(msg, markdown=False), [answer])
