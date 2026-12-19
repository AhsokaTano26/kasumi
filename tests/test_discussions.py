"""Verify what a foreground turn can actually learn from the local archive."""

import json

from test_engine import GROUP
from test_management import server
from test_recall import MEMBER, enabled, record

from kasumi.config import Management
from kasumi.core.conversation import Peer


async def lookup(box, query):
    return await box.invoke("qq_history", json.dumps({"query": query}))


async def test_unlinked_revisions_are_tentative_and_bounded(tmp_path):
    from kasumi.core.conversation import Message

    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        a = admin.archive
        for i, (when, body, ref) in enumerate(
            [
                (0, "卫衣团购周四截止", ""),
                (8, "另一件事", "other-thread"),
                (12, "没凑够十件，算了", ""),
                (26, "钱都退给大家了", ""),
                (3600, "无关内容", ""),
            ]
        ):
            a.capture(
                Message(
                    MEMBER,
                    f"id{i}",
                    body,
                    index=f"row{i}",
                    ref=ref,
                    sent_at=10000 + when,
                    ambient=True,
                )
            )
        await send("之前的卫衣团购呢？", GROUP)
        [p] = app.model.prompts
        assert "钱都退给大家了" in p.context and "未确认" in p.context
        assert "无关内容" not in p.context and "另一件事" not in p.context
        assert "钱都退给大家了" not in await lookup(p.tools, "recall 卫衣")


async def test_ambiguous_qq_index_cannot_join_different_people(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        a = admin.archive
        record(a, "公演方案开放征集", 3, index="same")
        record(a, "晚上吃苹果", 3, index="same", peer=GROUP)
        record(a, "这是哪个人的回复", 4, index="child", ref="same")
        await send("以前的公演方案", GROUP)
        [p] = app.model.prompts
        assert "哪个人" not in p.context and "苹果" not in p.context


async def test_recall_keeps_the_end_and_beginning_of_a_thread(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        a = admin.archive
        root = record(a, "拼车计划是南门八点半出发", 3, index="a")
        record(a, "封路，换东门，推迟一个小时", 4, peer=GROUP, index="b", ref="a")
        record(a, "夹进来的无关发言", 4, index="chatter")
        end = record(a, "就按修改版来", 4, index="c", ref="b")
        record(a, "好", 4, index="d", ref="c", peer=GROUP)
        outsider = record(a, "隔壁群的事", 4, index="a", peer=Peer("123", "x", "g2"))
        await send("上次拼车怎么定的？", GROUP)
        prompt = app.model.prompts[-1]
        assert "就按修改版来" in prompt.context and "东门" in prompt.context
        assert "隔壁" not in prompt.context and "无关" not in prompt.context
        record(a, "后来才看到的消息", 4, ref="c", index="e")
        for n in (root, end):
            thread = await lookup(prompt.tools, f"thread #{n}")
            assert "拼车" in thread and "就按修改版来" in thread and "· 好" in thread
            assert "后来" not in thread and "无关" not in thread and "隔壁" not in thread
        assert "隔壁" not in await lookup(prompt.tools, f"thread {outsider}")
        assert "东门" not in await lookup(prompt.tools, "recall 拼车 before=1970-01-05")
        app.config.access.ignored_users.append(MEMBER.user)
        assert "东门" not in await lookup(prompt.tools, f"thread {root}")


async def test_count_visible_full_range_instead_of_the_excerpt(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        a = admin.archive
        for i in range(23):
            record(a, f"一起练习鼓点{i}", 3 + i, index=f"m{i}")
        record(a, "今天休息", 28, quote="鼓点")
        record(a, "另一位也在练习鼓点", 29, peer=GROUP, sender="小秋")
        record(a, "鼓点", 29, peer=Peer("123", MEMBER.user, "g2"))
        record(a, "/a remember 鼓点", 30)
        await send("大家平常练什么？", GROUP)
        box = app.model.prompts[-1].tools
        record(a, "这条鼓点比问题晚", 32)
        answer = await lookup(box, "stats 鼓点")
        assert "24/25" in answer and "2 人" in answer and "23" in answer
        assert "今天休息" not in answer and MEMBER.user not in answer
        assert "23/24" in await lookup(box, "stats 鼓点 name=小夏")
        assert "1/1" in await lookup(box, "stats 鼓点 from=me")
        assert "1/1" in await lookup(box, "stats 鼓点 after=1970-01-30")
        app.config.access.ignored_users.append(MEMBER.user)
        assert "1/1" in await lookup(box, "stats 鼓点")
        app.config.history.model_search_groups.clear()
        assert "1/1" not in await lookup(box, "stats 鼓点")
