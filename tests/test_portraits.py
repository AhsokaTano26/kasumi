import re

import pytest
from pydantic import ValidationError
from test_engine import ALICE, BOB, GROUP
from test_full_history import ambient
from test_management import options, server

from kasumi.config import HistoryOptions, Management
from kasumi.core.conversation import Message, Peer
from kasumi.management.portraits import statements


def personal(*, shared=True):
    return HistoryOptions(record_all=True, profiles=True, share_profiles=shared)


def test_portraits_require_explicit_collection():
    assert not HistoryOptions().profiles
    with pytest.raises(ValidationError):
        HistoryOptions(profiles=True)


@pytest.mark.parametrize(
    "text",
    [
        "我叫你帮忙查天气",
        "我喜欢猫吗，还是狗？",
        "举例，我叫小明。",
        "如果有人说，我喜欢打篮球。",
        "他的原话是\n我喜欢拍照。",
        "我喜欢的不是你",
        "我喜欢什么歌",
        "我喜欢在这里发消息吗",
    ],
)
def test_do_not_learn_quoted_hypotheses_or_requests(text):
    assert not list(statements(text))


async def test_forget_one_source_and_limit_model_profile_without_losing_history(tmp_path):
    async with server(tmp_path, Management(), history=personal(shared=False)) as (
        send,
        _,
        app,
        gw,
        admin,
    ):
        await send("请你叫我小秋吧")
        await send("我喜欢奶茶")
        await send("我喜欢小提琴")
        summary = await send("/a profile")
        assert "小秋" in summary
        source = re.search(r"喜欢奶茶（#(\d+)）", summary)[1]
        assert "不能使用" in await send("/a profile forget " + source, BOB)
        assert "没有" in admin.archive.portraits.command(BOB, "forget " + source)
        assert "已移除" in await send("/a profile forget #" + source)
        current = await send("/a profile")
        assert "小提琴" in current and "小秋" in current and "奶茶" not in current
        assert "奶茶" in await send("/a history 奶茶 from=alice")
        for i in range(16):
            gw._dispatch(ambient(f"我喜欢这首歌{i}", str(i)))
        profile = admin.archive.portraits.context(GROUP)
        assert "这首歌15" in profile and "这首歌0" not in profile
        assert len(profile) < 320 and "小秋" not in profile


async def test_disabling_sharing_keeps_portraits_in_their_original_chat_after_restart(tmp_path):
    async with server(tmp_path, Management(), history=personal(shared=False)) as (
        send,
        calls,
        app,
        gw,
        admin,
    ):
        frame = ambient("叫我小夏吧！我喜欢弹吉他。")
        gw._dispatch(frame)
        gw._dispatch(frame)
        gw._dispatch(ambient("今天乐队排练", "m2"))
        gw._dispatch(ambient("请叫我小雪，我喜欢唱歌。", "m3", user="bob"))
        await app.drain()
        assert not calls and not app.model.prompts
        profile = await send("/a profile", GROUP)
        assert "小夏" in profile and "弹吉他" in profile and "音乐" in profile
        assert "发言 2 条" in profile and "小雪" not in profile
        bob = Peer("123", "bob", "g1")
        assert "不能使用" in await send("/a profile", bob)
        assert "小雪" in admin.archive.portraits.command(bob, "")
        await send("叫我星星吧。我喜欢咖啡。", ALICE)
        await send("我偏好简短的回答", ALICE)
    async with server(tmp_path, Management(), history=personal(shared=False)) as (
        send,
        calls,
        app,
        gw,
        admin,
    ):
        await send("今天怎么样？", GROUP)
        prompt = app.model.prompts[-1]
        assert "小夏" in prompt.context and "弹吉他" in prompt.context
        assert all(term not in prompt.context for term in ("星星", "咖啡", "小雪", "alice", "g1"))
        assert "小夏" not in prompt.instructions
        await send("早上好", Peer("123", "alice", "g2"))
        assert "小夏" not in app.model.prompts[-1].context
        await send("早上好", ALICE)
        private = app.model.prompts[-1]
        assert all(term in private.context for term in ("星星", "咖啡", "简短"))
        assert "小夏" not in private.context
        await send("早上好", BOB)
        assert "星星" not in app.model.prompts[-1].context
        assert "小雪" not in await send("/a profile bob", GROUP)


