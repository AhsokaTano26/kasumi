"""Small, explicit, non-replaying supplement for finished QQ imports."""

import hashlib
import logging
import time

from kasumi.management.associations import personal_hints
from kasumi.management.evidence import by_id, normalized
from kasumi.management.observations import Journal
from kasumi.management.observer import (
    Grant,
    _options,
    _period,
    _rooms,
    accept,
    charged,
    compose,
    decode,
)
from kasumi.management.qq_export import eligible
from kasumi.management.signals import adjacent, clean, signal, themes
from kasumi.runtime import Backend, pricing

log = logging.getLogger(__name__)
LIMIT = pricing.USD * 15 // 100
CALLS = 48
BATCH = 24
_GUIDE = """
本次仅处理同一群中精选的旧发言，只有 adjacent 标记的才可能是连续短句。按日期分清历史阶段、计划、改口和结果，只记录说话人自己的经历、
偏好和行动。每条 subject 必须是本人原文编号，revises 一律为 0，不把旧情况写成现在的状态。
保留可核实的原词，单独的短句、话题、计划不能当作事实或结果。不能依靠相邻、称呼或相同话题猜测关系或补全指代。不能确定时跳过。"""


def _authorized(j: Journal, target: str) -> bool:
    cfg = j.cfg
    return bool(
        target.startswith("g:")
        and target[2:] in cfg.history.import_review_groups
        and cfg.memory.observer.model == "gpt-6-luna"
        and target in _rooms(cfg)
        and eligible(cfg, target[2:])
    )


def _fragments(j, target, anchors):
    # A neighbour need not be a candidate in its own right. It must belong to
    # the same completed import, outside the frozen pre-upgrade range.
    if not anchors:
        return {}
    marks = ",".join("?" for _ in anchors)
    rows = j.db.execute(
        """SELECT r.n,substr(h.body,1,87) FROM qq_import_rows i
           JOIN qq_import_rows r ON r.batch=i.batch AND r.n IN (i.n-1,i.n+1)
           JOIN qq_history h ON h.n=r.n
           LEFT JOIN memory_import_cutoff old ON old.bot=h.bot AND old.room=h.room
           WHERE h.bot=? AND h.room=? AND r.n>coalesce(old.through_n,0)
           AND NOT EXISTS(SELECT 1 FROM memory_import_review p WHERE p.n=r.n)
           AND i.n IN ("""
        + marks
        + ")",
        (j.cfg.qq.app_id, target, *anchors),
    )
    ids = {n for n, body in rows if len(body) <= 86 and clean(body)}
    return by_id(j.db, j.cfg, target, ids, imported=True)


