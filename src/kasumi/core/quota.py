"""Per-sender rolling budgets. Never hold a SQLite transaction across an await."""

import hashlib
import sqlite3
import time
from contextlib import contextmanager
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

    def describe(self) -> str:
        remaining = max(self.remaining, 0)
        label = f"{self.label}剩余 {remaining * 100 // self.cap}%"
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
            f"你的 {labels}额度暂时不够啦，约 {_wait(wait)}后再试吧。私聊发 /a quota 可查余量。"
        )
    return min(w.remaining for w in windows)


@dataclass(frozen=True, repr=False)
class Account:
    db: sqlite3.Connection
    key: bytes
    limits: Quota
    app: bytes

    def windows(self, now: int) -> tuple[Window, Window]:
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

        def window(label: str, seconds: int, cap: float) -> Window:
            entries = sorted(
                (delay, value, bool(pending))
                for ts, value, pending in rows
                if (delay := ts + (HOLD if pending else seconds) - now) > 0
            )
            return Window(label, round(cap * USD), entries)

        return (
            window("5 小时", FIVE_HOURS, self.limits.five_hour_usd),
            window("7 天", WEEK, self.limits.weekly_usd),
        )

    def available(self, now: int, required: int) -> int:
        personal = _check(self.windows(now), required)
        if not self.limits.shared:
            return personal
        pool = budget.balance(self.db, self.app, self.limits.shared, now, HOLD)
        if text := pool.denial(required):
            raise SharedBudgetExceeded(text)
        return min(personal, pool.available)

    def reserve(self, quote: Estimate) -> tuple[int, int]:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            available = self.available(now, quote.minimum)
            held = min(available, quote.maximum)
            cursor = self.db.execute(
                "INSERT INTO quota_usage(account,ts,amount,pending) VALUES (?,?,?,1)",
                (self.key, now, held),
            )
            number = cursor.lastrowid
            if self.limits.shared:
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


def exempt(peer: Peer, cfg: Settings) -> bool:
    # Peer.owner() intentionally only grants private-chat privileges. A group
    # exemption must check the outer sender, never an alias or the quoted author.
    return peer.bot == "terminal" or (peer.bot == cfg.qq.app_id and peer.user in cfg.access.owners)


class Quotas:
    def __init__(self, cfg: Settings, db: sqlite3.Connection):
        self.cfg, self.db = cfg, db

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
        account = self.account(message)
        now = int(time.time())
        windows = account.windows(now) if account else None
        shared = self.cfg.quota.shared if self.cfg.quota.enabled else None
        pool = None
        if shared:
            bot = self.cfg.qq.app_id if message.peer.bot == "terminal" else message.peer.bot
            pool = budget.balance(self.db, budget.app_key(bot), shared, now, HOLD)
        if message.peer.group:
            # Group bystanders must not learn who is exempt or how much was
            # spent in another chat. Even the exempt response uses the same text.
            if pool and (text := pool.denial(1)):
                return text
            try:
                if windows:
                    _check(windows, 1)
            except QuotaExceeded as error:
                return str(error)
            return "当前额度可用。私聊发 /a quota 可查个人余量和恢复时间。"
        if not windows:
            reply = "你的账号没有 5 小时和 7 天额度限制。"
            if pool:
                reply += "你的调用单独计算。\n" + pool.describe()
            return reply
        reply = "个人额度 · 所有群和私聊共享，逐笔恢复\n" + "\n".join(
            window.describe() for window in windows
        )
        if pool:
            reply += "\n" + (pool.denial(1) or "每次调用还需有足够的共享额度。")
        return reply
