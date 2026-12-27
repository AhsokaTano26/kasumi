import httpx
from PIL import Image
from test_engine import ALICE, BOB, GROUP
from test_management import event, options, server

from kasumi.config import ImageFolder
from kasumi.core.conversation import Message, Peer, Receipt


def deliveries(calls):
    return [
        (path, data)
        for method, path, data in calls
        if method == "POST" and path.endswith("/messages") and "msg_id" not in data
    ]


async def test_proactive_references_are_scoped_and_distinct_from_passive_replies(tmp_path):
    async def endpoint(req):
        assert req.url.path in {"/v2/groups/g1/bot_state", "/v2/users/bob/info"}
        return httpx.Response(200, json={"allow_proactive_msg": True})

    opts = options(send_users=["bob"], send_groups=["g1"])
    async with server(tmp_path, opts, endpoint) as (send, calls, app, gw, admin):
        app.submit(Message(GROUP, "group-origin", "问候", index="group-ref=="))
        app.submit(Message(BOB, "private-origin", "问候", index="private-ref=="))
        await app.drain()
        assert "引用" in await send("/a qq send group g1 reply=private-origin 你好")
        assert "引用" in await send("/a qq send user bob reply=group-ref== 你好")
        assert not deliveries(calls)
        assert "已发送" in await send("/a qq send group g1 reply=group-origin 再见")
        assert "已发送" in await send("/a qq send user bob reply=private-ref== 你好")
        assert deliveries(calls) == [
            (
                "/v2/groups/g1/messages",
                {
                    "msg_type": 0,
                    "content": "再见",
                    "message_reference": {"message_id": "group-ref=="},
                },
            ),
            (
                "/v2/users/bob/messages",
                {
                    "msg_type": 0,
                    "content": "你好",
                    "message_reference": {"message_id": "private-ref=="},
                },
            ),
        ]
        assert any(path.endswith("bot_state") for _, path, _ in calls)
        assert not any("reply=" in prompt.text for prompt in app.model.prompts)
        app.config.access.owners.append(BOB.user)
        assert "已清除" in await send("/a clear confirm", BOB)
        assert "引用" in await send("/a qq send user bob reply=private-origin 无效")
        assert len(deliveries(calls)) == 2


async def test_proactive_images_require_both_grants_and_check_rejection_during_upload(tmp_path):
    opts = options(send_users=["bob"], send_groups=["g1"])
    Image.new("RGB", (9, 9)).save(tmp_path / "演出.png")
    deny = False
    reject = False

    async def endpoint(req):
        if req.url.path.endswith("/files"):
            if reject:
                gw._dispatch(event("GROUP_MSG_REJECT", 9, group_openid="g1"))
            return httpx.Response(200, json={"file_info": "uploaded"})
        return httpx.Response(200, json={"allow_proactive_msg": not deny})

    async with server(tmp_path, opts, endpoint) as (send, calls, app, gw, admin):
        folder = ImageFolder(path=tmp_path, owner=False, users=["bob"])
        app.config.image_folders = {"band": folder}
        command = "/a qq send-image group g1 band/演出.png"
        assert "主人" in await send(command, GROUP)
        assert "不能使用" in await send(command, BOB)
        assert "权限" in await send("/a qq send-image user bob band/演出.png")
        folder.owner = True
        assert "权限" in await send(command)
        folder.groups = ["g1"]
        assert "权限" in await send("/a qq send-image user tom band/演出.png")
        assert "权限" in await send("/a qq send-image group g1 band/../演出.png")
        assert not any(m == "GET" or p.endswith("files") for m, p, d in calls)
        deny = True
        assert "拒绝" in await send(command)
        assert not any(p.endswith("files") for m, p, d in calls)
        deny = False
        assert "已发送" in await send("/a qq send-image user bob band/演出.png")
        assert "已发送" in await send(command)
        reject = True
        assert "拒绝" in await send(command)
        assert "拒绝" in await send("/a qq send group g1 拒绝后不推送")
        assert deliveries(calls) == [
            (f"/v2/{target}/messages", {"msg_type": 7, "media": {"file_info": "uploaded"}})
            for target in ["users/bob", "groups/g1"]
        ]
        uploads = [d for m, p, d in calls if p.endswith("files")]
        assert len(uploads) == 3 and all(d["srv_send_msg"] is False for d in uploads)
        assert "演出.png" not in str(calls) and not app.model.prompts


async def test_proactive_absent_platform_permission_and_local_quota_do_not_send(tmp_path):
    allowed = False

    async def endpoint(req):
        return httpx.Response(200, json={"allow_proactive_msg": True} if allowed else {})

    async with server(tmp_path, options(send_groups=["g1"]), endpoint) as (
        send,
        calls,
        app,
        gw,
        admin,
    ):
        assert "拒绝" in await send("/a qq send group g1 开场")
        assert not deliveries(calls)
        allowed = True
        for _ in range(20):
            assert admin.records.reserve_push(GROUP)
        assert "频率" in await send("/a qq send group g1 开场")
        assert not deliveries(calls)
        assert admin.records.reserve_push(Peer("123", "other", "g2"))


async def test_push_windows_per_recipient_bot_and_day_survive_restart(tmp_path):
    from kasumi.management.records import Records

    async with server(tmp_path) as (send, calls, app, gw, admin):
        records = admin.records
        t = 200000.0
        for _ in range(5):
            assert records.reserve_push(BOB, now=t)
        assert not records.reserve_push(ALICE, now=t + 0.9)
        for i in range(25):
            assert records.reserve_push(Peer("123", f"u{i}"), now=t + 1 + i // 5)
        assert not Records(app.store.db, "123").reserve_push(ALICE, now=t + 20)
        assert records.reserve_push(ALICE, now=t + 61)
        for n in range(50):
            assert all(records.reserve_push(GROUP, now=t + n * 61) for _ in range(20))
        assert not records.reserve_push(GROUP, now=t + 5000)
        assert records.reserve_push(GROUP, now=t + 86401)


async def test_last_reference_only_tracks_inbound_and_forgets_when_asked(tmp_path):
    async def endpoint(req):
        return httpx.Response(200, json={"allow_proactive_msg": True})

    async with server(tmp_path, options(send_groups=["g1"]), endpoint) as (
        send,
        calls,
        app,
        gw,
        admin,
    ):
        app.submit(Message(GROUP, "first", "消息", index="group-first"))
        await app.drain()
        await send("/a status", GROUP)
        assert "已发送" in await send("/a qq send group g1 reply=last 请看")
        assert deliveries(calls)[0][1]["message_reference"] == {"message_id": "group-first"}
        admin.sent(GROUP, Receipt("mine", "my-index"))
        assert "已发送" in await send("/a qq send group g1 reply=last 再看")
        assert deliveries(calls)[1][1]["message_reference"] == {"message_id": "group-first"}
        assert "已发送" in await send("/a qq send group g1 reply=mine 这里")
        assert deliveries(calls)[2][1]["message_reference"] == {"message_id": "my-index"}
        gw._dispatch(event("GROUP_DEL_ROBOT", 5, group_openid="g1"))
        gw._dispatch(event("GROUP_ADD_ROBOT", 6, group_openid="g1"))
        assert "引用" in await send("/a qq send group g1 reply=last 离开前的消息")
        assert "引用" in await send("/a qq send group g1 reply=mine 已失效")
