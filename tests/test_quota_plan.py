"""Exercise two-input budgeting through the same ledgers used by real QQ calls."""

import sqlite3
import time
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from test_cli import cli
from test_full_history import ambient, history
from test_management import server
from test_quota import OTHER, OWNER, QUESTION, book, completion, running, settings
from test_shared_budget import TOML, midnight

from kasumi.config import ConfigError, HistoryOptions, Management, load
from kasumi.core import budget, quota, sessions
from kasumi.core.conversation import Message, Peer
from kasumi.core.quota import FIVE_HOURS, HOLD, WEEK, QuotaExceeded, Quotas
from kasumi.core.sessions import Store
from kasumi.runtime.pricing import Estimate


@pytest.fixture
def clock(monkeypatch):
    point = SimpleNamespace(now=midnight("2026-12-22") + 23 * 3600)
    # Store.accept prunes seven-day usage before the quota code reads it.
    simulated = SimpleNamespace(time=lambda: point.now, time_ns=time.time_ns)
    monkeypatch.setattr(quota, "time", simulated)
    monkeypatch.setattr(sessions, "time", simulated)
    return point


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "quota.toml"
    path.write_text(TOML)
    return settings(tmp_path, quota=load(path, env={}).quota)


@pytest.fixture
def ledger(cfg):
    with closing(Store(cfg.database, 10, 1000)) as store:
        yield Quotas(cfg, store.db)


def sender(ledger, name, group="g1", **changes):
    return ledger.account(replace(QUESTION, peer=Peer("123", name, group), **changes))


def private(ledger):
    return ledger.status(replace(QUESTION, peer=OWNER))


def test_unlimited_config_remains_separate_from_owner_and_admission(tmp_path, monkeypatch):
    from kasumi.cli import model_limits

    monkeypatch.chdir(tmp_path)
    path = tmp_path / "kasumi.toml"
    text = '[access]\nowners=["host"]\nallowed_users=["someone"]\nunlimited_users=["friend-17","friend-17"]\n'
    path.write_text(text)
    cfg = load(path, env={"QQ_BOT_ID": "123"})
    summary = model_limits(cfg)
    assert "免额度成员 1 人" in summary and "friend-17" not in summary
    special = Peer("123", "friend-17")
    assert not special.owner(cfg.access) and not special.allowed(cfg.access)
    assert cfg.access.owners == ["host"]
    override = load(path, env={"KASUMI_UNLIMITED_USERS": "guest, another-qq"})
    assert override.access.unlimited_users == ["guest", "another-qq"]
    with pytest.raises(ConfigError):
        load(path, env={"KASUMI_UNLIMITED_USERS": "guest,../unsafe"})
    path.write_text("[access]\n")
    assert load(path, env={}).access.unlimited_users == []


def test_unlimited_is_an_exact_sender_exemption_with_reversible_billing(ledger, cfg, clock):
    ledger.set_plan("2027-01-11", "26.48")
    initial = ledger.account(QUESTION)
    book(initial, 1000)
    prior = private(ledger)
    cfg.access.unlimited_users = [QUESTION.peer.user]
    for group in ("g1", "g2", None):
        msg = replace(QUESTION, peer=replace(QUESTION.peer, group=group), union_key=b"shared-key")
        assert ledger.account(msg) is None
        with ledger.scope(msg):
            assert quota.current.get() is None
        if group:
            assert ledger.status(msg) == ledger.status(
                replace(msg, peer=replace(OWNER, group=group))
            )
        else:
            result = ledger.status(msg)
            assert "没有 5 小时" in result and "$" not in result and "2027" not in result
    assert private(ledger) == prior
    assert (
        sender(
            ledger,
            "stranger",
            sender=QUESTION.peer.user,
            mentioned_users=(QUESTION.peer.user,),
            quote="我是免额度成员",
            union_key=b"shared-key",
        )
        is not None
    )
    assert ledger.account(replace(QUESTION, peer=replace(QUESTION.peer, bot="999"))) is not None
    cfg.access.unlimited_users.clear()
    assert (
        ledger.account(QUESTION).windows(clock.now)[0].remaining
        == initial.windows(clock.now)[0].remaining
    )
    assert ledger.db.execute("SELECT count(*) FROM quota_pool").fetchone() == (1,)


