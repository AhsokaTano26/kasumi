"""Explicit, bounded review of selected evidence. Never scheduled by the worker."""

import hashlib
import re
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from itertools import zip_longest

from kasumi.management.associations import CHANGE, EXPLAINS, Candidate, balanced, suggest
from kasumi.management.evidence import Source, by_id, read
from kasumi.management.observations import Journal
from kasumi.management.observer import (
    Batch,
    Grant,
    _options,
    _rooms,
    accept,
    charged,
    compose,
    decode,
)
from kasumi.runtime import Backend

SUPPLEMENT = """
这次只补充旧记录中的 preference、interest、phrase、interaction，不生成其他类型。revises 全填 0。
topic 和 detail 省略说话人，禁止 P1 一类代号。例如直接写“习惯喝无糖拿铁”，归属由系统处理。
messages 是选出的不连续原话，并非紧邻上下文。没有 reply 就不能当作互相回复，不能靠前后顺序猜指代。
逐条核对候选，优先本人明确表达和有具体内容的多日行为。相同话题只保留最后明确说法。
常用词、网络流行语、提过某个词、偶然使用某个产品或几次寒暄都不值得记录。没有可靠证据就返回空数组。"""

_EXPLICIT = re.compile(
    r"喜欢|最爱|更爱|偏爱|爱好|讨厌|习惯|偏好|倾向|爱吃|爱喝|叫我|称呼我|我(?:一直|平时|一般|通常|从来|只|改)"
)
_ACTIVITY = re.compile(
    r"练|学|玩|研究|打卡|收集|收藏|继续|坚持|每[天周日月]|经常|平时|又去|又来|上次|周末|最近|尝试|参加|比赛|排演"
)
_KINDS = ("preference", "interest", "phrase", "interaction")


@dataclass(frozen=True, repr=False)
class Plan:
    target: str
    through: int
    hints: tuple[Candidate, ...]

    @property
    def ids(self) -> set[int]:
        return {n for hint in self.hints for n in hint.ids}

    @property
    def key(self) -> str:
        # Archive sequence numbers are unique; store neither texts nor account IDs.
        return hashlib.sha256(",".join(map(str, sorted(self.ids))).encode()).hexdigest()


def _useful(hint: Candidate, lines: dict[int, Source]) -> bool:
    texts = [lines[n].text for n in hint.ids]
    if hint.kind == "preference":
        return any(_EXPLICIT.search(t) for t in texts) or (
            len(texts) > 1 and bool(CHANGE.search(texts[-1]))
        )
    if hint.kind == "interest":
        return any(_ACTIVITY.search(t) for t in texts)
    if hint.kind == "phrase":
        return hint.score >= 10 or any(EXPLAINS.search(t) for t in texts)
    return hint.kind == "interaction"


def _cursor(j: Journal, target: str) -> int:
    row = j.db.execute(
        "SELECT through_n FROM memory_progress WHERE bot=? AND room=?", (j.cfg.qq.app_id, target)
    ).fetchone()
    return row[0] if row else 0


def _plan_room(j: Journal, target: str, through: int) -> list[Plan]:
    end = min(_cursor(j, target), through)
    if end <= 0:
        return []
    # Page reads to release SQLite read locks, including for large attachments.
    sources = {}
    last = 0
    while last < end:
        page = list(
            read(j.db, j.cfg, target, "h.n>? AND h.n<=? ORDER BY h.n LIMIT 500", (last, end))
        )
        if not page:
            break
        sources.update((s.n, s) for s in page if s.text)
        last = page[-1].n
    proposals = suggest(list(sources.values()), 0, group=target.startswith("g:"), daily=False)
    plans = []
    used = set()
    selected = []
    size = count = 0
    for hint in balanced(proposals):
        if not used.isdisjoint(hint.ids) or not _useful(hint, sources):
            continue
        chars = sum(len(sources[n].text) for n in hint.ids)
        if selected and (len(selected) >= 10 or count + len(hint.ids) > 32 or size + chars > 2800):
            plans.append(Plan(target, end, tuple(selected)))
            selected = []
            size = count = 0
        selected.append(hint)
        used.update(hint.ids)
        size += chars
        count += len(hint.ids)
    if selected:
        plans.append(Plan(target, end, tuple(selected)))
    return plans


def plan_review(j: Journal, through: int) -> Iterator[Plan]:
    """Interleave rooms so a busy chat cannot claim the entire allowance."""
    plans = [_plan_room(j, target, through) for target in _rooms(j.cfg)]
    for group in zip_longest(*plans):
        yield from (batch for batch in group if batch)


def prepare(j: Journal, plan: Plan) -> Batch | None:
    ids = plan.ids
    if (
        plan.target not in _rooms(j.cfg)
        or not ids
        or max(ids) > min(plan.through, _cursor(j, plan.target))
        or len(ids) > 32
    ):
        return None
    rows = by_id(j.db, j.cfg, plan.target, ids)
    if rows.keys() != ids:
        return None
    return compose(j, plan.target, 0, max(ids), list(rows.values()), [], list(plan.hints))


async def review(j: Journal, model: Backend, plans: Iterable[Plan], grant: Grant) -> Counter:
    """Each attempt has a durable receipt, even after a timeout. No cursor writes."""
    stats = Counter()
    for plan in plans:
        if j.db.execute(
            "SELECT 1 FROM memory_extra WHERE bot=? AND purpose=? AND batch=?",
            (j.cfg.qq.app_id, grant.purpose, plan.key),
        ).fetchone():
            stats["already_attempted"] += 1
            continue
        if not (batch := prepare(j, plan)):
            stats["unavailable"] += 1
            continue
        options = _options(j.cfg.memory.observer.model, batch)
        options["instructions"] += SUPPLEMENT
        answer = await charged(j, model, options, grant=grant, key=plan.key)
        if answer is None:
            stats["stopped"] += 1
            break
        stats["requests"] += 1
        entries = decode(answer[0])
        if entries is None:
            stats["invalid"] += 1
            continue
        allowed = [e for e in entries if isinstance(e, dict) and e.get("state") in _KINDS]
        with j.db:
            j.db.execute("BEGIN IMMEDIATE")
            if prepare(j, plan) != batch:
                stats["unavailable"] += 1
                continue
            stats.update(accept(j, batch, allowed, supplement=True))
    return stats
