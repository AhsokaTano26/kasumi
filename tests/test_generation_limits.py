"""Exercise the SDK and the chat boundary without contacting a provider."""

import json
from contextlib import closing

import httpx
import pytest
from test_engine import ALICE, LocalChat
from test_runtime import request, response
from test_streams import chunk, sse

from kasumi.config import QQ, Access, Chat, OpenAI, Settings
from kasumi.core.conversation import Message
from kasumi.core.engine import Engine
from kasumi.core.sessions import Store
from kasumi.runtime import ModelError
from kasumi.runtime.openai import Runtime


def stopped(status, reason):
    return {
        **response("private fragment"),
        "status": status,
        "incomplete_details": {"reason": reason} if reason else None,
        "error": {"code": "unknown", "message": "private error"},
        "usage": {
            "input_tokens": 120,
            "output_tokens": 1200,
            "total_tokens": 1320,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 1190},
        },
    }


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "status, reason, expected",
    [
        ("incomplete", "max_output_tokens", "输出上限"),
        ("incomplete", "content_filter", "内容过滤"),
        ("failed", None, "失败"),
        ("cancelled", None, "取消"),
        ("incomplete", "private unknown", "完整"),
    ],
)
async def test_response_end_reasons_are_distinct_terminal_and_sanitized(
    stream, status, reason, expected, caplog
):
    calls = []

    def provider(req):
        calls.append(req.url.path)
        data = stopped(status, reason)
        if stream:
            return sse([{"type": f"response.{status}", "response": data, "sequence_number": 1}])
        return httpx.Response(200, json=data)

    cfg = OpenAI(
        api_key="private key", stream=stream, retry_transient=2, resume_attempts=int(stream)
    )
    async with Runtime(cfg, transport=httpx.MockTransport(provider)) as model:
        with pytest.raises(ModelError, match=expected) as exc:
            await model.generate(request())
    assert ("输出上限" in str(exc.value)) == (reason == "max_output_tokens")
    assert calls == ["/v1/responses"]
    assert "private" not in str(exc.value) + caplog.text
    assert "output_tokens=1200" in caplog.text and "reasoning_tokens=1190" in caplog.text
    assert "limit=1200" in caplog.text


@pytest.mark.parametrize(
    "reason, expected", [("length", "输出上限"), ("content_filter", "内容过滤")]
)
@pytest.mark.parametrize("stream", [False, True])
async def test_chat_stop_reason_is_also_checked_before_using_partial_text(
    reason, expected, stream, caplog
):
    calls = []

    def provider(req):
        calls.append(req.url.path)
        if stream:
            return sse([chunk("private fragment"), chunk(reason=reason)])
        return httpx.Response(
            200,
            json={
                "object": "chat.completion",
                "id": "chat_test",
                "model": "mini",
                "created": 1,
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": reason,
                        "message": {
                            "role": "assistant",
                            "content": "private fragment",
                        },
                    }
                ],
                "usage": {
                    "completion_tokens": 333,
                    "prompt_tokens": 10,
                    "total_tokens": 343,
                    "completion_tokens_details": {"reasoning_tokens": 330},
                },
            },
        )

    cfg = OpenAI(
        api_key="private key", protocol="chat_completions", stream=stream, max_output_tokens=333
    )
    async with Runtime(cfg, transport=httpx.MockTransport(provider)) as model:
        with pytest.raises(ModelError, match=expected) as exc:
            await model.generate(request())
    assert "private" not in str(exc.value) + caplog.text
    assert calls == ["/v1/chat/completions"]
    assert "limit=333" in caplog.text
    if not stream:
        assert "output_tokens=333" in caplog.text and "reasoning_tokens=330" in caplog.text


async def test_reasoning_only_limit_reaches_chat_and_jobs_without_saving_a_turn(tmp_path, caplog):
    payloads = []

    def provider(req):
        payloads.append(json.loads(req.content))
        if len(payloads) == 1:
            data = stopped("incomplete", "max_output_tokens")
            data["output"] = [{"type": "reasoning", "id": "hidden", "summary": []}]
            data["usage"]["output_tokens_details"]["reasoning_tokens"] = 1200
            return httpx.Response(200, json=data)
        return httpx.Response(200, json=response("听到啦！"))

    cfg = Settings(
        home=tmp_path,
        qq=QQ(app_id=ALICE.bot),
        access=Access(owners=[ALICE.user]),
        chat=Chat(debounce_ms=0),
        openai=OpenAI(api_key="private key"),
    )
    channel = LocalChat()
    async with Runtime(cfg.openai, transport=httpx.MockTransport(provider)) as model:
        with closing(Store(cfg.database, 16, 10000)) as state:
            app = Engine(cfg, state, model, channel)
            try:
                app.submit(Message(ALICE, "m1", "private question"))
                await app.drain()
                assert "输出上限" in channel.answer("m1")[0] and len(payloads) == 1
                assert not state.history(ALICE.key, state.active(ALICE.key))
                app.submit(Message(ALICE, "jobs", "/a jobs"))
                await app.drain()
                assert "输出上限" in channel.answer("jobs")[0]
                assert "private" not in channel.answer("jobs")[0] + caplog.text
                app.submit(Message(ALICE, "m2", "下一句"))
                await app.drain()
                assert channel.answer("m2") == ["听到啦！"] and len(payloads) == 2
                assert "private question" not in str(payloads[-1])
            finally:
                await app.close()


@pytest.mark.parametrize(
    "code, label",
    [
        ("rate_limit_exceeded", "限流"),
        ("context_length_exceeded", "上下文"),
        ("private provider detail", "生成失败"),
    ],
)
async def test_failed_response_does_not_confuse_provider_errors_with_output_limit(
    code, label, caplog
):
    data = stopped("failed", None)
    data["error"]["code"] = code
    data["usage"]["output_tokens_details"]["reasoning_tokens"] = "private detail"
    async with Runtime(
        OpenAI(api_key="offline"),
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=data)),
    ) as model:
        with pytest.raises(ModelError, match=label) as exc:
            await model.generate(request())
    assert "private" not in str(exc.value) + caplog.text
    assert "输出上限" not in str(exc.value)
    assert "reasoning_tokens=-" in caplog.text


async def test_incomplete_response_never_runs_an_emitted_tool_call():
    from kasumi.config import Tools
    from kasumi.tools import Function, Toolbox

    tool_calls = []

    async def run(args):
        tool_calls.append(args)
        return "result"

    box = Toolbox(Tools())
    box.functions["lookup"] = Function("test", {"type": "object", "properties": {}}, "查资料", run)
    data = stopped("incomplete", "max_output_tokens")
    data["output"] = [
        {"type": "function_call", "id": "f", "name": "lookup", "call_id": "c", "arguments": "{}"}
    ]
    async with Runtime(
        OpenAI(api_key="offline"),
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=data)),
    ) as model:
        with pytest.raises(ModelError, match="输出上限"):
            await model.generate(request(tools=box))
    assert not tool_calls


async def test_context_window_http_error_is_not_presented_as_a_token_output_problem(caplog):
    def provider(req):
        return httpx.Response(
            400, json={"error": {"code": "context_length_exceeded", "message": "private data"}}
        )

    async with Runtime(OpenAI(api_key="offline"), transport=httpx.MockTransport(provider)) as model:
        with pytest.raises(ModelError, match="上下文") as exc:
            await model.generate(request())
    assert "private" not in str(exc.value) + caplog.text