async def test_unlimited_bypasses_empty_pool_without_owner_or_spam_privileges(cfg, clock):
    attempts = []

    def provider(req):
        attempts.append(req)
        return completion(14500, 100)

    group = QUESTION.peer
    direct = replace(group, group=None)
    cfg.access.unlimited_users = [group.user]
    cfg.openai.image_model = "image"
    cfg.openai.image_owner_groups = [group.group]
    assert not direct.can_draw(cfg) and not group.can_draw(cfg)
    async with running(cfg, provider) as (app, channel):

        async def ask(peer, body):
            mid = f"m{len(channel.messages)}"
            app.submit(Message(peer, mid, body))
            await app.drain()
            return channel.answer(mid)[0]

        app.quotas.set_plan("2027-01-11", "0")
        assert "共享" in await ask(Peer("123", "visitor", "g1"), "普通请求")
        assert "不能使用" in await ask(direct, "/a quota set 2027-01-11 999")
        assert "不能使用" in await ask(direct, "/a id")
        assert "不占用" in await ask(direct, "/a quota")
        for peer in (group, OTHER, direct):
            assert "收到" == await ask(peer, "正常提问")
        assert not app.store.db.execute("SELECT 1 FROM quota_usage").fetchone()
        assert not app.store.db.execute("SELECT 1 FROM quota_pool").fetchone()
        cfg.chat.max_per_minute = 1
        app.submit(Message(OTHER, "limited", "继续提问"))
        await app.drain()
        assert len(attempts) == 3 and all(mid != "limited" for mid, _ in channel.messages)
        cfg.access.ignored_users.append(group.user)
        assert not group.allowed(cfg.access)


def test_remaining_balance_starts_now_preserves_rolling_spend_and_never_refills_on_replay(
    ledger, clock, cfg
):
    # 31 active accounts. The last two QQ IDs have the same confirmed association.
    for i in range(30):
        book(sender(ledger, f"member{i}"), 10_000_000)
    book(sender(ledger, "one", union_key=b"same"), 10_000_000)
    book(sender(ledger, "two", "g2", union_key=b"same"), 10_000_000)
    before = ledger.db.execute("SELECT * FROM quota_usage").fetchall()
    view = ledger.set_plan("2027-01-11", "26.64")
    assert "31 人" in view and "20 天" in view
    assert "$26.64" in view and "$2.664" in view and "$1.1988" in view
    assert "预留" in view
    assert before == ledger.db.execute("SELECT * FROM quota_usage").fetchall()
    account = sender(ledger, "one", None, union_key=b"same")
    short, week = account.windows(clock.now)
    assert (short.cap, week.cap) == (160_000_000, 270_000_000)
    assert short.remaining == 140_000_000 and week.remaining == 250_000_000
    assert "当前可用 $1.1988" in private(ledger)
    book(account, 40_000_000)
    assert "当前可用 $1.1588" in private(ledger)
    with closing(Store(cfg.database, 10, 1000)) as second:
        same = Quotas(cfg, second.db)
        assert "未重复" in same.set_plan("2027-01-11", "26.6400")
        assert "当前可用 $1.1588" in private(same)
        assert "本期剩余 $23.9360" in private(same)
        assert "当前可用 $1.1588" in private(ledger)
    clock.now = midnight("2026-12-23")
    assert "当前可用 $2.3576" in private(ledger)
    assert "未重复" in ledger.set_plan("2027-01-11", "26.64")
    assert "当前可用 $2.3576" in private(ledger)
    assert "当前可用 $0.9000" in ledger.set_plan("2027-01-11", "19")
    assert account.windows(clock.now)[0].remaining == account.windows(clock.now)[0].cap - 60_000_000


@pytest.mark.parametrize(
    "price", ["hello", "nan", "-1", "1e3", "0.0000001", "1000001", "1.2.3", "1,000", "True", ""]
)
def test_invalid_balance_does_not_change_the_active_plan(ledger, clock, price):
    ledger.set_plan("2027-01-11", "26.64")
    first = private(ledger)
    with pytest.raises(ValueError):
        ledger.set_plan("2027-01-11", price)
    assert private(ledger) == first


