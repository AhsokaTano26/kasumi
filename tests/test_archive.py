import re

from test_engine import ALICE, BOB, GROUP
from test_management import options, server

from kasumi.core.conversation import Attachment, Message, Peer


def number(reply):
    return re.search(r"#([0-9]+)", reply)[1]


async def test_private_opt_in_search_ft_and_literal_short_terms_are_isolated(tmp_path):
    async with server(tmp_path, options(archive_private=True)) as (send, calls, app, gw, admin):
        await send("演唱会排练 https://hidden.example/?token=test")
        await send("/a remember 非公开笔记")
        await send("场地情况")
        first = await send("/a history 演唱会")
        assert "演唱会排练" in first and "hidden" not in first
        assert "演唱会" in await send("/a history 排练 from=alice")
        ref = number(first)
        assert "场地" in await send("/a history around " + ref)
        assert "不能使用" in await send("/a history show " + ref, BOB)
        # A second eligible caller still cannot see another owner's records.
        app.config.access.owners.append(BOB.user)
        assert "演唱会" not in await send("/a history show " + ref, BOB)
        assert "非公开笔记" not in await send("/a history 笔记")
        assert "演唱会" not in await send("/a history 演唱会 before=2000-01-01")
        assert "日期" in await send("/a history after=2027-14-99")
        admin.archive.fts = False
        assert "演唱会" in await send("/a history 演唱会")
        await send("/a clear confirm")
        assert "演唱会" not in await send("/a history 演唱会")
        assert not [p for p in app.model.prompts if "history" in p.text]


async def test_group_archive_does_not_expand_member_or_owner_access_to_other_rooms(tmp_path):
    member = Peer("123", "bob", "g1")
    async with server(tmp_path, options(archive_groups=["g1"])) as (send, calls, app, gw, admin):
        await send("公开和弦", GROUP)
        assert "公开和弦" in await send("/a qq history g1 和弦")
        assert "公开和弦" not in await send("/a history 和弦", member)
        assert "公开和弦" not in await send("/a qq history g1 和弦", BOB)
        admin.opts.member_history_groups = ["g1"]
        assert "不能使用" in await send("/a history 和弦", member)
        assert "不能使用" in await send("/a history clear confirm", member)
        app.config.access.owners.append(member.user)
        assert "公开和弦" in await send("/a history 和弦", member)
        assert "公开和弦" not in await send("/a history 和弦", Peer("123", "alice", "g2"))
        await send("第二条公开记录", member)
        await send("/a history clear confirm", member)
        assert "第二条公开记录" not in await send("/a history 记录", GROUP)
        assert "公开和弦" in await send("/a history 和弦", GROUP)
        await send("/a qq history g1 clear confirm")
        assert "公开和弦" not in await send("/a history 和弦", member)


async def test_retention_and_files_reuse_only_a_recent_allowed_attachment(tmp_path):
    async with server(tmp_path, options(archive_private=True)) as (send, calls, app, gw, admin):
        app.config.qq.documents = "owner"
        received = []

        async def load(file):
            received.append(file.url)
            return "仅供本轮阅读"

        app.channel.load_attachment = load
        url = "https://gchat.qpic.cn/temp?credential"
        app.submit(
            Message(ALICE, "attach", "文档", files=(Attachment("txt", url),), names=("乐谱.txt",))
        )
        await app.drain()
        record = await send("/a history files 乐谱")
        assert "乐谱.txt" in record and "credential" not in record
        ref = number(record)
        app.config.access.owners.append(BOB.user)
        await send("/a read " + ref + " 概括", BOB)
        assert len(received) == 1
        await send("/a read " + ref + " 概括")
        assert len(received) == 2 and "仅供本轮阅读" in app.model.prompts[-1].context
        raw = str(app.store.db.execute("SELECT * FROM qq_history").fetchall())
        assert "credential" not in raw and "仅供本轮阅读" not in raw
        app.store.db.execute("UPDATE qq_history SET stamp=0")
        app.store.db.commit()
        admin.archive.purge()
        assert "乐谱" not in await send("/a history files")
        await send("/a read " + ref + " 概括")
        assert len(received) == 2


