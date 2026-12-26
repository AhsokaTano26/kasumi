import json
import logging
from dataclasses import replace

import httpx
import pytest
from test_engine import ALICE, GROUP, running
from test_runtime import response
from test_streams import events, sse

from kasumi import metrics
from kasumi.config import Access, ConfigError, OpenAI, PageReader, Settings, Tools, load
from kasumi.core.conversation import Message
from kasumi.core.harness import AgentTurn
from kasumi.runtime import ModelError, Request, cache
from kasumi.runtime.openai import Runtime, _response_input
from kasumi.runtime.usage import ModelLog
from kasumi.tools import Toolbox, lookup

MODEL = "gpt-6.3-astra"
STATIC = "固定指引"


def sample(n=17, **kwargs):
    return replace(
        Request(
            MODEL,
            STATIC + f"\n时间和身份{n}",
            [(f"问{i}。", f"答{i}。") for i in range(max(1, n - 16), n)],
            f"当前{n}",
            context=f"动态背景{n}",
            stable_chars=len(STATIC),
            history_offset=max(0, n - 17),
            cache_scope=b"private-scope",
        ),
        **kwargs,
    )


def layout(req):
    return cache.render(req, _response_input(req)[-1], "")


def test_rolling_window_preserves_every_pair_once_and_appends_until_next_boundary():
    previous = []
    for n in range(1, 90):
        req = sample(n)
        messages, tail, turns = layout(req)
        assert tail == f"时间和身份{n}"
        assert messages[-1] == {"role": "user", "content": req.text}
        assert messages[-2]["content"] == req.context
        core = messages[1 : 2 * turns + 1]
        pairs = [
            (core[i]["content"][0]["text"], core[i + 1]["content"]) for i in range(0, len(core), 2)
        ]
        if n > 17 and req.history_offset % 4 == 1:
            assert len(pairs) == 13
        else:
            assert pairs[: len(previous)] == previous
        previous = pairs
        extra = messages[2 * turns + 1 : -2]
        earlier = []
        if extra:
            assert len(extra) == 1 and extra[0]["role"] == "user"
            label, data = extra[0]["content"].split("\n", 1)
            assert "更早" in label and "资料" in label
            earlier = list(map(tuple, json.loads(data)))
        assert earlier + pairs == req.history and len(earlier) <= 3
        assert json.dumps(messages).count("prompt_cache_breakpoint") == min(4, 1 + turns)


@pytest.mark.parametrize("stream", [False, True])
async def test_real_sdk_retains_only_scoped_diagnostics_and_places_dynamic_data_last(
    stream, caplog
):
    caplog.set_level(logging.INFO, logger="kasumi.runtime.cache")
    records = []

    async def endpoint(request):
        records.append(json.loads(request.content))
        result = response("ok") | {
            "id": f"resp_sensitive_{len(records)}",
            "usage": {
                "input_tokens": 5000,
                "input_tokens_details": {"cached_tokens": 3000, "cache_write_tokens": 10},
            },
            "prompt_cache_diagnostics": {
                "type": "cache_miss",
                "reason": "input_changed",
                "cache_missed_tokens": 200,
                "comparison_reusable_tokens": 3200,
            },
        }
        if stream:
            items = events("responses")
            items[-1]["response"] = result
            return sse(items)
        return httpx.Response(200, json=result)

    cfg = OpenAI(
        api_key="example",
        model=MODEL,
        stream=stream,
        web_search=True,
        reasoning_effort_by_model={MODEL: "low"},
    )
    box = Toolbox(Tools())
    for key in ("z", "a"):
        box.functions[key] = lookup("desc", "stage", None)
    async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as runtime:
        for n, scope in [(18, b"first"), (19, b"second"), (19, b"first")]:
            await runtime.generate(
                sample(
                    n,
                    cache_scope=scope,
                    images=("secret-image",),
                    pdf="secret-pdf",
                    tools=box,
                    web_search=True,
                    concise=True,
                )
            )
    a, other, b = records
    assert all(req.get("text") == {"verbosity": "low"} for req in records)
    assert all(req["reasoning"] == {"effort": "low"} for req in records)
    assert a["prompt_cache_options"] == other["prompt_cache_options"] == {"mode": "explicit"}
    assert b["prompt_cache_options"]["comparison_response_id"] == "resp_sensitive_1"
    assert not b["store"] and "previous_response_id" not in b and "prompt_cache_key" not in b
    assert [t.get("name", t["type"]) for t in b["tools"]] == ["a", "z", "web_search"]
    assert b["instructions"] == "时间和身份19"
    assert b["input"][0]["role"] == "developer"
    assert STATIC in b["input"][0]["content"][0]["text"]
    assert a["input"][0] == b["input"][0]
    assert (
        b["input"][-1]
        == _response_input(sample(19, images=("secret-image",), pdf="secret-pdf"))[-1]
    )
    assert "共同历史消息=26 首差=历史追加" in caplog.text
    assert "diagnostic=cache_miss reason=input_changed" in caplog.text
    assert "comparison_reusable_tokens=3200 cache_missed_tokens=200" in caplog.text
    assert "cached_tokens=3000 cache_write_tokens=10" in caplog.text
    for secret in (
        "resp_sensitive",
        "secret-image",
        "secret-pdf",
        "时间和身份",
        "动态背景",
        "first",
    ):
        assert secret not in caplog.text


