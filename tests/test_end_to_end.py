"""Real sockets, real SDK, no platform credentials. Only listen on loopback."""

import asyncio
import json
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from kasumi.channels import gateway, qq
from kasumi.config import QQ, Access, Chat, OpenAI, Quota, Settings
from kasumi.core.conversation import Peer
from kasumi.core.engine import Engine
from kasumi.core.sessions import Store
from kasumi.runtime.openai import Runtime

LONG_REPLY = "先把节拍放慢，分成两小节一组练习，唱完一组再接下一组。" * 3


@pytest.fixture
def platform():
    class Platform(BaseHTTPRequestHandler):
        calls = []

        def log_message(self, *args):
            pass

        def do_GET(self):
            self.handle_api()

        def do_POST(self):
            self.handle_api()

        def handle_api(self):
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or "{}")
            self.calls.append((self.path, self.headers.get("Authorization"), data))
            if self.path == "/app/getAppAccessToken":
                response = {"access_token": "qq-from-platform", "expires_in": 7200}
            elif self.path == "/gateway":
                response = {"url": "wss://api.bot.qq.com/websocket"}
            elif self.path == "/v1/responses" or self.path.startswith("/v1/responses/resp_r?"):
                resume = self.command == "GET"
                text = "我是小夏" if resume else data["input"][-1]["content"]
                answer = "好的[[split]]已记住" if text == "我是小夏" else "你好"
                if text == "hi":
                    answer = "**来啦！**\n\n- 调弦\n- 练节奏"
                if text == "我是小夏" and (data.get("stream") or resume):
                    answer = LONG_REPLY + "已记住。"
                response = {
                    "object": "response",
                    "id": "resp_r",
                    "created_at": 1710000000,
                    "model": "mini",
                    "status": "completed",
                    "tools": [],
                    "output": [
                        {
                            "id": "msg",
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [{"type": "output_text", "text": answer, "annotations": []}],
                        }
                    ],
                }
                if data.get("stream") or resume:
                    frames = [
                        {"type": "response.completed", "response": response, "sequence_number": 2}
                    ]
                    if text == "我是小夏" and not resume:
                        frames = [
                            {
                                "type": "response.created",
                                "response": {**response, "status": "in_progress", "output": []},
                                "sequence_number": 0,
                            },
                            {
                                "type": "response.output_text.delta",
                                "delta": LONG_REPLY,
                                "content_index": 0,
                                "output_index": 0,
                                "item_id": "msg",
                                "sequence_number": 1,
                            },
                        ]
                    payload = "".join(f"data: {json.dumps(event)}\n\n" for event in frames).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
            elif self.path.endswith("/stream_messages"):
                response = {"id": "live-ref", "remain_msg_len": 900}
            elif self.path.endswith("/messages"):
                response = {"id": "out"}
            else:
                self.send_error(404)
                return
            encoded = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    with ThreadingHTTPServer(("127.0.0.1", 0), Platform) as server:
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", Platform.calls
        finally:
            server.shutdown()
            thread.join(timeout=2)