async def test_off_by_default_no_persistent_message_collection(tmp_path):
    async with server(tmp_path) as (send, calls, app, gw, admin):
        await send("不会归档", ALICE)
        await send("不会归档", GROUP)
        assert not app.store.db.execute("SELECT 1 FROM qq_history").fetchone()
        assert "未开启" in await send("/a history status")


async def test_room_limit_replayed_events_and_explicit_passive_collection(tmp_path):
    async with server(tmp_path, options(archive_groups=["g1"], archive_limit=10)) as (
        send,
        calls,
        app,
        gw,
        admin,
    ):
        message = Message(GROUP, "passive", "群内公开发言", ambient=True)
        app.submit(message)
        assert "公开发言" not in await send("/a qq history g1 公开发言")
        app.config.chat.group_context = {"g1": 8}
        app.submit(message)
        app.submit(message)
        assert (await send("/a qq history g1 公开发言")).count("群内公开发言") == 1
        for i in range(12):
            app.submit(Message(GROUP, "m" + str(i), f"最新发言 {i}", ambient=True))
        assert "10 条" in await send("/a qq history g1 status")
        assert "公开发言" not in await send("/a qq history g1 公开发言")
        assert not app.model.prompts
        if admin.archive.fts:
            assert app.store.db.execute("SELECT count(*) FROM qq_fts").fetchone() == (10,)
        await send("/a clear confirm", GROUP)
        assert "归档 0 条" in await send("/a qq history g1 status")


async def test_archive_stores_no_commands_and_quoted_search_cannot_expand_its_scope(tmp_path):
    async with server(tmp_path, options(archive_private=True)) as (send, calls, app, gw, admin):
        await send("乐队排练")
        await send("另外一位的长词", BOB)
        for query in ['" OR "另外一位', "***", '"quoted"', "AND OR NOT", "**?"]:
            reply = await send("/a history " + query)
            assert "另外一位" not in reply and "没有找到" in reply
        assert "超" not in await send("/a history 乐队")


async def test_ambient_archive_is_independent_of_model_context_and_requires_full_events(tmp_path):
    cfg = options(archive_groups=["g1"])
    async with server(tmp_path, cfg) as (send, calls, app, gateway, admin):
        frame = {
            "op": 0,
            "t": "GROUP_MESSAGE_CREATE",
            "d": {
                "author": {"member_openid": "bob"},
                "id": "raw1",
                "group_openid": "g1",
                "content": "普通发言",
            },
        }
        gateway._dispatch(frame)
        assert "归档 0 条" in await send("/a qq history g1 status")
        app.config.qq.full_groups = ["g1"]
        gateway._dispatch(frame)
        gateway._dispatch(frame)
        gateway._dispatch({**frame, "d": {**frame["d"], "id": "raw2", "content": "/a help"}})
        assert "1 条" in await send("/a qq history g1 status")
        assert "普通发言" in await send("/a qq history g1 普通")
        assert not app.groups.rooms and not app.model.prompts
        assert all("groups" not in url for _, url, _ in calls)


async def test_archive_orders_by_event_time_filters_dates_and_deduplicates_context(tmp_path):
    from datetime import UTC, datetime, timedelta

    cfg = options(archive_private=True, keep_days=2)
    base = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=3)
    async with server(tmp_path, cfg) as (send, calls, app, gateway, admin):
        for i in [1, 3, 2, 4, 5, 6]:
            admin.archive.record(
                Message(
                    ALICE,
                    "src" + str(i),
                    f"曲目第{i}首",
                    sender="阿香" if i <= 3 else "其他",
                    sent_at=int(base.timestamp()) + i,
                )
            )
        admin.archive.record(
            Message(ALICE, "old", "过期消息", sent_at=int(base.timestamp()) - 86400 * 3)
        )
        assert "6 条" in await send("/a history status")
        result = await send("/a history 曲目 name=香 order=asc limit=2")
        assert result.index("1首") < result.index("2首") and "3首" not in result
        assert "3首" in await send("/a history 曲目 name=香 order=asc limit=2 page=2")
        result = await send("/a history 曲目 order=asc context=1 limit=2")
        assert (
            result.index("1首") < result.index("2首") < result.index("3首")
            and result.count("曲目") == 3
        )
        assert "4首" not in result
        since, until = (base + timedelta(seconds=i) for i in [2, 4])
        result = await send(f"/a history 曲目 after={since.isoformat()} before={until.isoformat()}")
        assert result.index("3首") < result.index("2首") and result.count("曲目") == 2
        ref = number(await send("/a history 第3首"))
        around = await send(f"/a history around {ref} context=1")
        assert around.index("2首") < around.index("3首") < around.index("4首")
        for arg in ["limit=99999", "order=bad", "context=6", "page=-1"]:
            assert "曲目" not in await send("/a history 曲目 " + arg)
        app.store.db.execute("UPDATE qq_history SET stamp=0")
        assert "曲目" not in await send("/a history 曲目")
        assert "归档 0 条" in await send("/a history status")


