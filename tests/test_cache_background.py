"""Match only the current user's currently visible history and background."""

import json
import logging
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from test_adaptive_cache import extended, marks, success
from test_cache_alignment import marked_prefixes
from test_prompt_cache import sample

from kasumi.config import OpenAI, Tools
from kasumi.runtime import cache
from kasumi.runtime.openai import Runtime
from kasumi.tools import Toolbox, lookup


def dialogue(i, profile="", rooms=(), evidence="", **changes):
    room = "".join(rooms)
    request = sample(
        17 + i,
        history_full=True,
        context=room + profile + evidence + f"当前资料{i}。",
        room_ends=tuple(sum(map(len, rooms[: n + 1])) for n in range(len(rooms))),
        profile_end=len(room + profile) if profile else 0,
        evidence_end=len(room + profile + evidence) if evidence else 0,
        cache_context=bool(evidence),
    )
    return replace(request, **changes)


async def conversation(requests, *, result=None):
    sent = []

    async def endpoint(request):
        sent.append(json.loads(request.content))
        return result(len(sent)) if result else success()

    cfg = OpenAI(api_key="unused", prompt_cache_prefix_ttl="12h")
    async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as runtime:
        for req in requests:
            await runtime.generate(req)
    for payload in sent:
        assert extended(payload) == [0] and len(marks(payload)) <= 4
    return sent


@pytest.mark.parametrize("with_room, with_evidence", [(False, False), (True, False), (False, True)])
async def test_profile_boundary_covers_window_roll_without_losing_a_live_history_hit(
    with_room, with_evidence
):
    rooms = ("社团安排" * 200,) if with_room else ()
    profile = "本人的已确认自述。" * 41
    requests = [
        dialogue(i, profile, rooms, f"历史资料{i}" * 130 if with_evidence else "") for i in range(9)
    ]
    sent = await conversation(requests)
    covered = set()
    for i, payload in enumerate(sent):
        current = marked_prefixes(payload["input"])
        if i % 4 == 0:
            assert current[1 + len(rooms)][-1] == ("user", profile)
            if i:
                assert current[1 + len(rooms)] in covered
        else:
            # A longer exact match wins over the fallback profile edge.
            assert any(
                edge in covered and edge[-1][1] == f"问{15 + i}。" for edge in current.values()
            )
        covered.update(current.values())
        assert payload["input"][-1]["content"] == requests[i].text


async def test_a_profile_cannot_displace_the_only_question_or_lengthen_the_paid_prefix():
    room, profile, proof = "稳定摘录。" * 140, "本轮自述。", "检索资料。" * 140
    requests = [dialogue(0, profile, (room,), proof), dialogue(1, profile, (room,), proof)]
    first, second = await conversation(requests)
    _, room_mark, question_mark, evidence_mark = marked_prefixes(first["input"]).values()
    assert room_mark[-1] == ("user", room)
    assert question_mark[-1] == ("user", requests[0].history[-1][0])
    assert question_mark in marked_prefixes(second["input"]).values()
    assert evidence_mark[-1] == ("user", proof)
    for payload in (first, second):
        assert payload["input"][2]["content"][0]["text"] == profile
        assert payload["input"][-3]["content"][0]["text"] == proof
        assert len(marks(payload)) == 4


def history_at(items):
    return next(i for i, item in enumerate(items) if item.get("role") == "assistant") - 1


