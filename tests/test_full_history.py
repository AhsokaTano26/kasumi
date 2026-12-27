import json
import logging
import time
from dataclasses import replace

import pytest
from test_engine import ALICE, BOB, GROUP
from test_management import event, options, server

from kasumi.channels.qq import QQError
from kasumi.config import HistoryOptions, Management
from kasumi.core.commands import DENIED_NOTICE
from kasumi.core.conversation import Message, Peer, Receipt


def history(app):
    return app.store.db.execute(
        "SELECT sender,body,kind FROM qq_history JOIN qq_history_meta USING(n) ORDER BY n"
    ).fetchall()


def ambient(text, mid="m1", user="alice", **extra):
    return event(
        "GROUP_MESSAGE_CREATE",
        id=mid,
        author={"member_openid": user, "username": "小夏"},
        group_openid="g1",
        content=text,
        **extra,
    )


async def test_full_group_quota_without_mention_is_local_and_deduplicated(tmp_path):
    async with server(tmp_path, Management(), history=HistoryOptions(record_all=True)) as (
        _,
        calls,
        app,
        gw,
        _,
    ):
        app.config.qq.full_groups = ["g1"]
        app.config.qq.quote_replies = True
        frame = ambient("/a quota", user="bob", message_scene={"ext": ["msg_idx=idx1"]})
        gw._dispatch(frame)
        gw._dispatch(frame)
        await app.drain()
        assert len(calls) == 1
        method, path, body = calls[0]
        assert method == "POST" and path == "/v2/groups/g1/messages"
        assert body["msg_id"] == "m1" and body["message_reference"] == {"message_id": "idx1"}
        assert "5 小时剩余 100%" in body["content"] and "7 天剩余 100%" in body["content"]
        assert "$" not in body["content"] and "主人" not in body["content"]
        assert history(app) == [
            ("bob", "[命令 /a quota]", "command"),
            ("bot", "[命令回执 /a quota]", "notice"),
        ]
        app.config.chat.group_context = {"g1": 12}
        for i, text in enumerate(("/k 额度", "/a limit", "/a quota"), 2):
            gw._dispatch(ambient(text, f"q{i}"))
            await app.drain()
            assert calls[-1][2]["content"] == body["content"]
        assert len(calls) == 4 and not app.model.prompts
        assert not app.groups.rooms.get(("123", "g1"))
        assert app.store.db.execute("SELECT count(*) FROM quota_usage").fetchone() == (0,)


async def test_guest_commands_never_feed_the_model_archive_content_or_group_context(
    tmp_path, caplog
):
    caplog.set_level(logging.INFO, logger="kasumi")
    opts = options(archive_groups=["g1"], member_history_groups=["g1"])
    hist = HistoryOptions(record_all=True, profiles=True, model_search_groups=["g1"])
    async with server(tmp_path, opts, history=hist) as (_, calls, app, gw, admin):
        app.config.qq.full_groups = ["g1"]
        app.config.chat.group_context = {"g1": 12}
        gw._dispatch(ambient("/a new 隐藏正文", "silent", "bob"))
        frame = ambient(
            "/k queue 隐藏正文",
            "direct",
            "bob",
            mentions=[{"is_you": True, "member_openid": "bot"}],
            attachments=[
                {
                    "filename": "隐藏文件.jpg",
                    "content_type": "image/jpeg",
                    "url": "https://gchat.qpic.cn/private",
                }
            ],
        )
        gw._dispatch(frame)
        gw._dispatch(frame)
        await app.drain()
        assert len(calls) == 1 and calls[0][2]["msg_id"] == "direct"
        assert calls[0][2]["content"] == DENIED_NOTICE
        assert history(app) == [
            ("bob", "[命令 /a denied]", "command"),
            ("bob", "[命令 /a denied]", "command"),
            ("bot", "[命令回执 /a denied]", "notice"),
        ]
        assert "隐藏" not in caplog.text and "命令权限不足" in caplog.text
        assert not admin.archive.media and not app.groups.rooms.get(("123", "g1"))
        assert not app.model.prompts
        assert app.store.db.execute("SELECT count(*) FROM quota_usage").fetchone() == (0,)


