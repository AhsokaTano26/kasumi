"""Bind retention to the upgrade that started this exact QQ worker."""

import asyncio
import fcntl
import logging
import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from kasumi import retention
from kasumi.config import Settings
from kasumi.release import Failure, Manager, release_name
from kasumi.service import Health, active_id

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Activation:
    current: Path
    previous_before: Path | None
    lock: tuple[int, int]

    @property
    def root(self) -> Path:
        return self.current.parent.parent


def witness(cfg: Settings, health: Health) -> Activation | None:
    """Sample *before* this worker can publish a ready heartbeat.

    A legacy controller already writes switch/verify under flock. It replaces
    previous only after the new worker stays online for the stability window.
    """
    if not cfg.service.auto_cleanup or not health.launch:
        return None
    manager = Manager(cfg.home.resolve(), None, directory="background")
    root = manager.root
    lock = root / "release.lock"
    info = retention.private_file(lock)
    if (
        not info
        or active_id(lock) not in ("switch", "verify")
        or active_id(root / "worker.lock") != health.launch
    ):
        return None
    current = manager.link("current")
    previous = manager.link("previous")
    if not current or current != Path(sys.prefix).resolve() or current == previous:
        return None  # A manual rollback starts the version still linked as previous.
    return Activation(current, previous, (info.st_dev, info.st_ino))


def _rotate(root: Path, descriptors: tuple[int, ...] = (1, 2)) -> bool:
    """Cut over our two append-only log descriptors. Never truncate a live file."""
    path = root / "kasumi.log"
    info = retention.private_file(path)
    if not info or info.st_size < retention.LOG_BYTES or not descriptors:
        return False
    for fd in descriptors:
        if (
            not os.path.samestat(info, os.fstat(fd))
            or not fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_APPEND
        ):
            return False
    folder = root / "log-history"
    folder.mkdir(mode=0o700, exist_ok=True)
    if not retention.private_folder(folder):
        return False
    archive = folder / ("kasumi-" + release_name() + ".log")
    new, name = tempfile.mkstemp(dir=root, prefix=".new-log-")
    try:
        fcntl.fcntl(new, fcntl.F_SETFL, fcntl.fcntl(new, fcntl.F_GETFL) | os.O_APPEND)
        if not os.path.samestat(info, path.lstat()):
            return False
        os.link(path, archive, follow_symlinks=False)
        try:
            if not os.path.samestat(info, archive.lstat()):
                raise Failure("日志文件已改变。")
            os.replace(name, path)
        except BaseException:
            archive.unlink(missing_ok=True)
            raise
        for fd in descriptors:
            os.dup2(new, fd)
    finally:
        os.close(new)
        Path(name).unlink(missing_ok=True)
    return True


def maintain_logs(root: Path, descriptors: tuple[int, ...] = (1, 2)) -> None:
    if _rotate(root, descriptors):
        for entry in retention.archives(root)[retention.LOG_FILES :]:
            if entry.unchanged() and retention.private_file(entry.path):
                entry.path.unlink()
        log.info("后台日志已轮转，保留最近 %d 卷归档", retention.LOG_FILES)


def finish(
    cfg: Settings, health: Health, seen: Activation, *, logs_only: bool = False
) -> bool | None:
    """None only while the original release transaction still holds the lock."""
    root = seen.root
    path = root / "release.lock"
    if not cfg.service.auto_cleanup or root != cfg.home.resolve() / "background":
        return False
    if not retention.private_folder(root) or not retention.private_file(path):
        return False
    with os.fdopen(os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK), "r+b") as lock:
        info = os.fstat(lock.fileno())
        if (info.st_dev, info.st_ino) != seen.lock:
            return False
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        if not logs_only and lock.read(32) != b"verify":
            return False
        if (
            not os.path.samestat(path.lstat(), info)
            or active_id(root / "worker.lock") != health.launch
            or health.active_instance() != health.instance
            or health.check(launch=health.launch)[0] != 0
            or (health.panel and active_id(root / "panel.lock") != health.panel)
            or (root / f"{health.launch}.stop").exists()
        ):
            return False
        manager = Manager(root.parent, None, directory="background")
        current, previous = manager.link("current"), manager.link("previous")
        if (
            current != seen.current
            or not previous
            or previous == seen.previous_before
            or current == previous
        ):
            return False  # First install, ordinary restart, or recovery.
        if not logs_only:
            if (current / ".complete").stat().st_mtime_ns < (
                previous / ".complete"
            ).stat().st_mtime_ns:
                return False
            lock.seek(0)
            lock.write(b"cleanup")
            lock.truncate()
            lock.flush()
            plan = retention.inventory(cfg)
            if (plan.current, plan.previous) != (current, previous) or health.check(
                launch=health.launch
            )[0]:
                return False
            backups, releases, freed = retention.prune(plan)
            log.info(
                "升级后清理 自动备份=%d 旧版本=%d 释放=%.1f MiB 周快照=%d",
                backups,
                releases,
                freed / 2**20,
                len(plan.weekly),
            )
        maintain_logs(root)
        return True


async def _watch(cfg: Settings, health: Health, seen: Activation):
    try:
        for _ in range(180):
            await asyncio.sleep(1)
            result = await asyncio.to_thread(finish, cfg, health, seen)
            if result is not None:
                break
        else:
            return
        if not result:
            return
        # Continued operation only rotates logs. Never run retention a second
        # time based on the same upgrade or turn a failed switch into a success.
        while True:
            await asyncio.sleep(300)
            info = retention.private_file(seen.root / "kasumi.log")
            if info and info.st_size >= retention.LOG_BYTES:
                await asyncio.to_thread(finish, cfg, health, seen, logs_only=True)
    except Exception as exc:
        log.warning("跳过剩余存储维护，QQ 继续运行 类型=%s", type(exc).__name__)


def start(cfg: Settings, health: Health) -> asyncio.Task | None:
    try:
        if seen := witness(cfg, health):
            return asyncio.create_task(_watch(cfg, health, seen))
    except Exception as exc:
        log.warning("无法确认本次升级，跳过存储维护 类型=%s", type(exc).__name__)
    return None