async def test_archive_regular_expression_is_bounded_and_isolated(tmp_path):
    async with server(tmp_path, options(archive_private=True)) as (
        send,
        calls,
        app,
        gateway,
        admin,
    ):
        for i in range(4):
            admin.archive.record(Message(ALICE, str(i), f"第{i}首"))
        admin.archive.record(Message(BOB, "bob", "第3首机密"))
        result = await send("/a history regex 第[13]首 order=asc")
        assert (
            result.index("1首") < result.index("3首")
            and "机密" not in result
            and "2首" not in result
        )
        assert "正则" in await send("/a history regex (")
        assert "正则" in await send("/a history regex ")
        assert "正则" in await send("/a history regex " + "字" * 101)
        assert "正则" in await send("/a history regex (?:x){400000}")
        admin.archive.record(Message(ALICE, "late", "旧" * 750 + "乐谱排版"))
        assert "乐谱排版" in await send("/a history 乐谱排版")
        assert "乐谱排版" in await send("/a history regex 乐.排版 context=1")


async def test_history_tools_are_read_only_confined_and_revocable(tmp_path):
    import json

    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        options(history_tool_groups=["g1"])
    with pytest.raises(ValidationError):
        options(history_tool_private=True)
    cfg = options(archive_private=True, archive_groups=["g1"], member_history_groups=["g1"])
    async with server(tmp_path, cfg) as (send, calls, app, gateway, admin):
        await send("私聊记录")
        await send("他人记录", BOB)
        await send("排练记录", GROUP)
        assert all(not prompt.tools for prompt in app.model.prompts)
        cfg.history_tool_groups = ["g1"]
        await send("之前说了什么", GROUP)
        box = app.model.prompts[-1].tools
        assert [item["name"] for item in box.definitions()] == ["qq_history"]
        data = await box.invoke("qq_history", json.dumps({"query": "记录"}))
        assert "排练记录" in data and "私聊记录" not in data and "他人记录" not in data
        assert "参数无效" in await box.invoke("qq_history", json.dumps({"query": "clear confirm"}))
        assert "排练记录" in await send("/a history 记录", GROUP)
        cfg.member_history_groups.clear()
        assert "排练记录" not in await box.invoke("qq_history", json.dumps({"query": "记录"}))
        cfg.history_tool_private = True
        await send("上一次说了什么")
        box = app.model.prompts[-1].tools
        data = await box.invoke("qq_history", json.dumps({"query": "记录"}))
        assert "私聊记录" in data and "他人记录" not in data and "排练记录" not in data
        cfg.history_tool_private = False
        assert "私聊记录" not in await box.invoke("qq_history", json.dumps({"query": "记录"}))


