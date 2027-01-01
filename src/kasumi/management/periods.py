"""On-demand time series from one speaker's visible records in one QQ group."""

import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta

from kasumi.core.conversation import Peer
from kasumi.management import attribution
from kasumi.management.archive import room
from kasumi.management.recall_query import Plan, Query
from kasumi.management.signals import MAX_BODY, Signal, clean, signal
from kasumi.management.temporal import spread

_EPOCH = date(1970, 1, 1)


@dataclass
class Month:
    count: int = 0
    mentions: int = 0
    days: set[int] = field(default_factory=set)
    topics: dict[str, set[int]] = field(default_factory=lambda: defaultdict(set))
    examples: dict[str, tuple[int, int, int, str]] = field(default_factory=dict, repr=False)
    highlights: list[tuple[int, int, str]] = field(default_factory=list, repr=False)
    turns: dict[str, list[tuple[int, int, str]]] = field(
        default_factory=lambda: defaultdict(list), repr=False
    )

    def add(self, n: int, day: int, raw: str, highlighted: bool, cached: Signal | None = None):
        self.count += 1
        self.days.add(day)
        info = cached or signal(raw)
        self.mentions += info.addressed
        topics = info.topics.split(",") if info.topics else ()
        for topic in topics:
            self.topics[topic].add(day)
        if not (highlighted or info.point or info.score >= 8):
            return
        if not (text := clean(raw)):
            return
        if info.point:
            points = self.turns[info.point]
            points.append((day, n, text))
            if len(points) > 5:
                points.sort()
                del points[1]
        if highlighted:
            self.highlights.append((day, n, text))
        elif info.score:
            sample = (info.score, day, n, text)
            key = min(topics, default="近况")
            if key not in self.examples or sample > self.examples[key]:
                self.examples[key] = sample

    def evidence(self):
        """Within each month, prefer a change, its context and distinct topics."""
        changes = self.turns.get("变动")
        if changes:
            yield max(changes), "〔变动线索〕"
        for mark in sorted(self.highlights)[:2]:
            yield mark, ""
        if plans := self.turns.get("计划或进展"):
            yield min(plans), "〔当时〕"
        if changes:
            yield min(changes), "〔变动线索〕"
        for _, day, n, text in sorted(self.examples.values(), reverse=True):
            yield (day, n, text), ""

    def summary(self, name: str) -> str:
        common = sorted(((-len(days), k) for k, days in self.topics.items() if len(days) >= 2))
        labels = "、".join(k for _, k in common[:2])
        return f"{name} {self.count}条/{len(self.days)}天/@{self.mentions}" + (
            " " + labels if labels else ""
        )


def highlight_ids(db: sqlite3.Connection, q: Query, request: Plan) -> set[int]:
    """Only index references. The caller must still apply the ordinary history visibility query."""
    sender = request.sender
    if not q.peer.group or sender in ("", "bot") or sender in q.ignored:
        return set()
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='qq_import_highlights'").fetchone():
        return set()
    author = Peer(q.peer.bot, sender, q.peer.group)
    return {
        n
        for (n,) in db.execute(
            "SELECT i.n FROM qq_import_highlights i CROSS JOIN qq_history h ON h.n=i.n "
            "WHERE h.peer=? AND i.n<? AND h.stamp>=? AND h.stamp<? ORDER BY i.n LIMIT 128",
            (author.key, q.before, request.start, request.end),
        )
    }


