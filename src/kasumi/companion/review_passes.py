"""Freeze opt-in re-reads and claim them in the same transaction as their charge."""

import sqlite3
from typing import Literal

from kasumi.companion import feedback
from kasumi.config import Settings
from kasumi.runtime import pricing

type Mode = Literal[
    "companion",
    "companion-feedback",
    "companion-replay",
    "companion-ideas",
    "companion-associations",
]
FIRST: Mode = "companion"
LATE: Mode = "companion-feedback"
REPLAY: Mode = "companion-replay"
IDEAS: Mode = "companion-ideas"
ASSOCIATIONS: Mode = "companion-associations"
LABELS = {REPLAY: "旧版复盘", IDEAS: "想法复盘", ASSOCIATIONS: "联想复盘"}
REPLAYS = tuple(LABELS)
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


def boundaries(cfg: Settings, mode: Mode) -> tuple[int, ...]:
    if mode not in REPLAYS:
        return ()
    old = cfg.companion.replay_through if cfg.companion.backfill_days else 0
    limits = (old, cfg.companion.idea_replay_through, cfg.companion.association_replay_through)
    return limits[: REPLAYS.index(mode) + 1]


def cohort(cfg: Settings, mode: Mode) -> tuple[str, tuple]:
    # The new pass is a subset of the *successful* old pass. Its upper
    # bound is a charge in that pass, never a message ID or a moving date.
    clause = """t.historical=1 AND EXISTS(
        SELECT 1 FROM companion_reviews v JOIN memory_extra e ON e.charge=v.charge
        WHERE v.reply=t.reply AND v.charge<=? AND v.state='reviewed'
        AND e.bot=t.bot AND e.purpose='companion')"""
    args = boundaries(cfg, mode)
    if not args:
        return "0", ()
    params = [args[0]]
    for earlier, through in zip(REPLAYS, args[1:], strict=False):
        clause += """ AND EXISTS(
            SELECT 1 FROM companion_passes old JOIN memory_extra e ON e.charge=old.charge
            WHERE old.reply=t.reply AND old.mode=? AND old.state='reviewed'
            AND e.bot=t.bot AND e.purpose=old.mode AND old.charge<=?)"""
        params.extend((earlier, through))
    return clause, tuple(params)


def where(cfg: Settings, now: int, mode: Mode) -> tuple[str, tuple]:
    if mode == FIRST:
        return "NOT EXISTS(SELECT 1 FROM companion_reviews v WHERE v.reply=t.reply)", ()
    if mode in REPLAYS:
        clause, args = cohort(cfg, mode)
        if not all(args):
            return "0", ()
        exclude = ""
        if mode != REPLAY:
            exclude = " AND p.mode=?"
            args = (*args, mode)
        return (
            clause
            + f" AND NOT EXISTS(SELECT 1 FROM companion_passes p WHERE p.reply=t.reply{exclude})",
            args,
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
    if mode not in (FIRST, LATE, *REPLAYS) or (mode in REPLAYS and limit > REPLAY_CAP):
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


def summary(db: sqlite3.Connection, cfg: Settings, targets: set[str]) -> str:
    lines = []
    spent = 0
    for mode, label in LABELS.items():
        amount, proposed, stored = db.execute(
            """SELECT coalesce(sum(s.amount),0),coalesce(sum(c.proposed),0),coalesce(sum(c.stored),0)
            FROM memory_spend s JOIN memory_extra e ON e.charge=s.id
            LEFT JOIN companion_idea_counts c ON c.charge=s.id
            WHERE s.bot=? AND e.purpose=?""",
            (cfg.qq.app_id, mode),
        ).fetchone()
        spent += amount
        clause, args = cohort(cfg, mode)
        if not all(args):
            continue
        done, total, skipped = db.execute(
            f"""SELECT count(*) FILTER(WHERE p.state='reviewed'),count(*),
            count(*) FILTER(WHERE p.state IN ('skipped','reserved'))
            FROM companion_turns t LEFT JOIN companion_passes p ON p.reply=t.reply AND p.mode=?
            WHERE t.bot=? AND t.room IN ({",".join("?" for _ in targets)}) AND {clause}""",
            (mode, cfg.qq.app_id, *targets, *args),
        ).fetchone()
        lines.append(
            f"{label} {done}/{total} 条 · 跳过或待核对 {skipped} 条 · ${amount / pricing.USD:.6f}"
        )
        if mode in (IDEAS, ASSOCIATIONS):
            lines.append(
                f"本轮模型提议 {proposed} 个 · 存入 {stored} 个 · 过滤 {proposed - stored} 个"
            )
    if lines or spent:
        lines.append(f"复盘累计 ${spent / pricing.USD:.6f} / ${REPLAY_CAP / pricing.USD:.2f}")
    return "".join(line + "\n" for line in lines)