async def test_message_id_index_and_visible_quotes_resolve_only_in_this_chat(tmp_path):
    cfg = options(archive_private=True)
    async with server(tmp_path, cfg) as (send, calls, app, gateway, admin):
        archive = admin.archive
        archive.record(Message(ALICE, "mid/A==", "原来如此", index="index+1="))
        archive.record(Message(BOB, "mid/B==", "绝不外传", index="index+1="))
        archive.record(Message(ALICE, "follow", "看这里", ref="index+1=", index="next"))
        for key in ["id=mid/A==", "idx=index+1="]:
            assert "原来如此" in await send("/a history show " + key)
        app.config.access.owners.append(BOB.user)
        assert "原来如此" not in await send("/a history show id=mid/A==", BOB)
        assert "绝不外传" in await send("/a history show idx=index+1=", BOB)
        assert "绝不外传" not in await send("/a history show idx=index+1=")
        assert "原来如此" in await send("/a history show id=follow")
        app.submit(Message(ALICE, "check", "/a history show", ref="next"))
        await app.drain()
        assert "看这里" in calls[-1][2]["content"] and "绝不外传" not in calls[-1][2]["content"]
        assert not app.model.prompts
        await send("/a history clear confirm")
        assert "原来如此" not in await send("/a history show idx=index+1=")
        assert app.store.db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert app.store.db.execute("SELECT count(*) FROM qq_history_refs").fetchone() == (1,)


async def test_outgoing_messages_use_the_actual_reply_id_and_index(tmp_path):
    async with server(tmp_path, options(archive_private=True)) as (
        send,
        calls,
        app,
        gateway,
        admin,
    ):
        original = app.channel._request

        async def request(*args, **kwargs):
            data = await original(*args, **kwargs)
            data["ext_info"] = {"ref_idx": "sent" + data["id"]}
            return data

        app.channel._request = request
        app.submit(Message(ALICE, "incoming", "开场", index="ask"))
        await app.drain()
        for key in ["id=out1", "idx=sentout1"]:
            assert "答 开场" in await send("/a history show " + key)
        assert "答 开场" not in await send("/a history show id=incoming")
        assert "答 开场" not in await send("/a history show idx=ask")
        app.config.access.owners.append(BOB.user)
        assert "答 开场" not in await send("/a history show id=out1", BOB)


async def test_forwarded_files_use_scoped_filename_search_and_selection_without_persisting_links(
    tmp_path,
):
    from kasumi.channels.qq import decode

    cfg = options(archive_groups=["g1"], member_history_groups=["g1"])
    async with server(tmp_path, cfg) as (send, calls, app, gateway, admin):
        urls = ["https://gchat.qpic.cn/a?private", "https://gchat.qpic.cn/b?secret"]

        def part(i):
            return {
                "filename": ["开场.txt", "返场.txt"][i],
                "url": urls[i],
                "content_type": "file",
                "size": 123,
            }

        frame = {
            "op": 0,
            "t": "GROUP_AT_MESSAGE_CREATE",
            "d": {
                "id": "live",
                "author": {"member_openid": "bob"},
                "group_openid": "g1",
                "message_scene": {"ext": ["msg_idx=file-index", "auth_token=never"]},
                "message_type": 102,
                "content": "合并记录",
                "msg_elements": [
                    {
                        "message_type": 0,
                        "content": "特邀嘉宾 https://x/?secret",
                        "attachments": [part(0), part(1)],
                    }
                ],
            },
        }
        msg = decode("123", frame)
        assert not msg.files
        admin.archive.record(msg)
        files = await send("/a history files 返场", GROUP)
        assert "返场.txt" in files and "123" in files
        assert "没有找到" in await send("/a history files 特邀嘉宾", GROUP)
        ref = number(files)
        assert "特邀嘉宾" in await send("/a history show " + ref, GROUP)
        assert "特邀嘉宾" in await send("/a history 特邀嘉宾", GROUP)
        assert "secret" not in str(app.store.db.execute("SELECT * FROM qq_history").fetchall())
        raw = str(app.store.db.execute("SELECT * FROM qq_history_refs").fetchall())
        assert not any(
            v in raw for v in ["https:", "secret", "private", "auth_token", "file-index"]
        )
        loaded = []

        async def load(asset):
            loaded.append(asset.url)
            return "资料片段"

        app.channel.load_attachment = load
        app.config.qq.documents = "owner"
        await send("/a read " + ref + " file=2 问题", GROUP)
        assert not loaded
        app.config.qq.documents = "all"
        await send("/a read id=live file=99 问题", GROUP)
        assert not loaded
        app.submit(Message(GROUP, "read-file", "/a read quoted file=2 问题", ref="file-index"))
        await app.drain()
        assert loaded == [urls[1]] and "资料片段" in app.model.prompts[-1].context
        await send("/a read idx=file-index file=1 问题", GROUP)
        assert loaded == [urls[1], urls[0]]
        app.config.access.owners.append(BOB.user)
        await send("/a read idx=file-index file=1 问题", BOB)
        assert len(loaded) == 2
        admin.archive.clear(GROUP, whole=True)
        await send("/a read " + ref + " file=2 重新问", GROUP)
        assert len(loaded) == 2


