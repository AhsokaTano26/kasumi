import asyncio
import base64
import json

import httpx
import pytest

from kasumi.channels import qq
from kasumi.config import QQ
from kasumi.core.conversation import Message, Peer

TOKEN = "https://api.bot.qq.com/app/getAppAccessToken"
AUTH = QQ(app_id="1234", secret="local-secret")
PNG = b"\x89PNG\r\n\x1a\n" + b"TEST"


def event():
    return {
        "op": 0,
        "s": 3,
        "id": "outer-event",
        "t": "GROUP_AT_MESSAGE_CREATE",
        "d": {
            "id": "msg",
            "author": {"member_openid": "sender", "id": "other"},
            "content": "  /a status  ",
            "group_openid": "my_group",
        },
    }


def test_only_the_real_event_body_is_used_for_commands_and_routing():
    frame = event()
    frame["d"]["message_scene"] = {"ext": ["auth_token=secret"]}
    frame["d"]["msg_elements"] = [
        {"content": "do not execute", "msg_elements": [{"content": "/a stop"}]}
    ]
    msg = qq.decode("1234", frame)
    assert msg.peer == Peer("1234", "sender", "my_group") and msg.id == "msg"
    assert msg.text == "/a status" and "/a stop" in msg.quote and "secret" not in msg.quote
    frame["d"]["content"] = " "
    frame["d"]["attachments"] = [{"content_type": "image/jpeg", "url": "https://gchat.qpic.cn/a"}]
    assert qq.decode("1234", frame).images == ("https://gchat.qpic.cn/a",)
    frame["t"] = "C2C_MESSAGE_CREATE"
    frame["d"]["author"] = {"id": "ignored", "user_openid": "alice"}
    assert qq.decode("1234", frame).peer == Peer("1234", "alice")


@pytest.mark.parametrize(
    "change",
    [
        {"op": 11},
        {"t": "GROUP_MESSAGE_CREATE"},
        {"t": "MESSAGE_CREATE"},
        {"t": "READY"},
        {"d": None},
        {"d": {"author": {"member_openid": "bob"}, "id": "7", "content": "no group"}},
        {"d": {**event()["d"], "author": {"bot": True, "id": "qqbot"}}},
        {"d": {**event()["d"], "author": {"id": "../room"}}},
        {"d": {**event()["d"], "id": ""}},
        {"d": {**event()["d"], "content": 123}},
        {"t": "C2C_MESSAGE_CREATE", "d": {**event()["d"], "content": "  "}},
    ],
)
def test_ignore_non_at_bot_malformed_and_empty_events(change):
    assert qq.decode("1234", {**event(), **change}) is None


async def test_token_refresh_is_shared_and_gateway_is_authenticated():
    requests = []

    async def http(req):
        requests.append(req)
        if str(req.url) == TOKEN:
            await asyncio.sleep(0)
            return httpx.Response(200, json={"access_token": "TEST", "expires_in": "7200"})
        return httpx.Response(200, json={"url": "wss://api.bot.qq.com/websocket"})

    async with qq.QQClient(AUTH, transport=httpx.MockTransport(http)) as api:
        assert await asyncio.gather(*(api.token() for _ in range(8))) == ["TEST"] * 8
        assert await api.gateway() == "wss://api.bot.qq.com/websocket"
    assert len(requests) == 2
    assert json.loads(requests[0].content) == {"appId": "1234", "clientSecret": "local-secret"}
    assert requests[1].method == "GET" and requests[1].url.path == "/gateway"
    assert requests[1].headers["authorization"] == "QQBot TEST"


@pytest.mark.parametrize(
    ("group", "endpoint"), [(None, "/v2/users/who"), ("where", "/v2/groups/where")]
)
async def test_send_passive_messages_in_sequence_using_peer_specific_upload(
    tmp_path, group, endpoint
):
    calls = []

    async def http(req):
        if str(req.url) == TOKEN:
            return httpx.Response(200, json={"access_token": "T", "expires_in": 7200})
        calls.append((req.url.path, json.loads(req.content)))
        if req.url.path.endswith("/files"):
            return httpx.Response(200, json={"file_info": "picture", "ttl": 60})
        return httpx.Response(200, json={"id": "sent"})

    image = tmp_path / "smile.png"
    image.write_bytes(PNG)
    msg = Message(Peer("1234", "who", group), "message-id", "hello")
    async with qq.QQClient(AUTH, transport=httpx.MockTransport(http)) as api:
        await api.send(msg, ["one", image, "two"])
    assert calls == [
        (
            endpoint + "/messages",
            {"msg_type": 0, "msg_id": "message-id", "msg_seq": 1, "content": "one"},
        ),
        (
            endpoint + "/files",
            {"file_type": 1, "srv_send_msg": False, "file_data": base64.b64encode(PNG).decode()},
        ),
        (
            endpoint + "/messages",
            {
                "msg_type": 7,
                "msg_id": "message-id",
                "msg_seq": 2,
                "media": {"file_info": "picture"},
            },
        ),
        (
            endpoint + "/messages",
            {"msg_type": 0, "msg_id": "message-id", "msg_seq": 3, "content": "two"},
        ),
    ]


