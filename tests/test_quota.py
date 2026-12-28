"""Rolling spend, identity and provider accounting without QQ or paid requests."""

import asyncio
import json
import logging
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from test_audio import wav
from test_drawing import picture_result
from test_engine import ALICE, BOB, GROUP, LocalChat
from test_generation_limits import stopped
from test_model_logging import usage
from test_runtime import request, response
from test_streams import chunk, events, sse
from test_tools import outgoing
from test_web_search import result as web_result

from kasumi.channels.elements import decode
from kasumi.config import QQ, Access, Chat, ConfigError, OpenAI, Quota, Settings, load
from kasumi.core import quota
from kasumi.core.commands import DENIED_NOTICE
from kasumi.core.conversation import Message, Peer
from kasumi.core.drawing import Drawing
from kasumi.core.engine import Engine
from kasumi.core.quota import FIVE_HOURS, HOLD, WEEK, QuotaExceeded, Quotas
from kasumi.core.sessions import Store
from kasumi.runtime.openai import Runtime
from kasumi.runtime.pricing import SEARCH, USD, Estimate, cost, estimate
from kasumi.runtime.usage import token_counts

MODEL = "gpt-6.3-astra"
OTHER = Peer("123", "alice", "g2")
OWNER = Peer("123", "private-owner")
QUESTION = Message(GROUP, "private-msg", "private-question")


@pytest.fixture
def clock(monkeypatch):
    value = SimpleNamespace(now=1_800_000_000)
    monkeypatch.setattr(quota, "time", SimpleNamespace(time=lambda: value.now))
    return value


def settings(directory, **options):
    return Settings(
        home=directory,
        qq=QQ(app_id="123"),
        chat=Chat(debounce_ms=0, media_debounce_ms=0),
        access=Access(owners=[OWNER.user]),
        openai=OpenAI(api_key="private", model=MODEL, max_output_tokens=4096),
        **options,
    )


def book(account, amount):
    number, held = account.reserve(Estimate(amount))
    assert amount == held
    account.settle(number, amount)


def balance(account, clock):
    return tuple(w.remaining for w in account.windows(clock.now))


