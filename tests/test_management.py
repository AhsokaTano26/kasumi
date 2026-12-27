import asyncio
import json
import uuid
from contextlib import asynccontextmanager

import httpx
from test_engine import ALICE, BOB, GROUP, ControlledModel

from kasumi.channels.gateway import GROUP_AND_C2C_EVENT, Gateway
from kasumi.channels.qq import QQClient
from kasumi.config import QQ, Access, Chat, HistoryOptions, Management, Settings
from kasumi.core.conversation import Message, Peer
from kasumi.core.engine import Engine
from kasumi.core.sessions import Store
from kasumi.management import Console


def options(**kwargs):
    return Management(enabled=True, groups=["g1"], **kwargs)


@asynccontextmanager
async def server(tmp_path, management=None, endpoint=None, *, history=None):
    cfg = Settings(
        home=tmp_path,
        qq=QQ(app_id="123", secret="example"),
        chat=Chat(debounce_ms=0),
        access=Access(owners=["alice"]),
        management=management or options(),
        history=history or HistoryOptions(),
    )
    store = Store(cfg.database, 16, 8000)
    calls = []

    async def http(req):
        if req.url.path.endswith("/getAppAccessToken"):
            return httpx.Response(200, json={"access_token": "stub", "expires_in": 3600})
        calls.append((req.method, req.url.path, json.loads(req.content) if req.content else None))
        if req.method == "POST" and req.url.path.endswith("/messages"):
            return httpx.Response(200, json={"id": f"out{len(calls)}"})
        if endpoint:
            return await endpoint(req)
        return httpx.Response(200, json={})

    async with QQClient(cfg.qq, transport=httpx.MockTransport(http)) as api:
        model = ControlledModel()
        console = Console(cfg, store, api)
        app = Engine(cfg, store, model, api, console)
        gateway = Gateway(
            api,
            app.submit,
            on_event=console.event,
            members=console.members,
            record_all=cfg.history.record_all,
        )

        async def send(text, peer=ALICE):
            msg = Message(peer, uuid.uuid4().hex, text)
            app.submit(msg)
            await app.drain()
            return "\n".join(
                data.get("markdown", data)["content"]
                for _, _, data in calls
                if data and data.get("msg_id") == msg.id
            )

        try:
            async with asyncio.timeout(8):
                yield send, calls, app, gateway, console
        finally:
            await app.close()
            store.close()


def event(kind, stamp=1, **kwargs):
    return {
        "op": 0,
        "s": stamp,
        "t": kind,
        "id": f"{kind}-{stamp}",
        "d": {"timestamp": stamp, **kwargs},
    }


async def test_ordinary_bot_subscribes_no_extra_intents_and_commands_are_private(tmp_path):
    async with server(tmp_path, Management()) as (send, calls, app, gateway, admin):
        assert gateway._login("x")["d"]["intents"] == GROUP_AND_C2C_EVENT
        gateway._dispatch(event("FRIEND_ADD", openid="bob"))
        assert "未开启" in await send("/a qq groups")
        assert not app.model.prompts and len(calls) == 1
    async with server(tmp_path) as (send, calls, app, gateway, admin):
        assert "不能使用" in await send("/a qq group g1", BOB)
        assert "主人" in await send("/a qq group g1", GROUP)
        assert "权限" in await send("/a qq group g2")
        assert "权限" in await send("/a qq member g1 ../bad")
        assert not any(method == "GET" for method, _, _ in calls)


