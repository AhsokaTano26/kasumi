"""Exercise general archive recall at the first model call, without a live provider."""

import json
import logging

import pytest
from test_engine import ALICE, BOB, GROUP
from test_full_history import ambient
from test_management import server

from kasumi.channels.qq import decode
from kasumi.config import HistoryOptions, Management
from kasumi.core.conversation import Message, Peer
from kasumi.core.turns import merge

MEMBER = Peer("123", "private-identifier", "g1")
DAY = 86400


def enabled(**overrides):
    return HistoryOptions(
        **(
            {"record_all": True, "model_search_private": True, "model_search_groups": ["g1"]}
            | overrides
        )
    )


def record(archive, text, day, *, peer=MEMBER, sender="小夏", **kwargs):
    msg = Message(
        peer,
        f"m{day}-{text[:10]}-{kwargs.get('index', '')}",
        text,
        sender=sender,
        sent_at=day * DAY,
        ambient=bool(peer.group),
        **kwargs,
    )
    return archive.capture(msg)


def mentioned(text, mid="question"):
    return decode(
        "123",
        ambient(
            "<@bot> " + text,
            mid=mid,
            mentions=[
                {"member_openid": "bot", "is_you": True},
                {"member_openid": MEMBER.user, "member_nickname": "小夏"},
            ],
        ),
    )


async def recall(box, query):
    return await box.invoke("qq_history", json.dumps({"query": "recall " + query}))


@pytest.mark.parametrize("peer", [ALICE, GROUP])
async def test_topic_recall_across_sessions_without_person_or_tool_call(tmp_path, peer, caplog):
    opts = enabled()
    async with server(tmp_path, Management(), history=opts) as (_, _, _, _, admin):
        record(admin.archive, "夏日公演的灯光方案用了琥珀色和靛蓝色", 10, peer=peer)
        record(admin.archive, "公演改期以后灯光改用冷白色", 27, peer=peer)
        record(admin.archive, "公演和灯光这边另有私密安排", 12, peer=BOB)
        for i in range(100):
            record(admin.archive, f"晚饭喝豆浆 {i}", 29, peer=peer, index=f"idx{i}")
    caplog.set_level(logging.INFO, logger="kasumi")
    async with server(tmp_path, Management(), history=opts) as (send, calls, app, _, _):
        await send("公演后来为什么要改灯光？", peer)
        [prompt] = app.model.prompts
        assert "琥珀色" in prompt.context and "冷白色" in prompt.context
        assert all(word not in prompt.context for word in ("私密安排", "豆浆", "alice", "bob"))
        assert "琥珀色" not in prompt.instructions + prompt.text + str(prompt.history)
        assert len(calls) == 1
        assert (
            "历史召回" in caplog.text and "琥珀色" not in caplog.text and "公演" not in caplog.text
        )
        await send("再往前呢？", peer)
        assert "琥珀色" in app.model.prompts[-1].context
        await send("谢谢！", peer)
        assert "琥珀色" not in app.model.prompts[-1].context


@pytest.mark.parametrize(
    "question",
    [
        "结合过去的群聊，给 <@private-identifier> 做个画像",
        "<@private-identifier> 都参与过哪些事情？",
        "说说 <@private-identifier> 这段时间的变化",
    ],
)
async def test_official_mention_preserves_author_across_aliases_and_busy_days(tmp_path, question):
    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        a = admin.archive
        record(a, "我给社团组装了第一套音箱", 1, sender="旧名")
        record(a, "第一次尝试做苹果派成功啦", 13)
        for i in range(120):
            record(a, f"今年在海边拍过日落 {i}", 26, index=f"d{i}")
        record(a, "我给乐队换了新的定音器", 28)
        record(a, "同名别人的秘密", 10, peer=Peer("123", "other", "g1"))
        record(a, "私聊秘密", 1, peer=Peer("123", MEMBER.user))
        record(a, "别群秘密", 2, peer=Peer("123", MEMBER.user, "g2"))
        record(a, "我也希望下次再参加", 18, quote="别人的引语")
        record(a, "/a remember 命令秘密", 8)
        msg = mentioned(question)
        app.submit(msg)
        await app.drain()
        [p] = app.model.prompts
        assert "第一套音箱" in p.context and "定音器" in p.context and "苹果派" in p.context
        assert p.context.count("拍过日落") <= 3
        assert all(s not in p.context + p.text for s in ("秘密", "别人的引语", MEMBER.user))
        assert MEMBER.user not in repr(msg)
        assert len(p.context) <= 2120
        assert "第一套音箱" in await recall(p.tools, "from=mentioned")
        assert "第一套音箱" not in await recall(p.tools, "name=小夏")


