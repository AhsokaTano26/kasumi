"""The model can reuse authorized background without treating it as instructions."""

import json
import time
from dataclasses import replace

import httpx
import pytest
from test_adaptive_cache import extended, marks, success
from test_engine import ALICE, GROUP
from test_management import server
from test_prompt_cache import MODEL, layout, sample
from test_recall import MEMBER, enabled, record
from test_room_prefix import material

from kasumi.config import Management, OpenAI
from kasumi.core.conversation import Message
from kasumi.management.recall import Result
from kasumi.runtime import cache
from kasumi.runtime.openai import Runtime


async def test_public_history_rules_are_reusable_but_identity_evidence_and_access_are_live(
    tmp_path, monkeypatch
):
    opts = enabled()
    async with server(tmp_path, Management(), history=opts) as (send, _, app, _, admin):
        replies = iter(
            (
                Result(),
                Result("仅当次可见的事迹", count=1, subject=MEMBER.user, longitudinal=True),
                Result("不能确定人物", subject=""),
                Result(),
                Result("单次回答的参考记录", count=1),
            )
        )

        async def recall(*args):
            return next(replies)

        monkeypatch.setattr(admin.recall, "context", recall)
        for text in ("你好", "再说说他的变化", "重名的呢"):
            await send(text, GROUP)
        empty, target, ambiguous = app.model.prompts
        rule = "核对发言者和日期"
        assert rule not in empty.instructions
        for req in (target, ambiguous):
            stable = req.instructions[: req.stable_chars]
            assert stable == empty.instructions[: empty.stable_chars]
            assert req.instructions[req.stable_chars :].startswith(empty.history_rules)
            assert rule in empty.history_rules and req.instructions.count(rule) == 1
            assert all(
                s not in stable for s in ("仅当次可见", "不能确定人物", "本轮核对人物", "所指成员")
            )
        assert "仅当次可见" in target.context and "仅当次可见" not in target.instructions
        assert "所指成员与当前发言者是两个人" in target.instructions[target.stable_chars :]
        assert "长期变化" in target.instructions[target.stable_chars :]
        assert "不外传或用于联网" in target.instructions[target.stable_chars :]
        assert "资料不足可用 qq_history" in target.instructions[target.stable_chars :]
        assert (
            ambiguous.blocked_history_guide
            and "资料不足可用 qq_history" not in ambiguous.instructions
        )
        # A notice about an unresolved identity must not start a longer
        # prefix. If an authorized turn has warmed it, keep the public rule.
        sent = []

        async def endpoint(request):
            sent.append(json.loads(request.content))
            return success()

        async with Runtime(
            OpenAI(api_key="unused"), transport=httpx.MockTransport(endpoint)
        ) as runtime:
            for req in (target, ambiguous):
                await runtime.generate(replace(req, model=MODEL))
        assert rule in str(sent[0]["input"][0])
        assert sent[0]["input"][0] == sent[1]["input"][0]
        assert sent[1]["tool_choice"] == "none"
        assert rule not in sent[1]["instructions"]
        assert "不能调用 qq_history" in sent[1]["instructions"]
        assert "仅当次可见" not in str(sent[1])
        opts.model_search_groups.clear()
        await send("撤销后", GROUP)
        assert rule not in app.model.prompts[-1].instructions
        opts.model_search_groups.append("g1")
        app.config.openai.prompt_cache = False
        await send("常规输入", GROUP)
        last = app.model.prompts[-1]
        assert rule in last.instructions[last.stable_chars :] and last.instructions.count(rule) == 1


@pytest.mark.parametrize("memory,budget", [(False, 2000), (True, 159)])
async def test_history_tool_alone_does_not_add_unused_automatic_recall_instructions(
    tmp_path, memory, budget
):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, _):
        app.config.memory.enabled = memory
        app.config.memory.recall_chars = budget
        await send("你好", GROUP)
        request = app.model.prompts[-1]
        assert "qq_history" in request.tools.functions
        assert "核对发言者和日期" not in request.instructions


def part(items, word):
    result = [item for item in items if word in material(item)]
    assert len(result) == 1 and result[0].get("role") == "user"
    return result[0]


async def test_verified_self_reports_stay_stable_as_topics_and_scene_change(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        send,
        _,
        app,
        _,
        admin,
    ):
        a = admin.archive
        record(a, "我叫春晓。我喜欢陶艺。", 2, peer=GROUP)
        await send("你好", GROUP)
        first = app.model.prompts[-1]
        for i in range(2):
            a.capture(
                Message(GROUP, f"p{i}", "最近看看吉他演奏", ambient=True, sent_at=int(time.time()))
            )
        a.capture(Message(GROUP, "p3", "我喜欢酸奶。", ambient=True, sent_at=int(time.time())))
        app.submit(Message(GROUP, "m2", "晚上好", sender="新群名片"))
        await app.drain()
        second = app.model.prompts[-1]
        one, two = (layout(req)[0] for req in (first, second))
        assert first.profile_end == second.profile_end > 0
        assert one[1] == two[1] == part(two, "陶艺")
        assert "春晓" in material(two[1]) and "话题" not in material(two[1])
        assert all(w not in material(two[:2]) for w in ("酸奶", "新群名片", "常聊"))
        assert all(w in material(two[2:]) for w in ("酸奶", "新群名片", "常聊"))
        assert "陶艺" not in second.instructions and "春晓" not in second.instructions
        assert "酸奶" in a.portraits.context(GROUP)
        a.capture(Message(GROUP, "p4", "我不喜欢陶艺了。", ambient=True))
        await send("早安", GROUP)
        updated = app.model.prompts[-1]
        assert "陶艺" not in updated.context[: updated.profile_end]
        assert "不喜欢陶艺" in updated.context and updated.context.count("陶艺") == 1


