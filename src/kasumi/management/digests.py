"""Local, source-addressable daily, weekly and monthly views of one conversation."""

import json
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta

from kasumi.core.budget import _midnight
from kasumi.core.conversation import Peer
from kasumi.management import attribution
from kasumi.management.archive import room
from kasumi.management.authorship import personal_text
from kasumi.management.evidence import PRIVATE_TIES, safe_text
from kasumi.management.recall_query import GRAINS, Plan, Query
from kasumi.management.temporal import calendar_day

_BOUNDS = {"day": 14, "week": 8, "month": 12}
_QUEUE = """INSERT INTO memory_digest_queue(bot,room,grain,period) VALUES(?,?,?,?)
    ON CONFLICT(bot,room,grain,period) DO UPDATE SET revision=revision+1"""


def install(db: sqlite3.Connection):
    first = not db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='memory_digest_queue'"
    ).fetchone()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS memory_digest_queue(
            bot TEXT,room TEXT,grain TEXT,period TEXT,revision INTEGER DEFAULT 1,
            PRIMARY KEY(bot,room,grain,period)
        );
        CREATE TABLE IF NOT EXISTS memory_digests(
            bot TEXT,room TEXT,grain TEXT,period TEXT,author TEXT,
            through_n INTEGER NOT NULL,data TEXT NOT NULL,
            PRIMARY KEY(bot,room,grain,period,author)
        );
        CREATE TRIGGER IF NOT EXISTS digest_invalidate AFTER INSERT ON memory_digest_queue BEGIN
          DELETE FROM memory_digests WHERE bot=new.bot AND room=new.room
            AND grain=new.grain AND period=new.period;
        END;
        CREATE TRIGGER IF NOT EXISTS digest_forget AFTER DELETE ON memory_signals BEGIN
          INSERT INTO memory_digest_queue(bot,room,grain,period) VALUES
            (old.bot,old.room,'day',old.day),
            (old.bot,old.room,'week',date(old.day,'weekday 0','-6 days')),
            (old.bot,old.room,'month',substr(old.day,1,7)||'-01')
          ON CONFLICT(bot,room,grain,period) DO UPDATE SET revision=revision+1;
        END;
    """)
    if first:
        with db:
            enqueue(db, db.execute("SELECT DISTINCT bot,room,day FROM memory_signals"))


def floor(day: date, grain: str) -> date:
    if grain == "week":
        return day - timedelta(days=day.weekday())
    if grain == "month":
        return day.replace(day=1)
    return day


def following(start: date, grain: str) -> date:
    if grain == "month":
        return (start + timedelta(days=32)).replace(day=1)
    return start + timedelta(days=7 if grain == "week" else 1)


def enqueue(db: sqlite3.Connection, dates):
    changed = {
        (bot, target, g, floor(date.fromisoformat(day), g).isoformat())
        for bot, target, day in dates
        for g in GRAINS
    }
    db.executemany(_QUEUE, sorted(changed))


@dataclass
class Summary:
    count: int = 0
    days: set[str] = field(default_factory=set)
    people: set[str] = field(default_factory=set)
    topics: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    # Preserve IDs and ranks, not source text. Keep plan and outcome separately.
    samples: dict[str, tuple] = field(default_factory=dict)
    last: int = 0

    def add(self, n, uid, day, topics, point, score):
        self.count += 1
        self.days.add(day)
        self.people.add(uid)
        self.last = max(self.last, n)
        for topic in filter(None, topics.split(",")):
            self.topics[topic].add(day)
        if not point and score < 8:
            return
        key = point or "表述"
        rank = (day, n) if point else (score, day, n)
        if rank > self.samples.get(key, ()):
            self.samples[key] = rank

    def dump(self):
        return json.dumps(
            [
                self.count,
                sorted(self.days),
                {k: sorted(v) for k, v in self.topics.items()},
                self.samples,
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )

    def merge(self, uid, body):
        count, days, topics, marks = json.loads(body)
        self.people.add(uid)
        self.count += count
        self.days.update(days)
        for key, seen in topics.items():
            self.topics[key].update(seen)
        for key, rank in marks.items():
            if tuple(rank) > self.samples.get(key, ()):
                self.samples[key] = tuple(rank)

    def label(self, start, grain, personal):
        prefix = start[:7] if grain == "month" else start + (" 起一周" if grain == "week" else "")
        scope = "" if personal else f" · {len(self.people)} 人"
        topics = sorted(
            ((-len(v), k) for k, v in self.topics.items() if len(v) >= (1 if grain == "day" else 2))
        )
        tag = "、".join(f"{k}（{-days}天）" for days, k in topics[:3])
        return f"{prefix} · {self.count} 条/{len(self.days)} 天{scope}" + (
            " · " + tag if tag else ""
        )


def rebuild(db: sqlite3.Connection, bot: str, target: str, limit: int = 12) -> int:
    todo = db.execute(
        """SELECT grain,period,revision FROM memory_digest_queue
                       WHERE bot=? AND room=? ORDER BY grain,period DESC LIMIT ?""",
        (bot, target, limit),
    ).fetchall()
    for grain, period, revision in todo:
        end = following(date.fromisoformat(period), grain).isoformat()
        data = defaultdict(Summary)
        rows = db.execute(
            """SELECT n,author,day,topics,point,score FROM memory_signals
                   WHERE bot=? AND room=? AND day>=? AND day<?""",
            (bot, target, period, end),
        ).fetchall()
        for row in rows:
            data[row[1]].add(*row)
        with db:
            key = (bot, target, grain, period)
            if not db.execute(
                """DELETE FROM memory_digest_queue
                WHERE bot=? AND room=? AND grain=? AND period=? AND revision=?""",
                (*key, revision),
            ).rowcount:
                continue
            db.executemany(
                "INSERT INTO memory_digests VALUES(?,?,?,?,?,?,?)",
                ((*key, uid, doc.last, doc.dump()) for uid, doc in data.items()),
            )
    return len(todo)


def _sample(db, q, request, n):
    row = db.execute(
        """SELECT h.sender,h.peer,substr(h.body,1,160),h.stamp FROM qq_history h
        JOIN qq_history_meta m USING(n) JOIN memory_signals a USING(n)
        WHERE h.bot=? AND h.room=? AND h.n=? AND h.n<? AND h.stamp>=? AND h.stamp<?
        AND a.bot=h.bot AND a.room=h.room AND a.author=h.sender AND m.hidden=0
        AND m.kind IN ('ambient','message','import')""",
        (q.peer.bot, room(q.peer), n, q.before, request.start, request.end),
    ).fetchone()
    if not row:
        return ""
    uid, key, raw, stamp = row
    if (
        uid in q.ignored
        or (request.sender and uid != request.sender)
        or (
            key != Peer(q.peer.bot, uid, q.peer.group).key
            or not q.peer.group
            and uid != q.peer.user
        )
    ):
        return ""
    text = safe_text(personal_text(raw))
    if not text or len(text) > 110 or PRIVATE_TIES.search(text):
        return ""
    if request.sender and attribution.check(
        db, q.peer.bot, room(q.peer), n, uid, stamp, raw, q.before, q.ignored, thorough=True
    ):
        return ""
    return f"{calendar_day(stamp)} #{n} {text}"


def render(db: sqlite3.Connection, q: Query, request: Plan, grain: str) -> str:
    """Claim only completed buckets. Recalculate a partial date or earlier turn locally."""
    if request.sender == "bot" or request.sender in q.ignored or q.budget < 90:
        return ""
    if q.manual and request.phrase:
        raise ValueError("回顾支持发言者和日期条件，关键词请用 recall")
    args = [q.peer.bot, room(q.peer), grain]
    where = "bot=? AND room=? AND grain=?"
    if request.sender:
        where += " AND author=?"
        args.append(request.sender)
    if q.ignored:
        where += " AND author NOT IN (" + ",".join("?" for _ in q.ignored) + ")"
        args.extend(q.ignored)
    if request.start:
        where += " AND period>=?"
        args.append(floor(calendar_day(request.start), grain).isoformat())
    if request.end < 2**62:
        where += " AND period<=?"
        args.append(floor(calendar_day(request.end - 1), grain).isoformat())
    if not q.manual and re.search(r"本月|这个?月|这星期|本周|这周|今天", q.text):
        anchor = db.execute(
            "SELECT stamp FROM qq_history WHERE n=? AND bot=? AND room=?",
            (q.before, q.peer.bot, room(q.peer)),
        ).fetchone()
        if anchor:
            where += " AND period=?"
            args.append(floor(calendar_day(anchor[0]), grain).isoformat())
    limit = _BOUNDS[grain] if q.manual else 1
    periods = [
        start
        for (start,) in db.execute(
            "SELECT DISTINCT period FROM memory_digests WHERE "
            + where
            + " ORDER BY period DESC LIMIT ?",
            (*args, limit),
        )
    ]
    header = (
        "[本聊天已整理的"
        + GRAINS[grain]
        + "回顾 · 北京时间，有记录的日期，话题只表示提及。摘录可能来自不同人，不合并推断。]"
    )
    remaining = q.budget - len(header)
    lines = []
    for period in periods:
        summary = Summary()
        start = date.fromisoformat(period)
        end = following(start, grain)
        bounds = request.start <= _midnight(start) and request.end >= _midnight(end)
        for uid, last, data in db.execute(
            "SELECT author,through_n,data FROM memory_digests WHERE " + where + " AND period=?",
            (*args, period),
        ):
            if last < q.before and bounds:
                summary.merge(uid, data)
            else:
                for row in db.execute(
                    """SELECT a.n,a.author,a.day,a.topics,a.point,a.score
                       FROM memory_signals a JOIN qq_history h USING(n)
                       WHERE a.bot=? AND a.room=? AND a.author=? AND a.day>=? AND a.day<?
                       AND a.n<? AND h.stamp>=? AND h.stamp<?""",
                    (
                        q.peer.bot,
                        room(q.peer),
                        uid,
                        period,
                        end.isoformat(),
                        q.before,
                        request.start,
                        request.end,
                    ),
                ):
                    summary.add(*row)
        if not summary.count:
            continue
        line = summary.label(period, grain, bool(request.sender) or not q.peer.group)
        if len(line) + 1 > remaining:
            break
        allowance = min(remaining, max(160, remaining // (len(periods) - len(lines))))
        samples = []
        for kind in ("变动", "计划或进展", "表述"):
            if rank := summary.samples.get(kind):
                text = _sample(db, q, request, rank[-1])
                if (
                    text
                    and len(text) + len(line) + sum(len(t) + 3 for t in samples) + 4 <= allowance
                ):
                    samples.append(text)
        if samples:
            line += " · " + " · ".join(sorted(samples))
        lines.append(line)
        remaining -= len(line) + 1
    return "\n".join([header, *reversed(lines)]) if lines else ""