def render(db: sqlite3.Connection, q: Query, request: Plan, budget: int) -> str:
    """No persisted inference. A deletion, a hidden source or a date bound takes effect immediately."""
    sender = request.sender
    if budget < 260 or not q.peer.group or sender in ("", "bot") or sender in q.ignored:
        return ""
    author = Peer(q.peer.bot, sender, q.peer.group)
    highlights = highlight_ids(db, q, request)
    indexed = db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_signals'").fetchone()
    flags = ",s.addressed,s.topics,s.point,s.score" if indexed else ""
    link = (
        "LEFT JOIN memory_signals s ON s.n=h.n AND s.bot=h.bot AND s.room=h.room AND s.author=h.sender "
        if indexed
        else ""
    )
    rows = db.execute(
        f"SELECT h.n,h.stamp,substr(h.body,1,{MAX_BODY + 1}){flags} FROM qq_history h JOIN qq_history_meta m USING(n) "
        + link
        + "WHERE h.bot=? AND h.peer=? AND h.room=? AND h.sender=? AND h.n<? "
        "AND h.stamp>=? AND h.stamp<? AND m.hidden=0 AND m.kind IN ('ambient','message','import')",
        (author.bot, author.key, room(author), sender, q.before, request.start, request.end),
    )
    months = defaultdict(Month)
    dates = {}
    first = last = None
    for n, stamp, body, *info in rows:
        day = (stamp + 8 * 3600) // 86400
        if day not in dates:
            dates[day] = (_EPOCH + timedelta(days=day)).isoformat()[:7]
        months[dates[day]].add(
            n, day, body, n in highlights, Signal(*info) if info and info[0] is not None else None
        )
        first = day if first is None else min(first, day)
        last = day if last is None else max(last, day)
    if not months or (len(months) < 2 and not any(m.turns.get("变动") for m in months.values())):
        return ""
    start, end = (_EPOCH + timedelta(days=x) for x in (first, last))
    header = (
        f"[本群所指成员的时间线，{start} 至 {end} 北京时间。每月记录数含媒体、发言天数、含 @ 的发言数、多日提及话题。"
        "按发言日比较当时的自述和可见行为。计划不代表结果，短句可能另有所指，勿凭顺序合并事项。记录可能不全，不由频率推断情绪、健康或关系。]"
    )
    keys = sorted(months)
    changes = [key for key in keys if months[key].turns.get("变动")]
    reserve = min(135, budget // 4) if changes else 0
    if len(keys) >= 3 and budget >= 450:
        peak = max(keys, key=lambda k: len(months[k].days))
        header += f" 活跃天数最多的月份为{peak}，首尾月可能不完整。"
    size = min(len(keys), max(2, (budget - len(header) - reserve) // 49))
    if size < len(keys):
        sampled = [keys[i] for i in spread(len(keys))]
        # Leave space for both ends and the middle even if every recent month
        # has several changes. Give less active months with evidence a turn.
        priority = [
            *sampled[:3],
            *(changes[i] for i in spread(len(changes))),
            *(k for k in sampled if months[k].examples or months[k].highlights),
            *sampled,
        ]
        keys = sorted(list(dict.fromkeys(priority))[:size])
        header += "（抽样月份）"
    lines = [months[key].summary(key) for key in keys]
    left = budget - len(header) - sum(len(line) + 1 for line in lines)
    samples = defaultdict(dict)

    # Give each active month a chance before taking another example from a
    # busy one. Keep a whole statement or skip it, including any negation.
    candidates = [list(months[k].evidence()) for k in keys]
    seen = set()
    rejected = set()
    for turn in range(4):
        for pos, i in enumerate(spread(len(keys))):
            allowance = left
            if not turn:
                allowance = max(64, left // min(3, len(keys) - pos))
            for (day, n, text), tag in candidates[i]:
                if n in rejected or text in seen or (day, n) in samples[i]:
                    continue
                line = f" · {(_EPOCH + timedelta(days=day)).day}日#{n} {tag}{text}"
                if len(line) > min(left, allowance):
                    continue
                # Only inspect the small final sample, not every archived
                # message contributing to a month's activity counters.
                stamp = db.execute("SELECT stamp FROM qq_history WHERE n=?", (n,)).fetchone()[0]
                if attribution.check(
                    db,
                    author.bot,
                    room(author),
                    n,
                    sender,
                    stamp,
                    text,
                    q.before,
                    q.ignored,
                    thorough=True,
                ):
                    rejected.add(n)
                    continue
                samples[i][day, n] = line
                seen.add(text)
                left -= len(line)
                break
    for i, entries in samples.items():
        lines[i] += "".join(entries[k] for k in sorted(entries))
    return "\n".join([header, *lines])[:budget]