def _select(j: Journal, target: str):
    """Prefer actual changes and distribute the sample across speakers and months."""
    db, cfg = j.db, j.cfg
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='qq_import_rows'").fetchone():
        return []
    if db.execute(
        """SELECT 1 FROM qq_import_batches b CROSS JOIN qq_import_rows i ON i.batch=b.batch
           WHERE b.bot=? AND b.room=? AND b.finished=1 AND i.n>coalesce(
             (SELECT through_n FROM memory_scan WHERE bot=b.bot AND room=b.room),0) LIMIT 1""",
        (cfg.qq.app_id, target),
    ).fetchone():
        return []
    ignored = set(cfg.access.ignored_users)
    skip = "AND a.author NOT IN (" + ",".join("?" for _ in ignored) + ")" if ignored else ""
    rows = db.execute(
        """WITH candidates AS (
        SELECT a.n,a.author,a.day,a.point,a.score,substr(a.day,1,7) AS month,
            row_number() OVER(PARTITION BY a.author,substr(a.day,1,7)
              ORDER BY (a.point='变动') DESC,a.score DESC,a.day DESC,a.n DESC) AS pos
        FROM memory_signals a JOIN qq_import_rows i ON i.n=a.n
        JOIN qq_import_batches b ON b.batch=i.batch AND b.finished=1 AND b.bot=a.bot AND b.room=a.room
        WHERE a.bot=? AND a.room=? AND a.candidate=1 AND a.imported=1
        AND NOT EXISTS(SELECT 1 FROM memory_import_review r WHERE r.n=a.n) """
        + skip
        + """)
        SELECT n FROM candidates ORDER BY pos,(point='变动') DESC,score DESC,month DESC,n DESC LIMIT ?""",
        (cfg.qq.app_id, target, *ignored, BATCH * 3),
    ).fetchall()
    selected = by_id(db, cfg, target, {n for (n,) in rows}, imported=True)
    neighbours = _fragments(j, target, selected)
    fresh = {}
    seen = set()

    def include(s):
        key = s.user, normalized(s.text)
        if len(fresh) < BATCH and key not in seen:
            fresh[s.n] = s
            seen.add(key)

    for (n,) in rows:
        if len(fresh) >= BATCH:
            break
        if not (s := selected.get(n)) or s.reported:
            continue
        info = signal(s.text)
        if not info.eligible:
            continue
        include(s)
        if n not in fresh:
            continue
        if info.direct and info.score >= 9:
            for k in (n - 1, n + 1):
                if (
                    (other := neighbours.get(k))
                    and adjacent(s, other)
                    and not signal(other.text).eligible
                ):
                    include(other)
        if len(fresh) >= BATCH or not info.direct:
            continue
        # An earlier statement on the same subject can help date a change.
        # The signal is only a candidate. Do not create a reply or a revision.
        prior = {
            r[0]
            for r in db.execute(
                """SELECT a.n FROM memory_signals a JOIN qq_import_rows i ON i.n=a.n
            JOIN qq_import_batches b ON b.batch=i.batch AND b.finished=1 AND b.bot=a.bot AND b.room=a.room
            WHERE a.bot=? AND a.room=? AND a.author=? AND a.candidate=1 AND a.day<?
            AND NOT EXISTS(SELECT 1 FROM memory_import_review r WHERE r.n=a.n)
            ORDER BY a.day DESC,a.n DESC LIMIT 16""",
                (cfg.qq.app_id, target, s.user, s.day.isoformat()),
            )
        }
        words = themes(s.text, semantic=cfg.history.semantic_search)
        options = by_id(db, cfg, target, prior - fresh.keys(), imported=True)
        related = [
            (
                len(words.intersection(themes(v.text, semantic=cfg.history.semantic_search))),
                v.stamp,
                v.n,
            )
            for v in options.values()
            if v.user == s.user and not v.reported and signal(v.text).eligible
        ]
        if related:
            score, _, match = max(related)
            if score:
                include(options[match])
    return sorted(fresh.values(), key=lambda s: (s.stamp, s.n))


async def process(j: Journal, model: Backend) -> bool:
    if not j.cfg.history.import_review_groups or not j.archive:
        return False
    for target in _rooms(j.cfg):
        if _authorized(j, target) and (fresh := _select(j, target)):
            break
    else:
        return False
    ids = tuple(sorted(s.n for s in fresh))
    revision = j.archive.revision
    key = hashlib.sha256(",".join(map(str, ids)).encode()).hexdigest()
    hints = list(personal_hints(fresh, 0, semantic=j.cfg.history.semantic_search))
    batch = compose(j, target, 0, max(ids), fresh, [], hints)
    options = _options("gpt-6-luna", batch)
    options["instructions"] += "\n" + _GUIDE
    _, reset, _ = _period(j, int(time.time()))
    grant = Grant("imports", reset, LIMIT, CALLS, imports=ids)
    result = await charged(j, model, options, grant=grant, key=key)
    if not result:
        return False
    raw, amount = result
    entries = decode(raw)
    kept = 0
    if entries and _authorized(j, target) and revision == j.archive.revision:
        with j.db:
            j.db.execute("BEGIN IMMEDIATE")
            latest = by_id(j.db, j.cfg, target, set(ids), imported=True)
            if all(latest.get(s.n) == s for s in fresh):
                kept = accept(j, batch, entries, historical=True).total()
    log.info(
        "旧记录补整理 候选=%d 保留=%d 已计入整理预算 $%.6f", len(ids), kept, amount / pricing.USD
    )
    return True
