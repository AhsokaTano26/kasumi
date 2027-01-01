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
from kasumi.management.authorship import indirect, outer_text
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
_END = re.compile(
    r"(?:这件事|这个|那件事|这事|我|还是|先)?(?:没兴趣|不感兴趣|不聊了|算了|打住|换一个|"
    r"不要了|别说了|别问了|不用了|不需要了|别提了|别再提了|先不了|取消了?|结束了?|解决了?|搞定了?)"
    r"[啦吧啊哦。！!，,\s]*"
)
OPEN = ("pending", "waiting")


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: int
    kind: Literal["wonder", "try", "compare", "improve"]
    seed: str = Field(min_length=2, max_length=28)
    thought: str = Field(min_length=7, max_length=58)


@dataclass(frozen=True, repr=False)
class Idea:
    reply: int
    kind: str
    topic: str
    thought: str
    waiting: bool = False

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
        CREATE TRIGGER IF NOT EXISTS companion_idea_retired_v2 AFTER UPDATE OF current ON companion_findings
        WHEN new.current=0 BEGIN
            UPDATE companion_ideas SET state='retired' WHERE reply=new.reply AND state IN ('pending','waiting');
        END;
        CREATE TRIGGER IF NOT EXISTS companion_idea_replied_v2 AFTER INSERT ON qq_history_meta
        WHEN new.kind IN ('message','ambient') AND new.hidden=0 BEGIN
            UPDATE companion_ideas SET state='retired' WHERE state IN ('pending','waiting') AND reply IN (
                SELECT t.reply FROM qq_history_refs a CROSS JOIN qq_history_refs r ON r.idx=a.parent
                CROSS JOIN companion_turns t ON t.reply=r.n CROSS JOIN qq_history h ON h.n=a.n
                WHERE a.n=new.n AND h.bot=t.bot AND h.peer=t.peer AND h.room=t.room AND h.sender<>'bot');
        END;
        DROP TRIGGER IF EXISTS companion_idea_retired;
        DROP TRIGGER IF EXISTS companion_idea_replied;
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


def _closed(text: str, focus: set[str]) -> bool:
    """Bare refusals and withdrawals of this subject count. Unrelated updates do not."""
    line = outer_text(text)
    if _END.fullmatch(line):
        return True
    folded = line.casefold().replace("吉他", "吉它")
    if not any(key in folded for key in focus):
        return False
    return not indirect(line) and (intents.stopping(line) or bool(_DISMISS.search(line)))


def _subsequent(db: sqlite3.Connection, t: store.Turn, focus: set[str]) -> str:
    # Stream only this speaker's later messages when creating a draft. A refusal
    # can predate the 64 most recent lines. Never forward this check to the model.
    rows = db.execute(
        """SELECT substr(h.body,1,512) FROM qq_history h JOIN qq_history_meta m USING(n)
        WHERE h.bot=? AND h.peer=? AND h.room=? AND h.sender=? AND h.n>?
        AND m.kind IN ('ambient','message') AND m.hidden=0 ORDER BY h.n DESC""",
        (t.peer.bot, t.peer.key, room(t.peer), t.peer.user, t.cause),
    )
    count = 0
    for (text,) in rows:
        count += 1
        if _closed(text, focus):
            return "closed"
    return "waiting" if count > 64 else "pending"


