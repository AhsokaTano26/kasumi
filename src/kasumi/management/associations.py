"""Find candidates locally. A match is a reason to read the sources, never a fact."""

import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from kasumi.config import Settings
from kasumi.management.evidence import COMMON, INDIRECT, Source, by_id, normalized, read
from kasumi.management.recall_query import terms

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
FILLER = COMMON | frozenset(
    "今天 昨天 明天 东西 一下 自己 好像 感觉 什么 大家 而且 然后 所以 你们 还是 怎么 朋友 其实 "
    "多少 可能 一直 这种 一个 不能 不会 不用 不是 现在 但是 有点 因为 发现 时候 应该 好像 可以 "
    "喜欢 讨厌 偏好 一般 有人 不要 已经 觉得 反正 直接 别人 看到 知道 还有 一起 我们 最近 真的".split()
)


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
    return picked[::-1]


def suggest(rows: list[Source], after: int, *, group: bool) -> list[Candidate]:
    """Use stable room-local senders, real dates, and unambiguous reply edges."""
    by_number = {s.n: s for s in rows}
    interests = defaultdict(list)
    sayings = defaultdict(list)
    exchanges = defaultdict(list)
    results = {}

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
        chosen = _sample(replies)
        if len(chosen) < 2:
            continue
        together = [x for s in chosen for x in (by_number[s.reply], s)]
        reciprocity = len({s.user for s in chosen}) > 1
        add(
            "interaction",
            together,
            len(chosen) * 2 + int(reciprocity) * 3 + min(4, len(replies) // 2),
        )
    return sorted(results.values(), key=lambda c: (-c.score, c.kind, c.ids))


def balanced(candidates: Iterable[Candidate]) -> Iterable[Candidate]:
    """Rotate categories before allocating the bounded evidence space."""
    buckets = defaultdict(list)
    for c in candidates:
        buckets[c.kind].append(c)
    for idx in range(max(map(len, buckets.values()), default=0)):
        for kind in ("preference", "interest", "phrase", "interaction"):
            if idx < len(buckets[kind]):
                yield buckets[kind][idx]


def related(
    path: Path, cfg: Settings, target: str, cursor: int, fresh: list[Source]
) -> list[Candidate]:
    """Bound the local scan, including older days of speakers in very busy chats."""
    if not cursor:
        return suggest(fresh, 0, group=target.startswith("g:"))[:24]
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)
    ) as db:
        db.execute("PRAGMA query_only=ON")
        newest = list(read(db, cfg, target, "h.n<=? ORDER BY h.n DESC LIMIT 12000", (cursor,)))
        old = {s.n: s for s in newest if s.text}
        if len(newest) == 12000:
            # Also sample older messages of active authors via archive_author.
            for user in list(dict.fromkeys(s.user for s in fresh))[:20]:
                peer = f"{cfg.qq.app_id}:{target[2:] if target.startswith('g:') else ''}:{user}"
                for order in ("ASC", "DESC"):
                    for s in read(
                        db,
                        cfg,
                        target,
                        f"h.peer=? AND h.n<? ORDER BY h.n {order} LIMIT 100",
                        (peer, newest[-1].n),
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
        sorted(old.values(), key=lambda s: s.n) + fresh, cursor, group=target.startswith("g:")
    )
