"""Calendar-based budget for all ordinary users of one application."""

import hashlib
import sqlite3
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from kasumi.config import SharedBudget
from kasumi.runtime.pricing import USD

BEIJING = timezone(timedelta(hours=8))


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
        return self.usable * elapsed // self.days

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

    @property
    def available(self) -> int:
        return self.period.released - self.spent - self.held

    def denial(self, required: int) -> str:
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
        return (
            f"{self.period.summary()}\n"
            f"本期已开放 ${self.period.released / USD:.4f}，估算已用 ${self.spent / USD:.4f}，"
            f"处理中 ${self.held / USD:.4f}。\n"
            f"当前可用 ${max(0, self.available) / USD:.4f}，"
            f"本期剩余 ${remaining / USD:.4f}（含待开放额度，不含预留）。"
        )


def balance(db: sqlite3.Connection, app: bytes, cfg: SharedBudget, now: int, hold: int) -> Balance:
    period = Period.at(cfg, now)
    spent, held = db.execute(
        """SELECT coalesce(sum(amount) FILTER (WHERE pending=0),0),
                  coalesce(sum(amount) FILTER (WHERE pending=1 AND ts>?),0)
           FROM quota_pool WHERE app=? AND ts>=? AND ts<?""",
        (now - hold, app, _midnight(period.start), _midnight(period.reset)),
    ).fetchone()
    return Balance(period, spent, held)
