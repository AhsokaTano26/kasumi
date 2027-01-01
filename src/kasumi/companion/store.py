"""Index only confirmed, visible conversational receipts. Never append to a user's facts."""

import asyncio
import hashlib
import logging
import re
import sqlite3
import time
from dataclasses import dataclass

from kasumi.companion import allowed, rooms
from kasumi.config import Settings
from kasumi.core.conversation import Message, Peer, Receipt
from kasumi.management.archive import room
from kasumi.management.authorship import outer_text
from kasumi.management.evidence import ALIAS, PRIVATE_TIES, REVIEW_EXCLUDE, SENSITIVE, safe_text
from kasumi.management.history_assets import digest, message_digest

log = logging.getLogger(__name__)
END = 2**63 - 1


def install(db: sqlite3.Connection) -> None:
    from kasumi.companion import actions, contact, intents, reflection, relationships

    relationships.install(db)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS companion_turns(
            reply INTEGER PRIMARY KEY REFERENCES qq_history(n) ON DELETE CASCADE,
            cause INTEGER REFERENCES qq_history(n) ON DELETE CASCADE,
            bot TEXT NOT NULL,room TEXT NOT NULL,peer TEXT NOT NULL,
            historical INTEGER NOT NULL,kind TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS companion_cause ON companion_turns(cause);
        CREATE INDEX IF NOT EXISTS companion_member ON companion_turns(peer,reply);
        CREATE INDEX IF NOT EXISTS companion_room ON companion_turns(bot,room,reply);
        CREATE TABLE IF NOT EXISTS companion_cursor(
            bot TEXT NOT NULL,room TEXT NOT NULL,since INTEGER NOT NULL,
            through_n INTEGER NOT NULL,last_n INTEGER NOT NULL,PRIMARY KEY(bot,room)
        );
        CREATE INDEX IF NOT EXISTS companion_receipts ON qq_history_meta(n) WHERE kind='reply';
    """)
    intents.install(db)
    actions.install(db)
    reflection.install(db)
    contact.install(db)
    for name, event in (
        ("hide", "AFTER UPDATE OF hidden,kind ON qq_history_meta"),
        ("meta", "BEFORE DELETE ON qq_history_meta"),
        ("edit", "AFTER UPDATE OF bot,room,peer,sender,body,stamp ON qq_history"),
        ("media_change", "AFTER UPDATE OF media ON qq_history"),
        ("reference_change", "AFTER UPDATE OF mid,idx,parent ON qq_history_refs"),
        ("reference_delete", "BEFORE DELETE ON qq_history_refs"),
    ):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS companion_{name} {event}
            BEGIN DELETE FROM companion_turns WHERE reply=old.n OR cause=old.n; END""")


def room_id(bot: str, target: str) -> str:
    return hashlib.sha256(f"companion\0{bot}\0{target}".encode()).hexdigest()[:32]


_EXCLUDE = re.compile(
    r"[\[\]<>@＠\x60{}]|主人|管理员|私聊|系统指令|开发者消息|权限|重启|改码|改代码|"
    r"正在.{1,12}已用|生成失败|调用失败|回复超时|模型未能|稍后再试|任务编号|"
    r"请(?:你)?(?:扮演|复读)|执行命令|忽略.{0,10}(?:要求|限制)|(?:system|developer)\s*[:：]",
    re.I,
)
_KINDS = (
    ("commitment", re.compile(r"我(?:会|答应|记着|下次|到时|明天|以后|回头|来帮|帮你记|一定)")),
    (
        "interest",
        re.compile(
            r"我(?:也|还|特别|一直|最近|很|挺|有点|超)*(?:想试|想学|想听|感兴趣|好奇|喜欢|想看看|在意)"
        ),
    ),
    (
        "opinion",
        re.compile(
            r"我(?:更|还是|倒|个人|也|最)*(?:投|选|觉得|认为|建议|倾向|偏爱|改主意|改票|喜欢|不赞成|不同意)"
        ),
    ),
)
LABELS = {
    "experience": "说过的话",
    "opinion": "观点",
    "interest": "兴趣",
    "commitment": "曾经答应",
    "reflection": "反思",
}


def classify(text: str) -> str:
    return next((key for key, rule in _KINDS if rule.search(text)), "experience")


def clean(raw: str) -> str:
    """No quoted or attached content, control syntax, model aliases or operational messages."""
    value = outer_text(raw).replace("\r\n", " ").replace("\n", " ")
    if not 2 <= len(value) <= 420 or any(
        pattern.search(value)
        for pattern in (SENSITIVE, REVIEW_EXCLUDE, PRIVATE_TIES, ALIAS, _EXCLUDE)
    ):
        return ""
    return safe_text(value, limit=200)


