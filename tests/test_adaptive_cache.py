"""Wire, quota and privacy regressions for the explicit Responses cache."""

import json
import logging
from types import SimpleNamespace

import httpx
import pytest
from test_prompt_cache import MODEL, STATIC, sample
from test_runtime import response

from kasumi.config import OpenAI, Tools
from kasumi.core import quota
from kasumi.runtime import cache, pricing
from kasumi.runtime.openai import Runtime
from kasumi.runtime.usage import ModelLog
from kasumi.tools import Toolbox, lookup


def success(*calls, read=0, written=2000, long=0):
    result = response("ok") | {
        "id": "resp_ident",
        "usage": {
            "input_tokens": 3000,
            "input_tokens_details": {
                "cached_tokens": read,
                "cache_write_tokens": written,
                "cache_write_tokens_details": {
                    "ttl_30m_tokens": written - long,
                    "ttl_12h_tokens": long,
                },
            },
            "output_tokens": 3,
        },
    }
    if calls:
        result["output"] = [
            {
                "type": "function_call",
                "name": "qq_history",
                "call_id": f"call_{name}",
                "arguments": json.dumps({"query": name}),
            }
            for name in calls
        ]
    return httpx.Response(200, json=result)


def marks(payload):
    return [
        (i, part["prompt_cache_breakpoint"])
        for i, item in enumerate(payload["input"])
        if isinstance(parts := item.get("content", item.get("output")), list)
        for part in parts
        if "prompt_cache_breakpoint" in part
    ]


def extended(payload):
    return [i for i, item in marks(payload) if item.get("ttl") == "12h"]


def history_tools(calls, **limits):
    async def read(query):
        calls.append(query)
        return query * 800

    box = Toolbox(Tools(**limits))
    box.functions["qq_history"] = lookup("history", "stage", read)
    return box


async def test_auto_uses_only_recurrent_cold_windows_with_same_static_prefix(monkeypatch):
    clock = [0]
    monkeypatch.setattr(cache, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    sent = []

    async def endpoint(request):
        sent.append(json.loads(request.content))
        return success(long=1800 if extended(sent[-1]) else 0)

    async with Runtime(OpenAI(api_key="k"), transport=httpx.MockTransport(endpoint)) as runtime:
        for n, when in enumerate((0, 100, 1850, 3700, 5600, 7500, 9000, 55000), start=1):
            clock[0] = when
            if when == 5600:
                for change in (
                    {"web_search": True, "tools": history_tools([])},
                    {"instructions": "不同人设\n" + STATIC},
                    {"model": "gpt-6.2-sol"},
                ):
                    await runtime.generate(sample(n, **change))
                    assert not extended(sent.pop())
            await runtime.generate(sample(n, cache_scope=f"scope{n}".encode()))
    assert [extended(p) for p in sent] == [[], [], [], [], [0], [], [], []]
    assert all(p["prompt_cache_options"] == {"mode": "explicit"} for p in sent)
    assert all("prompt_cache_key" not in p and p["store"] is False for p in sent)
    assert all("时间和身份" in p["instructions"] for p in sent)
    assert all(p["input"][0]["content"][0]["text"] == STATIC for p in sent)


@pytest.mark.parametrize("setting", ["12h", "30m"])
async def test_long_is_opt_in_only_for_developer_and_rejection_downgrades_locally(setting, caplog):
    sent = []

    async def endpoint(request):
        sent.append(json.loads(request.content))
        if extended(sent[-1]):
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": "secret",
                        "param": "input[0].content[0].prompt_cache_breakpoint.ttl",
                    }
                },
            )
        return success()

    cfg = OpenAI(api_key="k", prompt_cache_prefix_ttl=setting)
    async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as runtime:
        for n in (16, 17):
            assert await runtime.generate(sample(n)) == "ok"
        assert not runtime.cache.disabled
    assert [extended(p) for p in sent] == ([[0], [], []] if setting == "12h" else [[], []])
    assert all(len(marks(p)) == 4 for p in sent)
    assert sent[-1]["prompt_cache_options"]["comparison_response_id"] == "resp_ident"
    assert "secret" not in caplog.text


