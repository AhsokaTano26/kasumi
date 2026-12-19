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
    assert "超时" not in line and "失败" not in line


@pytest.mark.parametrize(
    "status, code, reason",
    [
        (503, "server_error", "服务端错误"),
        (502, "private-code", "服务端错误"),
        (429, "insufficient_quota", "额度不足"),
        (429, "credit_balance_exhausted", "额度不足"),
        (429, "rate_limit_exceeded", "服务限流"),
        (401, "invalid_api_key", "鉴权失败"),
        (400, "context_length_exceeded", "上下文过长"),
        (404, "model_not_found", "模型不可用"),
        (422, "private-code", "请求参数错误"),
    ],
)
async def test_http_failure_preserves_safe_status_and_code_at_warning(status, code, reason, caplog):
    caplog.set_level(logging.WARNING, logger="kasumi")

    def provider(req):
        return httpx.Response(
            status,
            headers={"x-request-id": "private-id"},
            json={"error": {"code": code, "message": "private-body", "type": "private-type"}},
        )

    cfg = OpenAI(api_key="private-key", base_url="https://private-host.example/v1")
    async with Runtime(cfg, transport=httpx.MockTransport(provider)) as model:
        with pytest.raises(ModelError) as caught:
            await model.generate(request(log_id="#25"))
    [line] = reports(caplog)
    assert "#25 生成失败" in line and f"原因={reason}" in line and f"HTTP={status}" in line
    assert ("错误码=" + code in line) == (code != "private-code")
    assert "用量返回=0/1" in line and "total_tokens=-" in line and "web_search_calls=-" in line
    assert "private-" not in caplog.text + str(caught.value)
    assert all(token not in str(caught.value) for token in ("HTTP=", code, "阶段="))


@pytest.mark.parametrize(
    "error, reason",
    [
        (httpx.ConnectTimeout, "连接超时"),
        (httpx.ReadTimeout, "读取超时"),
        (httpx.WriteTimeout, "写入超时"),
        (httpx.PoolTimeout, "连接池等待超时"),
        (httpx.ConnectError, "连接失败"),
        (httpx.RemoteProtocolError, "远端协议错误"),
    ],
)
async def test_sdk_transport_errors_keep_the_network_stage_without_details(error, reason, caplog):
    def provider(req):
        raise error("private-address", request=req)

    cfg = OpenAI(api_key="private-key", timeout_seconds=60)
    async with Runtime(cfg, transport=httpx.MockTransport(provider)) as model:
        with pytest.raises(ModelError):
            await model.generate(request(log_id="#18"))
    [line] = reports(caplog)
    result = "超时" if issubclass(error, httpx.TimeoutException) else "失败"
    assert f"#18 生成{result}" in line and f"原因={reason}" in line
    assert "整轮上限=60s" in line and "原因=整轮超时" not in line and "HTTP=" not in line
    assert "private-" not in caplog.text


@pytest.mark.parametrize(
    "protocol, stream, reason",
    [
        ("responses", False, "整轮超时"),
        ("responses", True, "流式空闲超时"),
        ("chat_completions", True, "流式空闲超时"),
    ],
)
async def test_deadlines_are_identified_by_the_timer_that_fired(protocol, stream, reason, caplog):
    async def provider(req):
        await asyncio.Event().wait()

    cfg = OpenAI(
        api_key="private-key",
        protocol=protocol,
        stream=stream,
        timeout_seconds=2 if stream else 0.05,
        stream_idle_seconds=0.05,
    )
    async with Runtime(cfg, transport=httpx.MockTransport(provider)) as model:
        with pytest.raises(ModelError, match="等待模型回复超时"):
            await model.generate(request(log_id="#29"))
    [line] = reports(caplog)
    assert "#29 生成超时" in line and f"原因={reason}" in line
    assert ("空闲上限=0.05s" if stream else "整轮上限=0.05s") in line
    assert "阶段=等待模型响应" in line and re.search(r"整轮耗时=\d+ms", line)
    assert "重试=0" in line and "续读=0" in line and "private-" not in caplog.text


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
async def test_image_deadline_covers_both_http_and_generation_without_replay(protocol, caplog):
    calls = []

    async def provider(req):
        calls.append(req.extensions["timeout"]["read"])
        await req.extensions["trace"]("http11.receive_response_headers.started", {})
        await asyncio.Event().wait()

    cfg = OpenAI(
        api_key="test",
        protocol=protocol,
        timeout_seconds=0.03,
        vision_timeout_seconds=0.12,
        retry_transient=2,
    )
    async with Runtime(cfg, transport=httpx.MockTransport(provider)) as model:
        for prompt in (request(images=("private-image",)), request()):
            with pytest.raises(ModelError, match="超时"):
                await model.generate(prompt)
    assert calls == [0.12, 0.03]
    a, b = reports(caplog)
    assert "整轮上限=0.12s" in a and "整轮上限=0.03s" in b
    assert "网络阶段=等待响应头" in a and "重试=0" in a
    assert "private-image" not in caplog.text


