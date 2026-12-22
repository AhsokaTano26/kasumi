"""QQ's outbound WebSocket. A slow model request must never stall heartbeats."""

import asyncio
import json
import logging
import random
import time
from collections.abc import Callable

import httpx
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, WebSocketException

from kasumi import metrics
from kasumi.channels.qq import QQClient, QQError, decode
from kasumi.core.conversation import QQ_EVENT_BYTES, Message

log = logging.getLogger(__name__)
GROUP_AND_C2C_EVENT = 1 << 25
GROUP_MEMBER_EVENT = 1 << 24
LOGIN_TIMEOUT = 20


def heartbeat_seconds(hello: object) -> float:
    if isinstance(hello, dict) and hello.get("op") == 10 and isinstance(hello.get("d"), dict):
        interval = hello["d"].get("heartbeat_interval")
        if type(interval) is int and 0 < interval <= 300_000:
            return interval / 1000
    raise QQError("无效的网关 Hello 或心跳周期")


class Gateway:
    def __init__(
        self,
        api: QQClient,
        on_message: Callable[[Message], None],
        *,
        on_event: Callable[[dict], None] | None = None,
        members: bool = False,
        record_all: bool = False,
    ):
        self.api, self.on_message = api, on_message
        self.on_event = on_event
        self.record_all = record_all
        self.intents = GROUP_AND_C2C_EVENT | (GROUP_MEMBER_EVENT if members else 0)
        self.session: str | None = None
        self.seq: int | None = None
        self.ready = False

    def _login(self, token: str) -> dict:
        credentials = {"token": f"QQBot {token}"}
        if self.session and self.seq is not None:
            return {"op": 6, "d": {**credentials, "session_id": self.session, "seq": self.seq}}
        return {
            "op": 2,
            "d": {
                **credentials,
                "intents": self.intents,
                "shard": [0, 1],
                "properties": {"$browser": "kasumi", "$device": "kasumi"},
            },
        }

    def _dispatch(self, frame: dict) -> None:
        if frame.get("t") == "READY":
            data = frame.get("d")
            if not isinstance(data, dict) or not isinstance(data.get("session_id"), str):
                raise QQError("无效的 QQ READY")
            self.session = data["session_id"]
            self.ready = True
            log.info("QQ WebSocket 已就绪")
        elif frame.get("t") == "RESUMED":
            self.ready = True
            log.info("QQ WebSocket 已恢复")
        elif message := decode(
            self.api.config.app_id,
            frame,
            full_groups=self.api.config.full_groups,
            record_all=self.record_all,
            group_file_groups=self.api.config.group_file_groups,
        ):
            if stats := metrics.current.get():
                stats.received += 1
            self.on_message(message)
        elif self.on_event:
            self.on_event(frame)
        if isinstance(frame.get("s"), int):
            self.seq = frame["s"]

    async def _listen(self, ws: ClientConnection, token: str, interval: float) -> None:
        loop = asyncio.get_running_loop()
        due = loop.time() + interval
        login_by = loop.time() + LOGIN_TIMEOUT
        awaiting_ack = False
        while True:
            if not self.ready and loop.time() >= login_by:
                raise QQError("QQ 登录确认超时")
            if loop.time() >= due:
                if awaiting_ack:
                    raise QQError("QQ 心跳确认超时")
                await ws.send(json.dumps({"op": 1, "d": self.seq}))
                awaiting_ack = True
                due = loop.time() + interval
            try:
                async with asyncio.timeout_at(due if self.ready else min(due, login_by)):
                    frame = json.loads(await ws.recv())
            except TimeoutError:
                continue
            if not isinstance(frame, dict):
                raise QQError("无效网关数据")
            match frame.get("op"):
                case 0:
                    self._dispatch(frame)
                    # Resuming a large backlog may precede the RESUMED event.
                    login_by = loop.time() + LOGIN_TIMEOUT
                case 1:
                    await ws.send(json.dumps({"op": 1, "d": self.seq}))
                    awaiting_ack = True
                    due = loop.time() + interval
                case 7:
                    return
                case 9:
                    self.session = self.seq = None
                    self.api.invalidate(token)
                    log.warning("QQ 登录状态失效，将重新登录")
                    return
                case 11:
                    awaiting_ack = False
                    if stats := metrics.current.get():
                        stats.ack = int(time.time())

    async def connect_once(self) -> None:
        self.ready = False
        if stats := metrics.current.get():
            stats.ack = 0
        url = await self.api.gateway()
        async with connect(
            url,
            open_timeout=12,
            close_timeout=3,
            ping_interval=None,
            max_size=QQ_EVENT_BYTES,
            max_queue=2,
        ) as ws:
            async with asyncio.timeout(15):
                interval = heartbeat_seconds(json.loads(await ws.recv()))
            token = await self.api.token()
            await ws.send(json.dumps(self._login(token)))
            try:
                await self._listen(ws, token, interval)
            except ConnectionClosed as exc:
                if exc.rcvd and exc.rcvd.code in {4004, 4007, 4009}:
                    self.session = self.seq = None
                    self.api.invalidate(token)
                raise

    async def run(self) -> None:
        backoff = 1
        while True:
            try:
                await self.connect_once()
            except QQError as exc:
                log.warning("%s", exc)
            except ConnectionClosed as exc:
                log.warning("QQ 连接关闭 %s", exc.rcvd.code if exc.rcvd else "无关闭帧")
            except (OSError, WebSocketException, httpx.HTTPError, ValueError) as exc:
                log.warning("QQ 连接异常 %s", type(exc).__name__)
            if self.ready:
                backoff = 1
            self.ready = False
            delay = backoff + random.random()
            log.info("将在 %.1f 秒后重连 QQ", delay)
            await asyncio.sleep(delay)
            backoff = min(60, backoff * 2)
