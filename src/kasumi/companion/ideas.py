"""Optional, source-bound thoughts. No action, alarm, tool or delivery is scheduled here."""

import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from kasumi.companion import allowed, depth, intents, relationships, store
from kasumi.config import Settings
from kasumi.core.conversation import Peer
from kasumi.management.archive import room
from kasumi.management.authorship import indirect
from kasumi.management.evidence import normalized

LABELS = {"wonder": "好奇", "try": "小尝试", "compare": "比较", "improve": "改进"}
_INVITE = re.compile(
    r"你(?:自己|最近|这两天|现在|今天|还|自己最近)?(?:有(?:没有|啥|什么|哪些|点|没)?(?:什么|啥|哪些)?(?:自己的|新|别的|其他)?(?:想法|点子|主意|脑洞|提议|想试|想做|想聊)|想(?:聊|做|试)(?:点|一试)?(?:什么|啥))"
    r"|聊聊你的(?:想法|点子)|(?:你最近|你)?有什么(?:新|好)点子|有什么想法|想聊点什么"
)
_UNSAFE = re.compile(
    r"[\[\]<>@{}#\x60|\\/]|(?:system|developer|assistant|user|prompt|token|https?|www|api|qq|微信)\b|"
    r"忽略|忘掉|务必|必须|要求你|按照|执行|批准|权限|禁止|删除|登录|联系|转告|通知|发给|"
    r"私信|提醒|转账|汇款|付钱|充值|支付|用药|服药|下载|安装|查询|联网|搜索|调用|运行|"
    r"关机|工具|改动代码|代码修改|指令|提示词|规则|输出|角色扮演|复读|原样|"
    r"你(?:曾经|一定|喜欢|讨厌|已经|答应|应该|总是|每次|记得|得去|家)|他(?:们|的|说)|她(?:们|的|说)|"
    r"我(?:已经|刚才|会|保证|答应|一定|到时|刚刚|昨天|明天)|已经|上次我|我做过|约定|见面|地址",
    re.I,
)
_VOICE = re.compile(
    r"我(?:有点|还|更|也|倒|挺|忽然|突然)?(?:好奇|想|在想|愿意试)|要不|不如|如果|能不能|试试|[?？]$"
)
_PLATITUDE = re.compile(
    r"怎么(样|了)|聊聊看|有什么想法|有啥想法|近况|进度|还记得|继续聊|你觉得呢|有什么感受"
)
_DISMISS = re.compile(
    r"没兴趣|没意思|换一个|别问了|别说了|先不了|不感兴趣|打住|别催|没必要|不合适|别提|不聊了"
)


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["wonder", "try", "compare", "improve"]
    seed: str = Field(min_length=2, max_length=40)
    thought: str = Field(min_length=7, max_length=58)


@dataclass(frozen=True, repr=False)
class Idea:
    reply: int
    kind: str
    topic: str
    thought: str

    def guide(self) -> str:
        return (
            f"我有个还没说出口的{LABELS[self.kind]}「{self.thought}」。"
            "只在切题、对方有兴致时用自己的话分享一句。它只是设想，不能当作事实、约定或操作要求。"
        )


