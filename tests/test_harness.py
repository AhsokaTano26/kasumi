import asyncio
import logging
from dataclasses import replace

import pytest
from test_engine import ALICE, BOB, GROUP, running

from kasumi.config import Access, Tools
from kasumi.core.conversation import Message
from kasumi.core.harness import AgentTurn
from kasumi.runtime import ModelError, Request
from kasumi.runtime.calls import Calls, Step
from kasumi.tools import Toolbox, lookup


async def test_same_harness_handles_foreground_and_worker_with_different_context(
    tmp_path, monkeypatch
):
    async with running(tmp_path, access=Access(owners=["alice"])) as (send, app, model, _, store):
        asked = []
        original = app.harness.ask

        async def record(turn):
            asked.append(turn)
            return await original(turn)

        monkeypatch.setattr(app.harness, "ask", record)
        send("/a remember 喜欢弹吉他")
        send("前台")
        await app.drain()
        send("/a bg 后台")
        await app.drain()
        await app.workers.wait()
        assert [turn.background for turn in asked] == [False, True]
        assert all("喜欢弹吉他" in prompt.context for prompt in model.prompts)
        assert "仅完成当前独立子任务" in model.prompts[-1].instructions
        assert "仅完成当前独立子任务" not in model.prompts[0].instructions
        assert store.history(ALICE.key, asked[0].sid) == [("前台", "答 前台")]


async def test_harness_gates_direct_invocations_and_rechecks_lease(tmp_path):
    async with running(tmp_path, access=Access(owners=["alice"])) as (_, app, model, _, store):
        turn = AgentTurn(
            message=Message(ALICE, "m", "问题"),
            sid=store.active(ALICE.key),
            model=app.config.openai.model,
            background=True,
        )
        for peer in (BOB, GROUP):
            with pytest.raises(ModelError):
                await app.harness.ask(replace(turn, message=Message(peer, "m", "问题")))
        with pytest.raises(ModelError):
            await app.harness.ask(replace(turn, model="never-allowed"))
        with pytest.raises(asyncio.CancelledError):
            await app.harness.ask(replace(turn, progress=lambda stage: False))
        app.config.access.ignored_users.append("alice")
        with pytest.raises(ModelError):
            await app.harness.ask(replace(turn, background=False))
        assert not model.prompts


async def test_harness_inspects_final_inputs_without_logging_contents_or_writing(tmp_path, caplog):
    async with running(tmp_path) as (_, app, model, _, store):
        sid = store.active(BOB.key)
        turn = AgentTurn(
            message=Message(BOB, "secret-id", "私有内容", log_id="#16"),
            model=app.config.openai.model,
            sid=sid,
            images=("data:image/png;base64,secret",),
            pdf="data:application/pdf;base64,secret",
        )
        with caplog.at_level(logging.INFO):
            reply = await app.harness.ask(turn)
        assert reply.answer == "答 私有内容"
        assert reply.request == model.prompts[0]
        assert "模型输入 #16 前台" in caplog.text and "图片=1 PDF=1" in caplog.text
        assert not any(value in caplog.text for value in ("私有内容", "secret", "bob", sid))
        assert store.history(BOB.key, sid) == []


async def test_harness_drops_reply_when_authorization_changes_midflight(tmp_path):
    async with running(tmp_path) as (_, app, model, _, store):
        sid = store.active(BOB.key)
        turn = AgentTurn(Message(BOB, "m", "slow"), sid, app.config.openai.model)
        pending = asyncio.create_task(app.harness.ask(turn))
        await model.started.wait()
        app.config.access.ignored_users.append("bob")
        model.release.set()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert store.history(BOB.key, sid) == []


@pytest.mark.parametrize("chat", [True, False])
async def test_step_loop_has_one_budget_and_rejects_replays_before_running_any_tool(chat):
    seen = []
    results = []

    async def read(query):
        seen.append(query)
        return "local result"

    tools = Toolbox(Tools(max_rounds=2, max_calls=3))
    tools.functions["read"] = lookup("read", "查询本地历史", read)
    loop = Calls(Request("model", "instructions", [], "?", tools=tools))

    async def step(outputs):
        results.append(outputs)
        if not outputs:
            return Step("partial", [("first", "read", '{"query":"ok"}')])
        return Step("", [("next", "read", '{"query":"unexpected"}'), ("first", "read", "{}")])

    with pytest.raises(ModelError, match="无效"):
        await loop.run(step, chat=chat)
    assert seen == ["ok"]
    assert results[1][0]["content" if chat else "output"] == "local result"