@pytest.mark.parametrize("sender", ["owner", "large-budget", "default-budget"])
async def test_long_forward_over_one_mib_survives_websocket_and_sdk(
    tmp_path, platform, monkeypatch, sender
):
    from test_quoted_images import quote

    base, calls = platform
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.setattr(qq, "API", base)
    cfg = Settings(
        home=tmp_path,
        chat=Chat(debounce_ms=0),
        access=Access(owners=["alice"] if sender == "owner" else []),
        quota=Quota(five_hour_usd=10, weekly_usd=10) if sender == "large-budget" else Quota(),
        openai=OpenAI(api_key="local", base_url=base + "/v1", model="mini"),
        qq=QQ(app_id="44", secret="local"),
    )
    original = "rehearsal " * 120_000 + "最后一行"
    frame = json.dumps(quote(original), ensure_ascii=False)
    assert len(frame.encode()) > 2**20

    async def stream(ws):
        await ws.send('{"op":10,"d":{"heartbeat_interval":3000}}')
        await ws.recv()
        await ws.send('{"op":0,"t":"READY","s":1,"d":{"session_id":"local"}}')
        await ws.send(frame)
        await ws.send('{"op":7}')

    async with (
        serve(stream, "127.0.0.1", 0) as server,
        qq.QQClient(cfg.qq) as api,
        Runtime(cfg.openai) as model,
    ):
        port = server.sockets[0].getsockname()[1]

        def local_connect(url, **kwargs):
            return connect(f"ws://127.0.0.1:{port}", proxy=None, **kwargs)

        monkeypatch.setattr(gateway, "connect", local_connect)
        with closing(Store(cfg.database, 16, 18000)) as state:
            app = Engine(cfg, state, model, api)
            try:
                async with asyncio.timeout(8):
                    await gateway.Gateway(api, app.submit).connect_once()
                    await app.drain()
                assert app.failed_turns == 0
            finally:
                await app.close()
    model_calls = [data for path, _, data in calls if path == "/v1/responses"]
    [reply] = [data for path, _, data in calls if path.endswith("/messages")]
    if sender == "default-budget":
        assert not model_calls
        assert "超过" in reply["content"] and "缩短" in reply["content"]
    else:
        [body] = model_calls
        assert body["input"][-1]["content"].endswith(original)


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("markdown", [False, True])
@pytest.mark.parametrize("group_event", ["GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"])
async def test_qq_websocket_through_sdk_back_to_passive_qq_messages(
    platform, monkeypatch, tmp_path, live, markdown, group_event
):
    base, calls = platform
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.setattr(qq, "API", base)
    settings = Settings(
        home=tmp_path,
        chat=Chat(debounce_ms=0),
        openai=OpenAI(
            api_key="openai-local",
            base_url=base + "/v1",
            model="mini",
            stream=live,
            resume_attempts=int(live),
        ),
        qq=QQ(app_id="44", secret="qq-local", stream_private=live, markdown=markdown),
    )

    async def stream(ws):
        await ws.send('{"op":10,"d":{"heartbeat_interval":3000}}')
        await ws.recv()
        await ws.send('{"op":0,"t":"READY","s":1,"d":{"session_id":"local"}}')
        dm = {
            "op": 0,
            "t": "C2C_MESSAGE_CREATE",
            "s": 2,
            "d": {"author": {"user_openid": "alice"}, "content": "我是小夏", "id": "first"},
        }
        group = {
            "op": 0,
            "t": group_event,
            "s": 4,
            "d": {
                "author": {"member_openid": "alice"},
                "group_openid": "room",
                "content": "hi",
                "id": "group",
            },
        }
        if group_event == "GROUP_MESSAGE_CREATE":
            group["d"].update(
                mentions=[{"member_openid": "bot", "is_you": True, "scope": "single"}],
                content="<@bot> hi",
            )
        ping = {**group, "s": 5, "d": {**group["d"], "id": "ping"}}
        del ping["d"]["content"]
        for frame in (
            dm,
            dm,
            {**dm, "s": 3, "d": {**dm["d"], "id": "second", "content": "我是谁"}},
            group,
            ping,
            ping,
        ):
            await ws.send(json.dumps(frame))
        await ws.send(json.dumps({"op": 7}))

    async with (
        serve(stream, "127.0.0.1", 0) as ws_server,
        qq.QQClient(settings.qq) as api,
        Runtime(settings.openai) as model,
    ):
        port = ws_server.sockets[0].getsockname()[1]

        def local_connect(url, **kwargs):
            assert url == "wss://api.bot.qq.com/websocket"
            return connect(f"ws://127.0.0.1:{port}", proxy=None, **kwargs)

        monkeypatch.setattr(gateway, "connect", local_connect)
        with closing(Store(settings.database, 16, 10000)) as state:
            app = Engine(settings, state, model, api)
            async with asyncio.timeout(8):
                await gateway.Gateway(api, app.submit).connect_once()
                await app.drain()
                await app.close()
            assert state.recent(Peer("44", "alice").key)[0].turns == 2
    prompts = [
        data
        for path, auth, data in calls
        if path == "/v1/responses" and auth == "Bearer openai-local"
    ]
    assert len(prompts) == 3
    follow = next(p for p in prompts if p["input"][-1]["content"] == "我是谁")
    assert follow["input"][0] == {"role": "user", "content": "我是小夏"}
    if live:
        resume = [
            p
            for p, auth, _ in calls
            if p.startswith("/v1/responses/resp_r?") and auth == "Bearer openai-local"
        ]
        assert len(resume) == 1 and "starting_after=1" in resume[0]
        frames = [
            d
            for p, auth, d in calls
            if p == "/v2/users/alice/stream_messages" and auth == "QQBot qq-from-platform"
        ]
        assert [d["input_state"] for d in frames] == [1, 10]
        assert all(d["content_type"] == ("markdown" if markdown else "text") for d in frames)
        assert frames[1]["stream_msg_id"] == "live-ref"
        assert all(b["msg_seq"] == 1 and b["msg_id"] == "first" for b in frames)
        assert "".join(b["content_raw"] for b in frames) == LONG_REPLY + "已记住。"
        assert follow["input"][1]["content"] == LONG_REPLY + "已记住。"
    group = next(p for p in prompts if p["input"][-1]["content"] == "hi")
    assert len(group["input"]) == 1 and "小夏" not in group["instructions"]
    assert all(p["store"] is False and "qq-local" not in str(p) for p in prompts)
    assert all(("QQ Markdown" in p["instructions"]) == markdown for p in prompts)
    messages = []
    for path, auth, data in calls:
        if auth != "QQBot qq-from-platform" or not path.endswith("/messages"):
            continue
        assert data["msg_type"] == (2 if markdown else 0)
        assert ("content" in data) != markdown and ("markdown" in data) == markdown
        content = data["markdown"]["content"] if markdown else data["content"]
        messages.append((path, data["msg_id"], data["msg_seq"], content))
    ping = [m for m in messages if m[1] == "ping"]
    assert len(ping) == 1 and ping[0][:3] == ("/v2/groups/room/messages", "ping", 1)
    assert 1 <= len(ping[0][3]) <= 16 and "@" not in ping[0][3]
    messages.remove(ping[0])
    assert sorted(messages) == [
        (
            "/v2/groups/room/messages",
            "group",
            1,
            ("**来啦！**" if markdown else "来啦！") + "\n\n- 调弦\n- 练节奏",
        ),
        *(
            []
            if live
            else [
                ("/v2/users/alice/messages", "first", 1, "好的"),
                ("/v2/users/alice/messages", "first", 2, "已记住"),
            ]
        ),
        ("/v2/users/alice/messages", "second", 1, "你好"),
    ]


