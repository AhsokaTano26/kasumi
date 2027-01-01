"""Interpret reactions to a specific receipt, never the mood of bystanders."""

import re
import sqlite3
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from kasumi.companion import depth, relationships, store
from kasumi.core.conversation import Peer
from kasumi.management.archive import room
from kasumi.management.authorship import indirect
from kasumi.management.evidence import normalized

WINDOW = 48 * 3600
LESSONS = {
    "verify": "上次被纠正了，这次先核实，不沿用旧结论",
    "attribution": "上次弄混了人或转述，先核对谁说的",
    "concise": "先说最要紧的一句，等对方需要再展开",
    "detail": "解释关键的一步，带上推理依据，别只报结论",
    "example": "试着用一个具体例子或类比讲清楚",
    "listen": "先接住对方的话，不急着给建议",
    "gentle": "这个玩笑不合适，换个温和的说法",
    "clarify": "上次理解有偏差，不确定时先问清楚",
    "encourage": "对方认可过这种鼓励，切题时可以延续",
    "reconsider": "当时改变过想法，保留变化和理由",
}
# A request heard *before* an answer is not an evaluation of that answer.
# Only unambiguous requests, self-corrections and legacy records use this vocabulary.
_EXPLICIT = {
    "verify": r"说错|记错|不对|弄错|错了|纠正|有误|胡说|编的|没核实|查证",
    "attribution": r"串台|认错|弄混|混了|搞混|不是我|不是他|不是她|张冠李戴|说反",
    "concise": r"太长|太多|简短|少说|啰嗦|简洁|短点|精简|只说结论",
    "detail": r"展开|说细|详细|细说|讲透|推导",
    "example": r"举.{0,3}例|例子|类比|比喻",
    "listen": r"听我|别分析|不.{0,5}建议|不.{0,5}讲道理|只想说|想倾诉|只想吐槽",
    "gentle": r"不好笑|别开玩笑|过分|不舒服|别调侃|有点伤人|别玩梗",
    "clarify": r"没听懂|搞错|误解|误会|理解错|没明白|没理解|搞反|不是这个意思",
    "encourage": r"很有用|帮到我|很受用|喜欢这样|好暖|谢谢.{0,5}鼓励|给了我勇气",
    "reconsider": r"改主意|改票|收回|现在觉得|先前|之前觉得|想错|重新想|改成|改口|改投",
}
_RETRACT = re.compile(
    r"撤回|收回|取消|别当真|当我没说|说反话|逗你|阴阳|讽刺|反讽|闹着玩|"
    r"我(?:才|刚才)?(?:看错|认错|弄错|误会|记错|搞错|说错|没说|不是说|没有说)|"
    r"没(?:有)?(?:说|弄|搞|认|记|理解)?错|你(?:并|又)?没(?:有)?(?:错|说错|弄错|搞错|问题)|"
    r"没(?:有)?嫌|假如|假设|[「『“\"]"
)
_VAGUE = re.compile(
    r"(?:嗯+|好+|好[吧的哦]|确实|收到|谢谢你?|哈哈+|行|懂了|对的?|哦+|可以|不错|ok|笑死|多谢)[啊哦啦呀了]*",
    re.I,
)
_SELF = re.compile(r"我(?:刚才|上次|确实|刚刚|之前)?(?:说错|理解错|弄错|搞错|混了|串台|认错|记错)")
_DIRECT = re.compile(
    r"上次|刚才|这次|刚刚|你|讲|说|回答|解释|回复|建议|别再|不用|只想|听我|问我|帮我"
)
_ADDRESS = re.compile(
    r"你(?:上次|刚才|刚刚|这样|这么|方才|前面)(?:那句|那段|的回答|的回复|说|答|讲|解释|举|用)"
)
_REVIEW = re.compile(
    r"你.{0,6}(?:想改进|反思|哪里没答好|有.{0,4}不足)|(?:我对你|给你).{0,6}(?:评价|反馈|意见)"
)
_STYLE = {"concise", "detail", "example", "gentle", "clarify", "listen", "attribution", "encourage"}


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source: Literal["feedback", "heard", "me"]
    quote: str = Field(min_length=2, max_length=100)
    effect: Literal["adjust", "helped", "self"]


@dataclass(frozen=True, repr=False)
class Reaction:
    n: int
    text: str


