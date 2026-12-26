"""Ordinary endpoints can reuse the layout without opt-in Responses fields."""

import json
from dataclasses import replace

import httpx
import pytest
from test_engine import GROUP
from test_prompt_cache import MODEL, STATIC, layout, sample
from test_runtime import response
from test_streams import events, sse
from test_tools import configured, outgoing, repo  # noqa: F401

from kasumi.config import Access, OpenAI
from kasumi.core.conversation import persona
from kasumi.runtime import ModelError
from kasumi.runtime.calls import GUIDANCE
from kasumi.runtime.openai import Runtime
from kasumi.tools import Toolbox


def content(body):
    if "input" in body:
        return body["instructions"], body["input"]
    return body["messages"][0]["content"], body["messages"][1:]


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
@pytest.mark.parametrize("official", [True, False])
async def test_plain_protocol_keeps_window_and_trusted_dynamic_instructions_separate(
    protocol, official
):
    payloads = []

    async def endpoint(req):
        payloads.append(json.loads(req.content))
        return sse(events(protocol))

    cfg = OpenAI(
        api_key="test",
        protocol=protocol,
        stream=True,
        base_url="https://api.openai.com/v1" if official else "https://proxy.test/v1",
    )
    async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as runtime:
        for n in (18, 19, 20):
            req = sample(
                n,
                model="gpt-5.4-mini" if official else MODEL,
                images=("data:image/png;base64,YQ==",),
                pdf="pdfdata",
            )
            assert await runtime.generate(req) == "hello world"
    for n, body in enumerate(payloads, 18):
        assert body["store"] is False and "prompt_cache_options" not in body
        assert "prompt_cache_breakpoint" not in str(body)
        if official:
            assert body["prompt_cache_key"] == payloads[0]["prompt_cache_key"]
        else:
            assert "prompt_cache_key" not in body
        assert "private-scope" not in str(body)
        fixed, data = content(body)
        assert fixed == STATIC
        assert data[-2] == {
            "role": "developer" if protocol == "responses" else "system",
            "content": f"时间和身份{n}",
        }
        assert data[-1]["role"] == "user" and data[-1]["content"][0]["text"] == f"当前{n}"
        assert "pdfdata" in str(data[-1]) and "YQ==" in str(data[-1])
        assert data[-3] == {"role": "user", "content": f"动态背景{n}"}
        assert data[-4]["role"] == "user" and "更早" in data[-4]["content"]
        assert data[0] == {"role": "user", "content": "问5。"}
        assert all(
            str(data).count(f"问{i}。") == 1 and str(data).count(f"答{i}。") == 1
            for i in range(n - 16, n)
        )
        assert all(isinstance(m["content"], str) for m in data[:-1])
    assert content(payloads[0])[1][:26] == content(payloads[-1])[1][:26]


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
async def test_routing_key_is_only_for_known_older_models_and_never_session_data(protocol):
    sent = []

    async def endpoint(req):
        sent.append(json.loads(req.content))
        return sse(events(protocol))

    cfg = OpenAI(api_key="test", protocol=protocol, stream=True)
    base = sample(3, model="gpt-5.4-mini-2026-03-17")
    async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as rt:
        for turn in (
            base,
            replace(base, cache_scope=b"new-user", history=[], text="unrelated"),
            replace(base, instructions="different stable prompt", stable_chars=16),
            replace(base, model="gpt-5.5"),
            replace(base, cache_scope=b""),
            replace(base, model="gpt-5.6-sol"),
            replace(base, model="gpt-5.4-mini-custom"),
            replace(base, model=MODEL),
            replace(base, diagnostic=True),
        ):
            await rt.generate(turn)
    for body in sent[4:]:
        assert "prompt_cache_key" not in body
    key = sent[0]["prompt_cache_key"]
    assert 0 < len(key) <= 64 and key.isascii()
    assert key == sent[1]["prompt_cache_key"]
    assert key != sent[2]["prompt_cache_key"] and key != sent[3]["prompt_cache_key"]
    assert "private-scope" not in key and "new-user" not in key
    assert not any("previous_response_id" in body for body in sent)
    for options in ({"prompt_cache": False}, {"base_url": "https://proxy.test/v1"}):
        other = OpenAI(api_key="k", protocol=protocol, stream=True, **options)
        async with Runtime(other, transport=httpx.MockTransport(endpoint)) as rt:
            await rt.generate(base)
            assert "prompt_cache_key" not in sent[-1]


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
async def test_key_rejection_is_scoped_to_model_and_keeps_original_context(protocol):
    sent = []

    async def endpoint(req):
        sent.append(json.loads(req.content))
        if len(sent) == 1:
            err = {"param": "prompt_cache_key", "message": "unsupported"}
            return httpx.Response(400, json={"error": err})
        return sse(events(protocol))

    cfg = OpenAI(api_key="test", protocol=protocol, stream=True)
    async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as rt:
        for model in ("gpt-5.4-mini", "gpt-5.4-mini", "gpt-5.5"):
            await rt.generate(sample(8, model=model))
    first, retry, later, other = sent
    assert first.pop("prompt_cache_key")
    assert first == retry == later
    assert "prompt_cache_key" in other


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
async def test_only_explicit_role_rejection_can_move_trusted_tail_back_to_the_header(protocol):
    sent = []

    async def endpoint(req):
        body = json.loads(req.content)
        sent.append(body)
        if len(sent) == 1:
            key = "input" if protocol == "responses" else "messages"
            param = f"{key}[{len(body[key]) - 2}].role"
            return httpx.Response(400, json={"error": {"param": param, "message": "unsupported"}})
        return sse(events(protocol))

    cfg = OpenAI(api_key="test", protocol=protocol, stream=True)
    async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as runtime:
        for model in ("mini", "mini", "other"):
            await runtime.generate(sample(18, model=model))
    assert len(sent) == 4
    assert content(sent[0])[0] == content(sent[3])[0] == STATIC
    for body in sent[1:3]:
        prefix, items = content(body)
        assert "时间和身份18" in prefix and "动态背景" not in prefix
        assert all(m["role"] in ("user", "assistant") for m in items)
        assert items[0]["content"] == "问5。"


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
async def test_no_downgrade_or_replay_on_other_bad_request_or_tool_continuation(protocol, repo):  # noqa: F811
    cfg = OpenAI(api_key="test", protocol=protocol)
    records = []

    async def endpoint(req):
        body = json.loads(req.content)
        records.append(body)
        key = "input" if protocol == "responses" else "messages"
        if len(records) == 2:
            return httpx.Response(200, json=outgoing(protocol))
        param = key if len(records) == 1 else f"{key}[{len(records[1][key]) - 2}].role"
        return httpx.Response(400, json={"error": {"param": param, "message": "invalid"}})

    box = Toolbox.build(configured(repo), GROUP, "问题")
    async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as runtime:
        for _ in range(2):
            with pytest.raises(ModelError):
                await runtime.generate(sample(19, model="other", tools=box))
    assert len(records) == 3
    assert content(records[1])[0] == STATIC + GUIDANCE
    _, first = content(records[1])
    _, second = content(records[2])
    assert second[: len(first)] == first
    assert "call_0" in str(second[-1])


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
async def test_opt_out_unscoped_and_diagnostics_keep_original_layout(protocol):
    sent = []

    async def endpoint(req):
        sent.append(json.loads(req.content))
        return sse(events(protocol))

    for opts, p in (
        ({"prompt_cache": False}, sample(18)),
        ({}, sample(18, cache_scope=b"")),
        ({}, sample(18, diagnostic=True)),
        ({}, sample(18, stable_chars=0)),
    ):
        cfg = OpenAI(api_key="test", protocol=protocol, stream=True, **opts)
        async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as runtime:
            await runtime.generate(replace(p, model="other"))
        header, data = content(sent[-1])
        assert header == p.instructions and data[0]["content"] == "问2。"
        assert all(m["role"] in ("user", "assistant") for m in data)


