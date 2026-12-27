"""A speaker can move between QQ chats without carrying the chats with them."""

import json
import sqlite3
from contextlib import closing

from test_engine import ALICE, BOB, GROUP
from test_full_history import ambient
from test_management import event, server

from kasumi.channels.qq import decode
from kasumi.config import Access, HistoryOptions, Management
from kasumi.core.conversation import Message, Peer
from kasumi.management.portraits import Portraits

OTHER = Peer("123", "alice", "g2")


def active():
    return HistoryOptions(record_all=True, profiles=True)


async def test_default_shares_one_speakers_hints_but_not_chat_history_or_tools(tmp_path):
    async with server(tmp_path, Management(), history=active()) as (send, _, app, gw, admin):
        await send("请叫我阿夏。我喜欢桃子。回答简短一些。")
        await send("明天去取包裹")
        await send("/a remember 取件凭证")
        gw._dispatch(ambient("我喜欢弹吉他。", "ambient"))
        gw._dispatch(ambient("我喜欢画画。", "second", user="bob"))
        await send("晚上好", OTHER)
        prompt = app.model.prompts[-1]
        assert all(x in prompt.context for x in ("阿夏", "喜欢桃子", "简短", "弹吉他"))
        assert not prompt.history and not prompt.tools and not prompt.web_search
        assert not any(
            x in prompt.context + prompt.instructions
            for x in ("取包裹", "取件凭证", "画画", "alice", "g1", "小夏")
        )
        assert not OTHER.owner(app.config.access)
        assert "桃子" not in await send("/a profile", GROUP)
        assert "桃子" not in await send("/a history 桃子", GROUP)
        await send("我喜欢阅读。", OTHER)
        await send("今天练什么？")
        assert "弹吉他" in app.model.prompts[-1].context and "阅读" in app.model.prompts[-1].context
        await send("早", BOB)
        assert "画画" in app.model.prompts[-1].context
        assert "阿夏" not in app.model.prompts[-1].context
        assert not admin.archive.portraits.context(Peer("999", "alice", "g2"))


async def test_newer_facts_revoke_and_clear_without_copying_between_chats(tmp_path):
    async with server(tmp_path, Management(), history=active()) as (send, _, app, _, admin):
        people = admin.archive.portraits
        for peer, mid, stamp, words in (
            (ALICE, "1", 100, "叫我小夏吧。我喜欢咖啡。"),
            (GROUP, "2", 101, "叫我阿秋吧。我不喜欢咖啡了。我喜欢烘焙。"),
            (OTHER, "3", 99, "我叫旧名。"),
            (ALICE, "4", 101, "我叫小冬。"),
        ):
            assert admin.archive.capture(Message(peer, mid, words, sent_at=stamp))
        for peer in (ALICE, GROUP, OTHER):
            hints = people.context(peer)
            assert "小冬" in hints and "不喜欢咖啡" in hints and hints.count("咖啡") == 1
            assert not any(name in hints for name in ("小夏", "阿秋", "旧名"))
        assert "已移除" in await send("/a profile forget #2", GROUP)
        assert "烘焙" not in people.context(OTHER)
        await send("我喜欢水彩。", GROUP)
        app.config.access.allowed_groups = ["g2"]
        assert "水彩" not in people.context(ALICE)
        app.config.access.allowed_groups = []
        assert "水彩" in people.context(ALICE)
        await send("/a clear confirm", GROUP)
        assert "水彩" not in people.context(ALICE)
        app.config.access.private = False
        assert "小冬" not in people.context(OTHER)
    async with server(tmp_path, Management(), history=active()) as (_, _, _, _, admin):
        assert "小冬" in admin.archive.portraits.context(OTHER)
        assert "水彩" not in admin.archive.portraits.context(OTHER)


def test_old_portraits_are_available_immediately_without_replaying_history():
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE qq_portraits(peer TEXT PRIMARY KEY,bot TEXT,grp TEXT,body TEXT)")
        db.execute(
            "INSERT INTO qq_portraits VALUES(?,?,?,?)",
            (
                GROUP.key,
                GROUP.bot,
                GROUP.group,
                json.dumps({"first": 1, "last": 1, "facts": {"name": [1, 1, "称呼 小夏"]}}),
            ),
        )
        db.commit()
        for _ in range(2):
            people = Portraits(db, active(), Access(), "123")
            assert "小夏" in people.context(ALICE)
            assert "小夏" in people.context(OTHER)
            assert not people.context(BOB)
        assert db.execute("SELECT count(*) FROM qq_portraits").fetchone() == (1,)
        assert "小夏" in people.command(GROUP, "")


def test_aggregate_limits_interests_and_counts_topics_once_per_message():
    with closing(sqlite3.connect(":memory:")) as db:
        people = Portraits(db, active(), Access(), "123")
        for i in range(12):
            peer = Peer("123", "alice", f"r{i}")
            people.observe(Message(peer, f"m{i}", f"我喜欢乐队{i}号。"), i + 1, i + 1)
        context = people.context(ALICE)
        assert context.count("我喜欢") == 0 and context.count("喜欢乐队") == 8
        assert "乐队11号" in context and "乐队3号" not in context
        assert "常聊 音乐" in context
        assert not people.context(BOB)
        assert len(context) < 320


