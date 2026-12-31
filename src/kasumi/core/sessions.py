"""Snapshot small, bounded conversations in SQLite. All mutations are synchronous
and transactional; the orchestrator serializes turns for a given session.
"""

import json
import secrets
import sqlite3
import time
from pathlib import Path
from typing import NamedTuple

from kasumi.core.attachments import attachment_labels
from kasumi.core.background import Queue, Wake
from kasumi.core.memory import Notebook
from kasumi.core.sticker_store import install as install_stickers


class Session(NamedTuple):
    id: str
    turns: int
    title: str
    serial: int
    model: str | None


type History = list[tuple[str, str]]


def install_quota(db: sqlite3.Connection):
    """The quota CLI only needs these four ledgers, never chat or memory tables."""
    db.executescript("""
        CREATE TABLE IF NOT EXISTS quota_usage(
            id INTEGER PRIMARY KEY AUTOINCREMENT, account BLOB NOT NULL,
            ts INTEGER NOT NULL, amount INTEGER NOT NULL, pending INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS quota_by_account ON quota_usage(account,ts);
        CREATE INDEX IF NOT EXISTS quota_by_time ON quota_usage(ts);
        CREATE TABLE IF NOT EXISTS quota_links(
            account BLOB PRIMARY KEY, association BLOB NOT NULL, ts INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS quota_by_link ON quota_links(association);
        CREATE TABLE IF NOT EXISTS quota_pool(
            reservation INTEGER PRIMARY KEY, app BLOB NOT NULL, ts INTEGER NOT NULL,
            amount INTEGER NOT NULL, pending INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS quota_pool_period ON quota_pool(app,ts);
        CREATE TABLE IF NOT EXISTS quota_plans(
            app BLOB PRIMARY KEY, created INTEGER NOT NULL, deadline INTEGER NOT NULL,
            amount INTEGER NOT NULL, active INTEGER NOT NULL,
            since INTEGER NOT NULL, opening INTEGER NOT NULL
        );
    """)


