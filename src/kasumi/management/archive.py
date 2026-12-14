"""Search only messages Kasumi was allowed to observe. Do not persist attachment URLs."""

import sqlite3
import time
from collections import OrderedDict
from dataclasses import replace

from kasumi.config import Management
from kasumi.core.conversation import Message, Peer, Receipt
from kasumi.core.groups import plain
from kasumi.management.history_assets import descriptions, digest, inventory, read_asset
from kasumi.management.history_query import Query, positive, radius


def room(peer: Peer) -> str:
    return "g:" + peer.group if peer.group else "u:" + peer.user


class Archive:
    def __init__(self, opts: Management, db: sqlite3.Connection, bot: str):
        self.opts, self.db, self.bot = opts, db, bot
        self.media: OrderedDict[int, tuple[float, Message]] = OrderedDict()
        db.executescript("""
            CREATE TABLE IF NOT EXISTS qq_history(
                n INTEGER PRIMARY KEY AUTOINCREMENT,bot TEXT,room TEXT,
                peer TEXT,sender TEXT,label TEXT,body TEXT,media INTEGER,stamp INTEGER
            );
            CREATE INDEX IF NOT EXISTS by_room ON qq_history(bot,room,n);
            CREATE INDEX IF NOT EXISTS archive_by_time ON qq_history(bot,stamp);
            CREATE INDEX IF NOT EXISTS archive_timeline ON qq_history(bot,room,stamp,n);
            CREATE TABLE IF NOT EXISTS qq_history_refs(
                n INTEGER PRIMARY KEY REFERENCES qq_history(n) ON DELETE CASCADE,
                mid BLOB,idx BLOB,parent BLOB,files TEXT
            );
            CREATE INDEX IF NOT EXISTS archive_mid ON qq_history_refs(mid) WHERE mid IS NOT NULL;
            CREATE INDEX IF NOT EXISTS archive_idx ON qq_history_refs(idx) WHERE idx IS NOT NULL;
        """)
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
        if not self.opts.enabled or peer.bot != self.bot:
            return False
        if not peer.group:
            return self.opts.archive_private
        return (
            peer.group in self.opts.groups
            and peer.group in self.opts.archive_groups
            and (not search or peer.group in self.opts.member_history_groups)
        )

    def tool_enabled(self, peer: Peer) -> bool:
        return self.enabled(peer, search=True) and (
            peer.group in self.opts.history_tool_groups
            if peer.group
            else self.opts.history_tool_private
        )

    def cutoff(self) -> int:
        return int(time.time()) - self.opts.keep_days * 86400

    def purge(self):
        with self.db:
            self.db.execute(
                "DELETE FROM qq_history WHERE bot=? AND stamp<?", (self.bot, self.cutoff())
            )
        self._expire_media()

    def _expire_media(self):
        while self.media and (
            len(self.media) > 256 or next(iter(self.media.values()))[0] <= time.monotonic()
        ):
            self.media.popitem(last=False)

    def record(self, msg: Message, reply: str = "", *, receipt: Receipt | None = None):
        peer = msg.peer
        if not self.enabled(peer):
            return
        now = int(time.time())
        stamp = now if reply or msg.sent_at is None else min(now, msg.sent_at)
        if stamp < self.cutoff():
            return
        label = "Kasumi" if reply else plain(msg.sender, 40) or peer.user
        sender = "bot" if reply else peer.user
        assets = () if reply else inventory(msg)
        media = bool(assets)
        filenames = descriptions(assets)
        content = plain(reply or msg.text, 900)
        if not reply and msg.quote:
            content = plain(content + " " + msg.quote, 900)
        if media:
            content += " [附件 " + filenames[:180] + "]"
        if not content:
            return
        if reply:
            receipt = receipt or Receipt()
            ids = (receipt.id, receipt.index, receipt.reference)
        else:
            ids = (msg.id, msg.index, msg.ref)
        group = room(peer)
        with self.db:
            result = self.db.execute(
                "INSERT INTO qq_history(bot,room,peer,sender,label,body,media,stamp) VALUES(?,?,?,?,?,?,?,?)",
                (self.bot, group, peer.key, sender, label, content, media, stamp),
            )
            self.db.execute(
                "INSERT INTO qq_history_refs(n,mid,idx,parent,files) VALUES(?,?,?,?,?)",
                (result.lastrowid, *map(digest, ids), filenames),
            )
            self.db.execute(
                "DELETE FROM qq_history WHERE n IN (SELECT n FROM qq_history "
                "WHERE bot=? AND room=? ORDER BY stamp DESC,n DESC LIMIT -1 OFFSET ?)",
                (self.bot, group, self.opts.archive_limit),
            )
        if media:
            self.media[result.lastrowid] = (time.monotonic() + 600, replace(msg, text="", quote=""))
            self._expire_media()

    def clear(self, peer: Peer, *, whole: bool = False):
        with self.db:
            if whole:
                self.db.execute(
                    "DELETE FROM qq_history WHERE bot=? AND room=?", (self.bot, room(peer))
                )
            else:
                self.db.execute(
                    "DELETE FROM qq_history WHERE bot=? AND peer=?", (self.bot, peer.key)
                )
        for num, (_, msg) in list(self.media.items()):
            if msg.peer == peer or (whole and room(msg.peer) == room(peer)):
                del self.media[num]

    def _by_digest(self, scope: tuple, value: bytes | None, *, by_id: bool = False) -> int:
        if not value:
            raise ValueError("消息标识无效。")
        field = "mid" if by_id else "idx"
        match = self.db.execute(
            "SELECT n FROM qq_history JOIN qq_history_refs USING(n) "
            f"WHERE bot=? AND room=? AND stamp>=? AND {field}=? ORDER BY n DESC LIMIT 1",
            (*scope, value),
        ).fetchone()
        return match[0] if match else 0

    def _resolve(self, scope: tuple, token: str, reference: str) -> int:
        if token in {"", "quoted"}:
            if not reference:
                raise ValueError("请指定记录编号或引用当前聊天的一条消息。")
            return self._by_digest(scope, digest(reference))
        key, sep, value = token.partition("=")
        if sep and key in {"id", "idx"}:
            return self._by_digest(scope, digest(value), by_id=key == "id")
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

    def _show(self, select: str, scope: tuple, row: tuple) -> str:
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
            n = self._by_digest(scope, parent)
            if n and n != row[0]:
                source = self.db.execute(select + "AND n=?", (*scope, n)).fetchone()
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
    ) -> str:
        if not self.enabled(peer, search=not admin):
            raise ValueError("未开启当前聊天的归档查询。")
        key, _, rest = arg.partition(" ")
        scope = (self.bot, room(peer), self.cutoff())
        where = "FROM qq_history WHERE bot=? AND room=? AND stamp>=? "
        select = "SELECT n,stamp,label,body " + where
        if key == "clear":
            if read_only or arg != "clear confirm":
                raise ValueError("清除归档需手动确认。")
            self.clear(peer, whole=admin)
            return "已清除该群归档。" if admin else "已清除本人在当前聊天中的归档。"
        if not arg or arg == "status":
            count = self.db.execute("SELECT count(*) " + where, scope).fetchone()[0]
            return f"当前归档 {count} 条 · 保留 {self.opts.keep_days} 天 · {'FTS5' if self.fts else '文本检索'}"
        if key in {"show", "around"}:
            target, _, option = rest.partition(" ")
            n = self._resolve(scope, target, reference)
            row = self.db.execute(select + "AND n=?", (*scope, n)).fetchone()
            if not row:
                return "没有找到记录。"
            if key == "show":
                return self._show(select, scope, row)
            count = radius(option.removeprefix("context=")) if option else 2
            return self.render(self._window(select, scope, row, count))
        query = Query.parse(arg, fts=self.fts, scope=scope)
        if key == "files":
            select = "SELECT n,stamp,label," + query.filename_sql + " " + where
        rows = query.rows(self.db.execute(select + query.where, (*scope, *query.args)))
        if query.context:
            unique = {row[0]: row for row in rows}
            for hit in rows:
                for row in self._window(select, scope, hit, query.context):
                    unique.setdefault(row[0], row)
            rows = sorted(unique.values(), key=lambda r: (r[1], r[0]), reverse=not query.ascending)
        return self.render(rows)