def test_cross_app_id_is_taken_only_from_the_sending_author():
    frame = ambient("你好")
    frame["d"]["author"]["union_openid"] = "only-from-QQ"
    msg = decode("123", frame, record_all=True)
    assert msg.union_key and "only-from-QQ" not in repr(msg)
    assert msg.union_key != decode("456", frame, record_all=True).union_key
    for invalid in (None, "", 4, [], "../bad", "0", "a" * 129):
        frame["d"]["author"]["union_openid"] = invalid
        frame["d"]["mentions"] = [{"union_openid": "only-from-QQ"}]
        assert not decode("123", frame, record_all=True).union_key


def test_familiar_speaker_with_no_preferences_does_not_expose_names_or_messages():
    with closing(sqlite3.connect(":memory:")) as db:
        people = Portraits(db, active(), Access(), "123")
        people.observe(Message(GROUP, "a", "普通对话", sender="群名片"), 1, 1)
        people.observe(Message(BOB, "b", "普通对话", sender="群名片"), 2, 1)
        assert not people.context(BOB)
        assert not people.context(GROUP)
        for peer in (ALICE, OTHER):
            assert "见过" in people.context(peer)
            assert "群名片" not in people.context(peer)
            assert "普通对话" not in people.context(peer)
        people.opts.share_profiles = False
        assert not people.context(ALICE)


def test_union_links_include_older_same_openid_rows_in_both_directions_and_respect_access():
    with closing(sqlite3.connect(":memory:")) as db:
        people = Portraits(db, active(), Access(), "123")
        people.observe(Message(GROUP, "1", "我喜欢樱桃"), 1, 1)
        people.observe(Message(OTHER, "2", "我喜欢梨", union_key=b"same"), 2, 2)
        people.observe(Message(BOB, "3", "我喜欢苹果", union_key=b"same"), 3, 3)
        for peer in (BOB, GROUP, OTHER):
            context = people.context(peer)
            assert all(word in context for word in ("樱桃", "梨", "苹果"))
        people.access.allowed_groups = ["g1"]
        assert "苹果" not in people.context(GROUP)
        assert "樱桃" not in people.context(BOB)
        people.access.allowed_groups = []
        people.clear(OTHER, whole=True)
        assert "樱桃" not in people.context(BOB)
        assert "苹果" not in people.context(GROUP)


def test_conflicting_identity_signals_do_not_bridge_speakers():
    with closing(sqlite3.connect(":memory:")) as db:
        people = Portraits(db, active(), Access(), "123")
        people.observe(Message(GROUP, "1", "叫我小明", union_key=b"first"), 1, 1)
        people.observe(Message(OTHER, "2", "我喜欢草莓", union_key=b"second"), 2, 2)
        people.observe(Message(BOB, "3", "我喜欢栗子", union_key=b"first"), 3, 3)
        assert "草莓" not in people.context(GROUP)
        assert "小明" not in people.context(OTHER)
        assert "小明" not in people.context(BOB)
        people.observe(Message(GROUP, "4", "普通对话", union_key=b"second"), 4, 4)
        assert "草莓" not in people.context(GROUP)
        assert "小明" not in people.context(OTHER)
        people.clear(GROUP)
        people.observe(Message(GROUP, "5", "早上好", union_key=b"second"), 5, 5)
        assert "草莓" in people.context(GROUP)


async def test_qq_union_identity_survives_restart_but_confers_no_permission(tmp_path, caplog):
    private = event(
        "C2C_MESSAGE_CREATE",
        id="private",
        content="我叫小满。我喜欢插画。",
        author={"user_openid": "alice", "union_openid": "link-not-a-name"},
    )
    group = event(
        "GROUP_AT_MESSAGE_CREATE",
        id="group",
        group_openid="g1",
        content="你好",
        author={"member_openid": "member", "union_openid": "link-not-a-name"},
    )
    async with server(tmp_path, Management(), history=active()) as (_, _, app, gw, _):
        gw._dispatch(private)
        await app.drain()
    async with server(tmp_path, Management(), history=active()) as (send, _, app, gw, admin):
        gw._dispatch(group)
        await app.drain()
        prompt = app.model.prompts[-1]
        assert "小满" in prompt.context and "插画" in prompt.context
        assert "当前发言者是你的主人" in prompt.instructions
        assert "link-not-a-name" not in repr(prompt) + caplog.text
        assert "link-not-a-name" not in "".join(app.store.db.iterdump())
        member = Peer("123", "member", "g1")
        assert not member.owner(app.config.access)
        assert "不能使用" in await send("/a id", member)
        assert "不能使用" in await send("/k status", member)
        assert "5 小时剩余" in await send("/k 额度", member)
        await send("不带关联字段的下一条", member)
        assert "小满" in app.model.prompts[-1].context
        assert "小满" not in admin.archive.portraits.context(Peer("123", "stranger", "g1"))
        app.config.access.ignored_users.append("alice")
        assert "小满" not in admin.archive.portraits.context(member)
        app.config.access.ignored_users.clear()
        await send("/a profile clear confirm", ALICE)
        assert "小满" not in admin.archive.portraits.context(member)
