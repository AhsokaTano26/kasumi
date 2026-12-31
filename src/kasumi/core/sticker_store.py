"""Shared within one QQ application. Only menu entries can become outgoing images."""

import hashlib
import logging
import re
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING
from zlib import crc32

from kasumi.config import Settings
from kasumi.core import charges
from kasumi.core.sticker_match import Terms, Traits, relevance

if TYPE_CHECKING:
    from kasumi.core.conversation import Peer
    from kasumi.core.sticker_labels import Label

log = logging.getLogger(__name__)
MAX_ITEMS = 256
MAX_TOTAL_BYTES = 64_000_000
REPEAT_SECONDS = 600
MARKER = re.compile(r"\[sticker:#([0-9]{1,15})\]")


def install(db: sqlite3.Connection) -> None:
    charges.install(db)
    # AUTOINCREMENT prevents an old reply from pointing at a replacement after removal.
    db.executescript("""
        CREATE TABLE IF NOT EXISTS sticker_library(
            id INTEGER PRIMARY KEY AUTOINCREMENT, bot TEXT NOT NULL,
            digest BLOB NOT NULL, data BLOB NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1, uses INTEGER NOT NULL DEFAULT 0,
            last_sent INTEGER NOT NULL DEFAULT 0, UNIQUE(bot,digest)
        );
        CREATE TABLE IF NOT EXISTS sticker_spend(
            id INTEGER PRIMARY KEY, bot TEXT NOT NULL, stamp INTEGER NOT NULL,
            amount INTEGER NOT NULL, settled INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS sticker_period ON sticker_spend(bot,stamp);
        CREATE TABLE IF NOT EXISTS sticker_traits(
            sticker INTEGER PRIMARY KEY REFERENCES sticker_library(id) ON DELETE CASCADE,
            emotion TEXT NOT NULL, scene TEXT NOT NULL, tone TEXT NOT NULL,
            intensity INTEGER NOT NULL CHECK(intensity BETWEEN 1 AND 3), keywords TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sticker_deliveries(
            room BLOB NOT NULL, sticker INTEGER NOT NULL REFERENCES sticker_library(id) ON DELETE CASCADE,
            stamp INTEGER NOT NULL, PRIMARY KEY(room,sticker)
        );
    """)


def save_traits(db: sqlite3.Connection, number: int, label: "Label"):
    db.execute(
        """INSERT OR REPLACE INTO sticker_traits(sticker,emotion,scene,tone,intensity,keywords)
            VALUES(?,?,?,?,?,?)""",
        (number, label.emotion, label.scene, label.tone, label.intensity, " ".join(label.keywords)),
    )


def _room(peer: "Peer") -> bytes:
    scope = "g:" + peer.group if peer.group else "u:" + peer.user
    return hashlib.sha256(f"sticker\0{peer.bot}\0{scope}".encode()).digest()


def space(db: sqlite3.Connection, bot: str) -> tuple[int, int]:
    return db.execute(
        "SELECT count(*),coalesce(sum(length(data)),0) FROM sticker_library WHERE bot=?", (bot,)
    ).fetchone()


class Unavailable(Exception):
    """An owner can take a sticker offline even after a model started answering."""


@dataclass(frozen=True, repr=False)
class SavedSticker:
    number: int
    peer: "Peer"
    cfg: Settings
    db: sqlite3.Connection
    repeat: bool = False

    def check(self) -> None:
        if (
            self.peer.bot != self.cfg.qq.app_id
            or not self.peer.allowed(self.cfg.access)
            or not self.db.execute(
                "SELECT 1 FROM sticker_library WHERE bot=? AND id=? AND enabled=1",
                (self.peer.bot, self.number),
            ).fetchone()
        ):
            raise Unavailable
        if (
            not self.repeat
            and self.db.execute(
                "SELECT 1 FROM sticker_deliveries WHERE room=? AND sticker=? AND stamp>?",
                (_room(self.peer), self.number, int(time.time()) - REPEAT_SECONDS),
            ).fetchone()
        ):
            raise Unavailable

    def payload(self) -> bytes:
        self.check()
        item = self.db.execute(
            "SELECT data FROM sticker_library WHERE bot=? AND id=? AND enabled=1",
            (self.peer.bot, self.number),
        ).fetchone()
        if not item:
            raise Unavailable
        return item[0]

    def delivered(self) -> None:
        # Bookkeeping failure must never cause an already posted reply to be sent again.
        try:
            now = int(time.time())
            with self.db:
                self.db.execute(
                    "UPDATE sticker_library SET uses=uses+1,last_sent=? WHERE bot=? AND id=?",
                    (now, self.peer.bot, self.number),
                )
                self.db.execute(
                    "DELETE FROM sticker_deliveries WHERE stamp<=?", (now - REPEAT_SECONDS,)
                )
                self.db.execute(
                    "INSERT OR REPLACE INTO sticker_deliveries(room,sticker,stamp) VALUES(?,?,?)",
                    (_room(self.peer), self.number, now),
                )
        except sqlite3.Error:
            log.warning("表情已发出，使用次数未更新")


@dataclass(frozen=True)
class Menu:
    text: str
    items: dict[str, SavedSticker]


def menu(
    db: sqlite3.Connection,
    cfg: Settings,
    peer: "Peer",
    query: str,
    turn: str,
    limit: int = 8,
    *,
    recent: str = "",
    proactive: bool = False,
    exclude: Callable[[int], bool] | None = None,
) -> Menu:
    """Shortlist by relevance and variety. The model alone decides whether and what to send."""
    if not peer.bot or peer.bot != cfg.qq.app_id or not peer.allowed(cfg.access) or limit <= 0:
        return Menu("", {})
    rows = db.execute(
        """SELECT l.id,l.title,l.description,d.stamp,t.emotion,t.scene,t.tone,t.intensity,t.keywords
           FROM sticker_library l LEFT JOIN sticker_traits t ON l.id=t.sticker
           LEFT JOIN sticker_deliveries d ON d.sticker=l.id AND d.room=?
           WHERE l.bot=? AND l.enabled=1 ORDER BY l.id DESC LIMIT ?""",
        (_room(peer), peer.bot, MAX_ITEMS),
    ).fetchall()
    if not rows:
        return Menu("", {})
    current = Terms.parse(query[:800])
    background = Terms.parse(recent[-320:])
    requested = set(re.findall(r"表情(?:包)?\s*#([0-9]{1,15})(?![0-9])", current.text))
    cutoff = int(time.time()) - REPEAT_SECONDS
    ranked = []
    for n, title, description, last, *tags in rows:
        if exclude and exclude(n):
            continue
        named = title.casefold() in current.text
        repeat = not proactive and (str(n) in requested or (named and "发" in current.text))
        if last is not None and last > cutoff and not repeat:
            continue
        traits = Traits(*tags) if tags[0] is not None else None
        score = (
            repeat,
            named,
            *relevance(title, description, traits, current, background),
            crc32(f"{turn}:{n}".encode()),
        )
        ranked.append((score, n, title, description, traits, repeat))
    lines, items = [], {}
    for _, n, title, description, traits, repeat in sorted(ranked, reverse=True)[: min(limit, 8)]:
        items[f"#{n}"] = SavedSticker(n, peer, cfg, db, repeat=repeat)
        hint = f"（{traits.hint()}）" if traits else ""
        lines.append(f"[sticker:#{n}] {title} · {description}{hint}")
    return Menu("\n".join(lines), items)