class Store:
    def __init__(self, path: Path, turns: int, chars: int):
        self.turns, self.chars = turns, chars
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.touch(mode=0o600, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=3)
        self.db.executescript("""
            PRAGMA foreign_keys=ON;
            PRAGMA secure_delete=ON;
            CREATE TABLE IF NOT EXISTS chats (
                peer TEXT PRIMARY KEY, active TEXT, model TEXT
            );
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY, peer TEXT NOT NULL,
                turns INTEGER NOT NULL, history TEXT NOT NULL, title TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS by_peer ON sessions(peer);
            CREATE TABLE IF NOT EXISTS session_meta(
                id TEXT PRIMARY KEY REFERENCES sessions(id) ON DELETE CASCADE,
                peer TEXT NOT NULL, serial INTEGER NOT NULL, model TEXT, updated INTEGER NOT NULL,
                UNIQUE(peer,serial)
            );
            CREATE INDEX IF NOT EXISTS recent_sessions ON session_meta(peer,updated);
            INSERT OR IGNORE INTO session_meta
            SELECT s.id,s.peer,ROW_NUMBER() OVER(PARTITION BY s.peer ORDER BY s.rowid),c.model,s.rowid
            FROM sessions s LEFT JOIN chats c ON c.peer=s.peer
            WHERE NOT EXISTS (SELECT 1 FROM session_meta m WHERE m.id=s.id);
            CREATE TABLE IF NOT EXISTS received (
                peer TEXT NOT NULL, msg_id TEXT NOT NULL, ts INTEGER NOT NULL,
                PRIMARY KEY(peer,msg_id)
            );
            CREATE INDEX IF NOT EXISTS by_time ON received(ts);
            CREATE TABLE IF NOT EXISTS chime_checks(
                id INTEGER PRIMARY KEY, app BLOB NOT NULL, room BLOB NOT NULL, stamp INTEGER NOT NULL,
                outcome TEXT NOT NULL DEFAULT 'reserved', amount INTEGER, signature BLOB
            );
            CREATE INDEX IF NOT EXISTS by_chime_time ON chime_checks(app,stamp);
            CREATE INDEX IF NOT EXISTS by_chime_room_time ON chime_checks(room,app,stamp);
            CREATE TABLE IF NOT EXISTS turn_log (
                id INTEGER PRIMARY KEY, peer TEXT NOT NULL, sid TEXT NOT NULL,
                role TEXT NOT NULL, result TEXT NOT NULL, elapsed INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS by_chat ON turn_log(peer, id);
            CREATE TABLE IF NOT EXISTS handoffs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, peer TEXT NOT NULL, sid TEXT NOT NULL,
                body TEXT NOT NULL, expires INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS by_target ON handoffs(peer,sid,id);
            CREATE INDEX IF NOT EXISTS by_expiry ON handoffs(expires);
            CREATE TABLE IF NOT EXISTS bubble_preferences(
                peer TEXT PRIMARY KEY, style TEXT NOT NULL
            );
        """)
        install_quota(self.db)
        install_stickers(self.db)
        self.memory = Notebook(self.db)
        self.background = Queue(self.db)
        self.next_cleanup = 0

    def close(self) -> None:
        self.db.close()

    @property
    def retains_history(self) -> bool:
        return self.turns > 0 and self.chars > 0

    def accept(self, peer: str, message_id: str, index: str = "") -> bool:
        now = int(time.time())
        with self.db:
            if now >= self.next_cleanup:
                self.db.execute("DELETE FROM received WHERE ts < ?", (now - 86400,))
                self.db.execute("DELETE FROM handoffs WHERE expires <= ?", (now,))
                self.db.execute("DELETE FROM quota_usage WHERE ts <= ?", (now - 7 * 86400,))
                self.db.execute("DELETE FROM quota_links WHERE ts <= ?", (now - 7 * 86400,))
                # No sender or chat identifiers in this independent billing ledger.
                self.db.execute(
                    """DELETE FROM quota_pool WHERE ts<=? AND NOT EXISTS(
                         SELECT 1 FROM quota_plans p WHERE p.app=quota_pool.app
                         AND p.deadline>? AND quota_pool.ts>=p.since
                    )""",
                    (now - 32 * 86400, now),
                )
                self.next_cleanup = now + 3600
            result = self.db.execute(
                "INSERT OR IGNORE INTO received VALUES (?,?,?)", (peer, message_id, now)
            )
            if not result.rowcount or not index:
                return bool(result.rowcount)
            return bool(
                self.db.execute(
                    "INSERT OR IGNORE INTO received VALUES (?,?,?)", (peer, "\0index:" + index, now)
                ).rowcount
            )

    def active(self, peer: str) -> str:
        row = self.db.execute("SELECT active FROM chats WHERE peer=?", (peer,)).fetchone()
        return row[0] if row and row[0] else self.start(peer)

    def model(self, peer: str, sid: str | None = None) -> str | None:
        if sid:
            row = self.db.execute(
                "SELECT model FROM session_meta WHERE peer=? AND id=?", (peer, sid)
            ).fetchone()
        else:
            row = self.db.execute("SELECT model FROM chats WHERE peer=?", (peer,)).fetchone()
        return row[0] if row else None

    def set_model(self, peer: str, model: str | None) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO chats(peer,model) VALUES (?,?) ON CONFLICT(peer) "
                "DO UPDATE SET model=excluded.model",
                (peer, model),
            )
            self.db.execute(
                "UPDATE session_meta SET model=? WHERE peer=? AND id=(SELECT active FROM chats WHERE peer=?)",
                (model, peer, peer),
            )

    def _activate(self, peer: str, sid: str) -> None:
        self.db.execute(
            "INSERT INTO chats(peer,active,model) VALUES (?,?,?) ON CONFLICT(peer) "
            "DO UPDATE SET active=excluded.active,model=excluded.model",
            (peer, sid, self.model(peer, sid)),
        )

    def start(self, peer: str, parent: str | None = None, *, promote: bool = True) -> str:
        sid = secrets.token_hex(8)
        with self.db:
            if parent:
                copied = self.db.execute(
                    "INSERT INTO sessions SELECT ?,peer,turns,CASE WHEN ? THEN history ELSE '[]' END,'' FROM sessions "
                    "WHERE peer=? AND id=?",
                    (sid, self.retains_history, peer, parent),
                )
                if not copied.rowcount:
                    raise ValueError("会话不存在")
                if self.retains_history:
                    self.memory.copy(peer, parent, sid)
                if promote:
                    self.db.execute(
                        "UPDATE handoffs SET sid=? WHERE peer=? AND sid=?", (sid, peer, parent)
                    )
            else:
                self.db.execute("INSERT INTO sessions VALUES (?,?,0,'[]','')", (sid, peer))
            self.db.execute(
                "INSERT INTO session_meta SELECT ?,?,COALESCE(MAX(serial),0)+1,?,? FROM session_meta WHERE peer=?",
                (sid, peer, self.model(peer, parent), time.time_ns(), peer),
            )
            if promote:
                self._activate(peer, sid)
        return sid

    def recent(self, peer: str) -> list[Session]:
        rows = self.db.execute(
            "SELECT s.id,s.turns,s.title,m.serial,m.model FROM sessions s JOIN session_meta m USING(id) "
            "WHERE m.peer=? ORDER BY m.updated DESC,s.rowid DESC LIMIT 12",
            (peer,),
        )
        return [Session(*row) for row in rows]

    def switch(self, peer: str, token: str) -> bool:
        if token.startswith("#") and token[1:].isdecimal() and len(token) <= 10:
            match = self.db.execute(
                "SELECT id FROM session_meta WHERE peer=? AND serial=?", (peer, int(token[1:]))
            ).fetchone()
            if not match:
                return False
            sid = match[0]
        elif token.isdecimal() and len(token) < 8:
            recent = self.recent(peer)
            if not 1 <= int(token) <= len(recent):
                return False
            sid = recent[int(token) - 1].id
        else:
            if len(token) < 8:
                return False
            rows = self.db.execute(
                "SELECT id FROM sessions WHERE peer=? AND substr(id,1,?)=? LIMIT 2",
                (peer, len(token), token.lower()),
            ).fetchall()
            if len(rows) != 1:
                return False
            sid = rows[0][0]
        with self.db:
            self._activate(peer, sid)
        return True

    def _trim(self, history: History) -> History:
        kept = []
        remaining = self.chars
        for question, answer in reversed(history):
            # Pre-fix turns may contain signed download links in forwarded rows.
            # Only reuse their labels, never try to download a historical link.
            if "[引用的聊天内容]" in question:
                question = attachment_labels(question)
            remaining -= len(question) + len(answer)
            if len(kept) >= self.turns or remaining < 0:
                break
            kept.append((question, answer))
        return kept[::-1]

    def history(self, peer: str, sid: str) -> History:
        return self.window(peer, sid)[1]

    def window(self, peer: str, sid: str) -> tuple[int, History]:
        """Absolute start offset and retained turns from the same SQLite snapshot."""
        offset, history, _ = self.timed_window(peer, sid)
        return offset, history

    def timed_window(self, peer: str, sid: str) -> tuple[int, History, int | None]:
        row = self.db.execute(
            """SELECT s.turns,s.history,m.updated FROM sessions s LEFT JOIN session_meta m
            ON s.id=m.id AND m.peer=s.peer WHERE s.peer=? AND s.id=?""",
            (peer, sid),
        ).fetchone()
        if not row:
            return 0, [], None
        kept = self._trim(json.loads(row[1]))
        # Very old session_meta migrations used rowid rather than epoch nanoseconds.
        idle = None
        if row[0] and row[2] and row[2] >= 10**18:
            idle = max(0, (time.time_ns() - row[2]) // 1_000_000_000)
        return max(0, row[0] - len(kept)), kept, idle

    def notes(self, peer: str, sid: str) -> tuple[int, list[str]]:
        if not self.retains_history:
            return 0, []
        rows = self.db.execute(
            "SELECT id,body FROM handoffs WHERE peer=? AND sid=? AND expires>? ORDER BY id",
            (peer, sid, int(time.time())),
        ).fetchall()
        return (rows[-1][0], [row[1] for row in rows]) if rows else (0, [])

    def save(
        self,
        peer: str,
        sid: str,
        question: str,
        answer: str,
        *,
        seen: int = 0,
        notify: tuple[str, str] | None = None,
        summary_chars: int = 0,
    ) -> None:
        all_turns = [*self.history(peer, sid), (question, answer)]
        history = self._trim(all_turns)
        title = " ".join(question.split())[:24] if history else ""
        with self.db:
            result = self.db.execute(
                "UPDATE sessions SET turns=turns+1,history=?,title=CASE WHEN title='' THEN ? ELSE title END WHERE peer=? AND id=?",
                (json.dumps(history, ensure_ascii=False), title, peer, sid),
            )
            if not result.rowcount:
                raise ValueError("会话不存在")
            self.db.execute("UPDATE session_meta SET updated=? WHERE id=?", (time.time_ns(), sid))
            self.memory.compact(
                peer,
                sid,
                all_turns[: len(all_turns) - len(history)],
                summary_chars if self.retains_history else 0,
            )
            # A branch can finish while its parent is awaiting the provider.
            # Acknowledge only the notes actually read by this successful turn.
            if seen:
                self.db.execute(
                    "DELETE FROM handoffs WHERE peer=? AND sid=? AND id<=?", (peer, sid, seen)
                )
            if notify and self.retains_history:
                target, body = notify
                self._handoff(peer, target, body)

    def _handoff(self, peer: str, sid: str, body: str, seconds: int = 1800) -> None:
        self.db.execute(
            "INSERT INTO handoffs(peer,sid,body,expires) SELECT peer,id,?,? FROM sessions "
            "WHERE peer=? AND id=?",
            (body[:900], int(time.time()) + seconds, peer, sid),
        )
        self.db.execute(
            "DELETE FROM handoffs WHERE id IN (SELECT id FROM handoffs "
            "WHERE peer=? AND sid=? ORDER BY id DESC LIMIT -1 OFFSET 5)",
            (peer, sid),
        )

    def reserve_wake(self, wake: Wake) -> bool:
        # Mark before network I/O. A process crash after QQ accepted a message must not replay it.
        with self.db:
            if not self.db.execute(
                "UPDATE job_wakes SET delivery='送达未知' WHERE gid=? "
                "AND delivery='待通知' AND EXISTS(SELECT 1 FROM job_groups WHERE gid=? AND peer=? AND sid=? AND msg=? AND created=?)",
                (wake.gid, wake.gid, wake.peer.key, wake.sid, wake.msg, wake.created),
            ).rowcount:
                return False
            if self.retains_history:
                self._handoff(wake.peer.key, wake.sid, wake.body, 86400)
            return True

    def log_turn(self, peer: str, sid: str, role: str, result: str, elapsed: int) -> None:
        # Keep no message content in the activity log, even when history is enabled.
        with self.db:
            self.db.execute(
                "INSERT INTO turn_log(peer,sid,role,result,elapsed) VALUES(?,?,?,?,?)",
                (peer, sid, role, result, elapsed),
            )
            self.db.execute(
                "DELETE FROM turn_log WHERE peer=? AND id IN ("
                "SELECT id FROM turn_log WHERE peer=? ORDER BY id DESC LIMIT -1 OFFSET 6)",
                (peer, peer),
            )

    def activity(self, peer: str) -> list[tuple[str, str, str, int]]:
        return self.db.execute(
            "SELECT sid,role,result,elapsed FROM turn_log WHERE peer=? ORDER BY id DESC",
            (peer,),
        ).fetchall()

    def bubble_style(self, peer: str) -> str | None:
        row = self.db.execute(
            "SELECT style FROM bubble_preferences WHERE peer=?", (peer,)
        ).fetchone()
        return row[0] if row else None

    def set_bubble_style(self, peer: str, style: str) -> None:
        with self.db:
            if style == "reset":
                self.db.execute("DELETE FROM bubble_preferences WHERE peer=?", (peer,))
            else:
                self.db.execute(
                    "INSERT OR REPLACE INTO bubble_preferences VALUES (?,?)", (peer, style)
                )

    def clear(self, peer: str) -> None:
        with self.db:
            self.memory.clear(peer)
            self.db.execute("DELETE FROM bubble_preferences WHERE peer=?", (peer,))
            self.db.execute("DELETE FROM handoffs WHERE peer=?", (peer,))
            self.db.execute("DELETE FROM turn_log WHERE peer=?", (peer,))
            self.db.execute("DELETE FROM sessions WHERE peer=?", (peer,))
            self.db.execute("DELETE FROM chats WHERE peer=?", (peer,))
