"""Ordinary-user spend is paced across chats and survives personal record expiry."""

import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from test_quota import OWNER, QUESTION, book, completion, running, settings

from kasumi.config import ConfigError, SharedBudget, load
from kasumi.core import budget, quota
from kasumi.core.conversation import Message, Peer
from kasumi.core.quota import HOLD, QuotaExceeded, Quotas
from kasumi.core.sessions import Store
from kasumi.runtime.pricing import USD, Estimate

TOML = """[quota]
five_hour_usd = 0.12
weekly_usd = 0.20
[quota.shared]
first_day = 2026-12-17
reset_day = 11
budget_usd = 20.00
reserve_usd = 2.00
"""


def midnight(day):
    return int(datetime.fromisoformat(day + "T00:00:00+08:00").timestamp())


@pytest.fixture
def clock(monkeypatch):
    value = SimpleNamespace(now=midnight("2026-12-17"))
    monkeypatch.setattr(quota, "time", SimpleNamespace(time=lambda: value.now))
    return value


@pytest.fixture(autouse=True)
def isolated_project(tmp_path, monkeypatch):
    # load() also consults the working directory's private .env.
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def cfg(tmp_path):
    path = tmp_path / "budget.toml"
    path.write_text(TOML)
    return settings(tmp_path, quota=load(path, env={}).quota)


@pytest.fixture
def ledger(cfg):
    with closing(Store(cfg.database, 10, 1000)) as store:
        yield Quotas(cfg, store.db)


def account(ledger, who, bot="123"):
    return ledger.account(replace(QUESTION, peer=Peer(bot, str(who))))


def pool(ledger, clock, bot="123"):
    return budget.balance(ledger.db, budget.app_key(bot), ledger.cfg.quota.shared, clock.now, HOLD)


def test_private_quota_file_overrides_only_quota(tmp_path, cfg):
    (tmp_path / "kasumi.toml").write_text('[openai]\nmodel="custom"\n[quota]\nenabled=false')
    (tmp_path / ".env").write_text("KASUMI_QUOTA_FILE=./private.toml\n")
    (tmp_path / "private.toml").write_text(TOML)
    loaded = load(env={})
    assert loaded.quota == cfg.quota
    assert loaded.openai.model == "custom"
    with pytest.raises(ConfigError, match="KASUMI_QUOTA_FILE"):
        load(env={"KASUMI_QUOTA_FILE": "./missing.toml"})


@pytest.mark.parametrize(
    "contents",
    [
        "",
        "[quota]",
        "quota=1",
        "[quota",
        TOML + '\n[openai]\nmodel="custom"',
        TOML.replace("0.12", "-1.0"),
    ],
)
def test_broken_quota_override_never_silently_falls_back(tmp_path, contents):
    (tmp_path / "private.toml").write_text(contents)
    with pytest.raises(ConfigError, match="KASUMI_QUOTA_FILE|quota"):
        load(env={"KASUMI_QUOTA_FILE": "private.toml"})


@pytest.mark.parametrize(
    "old,new",
    [
        ("20.00", "2"),
        ("2.00", "-1"),
        ("20.00", "inf"),
        ("20.00", "0"),
        ("= 11", "= 32"),
        ("= 11", "= 0"),
        ("2026-12-17", '"tomorrow"'),
    ],
)
def test_invalid_budget_fails_closed(tmp_path, old, new):
    path = tmp_path / "kasumi.toml"
    path.write_text(TOML.replace(old, new))
    with pytest.raises(ConfigError, match="quota.shared"):
        load(path, env={})


def test_first_partial_period_calendar_year_and_exact_midnight(cfg):
    shared = cfg.quota.shared
    first = midnight("2026-12-17")
    assert budget.Period.at(shared, first - 1).released == 0
    for n in range(25):
        current = budget.Period.at(shared, first + n * 86400)
        assert current.start == date(2026, 12, 17)
        assert current.reset == date(2027, 1, 11)
        assert current.days == 25 and current.released == 720_000_000 * (n + 1)
    # 16:00 UTC is the next date in Beijing regardless of the server timezone.
    reset = int(datetime(2027, 1, 10, 16, tzinfo=UTC).timestamp())
    assert budget.Period.at(shared, reset - 1).released == 18 * USD
    january = budget.Period.at(shared, reset)
    assert january.start == date(2027, 1, 11)
    assert january.reset == date(2027, 2, 11)
    assert january.released == 18 * USD // 31
    assert budget.Period.at(shared, midnight("2027-02-11") - 1).released == 18 * USD


