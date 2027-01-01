"""An opt-in, owner-specific contact window. The group system never calls push()."""

import asyncio
import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from kasumi.channels.qq import PushDenied
from kasumi.companion import allowed, intents, relationships, store
from kasumi.config import Settings
from kasumi.core.budget import BEIJING
from kasumi.core.conversation import Peer
from kasumi.management.archive import room
from kasumi.management.history_assets import message_digest
from kasumi.management.records import accepts_push
from kasumi.management.temporal import calendar_day

if TYPE_CHECKING:
    from kasumi.core.engine import Engine

log = logging.getLogger(__name__)
QUIET = 30 * 60


def owner(cfg: Settings) -> Peer | None:
    user = cfg.companion.contact_owner
    if not user or user not in cfg.access.owners or not cfg.companion.owner_private:
        return None
    peer = Peer(cfg.qq.app_id, user)
    return peer if peer.owner(cfg.access) and allowed(cfg, peer) else None


def previous(db: sqlite3.Connection, cfg: Settings, peer: Peer, before: int, now: int) -> str:
    if peer != owner(cfg):
        return ""
    row = db.execute(
        """SELECT h.body FROM companion_outreach o
        JOIN companion_intents i ON i.n=o.origin JOIN qq_history h ON h.n=o.delivered
        JOIN qq_history_meta m ON h.n=m.n WHERE o.bot=? AND o.state='sent' AND i.peer=?
        AND o.stamp BETWEEN ? AND ? AND h.peer=i.peer AND h.bot=o.bot AND h.sender='bot'
        AND m.kind='push' AND m.hidden=0 AND o.delivered=(
            SELECT max(n) FROM qq_history WHERE bot=o.bot AND peer=i.peer AND n<?)
        """,
        (peer.bot, peer.key, now - 86400, now, before),
    ).fetchone()
    if row and (body := store.clean(row[0])):
        return f"刚才是我先给这位发言者发了这句「{body}」。如果对方在接话，顺着聊。"
    return ""