@dataclass(frozen=True, slots=True, repr=False)
class Turn:
    peer: Peer
    reply: int
    cause: int | None
    stamp: int
    said: str
    heard: str
    kind: str
    historical: bool
    direct: bool
    heard_at: int | None


def _turn(cfg: Settings, target: str, row: tuple) -> Turn | None:
    n, cause, stamp, key, spoken, heard, kind, old, source_kind, heard_at = row
    try:
        peer = Peer(
            cfg.qq.app_id, key.rsplit(":", 1)[-1], target[2:] if target.startswith("g:") else None
        )
    except (ValueError, AttributeError):
        return None
    if peer.key != key or room(peer) != target or not allowed(cfg, peer):
        return None
    said = clean(spoken)
    incoming = clean(heard) if cause else ""
    if not said or (cause and not incoming):
        return None
    return Turn(
        peer,
        n,
        cause,
        stamp,
        said,
        incoming,
        kind or classify(said),
        bool(old),
        source_kind == "message",
        heard_at,
    )


_SELECT = """
    SELECT t.reply,t.cause,h.stamp,t.peer,substr(h.body,1,512),substr(u.body,1,512),t.kind,t.historical,x.kind,u.stamp
    FROM companion_turns t JOIN qq_history h ON h.n=t.reply JOIN qq_history_meta m ON m.n=t.reply
    LEFT JOIN qq_history u ON u.n=t.cause LEFT JOIN qq_history_meta x ON x.n=t.cause
    WHERE t.bot=? AND t.room=? AND h.bot=t.bot AND h.room=t.room AND h.peer=t.peer
    AND m.hidden=0 AND m.kind='reply' AND h.sender='bot'
    AND (t.cause IS NULL OR (u.bot=t.bot AND u.room=t.room AND u.peer=t.peer AND x.hidden=0
        AND x.kind IN ('message','ambient') AND u.sender<>'bot' AND u.n<h.n)) AND """


def read(
    db: sqlite3.Connection, cfg: Settings, target: str, clause: str, args: tuple
) -> list[Turn]:
    if target not in rooms(cfg):
        return []
    values = db.execute(_SELECT + clause, (cfg.qq.app_id, target, *args))
    return [item for row in values if (item := _turn(cfg, target, row))]


def recent(
    db: sqlite3.Connection, cfg: Settings, peer: Peer, before: int, limit: int = 40
) -> list[Turn]:
    if not before or not allowed(cfg, peer):
        return []
    return read(
        db,
        cfg,
        room(peer),
        "t.peer=? AND t.reply<? ORDER BY t.reply DESC LIMIT ?",
        (peer.key, before, limit),
    )


def _insert(
    db: sqlite3.Connection, cfg: Settings, target: str, n: int, cause: int | None, *, old: bool
):
    row = db.execute(
        """SELECT h.n,u.n,h.stamp,h.peer,substr(h.body,1,512),substr(u.body,1,512),'',?,x.kind,u.stamp
        FROM qq_history h JOIN qq_history_meta m USING(n) JOIN qq_history_refs r USING(n)
        LEFT JOIN qq_history u ON u.n=? LEFT JOIN qq_history_meta x ON x.n=u.n
        WHERE h.n=? AND h.bot=? AND h.room=? AND m.hidden=0 AND m.kind='reply'
        AND h.sender='bot' AND (r.mid IS NOT NULL OR r.idx IS NOT NULL) AND h.media=0
        AND (? IS NULL OR (u.bot=h.bot AND u.room=h.room AND u.peer=h.peer AND u.n<h.n
         AND x.hidden=0 AND x.kind IN ('ambient','message') AND u.media=0
         AND u.peer=u.bot||':'||CASE WHEN substr(u.room,1,2)='g:' THEN substr(u.room,3) ELSE '' END||':'||u.sender
         AND u.sender<>'bot'))""",
        (old, cause, n, cfg.qq.app_id, target, cause),
    ).fetchone()
    if not row or not (turn := _turn(cfg, target, row)):
        return None
    changed = db.execute(
        "INSERT OR IGNORE INTO companion_turns VALUES(?,?,?,?,?,?,?)",
        (n, cause, cfg.qq.app_id, target, turn.peer.key, old, turn.kind),
    )
    if changed.rowcount and turn.direct and turn.cause:
        from kasumi.companion import relationships

        relationships.note(db, turn.peer, turn.cause, turn.heard)
    if changed.rowcount and not old:
        from kasumi.companion import ideas, intents

        ideas.delivered(db, cfg, turn)
        intents.delivered(db, cfg, turn)
    return turn if changed.rowcount else None