async def test_image_can_complete_after_text_deadline():
    async def provider(req):
        await asyncio.sleep(0.07)
        return httpx.Response(200, json=response())

    cfg = OpenAI(api_key="test", timeout_seconds=0.03, vision_timeout_seconds=0.5)
    async with Runtime(cfg, transport=httpx.MockTransport(provider)) as model:
        assert await model.generate(request(images=("image",))) == "你好"


@pytest.mark.parametrize(
    "stage,error",
    [("connect_tcp", httpx.ConnectTimeout), ("start_tls", httpx.ConnectError)],
)
async def test_setup_failure_reconnects_once_inside_one_generation(stage, error, caplog):
    caplog.set_level(logging.INFO, logger="kasumi")
    attempts = []

    async def provider(req):
        attempts.append(req.extensions["timeout"])
        if len(attempts) == 1:
            await req.extensions["trace"](f"connection.{stage}.started", {"host": "private-host"})
            raise error("private-failure", request=req)
        return httpx.Response(200, json=response())

    cfg = OpenAI(api_key="private-key", timeout_seconds=90, vision_timeout_seconds=120)
    stages = []
    async with Runtime(cfg, transport=httpx.MockTransport(provider)) as model:
        assert await model.generate(request(log_id="#9598", progress=stages.append)) == "你好"
    assert stages == ["等待模型服务恢复", "生成回答"]
    assert [(a["connect"], a["read"]) for a in attempts] == [(8, 90), (8, 90)]
    [line] = reports(caplog)
    assert "重试=1" in line and "轮次=1" in line and "生成完成" in line
    assert "模型重试 #9598" in caplog.text and "网络阶段=" in caplog.text
    assert "private-" not in caplog.text


@pytest.mark.parametrize("stream", [True, False])
async def test_retry_only_during_setup_never_after_sending_request(stream):
    sent = []

    async def provider(req):
        sent.append(req)
        trace = req.extensions["trace"]
        await trace("http11.send_request_headers.started", {})
        # A redirect can open another connection after the original POST was sent.
        await trace("connection.connect_tcp.started", {})
        raise httpx.ConnectTimeout("private-host", request=req)

    cfg = OpenAI(api_key="private-key", stream=stream, retry_transient=2)
    async with Runtime(cfg, transport=httpx.MockTransport(provider)) as model:
        with pytest.raises(ModelError, match="超时"):
            await model.generate(request())
    assert len(sent) == 1


async def test_headers_stall_is_not_replayed_or_reported_as_a_connect_error(caplog):
    attempts = []

    async def provider(req):
        attempts.append(req.extensions["timeout"])
        await req.extensions["trace"]("http11.receive_response_headers.started", {})
        await asyncio.Event().wait()

    cfg = OpenAI(api_key="private-key", timeout_seconds=0.1, connect_timeout_seconds=0.02)
    async with Runtime(cfg, transport=httpx.MockTransport(provider)) as model:
        with pytest.raises(ModelError, match="等待模型回复超时") as exc:
            await model.generate(request(log_id="#9129"))
    assert "未自动重发" in str(exc.value)
    assert [(a["connect"], a["read"]) for a in attempts] == [(0.02, 0.1)]
    [line] = reports(caplog)
    assert "网络阶段=等待响应头" in line and "重试=0" in line
    assert "原因=整轮超时" in line and "private-" not in caplog.text


