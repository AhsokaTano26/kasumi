"""Resumable local analysis for both imports and ordinary QQ traffic.

Keep no second transcript. Signals describe visible source rows, never inferred
identities. A short independent transaction advances one room at a time.
"""

import sqlite3
from contextlib import closing
from dataclasses import dataclass

from kasumi.config import Settings
from kasumi.core.conversation import Peer
from kasumi.management import digests, semantic
from kasumi.management.records import valid
from kasumi.management.signals import MAX_BODY, signal
from kasumi.management.temporal import calendar_day


def install(db: sqlite3.Connection):
    from kasumi.management import community

    db.executescript("""
        CREATE TABLE IF NOT EXISTS memory_scan(
            bot TEXT,room TEXT,through_n INTEGER NOT NULL,
            PRIMARY KEY(bot,room)
        );
        CREATE TABLE IF NOT EXISTS memory_signals(
            n INTEGER PRIMARY KEY REFERENCES qq_history(n) ON DELETE CASCADE,
            bot TEXT NOT NULL,room TEXT NOT NULL,author TEXT NOT NULL,day TEXT NOT NULL,
            addressed INTEGER NOT NULL,topics TEXT NOT NULL,point TEXT NOT NULL,score INTEGER NOT NULL,
            imported INTEGER NOT NULL,candidate INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS memory_author_days ON memory_signals(bot,room,author,day,addressed,imported,point);
        CREATE INDEX IF NOT EXISTS memory_days ON memory_signals(bot,room,day);
        CREATE INDEX IF NOT EXISTS memory_candidates ON memory_signals(bot,room,author,day)
          WHERE candidate=1;
        CREATE TABLE IF NOT EXISTS memory_import_review(
            n INTEGER PRIMARY KEY REFERENCES qq_history(n) ON DELETE CASCADE,
            charge INTEGER NOT NULL REFERENCES memory_spend(id)
        );
        CREATE TABLE IF NOT EXISTS memory_historical(
            note INTEGER PRIMARY KEY REFERENCES memory_versions(id) ON DELETE CASCADE
        );
        CREATE TRIGGER IF NOT EXISTS signal_hidden AFTER UPDATE OF hidden,kind ON qq_history_meta BEGIN
            DELETE FROM memory_signals WHERE n=new.n;
            UPDATE memory_scan SET through_n=min(through_n,new.n-1) WHERE new.hidden=0 AND
              (bot,room)=(SELECT bot,room FROM qq_history WHERE n=new.n);
        END;
        CREATE TRIGGER IF NOT EXISTS signal_changed AFTER UPDATE OF body,stamp,sender,peer ON qq_history BEGIN
            DELETE FROM memory_signals WHERE n=new.n;
            DELETE FROM memory_versions WHERE series IN (
                SELECT v.series FROM memory_support s JOIN memory_versions v ON v.id=s.note WHERE s.n=new.n
            );
            UPDATE memory_scan SET through_n=min(through_n,new.n-1) WHERE bot=new.bot AND room=new.room;
        END;
    """)

    # Existing imports may already have received a separate, one-off review.
    # Rebuild their local cues in small steps, without enrolling old rows in
    # paid review. The cutoff survives invalidation of individual signals.
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='memory_import_cutoff'"
        ).fetchone():
            db.execute("""CREATE TABLE memory_import_cutoff(
                bot TEXT,room TEXT,through_n INTEGER NOT NULL,PRIMARY KEY(bot,room))""")
            db.execute("""INSERT INTO memory_import_cutoff
                SELECT bot,room,max(n) FROM memory_signals WHERE imported=1 GROUP BY bot,room""")
            db.execute("UPDATE memory_scan SET through_n=0")
    digests.install(db)
    community.install(db)
    semantic.install(db)


def targets(cfg: Settings) -> list[str]:
    if not (
        cfg.qq.app_id and cfg.memory.enabled and cfg.history.record_all and cfg.history.profiles
    ):
        return []
    access = cfg.access
    groups = set(cfg.memory.observer.groups) & set(cfg.history.model_search_groups)
    if access.allowed_groups:
        groups.intersection_update(access.allowed_groups)
    rooms = ["g:" + g for g in sorted(groups)] if access.groups else []
    if cfg.memory.observer.owner_private and cfg.history.model_search_private and access.private:
        rooms.extend("u:" + uid for uid in access.owners if uid not in access.ignored_users)
    return rooms


@dataclass(frozen=True)
class Advance:
    examined: int = 0
    added: int = 0
    old: int = 0
    periods: int = 0