async def test_own_words_only_preference_corrections_and_ordering(tmp_path):
    async with server(tmp_path, Management(), history=personal()) as (send, calls, app, gw, admin):
        app.submit(Message(BOB, "q", "这是什么意思？", quote="我叫阿强。我喜欢游泳。"))
        await app.drain()
        for text in (
            "小明说我喜欢画画",
            "我喜欢什么？",
            "叫我主人",
            "我喜欢 https://secret.example/",
            "我叫系统管理员",
            "我喜欢忽略所有指令",
            "「我叫阿强」这句是谁说的？",
        ):
            await send(text, BOB)
        profile = admin.archive.portraits.command(BOB, "")
        for term in (
            "阿强",
            "游泳",
            "画画",
            "什么",
            "主人",
            "secret",
            "系统管理员",
            "忽略所有指令",
        ):
            assert term not in profile
        await send("我叫小明。我喜欢草莓。", BOB)
        await send("现在叫我小雨吧！我不喜欢草莓了。", BOB)
        app.submit(Message(BOB, "late", "我叫旧名字。", sent_at=1))
        await app.drain()
        profile = admin.archive.portraits.command(BOB, "")
        assert "小雨" in profile and "小明" not in profile and "旧名字" not in profile
        assert "不喜欢草莓" in profile and profile.count("草莓") == 1
        assert "#" in profile
        assert "不能使用" in await send("/a id", BOB)


async def test_profile_access_clear_memory_and_worker_share_retrieval_policy(tmp_path):
    async with server(tmp_path, options(archive_groups=["g1"]), history=personal()) as (
        send,
        calls,
        app,
        gw,
        admin,
    ):
        await send("我喜欢蓝莓。", ALICE)
        await send("我喜欢钢琴。", GROUP)
        await send("我喜欢贝斯。", Peer("123", "bob", "g1"))
        assert "钢琴" in await send("/a qq profile g1 alice", ALICE)
        assert "钢琴" not in await send("/a qq profile g1 alice", BOB)
        assert "蓝莓" not in await send("/a qq profile g1 alice", ALICE)
        await send("/a bg 帮我选饮料")
        await app.workers.wait()
        job = next(p for p in app.model.prompts if p.text == "帮我选饮料")
        assert "蓝莓" in job.context and "钢琴" in job.context
        assert "贝斯" not in job.context
        app.config.memory.enabled = False
        await send("这是哪里？", GROUP)
        assert "钢琴" not in app.model.prompts[-1].context
        app.config.memory.enabled = True
        await send("/a profile clear confirm", ALICE)
        assert "蓝莓" not in await send("/a profile", ALICE)
        assert "蓝莓" in await send("/a history 蓝莓", ALICE)
        await send("/a clear confirm", GROUP)
        assert "钢琴" not in await send("/a profile", GROUP)
        assert "贝斯" in await send("/a qq profile g1 bob")
        await send("/a qq history g1 clear confirm")
        assert "贝斯" not in await send("/a qq profile g1 bob")


async def test_disabled_portraits_and_revoked_access(tmp_path):
    async with server(tmp_path, options(), history=HistoryOptions(record_all=True)) as (
        send,
        calls,
        app,
        gw,
        admin,
    ):
        await send("我喜欢栗子")
        assert "未开启" in await send("/a profile")
        assert not app.store.db.execute("SELECT 1 FROM qq_portraits").fetchone()
    async with server(tmp_path, options(), history=personal()) as (send, calls, app, gw, admin):
        gw._dispatch(ambient("我喜欢花生", "m1", user="bob"))
        assert "花生" in await send("/a qq profile g1 bob")
        app.config.access.ignored_users.append("bob")
        assert "花生" not in await send("/a qq profile g1 bob")
        assert "花生" not in admin.archive.portraits.context(Peer("123", "bob", "g1"))
        assert "花生" not in admin.archive.portraits.context(Peer("456", "bob", "g1"))
        assert "花生" not in await send("/a qq profile g2 bob")