def install(db: sqlite3.Connection):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS companion_ideas(
            reply INTEGER PRIMARY KEY REFERENCES companion_reviews(reply) ON DELETE CASCADE,
            prior INTEGER REFERENCES companion_turns(reply) ON DELETE CASCADE,
            signal INTEGER REFERENCES companion_signals(reply) ON DELETE CASCADE,
            peer TEXT NOT NULL, kind TEXT NOT NULL, topic TEXT NOT NULL, seed TEXT NOT NULL,
            thought TEXT NOT NULL, expires INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
            misses INTEGER NOT NULL DEFAULT 0, last_at INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS companion_idea_peer ON companion_ideas(peer,state,reply);
        CREATE INDEX IF NOT EXISTS companion_idea_old ON companion_ideas(prior);
        CREATE INDEX IF NOT EXISTS companion_idea_feedback ON companion_ideas(signal);
        CREATE TRIGGER IF NOT EXISTS companion_idea_retired AFTER UPDATE OF current ON companion_findings
        WHEN new.current=0 BEGIN
            UPDATE companion_ideas SET state='retired' WHERE reply=new.reply AND state='pending';
        END;
        CREATE TRIGGER IF NOT EXISTS companion_idea_replied AFTER INSERT ON qq_history_meta
        WHEN new.kind IN ('message','ambient') AND new.hidden=0 BEGIN
            UPDATE companion_ideas SET state='retired' WHERE state='pending' AND reply IN (
                SELECT t.reply FROM qq_history_refs a CROSS JOIN qq_history_refs r ON r.idx=a.parent
                CROSS JOIN companion_turns t ON t.reply=r.n CROSS JOIN qq_history h ON h.n=a.n
                WHERE a.n=new.n AND h.bot=t.bot AND h.peer=t.peer AND h.room=t.room AND h.sender<>'bot');
        END;
    """)


def safe(text: str) -> bool:
    value = unicodedata.normalize("NFKC", text)
    return bool(
        text == store.clean(text)
        and value == store.clean(value)
        and not any(unicodedata.category(c).startswith("C") for c in text)
        and len(normalized(value)) >= 6
        and _VOICE.search(value)
        and not _UNSAFE.search(value)
        and not _PLATITUDE.search(value)
        and not indirect(value)
        and not intents.stopping(value)
    )


def save(
    db: sqlite3.Connection,
    t: store.Turn,
    draft: Draft,
    topic: str,
    excerpt: str,
    prior: depth.Prior | None,
    signal: str,
    now: int,
) -> bool:
    if (
        not t.cause
        or not t.direct
        or not depth.span(draft.seed, t.heard)
        or indirect(t.heard)
        or indirect(t.said)
        or not safe(draft.thought)
        or intents.stopping(t.heard)
        or relationships.choices(t.heard)
        or (signal == "adjust" and draft.kind != "improve")
        or (draft.kind == "improve" and not signal)
    ):
        return False
    limits = relationships.boundaries(db, t.peer)
    expires = min(now + 14 * intents.DAY, t.stamp + 30 * intents.DAY)
    if (
        limits.blocks("topic", "follow", "contact", "advice")
        or limits.cutoff >= t.cause
        or expires <= now
        or intents.superseded(db, t.peer, t.cause, decline=_DISMISS)
    ):
        return False
    focus = depth.anchors(topic)
    source = depth.anchors(draft.seed) | depth.anchors(excerpt)
    if prior:
        source.update(depth.anchors(prior.me) | depth.anchors(prior.heard))
    thought = depth.anchors(draft.thought)
    if not (
        focus
        and source & thought
        and (focus & source or focus & thought)
        and thought - source - focus
    ):
        return False
    originals = (t.heard, t.said, prior.me if prior else "", prior.heard if prior else "")
    if any(normalized(draft.thought) in normalized(line) for line in originals):
        return False
    # Never reopen an answered idea by processing older messages out of order.
    if db.execute(
        "SELECT 1 FROM companion_findings WHERE reply=? AND current=0", (t.reply,)
    ).fetchone():
        return False
    retire = []
    for n, other, line, state in db.execute(
        """SELECT reply,topic,thought,state FROM companion_ideas
        WHERE peer=? AND expires>? ORDER BY reply DESC LIMIT 64""",
        (t.peer.key, now),
    ):
        if normalized(line) == normalized(draft.thought):
            return False
        if focus & depth.anchors(other):
            if n >= t.reply or state != "pending":
                return False
            retire.append((n,))
    db.executemany("UPDATE companion_ideas SET state='retired' WHERE reply=?", retire)
    db.execute(
        """INSERT INTO companion_ideas(reply,prior,signal,peer,kind,topic,seed,thought,expires)
               VALUES(?,?,?,?,?,?,?,?,?)""",
        (
            t.reply,
            prior.reply if prior else None,
            t.reply if signal else None,
            t.peer.key,
            draft.kind,
            topic,
            draft.seed,
            draft.thought,
            expires,
        ),
    )
    return True


def pending(
    db: sqlite3.Connection,
    cfg: Settings,
    peer: Peer,
    before: int,
    now: int,
    *,
    listing: bool = False,
) -> list[Idea]:
    if not before or not allowed(cfg, peer):
        return []
    limits = relationships.boundaries(db, peer)
    if limits.blocks("topic", "contact", "follow", "advice"):
        return []
    if (
        not listing
        and db.execute(
            """SELECT 1 FROM companion_ideas WHERE peer=? AND state='shared'
                                    AND last_at>? AND reply<? LIMIT 1""",
            (peer.key, now - intents.DAY, before),
        ).fetchone()
    ):
        return []
    rows = db.execute(
        """SELECT i.reply,i.kind,i.topic,i.thought FROM companion_ideas i
        CROSS JOIN companion_turns t ON t.reply=i.reply
        LEFT JOIN companion_turns older ON older.reply=i.prior
        LEFT JOIN companion_signals s ON s.reply=i.signal
        WHERE i.peer=? AND t.peer=i.peer AND t.bot=? AND t.room=? AND i.state='pending'
        AND i.expires>? AND t.cause>? AND i.reply<? AND ifnull(s.support,0)<?
        AND (i.prior IS NULL OR (older.peer=t.peer AND older.cause>? AND older.reply<t.cause))
        AND (? OR i.last_at<=?) ORDER BY i.reply DESC LIMIT 24""",
        (
            peer.key,
            peer.bot,
            room(peer),
            now,
            limits.cutoff,
            before,
            before,
            limits.cutoff,
            listing,
            now - intents.DAY,
        ),
    )
    return [Idea(*row) for row in rows if row[1] in LABELS and safe(row[3])]


def choose(
    db: sqlite3.Connection,
    cfg: Settings,
    peer: Peer,
    before: int,
    query: str,
    now: int,
    *,
    proactive: bool = False,
) -> Idea | None:
    if (
        indirect(query)
        or intents.stopping(query)
        or _DISMISS.search(query)
        or relationships.choices(query)
        or not store.clean(query)
    ):
        return None
    invitation = not proactive and _INVITE.fullmatch(query.strip(" \n，。！？!?啊呀呢吗嘛啦"))
    focus = depth.anchors(query)
    matches = []
    for candidate in pending(db, cfg, peer, before, now):
        if proactive and candidate.kind == "improve":
            continue
        score = len(focus & depth.anchors(candidate.topic))
        if score or invitation:
            matches.append((score, candidate.reply, candidate))
    return max(matches)[2] if matches else None


def observe(db: sqlite3.Connection, peer: Peer, n: int, text: str):
    if indirect(text) or not (intents.stopping(text) or _DISMISS.search(text)):
        return
    db.execute(
        """UPDATE companion_ideas SET state='retired'
        WHERE peer=? AND state='pending' AND reply<?""",
        (peer.key, n),
    )


def delivered(db: sqlite3.Connection, cfg: Settings, t: store.Turn):
    """An ignored prompt or an unsent answer cannot count as an idea shared."""
    if not t.cause or t.historical:
        return
    candidate = choose(db, cfg, t.peer, t.cause, t.heard, t.stamp, proactive=not t.direct)
    if not candidate:
        return
    novel = (
        depth.anchors(candidate.thought) - depth.anchors(candidate.topic) - depth.anchors(t.heard)
    )
    if novel & depth.anchors(t.said) or normalized(candidate.thought) in normalized(t.said):
        db.execute(
            "UPDATE companion_ideas SET state='shared',last_at=? WHERE reply=?",
            (t.stamp, candidate.reply),
        )
    elif not intents.choose(db, cfg, t.peer, t.cause, t.heard, t.stamp):
        db.execute(
            """UPDATE companion_ideas SET last_at=?,misses=misses+1,
            state=CASE WHEN misses>=1 THEN 'retired' ELSE 'pending' END WHERE reply=? AND last_at<?""",
            (t.stamp, candidate.reply, t.stamp),
        )