async def test_group_quota_without_archive_obeys_rate_and_access_limits(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="kasumi")
    async with server(tmp_path, Management(), history=HistoryOptions(record_all=False)) as (
        _,
        calls,
        app,
        gw,
        _,
    ):
        app.config.qq.full_groups = ["g1"]
        app.config.chat.max_per_minute = 1
        app.config.access.allowed_groups = ["other"]
        gw._dispatch(ambient("/a quota", "excluded", "private-user"))
        app.config.access.allowed_groups = ["g1"]
        gw._dispatch(ambient("/a quota", "allowed", "private-user"))
        gw._dispatch(ambient("/a quota", "limited", "private-user"))
        await app.drain()
        assert [call[2]["msg_id"] for call in calls] == ["allowed"]
        assert not app.model.prompts
        assert "群内免 @ 查询额度" in caplog.text and "频率上限" in caplog.text
        assert "private-user" not in caplog.text and "剩余 100%" not in caplog.text


async def test_group_quota_keeps_other_commands_and_unapproved_events_silent(tmp_path):
    async with server(tmp_path, Management(), history=HistoryOptions(record_all=True)) as (
        _,
        calls,
        app,
        gw,
        _,
    ):
        app.config.chat.group_context = {"g1": 12}
        gw._dispatch(ambient("/a quota", "archive-only"))
        app.config.qq.full_groups = ["g1"]
        app.config.access.ignored_users = ["ignored"]
        gw._dispatch(ambient("/a quota", "ignored", user="ignored"))
        gw._dispatch(ambient("/a quota", "media", attachments=[{"filename": "data.bin"}]))
        gw._dispatch(
            ambient("/a quota", "reply", message_type=103, msg_elements=[{"content": "quote"}])
        )
        gw._dispatch(
            ambient("", "forward", message_type=102, msg_elements=[{"content": "/a quota"}])
        )
        for i, text in enumerate(
            ("/a status", "/a new", "/a quota bob", "/a diagnose", "请发 /a quota")
        ):
            gw._dispatch(ambient(text, f"other{i}"))
        await app.drain()
        assert not calls and not app.model.prompts
        app.config.qq.full_groups.clear()
        gw._dispatch(
            ambient("/a quota", "direct", mentions=[{"is_you": True, "member_openid": "bot"}])
        )
        await app.drain()
        assert len(calls) == 1 and calls[0][2]["msg_id"] == "direct"
        assert "5 小时剩余" in calls[0][2]["content"] and not app.model.prompts


async def test_group_context_logs_distinguish_archiving_buffering_and_use(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="kasumi")
    async with server(tmp_path, Management(), history=HistoryOptions(record_all=True)) as (
        send,
        calls,
        app,
        gw,
        _,
    ):
        app.config.chat.group_context = {"g1": 12}
        gw._dispatch(ambient("只归档第一条", "m1"))
        assert "仅归档" in caplog.text and "未列入 full_groups" in caplog.text
        app.config.qq.full_groups = ["g1"]
        app.config.chat.group_context.clear()
        gw._dispatch(ambient("只归档第二条", "m2"))
        assert "未配置本群 group_context" in caplog.text
        app.config.chat.group_context = {"g1": 12}
        gw._dispatch(ambient("", "m3", attachments=[{"filename": "未识别.bin"}]))
        assert "正文或附件暂不支持" in caplog.text
        gw._dispatch(ambient("这是要带入的普通发言", "m4", user="private-user"))
        await app.drain()
        assert "已加入本群上下文" in caplog.text
        assert not calls and not app.model.prompts
        await send("刚才聊了什么", GROUP)
        assert "这是要带入的普通发言" in app.model.prompts[-1].context
        assert "只归档" not in app.model.prompts[-1].context
        assert "近期发言=1 引用=0" in caplog.text
        assert all(s not in caplog.text for s in ("带入的普通发言", "private-user", "未识别.bin"))


