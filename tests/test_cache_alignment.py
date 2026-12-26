"""A rolling set of four explicit lookups must still include the prior reusable edge."""

import json
import logging
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from test_adaptive_cache import marks, success
from test_prompt_cache import layout, sample

from kasumi.config import OpenAI, Tools
from kasumi.runtime import cache
from kasumi.runtime.openai import Runtime
from kasumi.tools import Toolbox, lookup


def room_question(n):
    room = "合唱团排练" * 130
    evidence = (f"当次证据{n}") * 140
    return sample(
        n,
        context=room + evidence + "即时资料",
        room_ends=(len(room),),
        evidence_end=len(room + evidence),
        cache_context=True,
    )


def marked_prefixes(messages):
    """Compare the actual wire roles and text. Marker placement is not prompt content."""
    positions = {i for i, _ in marks({"input": messages})}
    prefix, boundaries = [], {}
    for i, msg in enumerate(messages):
        parts = msg["content"]
        if isinstance(parts, list):
            parts = parts[0]["text"]
        prefix.append((msg["role"], parts))
        if i in positions:
            boundaries[i] = tuple(prefix)
    return boundaries


async def test_exact_history_boundary_survives_room_history_and_evidence_changes(caplog):
    caplog.set_level(logging.INFO, logger="kasumi.runtime.cache")
    sent = []

    async def endpoint(req):
        sent.append(json.loads(req.content))
        return success()

    async with Runtime(OpenAI(api_key="test"), transport=httpx.MockTransport(endpoint)) as rt:
        for n in (6, 7, 8):
            await rt.generate(room_question(n))
    a, b, c = [marked_prefixes(item["input"]) for item in sent]
    old_history = list(a.values())[-2]
    assert old_history[-1] == ("user", "问5。")
    for n, (payload, boundaries) in enumerate(zip(sent, (a, b, c), strict=True), 6):
        assert len(boundaries) == 4 and list(boundaries)[:2] == [0, 1]
        assert old_history in boundaries.values()
        assert f"当次证据{n}" in list(boundaries.values())[-1][-1][1]
        assert not any("即时资料" in str(block) for block in boundaries.values())
        assert payload["input"][-1]["content"] == f"当前{n}"
        assert (
            list(boundaries.values())[-1]
            == list(marked_prefixes(layout(room_question(n))[0]).values())[-1]
        )
    assert caplog.text.count("断点对齐=1") == 2
    assert "合唱团排练" not in caplog.text


def prepare(tracker, req, tools=None):
    messages, _, kept = layout(req)
    comparison = tracker.begin(req, tools or [], None, messages, kept)
    return comparison, messages


def completed(tracker, comparison, *, write=2010):
    tracker.finish(comparison, success(written=write).json(), "-")


@pytest.mark.parametrize("change", ["session", "time", "reply", "tools", "room", "unmeasured"])
def test_no_alignment_after_prefix_or_session_change_or_without_usage(monkeypatch, change):
    clock = [0]
    monkeypatch.setattr(cache, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    tracker = cache.PromptCache()
    prior, _ = prepare(tracker, room_question(6))
    completed(tracker, prior, write=0 if change == "unmeasured" else 2010)
    req = room_question(7)
    if change == "session":
        req = replace(req, cache_scope=b"another branch")
    elif change == "time":
        clock[0] = 1801
    elif change == "reply":
        req = replace(req, history=[("问1。", "纠正。"), *req.history[1:]])
    elif change == "room":
        req = replace(req, context=req.context.replace("合唱团", "口琴社"))
    _, messages = prepare(tracker, req, [{"type": "web_search"}] if change == "tools" else [])
    assert messages == layout(req)[0]


def test_skipped_turns_reuse_prior_mark_without_giving_up_newest_history_or_writing_more():
    tracker = cache.PromptCache()
    prior, before = prepare(tracker, sample(5))
    completed(tracker, prior)
    req = sample(10)
    _, messages = prepare(tracker, req)
    current = marked_prefixes(messages)
    assert len(current) == 4
    assert list(marked_prefixes(before).values())[-1] in current.values()
    assert list(current.values())[-1] == list(marked_prefixes(layout(req)[0]).values())[-1]
    assert "问9。" in str(list(current.values())[-1])


async def test_alignment_tracks_wire_positions_with_an_authorized_tool_and_room(caplog):
    caplog.set_level(logging.INFO, logger="kasumi.runtime.cache")
    sent = []

    async def endpoint(req):
        sent.append(json.loads(req.content))
        return success()

    box = Toolbox(Tools())
    box.functions["qq_history"] = lookup("查找当前可见的历史", "历史", None)
    box.functions["draw_image"] = lookup("绘制一张图片", "画图", None)
    async with Runtime(OpenAI(api_key="test"), transport=httpx.MockTransport(endpoint)) as rt:
        for n in (6, 7):
            await rt.generate(replace(room_question(n), group_owner_drawing=True, tools=box))
    first, second = sent
    assert first["tools"] == second["tools"]
    assert [t["name"] for t in first["tools"]] == ["qq_history"]
    assert second["input"][2]["type"] == "additional_tools"
    assert first["input"][:13] == second["input"][:13]
    assert [i for i, _ in marks(second)] == [0, 1, 11, 15]
    assert "共同历史消息=10" in caplog.text
    assert "断点对齐=1 工具后置=1" in caplog.text


def test_optional_policy_shares_slots_with_evidence_and_tool_outputs():
    from kasumi.core.drawing import DRAW_GUIDE

    for n in range(2, 22):
        req = sample(n, context="历史摘录" * 150, cache_context=True)
        messages, _, kept = layout(req)
        original = [m.copy() for m in messages]
        messages.insert(1, {"type": "additional_tools", "role": "developer", "tools": []})
        cache.insert_tool_rule(messages, DRAW_GUIDE)
        assert len(marks({"input": messages})) <= 4
        cmp = cache.PromptCache().begin(req, [], None, messages, kept)
        assert cmp.evidence and cmp.layout[3][0] == "工具说明"
        assert [k for k, _ in cmp.layout].count("历史问") == kept
        assert messages[-2] == original[-2]
        output = {"type": "function_call_output", "call_id": "call_1", "output": "结果" * 500}
        continued = cache.continuation(messages, [output])
        assert len(marks({"input": continued})) <= 4
        assert continued[1:2] == messages[1:2]
        assert continued[2]["content"][0]["text"] == DRAW_GUIDE
        assert continued[-1]["call_id"] == "call_1"
        assert continued[-1]["output"][0]["text"] == output["output"]
        assert continued[-2] == original[-1]
