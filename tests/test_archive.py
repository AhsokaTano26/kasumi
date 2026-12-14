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