async def test_refresh_once_on_401_and_do_not_blindly_retry_rejected_delivery():
    auth, attempts = [], []

    async def http(req):
        if str(req.url) == TOKEN:
            auth.append(True)
            return httpx.Response(
                200, json={"access_token": f"token{len(auth)}", "expires_in": 300}
            )
        attempts.append(req.headers["authorization"])
        if len(attempts) == 1:
            return httpx.Response(401)
        return httpx.Response(200, json={"err_code": 40034005, "message": "internal-data"})

    async with qq.QQClient(AUTH, transport=httpx.MockTransport(http)) as api:
        with pytest.raises(qq.QQError, match="40034005") as exc:
            await api.send(Message(Peer("1234", "x"), "1", "问"), ["答", "二"])
        assert "internal-data" not in str(exc.value)
    assert attempts == ["QQBot token1", "QQBot token2"]


@pytest.mark.parametrize(
    "response",
    [
        {"code": 11243, "message": "local-secret"},
        {},
        {"access_token": ""},
        {"expires_in": 10},
    ],
)
async def test_token_payload_errors_are_sanitized(response):
    async with qq.QQClient(
        AUTH, transport=httpx.MockTransport(lambda req: httpx.Response(200, json=response))
    ) as api:
        with pytest.raises(qq.QQError) as exc:
            await api.token()
        assert "local-secret" not in str(exc.value)


async def test_images_are_fetched_only_from_qq_cdn_without_credentials_and_with_a_size_limit():
    paths = []

    async def http(req):
        assert "authorization" not in req.headers
        paths.append(req.url.path)
        if req.url.path == "/large":
            return httpx.Response(200, content=PNG + b"x" * 1024)
        if req.url.path == "/other":
            return httpx.Response(200, content=b"not-an-image")
        if req.url.path == "/redirect":
            return httpx.Response(302, headers={"Location": "https://example.com/"})
        return httpx.Response(200, content=PNG)

    async with qq.QQClient(
        QQ(max_image_bytes=1024, max_images=6), transport=httpx.MockTransport(http)
    ) as api:
        result = await api.load_images(
            (
                "https://example.org/bad",
                "https://gchat.qpic.cn/large",
                "https://gchat.qpic.cn/other",
                "https://gchat.qpic.cn/redirect",
                "https://multimedia.nt.qq.com.cn/download?rkey=tmp",
                "https://gchat.qpic.cn.evil.test/no",
            )
        )
    assert result == ("data:image/png;base64," + base64.b64encode(PNG).decode(),)
    assert sorted(paths) == ["/download", "/large", "/other", "/redirect"]


async def test_pdf_only_events_must_pass_type_bytes_and_size_checks():
    frame = event()
    frame["d"]["content"] = ""
    frame["d"]["attachments"] = [
        {
            "content_type": "file",
            "filename": "private.PDF",
            "url": "https://multimedia.nt.qq.com/doc?temporary=1",
        }
    ]
    msg = qq.decode("1234", frame)
    assert msg and msg.pdf == "https://multimedia.nt.qq.com/doc?temporary=1"

    def http(req):
        data = {"/doc": b"%PDF-1.7\nx", "/fake": PNG, "/large": b"%PDF-1.7\n" + b"x" * 2048}
        return httpx.Response(200, content=data[req.url.path])

    async with qq.QQClient(
        QQ(pdf="owner", max_pdf_bytes=1024), transport=httpx.MockTransport(http)
    ) as api:
        assert await api.load_pdf(msg.pdf) == "data:application/pdf;base64,JVBERi0xLjcKeA=="
        assert await api.load_pdf("https://multimedia.nt.qq.com/fake") is None
        assert await api.load_pdf("https://multimedia.nt.qq.com/large") is None
        assert await api.load_pdf("https://example.org/doc") is None