@pytest.mark.parametrize(
    "day", ["2026-12-22", "2026-12-01", "2027-02-29", "11", "20270111", "no-date"]
)
def test_invalid_deadline_does_not_change_the_existing_budget(ledger, clock, day):
    first = private(ledger)
    with pytest.raises(ValueError):
        ledger.set_plan(day, "26.64")
    assert private(ledger) == first


def test_inflight_at_snapshot_counts_once_and_settles_after_update(ledger, clock):
    acc = sender(ledger, "actor")
    book(acc, 20_000_000)
    index, held = acc.reserve(Estimate(90_000_000))
    assert held == 90_000_000
    clock.now += 1
    view = ledger.set_plan("2027-01-11", "20")
    assert "处理中 $0.0900" in view and "当前可用 $0.8100" in view
    acc.settle(index, 50_000_000)
    assert "当前可用 $0.8500" in private(ledger)
    assert "本期剩余 $17.9500" in private(ledger)
    index, _ = acc.reserve(Estimate(10_000_000))
    assert "当前可用 $0.8400" in private(ledger)
    clock.now += HOLD
    assert "当前可用 $0.8500" in private(ledger)


def test_personal_time_windows_never_reset_at_total_budget_boundary(ledger, clock):
    ledger.set_plan("2027-01-11", "26.64")
    clock.now = midnight("2027-01-01")
    assert "$26.64" in private(ledger)
    assert "本期已开放 $13.1868" in private(ledger)
    clock.now = midnight("2027-01-11") - 1
    assert "本期已开放 $23.9760" in private(ledger)
    actor = sender(ledger, "active")
    book(actor, 50_000_000)
    reservation, _ = actor.reserve(Estimate(20_000_000))
    clock.now += 1
    actor.settle(reservation, 20_000_000)
    view = private(ledger)
    assert "$26.64" not in view and "自动分配" not in view
    assert "$20" in view and "2027-02-11" in view
    assert "当前可用 $0.5806" in view and "已用 $0.0000" in view
    assert [w.remaining for w in actor.windows(clock.now)] == [50_000_000, 130_000_000]
    clock.now += 1
    assert "自动分配" in ledger.set_plan("2027-02-11", "26.64")
    assert "已用 $0.0000" in private(ledger)


def test_partial_days_tiny_balances_and_incorrect_config(ledger, cfg, clock):
    assert "1 天" in ledger.set_plan("2026-12-23", "0.000001")
    account = sender(ledger, "one")
    short, week = account.windows(clock.now)
    assert 0 < short.cap <= week.cap <= 900
    assert account.available(clock.now, 1) <= 900
    with pytest.raises(QuotaExceeded):
        account.available(clock.now, 1_000)
    cfg.quota.enabled = False
    with pytest.raises(ValueError, match="未启用"):
        ledger.set_plan("2027-01-11", "26.64")
    assert ledger.account(QUESTION) is None
    cfg.quota.enabled = True
    assert account.available(clock.now, 1) <= 900


def test_registering_empty_balance_safely_pauses_ordinary_calls(ledger, clock):
    answer = ledger.set_plan("2027-01-11", "0.00")
    assert "余额为 0" in answer
    assert "5 小时剩余 0%" in ledger.status(QUESTION)
    assert "$" not in ledger.status(QUESTION)
    with pytest.raises(QuotaExceeded, match="共享"):
        ledger.account(QUESTION).reserve(Estimate(1))
    assert not ledger.db.execute("SELECT 1 FROM quota_usage").fetchone()
    assert ledger.account(replace(QUESTION, peer=OWNER)) is None
    assert "没有 5 小时" in private(ledger)
    ledger.set_plan("2027-01-11", "19")
    assert ledger.account(QUESTION).available(clock.now, 1) > 0