async def test_proxy_layout_keeps_all_untrusted_segments_out_of_trusted_roles():
    sent = []

    async def endpoint(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json=response("ok"))

    room = "群资料" * 300
    notes = "本人资料" * 50
    evidence = "历史原文" * 150
    text = room + notes + evidence + "只限本轮"
    req = sample(
        18,
        context=text,
        room_ends=(len(room),),
        profile_end=len(room + notes),
        cache_context=True,
        evidence_end=len(room + notes + evidence),
    )
    async with Runtime(
        OpenAI(api_key="test", base_url="https://proxy.test/v1"),
        transport=httpx.MockTransport(endpoint),
    ) as runtime:
        await runtime.generate(req)
    head, data = content(sent[0])
    explicit = layout(req)[0]
    assert head == STATIC and "prompt_cache" not in str(data)
    assert [m["content"] for m in data[:-2]] == [
        m["content"] if isinstance(m["content"], str) else m["content"][0]["text"]
        for m in explicit[1:-1]
    ]
    assert all(w not in str(data[-2]) for w in ("群资料", "本人资料", "历史原文", "只限本轮"))


def test_curated_stickers_share_the_fixed_instructions_but_identity_and_time_never_do(
    tmp_path, monkeypatch
):
    from kasumi.core import conversation

    monkeypatch.setattr(
        conversation, "catalogue", lambda path: ({"wave": path / "wave.png"}, ["wave 挥手"])
    )
    soul = persona(tmp_path, GROUP, Access(owners=[GROUP.user], owner_name="OwnerA"))
    assert "wave 挥手" in soul.stable and soul.instructions.count("wave 挥手") == 1
    assert all(word not in soul.stable for word in ("时间为", "OwnerA", "当前发言者"))
    assert soul.instructions.startswith(soul.stable)


@pytest.mark.parametrize(
    "protocol,model,label",
    [
        ("responses", MODEL, "固定前缀 auto"),
        ("responses", "gpt-5.4-mini", "历史对齐，固定路由键"),
        ("responses", "other", "常规输入，历史对齐"),
        ("chat_completions", MODEL, "常规输入，历史对齐"),
    ],
)
def test_startup_describes_the_actual_cache_format(protocol, model, label):
    from kasumi.cli import model_limits
    from kasumi.config import Settings

    cfg = Settings(openai=OpenAI(protocol=protocol, model=model))
    assert label in model_limits(cfg)
    cfg.openai.prompt_cache = False
    assert "缓存优化 关" in model_limits(cfg)
    assert "历史对齐" not in model_limits(cfg)
