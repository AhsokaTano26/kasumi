"""One small, durable spend envelope shared by optional proactive actions."""

import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from datetime import date

from kasumi.companion import allowed
from kasumi.config import Settings
from kasumi.core import charges
from kasumi.core.budget import _boundary, _midnight
from kasumi.core.conversation import Peer
from kasumi.management.temporal import calendar_day
from kasumi.runtime import pricing

log = logging.getLogger(__name__)
ASTRA = "gpt-6.3-astra"


def install(db: sqlite3.Connection) -> None:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS companion_spend(
            id INTEGER PRIMARY KEY AUTOINCREMENT,bot TEXT NOT NULL,stamp INTEGER NOT NULL,
            amount INTEGER NOT NULL,purpose TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS companion_spend_period ON companion_spend(bot,stamp);
    """)


def period(cfg: Settings, now: int) -> tuple[int, date]:
    today = calendar_day(now)
    day = cfg.memory.observer.reset_day
    offset = -int(today < _boundary(today, day))
    return _midnight(_boundary(today, day, offset)), _boundary(today, day, offset + 1)


def status(db: sqlite3.Connection, cfg: Settings, now: int) -> str:
    start, end = period(cfg, now)
    used, count = db.execute(
        "SELECT coalesce(sum(amount),0),count(*) FROM companion_spend WHERE bot=? AND stamp>=?",
        (cfg.qq.app_id, start),
    ).fetchone()
    return (
        f"额外行动 {count} 笔 · 已占用 ${used / pricing.USD:.6f} / ${cfg.companion.action_budget_usd:g} · {end} 重置\n"
        + charges.summary(db, "companion", cfg.qq.app_id, start)
    )


def maximum(options: dict) -> int:
    # Allow one input token per UTF-8 byte, including schema and framing. This
    # path has no conversation pointer, attachments or premium cache writes.
    inputs = (len(json.dumps(options, ensure_ascii=False).encode()) + 1024) * 5 // 4
    searches = int(bool(options.get("tools")))
    # The provider may count external search context as extra input.
    inputs += searches * 32768
    return pricing.cost(
        options["model"],
        {"input_tokens": inputs, "output_tokens": options["max_output_tokens"]},
        searches,
    )


async def run(
    db: sqlite3.Connection,
    cfg: Settings,
    peer: Peer,
    now: int,
    purpose: str,
    options: dict,
    request: Callable[[], Awaitable[tuple[str, dict[str, int]]]],
) -> str | None:
    from kasumi.core.chime import active_groups

    if (
        not cfg.companion.action_budget_usd
        or not allowed(cfg, peer)
        or peer.group not in active_groups(cfg)
    ):
        return None
    if purpose == "public":
        from kasumi.companion import public

        if not cfg.companion.public_search or not peer.can_search(cfg):
            return None
        if not any(options == public.options(key, now) for key in public.SUBJECTS):
            raise ValueError("公开问题不在目录中")
    elif purpose != "important" or options["model"] != ASTRA or options.get("tools"):
        raise ValueError("此操作未获授权")
    held = maximum(options)
    start, _ = period(cfg, now)
    with db:
        number = charges.reserve(
            db,
            "companion",
            peer.bot,
            now,
            start,
            held,
            int(cfg.companion.action_budget_usd * pricing.USD),
        )
        if number is None:
            log.info("额外行动预算不足，跳过本次 %s", purpose)
            return None
        db.execute("UPDATE companion_spend SET purpose=? WHERE id=?", (purpose, number))
    with charges.settle(db, "companion", number, held, options["model"]) as charge:
        raw, charge.usage = await request()
    log.info("额外行动 %s 估算美元=%.8f", purpose, charge.amount / pricing.USD)
    return raw