async def test_cross_room_revocation_and_person_selection_remove_profile_before_render(tmp_path):
    opts = enabled(profiles=True)
    async with server(tmp_path, Management(), history=opts) as (send, _, app, _, admin):
        record(admin.archive, "我喜欢鲜牛奶", 2, peer=ALICE)
        record(admin.archive, "我喜欢弹贝斯", 3, peer=MEMBER)
        await send("早", GROUP)
        first = app.model.prompts[-1]
        assert "鲜牛奶" in first.context[: first.profile_end]
        assert "贝斯" not in first.context
        await send("小夏喜欢什么？", GROUP)
        target = app.model.prompts[-1]
        assert not target.profile_end and not target.history
        assert "鲜牛奶" not in material(layout(target)) and "贝斯" in target.context
        await send("那小冬的画像呢？", GROUP)
        assert "鲜牛奶" not in material(layout(app.model.prompts[-1]))
        opts.share_profiles = False
        await send("今天早上好", GROUP)
        assert "鲜牛奶" not in material(layout(app.model.prompts[-1]))


@pytest.mark.parametrize("subject", [None, MEMBER.user])
async def test_long_sourced_evidence_ends_before_live_notes_and_stays_short_lived(
    tmp_path, monkeypatch, subject
):
    raw = "[可核对的原话]\n" + "合奏材料" * 180

    async def evidence(*args):
        return Result(text=raw, count=5, subject=subject)

    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        _,
        _,
        app,
        _,
        admin,
    ):
        monkeypatch.setattr(admin.recall, "context", evidence)
        app.submit(Message(GROUP, "id", "查查演出", sender="当天名片", handoff="临时交接"))
        await app.drain()
        req = replace(app.model.prompts[-1], model=MODEL)
        assert req.cache_context
        sent = []

        async def endpoint(request):
            sent.append(json.loads(request.content))
            return success()

        cfg = OpenAI(api_key="testing", prompt_cache_prefix_ttl="12h")
        async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as runtime:
            await runtime.generate(req)
        wire = sent[0]
        items = wire["input"]
        data = part(items, "合奏材料")
        assert "prompt_cache_breakpoint" in data["content"][0]
        assert extended(wire) == [0] and len(marks(wire)) <= 4
        assert all(w not in material(data) for w in ("临时交接", "当天名片"))
        assert ("临时交接" in material(items)) == (subject is None)
        assert material(items).count("合奏材料") == 180
        assert raw not in wire["instructions"]


def test_room_profile_history_and_evidence_share_three_short_slots():
    room = "同群发言" * 200
    profile = "历史偏好" * 150
    evidence = "原始证据" * 160
    full = room + profile + evidence + "此刻近况"
    for n in range(1, 26):
        req = sample(
            n,
            context=full,
            room_ends=(len(room),),
            profile_end=len(room + profile),
            evidence_end=len(room + profile + evidence),
            cache_context=True,
        )
        inputs, _, turns = layout(req)
        assert all(w in material(inputs[i]) for i, w in enumerate(("同群发言", "历史偏好"), 1))
        assert all(
            phrase not in material(inputs[-2]) for phrase in ("同群发言", "历史偏好", "原始证据")
        )
        assert "此刻近况" in material(inputs[-2])
        assert len(marks({"input": inputs})) == 4
        tracker = cache.PromptCache()
        current = tracker.begin(req, [], None, inputs, turns)
        assert [k for k, _ in current.layout][2:4] == ["群摘录", "人物档案"]
        assert [k for k, _ in current.layout].count("历史问") == turns
        assert "原始证据" in material(inputs[-3])
        assert "prompt_cache_breakpoint" in material(inputs[-3])
        assert all(
            material(inputs).count(w) == full.count(w) for w in ("同群发言", "历史偏好", "原始证据")
        )
        for media in ({"images": ("test",)}, {"pdf": "test"}):
            current = layout(replace(req, **media))[0]
            assert current[-2]["content"] == full


def test_profile_removal_is_identified_without_logging_names(caplog):
    import logging

    caplog.set_level(logging.INFO, logger="kasumi.runtime.cache")
    tracker = cache.PromptCache()
    a = sample(4, context="从前的非公开资料\n后续", profile_end=9)
    b = sample(4, context="后续")

    def begin(request):
        items, _, turns = layout(request)
        return tracker.begin(request, [], None, items, turns)

    tracker.finish(begin(a), {"status": "completed", "id": "resp_x"}, "-")
    assert begin(b).difference()[0] == "人物档案"
    assert "档案分段=1" in caplog.text and "从前的非公开资料" not in caplog.text