async def test_long_reservation_pays_for_static_parts_only():
    sent = []

    async def endpoint(request):
        sent.append(json.loads(request.content))
        return success()

    for ttl in ("12h", "30m"):
        cfg = OpenAI(api_key="k", prompt_cache_prefix_ttl=ttl, web_search=True)
        async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as runtime:
            for length in (50, 50000):
                await runtime.generate(sample(context="x" * length, web_search=True))
    quotes = [
        pricing.estimate(
            "生成", MODEL, p | {"extra_body": {"prompt_cache_options": {"mode": "explicit"}}}
        )
        for p in sent
    ]
    assert quotes[0].base - quotes[2].base == quotes[1].base - quotes[3].base > 0


async def test_context_and_multiple_outputs_get_rolling_short_markers_without_replay(caplog):
    caplog.set_level(logging.INFO, logger="kasumi.runtime.usage")
    sent, calls = [], []
    sequence = iter([("a", "b"), ("c",), ("d",), ("e",), ()])

    async def endpoint(request):
        sent.append(json.loads(request.content))
        return success(*next(sequence), read=1000, written=1000)

    cfg = OpenAI(api_key="k", prompt_cache_prefix_ttl="12h")
    async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as runtime:
        prompt = sample(
            context="private fact" * 150,
            cache_context=True,
            tools=history_tools(calls, max_rounds=4, max_calls=6),
        )
        assert await runtime.generate(prompt) == "ok"
    assert calls == list("abcde")
    assert len(sent) == 5
    assert all(len(marks(p)) == 4 for p in sent)
    first = sent[0]
    assert extended(first) == [0]
    assert first["input"][-2] == {
        "role": "user",
        "content": [
            {
                "type": "input_text",
                "text": prompt.context,
                "prompt_cache_breakpoint": {"mode": "explicit"},
            }
        ],
    }
    assert first["input"][-1]["content"] == prompt.text
    for i, p in enumerate(sent[1:], 1):
        assert p["prompt_cache_options"] == {"mode": "explicit"}
        assert marks(p)[0][0] == 0
        outputs = [v for v in p["input"] if v.get("type") == "function_call_output"]
        assert [out["call_id"] for out in outputs] == [f"call_{name}" for name in calls[: i + 1]]
        assert outputs[0]["output"] == "a" * 800
        for name, item in zip(calls, outputs, strict=False):
            content = item["output"]
            if isinstance(content, list):
                assert content[0]["text"] == name * 800
            else:
                assert content == name * 800
        if i < 4:
            assert marks(p)[-1] == (len(p["input"]) - 1, {"mode": "explicit"})
        else:
            assert outputs[-1]["output"] == "e" * 800
    assert "首轮输入=3000 首轮读取=1000" in caplog.text
    assert "ttl_12h_tokens=0" in caplog.text
    assert "private fact" not in caplog.text


async def test_rejected_output_boundary_reuses_results_and_keeps_earlier_markers():
    sent, calls = [], []

    async def endpoint(request):
        sent.append(json.loads(request.content))
        if len(sent) == 1:
            return success("a")
        if len(sent) == 2:
            i = len(sent[-1]["input"]) - 1
            return httpx.Response(
                400,
                json={
                    "error": {
                        "param": f"input[{i}].output[0].prompt_cache_breakpoint",
                        "message": "no",
                    }
                },
            )
        if len(sent) == 3:
            return success("b")
        return success()

    async with Runtime(OpenAI(api_key="k"), transport=httpx.MockTransport(endpoint)) as runtime:
        assert await runtime.generate(sample(12, tools=history_tools(calls))) == "ok"
        assert not runtime.cache.disabled
    assert calls == ["a", "b"] and len(sent) == 4
    assert marks(sent[1])[-1][0] == len(sent[1]["input"]) - 1
    assert sent[2]["input"][:-2] == sent[0]["input"]
    assert sent[2]["input"][-1]["output"] == "a" * 800
    assert sent[3]["input"][-1]["output"] == "b" * 800


