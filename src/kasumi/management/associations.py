"""Find candidates locally. A match is a reason to read the sources, never a fact."""

import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from kasumi.config import Settings
from kasumi.management.evidence import COMMON, FILLER, INDIRECT, Source, by_id, normalized, read
from kasumi.management.recall_query import terms
from kasumi.management.semantic import concepts
from kasumi.management.signals import adjacent, signal, themes

RECENT = 12_000
PREFERENCE = re.compile(
    r"我(?:现在|一直|比较|更|特别|最|还是|平时|一般|通常|很|真的|从来|最近|已经)*"
    r"(?:不再|不太|不|只|改|更)?(?:喜欢|爱好|爱吃|爱喝|讨厌|偏好|习惯|倾向|喝|吃|选|用|玩|想要)|"
    r"(?:给我|我)(?:改喝|换成|改成)|(?:平时|一般|习惯|最爱|喜欢|更爱|讨厌|偏爱|不喜欢|叫我|称呼我)"
)
CHANGE = re.compile(
    r"不再|不要再|别再|再也不|改[喝吃用叫成为]|换成|换掉|从今天|现在改|以后(?:只|不|请)|纠正"
)
ACTION = re.compile(
    r"我|每天|周末|经常|平时|又去|在学|最近|习惯|继续|练习|尝试|打卡|研究|坚持|这次"
)
EXPLAINS = re.compile(r"表示|意思|特指|我们说|代表|用来|代称|叫作|指的是|叫做|意思是")


@dataclass(frozen=True, slots=True)
class Candidate:
    kind: str
    ids: tuple[int, ...]
    score: int


def _topics(s: Source):
    if INDIRECT.search(s.text):
        return ()
    return tuple(k for k in terms(s.text) if k not in FILLER and not k.isdigit())


def _sayings(s: Source):
    # A short repeated substring can occur inside different surrounding sentences.
    value = normalized(s.text)
    if not 2 <= len(value) <= 42 or value in COMMON:
        return ()
    words = {value} if len(value) <= 18 else set()
    for size in (3, 4):
        words.update(value[i : i + size] for i in range(len(value) - size + 1))
    return sorted(w for w in words if len(set(w)) >= 2 and not w.isdigit() and w not in COMMON)


def _sample(rows: list[Source], *, distinct: bool = False) -> list[Source]:
    """A burst on one day must not crowd out an older observation."""
    picked = []
    for s in reversed(rows):
        if any(p.day == s.day or (distinct and p.user == s.user) for p in picked):
            continue
        picked.append(s)
        if len(picked) == 3:
            break
    if distinct and len(picked) == 1:
        # A repeats on day two just after B. Keep the new line, B's usage
        # and A's older usage to establish both dates and both speakers.
        older = next((s for s in reversed(rows) if s.day != picked[0].day), None)
        other = next((s for s in reversed(rows) if s.user != picked[0].user), None)
        if older and other:
            picked.extend([other, older])
    return picked[::-1]


def _exchanges(replies: list[Source], originals: dict[int, Source], after: int):
    """Prefer the same subject over the most recent reply of each day.

    Questions matter here even though they cannot establish a personal preference.
    Keep the complete two sides of each exchange, not just the matching sentence.
    """
    themes = defaultdict(list)
    for reply in replies:
        for word in set(terms(reply.text)) | set(terms(originals[reply.reply].text)):
            if word not in FILLER and not word.isdigit():
                themes[word].append(reply)
    matches = Counter()
    for word, cluster in themes.items():
        if len(cluster) < 2 or cluster[-1].n <= after:
            continue
        chosen = _sample(cluster)
        if len(chosen) >= 2:
            matches[tuple(s.n for s in chosen)] += min(len(word), 5)
    if matches:
        # Limit evidence from prolific pairs. Resolve ties deterministically.
        best = max(matches, key=lambda ids: (matches[ids], len(ids), ids[-1], ids))
        return [originals[n] for n in best], 10 + min(matches[best], 10)
    return _sample(replies), 0


