"""Per-sender rolling budgets. Never hold a SQLite transaction across an await."""

import hashlib
import sqlite3
import time
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from kasumi.config import Quota, Settings
from kasumi.core import budget
from kasumi.core.conversation import Message, Peer
from kasumi.runtime.pricing import USD, Estimate

FIVE_HOURS = 5 * 3600
WEEK = 7 * 86400
# All provider calls have a deadline of at most 300s. A killed worker cannot
# strand a reservation for a week, or drop it immediately on restart.
HOLD = 360
current: ContextVar["Account | None"] = ContextVar("quota_account", default=None)


class QuotaExceeded(Exception):
    """A public local notice, not a provider failure or model response."""

    scope = "个人"


class SharedBudgetExceeded(QuotaExceeded):
    scope = "共享"


def _wait(seconds: int) -> str:
    minutes = (seconds + 59) // 60
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    return "".join(
        f"{n}{unit}" for n, unit in ((days, "天"), (hours, "小时"), (minutes, "分钟")) if n
    )


@dataclass(frozen=True)
class Window:
    label: str
    cap: int
    # (time until release, amount, pending), soonest first
    entries: list[tuple[int, int, bool]]

    @property
    def remaining(self) -> int:
        return self.cap - sum(value for _, value, _ in self.entries)

    def wait_for(self, amount: int) -> int:
        left = self.remaining
        if left >= amount:
            return 0
        for delay, value, _ in self.entries:
            left += value
            if left >= amount:
                return delay
        raise QuotaExceeded(f"这次请求预计超过 {self.label} 的全部额度，请缩短内容或减少附件。")

    def describe(self, *, show_amount: bool = True) -> str:
        if not self.cap:
            return f"{self.label}剩余 0%"
        remaining = max(self.remaining, 0)
        label = f"{self.label}剩余 {remaining * 100 // self.cap}%"
        if show_amount:
            label += f"（${remaining / USD:.4f} / ${self.cap / USD:g}）"
        if any(pending for _, _, pending in self.entries):
            label += "，含正在处理的请求"
        elif self.entries:
            label += f"，约 {_wait(self.wait_for(1) or self.entries[0][0])}后开始恢复"
        return label


def _check(windows: tuple[Window, Window], amount: int) -> int:
    blocked = [window for window in windows if window.remaining < amount]
    if blocked:
        wait = max(window.wait_for(amount) for window in blocked)
        if all(
            w.remaining + sum(v for _, v, pending in w.entries if pending) >= amount
            for w in blocked
        ):
            raise QuotaExceeded("还有请求正在占用你的额度，等它结束后再试吧。")
        labels = "和 ".join(w.label for w in blocked)
        raise QuotaExceeded(
            f"你的 {labels}额度暂时不够啦，约 {_wait(wait)}后再试吧。发 /a quota 可查余量。"
        )
    return min(w.remaining for w in windows)


@dataclass(frozen=True, repr=False)
class Account:
    db: sqlite3.Connection
    key: bytes
    limits: Quota
    app: bytes

    def windows(self, now: int) -> tuple[Window, Window]:
        return self._windows(now, budget.planned(self.db, self.app, now, HOLD))

    def _windows(self, now: int, plan: budget.Balance | None) -> tuple[Window, Window]:
        # Only a non-conflicting QQ-issued association can join different OpenIDs.
        rows = self.db.execute(
            """SELECT ts,amount,pending FROM quota_usage WHERE ts>? AND
               (account=? OR account IN (
                   SELECT account FROM quota_links WHERE ts>? AND association=(
                       SELECT NULLIF(association,X'') FROM quota_links WHERE account=? AND ts>?
                   )
               ))""",
            (now - WEEK, self.key, now - WEEK, self.key, now - WEEK),
        ).fetchall()

        def window(label: str, seconds: int, cap: int) -> Window:
            entries = sorted(
                (delay, value, bool(pending))
                for ts, value, pending in rows
                if (delay := ts + (HOLD if pending else seconds) - now) > 0
            )
            return Window(label, cap, entries)

        short, week = (
            plan.caps()
            if plan
            else (round(self.limits.five_hour_usd * USD), round(self.limits.weekly_usd * USD))
        )
        return (
            window("5 小时", FIVE_HOURS, short),
            window("7 天", WEEK, week),
        )

    def available(self, now: int, required: int) -> int:
        return self._available(now, required, budget.planned(self.db, self.app, now, HOLD))

    def _available(self, now: int, required: int, plan: budget.Balance | None) -> int:
        if plan and not plan.period.usable:
            raise SharedBudgetExceeded(plan.denial(required))
        personal = _check(self._windows(now, plan), required)
        if not plan and not self.limits.shared:
            return personal
        pool = plan or budget.balance(self.db, self.app, self.limits.shared, now, HOLD)
        if text := pool.denial(required):
            raise SharedBudgetExceeded(text)
        return min(personal, pool.available)

    def reserve(self, quote: Estimate) -> tuple[int, int]:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            plan = budget.planned(self.db, self.app, now, HOLD)
            available = self._available(now, quote.minimum, plan)
            held = min(available, quote.maximum)
            cursor = self.db.execute(
                "INSERT INTO quota_usage(account,ts,amount,pending) VALUES (?,?,?,1)",
                (self.key, now, held),
            )
            number = cursor.lastrowid
            if plan or self.limits.shared:
                self.db.execute(
                    "INSERT INTO quota_pool(reservation,app,ts,amount,pending) VALUES (?,?,?,?,1)",
                    (number, self.app, now, held),
                )
            return number, held

    def settle(self, reservation: int, amount: int) -> None:
        with self.db:
            if amount:
                self.db.execute(
                    "UPDATE quota_usage SET amount=?,ts=?,pending=0 WHERE id=? AND pending=1",
                    (amount, int(time.time()), reservation),
                )
                # Keep the original billing period even if the answer crosses midnight.
                self.db.execute(
                    "UPDATE quota_pool SET amount=?,pending=0 WHERE reservation=? AND pending=1",
                    (amount, reservation),
                )
            else:
                self.db.execute("DELETE FROM quota_usage WHERE id=? AND pending=1", (reservation,))
                self.db.execute(
                    "DELETE FROM quota_pool WHERE reservation=? AND pending=1", (reservation,)
                )


