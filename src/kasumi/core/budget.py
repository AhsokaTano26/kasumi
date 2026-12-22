"""Calendar-based budget for all ordinary users of one application."""

import hashlib
import re
import sqlite3
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

from kasumi.config import SharedBudget
from kasumi.runtime.pricing import USD

BEIJING = timezone(timedelta(hours=8))
MIN_PARTICIPANTS = 7


def app_key(bot: str) -> bytes:
    return hashlib.sha256(f"budget\0{bot}".encode()).digest()


def _boundary(day: date, reset_day: int, offset: int = 0) -> date:
    year, month = divmod(day.year * 12 + day.month - 1 + offset, 12)
    month += 1
    return date(year, month, min(reset_day, monthrange(year, month)[1]))


def _midnight(day: date) -> int:
    return int(datetime.combine(day, time.min, tzinfo=BEIJING).timestamp())


@dataclass(frozen=True)
class Period:
    start: date
    reset: date
    today: date
    budget: int
    reserve: int

    @classmethod
    def at(cls, cfg: SharedBudget, now: int) -> "Period":
        today = datetime.fromtimestamp(now, BEIJING).date()
        day = max(today, cfg.first_day)
        month = -1 if day < _boundary(day, cfg.reset_day) else 0
        return cls(
            max(cfg.first_day, _boundary(day, cfg.reset_day, month)),
            _boundary(day, cfg.reset_day, month + 1),
            today,
            round(cfg.budget_usd * USD),
            round(cfg.reserve_usd * USD),
        )

    @property
    def days(self) -> int:
        return (self.reset - self.start).days

    @property
    def usable(self) -> int:
        return self.budget - self.reserve

    @property
    def released(self) -> int:
        # Compute the cumulative allowance rather than rounding each day.
        elapsed = max(0, (self.today - self.start).days + 1)
        return self.usable * min(self.days, elapsed) // self.days

    def summary(self) -> str:
        return (
            f"普通用户共享 ${self.budget / USD:g} · 预留 ${self.reserve / USD:g}"
            f" · 每天约 ${self.usable / self.days / USD:.4f}"
            f" · {self.reset} 00:00 北京时间重置"
        )


@dataclass(frozen=True)
class Balance:
    period: Period
    spent: int
    held: int
    active: int | None = None

    def caps(self) -> tuple[int, int]:
        """One week's share per active payer, with a smaller burst allowance."""
        assert self.active is not None
        period = self.period
        # Cold starts should not let one sender take a week's worth in 5 hours.
        users = max(MIN_PARTICIPANTS, self.active)
        numerator = period.usable * min(7, period.days)
        denominator = period.days * users

        def rounded(amount: int, divisor: int) -> int:
            # Keep ordinary limits easy to read. Keep precision for tiny balances.
            unit = USD // 100 if amount >= divisor * (USD // 100) else USD // 1_000_000
            units = (amount + divisor * unit // 2) // (divisor * unit)
            return min(period.usable, max(1, units) * unit)

        return rounded(numerator * 3, denominator * 5), rounded(numerator, denominator)

    @property
    def available(self) -> int:
        return self.period.released - self.spent - self.held

    def denial(self, required: int) -> str:
        if not self.period.usable:
            return "共享额度暂未开放，请等待更新。"
        if self.available >= required:
            return ""
        period = self.period
        if required > period.usable:
            return "这次请求预计超过共享预算，请缩短内容或减少附件。"
        if self.spent + required <= period.released:
            return "共享额度还在结算中，等当前请求结束后再试吧。"
        # Include earlier overages. Tomorrow's release may not cover this request.
        days = ((self.spent + required) * period.days + period.usable - 1) // period.usable
        if days > period.days:
            return f"本期共享额度不足，{period.reset} 00:00（北京时间）重置。"
        available = period.start + timedelta(days=days - 1)
        return f"今天的共享额度暂时不够啦，预计 {available} 00:00（北京时间）可再试。"

    def describe(self) -> str:
        remaining = max(0, self.period.usable - self.spent - self.held)
        detail = ""
        if self.active is not None:
            short, week = self.caps()
            detail = (
                f"自动分配 · {self.period.start} 起 {self.period.days} 天 · 设置时近 7 天活跃 {self.active} 人"
                f"（按 {max(MIN_PARTICIPANTS, self.active)} 人分配）\n"
                f"每人 5 小时 ${short / USD:g} · 滚动 7 天 ${week / USD:g}\n"
            )
            if not self.period.usable:
                detail += "余额为 0，普通用户的付费请求已暂停。\n"
        return (
            f"{detail}{self.period.summary()}\n"
            f"本期已开放 ${self.period.released / USD:.4f}，估算已用 ${self.spent / USD:.4f}，"
            f"处理中 ${self.held / USD:.4f}。\n"
            f"当前可用 ${max(0, self.available) / USD:.4f}，"
            f"本期剩余 ${remaining / USD:.4f}（含待开放额度，不含预留）。"
        )


def balance(db: sqlite3.Connection, app: bytes, cfg: SharedBudget, now: int, hold: int) -> Balance:
    period = Period.at(cfg, now)
    return _tally(db, app, period, now, hold, _midnight(period.start))


def _tally(
    db: sqlite3.Connection,
    app: bytes,
    period: Period,
    now: int,
    hold: int,
    since: int,
    *,
    opening: int = 0,
    active: int | None = None,
) -> Balance:
    spent, held = db.execute(
        """SELECT coalesce(sum(amount) FILTER (WHERE pending=0),0),
                  coalesce(sum(amount) FILTER (WHERE pending=1 AND ts>?),0)
           FROM quota_pool WHERE app=? AND ts>=? AND ts<?""",
        (now - hold, app, since, _midnight(period.reset)),
    ).fetchone()
    return Balance(period, max(0, spent - opening), held, active)


def parse_plan(day: str, remaining: str, now: int) -> tuple[int, int]:
    """A balance is an absolute snapshot. Never parse it via a binary float."""
    try:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
            raise ValueError
        until = date.fromisoformat(day)
    except ValueError:
        raise ValueError("到期日请用 YYYY-MM-DD 格式。") from None
    if until <= datetime.fromtimestamp(now, BEIJING).date():
        raise ValueError("到期日应晚于今天，按北京时间零点计算。")
    if not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,6})?", remaining):
        raise ValueError("请输入美元金额，最多保留六位小数。")
    amount = int(Decimal(remaining) * USD)
    if amount > 1_000_000 * USD:
        raise ValueError("余额不能超过 100 万美元。")
    return _midnight(until), amount