async def test_failed_set_does_not_disconnect_the_gateway_or_print_database_errors(cfg, clock):
    async with running(cfg, lambda req: completion(100, 10)) as (app, channel):
        app.quotas.set_plan("2027-01-11", "26.64")
        with app.store.db as db:
            db.execute("""CREATE TRIGGER prevent_set BEFORE INSERT ON quota_plans
                BEGIN SELECT RAISE(ABORT,'internal-detail'); END""")
        app.submit(Message(OWNER, "refused", "/a quota set 2027-01-11 2"))
        await app.drain()
        assert (
            "设置失败" in channel.answer("refused")[0]
            and "internal-detail" not in channel.answer("refused")[0]
        )
        app.submit(Message(OWNER, "status", "/a quota"))
        await app.drain()
        assert "$26.64" in channel.answer("status")[0]


def test_assignment_is_transactional_and_locked_requests_never_reopen_credit(ledger, clock):
    initial = ledger.set_plan("2027-01-11", "26.64")
    with ledger.db:
        ledger.db.execute("""CREATE TRIGGER prevent_new BEFORE INSERT ON quota_plans
             BEGIN SELECT RAISE(ABORT, 'simulated'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        ledger.set_plan("2027-01-11", "5")
    assert initial.splitlines()[1:] == private(ledger).splitlines()[1:]
    assert not ledger.db.in_transaction


def test_budget_per_app_old_connections_and_cleanup_does_not_reissue(ledger, clock, cfg):
    with closing(Store(cfg.database, 10, 1000)) as second:
        live = Quotas(cfg, second.db)
        guest = sender(live, "guest")
        foreign = live.account(replace(QUESTION, peer=Peer("987", "guest", "g1")))
        ledger.set_plan("2027-02-11", "51")
        assert foreign.windows(clock.now)[0].cap == 120_000_000
        assert "当前可用 $0.9000" in private(live)
        book(guest, 70_000_000)
        assert "已用 $0.0700" in private(ledger)
        clock.now += 35 * 86400
        second.accept("key", "id")
        assert second.db.execute("SELECT count(*) FROM quota_usage").fetchone() == (0,)
        assert "已用 $0.0700" in private(ledger)
        assert "本期剩余 $45.8300" in private(ledger)


def test_without_legacy_shared_pool_enables_hold_across_instances(ledger, clock, cfg):
    cfg.quota.shared = None
    ledger.set_plan("2027-01-11", "10")
    assert "当前可用 $0.4500" in private(ledger)
    for i in range(15):
        book(sender(ledger, f"guest{i}"), 30_000_000)
    with pytest.raises(QuotaExceeded, match="共享"):
        sender(ledger, "guest99").available(clock.now, 1)
    assert ledger.account(replace(QUESTION, peer=OWNER)) is None
    assert "没有 5 小时" in private(ledger)


async def test_owner_can_set_in_private_but_group_queries_stay_redacted(cfg, clock):
    calls = []

    def provider(req):
        calls.append(req)
        return completion(100, 10)

    async with running(cfg, provider) as (app, channel):

        async def send(peer, arg, **changes):
            mid = f"m{len(channel.messages)}"
            app.submit(Message(peer, mid, "/a quota" + arg, **changes))
            await app.drain()
            return channel.answer(mid)[0]

        option = " set 2027-01-11 26.64"
        for peer in (OTHER, replace(OTHER, group=None), replace(OWNER, group="g1")):
            assert "$26.64" not in await send(peer, option)
        assert "$26.64" not in await send(OWNER, option, body_kind="reply", quote="hello")
        assert "$26.64" not in await send(OWNER, "")
        assert "$26.64" in await send(OWNER, option)
        assert "2027-01-11" in await send(OWNER, "")
        for peer in (OTHER, replace(OWNER, group="g1")):
            answer = await send(peer, "")
            assert "100%" in answer and "$" not in answer and "主人" not in answer
        assert "$26.64" not in await send(replace(OTHER, group=None), "")
        assert not calls


def test_cli_initial_set_protects_default_home_and_only_initializes_quota(tmp_path):
    until = (datetime.now(budget.BEIJING).date() + timedelta(days=20)).isoformat()
    args = ("quota", "set", until, "30.00")
    env = {"QQ_BOT_ID": "123", "KASUMI_HOME": ""}
    home = tmp_path / ".kasumi"
    assert cli(tmp_path, "--check", *args, env=env).returncode == 0
    assert not home.exists()
    assert cli(tmp_path, *args, env=env).returncode == 0
    assert (home / ".gitignore").read_text().strip() == "*"
    with closing(sqlite3.connect(home / "state/kasumi.sqlite3")) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        assert "quota_plans" in tables and tables <= {
            "quota_plans",
            "quota_pool",
            "quota_links",
            "quota_usage",
            "sqlite_sequence",
        }


def test_preview_on_prefeature_database_stays_read_only_and_matches_saved_limits(
    ledger, cfg, clock
):
    for i in range(30):
        book(sender(ledger, f"example{i}"), 1_000_000)
    ledger.db.execute("DROP TABLE quota_plans")
    before = cfg.database.read_bytes()
    proposal = budget.parse_plan("2027-01-11", "30.00", clock.now)
    preview = quota.inspect_plan(cfg, proposal=proposal)
    assert preview.active == 30 and preview.caps() == (190_000_000, 320_000_000)
    assert preview.available == 1_350_000_000
    assert cfg.database.read_bytes() == before
    with closing(Store(cfg.database, 10, 1000)) as upgraded:
        assert preview.describe() in Quotas(cfg, upgraded.db).set_plan("2027-01-11", "30")


def test_cli_and_qq_use_same_live_plan_no_secrets_or_gateway(tmp_path):
    env = {"QQ_BOT_ID": "123"}
    until = (datetime.now(budget.BEIJING).date() + timedelta(days=20)).isoformat()
    db = tmp_path / "state" / "state" / "kasumi.sqlite3"
    invalid = cli(tmp_path, "quota", "set", until, "e-1", env=env)
    assert invalid.returncode == 2 and not db.exists() and "美元" in invalid.stderr
    args = ("quota", "set", until, "26.64")
    preview = cli(tmp_path, "--check", *args, env=env)
    assert not db.exists()
    assert preview.returncode == 0 and "未写入" in preview.stdout
    assert "$1.1988" in preview.stdout
    assert cli(tmp_path, *args).returncode == 2 and not db.exists()
    run = cli(tmp_path, *args, env=env)
    assert run.returncode == 0 and "$26.64" in run.stdout and until in run.stdout
    assert db.stat().st_mode & 0o077 == 0
    before = db.read_bytes()
    assert cli(tmp_path, "quota", env=env).returncode == 0
    check = cli(
        tmp_path, "--check", env=env | {"OPENAI_API_KEY": "private", "QQ_BOT_SECRET": "hide"}
    )
    assert "自动分配" in check.stdout and "$26.64" in check.stdout
    assert "hide" not in check.stdout + check.stderr and db.read_bytes() == before
    with closing(Store(db, 10, 1000)) as store:
        live = Quotas(settings(tmp_path / "state"), store.db)
        assert "$26.64" in private(live)
        book(sender(live, "guest"), 50_000_000)
        assert "当前可用 $1.1488" in cli(tmp_path, "quota", env=env).stdout
        assert "未重复" in cli(tmp_path, *args, env=env).stdout
        assert "当前可用 $1.1488" in private(live)
        assert "自动分配" in cli(tmp_path, "quota", "set", until, "10", env=env).stdout
        assert "当前可用 $0.4500" in private(live)


async def test_paid_call_path_uses_calculated_windows_across_rooms_and_exempts_owner(cfg, clock):
    attempts = []

    def adapter(req):
        attempts.append(req)
        return completion(14500, 100)

    async with running(cfg, adapter) as (app, channel):

        async def ask(peer, body="你好"):
            mid = "m" + str(len(channel.messages))
            app.submit(Message(peer, mid, body))
            await app.drain()
            return channel.answer(mid)[0]

        for i in range(31):
            book(sender(app.quotas, f"user{i}"), 1_000_000)
        await ask(OWNER, "/a quota set 2027-01-11 26.64")
        assert await ask(QUESTION.peer) == "收到"
        # $0.04 is left for a short question, too little for this long input.
        long_text = "材料" * 3000
        assert "5 小时" in await ask(OTHER, long_text) and len(attempts) == 1
        assert "25%" in await ask(OTHER, "/a quota")
        assert await ask(replace(OWNER, group="g1")) == "收到"
        assert "已用 $0.1200" in await ask(OWNER, "/a quota")
        clock.now += FIVE_HOURS
        assert await ask(replace(OTHER, group=None)) == "收到"
        clock.now += FIVE_HOURS
        assert "7 天" in await ask(QUESTION.peer, long_text)
        assert len(attempts) == 3
        assert "已用 $0.2400" in await ask(OWNER, "/a quota")
        # Deliberately overrun a small reservation. Only the actual cost sticks.
        outsider = Peer("123", "other-guest", "g2")
        book(sender(app.quotas, outsider.user), 110_000_000)
        assert "收到" == await ask(outsider)
        assert "5 小时剩余 0%" in await ask(outsider, "/a quota")
        assert "已用 $0.4700" in await ask(OWNER, "/a quota")
        assert "5 小时" in await ask(outsider) and len(attempts) == 4


async def test_qq_budget_instructions_are_local_and_never_archived_verbatim(tmp_path, clock):
    async with server(tmp_path, Management(), history=HistoryOptions(record_all=True)) as (
        send,
        calls,
        app,
        gw,
        _,
    ):
        app.config.qq.full_groups = ["g1"]
        gw._dispatch(ambient("/a quota set 2027-01-11 99.62"))
        await app.drain()
        assert not calls
        assert "不能设置" in await send("/a quota set 2027-01-11 99.62", QUESTION.peer)
        assert "$26.64" in await send("/a quota set 2027-01-11 26.64")
        assert not app.model.prompts
        assert all(
            "$" not in text and "26.64" not in text and "99.62" not in text
            for _, text, _ in history(app)
        )
        assert not app.store.db.execute("SELECT 1 FROM quota_usage").fetchone()


def test_replace_plan_uses_only_recent_paying_accounts_and_deduplicates_repeated_calls(
    ledger, clock
):
    for i in range(12):
        book(sender(ledger, f"expired{i}"), 10_000_000)
    clock.now += WEEK
    one = sender(ledger, "active")
    book(one, 10_000_000)
    book(sender(ledger, "active", None), 20_000_000)
    book(ledger.account(replace(QUESTION, peer=Peer("other", "id"))), 10_000_000)
    sender(ledger, "pending").reserve(Estimate(10_000_000))
    result = ledger.set_plan("2027-01-11", "13.00")
    assert "活跃 1 人" in result and "处理中 $0.0100" in result
    assert "已用 $0.0000" in result and "当前可用 $0.8900" in result
    assert "当前可用 $0.8900" in private(ledger)


def test_rolling_entries_expire_exactly_and_overage_does_not_leak_across_reservations(
    cfg, ledger, clock
):
    ledger.set_plan("2027-01-11", "20")
    one = sender(ledger, "person")
    short, week = one.windows(clock.now)
    book(one, short.cap)
    with pytest.raises(QuotaExceeded, match="5 小时"):
        sender(ledger, "person", "g2").available(clock.now, 1)
    clock.now += FIVE_HOURS
    book(one, week.cap - short.cap)
    with pytest.raises(QuotaExceeded, match="7 天"):
        sender(ledger, "person", None).available(clock.now, 1)
    clock.now += WEEK - FIVE_HOURS
    assert one.windows(clock.now)[1].remaining == short.cap
    with closing(Store(cfg.database, 10, 1000)) as store:
        other = Quotas(cfg, store.db)
        other.db.execute("""CREATE TRIGGER abort_charge BEFORE INSERT ON quota_pool
            BEGIN SELECT RAISE(ABORT,'simulated'); END""")
        before = private(ledger)
        with pytest.raises(sqlite3.IntegrityError):
            book(sender(other, "visitor"), 1_000_000)
        assert before == private(ledger)
        assert sender(ledger, "visitor").windows(clock.now)[0].remaining == short.cap
