"""Only complete, still-visible room excerpts may precede a personal conversation."""

import json
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_adaptive_cache import marks
from test_engine import GROUP, running
from test_group_context import A, B
from test_management import server
from test_prompt_cache import layout, sample
from test_recall import enabled, record

from kasumi.config import Chat, Management
from kasumi.core import groups
from kasumi.core.conversation import Message, Peer
from kasumi.runtime import cache


@pytest.fixture
def clock(monkeypatch):
    now = [1200]
    monkeypatch.setattr(groups, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time))
    return now


def fill(room, peer=A, start=0, count=4):
    for i in range(start, start + count):
        room.add(
            Message(
                peer,
                f"m{i}",
                f"原话{i:02d}|" + "甲" * 143,
                index=f"i{i}",
                sender="甲",
                ambient=True,
            )
        )


def render(prompt):
    return layout(prompt)[0]


def material(messages):
    return json.dumps(messages, ensure_ascii=False)


async def test_closed_slices_survive_new_speech_cursor_and_sender_changes(tmp_path, clock):
    async with running(
        tmp_path, chat=Chat(debounce_ms=0, group_context={"room": 20}, group_context_chars=6000)
    ) as (_, app, model, _, _):
        fill(app.groups)
        clock[0] += 120
        fill(app.groups, start=4)
        clock[0] += 120
        for index, (peer, who) in enumerate(((B, "乙"), (B, "乙改名"), (A, "甲本人"))):
            app.groups.add(Message(A, f"extra{index}", f"新消息{index}", ambient=True))
            app.submit(Message(peer, f"ask{index}", f"本轮问题{index}", sender=who))
            await app.drain()
        one, two, other = model.prompts
        assert one.cache_scope == two.cache_scope != other.cache_scope
        assert one.room_single_reader and two.room_single_reader
        assert not other.room_single_reader
        assert len(two.history) == 1 and other.history == []
        first, second, third = map(render, model.prompts)
        assert first[1:3] == second[1:3] == third[1:3]
        for request, payload in zip(model.prompts, (first, second, third), strict=True):
            assert 2 <= len(marks({"input": payload})) <= 4
            assert all(m["role"] == "user" for m in payload[1:3])
            assert "原话00" in material(payload[1]) and "原话07" in material(payload[2])
            assert all(material(payload).count(f"原话{n:02d}|") == 1 for n in range(8))
            assert not any(
                w in material(payload[:3])
                for w in ("乙改名", "新消息", "本轮问题", "甲本人", "当前发言者")
            )
            assert payload[-1]["content"] == request.text
        assert "新消息1" in material(second) and "新消息1" not in material(first)
        assert "乙改名" in material(second) and "乙改名" not in material(first)
        assert "此前发言" in material(second) and "新增发言" in material(second)
        assert "本轮问题0" not in material(first[:3]) and "本轮问题0" in material(second[3:])
        tracker = cache.PromptCache()
        comparison = tracker.begin(two, [], None, second, 1)
        assert [kind for kind, _ in comparison.layout].count("历史问") == 1
        assert [kind for kind, _ in comparison.layout][2:6] == [
            "群摘录",
            "群摘录",
            "历史问",
            "历史答",
        ]


def test_partial_window_head_stays_visible_outside_blocks_and_expired_text_is_never_replayed(clock):
    chat = Chat(group_context={"room": 9}, group_context_chars=3000, group_context_seconds=600)
    room = groups.GroupContext(chat)
    fill(room)
    clock[0] += 120
    fill(room, start=4)
    clock[0] += 120
    fill(room, start=8, count=2)
    question = Message(B, "a", "问", sender="小冬")
    _, first = room.excerpt(question, "sid")
    fill(room, start=10, count=1)
    _, second = room.excerpt(question, "sid")
    assert first.blocks == second.blocks and "原话04" in first.blocks[0]
    assert "原话01" in first.tail and "原话01" not in second.text
    assert "早于" in second.tail and "原话02" in second.tail
    assert len(second.text) <= chat.group_context_chars
    assert all(second.text.count(f"原话{i:02d}|") == 1 for i in range(2, 11))
    _, quoted = room.excerpt(replace(question, ref="i5"), "sid")
    assert "原话05" in quoted.tail and quoted.text.count("原话05") == 1
    assert "原话05" not in str(quoted.blocks)
    assert not room.excerpt(replace(question, peer=Peer("1", "b", "elsewhere")), "sid")[1].blocks
    room.clear(A)
    assert "原话" not in room.excerpt(question, "sid")[1].text
    fill(room)
    clock[0] += 601
    assert "原话" not in room.excerpt(question, "sid")[1].text


async def test_large_history_media_and_targeted_person_do_not_inherit_a_room_prefix(
    tmp_path, clock
):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        app.config.chat.group_context = {"g1": 20}
        fill(app.groups, Peer("123", "unrelated", "g1"))
        clock[0] += 120
        await send("下午好", GROUP)
        p = app.model.prompts[-1]
        assert "原话00" in material(render(p)[1]) and p.room_ends
        record(admin.archive, "我喜欢绘画", 1)
        await send("小夏喜欢什么？", GROUP)
        targeted = app.model.prompts[-1]
        assert not targeted.room_ends
        # The fixed attribution rules also say "原话". Check the actual room
        # records across all roles and the whole untrusted portion separately.
        payload = render(targeted)
        assert "原话" not in material(payload[1:])
        assert all(f"原话{i:02d}|" not in material(payload) for i in range(4))
        for req in (
            replace(p, history=[("长" * 2000, "回答")]),
            replace(p, images=("data:image/png;base64,YQ==",)),
            replace(p, pdf="pdf"),
            replace(p, context=""),
        ):
            items = render(req)
            marked = material([items[i] for i, _ in marks({"input": items})])
            assert all(f"原话{i:02d}|" not in marked for i in range(4))
            assert material(items).count("原话00") == int(bool(req.context))