def install(db: sqlite3.Connection):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS companion_signals(
            reply INTEGER PRIMARY KEY REFERENCES companion_reviews(reply) ON DELETE CASCADE,
            support INTEGER NOT NULL REFERENCES qq_history(n) ON DELETE CASCADE,
            topic TEXT NOT NULL,lesson TEXT NOT NULL,effect TEXT NOT NULL,quote TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS companion_signals_by_source ON companion_signals(support);
    """)
    for name, event in (
        ("hide", "AFTER UPDATE OF hidden,kind ON qq_history_meta"),
        ("meta", "BEFORE DELETE ON qq_history_meta"),
        ("edit", "AFTER UPDATE OF bot,room,peer,sender,body,stamp,media ON qq_history"),
        ("refs", "AFTER UPDATE OF idx,parent ON qq_history_refs"),
        ("detach", "BEFORE DELETE ON qq_history_refs"),
    ):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS companion_signal_{name} {event}
            BEGIN DELETE FROM companion_signals WHERE support=old.n OR reply=old.n; END""")
    # Withdraw the earlier interpretation immediately when the same speaker replies again.
    db.execute("""CREATE TRIGGER IF NOT EXISTS companion_signal_new AFTER INSERT ON qq_history_meta
        WHEN new.kind IN ('message','ambient') AND new.hidden=0 BEGIN
        DELETE FROM companion_signals WHERE reply IN (
            SELECT t.reply FROM qq_history_refs a CROSS JOIN qq_history_refs r ON a.parent=r.idx
            JOIN companion_turns t ON t.reply=r.n JOIN qq_history h ON h.n=a.n
            JOIN qq_history b ON b.n=t.reply
            WHERE a.n=new.n AND h.bot=t.bot AND h.room=t.room AND h.peer=t.peer AND h.sender<>'bot'
            AND h.stamp BETWEEN b.stamp AND b.stamp+172800) AND support<new.n;
        END""")


def reactions(db: sqlite3.Connection, t: store.Turn) -> tuple[Reaction, ...]:
    if not t.cause or not t.direct:
        return ()
    rows = db.execute(
        """SELECT h.n,substr(h.body,1,512),h.media FROM qq_history_refs r
        CROSS JOIN qq_history_refs a ON r.idx=a.parent CROSS JOIN qq_history h ON h.n=a.n
        CROSS JOIN qq_history_meta m ON m.n=h.n
        WHERE r.n=? AND r.idx IS NOT NULL AND h.bot=? AND h.room=? AND h.peer=?
        AND h.sender=? AND h.n>r.n AND m.kind IN ('message','ambient') AND m.hidden=0
        AND h.stamp BETWEEN ? AND ?
        AND NOT EXISTS(SELECT 1 FROM qq_history_refs q JOIN qq_history x ON x.n=q.n
           WHERE q.idx=r.idx AND q.n<>r.n AND x.bot=h.bot AND x.room=h.room)
        ORDER BY h.n DESC LIMIT 3""",
        (t.reply, t.peer.bot, room(t.peer), t.peer.key, t.peer.user, t.stamp, t.stamp + WINDOW),
    )
    out = []
    for n, raw, media in rows:
        line = store.clean(raw)
        if not line or media or line.endswith("…") or indirect(line):
            break
        out.append(Reaction(n, line))
    return tuple(reversed(out))


def legacy(lesson: str, me: str, heard: str, replies: tuple[Reaction, ...]) -> Evidence | None:
    """Read an older structured answer only when the original explicit evidence survives."""
    if lesson not in _EXPLICIT:
        return None
    for source, line in (
        ("feedback", replies[-1].text if replies else ""),
        ("heard", heard),
        ("me", me),
    ):
        if len(line) <= 100 and re.search(_EXPLICIT[lesson], line):
            effect = "self" if source == "me" else ("helped" if lesson == "encourage" else "adjust")
            return Evidence(source=source, quote=line, effect=effect)
    return None