async def test_search_tool_filters_current_room_and_uses_first_turn_position(tmp_path):
    opts = enabled()
    async with server(tmp_path, Management(), history=opts) as (_, _, app, _, admin):
        a = admin.archive
        record(a, "最初大家定的车站是北站", 1, sender="以前的名片")
        record(a, "车站换到南站了", 8, index="target")
        record(a, "我的车站是东站", 7, peer=GROUP, sender="阿秋")
        record(a, "另一个群的车站", 7, peer=Peer("123", MEMBER.user, "g2"), index="target")
        msg = Message(GROUP, "q", "他说的车站是哪儿？", ref="target", body_kind="reply")
        app.submit(msg)
        await app.drain()
        [prompt] = app.model.prompts
        assert (
            "北站" in prompt.context and "南站" in prompt.context and "东站" not in prompt.context
        )
        box = prompt.tools
        record(a, "迟到的车站消息", 3)
        for query in ("from=quoted 车站", "name=小夏 车站"):
            hit = await recall(box, query)
            assert "北站" in hit and "南站" in hit
            assert all(s not in hit for s in ("迟到", "东站", "另一个群", MEMBER.user))
        assert "东站" in await recall(box, "from=me 车站")
        assert "南站" not in await recall(box, "from=quoted before=1970-01-05 车站")
        assert "南站" not in await recall(box, "from=private-identifier")
        assert "南站" not in await recall(box, "from=mentioned")
        app.config.access.ignored_users.append(MEMBER.user)
        assert "北站" not in await recall(box, "车站")
        opts.model_search_groups.clear()
        assert "东站" not in await recall(box, "车站")