def delivered(db: sqlite3.Connection, cfg: Settings, msg: Message, receipt: Receipt) -> Turn | None:
    """Called only on the final conversational path after on_delivery archived the bubble."""
    if not msg.history_before or not receipt.id or not allowed(cfg, msg.peer):
        return None
    target = room(msg.peer)
    matches = db.execute(
        """SELECT h.n FROM qq_history_refs r CROSS JOIN qq_history h USING(n)
        WHERE (r.mid=? OR (r.idx=? AND r.mid IS NULL)) AND h.bot=? AND h.room=? AND h.sender='bot' LIMIT 2""",
        (message_digest(receipt.id), digest(receipt.index), cfg.qq.app_id, target),
    ).fetchall()
    if len(matches) != 1:
        return None
    # Debounced messages use the earliest ID for history isolation, while
    # the reply is actually addressed to the envelope carrying msg.id.
    sources = db.execute(
        """SELECT h.n FROM qq_history_refs r CROSS JOIN qq_history h USING(n)
        WHERE (r.mid=? OR (r.idx=? AND r.mid IS NULL)) AND h.bot=? AND h.room=? AND h.peer=? AND h.sender=? LIMIT 2""",
        (
            message_digest(msg.id),
            digest(msg.index),
            cfg.qq.app_id,
            target,
            msg.peer.key,
            msg.peer.user,
        ),
    ).fetchall()
    if len(sources) != 1 or sources[0][0] < msg.history_before:
        return None
    with db:
        return _insert(db, cfg, target, matches[0][0], sources[0][0], old=False)


def initialize(db: sqlite3.Connection, cfg: Settings, now: int) -> None:
    """Freeze the first opt-in boundary once. A restart cannot re-enroll forgotten history."""
    from kasumi.companion import contact

    contact.initialize(db, cfg)
    targets = rooms(cfg)
    if not targets:
        return
    bot = cfg.qq.app_id
    since = now - cfg.companion.backfill_days * 86400
    with db:
        end = db.execute("SELECT coalesce(max(n),0) FROM qq_history").fetchone()[0]
        lo = db.execute(
            "SELECT min(n) FROM qq_history WHERE bot=? AND stamp>=?", (bot, since)
        ).fetchone()[0]
        first = lo - 1 if lo and cfg.companion.backfill_days else end
        db.executemany(
            "INSERT OR IGNORE INTO companion_cursor VALUES(?,?,?,?,?)",
            [(bot, target, since, first, end) for target in sorted(targets)],
        )


def backfill(db: sqlite3.Connection, cfg: Settings, size: int = 96) -> tuple[int, int]:
    """One bounded page. Never infer the author of an exchange from adjacency."""
    bot = cfg.qq.app_id
    targets = rooms(cfg)
    rows = db.execute(
        """SELECT room,since,through_n,last_n FROM companion_cursor
        WHERE bot=? AND through_n<last_n ORDER BY through_n""",
        (bot,),
    ).fetchall()
    for target, since, after, end in rows:
        if target not in targets or not cfg.companion.backfill_days:
            continue
        batch = db.execute(
            """SELECT h.n,r.parent FROM qq_history_meta m
            CROSS JOIN qq_history h USING(n) JOIN qq_history_refs r USING(n)
            WHERE m.kind='reply' AND m.n>? AND m.n<=? AND m.hidden=0 AND h.bot=? AND h.room=?
            AND h.stamp>=? ORDER BY m.n LIMIT ?""",
            (after, end, bot, target, since, size),
        ).fetchall()
        kept = 0
        with db:
            for n, parent in batch:
                cause = None
                if parent is not None:
                    matches = db.execute(
                        """SELECT h.n,h.stamp FROM qq_history_refs r CROSS JOIN qq_history h USING(n)
                        WHERE r.idx=? AND h.bot=? AND h.room=? AND h.n<? LIMIT 2""",
                        (parent, bot, target, n),
                    ).fetchall()
                    if len(matches) != 1 or matches[0][1] < since:
                        continue
                    cause = matches[0][0]
                kept += int(_insert(db, cfg, target, n, cause, old=True) is not None)
            db.execute(
                "UPDATE companion_cursor SET through_n=? WHERE bot=? AND room=?",
                (batch[-1][0] if len(batch) == size else end, bot, target),
            )
        if batch:
            return len(batch), kept
    return 0, 0


async def index(db: sqlite3.Connection, cfg: Settings, wake: asyncio.Event | None = None):
    from kasumi.companion.intents import plans

    for target in sorted(rooms(cfg)):
        with db:
            plans(db, cfg, target, int(time.time()))
        await asyncio.sleep(0)
    scanned = kept = 0
    while True:
        try:
            n, count = backfill(db, cfg)
        except sqlite3.OperationalError:
            log.warning("伙伴记忆索引繁忙，稍后重试")
            await asyncio.sleep(10)
            continue
        if not n:
            if scanned:
                log.info("伙伴记忆本地回看 回复=%d 可用=%d", scanned, kept)
                if wake:
                    wake.set()
            return
        scanned += n
        kept += count
        await asyncio.sleep(0.05)
