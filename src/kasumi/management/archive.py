"""Search only messages Kasumi was allowed to observe. Do not persist attachment URLs."""

import re
import sqlite3
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import replace

from kasumi.config import Access, HistoryOptions, Management
from kasumi.core.commands import parse_incoming
from kasumi.core.conversation import Attachment, Message, Peer, Receipt
from kasumi.core.groups import plain
from kasumi.management import attribution
from kasumi.management.authorship import personal_text
from kasumi.management.history_assets import (
    descriptions,
    digest,
    inventory,
    message_digest,
    read_asset,
)
from kasumi.management.history_query import Query, positive, radius
from kasumi.management.portraits import Portraits

_LINK = re.compile(
    r"(?i)(?:https?://|//[a-z0-9.-]+\.[a-z]{2,}/|data:)[^\s，。！？；、（）【】《》「」“”]+"
)


def room(peer: Peer) -> str:
    return "g:" + peer.group if peer.group else "u:" + peer.user


class Archive:
    def __init__(
        self,
        opts: Management,
        db: sqlite3.Connection,
        bot: str,
        *,
        history: HistoryOptions | None = None,
        access: Access | None = None,
    ):
        self.opts, self.db, self.bot = opts, db, bot
        self.history, self.access = history or HistoryOptions(), access or Access()
        self.on_clear: Callable[[Peer, bool], None] | None = None
        self.revision = 0
        self.portraits = Portraits(db, self.history, self.access, bot)
        self.portraits.on_remove = self._hide_from_recall
        self.media: OrderedDict[int, tuple[float, Message]] = OrderedDict()
        # Only alternative download addresses for already supplied image attachments.
        # These entries never grant history search, /a read, or access by filename.
        self._photos: OrderedDict[tuple[str, str, int], tuple[float, Peer, Attachment]] = (
            OrderedDict()
        )
        db.executescript("""
            CREATE TABLE IF NOT EXISTS qq_history(
                n INTEGER PRIMARY KEY AUTOINCREMENT,bot TEXT,room TEXT,
                peer TEXT,sender TEXT,label TEXT,body TEXT,media INTEGER,stamp INTEGER
            );
            CREATE INDEX IF NOT EXISTS by_room ON qq_history(bot,room,n);
            CREATE INDEX IF NOT EXISTS archive_by_time ON qq_history(bot,stamp);
            CREATE INDEX IF NOT EXISTS archive_timeline ON qq_history(bot,room,stamp,n);
            CREATE INDEX IF NOT EXISTS archive_author ON qq_history(bot,peer,n);
            CREATE INDEX IF NOT EXISTS archive_label ON qq_history(bot,room,lower(label),sender,n);
            CREATE TABLE IF NOT EXISTS qq_history_meta(
                n INTEGER PRIMARY KEY REFERENCES qq_history(n) ON DELETE CASCADE,
                kind TEXT NOT NULL, hidden INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS qq_history_refs(
                n INTEGER PRIMARY KEY REFERENCES qq_history(n) ON DELETE CASCADE,
                mid BLOB,idx BLOB,parent BLOB,files TEXT
            );
            CREATE INDEX IF NOT EXISTS archive_mid ON qq_history_refs(mid) WHERE mid IS NOT NULL;
            CREATE INDEX IF NOT EXISTS archive_idx ON qq_history_refs(idx) WHERE idx IS NOT NULL;
            CREATE INDEX IF NOT EXISTS archive_parent ON qq_history_refs(parent) WHERE parent IS NOT NULL;
        """)
        if "hidden" not in {row[1] for row in db.execute("PRAGMA table_info(qq_history_meta)")}:
            db.execute("ALTER TABLE qq_history_meta ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0")
        try:
            db.executescript("""
                CREATE VIRTUAL TABLE IF NOT EXISTS qq_fts USING fts5(body,tokenize="trigram");
                CREATE TRIGGER IF NOT EXISTS archive_add AFTER INSERT ON qq_history
                BEGIN INSERT INTO qq_fts(rowid,body) VALUES(new.n,new.body); END;
                CREATE TRIGGER IF NOT EXISTS archive_delete AFTER DELETE ON qq_history
                BEGIN DELETE FROM qq_fts WHERE rowid=old.n; END;
            """)
            self.fts = True
        except sqlite3.OperationalError:
            self.fts = False

    def enabled(self, peer: Peer, *, search: bool = False) -> bool:
        if peer.bot != self.bot or not peer.allowed(self.access):
            return False
        if self.history.record_all and not peer.group:
            return True
        if not self.opts.enabled:
            return False
        if not peer.group:
            return self.opts.archive_private
        return (
            peer.group in self.opts.groups
            and peer.group in self.opts.archive_groups
            and (not search or peer.group in self.opts.member_history_groups)
        )

    def tool_enabled(self, peer: Peer) -> bool:
        # Reading the current chat's long-term archive does not grant management,
        # member commands, attachment downloads or cross-room access.
        if self._collects(peer) and (
            peer.group in self.history.model_search_groups
            if peer.group
            else self.history.model_search_private
        ):
            return True
        return (
            self.opts.enabled
            and self.enabled(peer, search=True)
            and (
                peer.group in self.opts.history_tool_groups
                if peer.group
                else self.opts.history_tool_private
            )
        )

    def cutoff(self) -> int:
        if self.history.record_all:
            return 0
        return int(time.time()) - self.opts.keep_days * 86400

    def purge(self):
        with self.db:
            self.db.execute(
                "DELETE FROM qq_history WHERE bot=? AND stamp<? "
                "AND NOT EXISTS (SELECT 1 FROM qq_history_meta m WHERE m.n=qq_history.n)",
                (self.bot, self.cutoff()),
            )
        self._expire_media()

    def _expire_media(self):
        while self.media and (
            len(self.media) > 256 or next(iter(self.media.values()))[0] <= time.monotonic()
        ):
            self.media.popitem(last=False)
        while self._photos and (
            len(self._photos) > 256 or next(iter(self._photos.values()))[0] <= time.monotonic()
        ):
            self._photos.popitem(last=False)

    def remember_images(self, msg: Message, seconds: int):
        if not msg.attachment_present or msg.ref or msg.quote or not msg.images:
            return
        for asset in msg.assets:
            if (
                asset.kind == "image"
                and asset.url in msg.images
                and asset.size > 0
                and re.fullmatch(r"[a-f0-9]{32}\.(?:png|jpe?g|webp)", asset.name, re.I)
            ):
                key = (room(msg.peer), asset.name.lower(), asset.size)
                self._photos[key] = time.monotonic() + min(600, seconds), msg.peer, asset
                self._photos.move_to_end(key)
        self._expire_media()

    def original_image(self, msg: Message, url: str) -> Attachment | None:
        self._expire_media()
        for asset in msg.assets:
            if asset.kind != "image" or asset.url != url:
                continue
            item = self._photos.get((room(msg.peer), asset.name.lower(), asset.size))
            if not item:
                return None
            expires, author, photo = item
            if (
                expires > time.monotonic()
                and author.bot == msg.peer.bot == self.bot
                and author.allowed(self.access)
                and photo.url != url
            ):
                return photo
        return None

    def _collects(self, peer: Peer) -> bool:
        return self.history.record_all and peer.bot == self.bot and peer.allowed(self.access)

    def recent_group(self, peer: Peer, since: int, limit: int) -> list[tuple[Message, bool]]:
        """Rebuild only public text in the current explicitly authorized room."""
        if (
            not peer.group
            or peer.group not in self.history.model_search_groups
            or not self._collects(peer)
        ):
            return []
        rows = self.db.execute(
            "SELECT peer,label,substr(body,1,400),stamp,kind FROM qq_history "
            "JOIN qq_history_meta USING(n) WHERE bot=? AND room=? AND stamp>=? "
            "AND hidden=0 AND kind IN ('ambient','message','reply') ORDER BY stamp DESC,n DESC LIMIT ?",
            (self.bot, room(peer), since, limit),
        ).fetchall()
        result = []
        for key, label, body, stamp, kind in reversed(rows):
            user = key.rpartition(":")[2]
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", user):
                continue
            author = Peer(self.bot, user, peer.group)
            if key != author.key or not author.allowed(self.access):
                continue
            text = body.partition("\n[引用]\n")[0].partition(" [附件 ")[0] or "[附件或引用]"
            restored = Message(
                author,
                "",
                text,
                sender=label if label != user else "",
                ambient=kind == "ambient",
                sent_at=stamp,
            )
            result.append((restored, kind == "reply"))
        return result

    def capture(self, msg: Message) -> int | None:
        """Return the new row number, zero when not recorded, or None for a replay."""
        if not self._collects(msg.peer):
            return 0
        self._expire_media()
        kind = msg.record_only or ("ambient" if msg.ambient else "message")
        command = parse_incoming(msg, owner=msg.peer.command_owner(self.bot, self.access))
        if command and (
            msg.ambient
            or not command.argument
            or command.name not in {"ask", "new", "stop", "queue", "fork", "takeover"}
        ):
            # A user can delete notes, job results and search hits. Do not copy them into history.
            kind = "command"
            msg = replace(msg, text=f"[命令 /a {command.name}]", quote="")
        return self._insert(msg, kind=kind)

    def delivered(self, msg: Message, body: str, receipt: Receipt) -> None:
        if not self._collects(msg.peer) or not receipt.id:
            return
        kind = "reply" if msg.id else "push"
        if command := parse_incoming(msg, owner=msg.peer.command_owner(self.bot, self.access)):
            if command in (("clear", "confirm"), ("history", "clear confirm")):
                return
            kind = "notice"
            body = f"[命令回执 /a {command.name}]"
        self._insert(msg, body, receipt=receipt, kind=kind)

    def record(self, msg: Message, reply: str = "", *, receipt: Receipt | None = None) -> int:
        """Bounded legacy archives are collected only after dispatch."""
        if self.enabled(msg.peer):
            return self._insert(msg, reply, receipt=receipt) or 0
        return 0

    def _insert(
        self, msg: Message, reply: str = "", *, receipt: Receipt | None = None, kind: str = ""
    ) -> int | None:
        peer = msg.peer
        now = int(time.time())
        stamp = now if reply or msg.sent_at is None else min(now, msg.sent_at)
        if stamp < self.cutoff():
            return 0
        label = "Kasumi" if reply else plain(msg.sender, 40) or peer.user
        sender = "bot" if reply else peer.user
        assets = () if reply or kind == "command" else inventory(msg)
        has_uploads = bool(kind and kind != "command" and not reply and msg.attachment_present)
        media = bool(assets or has_uploads)
        filenames = descriptions(assets)
        if has_uploads:
            # Keep names for display and search without assigning a readable file index.
            known = {a.name for a in assets}
            extra = [
                plain(_LINK.sub("[链接]", name), 80) for name in msg.names if name not in known
            ]
            if extra or not filenames:
                note = "未解析附件" + (" " + "、".join(extra) if extra else "")
                filenames = "、".join(filter(None, (filenames, note)))
        if kind:
            filenames = _LINK.sub("[链接]", filenames)
        content = reply or msg.text
        if not reply and msg.quote:
            content += ("\n[引用]\n" if kind else " ") + msg.quote
        if kind:
            content = _LINK.sub("[链接]", content).replace("\0", "")
        else:
            content = plain(content, 900)
        if media:
            content += " [附件 " + filenames[:180] + "]"
        if not content:
            if not kind:
                return 0
            content = "[引用消息]" if msg.ref else "[空消息]"
        if reply:
            receipt = receipt or Receipt()
            ids = (receipt.id, receipt.index, receipt.reference)
        else:
            ids = (msg.id, msg.index, msg.ref)
        group = room(peer)
        mid, idx, parent = message_digest(ids[0]), digest(ids[1]), digest(ids[2])
        with self.db:
            if (
                kind
                and not reply
                and self.db.execute(
                    # Start with the two indexed digests, never scan a prolific author's history.
                    "SELECT 1 FROM qq_history_refs r CROSS JOIN qq_history h USING(n) "
                    "WHERE (r.mid=? OR r.idx=?) AND h.bot=? AND h.peer=? AND h.sender=? LIMIT 1",
                    (mid, idx, self.bot, peer.key, sender),
                ).fetchone()
            ):
                return None
            result = self.db.execute(
                "INSERT INTO qq_history(bot,room,peer,sender,label,body,media,stamp) VALUES(?,?,?,?,?,?,?,?)",
                (self.bot, group, peer.key, sender, label, content, media, stamp),
            )
            self.db.execute(
                "INSERT INTO qq_history_refs(n,mid,idx,parent,files) VALUES(?,?,?,?,?)",
                (result.lastrowid, mid, idx, parent, filenames),
            )
            if kind:
                self.db.execute(
                    "INSERT INTO qq_history_meta(n,kind) VALUES(?,?)", (result.lastrowid, kind)
                )
                if not reply and kind != "command":
                    self.portraits.observe(msg, result.lastrowid, stamp)
            else:
                self.db.execute(
                    "DELETE FROM qq_history WHERE n IN (SELECT n FROM qq_history "
                    "WHERE bot=? AND room=? AND NOT EXISTS "
                    "(SELECT 1 FROM qq_history_meta m WHERE m.n=qq_history.n) "
                    "ORDER BY stamp DESC,n DESC LIMIT -1 OFFSET ?)",
                    (self.bot, group, self.opts.archive_limit),
                )
        if assets and self.enabled(peer, search=True):
            self.media[result.lastrowid] = (time.monotonic() + 600, replace(msg, text="", quote=""))
            self._expire_media()
        return result.lastrowid

    def _hide_from_recall(self, peer: Peer, number: int | None):
        # Explicit history searches remain available. Do not automatically
        # reintroduce a removed preference or a cleared speaker's old messages.
        self.revision += 1
        if number is not None:
            self.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (number,))
        else:
            self.db.execute(
                "UPDATE qq_history_meta SET hidden=1 WHERE n IN "
                "(SELECT n FROM qq_history WHERE bot=? AND peer=? AND sender=?)",
                (self.bot, peer.key, peer.user),
            )

    def clear(self, peer: Peer, *, whole: bool = False):
        self.revision += 1
        with self.db:
            self.portraits.clear(peer, whole=whole)
            if whole:
                self.db.execute(
                    "DELETE FROM qq_history WHERE bot=? AND room=?", (self.bot, room(peer))
                )
            else:
                self.db.execute(
                    "DELETE FROM qq_history WHERE bot=? AND peer=?", (self.bot, peer.key)
                )
        if self.on_clear:
            self.on_clear(peer, whole)
        for num, (_, msg) in list(self.media.items()):
            if msg.peer == peer or (whole and room(msg.peer) == room(peer)):
                del self.media[num]
        for key, (_, author, _) in list(self._photos.items()):
            if author == peer or (whole and room(author) == room(peer)):
                del self._photos[key]

    def _by_digest(self, scope: tuple, value: bytes | None, *, by_id: bool = False) -> int:
        if not value:
            raise ValueError("消息标识无效。")
        field = "mid" if by_id else "idx"
        matches = self.db.execute(
            "SELECT n FROM qq_history JOIN qq_history_refs USING(n) "
            f"WHERE bot=? AND room=? AND stamp>=? AND {field}=? LIMIT 2",
            (*scope, value),
        ).fetchall()
        return matches[0][0] if len(matches) == 1 else 0

    def _resolve(self, scope: tuple, token: str, reference: str) -> int:
        if token in {"", "quoted"}:
            if not reference:
                raise ValueError("请指定记录编号或引用当前聊天的一条消息。")
            return self._by_digest(scope, digest(reference))
        key, sep, value = token.partition("=")
        if sep and key in {"id", "idx"}:
            return self._by_digest(
                scope, message_digest(value) if key == "id" else digest(value), by_id=key == "id"
            )
        return positive(token.removeprefix("#"))

    def available(self, peer: Peer, num: int) -> bool:
        self._expire_media()
        return bool(
            self.enabled(peer, search=True)
            and num in self.media
            and self.db.execute(
                "SELECT 1 FROM qq_history WHERE bot=? AND room=? AND stamp>=? AND n=? AND media=1",
                (self.bot, room(peer), self.cutoff(), num),
            ).fetchone()
        )

    def _named(self, peer: Peer, name: str) -> tuple[int, int]:
        self._expire_media()
        matches = []
        for n, (_, source) in list(self.media.items()):
            if room(peer) != room(source.peer):
                continue
            for i, asset in enumerate(inventory(source), 1):
                if name and name == asset.name and self.available(peer, n):
                    matches.append((n, i))
                    if len(matches) > 1:
                        raise ValueError(
                            "存在同名附件，请用 /a history files 查找后按编号和 file=序号 读取。"
                        )
        if not matches:
            raise ValueError("没有找到可用附件，请确认文件名和有效期。")
        return matches[0]

    def reopen(self, msg: Message, arg: str) -> Message:
        if not self.enabled(msg.peer, search=True):
            raise ValueError("未开启当前聊天的归档查询。")
        ref, _, prompt = arg.partition(" ")
        if ref.startswith("name="):
            num, which = self._named(msg.peer, ref[5:])
            prompt = f"file={which} " + prompt
        else:
            scope = (self.bot, room(msg.peer), self.cutoff())
            num = self._resolve(scope, ref, msg.ref)
        if self.available(msg.peer, num):
            _, source = self.media[num]
            return read_asset(replace(msg, archive_number=num), source, prompt.strip())
        raise ValueError("附件不在当前聊天或临时链接已过期，请重新发送。")

    def _show(
        self, select: str, params: tuple, row: tuple, page: int = 1, *, personal: bool = False
    ) -> str:
        if page > 1 or len(row[3]) > 1100:
            pages = (len(row[3]) + 1099) // 1100
            if page > pages:
                raise ValueError(f"这条记录只有 {pages} 页。")
            n, stamp, label, body = row
            return f"第 {page}/{pages} 页\n" + self.render(
                [(n, stamp, label, body[(page - 1) * 1100 :])], 1100
            )
        if personal:
            return self.render([row], 1100)
        detail = self.db.execute(
            "SELECT parent,files FROM qq_history_refs WHERE n=?", (row[0],)
        ).fetchone()
        if not detail:
            return self.render([row], 1100)
        parent, files = detail
        result = self.render([row], 1100)
        if files:
            result = result.removesuffix(" [附件 " + files[:180] + "]") + "\n附件 " + files
        if parent:
            # Digest resolution uses the room scope; the final read also applies
            # any per-turn visibility boundary in the rest of the SELECT.
            n = self._by_digest(params[:3], parent)
            if n and n != row[0]:
                source = self.db.execute(select + "AND n=?", (*params, n)).fetchone()
                if source:
                    result += "\n引用 " + self.render([source])
        return result[:1900]

    @staticmethod
    def render(rows: list, limit: int = 120) -> str:
        return (
            "\n".join(
                f"#{n} {time.strftime('%m-%d %H:%M', time.localtime(stamp))} {label[:40]} · {body[:limit]}"
                for n, stamp, label, body in rows
            )
            or "没有找到记录。"
        )

    def _window(self, select: str, scope: tuple, row: tuple, count: int) -> list:
        n, stamp, *_ = row
        args = (*scope, stamp, n, count)
        before = self.db.execute(
            select + "AND (stamp,n)<(?,?) ORDER BY stamp DESC,n DESC LIMIT ?", args
        ).fetchall()
        after = self.db.execute(
            select + "AND (stamp,n)>(?,?) ORDER BY stamp,n LIMIT ?", args
        ).fetchall()
        return [*reversed(before), row, *after]

    def search(
        self,
        peer: Peer,
        arg: str,
        *,
        admin: bool = False,
        read_only: bool = False,
        reference: str = "",
        before: int = 0,
        subject: str | None = None,
    ) -> str:
        if read_only:
            if admin or not self.tool_enabled(peer):
                raise ValueError("未开启当前聊天的模型检索。")
        elif not self.enabled(peer, search=not admin):
            raise ValueError("未开启当前聊天的归档查询。")
        key, _, rest = arg.partition(" ")
        scope = (self.bot, room(peer), self.cutoff())
        query = None
        if arg and key not in {"show", "around", "clear", "status"}:
            query = Query.parse(
                arg,
                fts=self.fts,
                scope=scope,
                requester=peer.user if read_only else "",
                resolve_author=bool(read_only and peer.group and self.history.record_all),
            )
            if query.source:
                from kasumi.management.recall_query import Query as RecallQuery
                from kasumi.management.recall_query import author

                ignored = frozenset(self.access.ignored_users)
                target = author(
                    self.db,
                    RecallQuery(peer, before or 2**62, (), reference, ignored, "", 0),
                    query.source,
                    "",
                )
                if not target or target in ignored or (subject is not None and subject != target):
                    return "当前聊天无法唯一确定这位发言者。"
                subject = target
        params = scope
        where = (
            "FROM qq_history WHERE bot=? AND room=? AND stamp>=? "
            "AND NOT EXISTS (SELECT 1 FROM qq_history_meta m WHERE m.n=qq_history.n "
            "AND m.kind IN ('command','notice')) "
        )
        label = "label"
        if read_only:
            # Missing display names are stored as the sender's raw OpenID.
            # The model can filter by the current speaker without seeing it.
            label = (
                "CASE WHEN label=sender THEN '群友' ELSE label END"
                if peer.group
                else ("CASE WHEN sender='bot' THEN 'Kasumi' ELSE '对方' END")
            )
            if before:
                where += "AND n<? "
                params = (*scope, before)
            where += "AND NOT EXISTS (SELECT 1 FROM qq_history_meta m WHERE m.n=qq_history.n AND m.hidden=1) "
            if self.access.ignored_users:
                ignored = self.access.ignored_users
                where += "AND peer NOT IN (" + ",".join("?" for _ in ignored) + ") "
                params = (*params, *(Peer(peer.bot, user, peer.group).key for user in ignored))
            if subject is not None:
                if not subject or not peer.group or subject in self.access.ignored_users:
                    return "没有找到记录。"
                where += "AND sender=? "
                params = (*params, subject)
                if subject != "bot":
                    where += (
                        "AND peer=? AND EXISTS (SELECT 1 FROM qq_history_meta m "
                        "WHERE m.n=qq_history.n AND m.kind IN ('ambient','message','import')) "
                    )
                    params = (*params, Peer(peer.bot, subject, peer.group).key)
        personal = bool(read_only and subject and subject != "bot")

        def excerpts(rows, term=""):
            # Strip embedded quotes before regex matching, snippet offsets or
            # pagination. A hit in another author's quote is not a match.
            for row in rows:
                if not personal:
                    yield row
                elif (text := personal_text(row[3])) and term.casefold() in text.casefold():
                    if attribution.check(
                        self.db,
                        peer.bot,
                        room(peer),
                        row[0],
                        subject,
                        row[1],
                        row[3],
                        before or attribution.END,
                        frozenset(self.access.ignored_users),
                        thorough=True,
                    ):
                        continue
                    yield (*row[:3], text)

        select = f"SELECT n,stamp,{label},body " + where
        if key == "clear":
            if read_only or arg != "clear confirm":
                raise ValueError("清除归档需手动确认。")
            self.clear(peer, whole=admin)
            return "已清除该群归档。" if admin else "已清除本人在当前聊天中的归档。"
        if not arg or arg == "status":
            count = self.db.execute("SELECT count(*) " + where, params).fetchone()[0]
            retention = "长期保留" if self.history.record_all else f"保留 {self.opts.keep_days} 天"
            return f"当前归档 {count} 条 · {retention} · {'FTS5' if self.fts else '文本检索'}"
        if key in {"show", "around"}:
            target, _, option = rest.partition(" ")
            n = self._resolve(scope, target, reference)
            row = next(excerpts(self.db.execute(select + "AND n=?", (*params, n))), None)
            if not row:
                return "没有找到记录。"
            if key == "show":
                return self._show(
                    select,
                    params,
                    row,
                    positive(option.removeprefix("page=")) if option else 1,
                    personal=personal,
                )
            count = radius(option.removeprefix("context=")) if option else 2
            return self.render(list(excerpts(self._window(select, params, row, count))))
        if query is None:
            raise ValueError("无效的查询。")
        if key == "files":
            if personal:
                return "附件名不作为个人经历的依据。"
            select = f"SELECT n,stamp,{label}," + query.filename_sql + " " + where
        rows = query.rows(
            excerpts(
                self.db.execute(select + query.where, (*params, *query.args)),
                "" if query.match else query.term,
            )
        )
        if query.context:
            unique = {row[0]: row for row in rows}
            for hit in rows:
                for row in excerpts(self._window(select, params, hit, query.context)):
                    unique.setdefault(row[0], row)
            rows = sorted(unique.values(), key=lambda r: (r[1], r[0]), reverse=not query.ascending)
        return self.render(rows)