@pytest.mark.parametrize("year,last", [(2027, 28), (2028, 29)])
def test_month_end_clamps_without_drifting_to_earlier_dates(year, last):
    shared = SharedBudget(first_day=date(year, 1, 31), reset_day=31, budget_usd=20)
    feb = date(year, 2, last)
    day = midnight(feb.isoformat())
    assert budget.Period.at(shared, day - 1).reset == feb
    assert budget.Period.at(shared, day).start == feb
    assert budget.Period.at(shared, day).reset == date(year, 3, 31)


def test_seven_day_purge_does_not_reissue_pool_money_and_jan_one_does_not_reset(cfg, clock):
    with closing(Store(cfg.database, 10, 1000)) as store:
        ledger = Quotas(cfg, store.db)
        for who in range(6):
            book(account(ledger, who), 120_000_000)
        assert pool(ledger, clock).available == 0
        with pytest.raises(QuotaExceeded, match="共享.*2026-12-18"):
            book(account(ledger, 7), 20_000_000)
        clock.now += 86400
        assert pool(ledger, clock).available == 720_000_000
        clock.now = midnight("2027-01-01")
        assert pool(ledger, clock).available == 15 * 720_000_000
        # Run the actual housekeeping path at the simulated date.
        with patch("kasumi.core.sessions.time.time", return_value=clock.now):
            assert store.accept("123::7", "next")
        assert store.db.execute("SELECT count(*) FROM quota_usage").fetchone() == (0,)
        assert pool(ledger, clock).spent == 720_000_000
    with closing(Store(cfg.database, 10, 1000)) as store:
        ledger = Quotas(cfg, store.db)
        assert pool(ledger, clock).spent == 720_000_000
        clock.now = midnight("2027-01-11") - 1
        assert pool(ledger, clock).available == 18 * USD - 720_000_000
        book(account(ledger, 9), 120_000_000)
        clock.now += 1
        assert pool(ledger, clock).spent == 0
        assert pool(ledger, clock).available == 18 * USD // 31
        # Personal limits continue rolling through the shared reset.
        with pytest.raises(QuotaExceeded, match="5 小时"):
            book(account(ledger, 9), 1)


def test_atomic_holds_across_users_instances_and_apps(cfg, ledger, clock):
    for who in range(5):
        book(account(ledger, who), 120_000_000)
    with closing(Store(cfg.database, 5, 1000)) as other:
        second = Quotas(cfg, other.db)
        first = account(ledger, 7)
        number, held = first.reserve(Estimate(120_000_000))
        assert held == pool(second, clock).held == 120_000_000
        with pytest.raises(QuotaExceeded, match="共享额度还在结算"):
            account(second, 8).reserve(Estimate(1))
        assert pool(second, clock, "456").available == 720_000_000
        book(account(second, 8, "456"), 120_000_000)
        first.settle(number, 0)
        assert pool(second, clock).available == 120_000_000
        number, _ = first.reserve(Estimate(120_000_000))
        first.settle(number, 85_000_000)
        first.settle(number, 35_000_000)  # Never charge twice.
        small = account(second, 8)
        number, held = small.reserve(Estimate(10_000_000, 40_000, 4096))
        assert held == 35_000_000
        small.settle(number, held)
        assert pool(ledger, clock).available == 0
        assert not other.db.in_transaction


def test_quota_and_pool_updates_rollback_together_on_storage_error(ledger, clock):
    ledger.db.execute("""CREATE TRIGGER stop_spend BEFORE INSERT ON quota_pool
        BEGIN SELECT RAISE(ABORT,'test'); END;""")
    with pytest.raises(sqlite3.IntegrityError):
        book(account(ledger, 1), 1)
    assert ledger.db.execute("SELECT count(*) FROM quota_usage").fetchone() == (0,)
    assert pool(ledger, clock).held == 0
    assert not ledger.db.in_transaction


def test_overage_and_charge_crossing_reset(ledger, clock):
    sender = account(ledger, 1)
    number, _ = sender.reserve(Estimate(80_000_000))
    sender.settle(number, 1_450_000_000)
    assert pool(ledger, clock).denial(1).startswith("今天")
    assert "2026-12-19" in pool(ledger, clock).denial(1)
    clock.now = midnight("2027-01-11") - 1
    number, _ = sender.reserve(Estimate(80_000_000))
    clock.now += 1
    sender.settle(number, 80_000_000)
    assert pool(ledger, clock).spent == pool(ledger, clock).held == 0
    assert sender.windows(clock.now)[0].remaining == 40_000_000


