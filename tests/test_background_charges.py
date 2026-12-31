"""Separate observer/sticker ledgers against the real SDK and a local transport."""

import asyncio
import time

import httpx
import openai
import pytest
from test_management import server
from test_observations import capture, enable
from test_observer_worker import backend, result, worker
from test_recall import enabled

from kasumi.config import Management
from kasumi.core import charges, quota, sticker_labels
from kasumi.management import observer


@pytest.mark.parametrize("ledger", ["memory", "sticker"])
@pytest.mark.parametrize(
    "events,state",
    [
        (("connection.connect_tcp",), "released"),
        (("connection.start_tls",), "released"),
        (("http11.send_request_headers", "connection.connect_tcp"), "uncertain"),
        (("http11.send_request_body",), "uncertain"),
        (("http2.receive_response_headers",), "uncertain"),
        ((), "uncertain"),
    ],
)
async def test_trace_required_for_release(tmp_path, ledger, events, state):
    async def handler(req):
        assert quota.current.get() is None
        for event in events:
            await req.extensions["trace"](event + ".started", {})
        raise httpx.ConnectTimeout("offline", request=req)

    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        enable(app.config)
        app.config.chat.sticker_budget_usd = 1
        j = admin.journal
        capture(admin.archive, "已决定建一个图书角")
        token = quota.current.set(object())
        try:
            async with backend(handler) as rt:
                if ledger == "memory":
                    with pytest.raises(openai.APITimeoutError):
                        await worker(admin, rt).step()
                    assert not j.db.execute("select * from memory_progress").fetchone()
                    message = observer.status(j)
                else:
                    with pytest.raises(sticker_labels.CollectionError):
                        await sticker_labels.describe(app.config, j.db, rt, b"image", "-")
                    message = sticker_labels.status(app.config, j.db)
            assert quota.current.get() is not None
        finally:
            quota.current.reset(token)
        assert j.db.execute("select ledger,state from model_reservations").fetchall() == [
            (ledger, state)
        ]
        assert not j.db.execute("select * from quota_usage").fetchone()
        (amount,) = j.db.execute(f"select amount from {ledger}_spend").fetchone()
        assert (amount == 0) == (state == "released")
        assert ("未发出已释放 1" if state == "released" else "待核对（含处理中）1") in message


@pytest.mark.parametrize("failure", ["decode", "cancel", "rate", "unknown"])
async def test_billing_on_exception_or_missing_usage(tmp_path, monkeypatch, failure):
    async def handler(req):
        if failure == "cancel":
            await req.extensions["trace"]("http11.send_request_headers.started", {})
            raise asyncio.CancelledError()
        if failure == "rate":
            return httpx.Response(429, json={"error": {"message": "limited"}})
        return result(usage=failure == "decode")

    def bad(*args):
        raise ValueError("malformed output")

    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        enable(app.config)
        capture(admin.archive, "稍后出门写生")
        j = admin.journal
        with j.db:
            j.db.execute(
                "INSERT INTO memory_spend(bot,stamp,amount) VALUES('123',?,11111)",
                (int(time.time()),),
            )
        async with backend(handler) as rt:
            run = worker(admin, rt)
            if failure == "unknown":
                assert await run.step()
            else:
                monkeypatch.setattr("kasumi.runtime.openai._output", bad)
                exc = {
                    "cancel": asyncio.CancelledError,
                    "rate": openai.RateLimitError,
                    "decode": ValueError,
                }[failure]
                with pytest.raises(exc):
                    await run.step()
        state, held, amount = (
            j.db.execute("""select r.state,r.held,s.amount from model_reservations r
             join memory_spend s on r.charge=s.id""").fetchone()
        )
        if failure == "decode":
            assert (state, amount) == ("settled", 80000)
        else:
            assert state == "uncertain" and amount == held > 0
        assert j.db.execute("select amount from memory_spend order by id limit 1").fetchone() == (
            11111,
        )
        assert j.db.execute("select count(*) from model_reservations").fetchone() == (1,)


async def test_concurrent_ledgers_stay_separate_on_restart_and_crash(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        enable(app.config)
        app.config.chat.sticker_budget_usd = 1
        j = admin.journal
        now = int(time.time())
        with j.db:
            for which in ("memory", "sticker"):
                assert charges.reserve(j.db, which, "123", now, now, 150000, 150000) == 1
                assert charges.reserve(j.db, which, "123", now, now, 1, 150000) is None
        charges.install(j.db)
        assert "1 笔" in charges.summary(j.db, "sticker", "123", now)
        assert "0 笔" in charges.summary(j.db, "memory", "other", now)

        async def complete(ledger):
            with charges.settle(j.db, ledger, 1, 150000, "gpt-6-luna") as cost:
                await asyncio.sleep(0)
                if ledger == "memory":
                    cost.usage = {"input_tokens": 150, "output_tokens": 0}

        await asyncio.gather(complete("memory"), complete("sticker"))
        assert j.db.execute("select amount from memory_spend").fetchone() == (15000,)
        assert j.db.execute("select amount,settled from sticker_spend").fetchone() == (150000, 0)
        with pytest.raises(RuntimeError), charges.settle(j.db, "memory", 1, 150000, "gpt-6-luna"):
            pass
        assert j.db.execute("select amount from memory_spend").fetchone() == (15000,)
