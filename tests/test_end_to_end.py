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
from kasumi.config import QQ, Chat, OpenAI, Settings
from kasumi.core.conversation import Peer
from kasumi.core.engine import Engine
from kasumi.core.sessions import Store
from kasumi.runtime.openai import Runtime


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
            elif self.path == "/v1/responses":
                text = data["input"][-1]["content"]
                answer = "好的[[split]]已记住" if text == "我是小夏" else "你好"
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


async def test_qq_websocket_through_sdk_back_to_passive_qq_messages(
    platform, monkeypatch, tmp_path
):
    base, calls = platform
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.setattr(qq, "API", base)
    settings = Settings(
        home=tmp_path,
        chat=Chat(debounce_ms=0),
        openai=OpenAI(api_key="openai-local", base_url=base + "/v1", model="mini"),
        qq=QQ(app_id="44", secret="qq-local"),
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
            "t": "GROUP_AT_MESSAGE_CREATE",
            "s": 4,
            "d": {
                "author": {"member_openid": "alice"},
                "group_openid": "room",
                "content": "hi",
                "id": "group",
            },
        }
        for frame in (
            dm,
            dm,
            {**dm, "s": 3, "d": {**dm["d"], "id": "second", "content": "我是谁"}},
            group,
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
    group = next(p for p in prompts if p["input"][-1]["content"] == "hi")
    assert len(group["input"]) == 1 and "小夏" not in group["instructions"]
    assert all(p["store"] is False and "qq-local" not in str(p) for p in prompts)
    messages = [
        (path, data["msg_id"], data["msg_seq"], data["content"])
        for path, auth, data in calls
        if auth == "QQBot qq-from-platform" and path.endswith("/messages")
    ]
    assert sorted(messages) == [
        ("/v2/groups/room/messages", "group", 1, "你好"),
        ("/v2/users/alice/messages", "first", 1, "好的"),
        ("/v2/users/alice/messages", "first", 2, "已记住"),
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