async def test_only_actual_mentioned_target_and_merged_question(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        a = admin.archive
        record(a, "我搬过一架钢琴", 2)
        first = mentioned("<@private-identifier>", "a")
        later = mentioned("之前做过什么？", "b")
        assert first.mentioned_users == (MEMBER.user,)
        assert not later.mentioned_users
        assert merge(first, later).mentioned_users == (MEMBER.user,)
        app.submit(merge(first, later))
        await app.drain()
        assert "钢琴" in app.model.prompts[-1].context


async def test_memory_permission_gates_and_quoted_text_is_not_a_query(tmp_path):
    opts = enabled(model_search_groups=[])
    async with server(tmp_path, Management(), history=opts) as (send, _, app, _, admin):
        record(admin.archive, "最早的方案叫长尾彗星", 8)
        await send("方案之前叫什么？", GROUP)
        assert "长尾" not in app.model.prompts[-1].context
        opts.model_search_groups.append("g1")
        app.config.memory.enabled = False
        await send("最早的方案呢？", GROUP)
        assert "长尾" not in app.model.prompts[-1].context
        app.config.memory.enabled = True
        app.submit(
            Message(GROUP, "quoted-query", "嗯", quote="@小夏 最早的方案", body_kind="reply")
        )
        await app.drain()
        assert "长尾" not in app.model.prompts[-1].context
        await send("最早的方案", GROUP)
        assert "长尾" in app.model.prompts[-1].context
        admin.archive.clear(MEMBER)
        await send("之前的方案叫什么来着", GROUP)
        assert "长尾" not in app.model.prompts[-1].context


async def test_find_late_passage_strip_quotes_and_reject_accidental_shared_word(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        a = admin.archive
        record(a, "当时准备的颜色是浅黄色" + "星" * 5200 + "海报改成暗红色，印刷稿已经出好了", 3)
        record(a, "版式我没有修改", 4, quote="海报忽然换成紫色")
        record(a, "准备当天演出的曲目，今晚排练", 2)
        await send("以前海报用的什么配色？", GROUP)
        p = app.model.prompts[-1]
        assert "暗红色" in p.context and "紫色" not in p.context
        assert "星" * 110 not in p.context
        await send("准备一份咖啡店的装修清单", GROUP)
        assert "今晚排练" not in app.model.prompts[-1].context


async def test_topic_retrieval_never_discards_earliest_and_latest_active_dates(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        for day in range(1, 93):
            record(admin.archive, f"潮汐观测方案调整到第{day}版", day)
        await send("以前潮汐观测方案怎么变的？", GROUP)
        [p] = app.model.prompts
        assert "第1版" in p.context and "第92版" in p.context
        assert 6 <= p.context.count("观测方案") <= 14
        assert len(p.context) < 2100
        assert "第1版" in await recall(p.tools, "潮汐观测 before=1970-01-04")
        assert "第92版" not in await recall(p.tools, "潮汐观测 before=1970-01-04")


async def test_self_private_group_and_clear_exclusions_survive_restart(tmp_path):
    opts = enabled(profiles=True)
    async with server(tmp_path, Management(), history=opts) as (send, _, app, _, admin):
        first = record(admin.archive, "我喜欢龙井茶。", 1, peer=ALICE)
        record(admin.archive, "周三在茶馆包了一间屋子", 4, peer=ALICE)
        record(admin.archive, "秘密私聊里说的其他茶馆", 3, peer=BOB)
        record(admin.archive, "群里说的茶馆安排", 5, peer=GROUP)
        await send("我上次在茶馆做什么？", ALICE)
        current = app.model.prompts[-1]
        assert (
            "包了一间" in current.context
            and "秘密私聊" not in current.context
            and "群里说的" not in current.context
        )
        assert "已移除" in await send(f"/a profile forget #{first}", ALICE)
        assert "龙井" in await send("/a history 龙井", ALICE)
        await send("之前我都聊过什么？", ALICE)
        assert "龙井" not in app.model.prompts[-1].context
        assert "已清除" in await send("/a profile clear confirm", ALICE)
    async with server(tmp_path, Management(), history=opts) as (send, _, app, _, admin):
        await send("我之前去茶馆做了什么", ALICE)
        assert "包了一间" not in app.model.prompts[-1].context
        assert "包了一间" in await send("/a history 茶馆", ALICE)


async def test_scope_revoked_while_worker_is_reading_discards_result(tmp_path, monkeypatch):
    import asyncio
    import threading

    from kasumi.management import recall as module

    opts = enabled()
    async with server(tmp_path, Management(), history=opts) as (_, _, app, _, admin):
        record(admin.archive, "公演最早定在北区礼堂", 2)
        event = threading.Event()
        release = threading.Event()
        real_read = module.read

        def read(*args):
            result = real_read(*args)
            event.set()
            release.wait(3)
            return result

        monkeypatch.setattr(module, "read", read)
        app.submit(Message(GROUP, "new", "公演最早定在哪里？"))
        assert await asyncio.to_thread(event.wait, 2)
        opts.model_search_groups.clear()
        release.set()
        await app.drain()
        [p] = app.model.prompts
        assert not p.tools and "北区礼堂" not in p.context


async def test_ordinary_typed_alias_with_spaces_and_unambiguous_rename(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        record(admin.archive, "我以前是排练室的值班人", 3, sender="旧名")
        record(admin.archive, "今天我在看书", 10, sender="北 星")
        await send("@北 星 以前忙什么？", GROUP)
        assert "排练室" in app.model.prompts[-1].context
        record(
            admin.archive,
            "不应该把同名账号拼在一起",
            4,
            sender="北 星",
            peer=Peer("123", "other", "g1"),
        )
        await send("聊聊 @北 星 的经历", GROUP)
        assert "排练室" not in app.model.prompts[-1].context
        assert "不应该把同名" not in app.model.prompts[-1].context
        assert "无法唯一" in app.model.prompts[-1].context


async def test_conversation_recovers_an_older_direct_answer_without_repeating_search_word(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        a = admin.archive
        record(a, "下次公演集合地点在哪里？", 4, index="where")
        record(a, "就定在北门的银杏树旁边", 4, peer=GROUP, ref="where", sender="阿秋")
        record(a, "其他群自己的地点", 4, peer=Peer("123", "x", "g2"), ref="where")
        record(a, "顺便吃点零食吧", 4, peer=GROUP, ref="another")
        await send("以前说的公演集合地点是哪？", GROUP)
        [p] = app.model.prompts
        assert "银杏树" in p.context and "回复 #" in p.context
        assert "零食" not in p.context and "其他群" not in p.context
        assert "银杏树" not in await recall(p.tools, "name=小夏 公演")
        record(a, "晚来的同群回复", 3, peer=GROUP, ref="where")
        assert "晚来的" not in await recall(p.tools, "公演")


async def test_non_mentioned_speaker_and_relative_time_across_a_topic(tmp_path):
    from datetime import date, datetime, timedelta

    today = (date.today() - date(1970, 1, 1)).days
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        a = admin.archive
        for days, desc in [(1, "海边栈道"), (2, "高山缆车"), (8, "城市绿道")]:
            a.capture(
                Message(
                    MEMBER,
                    f"daily{days}",
                    "推荐大家走的路线是" + desc,
                    sender="小夏",
                    sent_at=int((datetime.now() - timedelta(days=days)).timestamp()),
                )
            )
        record(a, "路线还是公园比较好", today - 2, peer=GROUP, sender="阿秋")
        await send("昨天提到的路线呢？", GROUP)
        result = app.model.prompts[-1].context
        assert "海边栈道" in result and "高山缆车" not in result and "城市绿道" not in result
        await send("小夏以前提过哪些路线？", GROUP)
        result = app.model.prompts[-1].context
        assert "高山缆车" in result and "城市绿道" in result and "公园" not in result


async def test_context_excludes_unsolicited_ordinary_turns_and_permission_changes(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        for i in range(40):
            record(admin.archive, f"我之前收藏的手办有第{i}代", 20 + i, peer=ALICE)
        app.config.memory.recall_chars = 280
        await send("还记得我以前收藏的手办吗？", ALICE)
        result = app.model.prompts[-1].context
        assert "手办" in result and len(result) < 320
        app.config.memory.recall_chars = 0
        await send("再说说收藏的手办", ALICE)
        assert "手办" not in app.model.prompts[-1].context
        await send("/a bg 查查收藏的手办", ALICE)
        await app.workers.wait()
        bg = next(p for p in app.model.prompts if p.text == "查查收藏的手办")
        assert not bg.tools and "历史片段" not in bg.context


async def test_recall_uses_previous_schema_safely_and_survives_reopening(tmp_path):
    import sqlite3
    from contextlib import closing

    from kasumi.config import Settings

    path = Settings(home=tmp_path).database
    path.parent.mkdir(exist_ok=True, parents=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            "CREATE TABLE qq_history_meta(n INTEGER PRIMARY KEY REFERENCES qq_history(n) ON DELETE CASCADE,kind TEXT NOT NULL)"
        )
    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        record(admin.archive, "今年剧场安排了舞台剧", 7, peer=ALICE)
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        await send("剧场以前安排过哪些演出？", ALICE)
        assert "舞台剧" in app.model.prompts[-1].context
        assert app.store.db.execute("PRAGMA foreign_key_check").fetchall() == []


async def test_busy_single_day_preserves_early_middle_and_final_updates(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        for n in range(96):
            admin.archive.capture(
                Message(
                    MEMBER,
                    f"progress-{n}",
                    f"进度更新丨第{n:02d}批乐谱已经完成校对",
                    sender="小夏",
                    sent_at=DAY + 360 * n,
                    ambient=True,
                )
            )
        await send("以前的校对进度是怎么变化的？", GROUP)
        [p] = app.model.prompts
        assert "第00批" in p.context and "第95批" in p.context
        assert any(f"第{n}批" in p.context for n in range(30, 65))
        assert p.context.count("乐谱") <= 14
