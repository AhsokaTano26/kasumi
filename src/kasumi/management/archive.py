"""Search only messages Kasumi was allowed to observe. Do not persist attachment URLs."""

import sqlite3
import time
from collections import OrderedDict
from dataclasses import replace
from datetime import datetime

from kasumi.config import Management
from kasumi.core.conversation import Message, Peer
from kasumi.core.groups import plain
from kasumi.management.records import valid


def room(peer: Peer) -> str:
    return "g:" + peer.group if peer.group else "u:" + peer.user


def positive(value: str) -> int:
    if not value.isdecimal() or len(value) > 15 or int(value) < 1:
        raise ValueError("无效的记录编号或页码。")
    return int(value)


class Archive:
    def __init__(self, opts: Management, db: sqlite3.Connection, bot: str):
        self.opts, self.db, self.bot = opts, db, bot
        self.media: OrderedDict[int, tuple[float, Message]] = OrderedDict()
        self.next_purge = 0.0
        db.executescript("""
            CREATE TABLE IF NOT EXISTS qq_history(
                n INTEGER PRIMARY KEY AUTOINCREMENT,bot TEXT,room TEXT,
                peer TEXT,sender TEXT,label TEXT,body TEXT,media INTEGER,stamp INTEGER
            );
            CREATE INDEX IF NOT EXISTS by_room ON qq_history(bot,room,n);
            CREATE INDEX IF NOT EXISTS archive_by_time ON qq_history(bot,stamp);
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
        return peer.group in self.opts.archive_groups and (
            not search or peer.group in self.opts.member_history_groups
        )

    def purge(self):
        cutoff = int(time.time()) - self.opts.keep_days * 86400
        with self.db:
            self.db.execute("DELETE FROM qq_history WHERE bot=? AND stamp<?", (self.bot, cutoff))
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
                (self.bot, group, peer.key, sender, label, content, media, int(time.time())),
            )
            self.db.execute(
                "DELETE FROM qq_history WHERE n IN (SELECT n FROM qq_history "
                "WHERE bot=? AND room=? ORDER BY n DESC LIMIT -1 OFFSET ?)",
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
                "SELECT 1 FROM qq_history WHERE bot=? AND room=? AND n=? AND media=1",
                (self.bot, room(msg.peer), num),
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

    def search(self, peer: Peer, arg: str, *, admin: bool = False) -> str:
        if not self.enabled(peer, search=not admin):
            raise ValueError("未开启当前聊天的归档查询。")
        key, _, rest = arg.partition(" ")
        scope = (self.bot, room(peer))
        select = "SELECT n,stamp,label,body FROM qq_history WHERE bot=? AND room=? "
        if arg == "clear confirm":
            self.clear(peer, whole=admin)
            return "已清除该群归档。" if admin else "已清除本人在当前聊天中的归档。"
        if not arg or arg == "status":
            count = self.db.execute(
                "SELECT count(*) FROM qq_history WHERE bot=? AND room=?", scope
            ).fetchone()[0]
            return f"当前归档 {count} 条 · 保留 {self.opts.keep_days} 天 · {'FTS5' if self.fts else '文本检索'}"
        if key in {"show", "around"}:
            n = positive(rest)
            row = self.db.execute(select + "AND n=?", (*scope, n)).fetchone()
            if not row:
                return "没有找到记录。"
            if key == "show":
                return self.render([row], 1100)
            before = self.db.execute(
                select + "AND n<? ORDER BY n DESC LIMIT 2", (*scope, n)
            ).fetchall()
            after = self.db.execute(select + "AND n>? ORDER BY n LIMIT 2", (*scope, n)).fetchall()
            return self.render([*reversed(before), row, *after])
        values = list(scope)
        page = 1
        if key == "files":
            select += "AND media=1 "
            arg = rest
        words = []
        for word in arg.split():
            name, sep, value = word.partition("=")
            if sep and name == "from":
                if not valid(value):
                    raise ValueError("发言人需要填写 OpenID 或 bot。")
                select += "AND sender=? "
                values.append(value)
            elif sep and name in ("after", "before"):
                try:
                    stamp = int(datetime.strptime(value, "%Y-%m-%d").timestamp())
                except (ValueError, OverflowError, OSError):
                    raise ValueError("日期格式为 YYYY-MM-DD。") from None
                select += "AND stamp>=? " if name == "after" else "AND stamp<? "
                values.append(stamp)
            elif sep and name == "page":
                page = positive(value)
                if page > 100000:
                    raise ValueError("页码过大。")
            else:
                words.append(word)
        query = " ".join(words)
        if len(query) > 100 or "\0" in query:
            raise ValueError("关键词限 100 字。")
        if self.fts and len(query) >= 3:
            select += "AND n IN (SELECT rowid FROM qq_fts WHERE qq_fts MATCH ?) "
            values.append('"' + query.replace('"', '""') + '"')
        elif query:
            select += "AND instr(lower(body),lower(?))>0 "
            values.append(query)
        return self.render(
            self.db.execute(
                select + "ORDER BY n DESC LIMIT 5 OFFSET ?", (*values, (page - 1) * 5)
            ).fetchall()
        )
