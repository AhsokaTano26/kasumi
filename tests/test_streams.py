import asyncio
import json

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
async def test_streaming_tool_calls_reuse_the_same_budget_and_finalise_once(protocol):
    from kasumi.config import Tools
    from kasumi.tools import Function, Toolbox

    invoked = []

    async def call(args):
        invoked.append(args)
        return "found"

    box = Toolbox(Tools())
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
        assert await model.generate(request(tools=box)) == "hello world"
    assert len(requests) == 2 and invoked == [{}] and "found" in str(requests[-1])