def install(db: sqlite3.Connection):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS companion_contact_control(
            peer TEXT PRIMARY KEY, after_n INTEGER NOT NULL, paused INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS companion_followups(
            reply INTEGER PRIMARY KEY REFERENCES companion_findings(reply) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS companion_outreach(
            bot TEXT NOT NULL,day TEXT NOT NULL,stamp INTEGER NOT NULL,
            state TEXT NOT NULL DEFAULT 'reserved',
            origin INTEGER REFERENCES companion_intents(n) ON DELETE SET NULL,
            delivered INTEGER REFERENCES qq_history(n) ON DELETE SET NULL,
            PRIMARY KEY(bot,day)
        );
        CREATE INDEX IF NOT EXISTS companion_outreach_n ON companion_outreach(delivered);
        CREATE INDEX IF NOT EXISTS companion_outreach_origin ON companion_outreach(origin);
    """)


def initialize(db: sqlite3.Connection, cfg: Settings):
    if peer := owner(cfg):
        with db:
            db.execute(
                """INSERT OR IGNORE INTO companion_contact_control(peer,after_n)
                SELECT ?,coalesce(max(n),0) FROM qq_history""",
                (peer.key,),
            )


def withdraw(db: sqlite3.Connection, peer: Peer):
    """Cancelling QQ consent also invalidates pre-cancellation plans after a re-opt-in."""
    with db:
        db.execute(
            """UPDATE companion_contact_control SET after_n=(SELECT coalesce(max(n),0) FROM qq_history)
            WHERE peer=?""",
            (peer.key,),
        )
        db.execute(
            "UPDATE companion_intents SET state='retired' WHERE peer=? AND contact=1 AND state='pending'",
            (peer.key,),
        )


def command(db: sqlite3.Connection, cfg: Settings, peer: Peer, action: str, now: int) -> str:
    if peer != owner(cfg):
        return "没有为当前私聊开启主动联系。"
    if action in ("pause", "resume"):
        withdraw(db, peer)
        with db:
            db.execute(
                "UPDATE companion_contact_control SET paused=? WHERE peer=?",
                (action == "pause", peer.key),
            )
        return "已暂停主动私聊。" if action == "pause" else "已恢复主动私聊，只考虑之后的新事情。"
    if action not in ("", "status"):
        return "用法 /a memory companion status、pause 或 resume。"
    if not accepts_push(db, peer):
        return "QQ 已关闭主动消息，主动私聊暂停。恢复后只考虑新事情。"
    gate = db.execute(
        "SELECT after_n,paused FROM companion_contact_control WHERE peer=?", (peer.key,)
    ).fetchone()
    if (
        not gate
        or gate[1]
        or relationships.boundaries(db, peer).blocks("contact", "topic", "follow")
    ):
        return "主动私聊已暂停。相处偏好里的静默要求也会生效。"
    row = db.execute(
        "SELECT state FROM companion_outreach WHERE bot=? AND day=?",
        (peer.bot, calendar_day(now).isoformat()),
    ).fetchone()
    state = {
        "sent": "已送达",
        "denied": "未获准投递",
        "uncertain": "结果未确认",
        "reserved": "已预留",
    }.get(row[0] if row else "", "未尝试")
    return f"主动私聊 10:00–22:00（北京）每天最多一次 · 今日{state}"


def guidance(db: sqlite3.Connection, cfg: Settings, peer: Peer, n: int, query: str) -> str:
    """Tell the main model the real limits without granting a send tool."""
    if "提醒我" not in query or peer != owner(cfg):
        return ""
    if (
        not accepts_push(db, peer)
        or not db.execute(
            "SELECT 1 FROM companion_contact_control WHERE peer=? AND paused=0 AND after_n<?",
            (peer.key, n),
        ).fetchone()
        or relationships.boundaries(db, peer).blocks("contact", "topic", "follow")
    ):
        return "主动联系已暂停。不要答应提醒或声称已安排。"
    if not intents.reminder(store.clean(query)):
        return "只考虑明天或后天的具体日常小事。不能设定闹钟、定点或重复提醒。信息不足可问清，不声称已安排。"
    return (
        "这类具体小事可以先记着。到那天北京时间 10–22 点，私聊安静且 QQ 允许时才可能主动提醒，"
        "每天最多一次。不要声称已经设好提醒或保证准时送达。"
    )


def wording(cfg: Settings, t: store.Turn, kind: str) -> str:
    if t.historical or not t.direct or not t.cause or intents.stopping(t.heard):
        return ""
    name = cfg.access.owner_label
    lead = name + "，" if name else ""
    if kind == "promise" and (task := intents.reminder(t.heard)):
        return f"{lead}你让我记着的那件事，今天别忘了{task}呀～"
    if kind == "follow" and (event := intents.personal_event(t.heard)):
        return f"{lead}还记得你说的{event}，后来怎么样啦？想说的时候我在听～"
    return ""


@dataclass(frozen=True, repr=False)
class Candidate:
    n: int
    last: int
    day: str
    body: str


def candidate(app: "Engine", peer: Peer, now: int) -> Candidate | None:
    cfg, db = app.config, app.store.db
    instant = datetime.fromtimestamp(now, BEIJING)
    if not (
        10 <= instant.hour < 22
        and app.admin
        and peer == owner(cfg)
        and not app._busy(peer)
        and app.admin.records.may_push(peer)
    ):
        return None
    gate = db.execute(
        "SELECT after_n FROM companion_contact_control WHERE peer=? AND paused=0", (peer.key,)
    ).fetchone()
    if not gate:
        return None
    latest = db.execute(
        "SELECT n,stamp FROM qq_history WHERE bot=? AND peer=? ORDER BY n DESC LIMIT 1",
        (peer.bot, peer.key),
    ).fetchone()
    if not latest or now - latest[1] < QUIET:
        return None
    due = intents.pending(db, cfg, peer, store.END, now, contact=True)
    for item in sorted(due, key=lambda x: x.kind != "promise"):
        if item.n <= gate[0]:
            continue
        turns = store.read(
            db,
            cfg,
            room(peer),
            "t.cause=? AND t.reply=(SELECT reply FROM companion_intents WHERE n=?)",
            (item.n, item.n),
        )
        if len(turns) != 1:
            continue
        t = turns[0]
        # Only a grounded daily reflection may independently propose a check-in.
        if (
            item.kind == "follow"
            and not db.execute(
                "SELECT 1 FROM companion_followups WHERE reply=?", (t.reply,)
            ).fetchone()
        ):
            continue
        if (body := wording(cfg, t, item.kind)) and not intents.superseded(db, peer, item.n):
            return Candidate(item.n, latest[0], instant.date().isoformat(), body)
    return None


async def step(app: "Engine", online: Callable[[], bool]) -> str:
    db = app.store.db
    now = int(time.time())
    peer = owner(app.config)
    if not peer or not online():
        return ""
    day = calendar_day(now).isoformat()
    if db.execute(
        "SELECT 1 FROM companion_outreach WHERE bot=? AND day=?", (peer.bot, day)
    ).fetchone():
        return ""
    item = candidate(app, peer, now)
    if not item:
        return ""
    with db:
        if not db.execute(
            "INSERT OR IGNORE INTO companion_outreach(bot,day,stamp,origin) VALUES(?,?,?,?)",
            (peer.bot, day, now, item.n),
        ).rowcount:
            return ""

    def still_allowed() -> bool:
        return online() and candidate(app, peer, int(time.time())) == item

    outcome = "uncertain"
    delivered = None
    try:
        async with asyncio.timeout(20):
            receipt = await app.admin.api.push(peer, item.body, allowed=still_allowed)
        if receipt:
            outcome = "sent"
            row = db.execute(
                """SELECT h.n FROM qq_history_refs r JOIN qq_history h USING(n) JOIN qq_history_meta m USING(n)
                WHERE r.mid=? AND h.bot=? AND h.peer=? AND h.sender='bot' AND m.kind='push' AND m.hidden=0 ORDER BY h.n DESC LIMIT 1""",
                (message_digest(receipt), peer.bot, peer.key),
            ).fetchone()
            delivered = row[0] if row else None
    except PushDenied:
        outcome = "denied"
    except Exception as exc:
        log.warning("伙伴主动私聊未确认 类型=%s", type(exc).__name__)
    finally:
        with db:
            db.execute(
                "UPDATE companion_outreach SET state=?,delivered=? WHERE bot=? AND day=?",
                (outcome, delivered, peer.bot, day),
            )
            db.execute(
                "UPDATE companion_intents SET state=? WHERE n=? AND state='pending'",
                ("addressed" if outcome == "sent" else "retired", item.n),
            )
        log.info("伙伴主动私聊 结果=%s 今日不再尝试", outcome)
    return outcome


async def run(app: "Engine", online: Callable[[], bool]):
    while True:
        await asyncio.sleep(60)
        try:
            await step(app, online)
        except Exception as exc:
            log.warning("伙伴私聊暂缓 类型=%s", type(exc).__name__)