def advance(db: sqlite3.Connection, cfg: Settings, room: str, limit: int = 320) -> Advance:
    """Do the expensive work outside the writer lock and check the snapshot at commit."""
    from kasumi.management import community

    if room not in targets(cfg):
        return Advance()
    bot = cfg.qq.app_id
    current = db.execute(
        "SELECT through_n FROM memory_scan WHERE bot=? AND room=?", (bot, room)
    ).fetchone()
    cursor = current[0] if current else 0
    prior = db.execute(
        "SELECT through_n FROM memory_import_cutoff WHERE bot=? AND room=?", (bot, room)
    ).fetchone()
    cutoff = prior[0] if prior else 0
    sql = f"""SELECT h.n,h.sender,h.peer,h.stamp,substr(h.body,1,{MAX_BODY + 1}),m.kind,m.hidden
            FROM qq_history h JOIN qq_history_meta m USING(n)
            WHERE h.bot=? AND h.room=? AND h.n>? ORDER BY h.n LIMIT ?"""
    args = (bot, room, cursor, min(max(1, limit), 512))
    rows = db.execute(sql, args).fetchall()
    if not rows:
        return Advance()
    group = room[2:] if room.startswith("g:") else None
    result = []
    samples = []
    tags = []
    for n, uid, key, stamp, body, kind, hidden in rows:
        if hidden or kind not in {"import", "ambient", "message"} or not valid(uid) or uid == "bot":
            continue
        peer = Peer(bot, uid, group)
        if peer.key != key or not peer.allowed(cfg.access) or (not group and uid != room[2:]):
            continue
        day = calendar_day(stamp).isoformat()
        if len(body) <= 160:
            tags.extend((n, bot, room, tag) for tag in semantic.tags(body))
        info = signal(body)
        imported = int(kind == "import")
        if group:
            samples.append((n, community.group_tag(bot, room, body[:160], day), imported))
        result.append(
            (
                n,
                bot,
                room,
                uid,
                day,
                info.addressed,
                info.topics,
                info.point,
                info.score,
                imported,
                int(imported and info.eligible and n > cutoff),
            )
        )
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute(sql, args).fetchall() != rows or room not in targets(cfg):
            return Advance()
        written = db.execute(
            """INSERT INTO memory_scan(bot,room,through_n) VALUES(?,?,?)
            ON CONFLICT(bot,room) DO UPDATE SET through_n=excluded.through_n
            WHERE through_n=?""",
            (bot, room, rows[-1][0], cursor),
        )
        if not written.rowcount:
            return Advance()
        db.executemany(
            """INSERT INTO memory_signals VALUES(?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(n) DO UPDATE SET addressed=excluded.addressed,topics=excluded.topics,
            point=excluded.point,score=excluded.score""",
            result,
        )
        db.executemany("INSERT OR IGNORE INTO memory_concepts VALUES(?,?,?,?)", tags)
        community.index(db, bot, room, samples)
        digests.enqueue(db, {(bot, room, x[4]) for x in result})
    return Advance(len(rows), len(result), sum(x[-2] for x in result))


def step(cfg: Settings, offset: int) -> Advance:
    rooms = targets(cfg)
    if not rooms:
        return Advance()
    with closing(
        sqlite3.connect(cfg.database.resolve().as_uri() + "?mode=rw", uri=True, timeout=0.35)
    ) as db:
        db.execute("PRAGMA foreign_keys=ON")
        for i in range(len(rooms)):
            progress = advance(db, cfg, rooms[(offset + i) % len(rooms)])
            if progress.examined:
                return progress
        for i in range(len(rooms)):
            if ready := digests.rebuild(db, cfg.qq.app_id, rooms[(offset + i) % len(rooms)]):
                return Advance(periods=ready)
    return Advance()


def monthly(db: sqlite3.Connection, peer: Peer) -> list[str]:
    room = "g:" + peer.group if peer.group else "u:" + peer.user
    rows = db.execute(
        """
         SELECT substr(day,1,7) AS month,count(*),count(DISTINCT day),sum(addressed),sum(imported),
                sum(point='变动')
         FROM memory_signals WHERE bot=? AND room=? AND author=?
         GROUP BY month ORDER BY month DESC LIMIT 120
    """,
        (peer.bot, room, peer.user),
    ).fetchall()
    return [
        f"- {month} · 活跃 {days} 天，{count} 条，含 @ {mentions} 条，导入 {old} 条，变动线索 {changes} 条"
        for month, count, days, mentions, old, changes in reversed(rows)
    ]


def summary(db: sqlite3.Connection, cfg: Settings) -> str:
    rooms = targets(cfg)
    if not rooms:
        return ""
    count, old, candidates = db.execute(
        "SELECT count(*),coalesce(sum(imported),0),coalesce(sum(candidate),0) FROM memory_signals "
        "WHERE bot=? AND room IN (" + ",".join("?" for _ in rooms) + ")",
        (cfg.qq.app_id, *rooms),
    ).fetchone()
    return f"本地整理 {count} 条 · 含导入 {old} 条 · 旧记录候选 {candidates} 条\n"