async def test_event_registry_dedup_out_of_order_push_rejection_and_explicit_recall(tmp_path):
    async def http(req):
        if req.method == "DELETE":
            return httpx.Response(200)
        return httpx.Response(200, json={"allow_proactive_msg": True, "username": "小夏"})

    opts = options(send_users=["bob"], send_groups=["g1"])
    async with server(tmp_path, opts, http) as (send, calls, app, gateway, admin):
        for _ in range(2):
            gateway._dispatch(event("FRIEND_ADD", openid="bob"))
            gateway._dispatch(
                event("GROUP_ADD_ROBOT", group_openid="g1", op_member_openid="inviter")
            )
        gateway._dispatch(event("GROUP_ADD_ROBOT", 2, group_openid="g2"))
        assert "bob" in await send("/a qq contacts")
        groups = await send("/a qq groups")
        assert "g1" in groups and "g2" not in groups
        events = await send("/a qq events")
        assert events.count("inviter") == 1
        assert "小夏" in await send("/a qq user bob")
        gateway._dispatch(event("C2C_MSG_REJECT", 4, openid="bob"))
        gateway._dispatch(event("C2C_MSG_RECEIVE", 3, openid="bob"))
        assert "拒绝" in await send("/a qq send user bob 不发送")
        assert "权限" in await send("/a qq send user tom 未授权")
        assert "权限" in await send("/a qq send group g2 未授权")
        assert "权限" in await send("/a qq recall unknown")
        assert not any(payload and not payload.get("msg_id") for _, _, payload in calls)
        gateway._dispatch(event("C2C_MSG_RECEIVE", 5, openid="bob"))
        result = await send("/a qq send user bob 早上好")
        delivery = next(
            (
                i
                for i, (_, _, data) in enumerate(calls, 1)
                if data == {"msg_type": 0, "content": "早上好"}
            )
        )
        assert f"out{delivery}" in result
        assert "已撤回" in await send(f"/a qq recall out{delivery}")
        assert "权限" in await send(f"/a qq recall out{delivery}")
        assert [p for m, p, _ in calls if m == "DELETE"] == [
            f"/v2/users/bob/messages/out{delivery}"
        ]


async def test_paginated_directory_and_role_lookup_do_not_forward_arbitrary_fields(tmp_path):
    async def http(req):
        p = req.url.path
        if p.endswith("/members"):
            body = {
                "members": [{"member_openid": "m1", "username": "昵称1"}],
                "next_cursor": "next",
            }
            if req.url.params.get("cursor") == "next":
                body = {
                    "members": [{"member_openid": "m2", "username": "昵称2"}],
                    "next_cursor": "",
                }
        elif p.endswith("/members/m1"):
            body = {
                "member_openid": "m1",
                "username": "昵称1",
                "member_role": "admin",
                "union_openid": "hidden",
            }
        elif p.endswith("/bot_state"):
            body = {"member_role": "admin", "recv_msg_setting": "only_mention"}
        else:
            body = {"group_openid": "g1", "group_name": "排练室", "group_member_num": 5}
        return httpx.Response(200, json=body)

    async with server(tmp_path, endpoint=http) as (send, calls, app, gateway, admin):
        assert "排练室" in await send("/a qq group g1")
        assert "only_mention" in await send("/a qq bot g1")
        assert "昵称2" in await send("/a qq members g1 2")
        info = await send("/a qq member g1 m1")
        assert "admin" in info and "hidden" not in info
        assert all(path.startswith("/v2/") for _, path, _ in calls)


async def test_first_contact_opt_in_and_ticket_rate_limits(tmp_path):
    opts = options(owner_alerts=["alice"], first_contact=True, requests=True)

    async def http(req):
        return httpx.Response(200, json={"allow_proactive_msg": True})

    async with server(tmp_path, opts, http) as (send, calls, app, gateway, admin):
        await send("不能转发的私聊", BOB)
        await send("第二次", BOB)
        await admin.drain()
        notifications = [
            d for _, p, d in calls if p.endswith("/alice/messages") and not d.get("msg_id")
        ]
        assert (
            len(notifications) == 1
            and "bob" in str(notifications)
            and "私聊" not in str(notifications[0]["content"]).replace("首次私聊", "")
        )
        assert "不能使用" in await send("/a request 检查琴弦", BOB)
        assert "不能使用" in await send("/a qq requests", BOB)
        assert "检查琴弦" not in await send("/a qq requests")
        assert "已登记" in await send("/a request 检查琴弦")
        assert "重复" in await send("/a request 检查琴弦")
        assert "已登记" in await send("/a request 另一条")
        assert "已登记" in await send("/a request 第三条")
        assert "上限" in await send("/a request 第四条")
        tickets = await send("/a qq requests")
        assert tickets.count("检查琴弦") == 1 and "第四条" not in tickets
        assert not [v for v in app.model.prompts if "检查琴弦" in v.text]


async def test_skip_only_first_configured_text_after_recent_friend_add(tmp_path):
    import time

    opts = options(auto_greetings=["自动问候", "/a id"], first_contact=True, archive_private=True)
    async with server(tmp_path, opts) as (send, calls, app, gateway, admin):
        now = int(time.time())
        frame = event("FRIEND_ADD", now, openid="bob", scene_param="private")
        gateway._dispatch(frame)
        assert not await send("自动问候", BOB)
        assert not app.model.prompts and not calls
        assert "首次私聊" not in admin.records.recent("events", 1)
        gateway._dispatch(frame)
        assert await send("自动问候", BOB) == "答 自动问候"
        assert "首次私聊" in admin.records.recent("events", 1)
        gateway._dispatch(event("FRIEND_ADD", now + 1, openid="bob"))
        assert "不能使用" in await send("/a id", BOB)
        assert await send("自动问候", BOB)
        gateway._dispatch(event("FRIEND_ADD", now, openid="alice"))
        assert await send("自动问候", ALICE)
        assert "private" not in str(calls)


