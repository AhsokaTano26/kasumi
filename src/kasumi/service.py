"""Local service health and graceful shutdown. State contains counters, never prompts or tokens."""

import asyncio
import json
import logging
import os
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

from kasumi.config import Settings

if TYPE_CHECKING:
    from kasumi.channels.gateway import Gateway
    from kasumi.core.engine import Engine

log = logging.getLogger(__name__)


def backup(settings: Settings, destination: Path):
    source = settings.database.resolve(strict=True)
    dest = destination.expanduser().absolute()
    if dest.exists() or dest.is_symlink():
        raise FileExistsError
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".kasumi-") as staging:
        tmp = Path(staging) / "snapshot"
        tmp.touch(mode=0o600, exist_ok=False)
        with (
            closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as reader,
            closing(sqlite3.connect(tmp)) as writer,
        ):
            reader.backup(writer, pages=256)
            if writer.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise sqlite3.DatabaseError
        # Link on the same filesystem. Even a concurrent backup cannot replace a file.
        os.link(tmp, dest)


class Health:
    def __init__(self, settings: Settings):
        self.path = settings.database.parent / f"qq-{settings.qq.app_id}.json"

    def write(self, status: str, *, foreground: int = 0, background: int = 0):
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        payload = {
            "time": int(time.time()),
            "status": status,
            "foreground": foreground,
            "background": background,
        }
        with tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent, delete=False) as f:
            json.dump(payload, f)
        os.replace(f.name, self.path)

    def check(self, idle: bool = False) -> tuple[int, str]:
        try:
            if self.path.is_symlink() or self.path.stat().st_size > 4096:
                raise ValueError
            body = json.loads(self.path.read_text(encoding="utf-8"))
            age = int(time.time()) - body["time"]
            counts = body["foreground"], body["background"]
            if not all(type(v) is int and v >= 0 for v in counts):
                raise ValueError
            if not 0 <= age <= 35 or body["status"] != "ready":
                return 1, "QQ 服务尚未就绪、已断开或心跳过期。"
        except (OSError, TypeError, KeyError, ValueError):
            return 1, "未找到有效的本地健康记录。"
        return (
            3 if idle and any(counts) else 0,
            f"QQ WebSocket 已就绪 · 前台 {counts[0]} · 后台 {counts[1]} · {age} 秒前更新",
        )

    async def watch(self, app: "Engine", gateway: "Gateway"):
        while True:
            workers = app.workers
            pollers = [workers.poller, app.admin.monitor if app.admin else None]
            live = all(task is None or not task.done() for task in pollers)
            state = "ready" if gateway.ready and live else "connecting"
            write = asyncio.create_task(
                asyncio.to_thread(
                    self.write,
                    state,
                    foreground=len(app.tasks),
                    background=len(workers.tasks) + len(workers.notifications),
                )
            )
            try:
                await asyncio.shield(write)
            except asyncio.CancelledError:
                await asyncio.gather(write, return_exceptions=True)
                raise
            except OSError:
                log.warning("更新健康记录失败")
            await asyncio.sleep(5)


async def serve(app: "Engine", gateway: "Gateway"):
    health = Health(app.config)
    health.write("connecting")
    app.start(app.config.qq.app_id)
    watch = asyncio.create_task(health.watch(app, gateway))
    try:
        await gateway.run()
    finally:
        # Stop intake and new background claims. Existing turns retain the HTTP clients
        # until the grace period ends. A cancelled worker yields its lease on close.
        app.workers.closing = True
        if app.admin and app.admin.monitor:
            app.admin.monitor.cancel()
        watch.cancel()
        await asyncio.gather(watch, return_exceptions=True)
        try:
            health.write("stopping")
            async with asyncio.timeout(app.config.service.shutdown_seconds):
                await app.settle()
        except TimeoutError:
            log.warning("收尾等待超时，停止会话任务并归还后台任务")
        finally:
            await app.close()
            health.write("stopped")
