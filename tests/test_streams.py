import asyncio
import json
from dataclasses import replace

import httpx
import pytest
from test_runtime import request, response

from kasumi.config import OpenAI
from kasumi.runtime import ModelError
from kasumi.runtime.openai import Runtime


def chunk(content="", reason=None, **delta):
    return {
        "id": "chat_1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "mini",
        "choices": [
            {
                "index": 0,
                "delta": {"role": "assistant", "content": content, **delta},
                "finish_reason": reason,
            }
        ],
    }


def sse(items, *, done=True):
    data = "".join(f"data: {json.dumps(item)}\n\n" for item in items)
    return httpx.Response(
        200,
        text=data + ("data: [DONE]\n\n" if done else ""),
        headers={"Content-Type": "text/event-stream"},
    )


def events(protocol):
    if protocol == "responses":
        return [
            {"type": "response.created", "response": response(""), "sequence_number": 0},
            {
                "type": "response.output_text.delta",
                "delta": "hello",
                "content_index": 0,
                "output_index": 0,
                "item_id": "msg_1",
                "sequence_number": 1,
            },
            {
                "type": "response.completed",
                "response": response("hello world"),
                "sequence_number": 2,
            },
        ]
    return [chunk("hello"), chunk(" world"), chunk(reason="stop")]


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
async def test_stream_progress_contains_stage_never_partial_content(protocol):
    stages = []

    async def endpoint(req):
        assert json.loads(req.content)["stream"]
        return sse(events(protocol))

    cfg = OpenAI(api_key="test", protocol=protocol, stream=True)
    async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as model:
        answer = await model.generate(request(progress=stages.append))
    assert answer == "hello world" and any("撰写" in s for s in stages)
    assert "hello" not in str(stages)


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
async def test_partial_disconnect_does_not_save_or_repeat_the_request(protocol):
    calls = []

    async def endpoint(req):
        calls.append(req)
        return sse(events(protocol)[:-1], done=False)

    cfg = OpenAI(api_key="test", protocol=protocol, stream=True, retry_transient=1)
    async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as model:
        with pytest.raises(ModelError, match="中断"):
            await model.generate(request())
    assert len(calls) == 1


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
async def test_only_transient_errors_before_stream_are_retried(protocol):
    count = 0

    async def endpoint(req):
        nonlocal count
        count += 1
        if count == 1:
            return httpx.Response(503, json={"error": "hidden"})
        return sse(events(protocol))

    cfg = OpenAI(api_key="test", protocol=protocol, stream=True, retry_transient=1)
    async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as model:
        assert await model.generate(request()) == "hello world"
    assert count == 2