@pytest.mark.parametrize(
    "param",
    [
        "prompt_cache_options",
        "input[0].content[0].prompt_cache_breakpoint",
        "prompt_cache_options.comparison_response_id",
        "input",
    ],
)
async def test_rejected_cache_parameter_only_downgrades_the_affected_feature(param):
    calls = []

    async def endpoint(request):
        calls.append(json.loads(request.content))
        if len(calls) == 2:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "param": param,
                        "code": "unsupported_parameter",
                        "message": "unsupported",
                    }
                },
            )
        return httpx.Response(200, json=response("ok"))

    async with Runtime(OpenAI(api_key="key"), transport=httpx.MockTransport(endpoint)) as runtime:
        await runtime.generate(sample(18))
        if param == "input":
            with pytest.raises(ModelError):
                await runtime.generate(sample(19))
            assert len(calls) == 2 and not runtime.cache.disabled
            return
        await runtime.generate(sample(19))
        await runtime.generate(sample(20))
    assert len(calls) == 4
    for c in calls[2:]:
        if "comparison" in param:
            assert c["prompt_cache_options"] == {"mode": "explicit"}
        else:
            assert "prompt_cache_options" not in c
            assert c["input"][0]["role"] == "user" and STATIC in c["instructions"]


def test_compare_hashes_are_bounded_expire_and_do_not_log_remote_values(caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="kasumi.runtime.cache")
    clock = [0.0]
    monkeypatch.setattr(cache.time, "monotonic", lambda: clock[0])
    tracker = cache.PromptCache()

    def begin(i):
        req = sample(4, cache_scope=str(i).encode())
        msgs, _, turns = layout(req)
        return tracker.begin(req, [], None, msgs, turns)

    for i in range(129):
        tracker.finish(
            begin(i),
            {
                "status": "completed",
                "id": "not-valid",
                "prompt_cache_diagnostics": {
                    "type": "private",
                    "reason": "private",
                    "cache_missed_tokens": "private",
                },
            },
            "#2",
        )
    assert "private" not in caplog.text and begin(0).previous is None
    assert begin(128).previous and begin(128).options() == {"mode": "explicit"}
    clock[0] = 1801
    assert begin(128).previous is None
    tracker.finish(begin(1), {"status": "incomplete", "id": "resp_some"}, "-")
    assert not begin(1).previous


async def test_harness_uses_absolute_offset_and_stable_prefix_but_never_crosses_scopes(tmp_path):
    async with running(tmp_path) as (_, app, model, _, store):
        sid = store.active(ALICE.key)
        for n in range(20):
            store.save(ALICE.key, sid, f"q{n}", f"a{n}")
        for peer in (ALICE, ALICE, GROUP):
            msg = Message(peer, "1", "问题")
            await app.harness.ask(AgentTurn(msg, store.active(peer.key), app.config.openai.model))
        a, b, c = model.prompts
        assert a.cache_scope == b.cache_scope != c.cache_scope
        assert a.history_offset == 4 and len(a.history) == 16
        assert a.history_full and b.history_full and not c.history_full
        fixed = a.instructions[: a.stable_chars]
        assert fixed == b.instructions[: b.stable_chars]
        assert "时间为" not in fixed and "当前发言者" not in fixed
        assert "身份只以本轮" in a.instructions[a.stable_chars :]


