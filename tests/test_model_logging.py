"""Use the actual SDK with local HTTP and SSE responses."""

import asyncio
import json
import logging
import re
from types import SimpleNamespace

import httpx
import pytest
from test_generation_limits import stopped
from test_runtime import request, response
from test_streams import chunk, events, sse
from test_tools import outgoing

from kasumi.config import OpenAI
from kasumi.runtime import ModelError
from kasumi.runtime.openai import Runtime


def usage(protocol="responses"):
    inp, out = ("input", "output") if protocol == "responses" else ("prompt", "completion")
    return {
        f"{inp}_tokens": 12,
        f"{out}_tokens": 8,
        "total_tokens": 20,
        f"{inp}_tokens_details": {"cached_tokens": 5},
        f"{out}_tokens_details": {"reasoning_tokens": 3},
    }


def reports(caplog):
    return [m for m in caplog.messages if "模型耗时=" in m]


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
@pytest.mark.parametrize("stream", [False, True])
async def test_model_elapsed_and_actual_usage_for_each_transport(protocol, stream, caplog):
    caplog.set_level(logging.DEBUG, logger="kasumi")
    payloads = []

    def provider(req):
        payloads.append(json.loads(req.content))
        counts = usage(protocol)
        if stream:
            data = events(protocol)
            if protocol == "responses":
                data[-1]["response"]["usage"] = counts
            else:
                data.append({**chunk(), "choices": [], "usage": counts})
            return sse(data)
        if protocol == "responses":
            body = response("private-answer")
        else:
            body = {
                **outgoing(protocol),
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "private-answer"},
                    }
                ],
            }
        return httpx.Response(200, json={**body, "usage": counts})

    cfg = OpenAI(api_key="private-key", protocol=protocol, stream=stream)
    async with Runtime(cfg, transport=httpx.MockTransport(provider)) as model:
        assert await model.generate(request()) == ("hello world" if stream else "private-answer")
    assert len(payloads) == 1
    if stream and protocol == "chat_completions":
        assert payloads[0]["stream_options"] == {"include_usage": True}
    else:
        assert "stream_options" not in payloads[0]
    [line] = reports(caplog)
    assert "生成" in line and "mini" in line and re.search(r"模型耗时=\d+ms", line)
    assert "input_tokens=12 output_tokens=8 total_tokens=20" in line
    assert "cached_tokens=5 reasoning_tokens=3" in line
    assert all(secret not in caplog.text for secret in ("private-", "hello world", "问题", "上次"))


@pytest.mark.parametrize("partial", [True, False])
async def test_tools_sum_usage_once_and_never_treat_missing_as_zero(partial, caplog):
    caplog.set_level(logging.INFO, logger="kasumi")

    async def invoke(name, args):
        return "private-result"

    tools = SimpleNamespace(
        config=SimpleNamespace(max_rounds=2, max_calls=2),
        definitions=lambda: [],
        functions={},
        invoke=invoke,
    )
    bodies = iter(
        [
            {**outgoing("responses"), "usage": usage()},
            {**response("private-answer"), "usage": None if partial else usage()},
        ]
    )
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=next(bodies)))
    async with Runtime(OpenAI(api_key="private-key"), transport=transport) as model:
        assert await model.generate(request(tools=tools)) == "private-answer"
    [line] = reports(caplog)
    assert "轮次=2" in line
    if partial:
        assert "total_tokens=-" in line and "用量返回=1/2" in line
    else:
        assert "input_tokens=24 output_tokens=16 total_tokens=40" in line
        assert "cached_tokens=10 reasoning_tokens=6" in line
    assert "private-" not in caplog.text


@pytest.mark.parametrize("stream", [True, False])
async def test_stopped_generation_reports_usage_and_timing_without_raw_reason(stream, caplog):
    caplog.set_level(logging.INFO, logger="kasumi")
    data = stopped("incomplete", "private-reason")

    def provider(req):
        if stream:
            return sse([{"type": "response.incomplete", "response": data, "sequence_number": 1}])
        return httpx.Response(200, json=data)

    async with Runtime(
        OpenAI(api_key="private", stream=stream), transport=httpx.MockTransport(provider)
    ) as model:
        with pytest.raises(ModelError):
            await model.generate(request())
    [line] = reports(caplog)
    assert "失败" in line and "total_tokens=1320" in line
    assert "private" not in caplog.text


async def test_usage_unavailable_and_cancelled_requests_emit_safe_summaries(caplog):
    caplog.set_level(logging.INFO, logger="kasumi")
    arrived = asyncio.Event()

    async def provider(req):
        arrived.set()
        await asyncio.Event().wait()

    async with Runtime(OpenAI(api_key="private"), transport=httpx.MockTransport(provider)) as model:
        task = asyncio.create_task(model.generate(request()))
        await asyncio.wait_for(arrived.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    [line] = reports(caplog)
    assert "取消" in line and "total_tokens=-" in line
    assert "private" not in caplog.text
