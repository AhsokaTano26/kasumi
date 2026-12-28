"""Local tool budgets cover the whole turn, including parallel function batches."""

import json
import logging

import httpx
import pytest
from test_adaptive_cache import history_tools, marks, success
from test_prompt_cache import sample
from test_runtime import request
from test_tools import outgoing

from kasumi.config import OpenAI, Tools
from kasumi.runtime import ModelError, pricing
from kasumi.runtime.openai import Runtime
from kasumi.tools import Toolbox, lookup


@pytest.mark.parametrize("expanded", [False, True])
async def test_history_batch_after_five_lookups_preserves_completed_evidence(expanded, caplog):
    caplog.set_level(logging.INFO, logger="kasumi")
    calls, sent = [], []
    box = history_tools(calls, max_rounds=12 if expanded else 4, max_calls=24 if expanded else 6)
    batches = iter([("a",), ("b", "c", "d", "e"), ("f", "g"), ()])

    async def endpoint(req):
        sent.append(json.loads(req.content))
        return success(*next(batches))

    cfg = OpenAI(api_key="fake", web_search=True)
    async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as model:
        prompt = sample(tools=box, drawing_blocked=True, web_search=True, log_id="#1001")
        assert await model.generate(prompt) == "ok"
    assert len(sent) == 4
    assert calls == list("abcdefg" if expanded else "abcde")
    final = sent[-1]
    outputs = [v for v in final["input"] if v.get("type") == "function_call_output"]
    assert [v["call_id"] for v in outputs] == [f"call_{c}" for c in "abcdefg"]
    assert [v.get("call_id") for v in final["input"] if v.get("type") == "function_call"] == [
        v["call_id"] for v in outputs
    ]
    assert all(len(marks(p)) <= 4 for p in sent)
    assert "a" * 800 in str(outputs) and "e" * 800 in str(outputs)
    assert "call_f" not in caplog.text and "a" * 800 not in caplog.text
    assert "轮次=4 用量返回=4/4" in caplog.text
    if expanded:
        assert all(p["tool_choice"] == sent[0]["tool_choice"] for p in sent)
        assert "f" * 800 in str(outputs) and "g" * 800 in str(outputs)
    else:
        assert sent[2]["tool_choice"]["type"] == "allowed_tools"
        assert "共 1 次" in sent[2]["instructions"]
        assert final["tool_choice"] == "none"
        assert "资料不足" in final["instructions"] and "共 1 次" not in final["instructions"]
        assert "未执行" in outputs[-1]["output"] and "未执行" in outputs[-2]["output"]
        assert "本批=2" in caplog.text and "跳过=2" in caplog.text and "调用=5/6" in caplog.text


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
@pytest.mark.parametrize("rounds,per_round", [(12, 1), (6, 4), (12, 2)])
async def test_exact_round_or_call_cap_forces_one_text_only_turn(protocol, rounds, per_round):
    sent, invoked = [], []
    tools = Toolbox(Tools(max_rounds=12, max_calls=24))

    async def read(query):
        invoked.append(query)
        return "本轮资料" + query

    tools.functions["repository"] = lookup("只读", "查资料", read)

    async def endpoint(req):
        payload = json.loads(req.content)
        sent.append(payload)
        if len(sent) > rounds:
            assert payload["tool_choice"] == "none"
            assert "本轮资料" in str(payload)
            assert "资料不足" in str(payload)
            if protocol == "responses":
                return success()
            data = outgoing(protocol)
            data["choices"][0].update(
                finish_reason="stop", message={"role": "assistant", "content": "ok"}
            )
            return httpx.Response(200, json=data)
        assert payload.get("tool_choice") != "none"
        data = outgoing(protocol, number=per_round)
        for i in range(per_round):
            key = f"{len(sent)}-{i}"
            args = json.dumps({"query": key})
            if protocol == "responses":
                data["output"][1 + i].update(call_id=key, id=f"fc_{key}", arguments=args)
            else:
                tool = data["choices"][0]["message"]["tool_calls"][i]
                tool["id"] = key
                tool["function"]["arguments"] = args
        return httpx.Response(200, json=data)

    cfg = OpenAI(api_key="fake", protocol=protocol)
    async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as model:
        assert await model.generate(request(tools=tools)) == "ok"
    assert len(sent) == rounds + 1
    assert len(set(invoked)) == len(invoked) == rounds * per_round
    assert all(body["store"] is False for body in sent)


async def test_provider_cannot_extend_the_final_turn(caplog):
    calls, sent = [], []

    async def endpoint(req):
        sent.append(json.loads(req.content))
        return success("first" if len(sent) == 1 else "extra")

    async with Runtime(OpenAI(api_key="fake"), transport=httpx.MockTransport(endpoint)) as model:
        with pytest.raises(ModelError, match="上限"):
            await model.generate(sample(tools=history_tools(calls, max_calls=1)))
    assert calls == ["first"] and len(sent) == 2 and sent[-1]["tool_choice"] == "none"
    assert "原因=工具收尾仍请求调用" in caplog.text


def test_final_turn_keeps_schema_token_reserve_without_a_search_allowance():
    opts = {"tools": [{"type": "web_search"}], "max_output_tokens": 512}
    auto = pricing.estimate("生成", "gpt-6.3-astra", opts)
    final = pricing.estimate("生成", "gpt-6.3-astra", opts | {"tool_choice": "none"})
    assert auto.base - final.base == pricing.SEARCH
    assert final.base > pricing.estimate("生成", "gpt-6.3-astra", {}).base