async def test_repeated_connect_timeout_stops_after_one_retry(caplog):
    attempts = []

    async def provider(req):
        attempts.append(req.extensions["timeout"])
        await req.extensions["trace"]("connection.connect_tcp.started", {})
        raise httpx.ConnectTimeout("private-host", request=req)

    cfg = OpenAI(api_key="private-key", connect_timeout_seconds=3, vision_timeout_seconds=120)
    async with Runtime(cfg, transport=httpx.MockTransport(provider)) as model:
        with pytest.raises(ModelError, match="连接模型服务超时"):
            await model.generate(request(images=("private-image",)))
    assert [(a["connect"], a["read"]) for a in attempts] == [(3, 120), (3, 120)]
    [line] = reports(caplog)
    assert "重试=1" in line and "网络阶段=建立连接" in line and "private-" not in caplog.text


@pytest.mark.parametrize(
    "error,options",
    [
        (httpx.ConnectTimeout, {"retry_transient": 0}),
        (httpx.ConnectError, {"connect_retries": 0, "retry_transient": 2}),
        (httpx.ConnectTimeout, {"timeout_seconds": 0.25}),
        (httpx.ReadTimeout, {"retry_transient": 2}),
        (httpx.WriteTimeout, {"retry_transient": 2}),
        (httpx.PoolTimeout, {"retry_transient": 2}),
    ],
)
async def test_reconnect_requires_budget_permission_and_an_unambiguous_error(error, options):
    attempts = []

    def provider(req):
        attempts.append(req.extensions["timeout"])
        raise error("offline", request=req)

    cfg = OpenAI(api_key="test", **options)
    async with Runtime(cfg, transport=httpx.MockTransport(provider)) as model:
        with pytest.raises(ModelError):
            await model.generate(request())
    assert len(attempts) == 1
    assert attempts[0]["connect"] == min(8, cfg.timeout_seconds)


async def test_success_after_retry_reports_safe_reason_and_one_logical_round(caplog):
    caplog.set_level(logging.INFO, logger="kasumi")
    replies = iter(
        [
            httpx.Response(503, json={"error": {"code": "private-code", "message": "private"}}),
            httpx.Response(200, json=response()),
        ]
    )
    cfg = OpenAI(api_key="private-key", retry_transient=1)
    async with Runtime(cfg, transport=httpx.MockTransport(lambda req: next(replies))) as model:
        assert await model.generate(request(log_id="#9")) == "你好"
    [line] = reports(caplog)
    assert "生成完成" in line and "重试=1" in line and "轮次=1" in line
    assert "模型重试 #9" in caplog.text and "HTTP=503" in caplog.text
    assert "private" not in caplog.text


async def test_turn_deadline_in_tool_is_not_misreported_as_a_slow_api(caplog):
    async def invoke(name, args):
        await asyncio.Event().wait()

    tools = SimpleNamespace(
        config=SimpleNamespace(max_rounds=2, max_calls=2),
        definitions=lambda: [],
        functions={},
        invoke=invoke,
    )
    cfg = OpenAI(api_key="private-key", timeout_seconds=0.1)
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=outgoing("responses")))
    async with Runtime(cfg, transport=transport) as model:
        with pytest.raises(ModelError, match="超时"):
            await model.generate(request(tools=tools))
    [line] = reports(caplog)
    assert "原因=整轮超时" in line and "阶段=执行本地工具" in line
    assert "private-" not in caplog.text


async def test_parallel_calls_cannot_leak_transport_stages_or_trace_payloads(caplog):
    gate = asyncio.Barrier(2)

    async def provider(req):
        trace = req.extensions["trace"]
        stage = {
            "first": "connection.start_tls.started",
            "second": "http11.receive_response_headers.started",
        }[json.loads(req.content)["input"][-1]["content"]]
        await trace(stage, {"request": "private-request"})
        await trace("http11.private-event.started", {"reason": "private-reason"})
        await gate.wait()
        raise httpx.ReadTimeout("private-host", request=req)

    cfg = OpenAI(api_key="private-key")
    async with Runtime(cfg, transport=httpx.MockTransport(provider)) as model:
        from dataclasses import replace

        async def run(name, log_id):
            with pytest.raises(ModelError):
                await model.generate(replace(request(log_id=log_id), text=name))

        async with asyncio.timeout(3):
            await asyncio.gather(run("first", "#18"), run("second", "#29"))
    lines = sorted(reports(caplog))
    assert len(lines) == 2
    assert "#18" in lines[0] and "网络阶段=TLS握手" in lines[0]
    assert "#29" in lines[1] and "网络阶段=等待响应头" in lines[1]
    assert "private-" not in caplog.text
