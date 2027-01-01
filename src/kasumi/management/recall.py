"""Retrieve a small, time-diverse set of evidence from one authorized QQ conversation."""

import asyncio
import logging
import re
import sqlite3
import time
import unicodedata
from array import array
from collections import OrderedDict, defaultdict
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path

from kasumi.config import Settings
from kasumi.core.commands import parse
from kasumi.core.conversation import Message, Peer
from kasumi.core.groups import plain
from kasumi.management import (
    attribution,
    community,
    digests,
    linked_memory,
    observations,
    periods,
    semantic,
)
from kasumi.management.archive import Archive, room
from kasumi.management.authorship import personal_text
from kasumi.management.history_query import positive
from kasumi.management.recall_query import (
    MENTION,
    Plan,
    Query,
    UnknownAuthor,
    fallback_subject,
    following,
    grain_for,
    overview,
    plan,
    wants_periods,
)
from kasumi.management.records import valid

log = logging.getLogger(__name__)
_MAX_ROWS = 14


@dataclass(frozen=True, repr=False)
class Hit:
    n: int
    stamp: int
    label: str
    text: str
    matches: int
    quality: int
    parent: int = 0
    nearby: bool = False
    related: int = 0

    @property
    def rank(self):
        return self.matches, self.quality, self.stamp, self.n

    def render(self):
        relation = f" 回复 #{self.parent}" if self.parent else ""
        if self.nearby:
            relation = " 同时段，关联未确认"
        if self.related < 0:
            relation = " 旧说法，已有后续更正"
        elif self.related:
            relation = " 近义线索，按原话核对"
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(self.stamp))
        return f"#{self.n} {stamp} {self.label}{relation} · {self.text}"


@dataclass(frozen=True, repr=False)
class Result:
    text: str = ""
    count: int = 0
    days: int = 0
    span: int = 0
    # None = ordinary conversation, "" = unresolved person, otherwise the
    # verified author. This never goes in prompt text or tool arguments.
    subject: str | None = None
    longitudinal: bool = False
    shared: linked_memory.Shared | None = None


def _spread[T](items: Sequence[T], count: int) -> list[T]:
    if len(items) <= count:
        return list(items)
    if count == 1:
        return items[:1]
    return [items[round(i * (len(items) - 1) / (count - 1))] for i in range(count)]