def save(
    db: sqlite3.Connection,
    t: store.Turn,
    draft: Proposal,
    prior: depth.Prior | None,
    signal: str,
    now: int,
    *,
    replay: bool = False,
) -> str:
    topic = draft.seed
    if (
        not t.cause
        or not t.direct
        or not depth.span(draft.seed, t.heard)
        or indirect(t.heard)
        or indirect(t.said)
        or intents.stopping(t.heard)
        or relationships.choices(t.heard)
    ):
        return "source"
    if not safe(draft.thought):
        return "content"
    if (signal == "adjust" and draft.kind != "improve") or (draft.kind == "improve" and not signal):
        return "feedback"
    limits = relationships.boundaries(db, t.peer)
    if limits.blocks("topic") or limits.cutoff >= t.cause:
        return "closed"
    focus = depth.anchors(topic)
    source = focus | depth.anchors(t.heard) | depth.anchors(t.said)
    earlier = (depth.anchors(prior.me) | depth.anchors(prior.heard)) if prior else set()
    thought = depth.anchors(draft.thought)
    # A comparison can name two details ("半透明的纸" and "透明胶片")
    # without repeating the shared subject ("星座地图") in the sentence.
    links_both = (
        focus & earlier
        and len(thought & (source - earlier)) >= 2
        and len(thought & (earlier - source)) >= 2
    )
    if not ((focus & thought or links_both) and thought - source - earlier):
        return "source"
    originals = (t.heard, t.said, prior.me if prior else "", prior.heard if prior else "")
    if any(normalized(draft.thought) in normalized(line) for line in originals):
        return "duplicate"
    # Never reopen an answered idea by processing older messages out of order.
    if db.execute(
        """SELECT 1 FROM companion_findings WHERE reply=? AND current=0
        UNION ALL SELECT 1 FROM companion_ideas WHERE reply=?""",
        (t.reply, t.reply),
    ).fetchone():
        return "duplicate"
    disposition = _subsequent(db, t, focus)
    if disposition == "closed":
        return "closed"
    if replay or t.stamp <= now - 7 * intents.DAY or limits.blocks("follow", "contact", "advice"):
        disposition = "waiting"
    retire = []
    for n, other, line, state in db.execute(
        """SELECT reply,topic,thought,state FROM companion_ideas
        WHERE peer=? AND expires>? ORDER BY reply DESC LIMIT 64""",
        (t.peer.key, now),
    ):
        if normalized(line) == normalized(draft.thought):
            return "duplicate"
        if focus & depth.anchors(other):
            if n >= t.reply or state not in OPEN:
                return "duplicate"
            retire.append((n,))
    db.executemany("UPDATE companion_ideas SET state='retired' WHERE reply=?", retire)
    db.execute(
        """INSERT INTO companion_ideas(reply,prior,signal,peer,kind,topic,seed,thought,expires,state)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (
            t.reply,
            prior.reply if prior else None,
            t.reply if signal else None,
            t.peer.key,
            draft.kind,
            topic,
            draft.seed,
            draft.thought,
            now + 14 * intents.DAY,
            disposition,
        ),
    )
    return disposition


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
    # A fresh draft may have gone quiet since insertion. Use the author index,
    # not the distance in global sequence numbers (other speakers do not count).
    rows = db.execute(
        """SELECT i.reply,i.kind,i.topic,i.thought,
        i.state='waiting' OR h.stamp<=? OR t.cause<coalesce((
            SELECT q.n FROM qq_history q JOIN qq_history_meta m ON m.n=q.n
            WHERE q.bot=? AND q.peer=? AND q.room=? AND q.sender=? AND q.n<?
            AND m.kind IN ('ambient','message') AND m.hidden=0 ORDER BY q.n DESC LIMIT 1 OFFSET 64
        ),0) FROM companion_ideas i
        CROSS JOIN companion_turns t ON t.reply=i.reply
        JOIN qq_history h ON h.n=t.reply
        LEFT JOIN companion_turns older ON older.reply=i.prior
        LEFT JOIN companion_signals s ON s.reply=i.signal
        WHERE i.peer=? AND t.peer=i.peer AND t.bot=? AND t.room=? AND i.state IN ('pending','waiting')
        AND (? OR (t.historical=0 AND ifnull(older.historical,0)=0))
        AND i.expires>? AND t.cause>? AND i.reply<? AND ifnull(s.support,0)<?
        AND (i.prior IS NULL OR (older.peer=t.peer AND older.cause>? AND older.reply<t.cause))
        AND (? OR i.last_at<=?) ORDER BY i.reply DESC LIMIT 64""",
        (
            now - 7 * intents.DAY,
            peer.bot,
            peer.key,
            room(peer),
            peer.user,
            before,
            peer.key,
            peer.bot,
            room(peer),
            cfg.companion.backfill_days,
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
        if candidate.waiting and (
            invitation
            or not score
            or (normalized(candidate.topic) not in normalized(query) and score < 2)
        ):
            continue
        if score or invitation:
            matches.append((score, candidate.reply, candidate))
    return max(matches)[2] if matches else None


def observe(db: sqlite3.Connection, peer: Peer, n: int, text: str):
    if indirect(text) or not (intents.stopping(text) or _DISMISS.search(text)):
        return
    rows = db.execute(
        """SELECT reply,topic FROM companion_ideas
        WHERE peer=? AND state IN ('pending','waiting') AND reply<?""",
        (peer.key, n),
    ).fetchall()
    db.executemany(
        "UPDATE companion_ideas SET state='retired' WHERE reply=?",
        [(reply,) for reply, topic in rows if _closed(text, depth.anchors(topic))],
    )


def delivered(db: sqlite3.Connection, cfg: Settings, t: store.Turn):
    """An ignored prompt or an unsent answer cannot count as an idea shared."""
    if not t.cause or t.historical or intents.choose(db, cfg, t.peer, t.cause, t.heard, t.stamp):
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
    else:
        db.execute(
            """UPDATE companion_ideas SET last_at=?,misses=misses+1,
            state=CASE WHEN misses>=1 THEN 'retired' ELSE state END WHERE reply=? AND last_at<?""",
            (t.stamp, candidate.reply, t.stamp),
        )
