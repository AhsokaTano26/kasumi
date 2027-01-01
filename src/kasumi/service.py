"""Local service health and graceful shutdown. State contains counters, never prompts or tokens."""

import asyncio
import json
import logging
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from contextlib import ExitStack, closing, contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from kasumi import metrics, notice
from kasumi.config import ConfigError, Settings

if os.name == "posix":
    import fcntl

if TYPE_CHECKING:
    from kasumi.channels.gateway import Gateway
    from kasumi.core.conversation import Channel, Message, Peer
    from kasumi.core.engine import Engine

log = logging.getLogger(__name__)


def image_worker_env(settings: Settings) -> dict[str, str]:
    """Keep macOS from caching freed, multi-megabyte image upload buffers."""
    if (
        sys.platform == "darwin"
        and settings.qq.images
        and settings.qq.max_image_bytes > 4_000_000
        and "MallocLargeCache" not in os.environ
    ):
        return {"MallocLargeCache": "0"}
    return {}


class Restart:
    """Coalesce requests and let the QQ acknowledgement finish before stopping intake."""

    def __init__(
        self,
        check: Callable[["Peer"], bool],
        stop: Callable[[], None],
        handoff: Callable[[notice.Ticket], subprocess.Popen] | None = None,
    ):
        self.check = check
        self.stop = stop
        self.handoff = handoff
        self.job: subprocess.Popen | None = None
        self.pending = False
        self.requested = False
        self.ticket: notice.Ticket | None = None

    async def request(self, channel: "Channel", message: "Message", *, change: str = "") -> bool:
        if self.pending or self.requested or (self.job and self.job.poll() is None):
            if change:
                await channel.send(message, ["有发布正在进行，请稍后再试。"])
            return False
        if change and not self.handoff:
            return False
        self.pending = True
        try:
            if not await asyncio.to_thread(self.check, message.peer):
                log.warning("重启前检查未通过 %s，保留当前进程", message.log_id)
                await channel.send(message, ["重启前检查没通过，我会先保持在线。"])
                return False
            ticket = notice.Ticket.from_message(message, change=change)
            text = (
                f"收到改码 #{change}，我去修改和检查，通过后自动升级。"
                if change
                else notice.TEXT["starting"]
            )
            receipts = await channel.send(message, [text])
            if not receipts or not receipts[0].id:
                log.warning("未收到重启提示的 QQ 回执 %s，保留当前进程", message.log_id)
                return False
            if self.handoff:
                try:
                    self.job = self.handoff(ticket)
                    log.info("已确认重启请求 %s，开始检查更新", message.log_id)
                except (OSError, subprocess.SubprocessError):
                    log.warning("无法启动更新检查，保留当前进程")
                    if ticket.peer.group or change:
                        await channel.send(
                            replace(message, seq=ticket.seq), [notice.TEXT["failed"]]
                        )
                    return False
                return True
            self.ticket = ticket
            self.requested = True
            log.info("已确认重启请求 %s，开始收尾", message.log_id)
            self.stop()
            return True
        finally:
            self.pending = False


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


LAUNCH_ENV = "_KASUMI_LAUNCH_ID"
PANEL_ENV = "_KASUMI_PANEL_ID"
HEARTBEAT_SECONDS = 5
CONTROL_INTERVAL = 0.25


@contextmanager
def instance_lock(path: Path):
    """The last open descriptor releases the lock, including across a managed exec."""
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags, 0o600), "r+b") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ConfigError("QQ 服务锁文件无效。")
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        identity = uuid.uuid4().hex
        f.truncate(0)
        f.write(identity.encode("ascii"))
        f.flush()
        yield identity, f.fileno()


def active_id(path: Path) -> str | None:
    """A stale unlocked file never identifies a running process."""
    if os.name != "posix":
        raise ConfigError("当前平台不支持 QQ 服务锁检查。")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ConfigError("QQ 服务锁文件无效。")
        try:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return f.read(33).decode("ascii", errors="replace")
        return None