async def test_idle_stream_closes_on_timeout():
    closed = asyncio.Event()

    class Stuck(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b": opening\n\n"
            await asyncio.Event().wait()

        async def aclose(self):
            closed.set()

    async def endpoint(req):
        return httpx.Response(200, stream=Stuck(), headers={"Content-Type": "text/event-stream"})

    cfg = OpenAI(api_key="test", stream=True)
    cfg.stream_idle_seconds = 0.03
    async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as model:
        with pytest.raises(ModelError, match="超时"):
            await asyncio.wait_for(model.generate(request()), 1)
    assert closed.is_set()


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
@pytest.mark.parametrize("max_calls", [1, 6])
async def test_streaming_tool_calls_reuse_the_same_budget_and_finalise_once(protocol, max_calls):
    from kasumi.config import Tools
    from kasumi.tools import Function, Toolbox

    invoked = []

    async def call(args):
        invoked.append(args)
        return "found"

    box = Toolbox(Tools(max_calls=max_calls))
    box.functions["lookup"] = Function(
        "test",
        {"type": "object", "properties": {}, "additionalProperties": False},
        "查找测试资料",
        call,
    )
    requests = []

    async def endpoint(req):
        requests.append(json.loads(req.content))
        if len(requests) > 1:
            return sse(events(protocol))
        if protocol == "responses":
            item = response("")
            item["output"] = [
                {
                    "type": "function_call",
                    "name": "lookup",
                    "call_id": "call-1",
                    "arguments": "{}",
                    "id": "fc-1",
                }
            ]
            return sse([{"type": "response.completed", "response": item, "sequence_number": 0}])
        return sse(
            [
                chunk(
                    None,
                    tool_calls=[
                        {
                            "type": "function",
                            "index": 0,
                            "id": "call-1",
                            "function": {"name": "lookup", "arguments": "{"},
                        }
                    ],
                ),
                chunk(None, tool_calls=[{"index": 0, "function": {"arguments": "}"}}]),
                chunk(None, "tool_calls"),
            ]
        )

    cfg = OpenAI(api_key="test", protocol=protocol, stream=True)
    async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as model:
        prompt = replace(request(tools=box, concise=True), model=cfg.model)
        assert await model.generate(prompt) == "hello world"
    assert len(requests) == 2 and invoked == [{}] and "found" in str(requests[-1])
    assert (requests[-1].get("tool_choice") == "none") == (max_calls == 1)
    for body in requests:
        assert (body["text"] if protocol == "responses" else body)["verbosity"] == "low"


def recovering(**kwargs):
    return OpenAI(api_key="test", stream=True, resume_attempts=1, **kwargs)


def test_background_resume_is_an_explicit_responses_only_option():
    from pydantic import ValidationError

    assert OpenAI().resume_attempts == 0
    for opts in [{}, {"protocol": "chat_completions", "stream": True}]:
        with pytest.raises(ValidationError):
            OpenAI(resume_attempts=1, **opts)


async def test_resume_from_last_stored_event_not_keepalive_and_never_create_twice():
    seen = []
    stages = []

    async def endpoint(req):
        seen.append((req.method, req.url.path))
        if len(seen) == 1:
            opts = json.loads(req.content)
            assert opts["stream"] and opts["background"] and opts["store"] is False
            return sse(
                [*events("responses")[:-1], {"type": "keepalive", "sequence_number": 456}],
                done=False,
            )
        assert req.method == "GET"
        assert req.url.path == "/v1/responses/resp_1"
        assert req.url.params["starting_after"] == "1" and req.url.params["stream"] == "true"
        return sse(events("responses")[1:])

    async with Runtime(recovering(), transport=httpx.MockTransport(endpoint)) as model:
        assert await model.generate(request(progress=stages.append)) == "hello world"
    assert len(seen) == 2 and "恢复模型输出" in stages


async def test_resume_when_tool_followup_disconnects_does_not_repeat_function():
    from kasumi.config import Tools
    from kasumi.tools import Function, Toolbox

    calls = []
    requests = []

    async def function(args):
        calls.append(args)
        return "only once"

    box = Toolbox(Tools())
    box.functions["read"] = Function(
        "lookup",
        {"type": "object", "properties": {}, "additionalProperties": False},
        "读",
        function,
    )

    async def endpoint(req):
        requests.append(req.method)
        if len(requests) == 1:
            result = response("")
            result.update(
                id="resp_other",
                output=[
                    {
                        "type": "function_call",
                        "name": "read",
                        "call_id": "fc",
                        "arguments": "{}",
                        "id": "f1",
                    }
                ],
            )
            return sse([{"type": "response.completed", "response": result, "sequence_number": 3}])
        if len(requests) == 2:
            assert "only once" in str(json.loads(req.content)["input"])
            return sse(events("responses")[:-1], done=False)
        assert req.url.params["starting_after"] == "1" and req.url.path.endswith("/resp_1")
        return sse(events("responses")[-1:])

    async with Runtime(recovering(), transport=httpx.MockTransport(endpoint)) as model:
        assert await model.generate(request(tools=box)) == "hello world"
    assert requests == ["POST", "POST", "GET"] and calls == [{}]


@pytest.mark.parametrize("case", ["malformed", "different", "failed", "exhausted"])
async def test_resume_does_not_accept_unrelated_result_or_repeat_terminal_failures(case):
    calls = []

    async def endpoint(req):
        calls.append(req.url.path)
        if req.url.path.endswith("/cancel"):
            return httpx.Response(200, json={**response(), "status": "cancelled"})
        ev = events("responses")
        if len(calls) == 1:
            if case == "malformed":
                ev[0]["response"]["id"] = "../other"
            elif case == "failed":
                ev[-1]["type"] = "response.failed"
                return sse(ev)
            return sse(ev[:2], done=False)
        if case == "different":
            ev[-1]["response"]["id"] = "resp_other"
            return sse(ev[-1:])
        assert req.url.params["starting_after"] == "1"
        return sse([], done=False)

    async with Runtime(
        recovering(retry_transient=2), transport=httpx.MockTransport(endpoint)
    ) as model:
        with pytest.raises(ModelError):
            await model.generate(request())
    assert calls.count("/v1/responses") == 1
    assert calls.count("/v1/responses/resp_1") == int(case in {"different", "exhausted"})
    assert not any("other" in path for path in calls)


async def test_cancelling_background_stream_cancels_remote_response_and_never_resumes():
    started = asyncio.Event()
    calls = []

    class Stuck(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield f"data: {json.dumps(events('responses')[0])}\n\n".encode()
            started.set()
            await asyncio.Event().wait()

    async def endpoint(req):
        calls.append((req.method, req.url.path))
        if len(calls) == 1:
            return httpx.Response(
                200, stream=Stuck(), headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(200, json={**response(), "status": "cancelled"})

    async with Runtime(recovering(), transport=httpx.MockTransport(endpoint)) as model:
        async with asyncio.timeout(2):
            task = asyncio.create_task(model.generate(request()))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert calls == [("POST", "/v1/responses"), ("POST", "/v1/responses/resp_1/cancel")]


async def test_hosted_search_idle_budget_ends_with_search_event():
    stages = []

    class Pause(httpx.AsyncByteStream):
        async def __aiter__(self):
            for item in [
                {
                    "type": "response.web_search_call.searching",
                    "sequence_number": 0,
                    "output_index": 0,
                    "item_id": "s",
                },
                *events("responses")[1:],
            ]:
                yield f"data: {json.dumps(item)}\n\n".encode()
                if item["type"].endswith("searching"):
                    await asyncio.sleep(0.1)

    async def endpoint(req):
        return httpx.Response(200, stream=Pause(), headers={"content-type": "text/event-stream"})

    cfg = OpenAI(api_key="test", stream=True, web_search=True, stream_tool_idle_seconds=1)
    cfg.stream_idle_seconds = 0.04
    async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as model:
        assert (
            await model.generate(request(web_search=True, progress=stages.append)) == "hello world"
        )
    assert stages == ["检索网页", "撰写回答"]


@pytest.mark.parametrize(
    "code,retry", [("rate_limit_exceeded", True), ("insufficient_quota", False)]
)
async def test_only_temporary_rate_limits_before_first_event_are_retried(code, retry):
    called = 0

    async def endpoint(req):
        nonlocal called
        called += 1
        if called == 1:
            return httpx.Response(
                429,
                json={"error": {"message": "hidden", "code": code}},
                headers={"retry-after": "0"},
            )
        return sse(events("responses"))

    cfg = OpenAI(api_key="test", stream=True, retry_transient=1)
    async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as model:
        if retry:
            assert await model.generate(request()) == "hello world"
        else:
            with pytest.raises(ModelError, match="限流"):
                await model.generate(request())
    assert called == 1 + retry


@pytest.mark.parametrize("cause", ["idle", "read", "timeout"])
async def test_stalled_background_stream_resumes_or_cancels_at_overall_deadline(cause):
    calls = []

    class Pause(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield f"data: {json.dumps(events('responses')[0])}\n\n".encode()
            if cause == "read":
                raise httpx.ReadError("closed")
            await asyncio.Event().wait()

    async def endpoint(req):
        calls.append((req.method, req.url.path))
        if len(calls) == 1:
            return httpx.Response(
                200, stream=Pause(), headers={"content-type": "text/event-stream"}
            )
        if req.url.path.endswith("/cancel"):
            return httpx.Response(503, json={"error": {"message": "unsuccessful cancellation"}})
        assert req.url.params["starting_after"] == "0"
        return sse(events("responses")[1:])

    cfg = recovering(timeout_seconds=0.15 if cause == "timeout" else 3)
    cfg.stream_idle_seconds = 2 if cause == "timeout" else 0.08
    async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as model:
        if cause == "timeout":
            with pytest.raises(ModelError, match="超时"):
                await model.generate(request())
            assert calls[-1] == ("POST", "/v1/responses/resp_1/cancel")
        else:
            assert await model.generate(request()) == "hello world"
            assert calls[-1] == ("GET", "/v1/responses/resp_1")
    assert len(calls) == 2


async def test_router_remains_stateless_non_streaming_when_resume_is_on():
    async def endpoint(req):
        data = json.loads(req.content)
        assert not data.get("background") and not data.get("stream") and data["store"] is False
        return httpx.Response(200, json=response("queue"))

    async with Runtime(
        recovering(router_model="mini"), transport=httpx.MockTransport(endpoint)
    ) as model:
        assert await model.route("slow", "new") == "queue"


async def test_only_assistant_output_text_is_eligible_for_the_live_preview():
    draft = {**response("阶段草稿")["output"][0], "phase": "commentary", "id": "draft"}
    result = response("完整答复")
    result["output"].insert(0, draft)
    seen = []

    async def delta(text):
        seen.append(text)

    async def endpoint(req):
        return sse(
            [
                {
                    "type": "response.output_item.added",
                    "item": draft,
                    "output_index": 0,
                    "sequence_number": 0,
                },
                {
                    **events("responses")[1],
                    "delta": "阶段草稿",
                    "item_id": "draft",
                    "sequence_number": 1,
                },
                {
                    "type": "response.reasoning_summary_text.delta",
                    "delta": "摘要",
                    "item_id": "r",
                    "output_index": 1,
                    "summary_index": 0,
                    "sequence_number": 2,
                },
                {
                    **events("responses")[1],
                    "delta": "完整答复",
                    "item_id": "msg_1",
                    "output_index": 2,
                    "sequence_number": 3,
                },
                {"type": "response.completed", "response": result, "sequence_number": 4},
            ]
        )

    async with Runtime(
        OpenAI(api_key="test", stream=True), transport=httpx.MockTransport(endpoint)
    ) as model:
        assert await model.generate(request(on_text=delta)) == "完整答复"
        assert seen == ["完整答复"]
        seen.clear()
        await model.generate(request(on_text=delta, web_search=True))
        assert not seen


async def test_model_specific_idle_and_retry_budget_never_override_global_timeout():
    from kasumi.runtime.streams import Exchange

    cfg = OpenAI(
        api_key="test",
        stream=True,
        stream_idle_seconds=2,
        stream_idle_by_model={"mini": 9},
        stream_tool_idle_seconds=11,
        timeout_seconds=16,
        resume_attempts=2,
    )
    exchange = Exchange(cfg, request())
    assert exchange.idle_budget(0) == 9
    assert exchange.idle_budget(1) == 16
    assert exchange.idle_budget(2) == 16
    assert exchange.idle_budget(1, tool=True) == 11
    from dataclasses import replace

    other = Exchange(cfg, replace(request(), model="fast"))
    assert other.idle_budget(0) == 2 and other.idle_budget(1) == 4 and other.idle_budget(2) == 8
    with pytest.raises(ValueError):
        OpenAI(stream_idle_by_model={"mini": 0})


async def test_second_resume_moves_its_cursor_and_allows_a_slower_connection():
    calls = []

    class Pause(httpx.AsyncByteStream):
        async def __aiter__(self):
            await asyncio.sleep(0.14)
            yield f"data: {json.dumps(events('responses')[2])}\n\n".encode()

    async def endpoint(req):
        calls.append(req.url.params.get("starting_after"))
        if len(calls) < 3:
            return sse(events("responses")[: len(calls)], done=False)
        return httpx.Response(200, stream=Pause(), headers={"content-type": "text/event-stream"})

    cfg = OpenAI(api_key="test", stream=True, stream_idle_seconds=0.05, resume_attempts=2)
    async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as model:
        assert await model.generate(request()) == "hello world"
    assert calls == [None, "0", "1"]