@pytest.mark.parametrize(
    "room_changes, keep_room", [(False, False), (False, True), (True, True), (True, False)]
)
async def test_moving_background_yields_to_history_but_keeps_unchanged_room_and_current_text(
    room_changes, keep_room, caplog
):
    caplog.set_level(logging.INFO, logger="kasumi.runtime.cache")
    caplog.set_level(logging.INFO, logger="kasumi.runtime.usage")
    fixed = ("长期公告。" * 140,) if keep_room else ()
    requests = []
    for n in range(8):
        extra = (f"本周活动{n}。" * 105,) if room_changes else ()
        profile = "本人自述。" if room_changes else f"本人自述{n}。"
        requests.append(dialogue(n, profile, fixed + extra, room_single_reader=True))
    sent = await conversation(requests)
    for n, (req, payload) in enumerate(zip(requests, sent, strict=True)):
        items = payload["input"]
        visible = req.context[sum(map(len, fixed)) :]
        if n < 2:
            assert history_at(items) == 2 + len(req.room_ends)
        else:
            assert history_at(items) == 1 + len(fixed)
            assert items[-2] == {"role": "user", "content": visible}
            assert all("本人自述" not in str(prefix) for prefix in marked_prefixes(items).values())
        if fixed:
            assert items[1]["content"][0]["text"] == fixed[0]
        assert json.dumps(items, ensure_ascii=False).count("本人自述") == 1
        assert items[-1]["content"] == req.text
    old = list(marked_prefixes(sent[2]["input"]).values())[-1]
    assert old in marked_prefixes(sent[3]["input"]).values()
    assert "本人自述" not in caplog.text
    compared = [r.message for r in caplog.records if r.name == "kasumi.runtime.cache"]
    usage = [r.message for r in caplog.records if r.name == "kasumi.runtime.usage"]
    assert sum("资料后置=1" in line for line in compared) == 6
    assert sum("资料后置=1 首轮写入=2000" in line for line in usage) == 6