class Health:
    def __init__(self, settings: Settings):
        self.path = settings.database.parent / f"qq-{settings.qq.app_id}.json"
        self.lock = self.path.with_suffix(".lock")
        self.instance = ""
        self.stats = metrics.Counters()
        self.launch = os.environ.get(LAUNCH_ENV, "")
        self.panel = os.environ.get(PANEL_ENV, "") if self.launch else ""
        if self.panel and not re.fullmatch("[a-f0-9]{32}", self.panel):
            raise ConfigError("终端面板标识无效。")
        if self.launch and not re.fullmatch("[a-f0-9]{32}", self.launch):
            raise ConfigError("后台服务标识无效。")

    @contextmanager
    def exclusive(self):
        """Keep one gateway per AppID and state directory, including during shutdown."""
        if os.name != "posix":
            yield
            return
        with ExitStack() as stack:
            try:
                self.instance, _ = stack.enter_context(instance_lock(self.lock))
            except BlockingIOError:
                raise ConfigError("该状态目录已有相同 AppID 的 QQ 服务在运行。") from None
            yield

    def active_instance(self) -> str | None:
        return active_id(self.lock)

    def write(self, status: str, *, foreground: int = 0, background: int = 0):
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        payload = {
            "instance": self.instance,
            "launch": self.launch,
            "time": int(time.time()),
            "status": status,
            "foreground": foreground,
            "background": background,
            "stats": self.stats.snapshot(),
        }
        fd, tmp = tempfile.mkstemp(dir=self.path.parent)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(payload, f)
            os.replace(tmp, self.path)
        finally:
            Path(tmp).unlink(missing_ok=True)

    def write_shutdown(self, status: str):
        try:
            self.write(status)
        except OSError:
            log.warning("停服时更新健康记录失败")

    def _read(self) -> dict:
        if self.path.is_symlink() or self.path.stat().st_size > 4096:
            raise ValueError
        body = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(body, dict):
            raise ValueError
        return body

    def matches(self, launch: str) -> bool:
        try:
            body = self._read()
            return bool(
                launch
                and body.get("launch") == launch
                and body["instance"]
                and body["instance"] == self.active_instance()
            )
        except (OSError, KeyError, ValueError):
            return False

    def stopped(self) -> bool:
        try:
            return self._read().get("status") == "stopped" and self.active_instance() is None
        except (OSError, ValueError):
            return False

    def snapshot(self, launch: str | None = None) -> dict:
        """Never render stale records or free-form content from the state directory."""
        try:
            body = self._read()
            fields = ("time", "foreground", "background")
            if (
                (launch is not None and body.get("launch") != launch)
                or not body["instance"]
                or body["instance"] != self.active_instance()
                or body["status"] not in ("ready", "connecting", "stopping")
                or any(type(body[k]) is not int or not 0 <= body[k] < 10**16 for k in fields)
                or not 0 <= int(time.time()) - body["time"] <= 35
            ):
                return {}
            data = body.get("stats", {})
            stats = (
                {
                    key: value
                    for key, value in data.items()
                    if key in metrics.FIELDS and type(value) is int and 0 <= value < 10**16
                }
                if isinstance(data, dict)
                else {}
            )
            return {key: body[key] for key in fields} | {"status": body["status"], "stats": stats}
        except (OSError, KeyError, ValueError):
            return {}

    def check(self, idle: bool = False, *, launch: str | None = None) -> tuple[int, str]:
        try:
            body = self._read()
            if launch is not None and (not launch or body.get("launch") != launch):
                return 1, "QQ 心跳与本次后台启动不匹配。"
            if type(body["time"]) is not int:
                raise ValueError
            age = int(time.time()) - body["time"]
            counts = body["foreground"], body["background"]
            if not all(type(v) is int and v >= 0 for v in counts):
                raise ValueError
            if not 0 <= age <= 35 or body["status"] != "ready":
                return 1, "QQ 服务尚未就绪、已断开或心跳过期。"
            if os.name == "posix":
                instance = self.active_instance()
                if not instance or instance != body["instance"]:
                    return 1, "QQ 服务已退出或心跳属于上一实例。"
        except (OSError, TypeError, KeyError, ValueError):
            return 1, "未找到有效的本地健康记录。"
        return (
            3 if idle and any(counts) else 0,
            f"QQ WebSocket 已就绪 · 前台 {counts[0]} · 后台 {counts[1]} · {age} 秒前更新",
        )

    async def watch(self, app: "Engine", gateway: "Gateway", *, parent: asyncio.Task | None = None):
        root = app.config.home / "background"
        stop = root / f"{self.launch}.stop"
        period = min(HEARTBEAT_SECONDS, 1) if self.panel else HEARTBEAT_SECONDS
        resume = self.instance if self.launch else os.environ.pop(notice.RESUME_ENV, "")
        if not re.fullmatch("[a-f0-9]{32}", resume):
            resume = ""
        while True:
            if app.restart and app.restart.job:
                app.restart.job.poll()
            workers = app.workers
            pollers = [workers.poller, app.admin.monitor if app.admin else None]
            live = all(task is None or not task.done() for task in pollers)
            state = "ready" if gateway.ready and live else "connecting"
            background = len(workers.tasks) + len(workers.notifications)
            if app.admin:
                background += len(app.admin.tasks) + int(app.admin.reviews.lock.locked())
            write = asyncio.create_task(
                asyncio.to_thread(
                    self.write,
                    state,
                    foreground=len(app.tasks),
                    background=background,
                )
            )
            try:
                await asyncio.shield(write)
            except asyncio.CancelledError:
                await asyncio.gather(write, return_exceptions=True)
                raise
            except OSError:
                log.warning("更新健康记录失败")
            if (not self.launch and not resume) or parent is None:
                await asyncio.sleep(HEARTBEAT_SECONDS)
                continue
            # A deployment never signals a PID from a file. Only the matching
            # background process honours the request, including after a QQ restart.
            for _ in range(max(1, int(period / CONTROL_INTERVAL))):
                await asyncio.sleep(CONTROL_INTERVAL)
                try:
                    gone = self.panel and active_id(root / "panel.lock") != self.panel
                except (ConfigError, OSError):
                    gone = True
                if self.launch and (gone or stop.is_file()):
                    parent.cancel()
                    return
                if gateway.ready != (state == "ready"):
                    break
                if resume and state == "ready":
                    if item := notice.claim(app.config, resume):
                        app._spawn(notice.deliver(app.channel, *item))
                    if not self.launch:
                        resume = ""
                        break