def test_cache_switches_and_model_support(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert cache.supported(load(env={}).openai, MODEL)
    assert cache.supported(OpenAI(), "gpt-6.2-sol-2026-11-20")
    assert not cache.supported(OpenAI(), "gpt-5.4-mini")
    assert not cache.supported(OpenAI(base_url="https://proxy.test/v1"), MODEL)
    assert not cache.supported(OpenAI(protocol="chat_completions"), MODEL)
    assert not cache.supported(load(env={"KASUMI_PROMPT_CACHE": "0"}).openai, MODEL)
    with pytest.raises(ConfigError):
        load(env={"KASUMI_PROMPT_CACHE": "wrong"})
    assert load(env={}).openai.prompt_cache_prefix_ttl == "auto"
    (tmp_path / "kasumi.toml").write_text('[openai]\nprompt_cache_prefix_ttl = "30m"\n')
    assert load(env={}).openai.prompt_cache_prefix_ttl == "30m"
    assert (
        load(env={"KASUMI_PROMPT_CACHE_PREFIX_TTL": "12h"}).openai.prompt_cache_prefix_ttl == "12h"
    )
    with pytest.raises(ConfigError):
        load(env={"KASUMI_PROMPT_CACHE_PREFIX_TTL": "24h"})


def test_weighted_cache_stats_exclude_incomplete_generations_and_unrelated_calls():
    stats = metrics.Counters()
    with metrics.track(stats):
        for kind, rows in [
            ("生成", [(100, 0, 80)]),
            ("生成", [(800, 400, 10), (100, 100, 0)]),
            ("生成", [(30, 20, 9), (100, None, None)]),
            ("生成", [(100, 101, 1)]),
            ("分类", [(100, 0, 0)]),
        ]:
            with ModelLog(kind, MODEL) as log:
                for inp, cached, write in rows:
                    with log.measure():
                        log.observe(
                            {
                                "usage": {
                                    "input_tokens": inp,
                                    "input_tokens_details": {
                                        "cached_tokens": cached,
                                        "cache_write_tokens": write,
                                    },
                                }
                            }
                        )
        with pytest.raises(TimeoutError), ModelLog("生成", MODEL) as log:
            log.rounds.append({"input_tokens": 30, "cached_tokens": 30})
            raise TimeoutError
    assert stats.cache_records == 2 and stats.write_records == 2 and stats.cache_written == 90
    assert metrics.cache_label(stats.snapshot()) == "缓存命中 50.0%  读取 500 / 1,000"
    assert metrics.cache_label({}) == "缓存命中 –"


async def test_followup_preserves_markers_without_comparing_or_replaying_a_completed_tool():
    records, calls = [], []

    async def read(query):
        calls.append(query)
        return "document"

    async def endpoint(request):
        records.append(json.loads(request.content))
        if len(records) == 2:
            return httpx.Response(
                200,
                json=response()
                | {
                    "output": [
                        {
                            "type": "function_call",
                            "arguments": '{"query":"a"}',
                            "call_id": "abc",
                            "name": "read",
                        }
                    ]
                },
            )
        if len(records) == 3:
            return httpx.Response(
                400, json={"error": {"param": "prompt_cache_options", "message": "no"}}
            )
        return httpx.Response(200, json=response("ok"))

    box = Toolbox(Tools())
    box.functions["read"] = lookup("read", "read", read)
    async with Runtime(OpenAI(api_key="key"), transport=httpx.MockTransport(endpoint)) as runtime:
        await runtime.generate(sample(18, tools=box))
        with pytest.raises(ModelError):
            await runtime.generate(sample(19, tools=box))
    assert calls == ["a"] and len(records) == 3
    assert "comparison_response_id" in records[1]["prompt_cache_options"]
    assert records[2]["prompt_cache_options"] == {"mode": "explicit"}
    assert records[2]["input"][:-2] == records[1]["input"]
    assert records[2]["input"][-1]["output"] == "document"


async def test_restricted_draw_preserves_other_tools_and_permissions_across_a_continuation():
    records, calls = [], []

    async def read(query):
        calls.append(query)
        return "document"

    async def endpoint(req):
        records.append(json.loads(req.content))
        if len(records) == 1:
            call = {
                "type": "function_call",
                "name": "read",
                "call_id": "read_once",
                "arguments": '{"query":"example"}',
            }
            return httpx.Response(200, json=response() | {"output": [call]})
        return httpx.Response(200, json=response("ok"))

    box = Toolbox(Tools())
    box.functions["read"] = lookup("read", "read", read)
    config = OpenAI(api_key="example", web_search=True)
    async with Runtime(config, transport=httpx.MockTransport(endpoint)) as runtime:
        result = await runtime.generate(sample(4, drawing_blocked=True, tools=box, web_search=True))
    assert result == "ok" and calls == ["example"]
    first, continued = records
    assert (
        first["tool_choice"]
        == continued["tool_choice"]
        == {
            "type": "allowed_tools",
            "mode": "auto",
            "tools": [{"type": "function", "name": "read"}, {"type": "web_search"}],
        }
    )
    assert first["tools"] == continued["tools"]
    assert [t.get("name", t["type"]) for t in first["tools"]] == [
        "draw_image",
        "read",
        "web_search",
    ]
    assert continued["input"][:-2] == first["input"]
    assert continued["input"][-1]["output"] == "document"


@pytest.mark.parametrize("reject", [False, True])
async def test_turn_specific_url_stays_out_of_the_stable_prefix_and_cannot_leak(reject, caplog):
    cfg = Settings(
        access=Access(owners=["alice"]), tools=Tools(pages=PageReader(hosts=["docs.test"]))
    )
    records = []
    caplog.set_level(logging.INFO, logger="kasumi.runtime")

    async def endpoint(req):
        body = json.loads(req.content)
        records.append(body)
        if reject and len(records) == 1:
            param = f"input[{len(body['input']) - 2}].type"
            return httpx.Response(400, json={"error": {"param": param, "message": "unsupported"}})
        return httpx.Response(200, json=response("ok"))

    async with Runtime(
        OpenAI(api_key="key", web_search=True), transport=httpx.MockTransport(endpoint)
    ) as runtime:
        for path in ("one", "two", ""):
            url = "https://docs.test/" + path if path else "chat"
            box = Toolbox.build(cfg, ALICE, url)
            await runtime.generate(sample(4, tools=box, web_search=True, text=url))
    assert len(records) == 3 + int(reject)
    first, second, last = records[0], records[-2], records[-1]
    assert first["input"][-2]["type"] == "additional_tools"
    assert first["input"][-2]["role"] == "developer" and "prompt_cache_breakpoint" not in str(
        first["input"][-2]
    )
    assert "docs.test/one" not in str(second)
    assert "read_page" not in str(last) and "docs.test" not in caplog.text
    if reject:
        assert second["tools"][0]["name"] == "read_page" and "additional_tools" not in str(second)
    else:
        assert first["tools"] == second["tools"] == last["tools"] == [{"type": "web_search"}]
        assert first["input"][:-2] == second["input"][:-2] == last["input"][:-1]
        assert "首差=本轮工具" in caplog.text
    assert "prompt_cache_options" in last


@pytest.mark.parametrize("reject", [False, True])
async def test_search_size_is_opt_in_and_only_that_option_can_downgrade(reject):
    records = []

    async def endpoint(req):
        records.append(json.loads(req.content))
        if reject and len(records) == 1:
            return httpx.Response(
                400,
                json={"error": {"param": "tools[0].search_context_size", "message": "unsupported"}},
            )
        return httpx.Response(200, json=response("ok"))

    cfg = OpenAI(api_key="test", web_search=True, web_search_context_size="low")
    async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as runtime:
        for n in (4, 5):
            await runtime.generate(sample(n, web_search=True, concise=True))
        await runtime.generate(sample(6, web_search=False))
    assert len(records) == 3 + int(reject)
    assert records[0]["tools"] == [{"type": "web_search", "search_context_size": "low"}]
    assert records[-2]["tools"] == ([{"type": "web_search"}] if reject else records[0]["tools"])
    assert all("prompt_cache_options" in p for p in records)
    assert "tools" not in records[-1]