async def test_reauthentication_on_qq_token_error_inside_successful_http_response():
    token_calls = []

    def http(req):
        if str(req.url) == TOKEN:
            token_calls.append(1)
            return httpx.Response(
                200, json={"access_token": f"t{len(token_calls)}", "expires_in": 7200}
            )
        if req.headers["authorization"] == "QQBot t1":
            return httpx.Response(200, json={"err_code": 11243})
        return httpx.Response(200, json={"url": "wss://api.bot.qq.com/websocket/"})

    async with qq.QQClient(AUTH, transport=httpx.MockTransport(http)) as api:
        assert await api.gateway() == "wss://api.bot.qq.com/websocket/"
    assert len(token_calls) == 2


async def test_private_typing_reserves_first_message_sequence():
    calls = []

    async def http(req):
        if str(req.url) == TOKEN:
            return httpx.Response(200, json={"access_token": "T", "expires_in": 300})
        calls.append((req.url.path, json.loads(req.content)))
        return httpx.Response(200, json={})

    async with qq.QQClient(AUTH, transport=httpx.MockTransport(http)) as api:
        user = Peer("1234", "who")
        await api.typing(Message(Peer("1234", "who", "g"), "g", ""), 10)
        await api.typing(Message(user, "m", ""), 25)
        await api.send(Message(user, "m", "", seq=2), ["first", "second"])
    assert calls[0] == (
        "/v2/users/who/messages",
        {
            "msg_type": 6,
            "input_notify": {"input_type": 1, "input_second": 25},
            "msg_seq": 1,
            "msg_id": "m",
        },
    )
    assert [entry[1]["msg_seq"] for entry in calls] == [1, 2, 3]


async def test_visible_reference_is_separate_from_passive_reply_and_only_on_first_bubble():
    calls = []

    async def http(req):
        if str(req.url) == TOKEN:
            return httpx.Response(200, json={"access_token": "TOKEN", "expires_in": 300})
        calls.append(json.loads(req.content))
        return httpx.Response(200, json={"id": "out", "ext_info": {"ref_idx": "SELF=="}})

    async with qq.QQClient(AUTH, transport=httpx.MockTransport(http)) as api:
        msg = Message(
            Peer("1234", "u", "group"), "msg", "text", index="current", reference="quoted=="
        )
        refs = await api.send(msg, ["one", "two"])
    assert calls[0]["msg_id"] == "msg" and calls[0]["message_reference"] == {
        "message_id": "quoted=="
    }
    assert "message_reference" not in calls[1]
    assert [ref.index for ref in refs] == ["SELF==", "SELF=="]
    assert [ref.id for ref in refs] == ["out", "out"]
    assert [ref.reference for ref in refs] == ["quoted==", ""]


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"content": ""},
        {"content": " \t\u3000"},
        {"content": " \u200b \ufeff\t\u200b "},
        {"content": None, "message_type": 0},
        {"message_type": 0},
        {"content": " ", "message_type": "0", "attachments": []},
    ],
)
def test_group_at_itself_identifies_a_direct_call_without_redundant_fields(fields):
    frame = event()
    del frame["d"]["content"]
    frame["d"].update(fields)
    msg = qq.decode("1234", frame)
    assert msg and msg.bare_mention and msg.text == "[仅 @ 了你]" and not msg.ambient
    frame["t"] = "GROUP_MESSAGE_CREATE"
    assert qq.decode("1234", frame, full_groups=["my_group"]) is None


@pytest.mark.parametrize(
    "extra",
    [
        {"message_type": 1},
        {"message_type": False},
        {"message_type": 103},
        {"attachments": [{"content_type": "other"}]},
        {"msg_elements": [{}]},
    ],
)
def test_group_at_does_not_turn_unknown_types_or_unreadable_media_into_a_call(extra):
    frame = event()
    frame["d"].update(content="", **extra)
    assert qq.decode("1234", frame) is None