async def serve(app: "Engine", gateway: "Gateway", *, health: Health | None = None):
    owned = health is None
    health = health or Health(app.config)
    with health.exclusive() if owned else nullcontext(), metrics.track(health.stats):
        await _serve(app, gateway, health)


async def _serve(app: "Engine", gateway: "Gateway", health: Health):
    health.write("connecting")
    app.start(app.config.qq.app_id)
    outreach = None
    if app.admin and app.config.companion.contact_owner:
        from kasumi.companion import contact

        if contact.owner(app.config):
            outreach = asyncio.create_task(
                contact.run(app, lambda: gateway.ready and not app.workers.closing),
                name="kasumi-owner-contact",
            )
    upkeep = None
    if os.name == "posix" and health.launch and app.config.service.auto_cleanup:
        from kasumi import maintenance

        upkeep = maintenance.start(app.config, health)
    watch = asyncio.create_task(health.watch(app, gateway, parent=asyncio.current_task()))
    try:
        await gateway.run()
    finally:
        # Stop intake and new background claims. Existing turns retain the HTTP clients
        # until the grace period ends. A cancelled worker yields its lease on close.
        app.workers.closing = True
        if app.admin:
            # Let an in-flight decision receive its acknowledgement, but start no new ones.
            app.admin.reviews.stopping.set()
        watch.cancel()
        if outreach:
            outreach.cancel()
            await asyncio.gather(outreach, return_exceptions=True)
        if upkeep:
            upkeep.cancel()
            await asyncio.gather(upkeep, return_exceptions=True)
        await asyncio.gather(watch, return_exceptions=True)
        try:
            health.write_shutdown("stopping")
            async with asyncio.timeout(app.config.service.shutdown_seconds):
                await app.settle()
        except TimeoutError:
            log.warning("收尾等待超时，停止会话任务并归还后台任务")
        finally:
            await app.close()
            health.write_shutdown("stopped")