async def test_greeting_expiry_and_partial_matches_do_not_discard_real_questions(tmp_path):
    import time

    async with server(tmp_path, options(auto_greetings=["你好"])) as (
        send,
        calls,
        app,
        gateway,
        admin,
    ):
        now = int(time.time())
        gateway._dispatch(event("FRIEND_ADD", now - 500, openid="bob"))
        assert await send("你好", BOB)
        gateway._dispatch(event("FRIEND_ADD", now, openid="bob"))
        assert await send("你好，排练在哪？", BOB)
        assert await send("你好", BOB)
        assert len(app.model.prompts) == 3


async def test_greeting_one_shot_survives_restart_and_never_saves_share_data(tmp_path):
    import time

    opts = options(auto_greetings=["验证成功"], archive_private=True)
    frame = event(
        "FRIEND_ADD",
        int(time.time()),
        openid="bob",
        scene=2003,
        scene_param="sensitive-param",
        short_code="secret-code",
    )
    async with server(tmp_path, opts) as (_, _, app, gateway, admin):
        gateway._dispatch(frame)
        assert "分享" in admin.records.recent("events", 1)
        assert all(
            value not in "\n".join(app.store.db.iterdump())
            for value in ("sensitive-param", "secret-code")
        )
    async with server(tmp_path, opts) as (send, _, app, gateway, _):
        assert not await send("验证成功", BOB)
        gateway._dispatch(frame)
        assert await send("验证成功", BOB)
        assert len(app.model.prompts) == 1


async def test_system_greeting_templates_are_opt_in_scene_and_first_message_scoped(tmp_path):
    import time

    now = int(time.time())
    text = "我是来自群“轻音部”的小夏"
    async with server(tmp_path, options(system_greetings=True)) as (send, _, app, gateway, _):
        for i, (scene, body, expected) in enumerate(
            [
                (1003, text, False),
                (1001, text, True),
                (1003, text + "，你能帮忙吗？", True),
                (1001, "我通过了你的朋友验证请求，现在我们可以开始聊天了。", False),
                (1001, "我们已经成为好友，明天排练吗", True),
                (1000, "以上是打招呼的内容", False),
                (1000, "请求添加你为好友！", False),
                (1000, "已添加你为好友", False),
            ]
        ):
            peer = Peer("123", f"guest{i}")
            gateway._dispatch(event("FRIEND_ADD", now, openid=peer.user, scene=scene))
            assert bool(await send(body, peer)) == expected
            assert await send(body, peer)
        gateway._dispatch(event("FRIEND_ADD", now, openid="bob", scene=1003))
        gateway._dispatch(event("FRIEND_DEL", now + 1, openid="bob"))
        assert await send(text, BOB)
    async with server(tmp_path, options()) as (send, _, app, gateway, _):
        gateway._dispatch(event("FRIEND_ADD", now, openid="other", scene=1003))
        assert await send(text, Peer("123", "other"))


async def test_older_message_does_not_use_next_greeting_window_and_attachments_are_preserved(
    tmp_path,
):
    import time
    from datetime import UTC, datetime

    now = int(time.time())
    async with server(tmp_path, options(auto_greetings=["你好"])) as (send, _, app, gateway, _):
        gateway._dispatch(event("FRIEND_ADD", now, openid="bob"))

        def inbound(mid, stamp, files):
            gateway._dispatch(
                {
                    "op": 0,
                    "t": "C2C_MESSAGE_CREATE",
                    "d": {
                        "author": {"user_openid": "bob"},
                        "id": mid,
                        "content": "你好",
                        "timestamp": datetime.fromtimestamp(stamp, UTC).isoformat(),
                        "attachments": files,
                    },
                }
            )

        inbound("old", now - 60, [])
        await app.drain()
        assert len(app.model.prompts) == 1
        assert not await send("你好", BOB)
        gateway._dispatch(event("FRIEND_ADD", now + 1, openid="bob"))
        inbound("new", now + 1, [{"filename": "unknown.xyz"}])
        await app.drain()
        assert len(app.model.prompts) == 2