@pytest.mark.parametrize("disabled", ["", "search", "full", "context"])
async def test_restart_restores_only_authorized_recent_group_text_once(tmp_path, disabled, caplog):
    opts = HistoryOptions(record_all=True, model_search_groups=["g1"])
    member = Peer("123", "bob", "g1")
    ignored = Peer("123", "ignored", "g1")
    now = int(time.time())
    async with server(tmp_path, Management(), history=opts) as (_, _, _, _, admin):
        archive = admin.archive
        archive.capture(Message(member, "expired", "过期排练", ambient=True, sent_at=now - 1900))
        archive.capture(Message(BOB, "direct", "私聊秘密"))
        archive.capture(Message(Peer("123", "bob", "g2"), "other", "另一个群"))
        archive.capture(Message(ignored, "ignored", "不再准入"))
        archive.capture(Message(member, "secret", "/a remember 秘密笔记"))
        archive.capture(Message(member, "normal", "周六排练", ambient=True, sent_at=now - 120))
        original = Message(member, "question", "有变动吗", quote="引用里的内容")
        archive.capture(original)
        archive.delivered(original, "时间不变", Receipt("reply", "old-index"))
    if disabled == "search":
        opts.model_search_groups.clear()
    caplog.set_level(logging.INFO, logger="kasumi")
    async with server(tmp_path, Management(), history=opts) as (send, _, app, _, admin):
        app.config.access.ignored_users = ["ignored"]
        if disabled != "context":
            app.config.chat.group_context = {"g1": 12}
        if disabled != "full":
            app.config.qq.full_groups = ["g1"]
        app.submit(Message(member, "live", "新发言", ambient=True))
        await app.drain()
        assert not app.model.prompts
        assert not app.groups.is_reply(Message(GROUP, "x", "旧回复", ref="old-index"))
        await send("大家刚说了啥", GROUP)
        context = app.model.prompts[-1].context
        assert all(
            x not in context
            for x in ("过期排练", "私聊秘密", "另一个群", "不再准入", "秘密笔记", "引用里的内容")
        )
        if disabled:
            assert "周六排练" not in context and "时间不变" not in context
            return
        assert context.count("周六排练") == 1 and context.count("新发言") == 1
        assert context.index("周六排练") < context.index("有变动吗") < context.index("时间不变")
        assert context.index("时间不变") < context.index("[新增发言]") < context.index("新发言")
        line = app.groups.rooms["123", "g1"][0]
        assert time.monotonic() - line.at >= 119
        await send("继续说", GROUP)
        assert app.model.prompts[-1].context.count("周六排练") == 1
        assert caplog.text.count("恢复群上下文") == 1 and "周六排练" not in caplog.text
        admin.archive.clear(member)
        await send("还有吗", GROUP)
        assert "周六排练" not in app.model.prompts[-1].context
        assert "新发言" not in app.model.prompts[-1].context
        admin.archive.clear(GROUP, whole=True)
        assert not app.groups.rooms["123", "g1"]


@pytest.mark.parametrize("legacy", [False, True])
async def test_history_excludes_every_part_of_merged_question_even_with_no_usable_qq_id(
    tmp_path, legacy
):
    opts = HistoryOptions(record_all=not legacy, model_search_private=not legacy)
    management = (
        options(archive_private=True, history_tool_private=True) if legacy else Management()
    )
    async with server(tmp_path, management, history=opts) as (send, _, app, _, _):
        await send("之前的约定是周五。")
        app.config.chat.debounce_ms = 10
        app.submit(Message(ALICE, "unsupported?1", "查查约定", index="i1"))
        app.submit(Message(ALICE, "unsupported?2", "还记得吗", index="i2"))
        await app.drain()
        question = app.model.prompts[-1]
        assert "查查约定" in question.text and "还记得吗" in question.text
        for query in ("recent", "recent from=me", "约定 context=2", "around 1"):
            result = await question.tools.invoke("qq_history", json.dumps({"query": query}))
            assert "周五" in result and "查查" not in result and "还记得" not in result
        assert "没有找到" in await question.tools.invoke("qq_history", '{"query":"show 3"}')


