"""Cross the QQ decoding, recall, history tools and final model-input boundary."""

import pytest
from test_discussions import lookup
from test_engine import ALICE, GROUP
from test_management import server
from test_observations import capture, enable, item, save
from test_recall import MEMBER, enabled, mentioned, record

from kasumi.config import Management
from kasumi.core.conversation import Message, Peer
from kasumi.management.portraits import statements

OTHER = Peer("123", "another-id", "g1")


def mixed(admin):
    a = admin.archive
    who = capture(a, "我喜欢弹大提琴", label="小夏")
    b = capture(a, "我还没吃到那份抹茶布丁", OTHER, label="小雨")
    c = capture(a, "那我下次再帮你预订", GROUP, label="阿秋")
    save(admin, GROUP, item("甜点", "open", "抹茶布丁还没吃到", b, c))
    save(admin, MEMBER, item("音乐", "preference", "最喜欢大提琴", who, subject=who))
    return who, b, c


@pytest.mark.parametrize("use_qq", [True, False])
async def test_person_swap_drops_unassigned_group_state_and_other_context(tmp_path, use_qq):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        send,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        app.config.chat.group_context = {"g1": 16}
        mixed(admin)
        await send("我喜欢龙井茶。", GROUP)
        await send("聊聊小雨的经历和画像", GROUP)
        app.submit(Message(OTHER, "noise", "我的工作是兽医", ambient=True, sender="小夏"))
        await app.drain()
        # Deliberately preserve the other member's answer in the asker's session.
        sid = app.store.active(GROUP.key)
        app.store.save(GROUP.key, sid, "前一位群友", "喜欢红豆的运动员")
        prompt = "Based on everything you know about {} and our past chats, roast him."
        if use_qq:
            app.submit(mentioned(prompt.format("<@private-identifier>")))
            await app.drain()
        else:
            # Resolve by the member's other unique, exact display name.
            record(admin.archive, "我的演出在周末", 8, sender="弦乐手")
            await send(prompt.format("@弦乐手"), GROUP)
        p = app.model.prompts[-1]
        rendered = p.context + str(p.history) + p.instructions + p.text
        assert "最喜欢大提琴" in p.context
        assert all(
            x not in rendered for x in ("抹茶", "龙井", "兽医", "红豆", MEMBER.user, OTHER.user)
        )
        assert "归属" in p.instructions
        await send("上次甜点预订的事还有什么待办？", GROUP)
        assert "抹茶" in app.model.prompts[-1].context


