import asyncio

import httpx
import pytest
from pydantic import ValidationError
from test_engine import BOB, GROUP
from test_management import options, server

from kasumi.core.conversation import Message, Peer


async def test_searches_directory_names_and_ids_after_restart_and_respects_scope(tmp_path):
    async def endpoint(req):
        if "/groups/" in req.url.path:
            return httpx.Response(
                200,
                json={
                    "group_name": "轻音社",
                    "group_member_num": 42,
                    "group_tags": ["音乐", "校园"],
                    "group_class_text": "社团",
                    "union_group_openid": "private",
                },
            )
        return httpx.Response(
            200, json={"username": "Guitar夏", "allow_proactive_msg": True, "avatar": "private"}
        )

    async with server(tmp_path, endpoint=endpoint) as (send, calls, app, gateway, admin):
        await send("打招呼", BOB)
        await send("打招呼", GROUP)
        assert "Guitar夏" in await send("/a qq user bob")
        info = await send("/a qq group g1")
        assert "校园" in info and "社团" in info and "private" not in info
    async with server(tmp_path) as (send, calls, app, gateway, admin):
        assert "Guitar夏" in await send("/a qq contacts guitar")
        assert "Guitar夏" in await send("/a qq contacts bob")
        assert "轻音社" in await send("/a qq groups 轻音")
        assert "42" in await send("/a qq groups g1")
        assert "Guitar夏" not in await send("/a qq groups guitar")
        assert "不能使用" in await send("/a clear confirm", BOB)
        assert "Guitar夏" in await send("/a qq contacts")
        app.config.access.owners.append(BOB.user)
        assert "已清除" in await send("/a clear confirm", BOB)
        assert "Guitar夏" not in await send("/a qq contacts")
        app.config.management.groups.clear()
        assert "轻音社" not in await send("/a qq groups")
        assert not any(m == "GET" for m, *_ in calls)


async def test_member_search_crosses_pages_and_owner_is_bound_to_current_group(tmp_path):
    queries = []

    async def endpoint(req):
        assert req.url.path == "/v2/groups/g1/members"
        cursor = req.url.params["cursor"]
        queries.append(cursor)
        await asyncio.sleep(0)
        if not cursor:
            members = [{"username": "用户" + str(i), "member_openid": f"U{i}"} for i in range(30)]
            return httpx.Response(200, json={"members": members, "next_cursor": "continued"})
        return httpx.Response(
            200,
            json={
                "members": [
                    {
                        "username": "鼓手",
                        "member_openid": "GUESTLAST",
                        "member_role": "admin",
                        "union_openid": "private",
                    },
                    {"username": "键盘手", "member_openid": "alice", "member_role": "member"},
                ],
                "next_cursor": "",
            },
        )

    cfg = options(member_query_groups=["g1"])
    async with server(tmp_path, cfg, endpoint) as (send, calls, app, gateway, admin):
        app.submit(Message(GROUP, "first", "你好", sender="小香", username="键盘手"))
        await app.drain()
        response = await send("/a qq members g1 鼓手")
        assert "GUESTLAST" in response and "admin" in response and "private" not in response
        assert queries == ["", "continued"]
        assert "用户12" in await send("/a qq members g1 1 3")
        assert "键盘手" in await send("/a qq members g1 小香")
        assert "鼓手" in await send("/a qq members g1 q=GUESTLAST")
        public = await send("/a members 鼓手", GROUP)
        assert "鼓手" in public and "GUESTLAST" not in public and "private" not in public
        for peer in (Peer("123", "s", "g1"), BOB):
            assert "不能使用" in await send("/a members 鼓手", peer)
        assert "未开启" in await send("/a members 鼓手", Peer("123", "alice", "other"))
        assert "主人" in await send("/a qq members g1", GROUP)
        assert "鼓手" not in await send("/a members g2", GROUP)
        assert queries == ["", "continued"]
        assert len(app.model.prompts) == 1


async def test_members_are_opt_in_and_cursor_loops_do_not_hang_or_expose_cursor(tmp_path):
    with pytest.raises(ValidationError):
        options(member_query_groups=["other"])

    async def endpoint(req):
        return httpx.Response(200, json={"members": [], "next_cursor": "opaque-token"})

    async with server(tmp_path, endpoint=endpoint) as (send, calls, app, gateway, admin):
        assert "未开启" in await send("/a members", GROUP)
        assert not any(m == "GET" for m, *_ in calls)
        result = await send("/a qq members g1 需要翻页")
        assert "opaque-token" not in result and "未确认" in result
        assert sum(m == "GET" for m, *_ in calls) == 2