async def test_model_search_is_scoped_read_only_and_revocable_without_management(tmp_path):
    opts = HistoryOptions(record_all=True, model_search_private=True, model_search_groups=["g1"])
    async with server(tmp_path, Management(), history=opts) as (send, _, app, _, admin):
        archive = admin.archive
        member = Peer("123", "private-user-id", "g1")
        elsewhere = Peer("123", "alice", "g2")
        for i, (peer, text) in enumerate(
            (
                (ALICE, "私聊的排练记录"),
                (BOB, "别人的私聊"),
                (elsewhere, "另一个群的排练记录"),
                (member, "周五排练记录 https://example.org/secret"),
                (GROUP, "我负责吉他"),
                (GROUP, "/a remember 笔记秘密"),
            ),
            1,
        ):
            assert archive.capture(
                Message(peer, f"m{i}", text, index=f"i{i}", ambient=peer == member)
            )
        assert not admin.opts.enabled and not admin.managed("g1")
        assert not admin.lookups(elsewhere) and not admin.lookups(Peer("456", "alice", "g1"))
        assert "未开启" in await send("/a history recent", GROUP)
        with pytest.raises(ValueError):
            archive.search(GROUP, "recent", admin=True)
        app.submit(Message(GROUP, "q", "追问排练记录", ref="i4"))
        await app.drain()
        box = app.model.prompts[-1].tools
        assert list(box.functions) == ["qq_history"]

        async def search(query):
            return await box.invoke("qq_history", json.dumps({"query": query}))

        assert archive.capture(Message(member, "after", "请求之后才发的消息"))
        for query in ("recent", "排练记录 context=1", "around 4", "show quoted", "show 4"):
            result = await search(query)
            assert "周五排练记录" in result
            assert all(
                s not in result
                for s in (
                    "私聊",
                    "另一个群",
                    "追问",
                    "请求之后",
                    "笔记秘密",
                    "private-user-id",
                    "https://",
                    "secret",
                )
            )
        assert "我负责吉他" in await search("recent from=me")
        assert "周五排练记录" not in await search("recent from=me")
        assert "参数无效" in await search("clear confirm")
        assert "参数无效" in await search("recent from=private-user-id")
        assert "没有找到" in await search("show 3")
        assert "没有找到" in await search("around 1")
        assert "没有找到" in await search("recent before=#3")
        assert "周五排练记录" in await search("recent")
        opts.model_search_groups.clear()
        assert "参数无效" in await search("recent")
        assert not admin.lookups(GROUP)
        await send("上一句是什么", ALICE)
        box = app.model.prompts[-1].tools
        result = await search("recent")
        assert "私聊的排练记录" in result
        assert all(s not in result for s in ("别人的", "周五", "上一句", "另一个群", "alice"))
        opts.model_search_private = False
        assert "参数无效" in await search("recent")
        assert not admin.lookups(ALICE)