async def test_read_exact_filename_rejects_duplicates_and_revalidates_after_queue(tmp_path):
    from dataclasses import replace

    import pytest

    from kasumi.management.archive import Archive

    async with server(tmp_path, options(archive_private=True)) as (send, calls, app, gw, admin):
        app.config.qq.documents = "owner"
        archive = admin.archive
        loaded = []

        async def load(asset):
            loaded.append(asset.url)
            return "文件节选"

        app.channel.load_attachment = load
        msg = Message(
            ALICE, "src", "", files=(Attachment("txt", "link-A"),), names=("排练日程.txt",)
        )
        archive.record(msg)
        archive.record(replace(msg, peer=BOB))
        await send("/a read name=排练日程.txt 安排")
        assert loaded == ["link-A"]
        archive.record(replace(msg, id="src2", files=(Attachment("txt", "link-B"),)))
        assert "同名" in await send("/a read name=排练日程.txt 安排")
        assert "同名" not in await send("/a read name=排练日程 安排")
        assert loaded == ["link-A"]
        restarted = Archive(admin.opts, app.store.db, "123")
        assert "排练日程" in restarted.search(ALICE, "show id=src")
        with pytest.raises(ValueError, match="过期"):
            restarted.reopen(msg, "id=src")
        app.model.started.clear()
        app.submit(Message(ALICE, "block", "slow"))
        await app.model.started.wait()
        app.submit(Message(ALICE, "waiting", "/a read id=src2 概括"))
        archive.clear(ALICE)
        app.model.release.set()
        await app.drain()
        assert loaded == ["link-A"]
        assert "过期" in next(
            body["content"] for _, _, body in calls if body["msg_id"] == "waiting"
        )


async def test_existing_archives_keep_legacy_number_and_file_search(tmp_path):
    async with server(tmp_path, options(archive_private=True)) as (send, calls, app, gw, admin):
        import time

        with app.store.db:
            app.store.db.execute(
                "INSERT INTO qq_history(bot,room,peer,sender,label,body,media,stamp) VALUES(?,?,?,?,?,?,?,?)",
                (
                    "123",
                    "u:alice",
                    ALICE.key,
                    "alice",
                    "乐手",
                    "旧记录 [附件 旧歌谱.pdf]",
                    1,
                    int(time.time()),
                ),
            )
        assert "旧歌谱" in await send("/a history files 歌谱")
        assert "旧记录" in await send("/a history show 1")
        assert "没有找到" in await send("/a history show idx=unknown")


async def test_message_boundaries_use_time_and_sequence_and_never_cross_rooms(tmp_path):
    import time

    async with server(tmp_path, options(archive_private=True)) as (send, calls, app, gw, admin):
        stamp = int(time.time()) - 90
        for i, when in enumerate([1, 2, 1, 1, 4]):
            admin.archive.record(Message(ALICE, f"m{i}", f"场次{i}", sent_at=stamp + when))
        app.config.access.owners.append(BOB.user)
        admin.archive.record(Message(BOB, "someone", "另一份", sent_at=stamp + 1))
        middle = number(await send("/a history 场次2"))
        other = number(await send("/a history 另一份", BOB))
        later = number(await send("/a history 场次1"))
        prev = await send("/a history recent before=#" + middle)
        assert prev.count("场次") == 1 and "场次0" in prev
        following = await send("/a history order=asc after=#" + middle)
        assert following.index("场次3") < following.index("场次1") < following.index("场次4")
        assert "场次2" not in following
        between = await send(f"/a history after=#{middle} before=#{later}")
        assert "场次3" in between and between.count("场次") == 1
        for key in ["before", "after"]:
            assert "没有找到" in await send(f"/a history {key}=#{other}")
        assert "场次" not in await send(f"/a history after=#{middle}", BOB)