def rate_exempt(peer: Peer, cfg: Settings) -> bool:
    # Peer.owner() intentionally only grants private-chat privileges. A group
    # exemption must check the outer sender, never an alias or the quoted author.
    return peer.bot == "terminal" or (peer.bot == cfg.qq.app_id and peer.user in cfg.access.owners)


def exempt(peer: Peer, cfg: Settings) -> bool:
    """Skip spending limits only. Neither new privileges nor a linked account exemption."""
    return rate_exempt(peer, cfg) or (
        peer.bot == cfg.qq.app_id and peer.user in cfg.access.unlimited_users
    )


def inspect_plan(
    cfg: Settings, *, proposal: tuple[int, int] | None = None, now: int | None = None
) -> budget.Balance | None:
    """Check the effective plan without migrations, account links or a live bot."""
    if not cfg.quota.enabled or not cfg.qq.app_id:
        return None
    app = budget.app_key(cfg.qq.app_id)
    if now is None:
        now = int(time.time())
    path = cfg.database
    if path.is_file():
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
        ) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            tables = {
                v[0]
                for v in db.execute(
                    "SELECT name FROM sqlite_schema WHERE type='table' AND name LIKE 'quota_%'"
                )
            }
            if "quota_plans" in tables and (current_plan := budget.planned(db, app, now, HOLD)):
                if not proposal or proposal == (
                    budget._midnight(current_plan.period.reset),
                    current_plan.period.budget,
                ):
                    return current_plan
            if proposal and "quota_pool" in tables:
                return budget.preview(db, app, now, HOLD, *proposal)
            if not proposal and cfg.quota.shared and "quota_pool" in tables:
                return budget.balance(db, app, cfg.quota.shared, now, HOLD)
    return budget.preview(None, app, now, HOLD, *proposal) if proposal else None


class Quotas:
    def __init__(self, cfg: Settings, db: sqlite3.Connection):
        self.cfg, self.db = cfg, db

    def set_plan(self, day: str, remaining: str) -> str:
        if not self.cfg.quota.enabled:
            raise ValueError("当前未启用额度限制。")
        if not self.cfg.qq.app_id:
            raise ValueError("设置额度需要 QQ_BOT_ID。")
        app = budget.app_key(self.cfg.qq.app_id)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            deadline, amount = budget.parse_plan(day, remaining, now)
            changed = budget.assign(self.db, app, deadline, amount, now, HOLD)
            plan = budget.planned(self.db, app, now, HOLD)
            assert plan is not None
            message = "已更新普通用户额度。" if changed else "日期和余额未变，未重复发放。"
            return message + "\n" + plan.describe()

    def account(self, message: Message) -> Account | None:
        peer = message.peer
        if not self.cfg.quota.enabled or exempt(peer, self.cfg):
            return None
        key = hashlib.sha256(f"quota\0{peer.bot}\0{peer.user}".encode()).digest()
        if message.union_key:
            association = hashlib.sha256(peer.bot.encode() + b"\0" + message.union_key).digest()
            now = int(time.time())
            with self.db:
                self.db.execute(
                    """INSERT INTO quota_links VALUES (?,?,?) ON CONFLICT(account) DO UPDATE SET
                       association=CASE WHEN ts<=? OR association=excluded.association
                       THEN excluded.association ELSE X'' END,ts=excluded.ts""",
                    (key, association, now, now - WEEK),
                )
        return Account(self.db, key, self.cfg.quota, budget.app_key(peer.bot))

    @contextmanager
    def scope(self, message: Message):
        account = self.account(message)
        if account:
            account.available(int(time.time()), 1)
        token = current.set(account)
        try:
            yield
        finally:
            current.reset(token)

    def status(self, message: Message) -> str:
        if not self.cfg.quota.enabled:
            return "当前未启用额度限制。"
        account = self.account(message)
        now = int(time.time())
        bot = self.cfg.qq.app_id if message.peer.bot == "terminal" else message.peer.bot
        app = budget.app_key(bot)
        pool = budget.planned(self.db, app, now, HOLD)
        windows = account._windows(now, pool) if account else None
        shared = self.cfg.quota.shared
        if not pool and shared:
            pool = budget.balance(self.db, app, shared, now, HOLD)
        if not windows and not message.peer.group:
            reply = "你的账号没有 5 小时和 7 天额度限制。"
            if not message.peer.owner(self.cfg.access):
                return reply + "你的调用不占用普通用户的共享额度。"
            if pool:
                reply += "你的调用单独计算。\n" + pool.describe()
            return reply
        # Exempt callers consume none of either allowance. In groups use the
        # same public summary as an unused account, without names or prices.
        reply = "个人额度 · 所有群和私聊共享，逐笔恢复\n"
        if windows and pool and not pool.period.usable:
            reply += "5 小时剩余 0%\n7 天剩余 0%"
        elif windows:
            reply += "\n".join(
                window.describe(show_amount=not message.peer.group) for window in windows
            )
        else:
            reply += "5 小时剩余 100%\n7 天剩余 100%"
        if pool:
            reply += "\n" + (pool.denial(1) or "共享额度有余，每次调用前会先估算费用。")
        return reply
