"""Match only the current user's currently visible history and background."""

import json
from dataclasses import replace

import httpx
import pytest
from test_adaptive_cache import extended, marks, success
from test_cache_alignment import marked_prefixes
from test_prompt_cache import sample

from kasumi.config import OpenAI
from kasumi.runtime.openai import Runtime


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