def test_full_period_cap_and_no_carryover_past_reset(ledger, clock):
    clock.now = midnight("2027-01-10")
    for who in range(150):
        book(account(ledger, who), 120_000_000)
    current = pool(ledger, clock)
    assert current.spent == 18 * USD
    assert current.period.budget - current.spent == 2 * USD
    with pytest.raises(QuotaExceeded, match="本期共享额度不足.*2027-01-11"):
        account(ledger, "another").reserve(Estimate(1))
    clock.now += 86400
    assert pool(ledger, clock).available == 18 * USD // 31


async def test_connection_retry_reserves_and_settles_both_ledgers_only_once(cfg, clock):
    attempts = []

    def handler(req):
        attempts.append(req)
        if len(attempts) == 1:
            raise httpx.ConnectTimeout("offline", request=req)
        return completion(1000, 100)

    async with running(cfg, handler) as (app, channel):
        app.submit(QUESTION)
        await app.drain()
        assert len(attempts) == 2 and channel.answer(QUESTION.id) == ["收到"]
        assert pool(app.quotas, clock).spent == 12_000_000
        for table in ("quota_usage", "quota_pool"):
            assert app.store.db.execute(f"SELECT amount,pending FROM {table}").fetchall() == [
                (12_000_000, 0)
            ]


async def test_pooled_engine_uses_mocked_sdk_across_users_groups_and_pm(cfg, clock, caplog):
    caplog.set_level("INFO", logger="kasumi.core.engine")
    calls = []

    def handler(req):
        calls.append(req)
        # $0.12 per response on GPT-6.3 Astra, six calls consume the $0.72 release.
        return completion(14_500, 100)

    async with running(cfg, handler) as (app, channel):

        async def ask(peer, text="你好", **kwargs):
            mid = f"m{len(channel.messages)}"
            app.submit(Message(peer, mid, text, **kwargs))
            await app.drain()
            return channel.answer(mid)[0]

        for i in range(6):
            assert await ask(Peer("123", f"actor{i}", f"group{i}" if i else None)) == "收到"
        assert len(calls) == 6 and pool(app.quotas, clock).available == 0
        guest = Peer("123", "new", "different-group")
        assert "共享额度" in await ask(guest, images=("ok",))
        assert not channel.downloaded
        assert "共享额度" in await ask(replace(guest, group=None))
        assert "共享额度不足" in caplog.text and "个人额度不足" not in caplog.text
        assert len(calls) == 6 and app.failed_turns == 0
        group_owner = replace(OWNER, group="different-group")
        group_notice = await ask(guest, "/a quota")
        assert await ask(group_owner, "/a quota") == group_notice
        assert "$" not in group_notice and "主人" not in group_notice
        assert "5 小时剩余 100%" in group_notice and "共享额度" in group_notice
        used = await ask(Peer("123", "actor0", "different-group"), "/a quota")
        assert "5 小时剩余 0%" in used and "7 天剩余 40%" in used
        assert "共享额度" in used and "$" not in used
        assert "2027-01-11" not in await ask(replace(guest, group=None), "/a quota")
        assert await ask(OWNER) == "收到" and await ask(group_owner) == "收到"
        status = await ask(OWNER, "/a quota")
        assert "单独计算" in status and "$20" in status and "2027-01-11" in status
        assert "已用 $0.7200" in status
        assert "本期剩余 $17.2800" in status
        assert pool(app.quotas, clock).spent == 720_000_000
        assert len(calls) == 8
        clock.now += 86400
        assert await ask(guest) == "收到"
        assert pool(app.quotas, clock).available == 600_000_000


def test_disabled_or_unconfigured_pool_keeps_previous_behavior(ledger, clock):
    ledger.cfg.quota.shared = None
    book(account(ledger, 1), 40_000_000)
    assert ledger.db.execute("SELECT count(*) FROM quota_pool").fetchone() == (0,)
    assert account(ledger, 1).available(clock.now, 1) == 80_000_000
    ledger.cfg.quota.enabled = False
    assert account(ledger, 1) is None
