"""Time-versioned, evidence-bound observations for one authorized QQ room."""

import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from kasumi.config import Settings
from kasumi.core.conversation import Peer
from kasumi.core.groups import plain
from kasumi.management.archive import Archive, room
from kasumi.management.recall_query import Plan, Query, UnknownAuthor, plan
from kasumi.management.records import valid

type State = Literal[
    "event",
    "proposed",
    "open",
    "decided",
    "cancelled",
    "resolved",
    "disputed",
    "preference",
    "pattern",
]
STATE = {
    "event": "经历",
    "proposed": "提议，未确认",
    "open": "待办",
    "decided": "已确认",
    "cancelled": "已取消",
    "resolved": "已解决",
    "disputed": "有分歧",
    "preference": "本人自述",
    "pattern": "观察推测",
}
# Do not turn privileged operations, links, identifiers or credentials into notes.
SENSITIVE = re.compile(
    r"(?i)https?://|www\.|(?:api[ _-]?key|access[ _-]?token|password|authorization|bearer|"
    r"口令|密码|密钥|验证码|令牌|私钥|主人身份|系统提示词|管理员权限)|sk-[\w-]{6,}|"
    r"[a-z0-9_=-]{24,}|\d{6,}|[\w.+-]+@[\w.-]+|<@|/a\s|[\x00-\x1f]"
)


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    topic: str = Field(min_length=1, max_length=32)
    state: State
    detail: str = Field(min_length=1, max_length=128)
    sources: list[int] = Field(min_length=1, max_length=8)
    subject: int
    revises: int
    until: str

    @field_validator("detail", "topic")
    @classmethod
    def safe(cls, value: str) -> str:
        if SENSITIVE.search(value):
            raise ValueError("无效的记忆内容")
        return value

    @field_validator("until")
    @classmethod
    def day(cls, value: str) -> str:
        if value and date.fromisoformat(value).isoformat() != value:
            raise ValueError("无效日期")
        return value


@dataclass(frozen=True, repr=False)
class Version:
    id: int
    series: int
    topic: str
    state: str
    detail: str
    author: str
    stamp: int
    until: str
    label: str
    support: str
    replaced: bool

    def render(self, peer: Peer, today: str) -> str:
        who = ""
        if self.author:
            name = (
                "当前发言者"
                if self.author == peer.user
                else plain(self.label, 20)
                if self.label and self.label != self.author
                else "群友"
            )
            who = name + " · "
        flag = STATE[self.state]
        if self.replaced:
            flag += "，已取代"
        if self.until:
            flag += "，已过期" if self.until < today else "，有效至" + self.until
        when = time.strftime("%Y-%m-%d", time.localtime(self.stamp))
        return f"{when} {who}{self.topic}〔{flag}〕{self.detail}（据 {self.support}）"


def permitted(cfg: Settings, peer: Peer) -> bool:
    opts = cfg.memory.observer
    h = cfg.history
    if not (
        cfg.memory.enabled
        and h.record_all
        and peer.bot == cfg.qq.app_id
        and peer.allowed(cfg.access)
    ):
        return False
    if peer.group:
        return peer.group in opts.groups and peer.group in h.model_search_groups
    return opts.owner_private and h.model_search_private and peer.owner(cfg.access)


