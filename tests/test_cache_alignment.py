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


def test_interrupted_dialogue_reuses_only_a_matching_prefix_not_the_old_response_id():
    tracker = cache.PromptCache()
    first, original = prepare(tracker, sample(5, context="之前的背景"))
    completed(tracker, first)
    old = list(marked_prefixes(original).values())[-1]
    interruption = replace(
        room_question(6),
        history=[],
        text="另一位的近况",
        context="不能复用的临时材料" * 200,
    )
    middle, _ = prepare(tracker, interruption)
    tracker.finish(middle, success().json() | {"id": "resp_middle"}, "-")
    current, payload = prepare(tracker, sample(11))
    lookup = marked_prefixes(payload)
    assert old in lookup.values()
    assert current.options()["comparison_response_id"] == "resp_middle"
    assert current.difference()[0] == "群摘录"
    assert current.aligned and current.resumed
    assert "之前的背景" not in str(payload) and "临时材料" not in str(payload)
    assert list(lookup)[-1] == list(marked_prefixes(layout(sample(11))[0]))[-1]
    assert len(lookup) == 4


@pytest.mark.parametrize("change", ["expired", "user", "model", "guide", "history", "short"])
def test_recent_boundaries_expire_individually_and_require_the_entire_prefix(monkeypatch, change):
    clock = [0]
    monkeypatch.setattr(cache, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    tracker = cache.PromptCache()
    start, _ = prepare(tracker, sample(5))
    completed(tracker, start, write=1023 if change == "short" else 2100)
    clock[0] = 900
    middle, _ = prepare(tracker, room_question(6))
    completed(tracker, middle)
    clock[0] = 1801 if change == "expired" else 1300
    req = sample(11)
    if change == "user":
        req = replace(req, cache_scope=b"other")
    elif change == "model":
        req = replace(req, model="gpt-6.2-sol")
    elif change == "guide":
        req = replace(req, instructions="新的指引")
    elif change == "history":
        req = replace(req, history=[("问1。", "有人纠正了"), *req.history[1:]])
    comparison, actual = prepare(tracker, req)
    assert not comparison.aligned
    assert actual == layout(req)[0]


def test_only_bounded_fingerprints_survive_frequent_switches():
    tracker = cache.PromptCache()
    for i in range(40):
        req = sample(6, instructions=f"机密资料{i:04d}", stable_chars=8)
        current, _ = prepare(tracker, req)
        completed(tracker, current)
        entries = tracker._seen[req.cache_scope].boundaries
        assert len(entries) <= 12
        assert all(isinstance(item.digest, bytes) and len(item.digest) == 16 for item in entries)
    assert len(entries) == 12
    assert "机密" not in repr(tracker._seen)


def test_changing_evidence_stays_visible_while_history_lookups_advance(caplog):
    caplog.set_level(logging.INFO, logger="kasumi.runtime.cache")
    tracker = cache.PromptCache()
    for n in range(6, 15):
        req = room_question(n)
        current, items = prepare(tracker, req)
        lookup = marked_prefixes(items)
        assert len(lookup) == 4
        assert all(item["role"] != "developer" or "证据" not in str(item) for item in items)
        assert items[-3]["content"][0]["text"] == f"当次证据{n}" * 140
        assert items[-2]["content"] == "即时资料" and items[-1]["content"] == f"当前{n}"
        if n < 9:
            assert "prompt_cache_breakpoint" in items[-3]["content"][0]
        else:
            assert "prompt_cache_breakpoint" not in items[-3]["content"][0]
            assert list(lookup.values())[-1][-1] == ("user", f"问{n - 1}。")
            if n > 9:
                assert list(lookup.values())[-2][-1] == ("user", f"问{n - 2}。")
        completed(tracker, current)
    assert caplog.text.count("跳过证据断点=1") == 6
    assert "当次证据" not in caplog.text


@pytest.mark.parametrize("reset", ["called", "toolset", "repeated", "old", "scope", "read", "noqa"])
def test_keep_evidence_on_possible_reuse_or_uncertain_usage(monkeypatch, reset):
    clock = [0]
    monkeypatch.setattr(cache, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    tracker = cache.PromptCache()
    for n in (6, 7, 8):
        current, _ = prepare(tracker, room_question(n))
        if n == 8 and reset == "called":
            tracker.finish(current, success("history").json(), "-")
        elif n == 8 and reset == "read":
            tracker.finish(current, success(read=2500, written=0).json(), "-")
        else:
            completed(tracker, current)
    req = room_question(9)
    if reset == "repeated":
        req = replace(req, context=room_question(8).context)
    elif reset == "scope":
        req = replace(req, cache_scope=b"changed")
    elif reset == "old":
        clock[0] = 301
    elif reset == "noqa":
        req = replace(req, history=[])
    _, items = prepare(tracker, req, [{"type": "web_search"}] if reset == "toolset" else [])
    assert "prompt_cache_breakpoint" in items[-3]["content"][0]


async def test_unexpected_history_call_uses_full_evidence_and_restores_next_marker():
    from test_adaptive_cache import history_tools

    calls, sent = [], []

    async def endpoint(req):
        sent.append(json.loads(req.content))
        return success("go") if len(sent) == 4 else success()

    box = history_tools(calls, max_rounds=3, max_calls=3)
    async with Runtime(OpenAI(api_key="test"), transport=httpx.MockTransport(endpoint)) as rt:
        for n in range(6, 11):
            await rt.generate(replace(room_question(n), tools=box))
    assert calls == ["go"] and len(sent) == 6
    before, followup, after = sent[3:]
    assert "prompt_cache_breakpoint" not in before["input"][-3]["content"][0]
    assert followup["input"][len(before["input"]) - 3] == before["input"][-3]
    assert followup["input"][-1]["call_id"] == "call_go"
    assert "prompt_cache_breakpoint" in after["input"][-3]["content"][0]
    assert all(len(marks(payload)) <= 4 for payload in sent)


def test_existing_full_match_has_priority_over_changing_evidence():
    tracker = cache.PromptCache()
    for n in (6, 7, 8):
        current, _ = prepare(tracker, room_question(n))
        completed(tracker, current)
    back, items = prepare(tracker, room_question(6))
    assert not back.skipped_evidence
    assert "prompt_cache_breakpoint" in items[-3]["content"][0]


def ordered_pairs(payload):
    """Recover chronological pairs, including the compact pre-window appendix."""
    items = payload["input"][1:-2]
    earlier = []
    if items and isinstance(items[-1]["content"], str) and items[-1]["role"] == "user":
        label, data = items.pop()["content"].split("\n", 1)
        assert "更早" in label and "资料" in label
        earlier = list(map(tuple, json.loads(data)))
    main = [
        (q["content"][0]["text"], a["content"])
        for q, a in zip(items[::2], items[1::2], strict=True)
    ]
    return earlier, main


@pytest.mark.parametrize("offset", [0, 1, 2, 3, 4, 37])
async def test_full_cold_window_stays_append_only_for_four_turns(offset, caplog):
    caplog.set_level(logging.INFO, logger="kasumi.runtime.cache")
    sent = []

    async def endpoint(req):
        sent.append(json.loads(req.content))
        return success()

    async with Runtime(OpenAI(api_key="test"), transport=httpx.MockTransport(endpoint)) as rt:
        for i in range(9):
            req = replace(sample(17 + offset + i), history_full=True)
            await rt.generate(req)
            older, main = ordered_pairs(sent[-1])
            assert len(older) == 3 - i % 4
            assert older + main == req.history
            if i % 4:
                assert main[:-1] == ordered_pairs(sent[-2])[1]
                old = list(marked_prefixes(sent[-2]["input"]).values())[-1]
                assert old in marked_prefixes(sent[-1]["input"]).values()
            assert sent[-1]["input"][-1]["content"] == req.text
    assert caplog.text.count("历史附录=3") == 3
    assert caplog.text.count("历史附录=0") == 2


async def test_pair_limit_is_not_inferred_from_character_clipping_or_short_windows():
    sent = []

    async def endpoint(req):
        sent.append(json.loads(req.content))
        return success()

    async with Runtime(OpenAI(api_key="test"), transport=httpx.MockTransport(endpoint)) as rt:
        for i, (n, full) in enumerate(((16, False), (12, True), (11, True), (4, True))):
            req = replace(
                sample(n + 1),
                history_full=full,
                cache_scope=f"branch{i}".encode(),
                history_offset=8,
            )
            await rt.generate(req)
            appendix, stable = ordered_pairs(sent[-1])
            assert len(appendix) == (3 if n == 12 else 0)
            assert appendix + stable == req.history


async def test_window_phase_is_local_and_ages_out_without_changing_an_active_prefix(monkeypatch):
    clock = [0]
    monkeypatch.setattr(cache, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    sent = []

    async def endpoint(req):
        sent.append(json.loads(req.content))
        return success()

    async with Runtime(OpenAI(api_key="test"), transport=httpx.MockTransport(endpoint)) as rt:
        await rt.generate(sample(16))  # Already warmed on 15 retained pairs.
        full = replace(sample(17), history_full=True)
        await rt.generate(full)
        assert ordered_pairs(sent[1])[1][:-1] == ordered_pairs(sent[0])[1]
        await rt.generate(replace(full, cache_scope=b"other-person"))
        assert len(ordered_pairs(sent[-1])[0]) == 3
        await rt.generate(replace(sample(1), cache_scope=b"other-person"))
        await rt.generate(replace(sample(18), cache_scope=b"other-person", history_full=True))
        assert len(ordered_pairs(sent[-1])[0]) == 2
        await rt.generate(replace(full, cache_scope=b"branch", history_full=False))
        assert len(ordered_pairs(sent[-1])[0]) == 0
        clock[0] = 1801
        await rt.generate(full)
        assert len(ordered_pairs(sent[-1])[0]) == 3
        assert "comparison_response_id" not in sent[-1]["prompt_cache_options"]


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