def personal_hints(rows: list[Source], after: int, *, semantic: bool = True) -> Iterable[Candidate]:
    """Surface earlier stages of the same speaker's activity in the existing batch."""
    anchors = {}
    wanted = defaultdict(set)
    seen = set()
    by_number = {}
    for s in rows:
        by_number[s.n] = s
        if s.n <= after or s.reported:
            continue
        info = signal(s.text)
        key = (s.user, normalized(s.text))
        if not info.direct or key in seen:
            continue
        seen.add(key)
        tags = themes(s.text, semantic=semantic)
        anchors[s.n] = info, tags
        wanted[s.user].update(tags)

    previous = defaultdict(list)
    for s in rows:
        if s.reported or s.user not in wanted:
            continue
        if s.n in anchors:
            info, tags = anchors[s.n]
            if info.score >= 9:
                for n in (s.n - 1, s.n + 1):
                    other = by_number.get(n)
                    if (
                        other
                        and n not in anchors
                        and adjacent(s, other)
                        and not signal(other.text).direct
                        and normalized(s.text) != normalized(other.text)
                    ):
                        # The first ID is the anchor, regardless of speech order.
                        yield Candidate("adjacent", (s.n, n), info.score)
            linked = {}
            for tag in tags:
                for old in previous[s.user, tag]:
                    if (
                        old.day != s.day
                        and old.stamp < s.stamp
                        and normalized(old.text) != normalized(s.text)
                    ):
                        linked[old.n] = old
            kind = info.kind if info.kind in ("change", "preference") else "period"
            if linked:
                ordered = sorted(linked.values(), key=lambda r: (r.stamp, r.n))
                # Keep the first and latest different days, not a cluster from yesterday.
                chosen = [ordered[-1]]
                if ordered[0].day != ordered[-1].day:
                    chosen.insert(0, ordered[0])
                ids = tuple(row.n for row in chosen) + (s.n,)
                yield Candidate(kind if kind != "period" else "interest", ids, info.score + 8)
            elif info.score >= 8:
                yield Candidate(kind, (s.n,), info.score)
        elif s.n <= after:
            tags = wanted[s.user].intersection(themes(s.text, semantic=semantic))
            if not tags or not signal(s.text).direct:
                continue
        else:
            continue
        for tag in tags:
            previous[s.user, tag].append(s)