@pytest.mark.parametrize(
    "kwargs",
    [
        {"images": ("data:image/png;base64,YQ==",)},
        {"pdf": "data:application/pdf;base64,YQ=="},
    ],
)
async def test_media_not_covered_by_later_tool_markers(kwargs):
    sent, calls = [], []

    async def endpoint(request):
        sent.append(json.loads(request.content))
        return success("a") if len(sent) == 1 else success()

    async with Runtime(OpenAI(api_key="k"), transport=httpx.MockTransport(endpoint)) as runtime:
        await runtime.generate(
            sample(1, context="x" * 2048, cache_context=True, tools=history_tools(calls), **kwargs)
        )
    assert [marks(p) for p in sent] == [[(0, {"mode": "explicit"})]] * 2
    assert sent[1]["input"][-1]["output"] == "a" * 800


@pytest.mark.parametrize("limit", [0.09, 0.10])
async def test_long_prefix_does_not_truncate_or_deny_an_affordable_short_request(tmp_path, limit):
    from test_quota import QUESTION, running, settings

    from kasumi.config import Quota

    cfg = settings(tmp_path, quota=Quota(five_hour_usd=limit))
    cfg.openai.prompt_cache_prefix_ttl = "12h"
    cfg.openai.max_output_tokens = 1100
    sent = []

    def endpoint(request):
        sent.append(json.loads(request.content))
        return success()

    async with running(cfg, endpoint) as (app, _):
        with app.quotas.scope(QUESTION):
            await app.model.generate(sample(1, instructions="文" * 4000, stable_chars=4000))
        assert len(sent) == 1 and not extended(sent[0])
        assert sent[0]["max_output_tokens"] == 1100
        assert app.store.db.execute("SELECT amount,pending FROM quota_usage").fetchall() == [
            (1000 * 8000 + 2000 * 10000 + 3 * 40000, 0)
        ]


def test_missing_write_split_settles_at_estimated_rate_without_inventing_counters(caplog):
    caplog.set_level(logging.INFO, logger="kasumi.runtime.usage")
    charges = []
    account = SimpleNamespace(
        reserve=lambda q: (1, q.maximum), settle=lambda _, amount: charges.append(amount)
    )
    inputs, _, _ = cache.render(sample(1), {"role": "user", "content": "question"}, "")
    inputs[0]["content"][0]["prompt_cache_breakpoint"]["ttl"] = "12h"
    options = {"input": inputs, "extra_body": {"prompt_cache_options": {"mode": "explicit"}}}
    token = quota.current.set(account)
    try:
        with ModelLog("生成", MODEL) as metrics, metrics.measure(options):
            metrics.observe(
                {
                    "status": "completed",
                    "usage": {
                        "input_tokens": 3000,
                        "output_tokens": 1,
                        "input_tokens_details": {"cached_tokens": 2800, "cache_write_tokens": 10},
                    },
                }
            )
    finally:
        quota.current.reset(token)
    assert charges == [190 * 8000 + 2800 * 400 + 10 * 20000 + 40000]
    assert "用量来源=预估" in caplog.text and "ttl_12h_tokens=-" in caplog.text


def test_confirmed_zero_writes_on_continuation_keep_initial_split(caplog):
    caplog.set_level(logging.INFO, logger="kasumi.runtime.usage")
    with ModelLog("生成", MODEL) as metrics:
        with metrics.measure():
            metrics.observe(success(long=1000).json())
        with metrics.measure():
            metrics.observe(
                {
                    "usage": {
                        "input_tokens": 4000,
                        "input_tokens_details": {"cached_tokens": 3000, "cache_write_tokens": 0},
                    }
                }
            )
    assert "ttl_30m_tokens=1000 ttl_12h_tokens=1000" in caplog.text