def _rank_day(rows: list[Hit], slots: int) -> list[Hit]:
    ranked = sorted(rows, key=lambda hit: hit.rank, reverse=True)
    if len(rows) <= slots or slots <= 2:
        return ranked
    # On a single busy day a relevance tie would otherwise give all the slots
    # to the last few lines. Reserve half for different stages of the discussion.
    timeline = sorted(rows, key=lambda hit: (hit.stamp, hit.n))
    anchors = _spread(timeline, (slots + 1) // 2)
    return list(dict.fromkeys((ranked[0], *anchors, *ranked)))


def _select(
    days: dict[str, list[Hit]],
    limit: int,
    budget: int,
    *,
    group: bool,
    source: str,
    replies: list[Hit],
    related: Sequence[Hit] = (),
) -> Result:
    """Reserve the strongest match, then alternate dates before taking more from one day."""
    if not days and not related:
        return Result()
    dates = _spread(sorted(days), min(8, limit))
    per_day = (limit + len(dates) - 1) // len(dates) if dates else 0
    ranked = {date: _rank_day(days[date], per_day) for date in dates}
    best = max(
        (hit for rows in days.values() for hit in rows), key=lambda hit: hit.rank, default=None
    )
    selected = []
    seen = set()
    title = "[本群历史片段" if group else "[当前私聊历史片段"
    if source == "from=me":
        title += " · 当前发言者"
    elif source == "from=quoted":
        title += " · 引用原作者"
    elif source in ("from=mentioned", "alias", "bound") or source.startswith("name="):
        title += " · 所指群友的发言，名片可能有变化"
    remaining = budget - len(title) - 54

    def add(hit: Hit):
        nonlocal remaining
        key = re.sub(r"[\W_]+", "", hit.text.casefold())
        cost = len(hit.render()) + 1
        if key and key not in seen and cost <= remaining and len(selected) < limit:
            selected.append(hit)
            remaining -= cost
            seen.add(key)

    if best and best.matches:
        add(best)
    if selected:
        for child in replies:
            add(child)
    # Literal hits and verified replies come first. Reserve at most two slots
    # before unrelated samples from a broad per-person query.
    before = len(selected)
    for hit in sorted(related, key=lambda h: (h.related, h.stamp, h.quality, h.n), reverse=True):
        if len(selected) >= before + 2:
            break
        add(hit)
    if best and not best.matches:
        add(best)
    for i in range(per_day):
        for date in dates:
            if len(ranked[date]) > i:
                add(ranked[date][i])
    if not selected:
        return Result()
    selected.sort(key=lambda h: (h.stamp, h.n))
    dates_seen = {time.strftime("%Y-%m-%d", time.localtime(h.stamp)) for h in selected}
    heading = f"{title} · 摘取 {len(selected)} 条，来自 {len(dates_seen)} 天，并非全部记录]"
    return Result(
        "\n".join([heading, *(h.render() for h in selected)]),
        len(selected),
        len(dates_seen),
        (selected[-1].stamp - selected[0].stamp) // 86400,
    )


def _position(key: str) -> str:
    return "instr(lower(h.body),?)" if key.isascii() else "instr(h.body,?)"


def _candidates(
    db: sqlite3.Connection, scope: str, args: list, keys: tuple[str, ...], floor: int
) -> list[int]:
    """Score IDs first so a busy day cannot force decoding the entire archive.

    Keep compact integers until we have a spread of active days. Include the best
    lexical hit even when it fell between samples. Check actual words again after
    removing quoted text, attachments and duplicate messages.
    """
    weight = (
        " + ".join(f"CASE WHEN {_position(k)} THEN {min(6, len(k))} ELSE 0 END" for k in keys)
        or "0"
    )
    lookup = (
        "SELECT h.n,h.stamp,"
        + weight
        + " AS relevance FROM qq_history h JOIN qq_history_meta m USING(n) WHERE "
        + scope
        + "AND m.kind IN ('ambient','message','reply','import','import_bot') AND m.hidden=0"
    )
    if floor:
        lookup += " AND relevance>=?"
    days = defaultdict(lambda: array("q"))
    strongest = {}
    for n, stamp, score in db.execute(lookup, (*keys, *args, *([floor] if floor else []))):
        day = stamp // 86400
        days[day].append(n)
        if day not in strongest or score > strongest[day][0]:
            strongest[day] = (score, n)
    if not days:
        return []
    dates = _spread(sorted(days), 24)
    top = max(strongest, key=strongest.get)
    if top not in dates:
        dates.append(top)
    per_day = 480 // len(dates)
    ids = set()
    for day in dates:
        ids.update(_spread(days[day], per_day))
        ids.add(strongest[day][1])
    return sorted(ids)


def _passage(db: sqlite3.Connection, n: int, raw: str, keys: tuple[str, ...]) -> str:
    """Use the previously scoped row ID. Keep even a multi-MB match out of Python memory."""
    body = raw.partition("\n[引用]\n")[0].partition(" [附件 ")[0].strip()
    if (
        not body
        or parse(body)
        or body.startswith(("[仅 @", "[空消息]", "[引用消息]", "[未解析的消息]"))
    ):
        return ""
    if len(raw) < 1201 or not keys or len(body) < len(raw.strip()):
        return body
    quote, files, *positions = db.execute(
        "SELECT instr(h.body,'\n[引用]\n'),instr(h.body,' [附件 '),"
        + ",".join(map(_position, keys))
        + " FROM qq_history h WHERE n=?",
        (*keys, n),
    ).fetchone()
    end = min((x for x in (quote, files) if x), default=2**31)
    # A longer phrase beats an incidental two-character match at the start.
    best = max(
        ((len(key), -pos) for key, pos in zip(keys, positions, strict=True) if 0 < pos < end),
        default=(0, 0),
    )
    if -best[1] <= 1050:
        return body
    start = -best[1] - 45
    snippet = db.execute(
        "SELECT substr(body,?,?) FROM qq_history WHERE n=?", (start, min(180, end - start), n)
    ).fetchone()[0]
    return "…" + snippet


def _hit(
    db: sqlite3.Connection, q: Query, row, keys: tuple[str, ...], floor: int, *, parent: int = 0
) -> Hit | None:
    n, stamp, user, label, raw, kind, peer = row
    reply = kind in {"reply", "import_bot"}
    if q.bound is not None and (reply or user != q.bound or not personal_text(raw)):
        return None
    if reply:
        if peer.rpartition(":")[2] in q.ignored:
            return None
    elif user in q.ignored or not valid(user) or peer != Peer(q.peer.bot, user, q.peer.group).key:
        return None
    body = _passage(db, n, raw, keys)
    if (
        not body
        or (q.bound and not personal_text(body))
        or body in q.seen
        or (not q.manual and body == q.text)
    ):
        return None
    normalized = unicodedata.normalize("NFKC", body).casefold()
    matches = [(normalized.find(k), k) for k in keys if k in normalized]
    score = sum(min(6, len(k)) for _, k in matches)
    if score < floor:
        return None
    if q.bound and attribution.check(
        db, q.peer.bot, room(q.peer), n, user, stamp, raw, q.before, q.ignored, thorough=True
    ):
        return None
    pos = max(matches, key=lambda pair: (len(pair[1]), -pair[0]), default=(0, ""))[0]
    offset = max(0, pos - 35)
    excerpt = ("…" if offset else "") + plain(body[offset:], 105)
    if len(body) - offset > 105:
        excerpt += "…"
    if len(set(re.sub(r"[\W_]+", "", MENTION.sub("", excerpt)))) < (1 if parent else 2):
        return None
    if reply:
        label = "Kasumi 旧回复"
    elif user == q.peer.user:
        label = "当前发言者"
    else:
        label = plain(label, 22) if label and label != user else "群友"
    quality = min(45, len(set(excerpt))) + (8 if "我" in excerpt else 0) - (12 if reply else 0)
    return Hit(n, stamp, label, excerpt, score, quality, parent)


def _stats(db: sqlite3.Connection, q: Query, scope: str, args: list, phrase: str) -> Result:
    """Count original text across the entire visible interval, never sampled snippets."""
    if q.ignored:
        scope += "AND h.sender NOT IN (" + ",".join("?" for _ in q.ignored) + ") "
        args.extend(q.ignored)
    rows = db.execute(
        """WITH source AS (
            SELECT h.sender,h.label,h.stamp,CASE WHEN m.kind='import' THEN
                replace(replace(replace(h.body,'[图片]',''),'[表情]',''),'[视频]','')
            ELSE substr(h.body,1,
                min(coalesce(nullif(instr(h.body,char(10)||'[引用]'||char(10)),0),length(h.body)+1),
                coalesce(nullif(instr(h.body,' [附件 '),0),length(h.body)+1))-1) END AS body
            FROM qq_history h JOIN qq_history_meta m USING(n) WHERE """
        + scope
        + """ AND m.kind IN ('ambient','message','import') AND m.hidden=0
            ), counts AS (
                SELECT *, instr(lower(body),lower(?))>0 AS hit FROM source
                WHERE trim(body)<>'' AND body NOT IN ('[空消息]','[引用消息]','[仅 @ 了你]','[未解析的消息]')
            )
            SELECT sender, label, count(*), sum(hit), min(stamp),max(stamp),
                   count(distinct date(stamp,'unixepoch','localtime')) FILTER(WHERE hit)
            FROM counts GROUP BY sender ORDER BY sum(hit) DESC,count(*) DESC""",
        (*args, phrase),
    )
    total = hits = people = 0
    first, last = 2**62, 0
    detail = []
    for user, label, count, found, start, end, days in rows:
        total += count
        hits += found
        first, last = min(first, start), max(last, end)
        if found:
            people += 1
            if len(detail) < 5:
                name = (
                    "当前发言者"
                    if user == q.peer.user
                    else (plain(label, 22) if label and label != user else "群友")
                )
                detail.append(f"{name} · {found}/{count} 条，命中 {days} 天")
    if not total:
        return Result()
    period = " 至 ".join(time.strftime("%Y-%m-%d", time.localtime(t)) for t in (first, last))
    title = f"[{period} 可见用户正文 · 字面命中/总条数 {hits}/{total} · 命中 {people} 人，最多列出前五人]"
    return Result("\n".join([title, *detail])[: q.budget], hits)


def _thread(
    db: sqlite3.Connection, q: Query, root: Hit, select: str, where: str, args: list
) -> list[Hit]:
    """Follow actual QQ links in either direction. Never guess from delivery order."""
    items = {root.n: root}
    pending = [root.n]
    lookup = select + "JOIN qq_history_refs r USING(n) " + where
    for _ in range(4):
        current, pending = pending, []
        for n in current:
            refs = db.execute("SELECT idx,parent FROM qq_history_refs WHERE n=?", (n,)).fetchone()
            if not refs:
                continue
            idx, parent = refs
            if parent:
                rows = db.execute(
                    lookup + "AND h.n<? AND r.idx=? LIMIT 2", (*args, n, parent)
                ).fetchall()
                if len(rows) == 1 and (older := _hit(db, q, rows[0], (), 0)):
                    items[n] = replace(items[n], parent=older.n)
                    if older.n not in items:
                        items[older.n] = older
                        pending.append(older.n)
            if (
                not idx
                or db.execute(
                    "SELECT 1 FROM qq_history_refs r JOIN qq_history h USING(n) "
                    "WHERE r.idx=? AND h.bot=? AND h.room=? AND h.n<? AND h.n<>? LIMIT 1",
                    (idx, q.peer.bot, room(q.peer), q.before, n),
                ).fetchone()
            ):
                continue
            rows = db.execute(
                lookup + "AND h.n>? AND r.parent=? ORDER BY h.n DESC LIMIT 5", (*args, n, idx)
            )
            for row in rows:
                if row[0] in items:
                    continue
                if child := _hit(db, q, row, (), 0, parent=n):
                    items[child.n] = child
                    pending.append(child.n)
            if len(items) >= 10:
                return list(items.values())[:10]
        if not pending:
            break
    return list(items.values())


def _read(db: sqlite3.Connection, q: Query, request: Plan | None) -> Result:
    if not request:
        return Result()
    if wants_periods(q) and request.sender and (not q.manual or not request.phrase):
        prior = ""
        if q.manual:
            prior = observations.render(db, replace(q, budget=q.budget // 2), request=request)
        timeline = periods.render(db, q, request, q.budget - len(prior) - bool(prior))
        if timeline:
            return Result("\n".join(filter(None, (prior, timeline))), timeline.count("日#"))
    if q.operation == "timeline":
        return Result(observations.render(db, q, request=request))
    sender, keys, floor = request.sender, request.keys, request.floor
    scope = "h.bot=? AND h.room=? AND h.n<? AND h.stamp>=? AND h.stamp<? "
    args = [q.peer.bot, room(q.peer), q.before, request.start, request.end]
    if sender:
        scope += "AND h.sender=? "
        args.append(sender)
        if sender != "bot":
            scope += "AND h.peer=? "
            args.append(Peer(q.peer.bot, sender, q.peer.group).key)
    elif not keys:
        scope += "AND m.kind NOT IN ('reply','import_bot') "
    if q.operation == "stats":
        return _stats(db, q, scope, args, request.phrase)
    select = (
        "SELECT h.n,h.stamp,h.sender,h.label,substr(h.body,1,1201),m.kind,h.peer "
        "FROM qq_history h JOIN qq_history_meta m USING(n) "
    )
    where = (
        "WHERE "
        + scope
        + "AND m.kind IN ('ambient','message','reply','import','import_bot') AND m.hidden=0 "
    )
    if q.operation == "thread":
        number = positive(q.text.strip().removeprefix("#"))
        row = db.execute(select + where + "AND h.n=?", (*args, number)).fetchone()
        if not row or not (root := _hit(db, q, row, (), 0)):
            return Result()
        hits = _thread(db, q, root, select, where, args)
        text = "\n".join(h.render() for h in sorted(hits, key=lambda h: h.n))
        return Result(("[当前聊天引用链，按原文核实]\n" + text)[: q.budget], len(hits))
    marks = periods.highlight_ids(db, q, request)
    hints = semantic.candidates(db, q, request)
    if q.semantic and keys and sender and (hints.ranks or semantic.focus(request)):
        # A specific question like “他之前提过驾照吗” is not a request to
        # fill the remaining slots with unrelated messages by that person.
        floor = max(floor, 1)
    ids = sorted(set(_candidates(db, scope, args, keys, floor)) | marks | hints.ranks.keys())
    if not ids:
        return Result()
    placeholders = ",".join("?" for _ in ids)
    rows = db.execute(select + where + f"AND h.n IN ({placeholders})", (*args, *ids))
    days = defaultdict(list)
    related = []
    for row in rows:
        hit = _hit(db, q, row, keys, floor)
        if hit and hit.n in hints.superseded:
            related.append(replace(hit, related=-1))
            continue
        if (
            (not hit or not hit.matches)
            and row[0] in hints.ranks
            and row[5] in {"message", "ambient", "import"}
        ):
            if semantic.eligible(row[4]) and (match := _hit(db, q, row, (), 0)):
                related.append(
                    replace(
                        match, text=plain(personal_text(row[4]), 160), related=hints.ranks[match.n]
                    )
                )
                continue
        if not hit:
            continue
        bucket = days[time.strftime("%Y-%m-%d", time.localtime(hit.stamp))]
        if any(h.text == hit.text for h in bucket):
            continue
        bucket.append(hit)
    # An update may contain none of the original words. Verified links and nearby
    # speech are different kinds of evidence. Never invent a link from adjacency.
    relevant = [hit for hits in days.values() for hit in hits if hit.n in marks and hit.matches]
    replies = _spread(sorted(relevant, key=lambda hit: (hit.stamp, hit.n)), 4)
    if not sender and days and keys and request.wide:
        best = max((h for hits in days.values() for h in hits), key=lambda h: h.rank)
        linked = _thread(db, q, best, select, where, args)
        if len(linked) > 1:
            day = days[time.strftime("%Y-%m-%d", time.localtime(best.stamp))]
            day[day.index(best)] = linked[0]
            replies = linked[1:]
        elif not q.manual and sum(map(len, days.values())) == 1:
            rows = db.execute(
                select
                + "JOIN qq_history_refs r USING(n) "
                + where
                + "AND h.stamp>? AND h.stamp<=? AND r.parent IS NULL "
                "AND m.kind NOT IN ('reply','import_bot') ORDER BY h.stamp,h.n LIMIT 4",
                (*args, best.stamp, best.stamp + 120),
            )
            for row in rows:
                if other := _hit(db, q, row, (), 0):
                    replies.append(replace(other, nearby=True))
    return _select(
        days,
        _MAX_ROWS if request.wide else 3,
        q.budget,
        group=bool(q.peer.group),
        source=request.source,
        replies=replies,
        related=related,
    )


def read(path: Path, q: Query, sharing: Settings | None = None) -> Result:
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)
    ) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        # A whole-room literal count and multi-term search both scan visible text.
        # Bound the extra allowance to large archives and explicit time series.
        large = db.execute(
            "SELECT 1 FROM qq_history WHERE bot=? AND room=? LIMIT 1 OFFSET 50000",
            (q.peer.bot, room(q.peer)),
        ).fetchone()
        seconds = (
            2.5 if large and q.operation == "stats" else 1.5 if large or wants_periods(q) else 0.45
        )
        until = time.monotonic() + seconds
        db.set_progress_handler(lambda: time.monotonic() >= until, 2000)
        # Resolve once, then use the same identity and SQLite snapshot for
        # working state, timeline, source excerpts and the caller's tool scope.
        try:
            request = plan(db, q)
        except UnknownAuthor:
            if not q.peer.group:
                return Result("[没有找到对应的私聊记录。]")
            pair = observations.render(db, q) if not q.manual and len(q.mentioned) == 2 else ""
            if (
                q.community
                and not q.manual
                and len(q.mentioned) == 2
                and community.mode(q) == "relations"
            ):
                pair = community.render(db, replace(q, budget=q.state_chars), "relations") or pair
            return Result(
                pair or "[当前聊天无法唯一确定发言者，请只 @ 一位群友或引用原消息。]", subject=""
            )
        subject = request.sender if request and request.personal else None
        shared = None
        if sharing:
            # Same snapshot as local disambiguation. A failed or slow optional
            # supplement must never drop local history or relax its budget.
            started = time.monotonic()
            db.set_progress_handler(lambda: time.monotonic() - started > 0.65, 2000)
            try:
                shared = linked_memory.collect(db, sharing, q, request)
            except sqlite3.Error as exc:
                log.warning("跨群记忆读取未完成 类型=%s", type(exc).__name__)
            finally:
                until += time.monotonic() - started
                db.set_progress_handler(lambda: time.monotonic() >= until, 2000)

        def supplemented(result):
            if not shared:
                return result
            return replace(
                result,
                text="\n".join(filter(None, (result.text, shared.text))),
                shared=shared,
                subject=subject,
            )

        if shared:
            remaining = q.budget - len(shared.text) - 1
            q = replace(q, budget=remaining, state_chars=min(q.state_chars, remaining))
        if q.community and (mode := community.mode(q)):
            local = community.render(
                db, q if q.manual else replace(q, budget=q.state_chars), mode, request
            )
            if local or q.manual:
                return supplemented(Result(local, local.count("#"), subject=subject))
        if request and (grain := grain_for(q)):
            report = digests.render(db, q, request, grain)
            if report or q.manual:
                return supplemented(Result(report, report.count("#"), subject=subject))
        if hint := observations.connection_hint(db, q, request):
            return Result(hint, subject=q.peer.user if q.peer.group else None)
        if subject:
            # The unverified conversation window will be omitted, so don't
            # deduplicate against it or the original evidence can disappear.
            q = replace(q, bound=subject, seen="")
        state_chars = min(q.state_chars, q.budget)
        if wants_periods(q):
            state_chars = min(state_chars, q.budget // 2 if subject and overview(q) else 320)
        state = (
            ""
            if q.manual
            else observations.render(
                db,
                replace(q, state_chars=state_chars),
                focus=request,
            )
        )
        rest = q.budget - len(state) - bool(state)
        evidence = _read(db, replace(q, budget=rest), request) if rest >= 160 else Result()
        return supplemented(
            replace(
                evidence,
                text="\n".join(filter(None, [state, evidence.text])),
                subject=subject,
                longitudinal=bool(subject and not q.manual and overview(q)),
            )
        )


class Recall:
    def __init__(self, cfg: Settings, archive: Archive):
        self.cfg, self.archive = cfg, archive
        self.path = Path(archive.db.execute("PRAGMA database_list").fetchone()[2])
        self._subjects: OrderedDict[tuple[str, str], tuple[str, int]] = OrderedDict()

    def commit(self, peer: Peer, sid: str, subject: str | None):
        """Follow pronouns only within one speaker's last committed branch turn."""
        key = (peer.key, sid)
        self._subjects.pop(key, None)
        if subject and self.enabled(peer):
            self._subjects[key] = subject, self.archive.revision
            if len(self._subjects) > 2048:
                self._subjects.popitem(last=False)

    def enabled(self, peer: Peer) -> bool:
        return self.archive.history.record_all and self.archive.tool_enabled(peer)

    async def search(self, query: Query, log_id: str) -> str:
        result = await self._result(query, log_id)
        return result.text or ("没有找到记录。" if query.manual else "")

    async def _result(self, query: Query, log_id: str) -> Result:
        unavailable = Result(subject=fallback_subject(query))
        if not self.enabled(query.peer) or not query.before:
            if query.manual:
                raise ValueError
            return unavailable
        scoped = (
            query.operation == "timeline"
            or query.operation in digests.GRAINS
            or query.operation in community.PAGES
            or query.state_chars > 0
        )
        if query.operation in community.PAGES and not (
            query.peer.group and self.cfg.history.profiles
        ):
            return replace(unavailable, text="当前未开启群内整理。")
        if grain_for(query) and not self.cfg.history.profiles:
            return replace(unavailable, text="当前未开启时段整理。")
        if scoped and not observations.permitted(self.cfg, query.peer):
            return replace(unavailable, text="当前聊天未开启近况整理。")

        def profile_owners():
            if scoped and query.peer.group and self.cfg.history.profiles:
                return frozenset(self.cfg.access.owners).difference(self.cfg.access.ignored_users)
            return frozenset()

        def semantic_allowed():
            return (
                query.operation == "recall"
                and self.cfg.history.profiles
                and self.cfg.history.semantic_search
                and observations.permitted(self.cfg, query.peer)
            )

        query = replace(
            query,
            profile_owners=profile_owners(),
            community=scoped and self.cfg.history.profiles,
            semantic=semantic_allowed(),
        )
        start = time.monotonic()
        revision = self.archive.revision
        try:
            if not query.manual and query.peer.group in linked_memory.groups(self.cfg):
                result = await asyncio.to_thread(
                    read, self.path, query, self.cfg.model_copy(deep=True)
                )
            else:
                result = await asyncio.to_thread(read, self.path, query)
        except sqlite3.Error as exc:
            log.warning("历史召回 %s 数据库读取失败 类型=%s", log_id, type(exc).__name__)
            return replace(unavailable, text="本次历史检索未完成。" if query.manual else "")
        if (
            not self.enabled(query.peer)
            or (scoped and not observations.permitted(self.cfg, query.peer))
            or (grain_for(query) and not self.cfg.history.profiles)
            or (query.community and not self.cfg.history.profiles)
            or (query.semantic and not semantic_allowed())
            or (result.shared and not result.shared.permitted(self.cfg))
            or revision != self.archive.revision
            or query.profile_owners != profile_owners()
            or frozenset(self.cfg.access.ignored_users) != query.ignored
            or (not query.manual and not self.cfg.memory.enabled)
        ):
            return unavailable
        if (
            scoped
            and not query.manual
            and query.peer.group
            and result.subject
            and query.peer.user != result.subject
            and result.subject not in query.ignored
            and re.search(r"画像|印象|喜欢|兴趣|偏好|怎么称呼|爱好", query.text)
            and not re.search(r"昨天|前天|上周|上星期|上个?月", query.text)
        ):
            target = Peer(query.peer.bot, result.subject, query.peer.group)
            hints = self.archive.portraits.local_reports(
                target, query.before, query.budget - len(result.text) - 1, result.text
            )
            if hints:
                result = replace(result, text="\n".join(filter(None, (result.text, hints))))
        if result.text or query.manual:
            log.info(
                "历史召回 %s %s %s 片段=%d 活跃日=%d 跨度=%d天 字符=%d 耗时=%dms 跨群补充=%s",
                log_id,
                "工具" if query.manual else "自动",
                "群聊" if query.peer.group else "私聊",
                result.count,
                result.days,
                result.span,
                len(result.text),
                (time.monotonic() - start) * 1000,
                bool(result.shared),
            )
        return result

    async def context(self, msg: Message, history: list, background: str, sid: str) -> Result:
        opts = self.cfg.memory
        peer = msg.peer
        if (
            msg.archive_number
            or msg.bare_mention
            or msg.joint_call
            or msg.record_only
            or not msg.text.strip()
            or msg.body_kind == "other"
        ):
            return Result()
        # Cross-turn hints come from this same session. Never use quoted text,
        # media or model output to choose an author or construct a search.
        seen = "\n".join(
            [background[-12000:], *(part[:1000] for pair in history[-16:] for part in pair)]
        )
        text = msg.text.strip()[:400]
        bound = None
        prior = self._subjects.get((peer.key, sid)) if peer.group and history else None
        if (
            prior
            and following(text)
            and not (msg.mentioned_users or MENTION.search(text) or msg.ref)
        ):
            bound = prior[0] if prior[1] == self.archive.revision else ""
        query = Query(
            peer,
            msg.history_before,
            msg.mentioned_users,
            msg.ref,
            frozenset(self.cfg.access.ignored_users),
            text,
            min(2000, opts.recall_chars),
            history[-1][0] if history else "",
            seen,
            state_chars=min(opts.state_chars, opts.recall_chars // 2)
            if observations.permitted(self.cfg, peer)
            else 0,
            bound=bound,
            after_person=bool(prior),
        )
        if not opts.automatic_recall:
            return Result(subject=fallback_subject(query))
        return await self._result(query, msg.log_id)