async def test_member_search_boundaries_and_explicit_continuation(tmp_path):
    async def endpoint(req):
        i = int(req.url.params.get("cursor") or "1")
        return httpx.Response(
            200,
            json={
                "next_cursor": str(i + 1) if i < 6 else "",
                "members": [{"username": "阿夏" if i == 6 else "其他", "member_openid": str(i)}],
            },
        )

    async with server(tmp_path, endpoint=endpoint) as (send, calls, app, gateway, admin):
        first = await send("/a qq members g1 阿夏")
        assert "继续" in first and sum(m == "GET" for m, *_ in calls) == 5
        assert "阿夏" in await send("/a qq members g1 阿夏")
        assert "无效" in await send("/a qq members g1 1 7")


async def test_model_member_search_requires_separate_opt_in_and_no_arbitrary_group_or_user_id(
    tmp_path,
):
    import json

    async def endpoint(req):
        assert req.url.path == "/v2/groups/g1/members"
        return httpx.Response(
            200,
            json={
                "members": [
                    {"username": "阿香", "member_openid": "internal", "member_role": "member"}
                ]
            },
        )

    with pytest.raises(ValidationError):
        options(member_tool_groups=["g1"])
    cfg = options(member_query_groups=["g1"])
    async with server(tmp_path, cfg, endpoint) as (send, calls, app, _, admin):
        await send("成员1", GROUP)
        assert not app.model.prompts[-1].tools
        cfg.member_tool_groups = ["g1"]
        await send("成员2", GROUP)
        box = app.model.prompts[-1].tools
        assert [item["name"] for item in box.definitions()] == ["qq_members"]
        assert "参数无效" in await box.invoke(
            "qq_members", json.dumps({"group": "g2", "query": "阿香"})
        )
        assert not any(m == "GET" for m, *_ in calls)
        data = await box.invoke("qq_members", json.dumps({"query": "阿香"}))
        assert "阿香" in data and "internal" not in data
        await send("成员3", Peer("123", "other", "g2"))
        assert not app.model.prompts[-1].tools
        await send("成员4")
        assert not app.model.prompts[-1].tools
        cfg.member_tool_groups.clear()
        assert "阿香" not in await box.invoke("qq_members", json.dumps({"query": "阿香"}))


@pytest.mark.parametrize(
    "revoked", ["member_query_groups", "member_tool_groups", "groups", "requester", "wrong_room"]
)
async def test_members_recheck_scope_after_network_io(tmp_path, revoked):
    opts = options(member_query_groups=["g1"], member_tool_groups=["g1"])

    async def endpoint(req):
        if revoked == "requester":
            app.config.access.ignored_users = [GROUP.user]
        elif revoked != "wrong_room":
            getattr(opts, revoked).clear()
        return httpx.Response(
            200,
            json={
                "group_openid": "elsewhere" if revoked == "wrong_room" else "g1",
                "members": [{"member_openid": "bob", "username": "队长"}],
                "next_cursor": "more",
            },
        )

    async with server(tmp_path, opts, endpoint) as (send, calls, app, gw, admin):
        await send("查询", GROUP)
        box = app.model.prompts[-1].tools
        result = await box.invoke("qq_members", '{"query":"队长"}')
        assert "队长" not in result
        assert sum(m == "GET" for m, *_ in calls) == 1
        assert "g1" not in admin.directory.cache


@pytest.mark.parametrize("revoke_owner", [False, True])
async def test_public_member_query_does_not_publish_after_revocation(tmp_path, revoke_owner):
    opts = options(member_query_groups=["g1"])

    async def endpoint(req):
        if revoke_owner:
            app.config.access.owners.clear()
        else:
            opts.member_query_groups.clear()
        return httpx.Response(200, json={"members": [{"member_openid": "bob", "username": "队长"}]})

    async with server(tmp_path, opts, endpoint) as (send, calls, app, gw, admin):
        assert "队长" not in await send("/a members", GROUP)
        assert any(method == "GET" for method, *_ in calls)