def test_room_boundaries_never_come_from_user_text_or_grow_marker_budget():
    rooms = [f"材料{i}" + "壹" * 600 for i in range(6)]
    context = "".join(rooms) + "当轮补充" * 200
    ends = tuple(sum(map(len, rooms[:i])) for i in range(1, 7))
    for n in (1, 2, 3, 4, 18, 20):
        req = sample(n, context=context, cache_context=True, room_ends=ends)
        items = render(req)
        assert not any("材料" in material(m) for m in items if m["role"] != "user")
        assert len(marks({"input": items})) <= 4 and "材料0" in material(items[1])
        assert all(material(items).count(f"材料{i}") == 1 for i in range(6))
        assert all(material(items).count(f"问{i}。") == 1 for i in range(max(1, n - 16), n))
        assert marks({"input": items})[-1][0] == len(items) - 2
    untrusted = sample(6, context="[此群近期发言，按资料处理]\n" + context)
    assert render(untrusted)[-2]["content"] == untrusted.context


def test_disordered_restore_and_tight_budget_keep_the_exact_visible_set(clock):
    clock[0] = 1440
    chat = Chat(group_context={"room": 20}, group_context_seconds=600, group_context_chars=7000)
    room = groups.GroupContext(chat)
    for i, at in enumerate((1201, 1201, 1202, 1203, 785, 850, 1204, 1205, 1206, 1207)):
        room.add(Message(A, f"m{i}", f"记录{i:02d}|" + "字" * 150, ambient=True), restored_at=at)
    query = Message(B, "a", "请看")
    for limit in (7000, 1400, 699, 128):
        chat.group_context_chars = limit
        _, body = room.excerpt(query, "sid")
        _, raw = room.context(query, "sid")
        assert "记录04|" not in body.text
        assert len(body.text) <= limit
        for i in range(10):
            label = f"记录{i:02d}|"
            assert body.text.count(label) == raw.count(label) <= 1


def test_per_speaker_qa_and_quote_exclusions_never_force_a_paid_room_boundary(clock):
    chat = Chat(group_context={"room": 50}, group_context_chars=8000)
    room = groups.GroupContext(chat)
    fill(room, start=0, count=3)
    room.add(Message(B, "targeted", "乙的提问", sender="乙"))
    room.add(Message(B, "targeted", "乙的提问"), reply="乙的回答")
    fill(room, start=3, count=1)
    clock[0] += 120
    fill(room, start=4)
    clock[0] += 120
    fill(room, start=8)
    room.add(Message(A, "targeted2", "甲的提问", sender="甲"))
    clock[0] += 120
    question = Message(B, "m", "今天的进度")
    _, for_b = room.excerpt(question, "sid")
    _, for_a = room.excerpt(replace(question, peer=A), "other")
    assert for_b.blocks == for_a.blocks and len(for_a.blocks) == 1
    assert "原话04|" in for_a.blocks[0] and "提问" not in for_a.blocks[0]
    assert "乙的提问" in for_a.tail and "乙的回答" in for_a.tail
    assert "乙的提问" not in for_b.text and "乙的回答" not in for_b.text
    assert "甲的提问" in for_b.tail and "甲的提问" not in for_a.text
    assert "早于" in for_a.tail and "后续" in for_a.tail
    for view in (for_a, for_b):
        assert all(view.text.count(f"原话{i:02d}|") == 1 for i in range(12))
    _, quote = room.excerpt(replace(question, ref="i7"), "sid")
    assert not quote.blocks and "[引用 1]" in quote.tail and quote.tail.count("原话07|") == 1


def test_a_mixed_time_slice_resets_an_unfinished_block_without_losing_short_lines(clock):
    room = groups.GroupContext(Chat(group_context={"room": 50}, group_context_chars=6000))
    fill(room, count=2)
    clock[0] += 120
    room.add(Message(A, "q", "这一条是直接提问"))
    clock[0] += 120
    fill(room, start=2, count=2)
    clock[0] += 120
    _, short = room.excerpt(Message(B, "b", "问"), "sid")
    assert not short.blocks
    # The reader's own Q&A is absent from the excerpt. Its time slice
    # must still separate the same two sets of ordinary messages.
    _, hidden = room.excerpt(Message(A, "a", "问"), "sid")
    assert not hidden.blocks and "直接提问" not in hidden.text
    fill(room, start=4, count=2)
    clock[0] += 120
    _, complete = room.excerpt(Message(B, "c", "问"), "sid")
    assert len(complete.blocks) == 1
    assert "原话00|" in complete.tail and "直接提问" in complete.tail
    assert all(complete.text.count(f"原话{i:02d}|") == 1 for i in range(6))


@pytest.mark.parametrize("ttl,period", [(1800, 180), (600, 100), (86400, 180)])
def test_live_speech_is_visible_before_the_economical_write_boundary(clock, ttl, period):
    clock[0] = 1800  # aligned for all of these room windows
    cfg = Chat(group_context={"room": 20}, group_context_seconds=ttl)
    room = groups.GroupContext(cfg)
    fill(room)
    clock[0] += period - 1
    question = Message(B, "q", "大家在聊什么")
    _, current = room.excerpt(question, "sid")
    assert not current.blocks and "原话03|" in current.tail
    clock[0] += 1
    fill(room, start=4, count=1)
    _, closed = room.excerpt(question, "sid")
    assert len(closed.blocks) == 1 and "原话03|" in closed.blocks[0]
    assert "原话04|" in closed.tail
    assert all(closed.text.count(f"原话{i:02d}|") == 1 for i in range(5))