async def test_volatile_tools_never_move_into_a_long_write_on_fallback():
    from dataclasses import replace

    sent = []
    box = history_tools([])
    box.functions["qq_history"] = replace(box.functions["qq_history"], turn_only=True)

    async def endpoint(request):
        sent.append(json.loads(request.content))
        if len(sent) == 1:
            index = len(sent[-1]["input"]) - 2
            return httpx.Response(
                400, json={"error": {"param": f"input[{index}].type", "message": "no"}}
            )
        return success()

    cfg = OpenAI(api_key="k", prompt_cache_prefix_ttl="12h")
    async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as runtime:
        await runtime.generate(sample(1, tools=box))
        await runtime.generate(sample(2, tools=box))
        await runtime.generate(sample(3))
    assert [extended(p) for p in sent] == [[0], [], [], [0]]
    assert all(p["tools"][0]["name"] == "qq_history" for p in sent[1:3])


def test_short_and_unmeasured_prefixes_do_not_build_activity(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(cache, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    tracker = cache.PromptCache()
    for amount in (0, 1000, 1000, 0):
        req = sample(1)
        messages, _, n = cache.render(req, {"role": "user", "content": "question"}, "")
        cmp = tracker.begin(req, [], None, messages, n, prefix_ttl="auto")
        assert not cmp.extended
        tracker.finish(cmp, success(written=amount).json(), "-")
        clock[0] += 2000
    assert not tracker._activity
    for i in range(145):
        req = sample(1, instructions=str(i) * 9, stable_chars=16)
        messages, _, n = cache.render(req, {"role": "user", "content": "question"}, "")
        cmp = tracker.begin(req, [], None, messages, n, prefix_ttl="auto")
        tracker.finish(cmp, success().json(), "-")
    assert len(tracker._activity) == 128
    clock[0] += 43201
    tracker.begin(req, [], None, messages, n, prefix_ttl="auto")
    assert not tracker._activity


async def test_recent_history_tool_predicts_a_reuse_only_in_its_own_session(monkeypatch, caplog):
    clock = [5.0]
    monkeypatch.setattr(cache, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    caplog.set_level(logging.INFO, logger="kasumi.runtime")
    sent, calls = [], []

    async def endpoint(request):
        sent.append(json.loads(request.content))
        if len(sent) == 1:
            return success("a")
        return success()

    context = "unique ephemeral" * 80
    box = history_tools(calls)
    async with Runtime(OpenAI(api_key="k"), transport=httpx.MockTransport(endpoint)) as runtime:
        for t, scope in [(5, b"user"), (12, b"other"), (16, b"user"), (400, b"user")]:
            clock[0] = t
            await runtime.generate(sample(10, context=context, cache_scope=scope, tools=box))
    assert len(sent) == 5 and calls == ["a"]
    for i in (0, 2, 4):
        assert sent[i]["input"][-2]["content"] == context
    assert sent[3]["input"][-2]["content"][0]["text"] == context
    assert len(marks(sent[3])) == 4
    assert "首差=相同" in caplog.text
    assert "显式缓存=1 续轮断点=1" in caplog.text
    assert context not in caplog.text


async def test_provider_rejecting_one_models_options_does_not_disable_another_model():
    sent = []

    async def endpoint(request):
        sent.append(json.loads(request.content))
        if len(sent) == 1:
            return httpx.Response(
                400, json={"error": {"param": "prompt_cache_options", "message": "no"}}
            )
        return success()

    async with Runtime(OpenAI(api_key="k"), transport=httpx.MockTransport(endpoint)) as runtime:
        for model in ("gpt-6.2-sol", MODEL, "gpt-6.2-sol"):
            await runtime.generate(sample(model=model))
    assert [bool(marks(p)) for p in sent] == [True, False, True, False]


async def test_history_hint_expires_after_five_minutes(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(cache, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    box = history_tools([])
    sent = []

    async def endpoint(request):
        sent.append(json.loads(request.content))
        return success("a") if len(sent) == 1 else success()

    async with Runtime(OpenAI(api_key="k"), transport=httpx.MockTransport(endpoint)) as runtime:
        await runtime.generate(sample(1, tools=box, context="ordinary" * 100))
        clock[0] += 301
        await runtime.generate(sample(1, tools=box, context="other" * 160))
    assert sent[-1]["input"][-2]["content"] == "other" * 160
