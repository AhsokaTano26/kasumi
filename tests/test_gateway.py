import asyncio
import json

import httpx
import pytest
from websockets.asyncio.server import serve

from kasumi.channels import gateway
from kasumi.channels.qq import QQClient, QQError
from kasumi.config import QQ
from kasumi.core.conversation import Message, Peer


def token_endpoint(request):
    if request.url.path == "/gateway":
        return httpx.Response(200, json={"url": "wss://api.bot.qq.com/websocket/"})
    return httpx.Response(200, json={"access_token": "local-test", "expires_in": 7200})


async def test_loopback_connect_heartbeat_resume_invalid_session_then_identify(monkeypatch):
    received, handshakes, beats = [], [], []

    async def server(ws):
        await ws.send(json.dumps({"op": 10, "d": {"heartbeat_interval": 100}}))
        handshakes.append(json.loads(await ws.recv()))
        if len(handshakes) == 1:
            await ws.send(
                json.dumps({"op": 0, "t": "READY", "s": 1, "d": {"session_id": "session"}})
            )
            await ws.send(
                json.dumps(
                    {
                        "op": 0,
                        "t": "C2C_MESSAGE_CREATE",
                        "s": 2,
                        "d": {"id": "7", "author": {"user_openid": "abc"}, "content": "test"},
                    }
                )
            )
            beats.append(json.loads(await ws.recv()))
            await ws.send(json.dumps({"op": 11}))
            await ws.send(json.dumps({"op": 7}))
        elif len(handshakes) == 2:
            await ws.send(json.dumps({"op": 9, "d": False}))
        else:
            await ws.send(json.dumps({"op": 1}))
            beats.append(json.loads(await ws.recv()))
            await ws.send(json.dumps({"op": 7}))

    async with (
        serve(server, "127.0.0.1", 0) as local,
        QQClient(QQ(app_id="12", secret="s"), transport=httpx.MockTransport(token_endpoint)) as api,
    ):
        port = local.sockets[0].getsockname()[1]

        async def url():
            return f"ws://127.0.0.1:{port}"

        monkeypatch.setattr(api, "gateway", url)
        runner = gateway.Gateway(api, received.append)
        async with asyncio.timeout(5):
            for _ in range(3):
                await runner.connect_once()
    assert received == [Message(Peer("12", "abc"), "7", "test")]
    assert [h["op"] for h in handshakes] == [2, 6, 2]
    assert handshakes[0]["d"]["token"] == "QQBot local-test"
    assert handshakes[0]["d"]["intents"] == 1 << 25
    assert handshakes[0]["d"]["shard"] == [0, 1]
    assert handshakes[1]["d"] == {"session_id": "session", "seq": 2, "token": "QQBot local-test"}
    assert beats == [{"op": 1, "d": 2}, {"op": 1, "d": None}]


async def test_missing_heartbeat_ack_closes_a_stalled_gateway(monkeypatch):
    async def server(ws):
        await ws.send('{"op":10,"d":{"heartbeat_interval":40}}')
        await ws.recv()
        await ws.send('{"op":0,"t":"READY","d":{"session_id":"x"},"s":1}')
        await ws.recv()
        await ws.wait_closed()

    async with (
        serve(server, "127.0.0.1", 0) as local,
        QQClient(QQ(app_id="12", secret="s"), transport=httpx.MockTransport(token_endpoint)) as api,
    ):
        port = local.sockets[0].getsockname()[1]

        async def url():
            return f"ws://127.0.0.1:{port}"

        monkeypatch.setattr(api, "gateway", url)
        with pytest.raises(QQError, match="心跳"):
            await asyncio.wait_for(gateway.Gateway(api, lambda m: None).connect_once(), 2)


@pytest.mark.parametrize(
    "frame", [None, {}, {"op": 10, "d": {}}, {"op": 10, "d": {"heartbeat_interval": 0}}, {"op": 7}]
)
def test_invalid_hello_cannot_start_busy_loop(frame):
    with pytest.raises(QQError):
        gateway.heartbeat_seconds(frame)


async def test_a_gateway_that_never_confirms_login_is_reconnected(monkeypatch):
    async def server(ws):
        await ws.send('{"op":10,"d":{"heartbeat_interval":2000}}')
        await ws.recv()
        await ws.wait_closed()

    async with (
        serve(server, "127.0.0.1", 0) as local,
        QQClient(QQ(app_id="12", secret="s"), transport=httpx.MockTransport(token_endpoint)) as api,
    ):
        port = local.sockets[0].getsockname()[1]

        async def url():
            return f"ws://127.0.0.1:{port}"

        monkeypatch.setattr(api, "gateway", url)
        monkeypatch.setattr(gateway, "LOGIN_TIMEOUT", 0.1, raising=False)
        with pytest.raises(QQError, match="登录确认"):
            await asyncio.wait_for(gateway.Gateway(api, lambda m: None).connect_once(), 1)


async def test_qq_gateway_loads_the_async_system_socks_connector(monkeypatch):
    """macOS may advertise both HTTP and SOCKS even without proxy environment variables."""
    from urllib import request

    from python_socks.async_.asyncio import Proxy

    async def stop_at_proxy(self, dest_host, dest_port, **kwargs):
        assert (dest_host, dest_port) == ("qq-gateway.invalid", 443)
        raise OSError("test proxy reached")

    monkeypatch.setattr(request, "proxy_bypass", lambda host: False)
    monkeypatch.setattr(
        request,
        "getproxies",
        lambda: {"socks": "http://127.0.0.1:1", "https": "http://127.0.0.1:2"},
    )
    monkeypatch.setattr(Proxy, "connect", stop_at_proxy)

    async def gateway_url():
        return "wss://qq-gateway.invalid/websocket/"

    async with QQClient(
        QQ(app_id="12", secret="s"), transport=httpx.MockTransport(token_endpoint)
    ) as api:
        monkeypatch.setattr(api, "gateway", gateway_url)
        with pytest.raises(OSError, match="test proxy reached"):
            await gateway.Gateway(api, lambda message: None).connect_once()
