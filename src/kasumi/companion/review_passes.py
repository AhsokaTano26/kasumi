"""Freeze opt-in re-reads and claim them in the same transaction as their charge."""

import sqlite3
from typing import Literal

from kasumi.companion import feedback
from kasumi.config import Settings
from kasumi.runtime import pricing

type Mode = Literal["companion", "companion-feedback", "companion-replay"]
FIRST: Mode = "companion"
LATE: Mode = "companion-feedback"
REPLAY: Mode = "companion-replay"
REPLAY_CAP = pricing.USD // 5


def install(db: sqlite3.Connection):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS companion_passes(
            reply INTEGER NOT NULL REFERENCES companion_reviews(reply) ON DELETE CASCADE,
            mode TEXT NOT NULL,charge INTEGER NOT NULL REFERENCES memory_extra(charge) ON DELETE CASCADE,
            state TEXT NOT NULL DEFAULT 'reserved', through_n INTEGER NOT NULL DEFAULT 0,
            proposed INTEGER NOT NULL DEFAULT 0, accepted INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(reply,mode)
        );
        CREATE INDEX IF NOT EXISTS companion_pass_charge ON companion_passes(charge);
        CREATE TABLE IF NOT EXISTS companion_idea_counts(
            charge INTEGER PRIMARY KEY REFERENCES memory_extra(charge) ON DELETE CASCADE,
            proposed INTEGER NOT NULL, stored INTEGER NOT NULL, waiting INTEGER NOT NULL
        );
    """)


def where(cfg: Settings, now: int, mode: Mode) -> tuple[str, tuple]:
    if mode == FIRST:
        return "NOT EXISTS(SELECT 1 FROM companion_reviews v WHERE v.reply=t.reply)", ()
    if mode == REPLAY:
        # Only the original opt-in backfill, successfully reviewed before a fixed ledger row.
        return (
            """t.historical=1 AND EXISTS(
            SELECT 1 FROM companion_reviews v JOIN memory_extra e ON e.charge=v.charge
            WHERE v.reply=t.reply AND v.charge<=? AND v.state='reviewed'
            AND e.bot=t.bot AND e.purpose='companion')
            AND NOT EXISTS(SELECT 1 FROM companion_passes p WHERE p.reply=t.reply)""",
            (cfg.companion.replay_through if cfg.companion.backfill_days else 0,),
        )
    if mode != LATE:
        raise ValueError("未知反思批次")
    # Wait out the original 48h window. A new direct reference buys at most one
    # additional review; unrelated later speech never triggers paid work.
    return (
        """t.historical=0 AND h.stamp+?<=? AND x.kind='message'
        AND NOT EXISTS(SELECT 1 FROM companion_passes p WHERE p.reply=t.reply AND p.mode=?)
        AND EXISTS(SELECT 1 FROM companion_passes p
            JOIN qq_history_refs r ON r.n=p.reply
            CROSS JOIN qq_history_refs a ON a.parent=r.idx
            CROSS JOIN qq_history f ON f.n=a.n CROSS JOIN qq_history_meta m ON m.n=f.n
            WHERE p.reply=t.reply AND p.mode=? AND p.state='reviewed'
            AND f.n>max(p.through_n,t.reply) AND f.bot=t.bot AND f.room=t.room
            AND f.peer=t.peer AND f.sender=u.sender AND f.media=0
            AND m.kind IN ('message','ambient') AND m.hidden=0 AND f.stamp BETWEEN h.stamp AND h.stamp+?)
    """,
        (feedback.WINDOW, now, LATE, FIRST, feedback.WINDOW),
    )


def claimable(
    db: sqlite3.Connection, cfg: Settings, mode: str, replies: tuple[int, ...], now: int, limit: int
) -> bool:
    if mode not in (FIRST, LATE, REPLAY) or (mode == REPLAY and limit > REPLAY_CAP):
        return False
    clause, args = where(cfg, now, mode)
    rows = db.execute(
        """SELECT count(*) FROM companion_turns t JOIN qq_history h ON h.n=t.reply
        LEFT JOIN qq_history u ON u.n=t.cause LEFT JOIN qq_history_meta x ON x.n=t.cause
        WHERE t.bot=? AND t.reply IN ("""
        + ",".join("?" for _ in replies)
        + ") AND "
        + clause,
        (cfg.qq.app_id, *replies, *args),
    ).fetchone()[0]
    return rows == len(replies)


def reserve(db: sqlite3.Connection, charge: int, mode: str, replies: tuple[int, ...]):
    if mode == FIRST:
        db.executemany(
            "INSERT INTO companion_reviews(reply,charge) VALUES(?,?)",
            ((n, charge) for n in replies),
        )
    db.executemany(
        "INSERT INTO companion_passes(reply,mode,charge) VALUES(?,?,?)",
        ((n, mode, charge) for n in replies),
    )


def complete(
    db: sqlite3.Connection,
    mode: Mode,
    reply: int,
    through: int,
    valid: bool,
    proposed: bool,
    accepted: bool,
):
    state = "reviewed" if valid else "skipped"
    if mode == FIRST:
        db.execute("UPDATE companion_reviews SET state=? WHERE reply=?", (state, reply))
    db.execute(
        """UPDATE companion_passes SET state=?,through_n=?,proposed=?,accepted=?
        WHERE reply=? AND mode=?""",
        (state, through, proposed, accepted, reply, mode),
    )
