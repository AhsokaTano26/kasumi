"""Shared within one QQ application. Only menu entries can become outgoing images."""

import logging
import re
import sqlite3
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING
from zlib import crc32

from kasumi.config import Settings
from kasumi.core import charges

if TYPE_CHECKING:
    from kasumi.core.conversation import Peer

log = logging.getLogger(__name__)
MAX_ITEMS = 256
MAX_TOTAL_BYTES = 64_000_000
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
    """)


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
            with self.db:
                self.db.execute(
                    "UPDATE sticker_library SET uses=uses+1,last_sent=? WHERE bot=? AND id=?",
                    (int(time.time()), self.peer.bot, self.number),
                )
        except sqlite3.Error:
            log.warning("表情已发出，使用次数未更新")


@dataclass(frozen=True)
class Menu:
    text: str
    items: dict[str, SavedSticker]


def _pairs(text: str) -> set[str]:
    text = re.sub(r"[\W_]+", "", text.casefold())
    return {text[i : i + 2] for i in range(len(text) - 1)}


def menu(
    db: sqlite3.Connection, cfg: Settings, peer: "Peer", query: str, turn: str, limit: int = 8
) -> Menu:
    """Shortlist by relevance and variety. The model alone decides whether and what to send."""
    if not peer.bot or peer.bot != cfg.qq.app_id or not peer.allowed(cfg.access):
        return Menu("", {})
    rows = db.execute(
        """SELECT id,title,description,last_sent FROM sticker_library
           WHERE bot=? AND enabled=1 ORDER BY id DESC LIMIT ?""",
        (peer.bot, MAX_ITEMS),
    ).fetchall()
    if len(rows) > limit:
        words = _pairs(query[:800])
        now = int(time.time())
        requested = set(re.findall(r"表情(?:包)?\s*#([0-9]{1,15})\b", query))

        def score(item):
            n, title, description, last = item
            match = len(words & _pairs(title + description))
            return (
                str(n) in requested or title in query,
                match,
                last < now - 300,
                crc32(f"{turn}:{n}".encode()),
            )

        rows = sorted(rows, key=score, reverse=True)[:limit]
    lines, items = [], {}
    for n, title, description, _ in rows:
        items[f"#{n}"] = SavedSticker(n, peer, cfg, db)
        lines.append(f"[sticker:#{n}] {title} · {description}")
    return Menu("\n".join(lines), items)
