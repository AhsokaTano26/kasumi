"""Small, explicit, non-replaying supplement for finished QQ imports."""

import hashlib
import logging
import time

from kasumi.management.evidence import by_id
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
from kasumi.management.periods import signal
from kasumi.management.qq_export import eligible
from kasumi.management.recall_query import terms
from kasumi.runtime import Backend, pricing

log = logging.getLogger(__name__)
LIMIT = pricing.USD * 15 // 100
CALLS = 48
BATCH = 24
_GUIDE = """
本次仅处理同一群中精选的旧发言，各句并不相邻。按日期分清历史阶段、计划、改口和结果，只记录说话人自己的经历、
偏好和行动。每条 subject 必须是本人原文编号，revises 一律为 0，不把旧情况写成现在的状态。
不能依靠相邻、称呼或相同话题猜测关系或补全指代。不能确定时跳过。"""


def _authorized(j: Journal, target: str) -> bool:
    cfg = j.cfg
    return bool(
        target.startswith("g:")
        and target[2:] in cfg.history.import_review_groups
        and cfg.memory.observer.model == "gpt-6-luna"
        and target in _rooms(cfg)
        and eligible(cfg, target[2:])
    )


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
    fresh = {}
    for (n,) in rows:
        if len(fresh) >= BATCH:
            break
        if n in fresh or not (s := selected.get(n)) or s.reported or not signal(s.text).eligible:
            continue
        fresh[n] = s
        if len(fresh) >= BATCH or signal(s.text).point != "变动":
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
        words = set(terms(s.text)) - {
            "喜欢",
            "最近",
            "已经",
            "准备",
            "不再",
            "取消",
            "现在",
            "终于",
        }
        options = by_id(db, cfg, target, prior - fresh.keys(), imported=True)
        related = [
            (len(words.intersection(terms(v.text))), v.stamp, v.n)
            for v in options.values()
            if v.user == s.user and not v.reported and signal(v.text).eligible
        ]
        if related:
            score, _, match = max(related)
            if score:
                fresh[match] = options[match]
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
    batch = compose(j, target, 0, max(ids), fresh, [], [])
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