def test_terminal_reports_real_model_failure_and_preserves_local_context(
    platform, tmp_path, monkeypatch, capsys
):
    from kasumi.cli import main

    base, calls = platform
    monkeypatch.chdir(tmp_path)
    for key in ("KASUMI_CONFIG", "KASUMI_STATE_DIR", "QQ_USE_WEBSOCKET", "QQ_BOT_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("KASUMI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OPENAI_MODEL", "mini")
    monkeypatch.setenv("OPENAI_PROTOCOL", "responses")
    monkeypatch.setenv("OPENAI_API_KEY", "local-test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", base + "/missing")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.setattr("sys.argv", ["kasumi", "chat", "未完成的请求"])
    assert main() == 1
    out, err = capsys.readouterr()
    assert "模型" in out + err and "local-test-key" not in out + err
    monkeypatch.setenv("OPENAI_BASE_URL", base + "/v1")
    monkeypatch.setattr("sys.argv", ["kasumi", "chat", "新的请求"])
    assert main() == 0 and "你好" in capsys.readouterr().out
    assert calls[-1][2]["input"] == [{"role": "user", "content": "新的请求"}]


async def test_resume_replays_no_work_and_keeps_reviews_memory_and_job_results_separate(
    platform, monkeypatch, tmp_path
):
    from kasumi.config import Management
    from kasumi.management import Console

    base, calls = platform
    for key in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(key, "127.0.0.1,localhost")
    monkeypatch.setattr(qq, "API", base)
    settings = Settings(
        home=tmp_path,
        chat=Chat(debounce_ms=0, bubble_delay_ms=0, group_context={"room": 6}),
        access=Access(owners=["alice"]),
        management=Management(
            enabled=True,
            groups=["room"],
            review_groups=["room"],
            sync_seconds=0,
            archive_groups=["room"],
            archive_private=True,
        ),
        openai=OpenAI(api_key="openai-local", base_url=base + "/v1", model="mini"),
        qq=QQ(app_id="44", secret="qq-local", full_groups=["room"]),
    )

    def dm(mid, text):
        return "C2C_MESSAGE_CREATE", {
            "id": mid,
            "author": {"user_openid": "alice"},
            "content": text,
        }

    application = (
        "GROUP_JOIN_REQUEST",
        {
            "group_openid": "room",
            "member_openid": "visitor",
            "join_request_id": "opaque-private-id",
            "username": "待审成员",
            "verify_info": {"method": "verify_message", "verify_message": "私密验证语"},
        },
    )
    job = dm("bg", "/a bg 单独计划")
    events = [
        [
            ("READY", {"session_id": "s1"}),
            (
                "FRIEND_ADD",
                {"openid": "visitor", "timestamp": 1000, "scene_param": "hidden-callback"},
            ),
            application,
            dm("pending", "/a qq pending room"),
            dm("remember", "/a remember 私人节拍器"),
            job,
            (
                "GROUP_MESSAGE_CREATE",
                {
                    "id": "ambient",
                    "group_openid": "room",
                    "content": "四点排练",
                    "author": {"member_openid": "other", "member_nickname": "小夏"},
                },
            ),
            (
                "GROUP_AT_MESSAGE_CREATE",
                {
                    "id": "group",
                    "group_openid": "room",
                    "content": "几点到",
                    "author": {"member_openid": "alice"},
                    "message_scene": {"ext": ["auth_token=hidden-scene"]},
                },
            ),
        ],
        [("RESUMED", {}), job, application, dm("follow", "刚才的结果"), dm("last", "换个话题")],
    ]
    logins = []
    sequence = 0

    async def stream(ws):
        nonlocal sequence
        await ws.send('{"op":10,"d":{"heartbeat_interval":10000}}')
        batch = events[len(logins)]
        logins.append(json.loads(await ws.recv()))
        for kind, body in batch:
            sequence += 1
            await ws.send(json.dumps({"op": 0, "t": kind, "s": sequence, "d": body}))
        await ws.send('{"op":7}')

    async with (
        serve(stream, "127.0.0.1", 0) as ws_server,
        qq.QQClient(settings.qq) as api,
        Runtime(settings.openai) as model,
        asyncio.timeout(12),
    ):
        port = ws_server.sockets[0].getsockname()[1]

        def local_connect(url, **kwargs):
            assert url == "wss://api.bot.qq.com/websocket"
            return connect(f"ws://127.0.0.1:{port}", proxy=None, **kwargs)

        monkeypatch.setattr(gateway, "connect", local_connect)
        with closing(Store(settings.database, 16, 10000)) as state:
            admin = Console(settings, state, api)
            app = Engine(settings, state, model, api, admin)
            gw = gateway.Gateway(api, app.submit, on_event=admin.event, members=admin.members)
            app.start("44")
            try:
                for _ in events:
                    await gw.connect_once()
                    await app.settle()
                assert admin.reviews.pending("room", 1).count("待审成员") == 1
                assert "添加好友" in admin.records.recent("events", 1)
                assert state.background.listing(Peer("44", "alice")).count("已完成") == 1
                assert not app.failed_turns
            finally:
                await app.close()

    assert logins[0]["d"]["intents"] == gateway.GROUP_AND_C2C_EVENT | gateway.GROUP_MEMBER_EVENT
    assert logins[1]["op"] == 6 and logins[1]["d"]["seq"] == len(events[0])
    assert logins[1]["d"]["session_id"] == "s1"
    prompts = [
        body
        for path, auth, body in calls
        if path == "/v1/responses" and auth == "Bearer openai-local"
    ]
    assert len(prompts) == 4 and all(body["store"] is False for body in prompts)
    by_question = {body["input"][-1]["content"]: str(body["input"]) for body in prompts}
    assert "四点排练" in by_question["几点到"] and "私人节拍器" not in by_question["几点到"]
    assert "私人节拍器" in by_question["单独计划"] and "四点排练" not in by_question["单独计划"]
    assert "单独计划" in by_question["刚才的结果"] and "单独计划" not in by_question["换个话题"]
    for forbidden in (
        "私密验证语",
        "opaque-private-id",
        "hidden-scene",
        "hidden-callback",
        "qq-local",
    ):
        assert forbidden not in str(prompts)
    replies = [
        body
        for path, auth, body in calls
        if path.endswith("/messages") and auth == "QQBot qq-from-platform"
    ]
    assert [body["msg_seq"] for body in replies if body["msg_id"] == "bg"] == [1, 2]
    assert {body["msg_id"] for body in replies} == {
        "bg",
        "remember",
        "group",
        "pending",
        "follow",
        "last",
    }
    assert any(body["msg_id"] == "pending" and "待审成员" in body["content"] for body in replies)
    assert all(
        body["msg_type"] == (2 if body["msg_id"] in {"group", "follow", "last"} else 0)
        for body in replies
    )
    assert not any("approval_join_request" in path for path, _, _ in calls)