def validate(
    evidence: Evidence | None, lesson: str, t: store.Turn, heard: str, replies: tuple[Reaction, ...]
) -> int | None:
    """Return the verified source row. A selected substring cannot hide a later qualification."""
    if not evidence or lesson not in LESSONS:
        return None
    if evidence.source == "me":
        if (
            evidence.effect == "self"
            and depth.span(evidence.quote, t.said)
            and not indirect(t.said)
            and not re.search(
                r"没(?:有)?(?:说错|理解错|弄错|改主意|改票|改投|改口)|假设|如果|[?？]", t.said
            )
            and (lesson == "reconsider" or _SELF.search(t.said))
            and re.search(_EXPLICIT[lesson], t.said)
        ):
            return t.reply
        return None
    if not t.direct or not t.cause or lesson == "reconsider" or evidence.effect == "self":
        return None
    if evidence.source == "feedback" and replies:
        n, line = replies[-1].n, replies[-1].text
    elif (
        evidence.source == "heard"
        and not replies
        and (
            _ADDRESS.search(heard)
            or (_DIRECT.search(heard) and re.search(_EXPLICIT[lesson], heard))
        )
    ):
        n, line = t.cause, heard
    else:
        return None
    if (
        not depth.span(evidence.quote, line)
        or (
            len(normalized(evidence.quote)) < 3 and not re.search(_EXPLICIT[lesson], evidence.quote)
        )
        or _RETRACT.search(line)
        or _VAGUE.fullmatch(normalized(line))
        or indirect(line)
        or (
            evidence.effect == "helped"
            and (
                lesson not in _STYLE
                or re.search(r"不喜欢|没用|没帮|没懂|一点也不|根本不|还是不", line)
            )
        )
        or (lesson == "encourage" and evidence.effect != "helped")
    ):
        return None
    return n


def save(db: sqlite3.Connection, reply: int, n: int, topic: str, lesson: str, evidence: Evidence):
    db.execute(
        "INSERT OR REPLACE INTO companion_signals VALUES(?,?,?,?,?,?)",
        (reply, n, topic, lesson, evidence.effect, evidence.quote),
    )


def guidance(
    db: sqlite3.Connection,
    peer: Peer,
    before: int,
    query: str,
    now: int,
    limits: relationships.Boundaries,
    proactive: bool,
) -> tuple[str, set[int]]:
    """Only repeated independent feedback can generalize beyond its original topic."""
    rows = db.execute(
        """SELECT s.reply,t.cause,s.topic,s.lesson,s.effect,h.stamp,s.support,s.quote
        FROM companion_turns t CROSS JOIN companion_signals s USING(reply)
        CROSS JOIN qq_history h ON h.n=s.support CROSS JOIN qq_history_meta m ON m.n=h.n
        WHERE t.peer=? AND t.bot=? AND t.room=? AND t.cause>? AND t.reply<? AND s.support<?
        AND h.peer=t.peer AND h.room=t.room AND h.bot=t.bot AND h.sender=? AND m.hidden=0
        ORDER BY s.support DESC LIMIT 240""",
        (
            peer.key,
            peer.bot,
            room(peer),
            limits.cutoff,
            before,
            before,
            peer.user,
        ),
    ).fetchall()
    skip = {
        r[0]
        for r in rows
        if r[6] > r[0]
        and r[3] in ("verify", "attribution", "clarify", "gentle")
        and r[4] == "adjust"
    }
    # Stop nudging after a month without reinstating a corrected answer as a memory.
    rows = [r for r in rows if r[5] >= now - 30 * 86400]
    focus = depth.anchors(query)
    looking_back = not proactive and _REVIEW.search(query)
    for _, cause, topic, lesson, effect, stamp, support, quote in rows:
        if lesson not in LESSONS:
            continue
        category = {"listen": "advice", "gentle": "tease"}.get(lesson)
        if category and category in limits.entries:
            continue
        if lesson in ("concise", "detail") and any(
            r[3] in ("concise", "detail") and r[3] != lesson and r[6] > support for r in rows
        ):
            continue
        related = bool(focus & depth.anchors(topic))
        # A direct quote may be both feedback and the opening of the next exchange.
        repeated = any(
            r[1] != cause and r[6] != support and r[3] == lesson and r[4] == effect for r in rows
        )
        if not (related or looking_back) and (
            proactive or lesson not in _STYLE or not repeated or stamp < now - 7 * 86400
        ):
            continue
        label = "上次这样的回应有帮助" if effect == "helped" else "上次值得调整的地方"
        if effect == "helped" and any(
            r[1] != cause and r[6] < support and r[3] == lesson and r[4] == "adjust" for r in rows
        ):
            label = "此前需要调整，后来得到了肯定"
        elif repeated:
            label = "多次反馈都提到的做法"
        proof = f"谈到「{topic}」时，对方说过「{quote}」。" if looking_back else ""
        return f"{proof}{label}，{LESSONS[lesson]}。如果这次需求不同，以眼下的话为准。", skip
    return "", skip
