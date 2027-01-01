"""Look for continuity within one person's conversations, with revocable evidence."""

import re
import sqlite3
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from kasumi.companion import intents, relationships, store
from kasumi.config import Settings
from kasumi.management.authorship import indirect
from kasumi.management.evidence import normalized
from kasumi.management.temporal import calendar_day

_CHANGES = re.compile(r"为什么|理由|依据|之前|变化|改变|改主意|改口|最初|原来|当初|怎么想的")
RELATION = {"continue": "延续", "develop": "有了新想法", "revise": "改变了看法"}
_GENERIC = frozenset(
    "怎么 想法 觉得 认为 继续 事情 问题 建议 回答 观点 说说 可以 聊聊 没有 看看 我想 选择 最后 刚才".split()
)


class Insight(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    reason: str = Field(max_length=64)
    relation: Literal["none", "continue", "develop", "revise"]
    earlier: str = Field(max_length=52)


@dataclass(frozen=True, repr=False)
class Prior:
    reply: int
    date: str
    heard: str
    me: str

    def view(self) -> dict:
        return dict(day=self.date, heard=self.heard, me=self.me)


def install(db: sqlite3.Connection):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS companion_depth(
            reply INTEGER PRIMARY KEY REFERENCES companion_findings(reply) ON DELETE CASCADE,
            reason TEXT NOT NULL, relation TEXT NOT NULL,
            prior INTEGER REFERENCES companion_turns(reply) ON DELETE CASCADE,
            earlier TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS companion_prior ON companion_depth(prior);
    """)


def anchors(text: str) -> set[str]:
    return intents.anchors(text) - _GENERIC


def prior(
    db: sqlite3.Connection, cfg: Settings, t: store.Turn, candidates: list[store.Turn] | None = None
) -> Prior | None:
    """At most one real, related, earlier exchange. Never link by proximity alone."""
    if not t.direct or not t.cause or not t.heard or indirect(t.heard):
        return None
    bounds = relationships.boundaries(db, t.peer)
    if bounds.blocks("topic") or bounds.cutoff >= t.cause or relationships.choices(t.heard):
        return None
    focus = anchors(t.heard)
    if not focus:
        return None
    best = None
    rank = (0, False, 0)
    if candidates is None:
        candidates = store.recent(db, cfg, t.peer, t.cause, limit=32)
    for old in candidates:
        if (
            old.peer != t.peer
            or old.reply >= t.cause
            or not old.direct
            or not old.cause
            or old.cause <= bounds.cutoff
            or (old.historical and not cfg.companion.backfill_days)
            or not 0 <= t.stamp - old.stamp <= 30 * intents.DAY
            or old.said == t.said
            or indirect(old.heard)
            or indirect(old.said)
            or relationships.choices(old.heard)
        ):
            continue
        heard, me = old.heard[:96], old.said[:128]
        overlap = focus & anchors(heard)
        if not overlap:
            continue
        day = calendar_day(old.stamp)
        score = (len(overlap), day != calendar_day(t.stamp), old.reply)
        if score > rank:
            best = Prior(old.reply, str(day), heard, me)
            rank = score
    return best


def span(value: str, original: str) -> bool:
    return bool(
        value
        and value in original
        and not value.endswith("…")
        and value == store.clean(value)
        and len(normalized(value)) >= 2
    )


def subject(topic: str, t: store.Turn, old: Prior | None) -> str:
    """A renamed proposal can change entirely while the subject of both questions stays put."""
    if not old or not (shared := anchors(old.heard) & anchors(t.heard)):
        return ""
    if shared & anchors(topic):
        return topic
    for match in SequenceMatcher(None, old.heard, t.heard, autojunk=False).get_matching_blocks():
        line = t.heard[match.b : match.b + match.size].strip("，、！？。 ,.!?")
        if (
            3 <= len(normalized(line)) <= 28
            and anchors(line) & shared
            and line == store.clean(line)
        ):
            return line
    return ""


def validated(
    info: Insight | None, t: store.Turn, old: Prior | None, topic: str, excerpt: str
) -> tuple[str, str, int | None, str] | None:
    """An invented reason cannot overwrite a good excerpt, or the other way around."""
    if not info or indirect(t.said):
        return None
    reason = (
        info.reason
        if span(info.reason, t.said)
        and normalized(info.reason) != normalized(excerpt)
        and len(normalized(info.reason)) >= 4
        else ""
    )
    if (
        old
        and info.relation in RELATION
        and span(info.earlier, old.me)
        and subject(topic, t, old)
        and (info.relation == "continue" or normalized(info.earlier) != normalized(excerpt))
    ):
        return reason, info.relation, old.reply, info.earlier
    return (reason, "none", None, "") if reason else None


def describe(
    excerpt: str,
    reason: str | None,
    relation: str | None,
    earlier: str | None,
    query: str,
    *,
    proactive: bool,
) -> str:
    line = f"我当时说过「{excerpt}」"
    if reason and reason not in excerpt:
        line += f"，当时的理由是「{reason}」"
    if relation in RELATION:
        if earlier and not proactive and _CHANGES.search(query):
            line = f"更早我说过「{earlier}」，后来{RELATION[relation]}。{line}"
        else:
            line += f"（与更早的对话相比，{RELATION[relation]}）"
    return line