def population(db: sqlite3.Connection, app: bytes, now: int) -> int:
    # Count only settled ordinary usage for this app. Match the rolling identity
    # rule: QQ links can resolve aliases, but ambiguous links do not join accounts.
    start = now - 7 * 86400
    return db.execute(
        """SELECT count(DISTINCT coalesce(nullif(l.association,X''),u.account))
           FROM quota_usage u JOIN quota_pool p ON p.reservation=u.id
           LEFT JOIN quota_links l ON u.account=l.account AND l.ts>?
           WHERE p.app=? AND u.ts>? AND u.ts<=? AND u.pending=0 AND u.amount>0""",
        (start, app, start, now),
    ).fetchone()[0]


def assign(
    db: sqlite3.Connection, app: bytes, deadline: int, amount: int, now: int, hold: int
) -> bool:
    """Caller holds an IMMEDIATE transaction shared with reservation and settlement."""
    prior = db.execute("SELECT deadline,amount FROM quota_plans WHERE app=?", (app,)).fetchone()
    if prior == (deadline, amount):
        return False
    active = population(db, app, now)
    # Preserve holds that may still settle. Subtract already-settled spending in
    # the same interval, including earlier calls from the same timestamp.
    since = now - hold
    opening = db.execute(
        "SELECT coalesce(sum(amount),0) FROM quota_pool WHERE app=? AND ts>=? AND ts<=? AND pending=0",
        (app, since, now),
    ).fetchone()[0]
    db.execute(
        "INSERT OR REPLACE INTO quota_plans VALUES(?,?,?,?,?,?,?)",
        (app, now, deadline, amount, active, since, opening),
    )
    return True


def planned(db: sqlite3.Connection, app: bytes, now: int, hold: int) -> Balance | None:
    row = db.execute(
        "SELECT created,deadline,amount,active,since,opening FROM quota_plans WHERE app=? AND deadline>?",
        (app, now),
    ).fetchone()
    if not row:
        return None
    created, deadline, amount, active, since, opening = row
    first, last, today = (
        datetime.fromtimestamp(t, BEIJING).date() for t in (created, deadline, now)
    )
    period = Period(first, last, today, amount, amount // 10)
    return _tally(db, app, period, now, hold, since, opening=opening, active=active)


def preview(
    db: sqlite3.Connection | None, app: bytes, now: int, hold: int, deadline: int, amount: int
) -> Balance:
    today = datetime.fromtimestamp(now, BEIJING).date()
    until = datetime.fromtimestamp(deadline, BEIJING).date()
    period = Period(today, until, today, amount, amount // 10)
    if not db:
        return Balance(period, 0, 0, 0)
    holds = db.execute(
        "SELECT coalesce(sum(amount),0) FROM quota_pool WHERE app=? AND pending=1 AND ts>?",
        (app, now - hold),
    ).fetchone()[0]
    return Balance(period, 0, holds, population(db, app, now))