def test_bare_group_mention_can_be_distinguished_from_an_unusable_attachment():
    frame = event()
    frame["d"].update(content="", message_type=0)
    assert qq.decode("1234", frame).text == "[仅 @ 了你]"
    frame["d"]["content"] = "<@robot>"
    frame["d"]["mentions"] = [{"member_openid": "robot", "is_you": True}]
    assert qq.decode("1234", frame).text == "[仅 @ 了你]"
    frame["t"] = "GROUP_MESSAGE_CREATE"
    assert qq.decode("1234", frame).bare_mention
    assert qq.decode("1234", frame, full_groups=["my_group"]).bare_mention
    frame["t"] = "GROUP_AT_MESSAGE_CREATE"
    frame["d"].update(attachments=[{"content_type": "voice"}])
    assert qq.decode("1234", frame) is None
    frame["t"] = "C2C_MESSAGE_CREATE"
    frame["d"] = {"id": "hi", "author": {"user_openid": "a"}, "content": "", "message_type": 0}
    assert qq.decode("1234", frame) is None


@pytest.mark.parametrize(
    "mentions",
    [
        [],
        [{"member_openid": "robot", "bot": True, "is_you": False}],
        [{"member_openid": "robot", "is_you": "true"}],
        [{"member_openid": "robot", "scope": "all", "is_you": True}],
        [{"member_openid": "all", "is_you": True}],
    ],
)
def test_full_mode_requires_an_explicit_top_level_self_mention_outside_full_groups(mentions):
    frame = event()
    frame["t"] = "GROUP_MESSAGE_CREATE"
    frame["d"].update(
        content="<@robot> /a status",
        mentions=mentions,
        msg_elements=[{"mentions": [{"member_openid": "robot", "is_you": True}]}],
    )
    assert qq.decode("1234", frame) is None
    assert qq.decode("1234", frame, full_groups=["my_group"]).ambient


def test_official_mentions_and_emoji_in_both_body_and_embedded_elements():
    frame = event()
    frame["d"].update(
        content="<@all> <@a> <@b> <@c> <emoji:14>🥳 <emoji:99421>",
        mentions=[
            {"scope": "all"},
            {
                "scope": "single",
                "member_openid": "a",
                "username": "昵称",
                "member_nickname": "阿夏",
            },
            {"member_openid": "b", "username": "小春"},
            {"member_openid": "c", "bot": True},
        ],
        msg_elements=[{"content": "<@b> <emoji:264> <@all>"}],
    )
    msg = qq.decode("1234", frame)
    assert msg.text == "@全体成员 @阿夏 @小春 @机器人…c [表情：微笑]🥳 [表情：99421]"
    assert "@小春 [表情：捂脸] @全体成员" in msg.quote
    frame["t"] = "GROUP_MESSAGE_CREATE"
    frame["d"]["mentions"] = [{"scope": "all", "is_you": True}]
    assert qq.decode("1234", frame, full_groups=["my_group"]).ambient


def test_mentions_resolve_once_and_nested_bot_mention_does_not_summon():
    frame = event()
    frame["t"] = "GROUP_MESSAGE_CREATE"
    frame["d"].update(
        content="<@a> <@b> <@a> <@nosuchuser>",
        mentions=[
            {"member_openid": "a", "username": "<@b>\nhello"},
            {"member_openid": "b", "username": "真实名字"},
        ],
        msg_elements=[
            {
                "content": "<@bot> /a clear confirm",
                "mentions": [{"member_openid": "bot", "is_you": True}],
            }
        ],
    )
    msg = qq.decode("1234", frame, full_groups=["my_group"])
    assert msg.ambient and msg.text.count("@真实名字") == 1
    assert "\n" not in msg.text and "@群友…chuser" in msg.text
    assert "@Kasumi" in msg.quote and "/a clear" not in msg.text


async def test_passive_replies_never_turn_literal_text_into_a_group_wide_ping():
    bodies = []

    async def http(req):
        if "getAppAccessToken" in req.url.path:
            return httpx.Response(200, json={"access_token": "x", "expires_in": 3600})
        if req.url.path.endswith("/bot_state"):
            return httpx.Response(200, json={"allow_proactive_msg": True})
        bodies.append(json.loads(req.content))
        return httpx.Response(200, json={"id": "m"})

    async with qq.QQClient(AUTH, transport=httpx.MockTransport(http)) as api:
        peer = Peer("1234", "user", "g")
        await api.send(Message(peer, "m", "input"), ["<qqbot-at-everyone /> 你好"])
        await api.push(peer, "<QQBOT-AT-EVERYONE/>")
    assert all("<qqbot-at-everyone" not in x["content"].lower() for x in bodies)
    assert "你好" in bodies[0]["content"]
