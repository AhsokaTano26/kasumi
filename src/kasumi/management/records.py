"""Local QQ directory built from events. Never store complete gateway frames."""

import hashlib
import re
import secrets
import sqlite3
import time

from kasumi.core.conversation import Peer


def valid(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) is not None


def short(raw: object, size: int = 100) -> str:
    return " ".join(raw.split())[:size] if isinstance(raw, str) else ""


def target(peer: Peer) -> tuple[str, str]:
    return ("group", peer.group) if peer.group else ("user", peer.user)


def accepts_push(db: sqlite3.Connection, peer: Peer) -> bool:
    """No opt-out on record. The actual send still requires a fresh QQ grant."""
    row = db.execute(
        "SELECT allowed FROM qq_contacts WHERE bot=? AND kind=? AND oid=?",
        (peer.bot, *target(peer)),
    ).fetchone()
    return not row or bool(row[0])


class Records:
    def __init__(self, db: sqlite3.Connection, bot: str):
        self.db, self.bot = db, bot
        db.executescript("""
            CREATE TABLE IF NOT EXISTS qq_contacts(
                bot TEXT,kind TEXT,oid TEXT,allowed INTEGER,updated INTEGER,first_seen INTEGER,
                PRIMARY KEY(bot,kind,oid)
            );
            CREATE TABLE IF NOT EXISTS qq_events(
                bot TEXT,tag TEXT,body TEXT,received INTEGER,PRIMARY KEY(bot,tag)
            );
            CREATE TABLE IF NOT EXISTS qq_names(
                bot TEXT,kind TEXT,oid TEXT,label TEXT,members INTEGER,stamp INTEGER,
                PRIMARY KEY(bot,kind,oid)
            );
            CREATE TABLE IF NOT EXISTS qq_greetings(
                bot TEXT,oid TEXT,added INTEGER,scene INTEGER,PRIMARY KEY(bot,oid)
            );
            CREATE TABLE IF NOT EXISTS qq_tickets(
                bot TEXT,tid TEXT,peer TEXT,body TEXT,created INTEGER,closed INTEGER DEFAULT 0,
                PRIMARY KEY(bot,tid)
            );
            CREATE INDEX IF NOT EXISTS tickets_by_peer ON qq_tickets(peer,created);
            CREATE TABLE IF NOT EXISTS qq_sent(
                bot TEXT,msg TEXT,kind TEXT,oid TEXT,created INTEGER,PRIMARY KEY(bot,msg)
            );
            CREATE TABLE IF NOT EXISTS qq_push(
                bot TEXT,kind TEXT,oid TEXT,stamp REAL
            );
            CREATE INDEX IF NOT EXISTS push_by_bot ON qq_push(bot,kind,stamp);
            CREATE INDEX IF NOT EXISTS push_by_target ON qq_push(bot,kind,oid,stamp);
        """)

    def purge(self, days: int):
        now = int(time.time())
        with self.db:
            self.db.execute(
                "DELETE FROM qq_names WHERE bot=? AND stamp<?", (self.bot, now - 86400 * days)
            )
            self.db.execute(
                "DELETE FROM qq_greetings WHERE bot=? AND added<=?", (self.bot, now - 120)
            )
            self.db.execute(
                "DELETE FROM qq_events WHERE bot=? AND received<?", (self.bot, now - 86400 * days)
            )
            self.db.execute(
                "DELETE FROM qq_tickets WHERE bot=? AND created<?", (self.bot, now - 86400 * days)
            )
            self.db.execute("DELETE FROM qq_sent WHERE bot=? AND created<?", (self.bot, now - 120))
            self.db.execute("DELETE FROM qq_push WHERE bot=? AND stamp<=?", (self.bot, now - 86400))

    def update(self, kind: str, oid: str, allowed: bool, stamp: int) -> bool:
        with self.db:
            return bool(
                self.db.execute(
                    "INSERT INTO qq_contacts(bot,kind,oid,allowed,updated) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(bot,kind,oid) DO UPDATE SET allowed=excluded.allowed,updated=excluded.updated "
                    "WHERE excluded.updated>updated OR (excluded.updated=updated AND excluded.allowed<allowed)",
                    (self.bot, kind, oid, allowed, stamp),
                ).rowcount
            )

    def greeting(self, oid: str, added: int, scene: int):
        with self.db:
            self.db.execute("DELETE FROM qq_greetings WHERE bot=? AND oid=?", (self.bot, oid))
            if time.time() - 120 < added <= time.time() + 5:
                self.db.execute(
                    "INSERT INTO qq_greetings VALUES (?,?,?,?)", (self.bot, oid, added, scene)
                )

    def take_greeting(self, oid: str, sent: int | None) -> int | None:
        row = self.db.execute(
            "SELECT added,scene FROM qq_greetings WHERE bot=? AND oid=?", (self.bot, oid)
        ).fetchone()
        if not row or (sent is not None and sent < row[0]):
            return None
        with self.db:
            claimed = self.db.execute(
                "DELETE FROM qq_greetings WHERE bot=? AND oid=? AND added=?",
                (self.bot, oid, row[0]),
            ).rowcount
        if claimed and -5 <= time.time() - row[0] < 120 and (sent is None or sent < row[0] + 120):
            return row[1]
        return None

    def first(self, peer: Peer) -> bool:
        with self.db:
            return bool(
                self.db.execute(
                    "INSERT INTO qq_contacts(bot,kind,oid,allowed,updated,first_seen) VALUES(?,?,?,1,0,?) "
                    "ON CONFLICT(bot,kind,oid) DO UPDATE SET first_seen=excluded.first_seen WHERE first_seen IS NULL",
                    (self.bot, *target(peer), int(time.time())),
                ).rowcount
            )

    def may_push(self, peer: Peer) -> bool:
        return peer.bot == self.bot and accepts_push(self.db, peer)

    def reserve_push(self, peer: Peer, *, now: float | None = None) -> bool:
        """Reserve before POST. An unknown delivery outcome still consumes a slot."""
        if peer.bot != self.bot:
            return False
        now = time.time() if now is None else now
        kind, oid = target(peer)
        with self.db:
            self.db.execute(
                "DELETE FROM qq_push WHERE bot=? AND kind=? AND stamp<=?",
                (self.bot, kind, now - 86400),
            )
            minute, second = self.db.execute(
                "SELECT count(*),count(*) FILTER (WHERE stamp>?) FROM qq_push WHERE bot=? AND kind=? AND stamp>?",
                (now - 1, self.bot, kind, now - 60),
            ).fetchone()
            if minute >= 30 or (kind == "user" and second >= 5):
                return False
            day, recent = self.db.execute(
                "SELECT count(*),count(*) FILTER (WHERE stamp>?) FROM qq_push WHERE bot=? AND kind=? AND oid=?",
                (now - 60, self.bot, kind, oid),
            ).fetchone()
            if day >= 1000 or recent >= 20:
                return False
            self.db.execute("INSERT INTO qq_push VALUES (?,?,?,?)", (self.bot, kind, oid, now))
        return True

    def event(self, identity: str, text: str) -> bool:
        tag = hashlib.sha256(identity.encode()).hexdigest()
        with self.db:
            return bool(
                self.db.execute(
                    "INSERT OR IGNORE INTO qq_events VALUES(?,?,?,?)",
                    (self.bot, tag, text[:600], int(time.time())),
                ).rowcount
            )

    def remember_name(self, kind: str, oid: str, name: object, members: object = None):
        if not (label := short(name, 48)):
            return
        count = members if type(members) is int and 0 <= members < 1_000_000 else None
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO qq_names VALUES(?,?,?,?,?,?)",
                (self.bot, kind, oid, label, count, int(time.time())),
            )

    def directory(
        self, kind: str, word: str, page: int, groups: list[str], ignored: list[str]
    ) -> str:
        rows = self.db.execute(
            "WITH ids AS (SELECT oid FROM qq_contacts WHERE bot=? AND kind=? "
            "UNION SELECT oid FROM qq_names WHERE bot=? AND kind=?) "
            "SELECT ids.oid,c.allowed,n.label,n.members FROM ids "
            "LEFT JOIN qq_contacts c ON c.oid=ids.oid AND c.bot=? AND c.kind=? "
            "LEFT JOIN qq_names n ON n.oid=ids.oid AND n.bot=? AND n.kind=? "
            "ORDER BY max(coalesce(c.updated,0),coalesce(n.stamp,0)) DESC,ids.oid",
            (self.bot, kind) * 4,
        )
        entries = []
        skip = (page - 1) * 6
        for oid, allowed, name, count in rows:
            if (kind == "group" and oid not in groups) or (kind == "user" and oid in ignored):
                continue
            if word not in oid.casefold() and word not in (name or "").casefold():
                continue
            if skip:
                skip -= 1
                continue
            label = oid + (" · " + name if name else "")
            if count is not None:
                label += f" · {count} 人"
            if allowed == 0:
                label += " · 已关闭推送或已移除"
            entries.append(label)
            if len(entries) == 6:
                break
        return "\n".join(entries) or "暂无匹配的关系记录。"

    def recent(self, kind: str, page: int) -> str:
        if kind == "events":
            rows = self.db.execute(
                "SELECT body FROM qq_events WHERE bot=? ORDER BY rowid DESC LIMIT 2 OFFSET ?",
                (self.bot, (page - 1) * 2),
            ).fetchall()
            return "\n".join(x[0] for x in rows) or "暂无事件。"
        if kind == "sent":
            rows = self.db.execute(
                "SELECT msg,kind,oid FROM qq_sent WHERE bot=? AND created>? ORDER BY rowid DESC LIMIT 4 OFFSET ?",
                (self.bot, int(time.time()) - 120, (page - 1) * 4),
            ).fetchall()
            return (
                "\n".join(f"{msg} · {category} {oid}" for msg, category, oid in rows)
                or "暂无可撤回的消息。"
            )
        raise ValueError("未知记录类型。")

    def note_sent(self, peer: Peer, mid: str) -> None:
        now = int(time.time())
        if not re.fullmatch(r"[A-Za-z0-9_+=.-]{1,512}", mid) or mid in (".", ".."):
            return
        with self.db:
            self.db.execute("DELETE FROM qq_sent WHERE bot=? AND created<=?", (self.bot, now - 120))
            self.db.execute(
                "INSERT OR REPLACE INTO qq_sent VALUES(?,?,?,?,?)",
                (self.bot, mid, *target(peer), now),
            )

    def take_message(self, mid: str) -> tuple[str, str] | None:
        with self.db:
            row = self.db.execute(
                "SELECT kind,oid FROM qq_sent WHERE bot=? AND msg=? AND created>?",
                (self.bot, mid, int(time.time()) - 120),
            ).fetchone()
            if (
                row
                and self.db.execute(
                    "DELETE FROM qq_sent WHERE bot=? AND msg=?", (self.bot, mid)
                ).rowcount
            ):
                return row
        return None

    def ticket(self, peer: Peer, body: str) -> str:
        if not body or len(body) > 240:
            raise ValueError("用法 /a request 内容，最长 240 字。")
        now = int(time.time())
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            rows = self.db.execute(
                "SELECT body FROM qq_tickets WHERE peer=? AND created>?", (peer.key, now - 86400)
            ).fetchall()
            if (body,) in rows:
                raise ValueError("相同请求已登记，请勿重复提交。")
            if len(rows) >= 3:
                raise ValueError("已达到 24 小时内 3 次的请求上限。")
            tid = secrets.token_hex(5)
            self.db.execute(
                "INSERT INTO qq_tickets(bot,tid,peer,body,created) VALUES(?,?,?,?,?)",
                (self.bot, tid, peer.key, body, now),
            )
            return tid

    def tickets(self, page: int) -> str:
        rows = self.db.execute(
            "SELECT tid,peer,body FROM qq_tickets WHERE bot=? AND closed=0 "
            "ORDER BY created DESC,rowid DESC LIMIT 3 OFFSET ?",
            (self.bot, (page - 1) * 3),
        ).fetchall()
        return (
            "\n".join(f"{tid} · {key}\n{text}" for tid, key, text in rows) or "暂无待处理的请求。"
        )

    def resolve(self, tid: str) -> bool:
        with self.db:
            return bool(
                self.db.execute(
                    "UPDATE qq_tickets SET closed=1 WHERE bot=? AND tid=? AND closed=0",
                    (self.bot, tid),
                ).rowcount
            )

    def clear(self, peer: Peer):
        with self.db:
            self.db.execute("DELETE FROM qq_tickets WHERE peer=?", (peer.key,))
            if not peer.group:
                self.db.execute(
                    "DELETE FROM qq_names WHERE bot=? AND kind='user' AND oid=?",
                    (self.bot, peer.user),
                )
                self.db.execute(
                    "DELETE FROM qq_greetings WHERE bot=? AND oid=?", (self.bot, peer.user)
                )
                self.db.execute(
                    "UPDATE qq_contacts SET first_seen=NULL WHERE bot=? AND kind='user' AND oid=?",
                    (self.bot, peer.user),
                )