def test_config_default_override_and_invalid_amounts(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert load(env={}).quota == Quota(enabled=True, five_hour_usd=0.50, weekly_usd=2.50)
    path = tmp_path / "kasumi.toml"
    path.write_text("[quota]\nenabled=false\nfive_hour_usd=0.25\nweekly_usd=2")
    assert load(env={}).quota == Quota(enabled=False, five_hour_usd=0.25, weekly_usd=2)
    for invalid in ("0", "-1", "nan", "inf", "0.0000001", "true", '"1"'):
        path.write_text(f"[quota]\nweekly_usd={invalid}")
        with pytest.raises(ConfigError, match="quota.weekly_usd"):
            load(env={})


def test_standard_pricing_writes_are_disjoint_reasoning_and_search_count_once():
    # OpenAI's 12k input example. 1k ordinary, 4k reads, two write lifetimes.
    row = token_counts(
        {
            "input_tokens": 12000,
            "input_tokens_details": {
                "cached_tokens": 4000,
                "cache_write_tokens": 7000,
                "cache_write_tokens_details": {"ttl_30m_tokens": 2000, "ttl_12h_tokens": 5000},
            },
            "output_tokens": 100,
            "output_tokens_details": {"reasoning_tokens": 80},
        }
    )
    assert (
        cost(MODEL, row, 2)
        == 8_000_000 + 1_600_000 + 20_000_000 + 100_000_000 + 4_000_000 + 2 * SEARCH
    )
    assert cost(MODEL, {"input_tokens": 30, "cache_write_tokens": 20}) == 280_000
    assert cost(MODEL, {"input_tokens": 5, "cached_tokens": 9}) == 40_000
    assert cost(MODEL, {"input_tokens": 272_000}) == 272_000 * 8000
    assert (
        cost(MODEL + "-2026-12-02", {"input_tokens": 272_001, "output_tokens": 1})
        == 272_001 * 16000 + 60000
    )
    assert (
        cost("gpt-5.4-mini", token_counts(usage("chat_completions"))) == 7 * 750 + 5 * 75 + 8 * 4500
    )
    assert cost("third-party", row) == cost(MODEL, row)


def test_shared_identity_survives_clearing_and_database_reopen(tmp_path, clock):
    cfg = settings(tmp_path)
    with closing(Store(cfg.database, 2, 500)) as store:
        quotas = Quotas(cfg, store.db)
        account = quotas.account(QUESTION)
        book(account, USD // 2)
        store.clear(GROUP.key)
        assert not store.db.in_transaction
    with closing(Store(cfg.database, 2, 500)) as store:
        quotas = Quotas(cfg, store.db)
        for sender in (ALICE, GROUP, OTHER):
            with pytest.raises(QuotaExceeded, match="5 小时"):
                with quotas.scope(replace(QUESTION, peer=sender)):
                    pytest.fail("changing chats must not reset the budget")
        for peer in (BOB, Peer("999", ALICE.user), Peer("123", "terminal")):
            assert balance(quotas.account(replace(QUESTION, peer=peer)), clock)[0] == USD // 2
        assert "0%" in quotas.status(replace(QUESTION, peer=ALICE))
        cfg.quota.enabled = False
        assert not quotas.account(QUESTION)
        cfg.quota.enabled = True
        assert balance(quotas.account(QUESTION), clock)[0] == 0


def test_qq_sender_association_can_link_aliases_but_never_grants_owner(tmp_path, clock):
    def event(user, link):
        return decode(
            "123",
            {
                "op": 0,
                "t": "C2C_MESSAGE_CREATE",
                "d": {
                    "author": {"user_openid": user, "union_openid": link},
                    "id": "msg",
                    "content": "你好",
                },
            },
        )

    cfg = settings(tmp_path)
    with closing(Store(cfg.database, 1, 500)) as store:
        quotas = Quotas(cfg, store.db)
        book(quotas.account(QUESTION), USD // 2)
        assert quotas.account(event(OWNER.user, "linked")) is None
        assert quotas.account(event(ALICE.user, "linked")) is not None
        assert balance(quotas.account(event("other", "linked")), clock)[0] == 0
        assert balance(quotas.account(event("other", None)), clock)[0] == 0
        assert balance(quotas.account(event("other", "conflicting")), clock)[0] == USD // 2
        assert balance(quotas.account(event("other", "linked")), clock)[0] == USD // 2
        assert balance(quotas.account(QUESTION), clock)[0] == 0
        fake = replace(QUESTION, peer=Peer("999", OWNER.user), sender=OWNER.user, role="owner")
        assert quotas.account(fake) is not None
        assert quotas.account(replace(QUESTION, peer=Peer("terminal", "local"))) is None
        assert "private-question" not in repr(quotas.account(QUESTION))


def test_both_sliding_windows_wait_for_enough_spend_to_expire(tmp_path, clock):
    cfg = settings(tmp_path, quota=Quota(five_hour_usd=0.5, weekly_usd=0.8))
    with closing(Store(cfg.database, 1, 500)) as store:
        quotas = Quotas(cfg, store.db)
        account = quotas.account(QUESTION)
        start = clock.now
        book(account, 100_000_000)
        clock.now += 3600
        book(account, 200_000_000)
        clock.now = start + FIVE_HOURS - 1
        assert balance(account, clock) == (200_000_000, 500_000_000)
        clock.now += 1
        assert balance(account, clock) == (300_000_000, 500_000_000)
        clock.now += 3600
        book(account, 500_000_000)
        # Both windows are full. The first expired row won't free enough.
        with pytest.raises(QuotaExceeded, match="5 小时和 7 天.*6天19小时"):
            book(account, 250_000_000)
        clock.now = start + WEEK
        assert balance(account, clock) == (500_000_000, 100_000_000)
        with pytest.raises(QuotaExceeded, match="7 天.*1小时"):
            book(account, 250_000_000)
        clock.now += 3600
        book(account, 250_000_000)
        assert balance(account, clock) == (250_000_000, 50_000_000)


def test_concurrent_database_connections_and_stale_reservations(tmp_path, clock):
    cfg = settings(tmp_path)
    with closing(Store(cfg.database, 1, 500)) as a, closing(Store(cfg.database, 1, 500)) as b:
        first = Quotas(cfg, a.db).account(QUESTION)
        second = Quotas(cfg, b.db).account(replace(QUESTION, peer=OTHER))
        number, _ = first.reserve(Estimate(USD // 2))
        assert not a.db.in_transaction
        with pytest.raises(QuotaExceeded, match="正在占用"):
            second.reserve(Estimate(1))
        assert not b.db.in_transaction
        clock.now += HOLD - 1
        assert balance(second, clock)[0] == 0
        clock.now += 1
        assert balance(second, clock)[0] == USD // 2
        book(second, 50000)
        first.settle(number, 0)
        assert balance(first, clock)[0] == USD // 2 - 50000


def completion(inp=60_000, out=500):
    return httpx.Response(
        200,
        json={
            **response("收到"),
            "usage": {"input_tokens": inp, "output_tokens": out, "total_tokens": inp + out},
        },
    )


@asynccontextmanager
async def running(cfg, handler):
    channel = LocalChat()
    async with Runtime(cfg.openai, transport=httpx.MockTransport(handler)) as model:
        with closing(Store(cfg.database, 16, 18_000)) as store:
            app = Engine(cfg, store, model, channel)
            try:
                async with asyncio.timeout(10):
                    yield app, channel
            finally:
                await app.close()


async def test_engine_cross_group_qq_commands_privacy_owner_and_no_history_on_denial(
    tmp_path, caplog
):
    caplog.set_level(logging.INFO, logger="kasumi")
    cfg = settings(tmp_path)
    requests = []

    def provider(req):
        requests.append(json.loads(req.content))
        return completion()

    async with running(cfg, provider) as (app, channel):

        async def ask(peer, body, **kwargs):
            mid = f"m{len(channel.messages)}"
            app.submit(Message(peer, mid, body, **kwargs))
            await app.drain()
            return channel.answer(mid)[0]

        group_owner = replace(OWNER, group=GROUP.group)
        group_status = await ask(OTHER, "/a quota")
        assert await ask(group_owner, "/a limit") == group_status
        assert "主人" not in group_status and "$" not in group_status
        assert "5 小时剩余 100%" in group_status and "7 天剩余 100%" in group_status
        assert await ask(GROUP, "private-text") == "收到"
        public = await ask(OTHER, "/a quota")
        assert "5 小时剩余 0%" in public and "7 天剩余 80%" in public
        assert "后开始恢复" in public and "$" not in public
        assert "5 小时" in await ask(OTHER, "试试", images=("ok",), sender=OWNER.user, role="owner")
        assert not channel.downloaded
        assert "剩余 0%" in await ask(ALICE, "/a 额度")
        assert "7 天剩余 80%" in await ask(ALICE, "/a quota")
        assert "5 小时" in await ask(ALICE, "普通问题")
        for body in (
            "/a quota bob",
            "/a clear confirm",
            "/a new 另一个问题",
            "/a queue 问题",
            "/a fork 问题",
            "/a stop 问题",
        ):
            assert await ask(ALICE, body) == DENIED_NOTICE
        assert await ask(GROUP, "/a clear confirm") == DENIED_NOTICE
        assert app.store.history(GROUP.key, app.store.active(GROUP.key))
        assert len(requests) == 1 and not app.failed_turns
        assert not app.store.history(ALICE.key, app.store.active(ALICE.key))
        assert await ask(BOB, "另一个人") == "收到"
        cfg.chat.max_per_minute = 1
        for peer in (OWNER, group_owner, OWNER, group_owner):
            assert await ask(peer, "主人自己的问题") == "收到"
        assert "没有" in await ask(OWNER, "/a quota")
        assert len(requests) == 6
        assert app.store.db.execute("SELECT count(*) FROM quota_usage").fetchone() == (2,)
        assert "private-" not in caplog.text and "个人额度结算" in caplog.text


async def test_exact_rolling_release_and_independent_weekly_gate_in_engine(tmp_path, clock):
    cfg = settings(tmp_path, quota=Quota(five_hour_usd=0.50, weekly_usd=1.00))
    calls = []

    def handler(req):
        calls.append(req)
        return completion()

    async with running(cfg, handler) as (app, channel):
        start = clock.now
        for i, (delay, expected) in enumerate(
            (
                (0, "收到"),
                (FIVE_HOURS - 1, "5 小时"),
                (FIVE_HOURS, "收到"),
                (FIVE_HOURS * 2, "7 天"),
                (WEEK - 1, "7 天"),
                (WEEK, "收到"),
            )
        ):
            clock.now = start + delay
            app.submit(Message(ALICE if i % 2 else GROUP, str(i), f"提问{i}"))
            await app.drain()
            assert expected in channel.answer(str(i))[0]
        assert len(calls) == 3


async def test_budget_in_flight_is_visible_across_groups_and_cancel_releases_it(tmp_path):
    cfg = settings(tmp_path, quota=Quota(five_hour_usd=0.16))
    started = asyncio.Event()
    calls = []

    async def handler(req):
        calls.append(json.loads(req.content))
        if len(calls) == 1:
            started.set()
            await asyncio.Event().wait()
        return completion(1000, 100)

    async with running(cfg, handler) as (app, channel):
        app.submit(QUESTION)
        await started.wait()
        assert 256 <= calls[0]["max_output_tokens"] < 4096
        app.submit(Message(OTHER, "blocked", "并行问题"))
        await channel.wait_for(1)
        assert "占用" in channel.answer("blocked")[0] and len(calls) == 1
        app.submit(Message(BOB, "independent", "另一个人"))
        await channel.wait_for(2)
        assert channel.answer("independent") == ["收到"]
        app.submit(Message(GROUP, "stop", "/a stop"))
        await channel.wait_for(3)
        assert channel.answer("stop") == [DENIED_NOTICE]
        assert app.jobs
        app._stop(GROUP)
        await app.drain()
        app.submit(Message(ALICE, "retry", "重新提问"))
        await app.drain()
        assert channel.answer("retry") == ["收到"] and len(calls) == 3
        assert app.store.db.execute(
            "SELECT sum(pending),sum(amount) FROM quota_usage"
        ).fetchone() == (0, 24_000_000)
    assert quota.current.get() is None


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
async def test_streaming_sdk_charges_reported_usage_with_final_chunk(tmp_path, protocol):
    cfg = settings(tmp_path)
    cfg.openai.protocol = protocol
    cfg.openai.stream = True

    def handler(_):
        data = events(protocol)
        if protocol == "responses":
            data[-1]["response"]["usage"] = usage()
        else:
            data.append({**chunk(), "choices": [], "usage": usage(protocol)})
        return sse(data)

    async with running(cfg, handler) as (app, channel):
        app.submit(QUESTION)
        await app.drain()
        assert channel.answer(QUESTION.id) == ["hello world"]
        assert app.store.db.execute("SELECT amount,pending FROM quota_usage").fetchall() == [
            (7 * 8000 + 5 * 400 + 8 * 40000, 0)
        ]


async def test_reported_searches_writes_and_missing_usage_through_real_sdk(tmp_path):
    cfg = settings(tmp_path)
    cfg.openai.web_search = True
    cfg.openai.web_search_groups = [GROUP.group]
    data = web_result()
    data["usage"] = {
        **usage(),
        "input_tokens_details": {
            "cached_tokens": 5,
            "cache_write_tokens": 6,
            "cache_write_tokens_details": {"ttl_30m_tokens": 2, "ttl_12h_tokens": 4},
        },
    }
    responses = iter((data, response("compat")))

    def handler(req):
        assert any(t["type"] == "web_search" for t in json.loads(req.content)["tools"])
        return httpx.Response(200, json=next(responses))

    async with running(cfg, handler) as (app, channel):
        for i in range(2):
            app.submit(Message(GROUP, str(i), f"问题{i}"))
            await app.drain()
            assert channel.answer(str(i))
        first, second = app.store.db.execute("SELECT amount FROM quota_usage ORDER BY id")
        assert first == (8000 + 5 * 400 + 2 * 10000 + 4 * 20000 + 8 * 40000 + SEARCH,)
        assert second[0] > 0


@pytest.mark.parametrize("stream", [False, True])
async def test_billable_incomplete_response_vs_http_failure_and_rejected_oversize(tmp_path, stream):
    cfg = settings(tmp_path)
    cfg.openai.stream = stream
    data = stopped("incomplete", "max_output_tokens")
    called = []

    def handler(req):
        called.append(True)
        if len(called) == 1:
            return httpx.Response(400, json={"error": {"message": "invalid"}})
        if stream:
            return sse([{"type": "response.incomplete", "response": data, "sequence_number": 1}])
        return httpx.Response(200, json=data)

    async with running(cfg, handler) as (app, channel):
        app.submit(replace(QUESTION, quote="文" * 200_000))
        await app.drain()
        assert "缩短" in channel.answer(QUESTION.id)[0] and not called
        for i in range(2):
            app.submit(Message(ALICE, str(i), "问题"))
            await app.drain()
        assert len(called) == 2
        assert app.store.db.execute("SELECT amount,pending FROM quota_usage").fetchall() == [
            (cost(MODEL, token_counts(data["usage"])), 0)
        ]


@pytest.mark.parametrize("enough", [False, True])
@pytest.mark.parametrize("max_calls", [1, 2])
async def test_each_tool_continuation_reserves_again_and_bills_once(tmp_path, enough, max_calls):
    cfg = settings(tmp_path)
    calls = []

    def provider(req):
        calls.append(req)
        if len(calls) == 1:
            return httpx.Response(
                200,
                json={
                    **outgoing("responses"),
                    "usage": usage() if enough else completion().json()["usage"],
                },
            )
        return completion(300, 100)

    async def invoke(name, args):
        return "local result"

    tools = SimpleNamespace(
        config=SimpleNamespace(max_rounds=2, max_calls=max_calls),
        definitions=lambda: [],
        functions={},
        invoke=invoke,
    )
    async with running(cfg, provider) as (app, _):
        with app.quotas.scope(QUESTION):
            prompt = replace(request(tools=tools), model=MODEL)
            if enough:
                assert await app.model.generate(prompt) == "收到"
                assert (json.loads(calls[-1].content).get("tool_choice") == "none") == (
                    max_calls == 1
                )
                expected = cost(MODEL, token_counts(usage())) + 300 * 8000 + 100 * 40000
            else:
                with pytest.raises(QuotaExceeded, match="5 小时"):
                    await app.model.generate(prompt)
                expected = USD // 2
        assert len(calls) == (2 if enough else 1)
        assert app.store.db.execute(
            "SELECT sum(amount),sum(pending) FROM quota_usage"
        ).fetchone() == (expected, 0)


def test_estimator_counts_attachments_once_and_excludes_base64_size():
    def quote(uri):
        return estimate(
            "生成",
            MODEL,
            {
                "input": [{"role": "user", "content": [{"type": "input_image", "image_url": uri}]}],
                "max_output_tokens": 1000,
            },
        )

    price = quote("data:image/png;base64,AA")
    assert price == quote("x" * 8_000_000)
    assert price.maximum > price.minimum > 2048 * 8000


async def test_merged_caption_keeps_authenticated_association_and_does_not_count_twice(tmp_path):
    cfg = settings(tmp_path)
    cfg.chat.debounce_ms = cfg.chat.media_debounce_ms = 50
    called = []

    def handler(req):
        called.append(req)
        return completion()

    async with running(cfg, handler) as (app, channel):
        app.submit(Message(GROUP, "picture", "", images=("ok",), union_key=b"from-qq"))
        app.submit(Message(GROUP, "caption", "看一下图片"))
        await app.drain()
        app.submit(Message(BOB, "linked", "关联私聊", union_key=b"from-qq"))
        await app.drain()
        assert channel.answer("caption") == ["收到"] and "额度" in channel.answer("linked")[0]
        assert len(called) == 1


async def test_classification_charged_to_followup_sender_at_its_own_rate(tmp_path):
    cfg = settings(tmp_path)
    cfg.openai.router_model = "gpt-5.4-mini"
    ready, done = asyncio.Event(), asyncio.Event()
    names = []

    async def handler(req):
        model = json.loads(req.content)["model"]
        names.append(model)
        if len(names) == 1:
            ready.set()
            await done.wait()
        if model == cfg.openai.router_model:
            done.set()
            return httpx.Response(200, json={**response("queue"), "usage": usage()})
        return completion(1000, 100)

    async with running(cfg, handler) as (app, _):
        app.submit(QUESTION)
        await ready.wait()
        app.submit(Message(GROUP, "follow", "接下来的活动呢"))
        await app.drain()
        assert names == [MODEL, cfg.openai.router_model, MODEL]
        amount = 24_000_000 + cost(cfg.openai.router_model, token_counts(usage()))
        assert app.store.db.execute(
            "SELECT count(DISTINCT account),sum(amount) FROM quota_usage"
        ).fetchone() == (1, amount)


async def test_image_and_transcription_do_not_bypass_chat_spend_or_charge_owner(tmp_path):
    cfg = settings(tmp_path)
    cfg.openai.image_model = "gpt-image-2.6-sunburst"
    cfg.openai.transcription_model = "gpt-4o-transcribe"
    calls = []

    def handler(req):
        calls.append(req.url.path)
        if req.url.path.endswith("/audio/transcriptions"):
            return httpx.Response(
                200, json={"text": "转写", "usage": {"type": "tokens", **usage()}}
            )
        return httpx.Response(200, json=picture_result())

    drawing = Drawing(prompt="底色", size="1024x1024", references=[])
    async with running(cfg, handler) as (app, _):
        with app.quotas.scope(QUESTION):
            await app.model.transcribe(wav(), "wav")
            await app.model.draw(drawing, (), safety_id="local", log_id="#1")
            book(quota.current.get(), 400_000_000)
            with pytest.raises(QuotaExceeded):
                await app.model.draw(drawing, (), safety_id="local", log_id="#2")
        with app.quotas.scope(replace(QUESTION, peer=OWNER)):
            await app.model.draw(drawing, (), safety_id="local", log_id="#3")
        assert len(calls) == 3
        assert app.store.db.execute("SELECT amount FROM quota_usage ORDER BY id").fetchall() == [
            (12 * 6000 + 8 * 10000,),
            (12 * 8000 + 31 * 30000,),
            (400_000_000,),
        ]


async def test_prompt_cache_downgrade_releases_rejected_attempt_before_retry(tmp_path):
    cfg = settings(tmp_path, quota=Quota(five_hour_usd=0.16))
    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        if len(sent) == 1:
            return httpx.Response(
                400, json={"error": {"message": "not available", "param": "prompt_cache_options"}}
            )
        return completion(1000, 100)

    async with running(cfg, handler) as (app, channel):
        app.submit(QUESTION)
        await app.drain()
        assert "prompt_cache_options" in sent[0] and "prompt_cache_options" not in sent[1]
        assert channel.answer(QUESTION.id) == ["收到"]
        assert app.store.db.execute("SELECT amount FROM quota_usage").fetchall() == [(12_000_000,)]