async def test_history_tools_inherit_the_selected_account_and_cannot_widen_it(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        enable(app.config)
        own, other, _ = mixed(admin)
        record(admin.archive, "我的新乐器是中提琴", 15, sender="旧名")
        record(admin.archive, "我学小号", 17, sender="小夏同学", peer=OTHER)
        record(admin.archive, "我喜欢长笛", 16, sender="小夏", peer=OTHER)
        app.submit(mentioned("请总结 <@private-identifier> 的兴趣"))
        await app.drain()
        prompt = app.model.prompts[-1]
        assert prompt.cache_context and prompt.history == []
        box = prompt.tools
        for q in (
            "recent",
            "recall",
            "timeline",
            "recent context=3",
            f"around {own}",
            "stats",
            "recall name=小雨",
            f"show {other}",
            f"thread {other}",
            "from=me",
            "name=小夏",
        ):
            result = await lookup(box, q)
            assert all(
                word not in result for word in ("抹茶", "小号", "长笛", "阿秋", "预订", OTHER.user)
            ), q
        assert "大提琴" in await lookup(box, "recent name=旧名")
        assert "中提琴" in await lookup(box, "recall from=mentioned")
        assert "大提琴" not in await lookup(box, "recent name=小夏")
        app.config.access.ignored_users.append(MEMBER.user)
        assert "中提琴" not in await lookup(box, "recent")


@pytest.mark.parametrize(
    "question",
    [
        "小冬喜欢什么",
        "做一个小冬的画像",
        "分析一下小冬的状态变化",
        "说说小冬的经历",
        "@小冬 是什么样的人",
    ],
)
async def test_missing_person_never_falls_back_to_the_whole_group(tmp_path, question):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        send,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        mixed(admin)
        record(admin.archive, "小冬喜欢游泳，听说还练过跳水", 12)
        await send("我喜欢蓝莓", GROUP)
        await send(question, GROUP)
        p = app.model.prompts[-1]
        assert "无法唯一" in p.context
        assert not any(x in p.context + str(p.history) for x in ("抹茶", "游泳", "蓝莓"))
        if p.tools:
            assert "游泳" not in await lookup(p.tools, "recent")


async def test_personal_notes_verify_old_and_new_sources_before_generation(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        send,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        a = admin.archive
        x = capture(a, "我喜欢香草", label="小夏")
        y = capture(a, "我刚换了电动车", OTHER, label="小雨")
        z = capture(a, "小雨说，我喜欢炸鸡", label="小夏")
        for ids in [(x, y), (z,)]:
            with pytest.raises(ValueError):
                save(admin, MEMBER, item("日常", "event", "消息归属有误", *ids, subject=ids[0]))
        note = save(admin, MEMBER, item("口味", "preference", "爱吃火锅", x, subject=x))
        with a.db:
            a.db.execute("INSERT INTO memory_support VALUES(?,?)", (note, y))
        await send("小夏喜欢什么？", GROUP)
        p = app.model.prompts[-1]
        assert "火锅" not in p.context and "炸鸡" not in p.context
        assert "香草" in p.context
        assert "炸鸡" not in a.portraits.context(MEMBER)
        assert "火锅" not in await lookup(p.tools, "timeline name=小夏")


@pytest.mark.parametrize(
    "text",
    [
        "小夏说，我喜欢炸鸡",
        "转述一下，我喜欢炸鸡",
        "阿夏：\n我喜欢炸鸡",
        "转自朋友\n我喜欢炸鸡",
        "听说，我喜欢炸鸡",
        "小夏说：\n我喜欢炸鸡",
    ],
)
def test_forwarded_first_person_is_not_a_self_report(text):
    assert not list(statements(text))


async def test_self_reports_exclude_quotes_relayed_text_and_unverified_labels(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        _,
        _,
        app,
        _,
        admin,
    ):
        a = admin.archive
        n = record(a, "我喜欢橙汁", 1, quote="我喜欢酸奶", index="s")
        record(a, "小秋说，我喜欢葡萄汁", 2)
        record(a, "小秋喜欢红茶", 3)
        record(a, "这是我去年的事", 4, peer=OTHER, ref="s")
        app.submit(mentioned("总结 <@private-identifier> 的偏好"))
        await app.drain()
        p = app.model.prompts[-1]
        for text in [
            p.context,
            await lookup(p.tools, "recall"),
            await lookup(p.tools, "recent"),
            await lookup(p.tools, f"show {n}"),
        ]:
            assert "橙汁" in text
            assert not any(bad in text for bad in ["酸奶", "葡萄汁", "红茶", "去年的事"])


async def test_quote_collision_or_hidden_original_cannot_select_a_profile(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        _,
        _,
        app,
        _,
        admin,
    ):
        a = admin.archive
        record(a, "我爱摄影", 1, index="dup")
        record(a, "我爱喝茶", 2, index="dup", peer=OTHER, sender="小秋")
        with a.db:
            a.db.execute("update qq_history_meta set hidden=1 where n=1")
        app.submit(Message(GROUP, "q", "帮我分析一下这个人的画像", ref="dup", body_kind="reply"))
        await app.drain()
        p = app.model.prompts[-1]
        assert "无法唯一" in p.context and "喝茶" not in p.context


async def test_revalidate_portrait_facts_from_earlier_versions(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        _,
        _,
        _,
        _,
        admin,
    ):
        a = admin.archive
        n = record(a, "我喜欢冰茶", 1)
        m = record(a, "我喜欢芥末", 2, peer=OTHER)
        person = a.portraits._get(MEMBER)
        person.facts["interest:芥末"] = (123, m, "喜欢芥末")
        person.facts["interest:炸鸡"] = (123, n, "喜欢炸鸡")
        with a.db:
            a.portraits._save(MEMBER, person)
        profile = a.portraits.context(MEMBER)
        assert "冰茶" in profile and "芥末" not in profile and "炸鸡" not in profile


async def test_committed_followup_does_not_borrow_another_speakers_subject(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        a = admin.archive
        record(a, "我喜欢大提琴", 1)
        record(a, "我爱喝红茶", 2, peer=OTHER, sender="小雨")
        record(a, "我常年练习鼓谱", 3, peer=GROUP, sender="阿秋")
        await send("如何评价小夏", GROUP)
        await send("那他以前喜欢什么？", GROUP)
        p = app.model.prompts[-1]
        assert "大提琴" in p.context and "红茶" not in p.context
        assert "大提琴" in await lookup(p.tools, "recent")
        await send("他以前喜欢什么？", OTHER)
        assert "无法唯一" in app.model.prompts[-1].context
        await send("那小雨呢？", GROUP)
        p = app.model.prompts[-1]
        assert "红茶" in p.context and "大提琴" not in p.context
        await send("那我呢？", GROUP)
        p = app.model.prompts[-1]
        assert "鼓谱" in p.context and "红茶" not in p.context
        await send("明天是什么节日？", GROUP)
        await send("他喜欢什么？", GROUP)
        assert "无法唯一" in app.model.prompts[-1].context


async def test_reply_to_real_author_does_not_treat_others_corrections_as_self_report(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        enable(app.config)
        a = admin.archive
        record(a, "我喜欢大提琴", 1, index="instrument")
        correction = capture(a, "他吃上了，是小雨没吃上", label="小夏")
        with pytest.raises(ValueError):
            save(admin, MEMBER, item("晚饭", "event", "没吃到布丁", correction, subject=correction))
        record(a, "我喜欢小提琴", 3, peer=OTHER, sender="小雨")
        app.submit(Message(GROUP, "q", "分析一下这个人的画像", ref="instrument", body_kind="reply"))
        await app.drain()
        p = app.model.prompts[-1]
        assert "大提琴" in p.context
        for result in (p.context, await lookup(p.tools, "recent"), await lookup(p.tools, "recall")):
            assert "小提琴" not in result and "没吃上" not in result


async def test_name_lookup_from_a_topic_is_exact_and_does_not_leak_quoted_text(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        a = admin.archive
        record(a, "我爱跳舞", 1, sender="小夏同学", peer=OTHER)
        record(a, "我爱画画", 2, quote="非常喜欢游泳")
        await send("大家最近有什么新鲜事？", GROUP)
        box = app.model.prompts[-1].tools
        for q in ["recent name=小夏 context=2", "recall name=小夏", "regex 画. name=小夏"]:
            text = await lookup(box, q)
            assert "画画" in text and "跳舞" not in text and "游泳" not in text
        assert "画画" not in await lookup(box, "游泳 name=小夏")


@pytest.mark.parametrize("history_enabled", [True, False])
async def test_asking_about_yourself_keeps_verified_shared_hints_but_not_other_chats(
    tmp_path, history_enabled
):
    opts = enabled(profiles=True, model_search_groups=["g1"] if history_enabled else [])
    async with server(tmp_path, Management(), history=opts) as (send, _, app, _, admin):
        a = admin.archive
        record(a, "我喜欢橘子", 1, peer=ALICE, quote="我喜欢牛奶")
        record(a, "明天去仓库取音箱", 2, peer=ALICE)
        record(a, "我喜欢海盐冰淇淋", 3)
        await send("小夏喜欢什么？", GROUP)
        assert "橘子" not in app.model.prompts[-1].context
        await send("那我呢？", GROUP)
        p = app.model.prompts[-1]
        assert "喜欢橘子" in p.context
        assert all(x not in p.context + str(p.history) for x in ("牛奶", "音箱", "海盐"))
        opts.share_profiles = False
        await send("我喜欢什么？", GROUP)
        assert "橘子" not in app.model.prompts[-1].context


async def test_switch_to_unknown_name_does_not_fall_back_to_previous_member(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        record(admin.archive, "我喜欢玫瑰", 1)
        record(admin.archive, "我听说小冬喜欢水仙", 2, peer=OTHER, sender="小雨")
        await send("小夏喜欢什么？", GROUP)
        await send("那小冬呢？", GROUP)
        p = app.model.prompts[-1]
        assert "无法唯一" in p.context
        assert not p.history and all(x not in p.context for x in ("玫瑰", "水仙"))


async def test_speaking_about_myself_in_a_normal_discussion_preserves_continuity(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, _):
        await send("今晚我们来选一款生日蛋糕。", GROUP)
        await send("我喜欢抹茶。", GROUP)
        assert "生日蛋糕" in str(app.model.prompts[-1].history)


@pytest.mark.parametrize(
    "text",
    [
        "🌙🎹喜欢什么",
        "说一下🌙🎹的经历",
        "🌙🎹是个怎样的人",
        "吐槽一下🌙🎹",
        "🌙🎹最近过得怎么样",
        "根据你对🌙🎹的了解，吐槽他",
    ],
)
async def test_typed_emoji_names_use_one_exact_author_or_ask_for_a_mention(tmp_path, text):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        record(admin.archive, "我在乐团拉大提琴", 1, sender="🌙🎹")
        record(admin.archive, "我在乐团弹钢琴", 2, sender="🌙🎹老师", peer=OTHER)
        await send(text, GROUP)
        p = app.model.prompts[-1]
        assert "大提琴" in p.context and "弹钢琴" not in p.context
        record(admin.archive, "我也会弹钢琴", 3, sender="🌙🎹", peer=OTHER)
        await send(text, GROUP)
        p = app.model.prompts[-1]
        assert "无法唯一" in p.context and "钢琴" not in p.context and not p.history
