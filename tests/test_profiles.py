import asyncio

import httpx
import pytest
from pydantic import ValidationError
from test_engine import ALICE, GROUP
from test_management import options, server

from kasumi.channels.qq import decode
from kasumi.core.conversation import Message, Peer


def group_frame():
    return {
        "op": 0,
        "t": "GROUP_AT_MESSAGE_CREATE",
        "d": {
            "id": "m1",
            "group_openid": "g1",
            "content": "你好",
            "author": {
                "member_openid": "alice",
                "username": "昵称",
                "member_nickname": "群名片",
                "member_role": "admin",
                "union_openid": "private-id",
            },
            "message_scene": {"source": "default", "ext": ["auth_token=dont-send"]},
        },
    }


async def test_identity_keeps_card_and_name_separate_excludes_linkage_ids_and_secrets(tmp_path):
    async with server(tmp_path) as (_, calls, app, gateway, _):
        gateway._dispatch(group_frame())
        await app.drain()
        request = app.model.prompts[-1]
        assert "群名片" in request.context and "昵称" in request.context
        assert "管理员" in request.context and "群聊" in request.context
        assert "private-id" not in str(request) and "dont-send" not in str(request)
        assert not any(method == "GET" for method, *_ in calls)
        assert request.text == "你好"
    frame = group_frame()
    frame["d"]["message_scene"]["source"] = "https://bad.invalid?auth_token=dont-send"
    assert "dont-send" not in repr(decode("123", frame))


async def test_profile_cache_is_scoped_by_group_and_private_contact_and_falls_back(
    tmp_path, monkeypatch
):
    requests = []

    async def endpoint(req):
        path = req.url.path
        requests.append(path)
        if len(requests) > 4:
            return httpx.Response(403)
        await asyncio.sleep(0)
        if "/users/" in path:
            return httpx.Response(200, json={"username": "私聊昵称", "union_openid": "no"})
        if "/members/" in path:
            return httpx.Response(
                200, json={"member_openid": "alice", "username": "群昵称", "member_role": "owner"}
            )
        return httpx.Response(200, json={"group_name": "合唱团"})

    cfg = options(profile_groups=["g1"], profile_private=True)
    async with server(tmp_path, cfg, endpoint) as (_, _, app, _, admin):
        profiles = admin.profiles
        tick = [1]
        monkeypatch.setattr(profiles, "now", lambda: tick[0])
        msg = Message(GROUP, "id", "你好")
        first, second = await asyncio.gather(profiles.describe(msg), profiles.describe(msg))
        assert first == second and "群昵称" in first and "合唱团" in first and "群主" in first
        assert len(requests) == 2
        assert "私聊昵称" in await profiles.describe(Message(ALICE, "priv", "你好"))
        assert "私聊昵称" not in first
        assert "合唱团" not in await profiles.describe(
            Message(Peer("123", "alice", "g2"), "b", "hey")
        )
        assert len(requests) == 3
        assert await profiles.describe(msg) == first
        requests.append("force_error")
        tick[0] += 86401
        assert await profiles.describe(msg) == first
        assert len(requests) == 6
        assert await profiles.describe(msg) == first and len(requests) == 6
        admin.clear(GROUP)
        assert "群昵称" not in await profiles.describe(msg)
        assert "私聊昵称" in await profiles.describe(Message(ALICE, "second", "你好"))


async def test_lookup_not_used_for_ambient_messages_or_disallowed_groups(tmp_path):
    cfg = options(profile_groups=["g1"])
    async with server(tmp_path, cfg) as (_, calls, app, gateway, admin):
        app.config.chat.group_context = {"g1": 3}
        app.submit(Message(GROUP, "a", "早", ambient=True))
        await app.drain()
        assert not calls
        frame = group_frame()
        frame["d"]["group_openid"] = "elsewhere"
        gateway._dispatch(frame)
        await app.drain()
        assert not any(method == "GET" for method, *_ in calls)
    with pytest.raises(ValidationError):
        options(profile_groups=["not-managed"])


async def test_member_name_in_event_avoids_member_query_and_failed_room_lookup_is_throttled(
    tmp_path,
):
    async def deny(req):
        assert req.url.path == "/v2/groups/g1/info"
        return httpx.Response(403)

    async with server(tmp_path, options(profile_groups=["g1"]), deny) as (
        _,
        calls,
        app,
        gateway,
        admin,
    ):
        for mid in ("one", "two"):
            frame = group_frame()
            frame["d"]["id"] = mid
            gateway._dispatch(frame)
            await app.drain()
        assert sum(method == "GET" for method, *_ in calls) == 1
        assert "群名片" in app.model.prompts[-1].context
        assert "昵称" in app.model.prompts[-1].context
        assert not app.model.prompts[-1].web_search
        admin.event({"t": "GROUP_DEL_ROBOT", "d": {"timestamp": 77, "group_openid": "g1"}})
        assert not admin.profiles.cache
