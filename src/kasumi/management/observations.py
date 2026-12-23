"""Time-versioned, evidence-bound observations for one authorized QQ room."""

import asyncio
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
from kasumi.management.evidence import SENSITIVE, SOCIAL, by_id, participants, visible_sources
from kasumi.management.recall_query import Plan, Query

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
    "interest",
    "phrase",
    "interaction",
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
    "interest": "多日兴趣线索，推测",
    "phrase": "本群惯用语",
    "interaction": "群内互动，仅据公开对话",
}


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
    sources: tuple[int, ...]
    replaced: bool
    other: str
    other_label: str

    def render(self, peer: Peer, today: str) -> str:
        def display(user, label):
            return (
                "当前发言者"
                if user == peer.user
                else plain(label, 20)
                if label and label != user
                else "群友"
            )

        who = display(self.author, self.label) if self.author else ""
        if self.other:
            other = display(self.other, self.other_label)
            who = who + " 与 " + other if who != other else "两位同名群友"
        if who:
            who += " · "
        elif peer.group:
            who = "群内事项，未归个人 · "
        flag = STATE[self.state]
        if self.replaced:
            flag += "，已取代"
        if self.until:
            flag += "，已过期" if self.until < today else "，有效至" + self.until
        when = time.strftime("%Y-%m-%d", time.localtime(self.stamp))
        support = " ".join(f"#{n}" for n in self.sources)
        return f"{when} {who}{self.topic}〔{flag}〕{self.detail}（据 {support}）"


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
    def __init__(self, cfg: Settings, archive: Archive | sqlite3.Connection):
        from kasumi.management.materials import install

        self.wake = asyncio.Event()
        self.cfg = cfg
        self.archive = None if isinstance(archive, sqlite3.Connection) else archive
        self.db = archive if isinstance(archive, sqlite3.Connection) else archive.db
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS memory_versions(
                id INTEGER PRIMARY KEY AUTOINCREMENT, bot TEXT NOT NULL,room TEXT NOT NULL,
                series INTEGER NOT NULL, topic TEXT NOT NULL,state TEXT NOT NULL,detail TEXT NOT NULL,
                author TEXT NOT NULL, stamp INTEGER NOT NULL,until_day TEXT NOT NULL,
                through_n INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS memory_room ON memory_versions(bot,room,through_n);
            CREATE INDEX IF NOT EXISTS memory_series ON memory_versions(series,id);
            CREATE TABLE IF NOT EXISTS memory_traits(
                note INTEGER PRIMARY KEY REFERENCES memory_versions(id) ON DELETE CASCADE,
                kind TEXT NOT NULL, partner TEXT NOT NULL DEFAULT ''
            );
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
            CREATE TABLE IF NOT EXISTS memory_extra(
                charge INTEGER PRIMARY KEY REFERENCES memory_spend(id) ON DELETE CASCADE,
                bot TEXT NOT NULL, purpose TEXT NOT NULL, batch TEXT NOT NULL,
                UNIQUE(bot,purpose,batch)
            );
        """)
        install(self.db)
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
        self,
        peer: Peer,
        item: Observation,
        *,
        sources: set[int],
        offered: set[int],
        through: int,
        supplement: bool = False,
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
        records = by_id(self.db, self.cfg, scope[1], refs)
        if records.keys() != refs:
            raise ValueError("证据已不可用")
        stamp = max(x.stamp for x in records.values())
        author, other = participants(
            item.state, item.topic, item.detail, item.subject, records, bool(peer.group)
        )
        if supplement:
            if item.state not in SOCIAL or item.revises:
                raise ValueError("补提取只新增缺失的长期信息")
            if self.db.execute(
                """SELECT 1 FROM memory_versions v LEFT JOIN memory_traits t ON t.note=v.id
                 WHERE v.bot=? AND v.room=? AND v.author=? AND coalesce(t.partner,'')=?
                 AND coalesce(t.kind,v.state) IN ('preference','pattern','interest','interaction','phrase')
                 AND (lower(v.topic)=lower(?) OR EXISTS(
                   SELECT 1 FROM memory_support s WHERE s.note=v.id AND s.n IN ("""
                + ",".join("?" for _ in refs)
                + "))) LIMIT 1",
                (*scope, author, other, item.topic, *refs),
            ).fetchone():
                raise ValueError("此主题或依据已有记录")
        series = 0
        if item.revises:
            old = self.db.execute(
                """SELECT series,stamp,coalesce(t.kind,v.state),v.topic,v.detail FROM memory_versions v
                LEFT JOIN memory_traits t ON t.note=v.id WHERE bot=? AND room=? AND id=?
                AND author=? AND coalesce(t.partner,'')=? AND through_n<? AND NOT EXISTS(
                  SELECT 1 FROM memory_versions s WHERE s.series=v.series AND s.id>v.id
                )""",
                (*scope, item.revises, author, other, through),
            ).fetchone()
            if not old or stamp < old[1]:
                raise ValueError("无法关联此版")
            if item.state in SOCIAL or old[2] in SOCIAL:
                if item.state != old[2] and not {item.state, old[2]} <= {
                    "interest",
                    "preference",
                    "pattern",
                }:
                    raise ValueError("无法跨类别改写")
                if item.state == "phrase" and item.topic != old[3]:
                    raise ValueError("不同说法不能互相覆盖")
                if (item.state, item.topic, item.detail) == old[2:]:
                    raise ValueError("重复记忆")
            series = old[0]
        # A rolling downgrade still understands the underlying 'pattern' state.
        typed = item.state in ("interest", "phrase", "interaction")
        new = self.db.execute(
            """INSERT INTO memory_versions(bot,room,series,topic,state,detail,author,stamp,until_day,through_n)
            VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (
                *scope,
                series,
                item.topic,
                "pattern" if typed else item.state,
                item.detail,
                author,
                stamp,
                item.until,
                through,
            ),
        ).lastrowid
        if not series:
            self.db.execute("UPDATE memory_versions SET series=id WHERE id=?", (new,))
        if typed:
            self.db.execute("INSERT INTO memory_traits VALUES(?,?,?)", (new, item.state, other))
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
    prefer: tuple[str, ...] = (),
    interactions_only: bool = False,
    personal: bool = False,
) -> list[Version]:
    """Read as of the first message of this turn, even for delayed tool calls."""
    filters = ["v.bot=?", "v.room=?", "v.through_n<?"]
    args: list = [peer.bot, room(peer), before]
    if interactions_only:
        filters.append("t.kind='interaction'")
        if actors and len(actors) == 2:
            # Both sides are stored in sorted order. Filter before LIMIT so
            # busy partners' other collaborations cannot hide this pair.
            filters.append("v.author=? AND t.partner=?")
            args.extend(sorted(actors))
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
            filters.append("(v.author=? OR t.partner=?)")
            args.extend([request.sender, request.sender])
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
        mark = ",".join("?" for _ in actors)
        shared = "" if personal else "v.author='' OR "
        filters.append(f"({shared}v.author IN ({mark}) OR t.partner IN ({mark}))")
        args.extend(sorted(actors) * 2)
    args.extend(links)
    if prefer:
        order += "(coalesce(t.kind,v.state) IN (" + ",".join("?" for _ in prefer) + ")) DESC,"
        args.extend(prefer)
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
        """SELECT v.id,v.series,v.topic,coalesce(t.kind,v.state),v.detail,v.author,v.stamp,v.until_day,
        (SELECT h.label FROM memory_support s JOIN qq_history h ON s.n=h.n
         WHERE s.note=v.id AND h.sender=v.author ORDER BY h.n DESC LIMIT 1),
        (SELECT group_concat(s.n) FROM memory_support s WHERE s.note=v.id),"""
        + changes
        + """,coalesce(t.partner,''), (SELECT h.label FROM memory_support s JOIN qq_history h
               ON s.n=h.n WHERE s.note=v.id AND h.sender=t.partner ORDER BY h.n DESC LIMIT 1)
               FROM memory_versions v LEFT JOIN memory_traits t ON t.note=v.id WHERE """
        + " AND ".join(filters)
        + " ORDER BY "
        + order
        + "v.through_n DESC,v.id DESC LIMIT ?",
        (before, *args, limit),
    )
    # Revalidate even pre-upgrade notes. A summary's author column alone cannot
    # establish ownership, and an interaction must still have two real parties.
    notes = [
        Version(*row[:9], tuple(map(int, row[9].split(","))), *row[10:]) for row in rows if row[9]
    ]
    ids = {n for v in notes for n in v.sources}
    original = visible_sources(db, peer.bot, room(peer), ids, before, ignored)
    accepted = []
    for v in notes:
        if not original.keys() >= set(v.sources):
            continue
        sources = {n: original[n] for n in v.sources}
        subject = v.sources[0] if v.author and v.state != "interaction" else 0
        try:
            parties = participants(v.state, v.topic, v.detail, subject, sources, bool(peer.group))
        except ValueError:
            continue
        if parties == (v.author, v.other):
            accepted.append(v)
    return accepted


def focus_kinds(text: str) -> tuple[str, ...]:
    kinds = []
    if re.search(r"偏好|口味|喜欢|爱好|习惯|兴趣|擅长|经常|平时|画像|印象|怎么称呼|讨厌", text):
        kinds.extend(("preference", "interest", "pattern"))
    if re.search(r"梗|黑话|惯用|常说|常用|口头禅|群语|暗号|流行语", text):
        kinds.append("phrase")
    if re.search(r"互动|搭档|合作|协作|关系|一起|跟谁|和谁|帮过|谁和谁|谁跟谁", text):
        kinds.append("interaction")
    return tuple(kinds)


def render(
    db: sqlite3.Connection, q: Query, *, request: Plan | None = None, focus: Plan | None = None
) -> str:
    """Carry a short working state without requiring a search word."""
    size = q.budget if request else q.state_chars
    if not size:
        return ""
    now = int(time.time())
    today = date.fromtimestamp(now).isoformat()
    keys = ()
    actors = None
    prefer = focus_kinds(q.text) if not request else ()
    pair = set()
    group_pairs = False
    if not request:
        if len(q.mentioned) > 1:
            if (
                "interaction" not in prefer
                or len(set(q.mentioned)) != 2
                or q.ignored.intersection(q.mentioned)
            ):
                return ""
            pair = set(q.mentioned)
        keys = focus.keys if focus else ()
        if (
            "interaction" in prefer
            and focus
            and focus.sender
            and focus.sender != q.peer.user
            and re.search(r"我\s*(?:和|与|跟|俩)|(?:和|跟|与)\s*我", q.text)
        ):
            pair = {q.peer.user, focus.sender}
        actors = pair or ({focus.sender} if focus and focus.sender else {q.peer.user, *q.mentioned})
        if (
            q.peer.group
            and "interaction" in prefer
            and not (q.mentioned or q.reference or (focus and focus.sender))
            and "我" not in q.text
            and re.search(r"谁跟谁|谁和谁|本群|群[里内]|群友|大家|哪两位", q.text)
        ):
            group_pairs = True
            actors = None
    choices = []
    for v in versions(
        db,
        q.peer,
        q.before,
        q.ignored,
        request=request,
        cues=keys,
        actors=actors,
        prefer=prefer,
        interactions_only=group_pairs or bool(pair),
        personal=bool(focus and focus.personal),
    ):
        if request:
            choices.append((v.id, v))
            continue
        age = (now - v.stamp) // 86400
        score = sum(len(k) for k in keys if k in (v.topic + " " + v.detail).casefold())
        if pair and {v.author, v.other} != pair:
            continue
        if (
            v.state in ("phrase", "interaction", "interest", "pattern")
            and not score
            and v.state not in prefer
        ):
            continue
        if not score and v.until and v.until < today:
            continue
        # Old anecdotes require a cue. Keep ongoing items and self preferences
        # in view even when people continue with '那怎么办' or change vocabulary.
        if not score and not v.until and v.state not in prefer:
            if v.state == "event" and not v.author:
                continue
            ttl = {"event": 1, "cancelled": 7, "resolved": 7, "pattern": 30, "preference": 365}.get(
                v.state, 30
            )
            if age > ttl:
                continue
        weight = (
            v.state in prefer,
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
    subject = request.sender if request else focus.sender if focus else ""
    if (
        q.profile_owners
        and subject
        and not pair
        and subject not in q.ignored
        and (
            request or re.search(r"画像|印象|转述|言论|语录|用语|风格|口头禅|兴趣|偏好|梗", q.text)
        )
    ):
        for n, owner, summary, source in db.execute(
            """SELECT p.n,p.owner,p.summary,o.sender FROM profile_materials p JOIN qq_history h USING(n)
               LEFT JOIN qq_history o ON o.n=p.original
               WHERE p.bot=? AND p.room=? AND p.target=? AND p.status='done' AND p.n<?
               AND h.stamp>=? AND h.stamp<? ORDER BY p.n DESC LIMIT 8""",
            (
                q.peer.bot,
                room(q.peer),
                subject,
                q.before,
                request.start if request else 0,
                request.end if request else 2**62,
            ),
        ):
            if (
                source in q.ignored
                or owner not in q.profile_owners
                or (
                    request
                    and request.phrase
                    and request.phrase.casefold() not in summary.casefold()
                )
            ):
                continue
            line = f"所指群友〔本群补充 · 他人转述待核实，不能作为本人自述〕{summary}（据 #{n}）"
            if len(line) + 1 <= left:
                lines.append(line)
                left -= len(line) + 1
            if len(lines) >= 2:
                break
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
