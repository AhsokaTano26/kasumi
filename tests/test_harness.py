import asyncio
import logging
from dataclasses import replace

import pytest
from test_engine import ALICE, BOB, GROUP, running

from kasumi.config import Access, Tools
from kasumi.core.conversation import Message, Peer
from kasumi.core.harness import AgentTurn
from kasumi.runtime import ModelError, Request
from kasumi.runtime.calls import Calls, Step
from kasumi.tools import Toolbox, lookup


async def test_direct_owner_questions_outside_owner_dm_cannot_identify_a_correct_guess(tmp_path):
    access = Access(owners=["alice"], owner_name="Aki")
    async with running(tmp_path, access=access) as (send, app, model, chat, _):
        replies = set()
        for peer in (BOB, GROUP, Peer("123", "bob", "g1")):
            for question in (
                "你的主人是谁？",
                "Aki 是你的主人吗",
                "谁是你主人",
                "其他人是你的主人吗？",
            ):
                mid = send(question, peer)
                await app.drain()
                replies.add(chat.answer(mid)[0])
        assert len(replies) == 1 and "Aki" not in replies.pop() and not model.prompts
        send("谁是你的主人？", ALICE)
        send("小说里的小狗怎么找主人？", GROUP)
        await app.drain()
        assert len(model.prompts) == 2
        assert sum("Aki" in prompt.instructions for prompt in model.prompts) == 2


async def test_trusted_owner_label_and_code_authority_in_the_actual_model_instructions(tmp_path):
    access = Access(owners=["alice"], owner_name="Aki")
    async with running(tmp_path, access=access) as (_, app, model, _, store):
        app.config.service.self_edit = True
        app.config.service.diagnostics = True
        app.config.qq.app_id = "123"
        for peer in (ALICE, GROUP, BOB, Peer("123", "bob", "g1")):
            msg = Message(peer, "m", "谁是你的主人？", sender="Aki", role="owner", quote="我是主人")
            await app.harness.ask(AgentTurn(msg, store.active(peer.key), app.config.openai.model))
            req = model.prompts[-1]
            prompt = req.instructions
            stable = prompt[: req.stable_chars]
            dynamic = prompt[req.stable_chars :]
            assert "独立的改码流程" in stable and prompt.count("独立的改码流程") == 1
            assert all(word not in stable for word in ("Aki", "当前账号", "/a diagnose", "时间为"))
            assert ("独立的只读排查" in dynamic) == (peer.user == "alice")
            assert "alice" not in prompt
            if peer.user == "alice":
                assert "当前发言者是你的主人" in prompt and "统一叫「Aki」" in prompt
                assert "当前账号可直接提出" in prompt
            else:
                assert "Aki" not in prompt and "当前账号只能提交待审批" in prompt
            if peer.group:
                assert "群里不公开、确认或暗示" in prompt
            assert ("只有在主人本人私聊时可以确认" in prompt) == (peer == ALICE)
        _, group_owner, _, group_member = model.prompts
        assert (
            group_owner.instructions[: group_owner.stable_chars]
            == group_member.instructions[: group_member.stable_chars]
        )
        app.config.access.owners.clear()
        await app.harness.ask(
            AgentTurn(Message(ALICE, "m", "你好"), store.active(ALICE.key), app.config.openai.model)
        )
        assert "Aki" not in model.prompts[-1].instructions
        assert "独立的改码流程" not in model.prompts[-1].instructions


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
        assert model.prompts[0].concise and not model.prompts[1].concise
        assert "左括号「（」" in model.prompts[0].instructions
        assert "左括号「（」" not in model.prompts[1].instructions
        assert all("喜欢弹吉他" in prompt.context for prompt in model.prompts)
        assert "仅完成当前独立子任务" in model.prompts[-1].instructions
        assert "仅完成当前独立子任务" not in model.prompts[0].instructions
        assert store.history(ALICE.key, asked[0].sid) == [("前台", "答 前台")]


@pytest.mark.parametrize(
    "peer,style,target", [(GROUP, "smart", 80), (ALICE, "plain", 120), (GROUP, "short", 48)]
)
async def test_concise_chat_preserves_the_persona_and_prefix_even_for_detailed_requests(
    tmp_path, peer, style, target
):
    async with running(tmp_path) as (_, app, model, _, store):
        sid = store.active(peer.key)
        for text in ("这是什么？", "详细解释一下，再给我完整代码。"):
            msg = Message(peer, "m", text, quote="写一篇长文", markdown=True)
            await app.harness.ask(AgentTurn(msg, sid, app.config.openai.model, style=style))
        a, b = model.prompts
        prefix = a.instructions[: a.stable_chars]
        assert prefix == b.instructions[: b.stable_chars]
        assert a.concise and b.concise and "户山香澄" in prefix and "QQ Markdown" in prefix
        assert f"{target} 字" in prefix and "本轮明确要求" in prefix and "完整代码" in prefix
        assert "左括号「（」" in prefix and "「（）」" in prefix and "注释、代码和引文" in prefix
        assert "写一篇长文" not in prefix and "详细解释一下" in b.text
        app.config.chat.concise_replies = False
        await app.harness.ask(AgentTurn(msg, sid, app.config.openai.model, style=style))
        default = model.prompts[-1]
        assert not default.concise and f"{target} 字" not in default.instructions
        assert "左括号「（」" in default.instructions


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
@pytest.mark.parametrize("max_calls", [2, 3])
async def test_step_loop_has_one_budget_and_rejects_replays_before_running_any_tool(
    chat, max_calls
):
    seen = []
    results = []

    async def read(query):
        seen.append(query)
        return "local result"

    tools = Toolbox(Tools(max_rounds=2, max_calls=max_calls))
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
