"""Durable accounting for single, non-retried structured model requests."""

import logging
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from kasumi.runtime.usage import ModelLog

type Ledger = Literal["memory", "sticker", "companion"]
_TABLE = {"memory": "memory_spend", "sticker": "sticker_spend", "companion": "companion_spend"}

log = logging.getLogger(__name__)


def install(db: sqlite3.Connection):
    # Both original spend tables remain readable and writable on rollback.
    # Older amounts have no transport evidence and must never be reclassified.
    db.execute("""CREATE TABLE IF NOT EXISTS model_reservations(
        ledger TEXT NOT NULL,charge INTEGER NOT NULL,held INTEGER NOT NULL,
        state TEXT NOT NULL DEFAULT 'reserved', PRIMARY KEY(ledger,charge)
    )""")


def reserve(
    db: sqlite3.Connection, ledger: Ledger, bot: str, now: int, start: int, held: int, cap: int
) -> int | None:
    """The caller owns the transaction, including any one-shot review markers."""
    table = _TABLE[ledger]
    write = db.execute(
        f"""INSERT INTO {table}(bot,stamp,amount)
        SELECT ?,?,? WHERE ?+coalesce((
            SELECT sum(amount) FROM {table} WHERE bot=? AND stamp>=?
        ),0)<=?""",
        (bot, now, held, held, bot, start, cap),
    )
    if not write.rowcount:
        return None
    db.execute(
        "INSERT INTO model_reservations(ledger,charge,held) VALUES(?,?,?)",
        (ledger, write.lastrowid, held),
    )
    return write.lastrowid


@dataclass
class Charge:
    amount: int
    usage: dict[str, int] | None = None
    trace: "ModelLog | None" = None

    def resolve(self, model: str) -> str:
        from kasumi.runtime import pricing

        trace = self.trace
        # A response can be billable even when decoding its result failed.
        usage = self.usage or (trace.rounds[-1] if trace and trace.rounds else {})
        inp, out = usage.get("input_tokens"), usage.get("output_tokens")
        if type(inp) is int and inp > 0 and type(out) is int and out >= 0:
            self.amount = pricing.cost(
                model, usage, trace.search_calls if trace else usage.get("web_search_calls", 0)
            )
            return "settled"
        if (
            trace
            and not trace.request_sent
            and not trace.observed
            and trace.network in {"建立连接", "TLS握手"}
            and len(trace.rounds) == 1
        ):
            self.amount = 0
            return "released"
        return "uncertain"


_active: ContextVar[Charge | None] = ContextVar("structured_charge", default=None)


def attach(trace: "ModelLog"):
    if current := _active.get():
        current.trace = trace


@contextmanager
def settle(db: sqlite3.Connection, ledger: Ledger, number: int, held: int, model: str):
    """Keep an unconfirmed reservation counted even across cancellation or a crash."""
    from kasumi.core import quota
    from kasumi.runtime import pricing

    charge = Charge(held)
    token = _active.set(charge)
    personal = quota.current.set(None)
    try:
        yield charge
    finally:
        quota.current.reset(personal)
        _active.reset(token)
        state = charge.resolve(model)
        with db:
            write = db.execute(
                """UPDATE model_reservations SET state=?
                   WHERE ledger=? AND charge=? AND held=? AND state='reserved'""",
                (state, ledger, number, held),
            )
            if not write.rowcount:
                raise RuntimeError("独立预算预留状态不匹配")
            if ledger == "memory":
                db.execute("UPDATE memory_spend SET amount=? WHERE id=?", (charge.amount, number))
                if state == "released":
                    # A confirmed unsent import did not use a one-shot review.
                    db.execute("DELETE FROM memory_import_review WHERE charge=?", (number,))
                    if db.execute(
                        "DELETE FROM memory_extra WHERE charge=? AND purpose='companion'", (number,)
                    ).rowcount:
                        db.execute("DELETE FROM companion_reviews WHERE charge=?", (number,))
                    db.execute(
                        """DELETE FROM memory_extra WHERE charge=?
                        AND purpose IN ('imports','companion-replay','companion-feedback','companion-ideas','companion-associations')""",
                        (number,),
                    )
            elif ledger == "companion":
                db.execute(
                    "UPDATE companion_spend SET amount=? WHERE id=?", (charge.amount, number)
                )
            else:
                db.execute(
                    "UPDATE sticker_spend SET amount=?,settled=? WHERE id=?",
                    (charge.amount, state != "uncertain", number),
                )
        log.info(
            "独立预算 %s 记录=%d 状态=%s 占用美元=%.9f",
            ledger,
            number,
            state,
            charge.amount / pricing.USD,
        )


def summary(db: sqlite3.Connection, ledger: Ledger, bot: str, start: int) -> str:
    from kasumi.runtime import pricing

    table = _TABLE[ledger]
    n, held, freed, saved = db.execute(
        f"""SELECT count(*) FILTER(WHERE state<>'released'),
                   coalesce(sum(s.amount) FILTER(WHERE state<>'released'),0),
                   count(*) FILTER(WHERE state='released'),
                   coalesce(sum(r.held) FILTER(WHERE state='released'),0)
            FROM {table} s JOIN model_reservations r ON r.ledger=? AND r.charge=s.id
            WHERE s.bot=? AND s.stamp>=? AND state<>'settled'""",
        (ledger, bot, start),
    ).fetchone()
    return (
        f"待核对（含处理中）{n} 笔 ${held / pricing.USD:.6f} · "
        f"未发出已释放 {freed} 笔 ${saved / pricing.USD:.6f}"
    )
