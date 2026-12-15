import asyncio
import json
from dataclasses import replace

import httpx
import pytest

from kasumi.config import OpenAI
from kasumi.runtime import openai as ai


def response(text="你好", *, annotations=None):
    return {
        "id": "resp_1",
        "created_at": 1710000000,
        "model": "mini",
        "object": "response",
        "status": "completed",
        "parallel_tool_calls": False,
        "tool_choice": "auto",
        "tools": [],
        "output": [
            {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [
                    {"type": "output_text", "text": text, "annotations": annotations or []}
                ],
            }
        ],
    }


def request(**kwargs):
    return ai.Request("mini", "prompt", [("上次", "回答")], "问题", **kwargs)


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
async def test_official_sdk_sends_context_image_and_store_false(protocol):
    calls = []

    async def endpoint(req):
        calls.append(req)
        if req.url.path.endswith("/responses"):
            return httpx.Response(200, json=response())
        return httpx.Response(
            200,
            json={
                "id": "chat_1",
                "object": "chat.completion",
                "created": 1710000000,
                "model": "mini",
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "你好"},
                        "finish_reason": "stop",
                        "index": 0,
                    }
                ],
            },
        )

    options = OpenAI(api_key="example", protocol=protocol, base_url="https://provider.test/v1")
    async with ai.Runtime(options, transport=httpx.MockTransport(endpoint)) as runtime:
        result = await runtime.generate(request(images=("data:image/png;base64,YWJj",)))
    assert result == "你好"
    assert len(calls) == 1
    req = calls[0]
    assert req.headers["Authorization"] == "Bearer example"
    data = json.loads(req.content)
    assert data["model"] == "mini" and data["store"] is False
    assert "tools" not in data and "previous_response_id" not in data
    if protocol == "responses":
        assert str(req.url) == "https://provider.test/v1/responses"
        assert data["instructions"] == "prompt"
        assert data["max_output_tokens"] == 1200
        messages = data["input"]
        assert messages[-1]["content"] == [
            {"type": "input_text", "text": "问题"},
            {"type": "input_image", "image_url": "data:image/png;base64,YWJj", "detail": "auto"},
        ]
    else:
        assert str(req.url) == "https://provider.test/v1/chat/completions"
        assert data["messages"][0] == {"role": "system", "content": "prompt"}
        assert data["max_completion_tokens"] == 1200
        messages = data["messages"][1:]
        assert messages[-1]["content"] == [
            {"type": "text", "text": "问题"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,YWJj"}},
        ]
    assert messages[:2] == [
        {"role": "user", "content": "上次"},
        {"role": "assistant", "content": "回答"},
    ]
    assert messages[-1]["role"] == "user"


async def test_search_is_explicitly_scoped_and_citations_stay_in_text():
    bodies = []

    async def endpoint(req):
        bodies.append(json.loads(req.content))
        return httpx.Response(
            200,
            json=response(
                "这里有答案。后文",
                annotations=[
                    {
                        "type": "url_citation",
                        "start_index": 3,
                        "end_index": 6,
                        "url": "https://example.org/ref",
                        "title": "出处",
                    }
                ],
            ),
        )

    config = OpenAI(api_key="k", web_search=True)
    async with ai.Runtime(config, transport=httpx.MockTransport(endpoint)) as runtime:
        result = await runtime.generate(request(web_search=True))
        await runtime.generate(request())
    assert result.index("https://example.org/ref") < result.index("后文")
    assert bodies[0]["tools"] == [{"type": "web_search"}]
    assert "tools" not in bodies[1]


@pytest.mark.parametrize(
    ("status", "payload", "message"),
    [
        (401, {"error": {"message": "unsafe-secret"}}, "鉴权"),
        (429, {"error": {"message": "unsafe-secret"}}, "额度"),
        (500, {"error": {"message": "unsafe-secret"}}, "暂时"),
        (200, response(""), "有效"),
        (200, {**response("半截"), "status": "incomplete"}, "完整"),
        (200, {**response(""), "output": []}, "有效"),
    ],
)
async def test_bad_answers_cannot_be_saved_or_expose_provider_error(status, payload, message):
    async def endpoint(req):
        return httpx.Response(status, json=payload)

    async with ai.Runtime(
        OpenAI(api_key="hidden"), transport=httpx.MockTransport(endpoint)
    ) as runtime:
        with pytest.raises(ai.ModelError, match=message) as exc:
            await runtime.generate(request())
    assert "unsafe-secret" not in str(exc.value)
    assert "hidden" not in str(exc.value)


async def test_cancellation_reaches_http_transport():
    started = asyncio.Event()
    closed = asyncio.Event()

    async def endpoint(req):
        started.set()
        try:
            await asyncio.Future()
        finally:
            closed.set()

    async with ai.Runtime(OpenAI(api_key="k"), transport=httpx.MockTransport(endpoint)) as runtime:
        job = asyncio.create_task(runtime.generate(request()))
        await asyncio.wait_for(started.wait(), 2)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        assert closed.is_set()


@pytest.mark.parametrize(
    ("output", "action"),
    [
        ("fork_side", "fork_side"),
        ("interrupt", "interrupt"),
        ("steer", "steer"),
        ("fork_takeover", "fork_takeover"),
        ("nonsense", "queue"),
    ],
)
async def test_optional_router_is_independent_and_restricts_possible_actions(output, action):
    requests = []

    async def endpoint(req):
        requests.append(json.loads(req.content))
        return httpx.Response(200, json=response(output))

    cfg = OpenAI(api_key="k", router_model="router", web_search=True)
    async with ai.Runtime(cfg, transport=httpx.MockTransport(endpoint)) as runtime:
        assert await runtime.route("写一首歌", "换成三拍子") == action
    assert requests[0]["model"] == "router" and "tools" not in requests[0]
    assert "换成三拍子" in requests[0]["input"][-1]["content"]


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
async def test_pdf_inline_payload_does_not_need_upload_or_server_side_file_id(protocol):
    payloads = []

    def http(req):
        payloads.append(json.loads(req.content))
        if protocol == "responses":
            return httpx.Response(200, json=response())
        return httpx.Response(
            200,
            json={
                "id": "c",
                "object": "chat.completion",
                "created": 1710000000,
                "model": "mini",
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "ok"},
                        "index": 0,
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    data = "data:application/pdf;base64,JVBERi0xLjcKeA=="
    async with ai.Runtime(
        OpenAI(api_key="k", protocol=protocol), transport=httpx.MockTransport(http)
    ) as runtime:
        await runtime.generate(request(pdf=data))
    assert len(payloads) == 1
    pdf = {"file_data": data, "filename": "document.pdf"}
    if protocol == "responses":
        assert payloads[0]["input"][-1]["content"][-1] == {"type": "input_file", **pdf}
    else:
        assert payloads[0]["messages"][-1]["content"][-1] == {"type": "file", "file": pdf}


@pytest.mark.parametrize("encode", [ai._response_input, ai._chat_messages])
def test_branch_context_is_unprivileged_and_precedes_question(encode):
    prompt = request(context="分支消息")
    body = encode(prompt)
    assert body[-2:] == [
        {"role": "user", "content": "分支消息"},
        {"role": "user", "content": "问题"},
    ]
    assert "分支消息" not in prompt.instructions and prompt.history == [("上次", "回答")]


async def test_model_discovery_authorized_endpoint_excludes_malformed_names():
    async def endpoint(req):
        assert req.method == "GET" and req.url.path == "/v1/models"
        return httpx.Response(
            200,
            json={
                "object": "list",
                "data": [
                    {"id": name, "object": "model", "created": 0, "owned_by": "test"}
                    for name in ("new-model", "b", "b", "https://bad?hidden")
                ],
            },
        )

    async with ai.Runtime(
        OpenAI(api_key="local"), transport=httpx.MockTransport(endpoint)
    ) as client:
        assert await client.list_models() == ["b", "new-model"]


async def test_router_uses_independent_endpoint_and_credential_and_never_inherits_user_history():
    calls = []

    async def endpoint(req):
        calls.append((str(req.url), req.headers["Authorization"], json.loads(req.content)))
        if req.url.host == "routing.test":
            return httpx.Response(
                200,
                json={
                    "id": "chat_1",
                    "object": "chat.completion",
                    "created": 1710000000,
                    "model": "router",
                    "choices": [
                        {
                            "message": {"role": "assistant", "content": "fork_side"},
                            "finish_reason": "stop",
                            "index": 0,
                        }
                    ],
                },
            )
        return httpx.Response(200, json=response())

    cfg = OpenAI(
        api_key="main-key",
        base_url="https://main.test/v1",
        router_model="classify",
        router_api_key="router-key",
        router_base_url="https://routing.test/api/",
        router_protocol="chat_completions",
        web_search=True,
    )
    async with ai.Runtime(cfg, transport=httpx.MockTransport(endpoint)) as runtime:
        assert await runtime.route("一般问题", "顺便问一下") == "fork_side"
        assert await runtime.generate(request()) == "你好"
    assert calls[0][:2] == ("https://routing.test/api/chat/completions", "Bearer router-key")
    assert calls[1][:2] == ("https://main.test/v1/responses", "Bearer main-key")
    assert calls[0][2]["model"] == "classify"
    assert "tools" not in calls[0][2] and "上次" not in str(calls[0])
    assert runtime.router.is_closed() and runtime.client.is_closed()


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
async def test_reasoning_effort_is_per_model_and_does_not_change_router_budget(protocol):
    bodies = []

    async def endpoint(req):
        bodies.append(json.loads(req.content))
        if protocol == "responses":
            return httpx.Response(200, json=response("queue"))
        return httpx.Response(
            200,
            json={
                "id": "chat_test",
                "object": "chat.completion",
                "created": 1,
                "model": "mini",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "queue"},
                    }
                ],
            },
        )

    options = OpenAI(
        api_key="example",
        protocol=protocol,
        model="gpt-6.3-astra",
        router_model="gpt-6.3-astra",
        max_output_tokens=4096,
        reasoning_effort_by_model={"gpt-6.3-astra": "low"},
    )
    async with ai.Runtime(options, transport=httpx.MockTransport(endpoint)) as runtime:
        await runtime.generate(replace(request(), model=options.model))
        await runtime.generate(request())
        await runtime.route("复习", "接着说")
    field = "max_output_tokens" if protocol == "responses" else "max_completion_tokens"
    assert [body[field] for body in bodies] == [4096, 4096, 128]
    if protocol == "responses":
        assert bodies[0]["reasoning"] == {"effort": "low"} and "reasoning_effort" not in bodies[0]
    else:
        assert bodies[0]["reasoning_effort"] == "low" and "reasoning" not in bodies[0]
    assert all("reasoning" not in body and "reasoning_effort" not in body for body in bodies[1:])
    assert all(body["store"] is False for body in bodies)


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
async def test_low_verbosity_is_chat_only_with_full_budget_and_complete_output(protocol):
    sent = []
    answer = "需要保留的完整译文。" * 40

    async def endpoint(req):
        data = json.loads(req.content)
        sent.append(data)
        text = (
            "queue"
            if data.get("max_output_tokens", data.get("max_completion_tokens")) == 128
            else answer
        )
        if protocol == "responses":
            return httpx.Response(200, json=response(text))
        return httpx.Response(
            200,
            json={
                "id": "chat_test",
                "object": "chat.completion",
                "created": 1,
                "model": data["model"],
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": text},
                    }
                ],
            },
        )

    cfg = OpenAI(
        api_key="example", protocol=protocol, router_model="gpt-5.4-mini", max_output_tokens=4096
    )
    prompt = ai.Request(cfg.model, "guide", [], "原文完整翻译", concise=True)
    supported = (cfg.model, "gpt-5.4-mini-2026-03-17", "gpt-5.4", "gpt-6.3-astra")
    async with ai.Runtime(cfg, transport=httpx.MockTransport(endpoint)) as runtime:
        for model in supported:
            assert await runtime.generate(replace(prompt, model=model)) == answer
        for other in (
            replace(prompt, concise=False),
            replace(prompt, diagnostic=True),
            replace(prompt, model="gpt-4.1"),
            replace(prompt, model="gpt-5.4-mini-custom"),
            replace(prompt, model="gpt-6.3-astra-custom"),
        ):
            assert await runtime.generate(other) == answer
        assert await runtime.route("前一条", "后一条") == "queue"
    custom = cfg.model_copy(update={"base_url": "https://provider.test/v1"})
    async with ai.Runtime(custom, transport=httpx.MockTransport(endpoint)) as runtime:
        assert await runtime.generate(prompt) == answer
    assert len(sent) == len(supported) + 7
    for data in sent[: len(supported)]:
        if protocol == "responses":
            assert data["text"] == {"verbosity": "low"} and "verbosity" not in data
            assert data["max_output_tokens"] == 4096
        else:
            assert data["verbosity"] == "low" and "text" not in data
            assert data["max_completion_tokens"] == 4096
        assert "reasoning" not in data and "reasoning_effort" not in data
    assert all("text" not in body and "verbosity" not in body for body in sent[len(supported) :])