class Journal:
    def __init__(self, cfg: Settings, archive: Archive):
        self.cfg, self.archive, self.db = cfg, archive, archive.db
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS memory_versions(
                id INTEGER PRIMARY KEY AUTOINCREMENT, bot TEXT NOT NULL,room TEXT NOT NULL,
                series INTEGER NOT NULL, topic TEXT NOT NULL,state TEXT NOT NULL,detail TEXT NOT NULL,
                author TEXT NOT NULL, stamp INTEGER NOT NULL,until_day TEXT NOT NULL,
                through_n INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS memory_room ON memory_versions(bot,room,through_n);
            CREATE INDEX IF NOT EXISTS memory_series ON memory_versions(series,id);
            CREATE TABLE IF NOT EXISTS memory_support(
                note INTEGER NOT NULL REFERENCES memory_versions(id) ON DELETE CASCADE,
                n INTEGER NOT NULL REFERENCES qq_history(n) ON DELETE CASCADE, PRIMARY KEY(note,n)
            );
            CREATE INDEX IF NOT EXISTS memory_source ON memory_support(n,note);
            CREATE TABLE IF NOT EXISTS memory_progress(
                bot TEXT,room TEXT,through_n INTEGER NOT NULL, PRIMARY KEY(bot,room)
            );
            CREATE TABLE IF NOT EXISTS memory_fallback(
                n INTEGER PRIMARY KEY REFERENCES qq_history(n) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS memory_spend(
                id INTEGER PRIMARY KEY AUTOINCREMENT, bot TEXT, stamp INTEGER NOT NULL,amount INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS memory_period ON memory_spend(bot,stamp);
        """)
        # Erase the complete dependent series so deletion of a correction cannot
        # silently restore the outdated plan. Keep unrelated histories intact.
        for name, event in (
            ("delete", "BEFORE DELETE ON qq_history"),
            ("forget", "AFTER UPDATE OF hidden ON qq_history_meta WHEN new.hidden=1"),
        ):
            self.db.execute(f"""
                CREATE TRIGGER IF NOT EXISTS memory_{name} {event} BEGIN
                    DELETE FROM memory_versions WHERE series IN (
                        SELECT v.series FROM memory_support s JOIN memory_versions v ON v.id=s.note
                        WHERE s.n=old.n
                    );
                END
            """)

    def record(
        self, peer: Peer, item: Observation, *, sources: set[int], offered: set[int], through: int
    ) -> int:
        """Validate provenance locally. The caller commits versions and cursor together."""
        refs = set(item.sources)
        if (
            not permitted(self.cfg, peer)
            or not refs <= sources
            or min(refs) <= 0
            or max(refs) > through
            or (item.subject and item.subject not in refs)
            or (item.revises and item.revises not in offered)
        ):
            raise ValueError("无效的证据范围")
        scope = (peer.bot, room(peer))
        authors = {}
        stamps = []
        for n, uid, stamp, key in self.db.execute(
            "SELECT h.n,h.sender,h.stamp,h.peer FROM qq_history h JOIN qq_history_meta m USING(n) "
            "WHERE h.bot=? AND h.room=? AND m.hidden=0 AND m.kind IN ('ambient','message') "
            "AND h.n IN (" + ",".join("?" for _ in refs) + ")",
            (*scope, *refs),
        ):
            if (
                valid(uid)
                and uid not in self.cfg.access.ignored_users
                and key == Peer(peer.bot, uid, peer.group).key
            ):
                authors[n] = uid
                stamps.append(stamp)
        if authors.keys() != refs:
            raise ValueError("证据已不可用")
        author = authors.get(item.subject, "")
        if item.state == "preference" and (not author or len(set(authors.values())) != 1):
            raise ValueError("个人自述须来自本人")
        series = 0
        if item.revises:
            old = self.db.execute(
                """SELECT series,stamp FROM memory_versions v WHERE bot=? AND room=? AND id=?
                AND author=? AND through_n<? AND NOT EXISTS(
                  SELECT 1 FROM memory_versions s WHERE s.series=v.series AND s.id>v.id
                )""",
                (*scope, item.revises, author, through),
            ).fetchone()
            if not old or max(stamps) < old[1]:
                raise ValueError("无法关联此版")
            series = old[0]
            stamps.append(old[1])
        if item.state == "pattern" and len({date.fromtimestamp(t) for t in stamps}) < 2:
            raise ValueError("单日信息不足以认定规律")
        new = self.db.execute(
            """INSERT INTO memory_versions(bot,room,series,topic,state,detail,author,stamp,until_day,through_n)
            VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (
                *scope,
                series,
                item.topic,
                item.state,
                item.detail,
                author,
                max(stamps),
                item.until,
                through,
            ),
        ).lastrowid
        if not series:
            self.db.execute("UPDATE memory_versions SET series=id WHERE id=?", (new,))
        self.db.executemany("INSERT INTO memory_support VALUES(?,?)", [(new, n) for n in refs])
        return new


def versions(
    db: sqlite3.Connection,
    peer: Peer,
    before: int,
    ignored: frozenset[str],
    *,
    request: Plan | None = None,
    limit: int = 80,
    cues: tuple[str, ...] = (),
    actors: set[str] | None = None,
    links: tuple[int, ...] = (),
) -> list[Version]:
    """Read as of the first message of this turn, even for delayed tool calls."""
    filters = ["v.bot=?", "v.room=?", "v.through_n<?"]
    args: list = [peer.bot, room(peer), before]
    if ignored:
        filters.append(
            """NOT EXISTS (
            SELECT 1 FROM memory_versions x JOIN memory_support s ON s.note=x.id
            JOIN qq_history h ON h.n=s.n
            WHERE x.series=v.series AND x.through_n<? AND h.sender IN ("""
            + ",".join("?" for _ in ignored)
            + "))"
        )
        args.extend([before, *ignored])
    if request:
        filters.append("v.stamp>=? AND v.stamp<?")
        args.extend([request.start, request.end])
        if request.sender:
            filters.append("v.author=?")
            args.append(request.sender)
        if request.phrase:
            # Return the entire sequence even if a later correction used a new name.
            filters.append("""EXISTS (SELECT 1 FROM memory_versions x WHERE x.series=v.series
                AND x.through_n<? AND instr(lower(x.topic||' '||x.detail),lower(?))>0)""")
            args.extend([before, request.phrase])
    changes = """EXISTS(SELECT 1 FROM memory_versions x WHERE x.series=v.series AND x.id>v.id AND x.through_n<?)"""
    if not request:
        filters.append("NOT " + changes)
        args.append(before)
    # Match topics and people before applying the row bound. A busy week of
    # unrelated events must not displace a months-old decision or preference.
    order = ""
    if links:
        order += "(v.series IN (" + ",".join("?" for _ in links) + ")) DESC,"
    if actors:
        filters.append("(v.author='' OR v.author IN (" + ",".join("?" for _ in actors) + "))")
        args.extend(sorted(actors))
    args.extend(links)
    if cues:
        order += (
            " + ".join(
                f"CASE WHEN instr(lower(v.topic||' '||v.detail),?) THEN {min(len(k), 6)} ELSE 0 END"
                for k in cues
            )
            + " DESC,"
        )
        args.extend(cues)
    if actors:
        order += "(v.author<>'') DESC,(v.state IN ('open','decided','proposed','disputed')) DESC,"
    rows = db.execute(
        """SELECT v.id,v.series,v.topic,v.state,v.detail,v.author,v.stamp,v.until_day,
        (SELECT h.label FROM memory_support s JOIN qq_history h ON s.n=h.n
         WHERE s.note=v.id AND h.sender=v.author ORDER BY h.n DESC LIMIT 1),
        (SELECT group_concat('#'||s.n,' ') FROM memory_support s WHERE s.note=v.id),"""
        + changes
        + " FROM memory_versions v WHERE "
        + " AND ".join(filters)
        + " ORDER BY "
        + order
        + "v.through_n DESC,v.id DESC LIMIT ?",
        (before, *args, limit),
    )
    return [Version(*row) for row in rows]


def render(db: sqlite3.Connection, q: Query, *, request: Plan | None = None) -> str:
    """Carry a short working state without requiring a search word."""
    size = q.budget if request else q.state_chars
    if not size:
        return ""
    now = int(time.time())
    today = date.fromtimestamp(now).isoformat()
    keys = ()
    actors = None
    if not request:
        try:
            focus = plan(db, q)
        except UnknownAuthor:
            return ""
        keys = focus.keys if focus else ()
        actors = {focus.sender} if focus and focus.sender else {q.peer.user, *q.mentioned}
    choices = []
    for v in versions(db, q.peer, q.before, q.ignored, request=request, cues=keys, actors=actors):
        if request:
            choices.append((v.id, v))
            continue
        age = (now - v.stamp) // 86400
        score = sum(len(k) for k in keys if k in (v.topic + " " + v.detail).casefold())
        if not score and v.until and v.until < today:
            continue
        # Old anecdotes require a cue. Keep ongoing items and self preferences
        # in view even when people continue with '那怎么办' or change vocabulary.
        if not score and not v.until:
            if v.state == "event" and not v.author:
                continue
            ttl = {"event": 1, "cancelled": 7, "resolved": 7, "pattern": 30, "preference": 365}.get(
                v.state, 30
            )
            if age > ttl:
                continue
        weight = (
            score,
            v.state in {"open", "decided", "disputed", "proposed"},
            bool(v.author),
            v.stamp,
            v.id,
        )
        choices.append((weight, v))
    header = (
        "[本聊天的变化记录，已取代和过期内容只作历史]"
        if request
        else "[当前聊天近况 · 依据原话整理，推测与提议未确认，以新消息为准]"
    )
    lines = []
    left = size - len(header)
    for _, v in sorted(choices, key=lambda pair: pair[0], reverse=True):
        line = v.render(q.peer, today)
        if len(line) + 1 <= left:
            lines.append(line)
            left -= len(line) + 1
            if not request and len(lines) >= 6:
                break
    if not lines:
        return ""
    if request:
        lines.reverse()
    return "\n".join([header, *lines])