async def test_all_history_collects_unaddressed_without_enabling_replies_or_shared_context(
    tmp_path,
):
    opts = HistoryOptions(record_all=True)
    async with server(tmp_path, Management(), history=opts) as (send, calls, app, gw, admin):
        app.config.chat.group_context = {"g1": 8}
        frame = ambient("普通消息不该触发", msg_idx="index1")
        gw._dispatch(frame)
        gw._dispatch(frame)
        gw._dispatch(ambient("/a new", "m2"))
        gw._dispatch(ambient("", "m3", attachments=[{"filename": "附件.bin"}]))
        app.config.access.ignored_users = ["ignored"]
        gw._dispatch(ambient("禁止收录", "m4", user="ignored"))
        app.config.access.allowed_groups = ["g2"]
        gw._dispatch(ambient("禁止收录", "m5"))
        app.config.access.allowed_groups = []
        gw._dispatch(ambient("机器人回显", "m6") | {"d": {**frame["d"], "author": {"bot": True}}})
        await app.drain()
        assert not calls and not app.model.prompts
        assert [row[2] for row in history(app)] == ["ambient", "command", "unsupported"]
        assert history(app)[0][1] == "普通消息不该触发"
        assert "未开启" in await send("/a history 普通", GROUP)
        await send("早上好", GROUP)
        assert "普通消息不该触发" not in app.model.prompts[-1].context
        assert not app.model.prompts[-1].tools
        assert not admin.opts.enabled


async def test_full_history_preserves_complete_text_and_replies_outside_limits(tmp_path):
    opts = HistoryOptions(record_all=True)
    management = options(archive_private=True, archive_limit=10, keep_days=1)
    async with server(tmp_path, management, history=opts) as (send, calls, app, gw, admin):
        msg = Message(
            ALICE,
            "first",
            "排练\n  " + "歌" * 1100 + "尾部关键词",
            quote="引用 https://hidden.example/temporary?token=sensitive",
            sent_at=1,
            index="idx1",
        )
        app.submit(msg)
        await app.drain()
        app.submit(replace(msg, id="another", text="重复", quote=""))
        await app.drain()
        for i in range(12):
            gw._dispatch(ambient("普通发言" + str(i), str(i)))
        await send("第二条")
        admin.archive.purge()
        rows = history(app)
        assert len(rows) == 14 + len(calls)
        assert len(calls) > 2
        assert all("重复" not in body for _, body, _ in rows)
        assert rows[0][1].startswith("排练\n  ") and "尾部关键词" in rows[0][1]
        assert all("hidden" not in text for _, text, _ in rows)
        assert rows[1][2] == "reply" and rows[1][0] == "bot"
        assert "尾部关键词" in await send("/a history 尾部关键词 from=alice")
        assert "尾部关键词" not in await send("/a history 尾部关键词", BOB)
        assert "长期" in await send("/a history status")
        assert "尾部关键词" in await send("/a history show 1 page=2")
        app.store.db.execute("DELETE FROM received")
        app.store.db.commit()
    async with server(tmp_path, Management(), history=opts) as (send, _, app, gw, admin):
        app.submit(msg)
        await app.drain()
        assert not app.model.prompts
        assert "尾部关键词" in await send("/a history 尾部关键词")
        assert "长期" in await send("/a history status")
        assert "已清除" in await send("/a clear confirm")
        assert not app.store.db.execute(
            "SELECT 1 FROM qq_history WHERE peer=?", (ALICE.key,)
        ).fetchone()
        assert len([r for r in history(app) if r[2] == "ambient"]) == 12


async def test_capture_before_rate_limit_command_privacy_and_failed_generation(tmp_path):
    async with server(tmp_path, Management(), history=HistoryOptions(record_all=True)) as (
        send,
        calls,
        app,
        gw,
        admin,
    ):
        await send("/a remember 私密笔记")
        await send("/a memory")
        assert "私密笔记" not in await send("/a history 私密笔记")
        await send("failure", BOB)
        app.config.chat.max_per_minute = 1
        await send("超出频率", BOB)
        await send("你好", Peer("123", "carol"))
        data = history(app)
        assert not any("私密笔记" in body for _, body, _ in data)
        assert sum(body == "超出频率" for _, body, _ in data) == 1
        assert sum(body == "服务不可用" for _, body, _ in data) == 1
        assert len([1 for _, _, kind in data if kind == "command"]) == 3
        assert ("bot", "答 你好", "reply") in data
        assert len(app.model.prompts) == 2