def suggest(
    rows: list[Source], after: int, *, group: bool, daily: bool = True, semantic: bool = True
) -> list[Candidate]:
    """Use stable room-local senders, real dates, and unambiguous reply edges."""
    by_number = {s.n: s for s in rows}
    interests = defaultdict(list)
    sayings = defaultdict(list)
    exchanges = defaultdict(list)
    results = (
        {(c.kind, c.ids): c for c in personal_hints(rows, after, semantic=semantic)}
        if daily
        else {}
    )

    def add(kind: str, used: list[Source], score: int):
        ids = tuple(sorted({s.n for s in used}))
        if ids and ids[-1] > after:
            k = (kind, ids)
            if k not in results or results[k].score < score:
                results[k] = Candidate(kind, ids, score)

    new = [s for s in rows if s.n > after]
    words = {(s.user, w) for s in new for w in _topics(s)} if after else None
    phrases = {w for s in new for w in _sayings(s)} if group and after else None
    for s in rows:
        if (PREFERENCE.search(s.text) or CHANGE.search(s.text)) and not INDIRECT.search(s.text):
            add("preference", [s], 6 + int("我" in s.text) * 4)
        for w in _topics(s):
            if words is None or (s.user, w) in words:
                interests[s.user, w].append(s)
        if not group:
            continue
        for w in _sayings(s):
            if phrases is None or w in phrases:
                sayings[w].append(s)
        parent = by_number.get(s.reply)
        if parent and parent.user != s.user:
            exchanges[tuple(sorted((parent.user, s.user)))].append(s)

    for (_, term), items in interests.items():
        if len(items) < 2 or items[-1].n <= after:
            continue
        # Keep corrections together, including a change on the very same day.
        preferences = [s for s in items if PREFERENCE.search(s.text) or CHANGE.search(s.text)]
        if len(preferences) >= 2 and CHANGE.search(preferences[-1].text):
            add("preference", preferences[-3:], 14 + min(len(term), 6))
        choose = _sample(items)
        if len(choose) < 2 or len({normalized(x.text) for x in choose}) < 2:
            continue
        active = sum(bool(ACTION.search(x.text)) for x in choose)
        if active or len(choose) >= 3:
            add("interest", choose, 2 * active + len(choose) + min(len(term), 5))
    for w, items in sayings.items():
        if len(items) < 2 or items[-1].n <= after:
            continue
        choose = _sample(items, distinct=True)
        if len(choose) < 2:
            continue
        exact = sum(normalized(s.text) == w for s in choose)
        meaning = next((s for s in reversed(items) if EXPLAINS.search(s.text)), None)
        if exact or len(choose) >= 3 or len(w) > 3 or meaning:
            # Keep an explanation even if somebody echoed the phrase later the same day.
            if meaning and meaning not in choose:
                choose.append(meaning)
            add("phrase", choose, 4 * exact + len(choose) + min(len(w), 6) + 3 * bool(meaning))
    for replies in exchanges.values():
        if len(replies) < 2 or replies[-1].n <= after:
            continue
        chosen, bonus = _exchanges(replies, by_number, after)
        if len(chosen) < 2:
            continue
        together = [x for s in chosen for x in (by_number[s.reply], s)]
        reciprocity = len({s.user for s in chosen}) > 1
        add(
            "interaction",
            together,
            bonus + len(chosen) * 2 + int(reciprocity) * 3 + min(4, len(replies) // 2),
        )
    return sorted(results.values(), key=lambda c: (-c.score, c.kind, c.ids))


def balanced(candidates: Iterable[Candidate]) -> Iterable[Candidate]:
    """Rotate categories before allocating the bounded evidence space."""
    buckets = defaultdict(list)
    for c in candidates:
        buckets[c.kind].append(c)
    for idx in range(max(map(len, buckets.values()), default=0)):
        for kind in (
            "change",
            "preference",
            "interest",
            "phrase",
            "interaction",
            "adjacent",
            "period",
        ):
            if idx < len(buckets[kind]):
                yield buckets[kind][idx]


def _older_matches(
    db: sqlite3.Connection, cfg: Settings, target: str, before: int, fresh: list[Source]
) -> dict[int, Source]:
    """Use the optional local trigram index to reach past the recent window.

    Matches only nominate IDs. Reapply the full room, sender, visibility and
    body filters before any text can become evidence.
    """
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='qq_fts'").fetchone():
        return {}
    tokens = {}
    for s in fresh:
        for w in re.findall(r"[a-z0-9]{3,32}|[\u3400-\u9fff\u3040-\u30ff]{3,}", s.text.lower()):
            parts = [w] if w.isascii() else [w[i : i + 3] for i in range(len(w) - 2)]
            for part in parts:
                if not part.isdigit() and part[:2] not in FILLER and part[-2:] not in FILLER:
                    tokens.setdefault(part, None)
    if not tokens:
        return {}
    # Only literal, locally tokenized terms go into the FTS expression.
    match = " OR ".join(f'"{word}"' for word in list(tokens)[:48])
    rows = db.execute(
        """SELECT f.rowid FROM qq_fts f CROSS JOIN qq_history h ON h.n=f.rowid
        WHERE qq_fts MATCH ? AND f.rowid<? AND h.bot=? AND h.room=?
        ORDER BY f.rowid DESC LIMIT 160""",
        (match, before, cfg.qq.app_id, target),
    )
    return by_id(db, cfg, target, {n for (n,) in rows})


def _older_activities(db, cfg, target, before, fresh):
    """Bridge long silences using the existing exact-author, room-local index."""
    if not cfg.history.semantic_search or not cfg.history.profiles:
        return {}
    pairs = {}
    for s in fresh:
        if s.reported or not signal(s.text).direct:
            continue
        for tag in sorted(concepts(s.text)):
            pairs.setdefault((s.user, tag), None)
    ids = set()
    for uid, tag in list(pairs)[:16]:
        for order in ("ASC", "DESC"):
            hits = db.execute(
                """SELECT c.n FROM memory_concepts c CROSS JOIN memory_signals a ON a.n=c.n
                   WHERE c.bot=? AND c.room=? AND c.tag=? AND c.n<? AND a.imported=0
                   AND a.author=? AND a.bot=c.bot AND a.room=c.room
                   ORDER BY c.n """
                + order
                + " LIMIT 3",
                (cfg.qq.app_id, target, tag, before, uid),
            )
            ids.update(n for (n,) in hits)
    return by_id(db, cfg, target, ids)


def related(
    path: Path, cfg: Settings, target: str, cursor: int, fresh: list[Source]
) -> list[Candidate]:
    """Bound the local scan, including older days of speakers in very busy chats."""
    if not cursor:
        return suggest(
            fresh, 0, group=target.startswith("g:"), semantic=cfg.history.semantic_search
        )
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)
    ) as db:
        db.execute("PRAGMA query_only=ON")
        old = {}
        end = cursor
        # Release SQLite read locks regularly even on a busy archive.
        scanned = 0
        while scanned < RECENT:
            take = min(500, RECENT - scanned)
            page = list(read(db, cfg, target, "h.n<=? ORDER BY h.n DESC LIMIT ?", (end, take)))
            old.update((s.n, s) for s in page if s.text)
            scanned += len(page)
            if len(page) < take:
                break
            end = page[-1].n - 1
        if scanned == RECENT:
            old.update(_older_matches(db, cfg, target, end + 1, fresh))
            old.update(_older_activities(db, cfg, target, end + 1, fresh))
            # Also sample older messages of active authors via archive_author.
            for user in list(dict.fromkeys(s.user for s in fresh))[:20]:
                peer = f"{cfg.qq.app_id}:{target[2:] if target.startswith('g:') else ''}:{user}"
                for order in ("ASC", "DESC"):
                    for s in read(
                        db,
                        cfg,
                        target,
                        f"h.peer=? AND h.n<? ORDER BY h.n {order} LIMIT 100",
                        (peer, end + 1),
                    ):
                        if s.text:
                            old[s.n] = s
        old.update(
            by_id(
                db,
                cfg,
                target,
                {s.reply for s in fresh if 0 < s.reply <= cursor and s.reply not in old},
            )
        )
    return suggest(
        sorted(old.values(), key=lambda s: s.n) + fresh,
        cursor,
        group=target.startswith("g:"),
        semantic=cfg.history.semantic_search,
    )