@pytest.mark.parametrize(
    "reset",
    [
        "same",
        "return",
        "scope",
        "model",
        "guide",
        "expired",
        "unpaid",
        "media",
        "nohistory",
        "tools",
    ],
)
async def test_one_off_and_uncertain_changes_do_not_displace_group_or_profile(reset, monkeypatch):
    clock = [100]
    monkeypatch.setattr(cache, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    first, second, third = (dialogue(i, f"当前偏好{i}。") for i in range(3))
    if reset == "same":
        third = dialogue(2, "当前偏好1。")
    elif reset == "return":
        third = dialogue(2, "当前偏好0。")
    elif reset == "scope":
        third = replace(third, cache_scope=b"other")
    elif reset == "model":
        third = replace(third, model="gpt-6.2-sol")
    elif reset == "guide":
        third = replace(third, instructions="新规则及本轮时间", stable_chars=3)
    elif reset == "media":
        second = replace(second, images=("data:image/png;base64,AA==",))
    elif reset == "nohistory":
        second = replace(second, history=[])
    elif reset == "tools":
        box = Toolbox(Tools())
        box.functions["read_page"] = replace(lookup("查找", "测试", None), turn_only=True)
        third = replace(third, tools=box)

    def result(n):
        if n == 2 and reset == "unpaid":
            return success(read=2000, written=0)
        return success()

    def cases():
        yield first
        yield second
        if reset == "expired":
            clock[0] += 301
        yield third

    sent = await conversation(cases(), result=result)
    for req, payload in zip((first, second, third), sent, strict=True):
        if req.history and not req.images:
            assert history_at(payload["input"]) == 2
            assert payload["input"][1]["content"][0]["text"] == req.context[: req.profile_end]


async def test_multiple_readers_keep_shared_excerpts_without_sharing_personal_history():
    requests = [
        dialogue(
            i,
            f"自述{user}。",
            (f"通知{i}。" * 160,),
            cache_scope=bytes([user]),
            history=[(f"成员{user}的问题{j}。", "回答") for j in range(i + 2)],
        )
        for i in range(7)
        for user in (1, 2)
    ]
    sent = await conversation(requests)
    for left, right in zip(sent[::2], sent[1::2], strict=True):
        assert left["input"][:2] == right["input"][:2]
        assert "通知" in left["input"][1]["content"][0]["text"]
        assert "成员2" not in str(left) and "成员1" not in str(right)
        assert "自述2" not in str(left) and "自述1" not in str(right)


async def test_shared_room_does_not_prevent_deferring_a_volatile_personal_note():
    room = "同群的活动通知。" * 100
    sent = await conversation(dialogue(n, f"自述{n}。", (room,)) for n in range(5))
    assert all(p["input"][1]["content"][0]["text"] == room for p in sent)
    assert history_at(sent[2]["input"]) == 2
    assert "自述2。" in sent[2]["input"][-2]["content"]


async def test_short_proof_does_not_buy_a_write_after_a_large_profile_moves():
    requests = [dialogue(i, f"自述{i}。" * 150, evidence="很短的资料") for i in range(4)]
    payload = (await conversation(requests))[-1]
    assert history_at(payload["input"]) == 1
    assert payload["input"][-2]["content"] == requests[-1].context
    assert all("很短的资料" not in str(edge) for edge in marked_prefixes(payload["input"]).values())


async def test_profile_correction_settles_and_revocation_cannot_fall_back_to_old_material():
    terms = ("旧名", "临时名", "新名", "新名", "")
    requests = [dialogue(n, f"档案{i}。" if i else "") for n, i in enumerate(terms)]
    sent = await conversation(requests)
    assert [history_at(p["input"]) for p in sent] == [2, 2, 1, 2, 1]
    for i, p in enumerate(sent):
        rendered = json.dumps(p, ensure_ascii=False)
        assert rendered.count("档案") == int(bool(terms[i]))
        for other in set(terms) - {"", terms[i]}:
            assert other not in rendered


def history_request(i, retrieved, **changes):
    fixed, rule = "社团通用说明。", "\n读档案时核对来源。"
    live = f"\n当前发言者{i}。"
    return sample(
        i + 1,
        instructions=fixed + (rule if retrieved else "") + live,
        history_rules=rule,
        stable_chars=len(fixed),
        context=f"成员{i}的临时资料。" if retrieved else "",
        **changes,
    )


@pytest.mark.parametrize("start", [False, True])
async def test_history_guidance_follows_the_warm_prefix_without_caching_the_target(start, caplog):
    caplog.set_level(logging.INFO, logger="kasumi.runtime.cache")
    sequence = [start, not start, start, not start]
    requests = [
        history_request(i, used, cache_scope=f"peer{i}".encode()) for i, used in enumerate(sequence)
    ]
    sent = await conversation(requests)
    assert caplog.text.count("历史规则=前缀") == (4 if start else 0)
    assert caplog.text.count("历史规则=当轮") == (0 if start else 2)
    assert caplog.text.count("历史规则=省略") == (0 if start else 2)
    assert "读档案时" not in caplog.text and "临时资料" not in caplog.text
    for i, (payload, used) in enumerate(zip(sent, sequence, strict=True)):
        anchor = payload["input"][0]
        assert anchor == sent[0]["input"][0]
        assert ("读档案时" in str(anchor)) == start
        assert ("读档案时" in payload["instructions"]) == (used and not start)
        assert str(payload).count("读档案时") == int(start or used)
        assert "发言者" not in str(anchor) and "临时资料" not in str(anchor)
        assert f"当前发言者{i}。" in payload["instructions"]
        assert ("临时资料" in str(payload)) == used


@pytest.mark.parametrize("reset", ["expiry", "model", "tool", "prompt", "unknown", "blocked"])
async def test_unused_history_rule_needs_current_authorization_and_a_matching_measured_anchor(
    reset, monkeypatch
):
    clock = [0]
    monkeypatch.setattr(cache, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    a, b = history_request(0, True), history_request(1, False)
    if reset == "model":
        b = replace(b, model="gpt-6.2-sol")
    elif reset == "tool":
        box = Toolbox(Tools())
        box.functions["calendar"] = lookup("虚构活动", "测试", None)
        b = replace(b, tools=box)
    elif reset == "prompt":
        b = replace(b, instructions=b.instructions.replace("社团", "吉他"))
    elif reset == "blocked":
        b = replace(b, history_rules="")

    def turns():
        yield a
        if reset == "expiry":
            clock[0] = 43201
        yield b

    sent = await conversation(
        turns(), result=lambda _: success(written=0 if reset == "unknown" else 2000)
    )
    assert "读档案时" in str(sent[0]["input"][0])
    assert "读档案时" not in str(sent[1])


async def test_cache_rejection_restores_live_history_rules_exactly_once():
    sent = []

    async def endpoint(request):
        sent.append(json.loads(request.content))
        if len(sent) == 1:
            return httpx.Response(
                400, json={"error": {"param": "prompt_cache_options", "message": "unsupported"}}
            )
        return success()

    async with Runtime(OpenAI(api_key="unused"), transport=httpx.MockTransport(endpoint)) as rt:
        await rt.generate(history_request(2, True))
        await rt.generate(history_request(3, False))
    assert "读档案时" in str(sent[0]["input"][0])
    assert "prompt_cache_options" not in sent[1]
    assert str(sent[1]).count("读档案时") == 1 and "读档案时" not in sent[1]["instructions"]
    assert "读档案时" not in str(sent[2])