async def test_record_only_real_receipts_for_bubbles_stream_and_push(tmp_path, monkeypatch):
    async with server(tmp_path, Management(), history=HistoryOptions(record_all=True)) as (
        _,
        _,
        app,
        _,
        admin,
    ):
        api = app.channel
        api.config.stream_private = True
        source = Message(ALICE, "msg", "问题")
        receipts = iter(["one", None, "stream-id", "final-id", "push-id", ""])

        async def post(peer, data, **kwargs):
            value = next(receipts)
            if value is None:
                raise QQError("失败")
            return {"id": value}

        async def allow(user):
            return {"allow_proactive_msg": True}

        monkeypatch.setattr(api, "_post_message", post)
        monkeypatch.setattr(api, "user_info", allow)
        with pytest.raises(QQError):
            await api.send(source, ["第一个气泡", "失败的气泡"])
        stream = api.open_stream(source)
        await stream.write("流式")
        assert len(history(app)) == 1
        await stream.write("结束", final=True)
        await api.push(ALICE, "提醒")
        await api.send(source, ["缺失回执"])
        assert history(app) == [
            ("bot", "第一个气泡", "reply"),
            ("bot", "流式结束", "reply"),
            ("bot", "提醒", "push"),
        ]


async def test_disabling_collection_or_rotating_limited_archive_keeps_durable_data(tmp_path):
    async with server(tmp_path, options(), history=HistoryOptions(record_all=True)) as (
        _,
        _,
        app,
        gw,
        admin,
    ):
        gw._dispatch(ambient("长期记录"))
        app.store.db.execute("UPDATE qq_history SET stamp=1")
        app.store.db.commit()
    async with server(tmp_path, options(archive_groups=["g1"], archive_limit=10)) as (
        _,
        _,
        app,
        gw,
        admin,
    ):
        for n in range(20):
            admin.archive.record(Message(GROUP, f"mid{n}", "后续普通消息"))
        admin.archive.purge()
        assert history(app) == [("alice", "长期记录", "ambient")]
        assert app.store.db.execute("SELECT COUNT(*) FROM qq_history").fetchone() == (11,)
        assert "长期记录" not in admin.archive.search(GROUP, "长期记录", admin=True)


async def test_unreadable_attachment_metadata_without_retaining_unusable_urls(tmp_path):
    async with server(tmp_path, Management(), history=HistoryOptions(record_all=True)) as (
        _,
        _,
        app,
        gw,
        admin,
    ):
        jpg = {
            "filename": "合影.jpg",
            "content_type": "image/jpeg",
            "url": "https://gchat.qpic.cn/private",
        }
        other = {
            "filename": "谱面.bin",
            "content_type": "application/octet-stream",
            "url": "https://gchat.qpic.cn/ticket",
        }
        gw._dispatch(ambient("第一件", "u1", attachments=[other]))
        gw._dispatch(ambient("两件", "u2", attachments=[jpg, other]))
        gw._dispatch(
            ambient("资料 //multimedia.nt.qq.com/download?rkey=secret，后面还有内容", "u3")
        )
        first, both, linked = history(app)
        assert "谱面.bin" in first[1] and "谱面.bin" in both[1] and "合影.jpg" in both[1]
        assert "后面还有内容" in linked[1] and "rkey" not in linked[1]
        assert not admin.archive.media
        assert not app.model.prompts


async def test_expired_image_is_dropped_when_the_next_text_arrives(tmp_path):
    async with server(tmp_path, Management(), history=HistoryOptions(record_all=True)) as (
        _,
        _,
        app,
        gw,
        admin,
    ):
        archive = admin.archive
        archive.capture(Message(ALICE, "image", "一张图", images=("https://gchat.qpic.cn/file",)))
        n = next(iter(archive.media))
        archive.media[n] = (0, archive.media[n][1])
        archive.capture(Message(ALICE, "text", "后续文字"))
        assert not archive.media
        assert "一张图" in archive.search(ALICE, "一张图")
