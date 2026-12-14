"""Search only messages Kasumi was allowed to observe. Do not persist attachment URLs."""

import sqlite3
import time
from collections import OrderedDict
from dataclasses import replace

from kasumi.config import Management
from kasumi.core.conversation import Message, Peer
from kasumi.core.groups import plain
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

    def record(self, msg: Message, reply: str = ""):
        peer = msg.peer
        if not self.enabled(peer):
            return
        now = int(time.time())
        stamp = now if reply or msg.sent_at is None else min(now, msg.sent_at)
        if stamp < self.cutoff():
            return
        label = "Kasumi" if reply else plain(msg.sender, 40) or peer.user
        sender = "bot" if reply else peer.user
        media = bool(msg.has_media and not reply)
        content = plain(reply or msg.text, 900)
        if media:
            content += " [附件 " + "、".join(plain(name, 80) for name in msg.names)[:180] + "]"
        if not content:
            return
        group = room(peer)
        with self.db:
            result = self.db.execute(
                "INSERT INTO qq_history(bot,room,peer,sender,label,body,media,stamp) VALUES(?,?,?,?,?,?,?,?)",
                (self.bot, group, peer.key, sender, label, content, media, stamp),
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

    def reopen(self, msg: Message, arg: str) -> Message:
        if not self.enabled(msg.peer, search=True):
            raise ValueError("未开启当前聊天的归档查询。")
        ref, _, prompt = arg.partition(" ")
        num = positive(ref)
        self._expire_media()
        if (
            num in self.media
            and self.db.execute(
                "SELECT 1 FROM qq_history WHERE bot=? AND room=? AND n=? AND media=1 AND stamp>=?",
                (self.bot, room(msg.peer), num, self.cutoff()),
            ).fetchone()
        ):
            _, source = self.media[num]
            return replace(
                msg,
                text=prompt.strip() or "请概括这份附件。",
                images=source.images,
                files=source.files,
                pdf=source.pdf,
                quote="",
                names=source.names,
            )
        raise ValueError("附件不在当前聊天或临时链接已过期，请重新发送。")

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

    def search(self, peer: Peer, arg: str, *, admin: bool = False, read_only: bool = False) -> str:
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
            n = positive(target)
            row = self.db.execute(select + "AND n=?", (*scope, n)).fetchone()
            if not row:
                return "没有找到记录。"
            if key == "show":
                return self.render([row], 1100)
            count = radius(option.removeprefix("context=")) if option else 2
            return self.render(self._window(select, scope, row, count))
        query = Query.parse(arg, fts=self.fts)
        rows = query.rows(self.db.execute(select + query.where, (*scope, *query.args)))
        if query.context:
            unique = {row[0]: row for row in rows}
            for hit in rows:
                for row in self._window(select, scope, hit, query.context):
                    unique.setdefault(row[0], row)
            rows = sorted(unique.values(), key=lambda r: (r[1], r[0]), reverse=not query.ascending)
        return self.render(rows)
