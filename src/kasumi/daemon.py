"""One-shot release controller. Only the detached QQ process stays resident."""

import os
import re
import sqlite3
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path

from kasumi.config import Settings
from kasumi.release import Failure, Manager
from kasumi.service import LAUNCH_ENV, Health, active_id, backup, instance_lock

STABILITY_SECONDS = 6
POLL_SECONDS = 0.25


class Daemon:
    def __init__(
        self, settings: Settings, config: Path | None, seconds: int, level: str | None = None
    ):
        self.settings = settings
        self.config = config
        self.seconds = seconds
        self.level = level
        self.root = settings.home.resolve() / "background"
        self.log = self.root / "kasumi.log"
        self.lock = self.root / "worker.lock"
        self.health = Health(settings)
        self.process: subprocess.Popen | None = None
        self.launch = ""
        self.verified = False

    def running(self) -> str | None:
        if self.root.is_symlink():
            raise Failure("后台服务目录不能是符号链接。")
        launch = active_id(self.lock)
        if launch is not None and not re.fullmatch("[a-f0-9]{32}", launch):
            raise Failure("后台服务标识无效。")
        return launch

    def guard(self) -> str | None:
        launch = self.running()
        if launch:
            if not self.health.matches(launch):
                raise Failure("后台进程与当前 QQ 配置或状态库不匹配，请检查原启动目录。")
        elif self.health.active_instance() is not None:
            raise Failure("已有独立 QQ 实例，不能接管。请先在原终端按 Ctrl+C 或停止原服务。")
        return launch

    def argv(self, version: Path, *args: str) -> list[str]:
        options = ["--config", str(self.config)] if self.config else []
        return [str(version / "bin/kasumi"), *options, *args]

    def env(self, version: Path) -> dict[str, str]:
        # Use the source command's cwd and .env, never its editable Python installation.
        env = os.environ.copy()
        for key in ("PYTHONPATH", "PYTHONHOME", "UV_PROJECT_ENVIRONMENT", LAUNCH_ENV):
            env.pop(key, None)
        env.update(
            VIRTUAL_ENV=str(version), PYTHONSAFEPATH="1", PYTHONNOUSERSITE="1", PYTHONUNBUFFERED="1"
        )
        env["PATH"] = str(version / "bin") + os.pathsep + env.get("PATH", os.defpath)
        if self.level:
            env["KASUMI_LOG_LEVEL"] = self.level
        return env

    def command(self, version: Path, *args: str) -> int:
        return subprocess.run(
            self.argv(version, *args),
            env=self.env(version),
            timeout=self.seconds,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode

    def check(self, version: Path):
        if self.command(version, "--check"):
            raise Failure("候选版本离线配置检查失败，未切换。")
        with self._open_log():
            pass

    def _open_log(self):
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            fd = os.open(self.log, flags, 0o600)
        except OSError as exc:
            raise Failure("无法安全打开后台服务日志。") from exc
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o077:
            os.close(fd)
            raise Failure("后台日志需为私有普通文件，权限 600。")
        return os.fdopen(fd, "ab")

    def require_stopped(self, version: Path):
        if self.guard():
            raise Failure("已存在后台进程，缺少当前版本链接。")
        # A first deployment often inherits the foreground run's database.
        if self.settings.database.exists():
            self.backup(version)

    def wait_idle(self, version: Path, *, allow_offline: bool = False):
        launch = self.guard()
        if not launch:
            return
        print("正在等待当前版本的任务完成", version.name, flush=True)
        until = time.monotonic() + self.seconds
        while time.monotonic() < until:
            result, _ = self.health.check(idle=True, launch=launch)
            if result == 0 or (allow_offline and result == 1):
                return
            if result != 3:
                raise Failure("旧版本未就绪，未切换。")
            time.sleep(POLL_SECONDS)
        raise Failure("旧版本仍有任务，未切换。")

    def backup(self, version: Path):
        name = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8] + ".sqlite3"
        folder = self.settings.home / "backups"
        if folder.is_symlink():
            raise Failure("备份目录不能是符号链接。")
        try:
            backup(self.settings, folder / name)
        except (OSError, sqlite3.Error) as exc:
            raise Failure("数据库备份失败，未切换。") from exc
        print("数据库备份已校验", folder / name, flush=True)

    def start(self, version: Path):
        if self.guard():
            raise Failure("旧进程尚未退出。")
        with self._open_log() as stream, instance_lock(self.lock) as (launch, fd):
            # The gateway retains this descriptor after the controller exits and
            # across a requested exec. A stale PID is never used to stop a process.
            self.process = subprocess.Popen(
                self.argv(version, "run"),
                env={**self.env(version), LAUNCH_ENV: launch},
                pass_fds=(fd,),
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=stream,
                stderr=subprocess.STDOUT,
            )
            self.launch = launch
            self.verified = False

    def wait_online(self, version: Path):
        print(f"等待 {version.name} 的 QQ 连接就绪并持续更新心跳", flush=True)
        until = time.monotonic() + self.seconds
        stable_at = None
        instance = None
        first_heartbeat = None
        while True:
            if self.process.poll() is not None or self.running() != self.launch:
                raise Failure("新进程提前退出。")
            status, _ = self.health.check(launch=self.launch)
            now = time.monotonic()
            if stable_at is not None:
                if status or self.health.active_instance() != instance:
                    raise Failure("新进程在稳定期断开或重启。")
                if now >= stable_at:
                    if self.health.path.stat().st_mtime_ns == first_heartbeat:
                        raise Failure("新进程在稳定期没有继续更新心跳。")
                    self.verified = True
                    return
            elif status == 0:
                instance = self.health.active_instance()
                first_heartbeat = self.health.path.stat().st_mtime_ns
                stable_at = now + STABILITY_SECONDS
            elif now >= until:
                raise Failure("等待 QQ WebSocket 就绪超时。")
            time.sleep(POLL_SECONDS)

    def stop(self):
        launch = self.running()
        if not launch:
            if self.process is not None:
                self.process.poll()
            return
        if launch != self.launch:
            self.guard()
        # Only the unverified candidate started by this controller may need
        # forced cleanup, e.g. a hang before the event loop starts. Never signal
        # an old deployment or a PID read back from disk.
        candidate = self.process if launch == self.launch and not self.verified else None
        request = self.root / f"{launch}.stop"
        request.touch(mode=0o600, exist_ok=False)
        try:
            grace = max(self.seconds, self.settings.service.shutdown_seconds + 10)
            if candidate and self.health.check(idle=True, launch=launch)[0] != 3:
                grace = min(self.seconds, 5)
            until = time.monotonic() + grace
            while self.running() == launch:
                if self.process is not None:
                    self.process.poll()
                if time.monotonic() >= until:
                    if not candidate or candidate.poll() is not None:
                        raise Failure("后台服务尚未停止，未启动其他进程。")
                    candidate.terminate()
                    try:
                        candidate.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        candidate.kill()
                        candidate.wait(timeout=5)
                    break
                time.sleep(POLL_SECONDS)
            if self.process is not None:
                self.process.poll()
            if self.health.active_instance() is not None:
                raise Failure("QQ 网关锁尚未释放，未启动其他进程。")
        finally:
            request.unlink(missing_ok=True)

    def discard_first_install(self):
        # No system service was registered. Preserve the log for diagnostics.
        pass


def execute(settings: Settings, args) -> int:
    host = Daemon(settings, args.config, args.timeout, getattr(args, "log_level", None))
    manager = Manager(settings.home.resolve(), host, directory="background")
    try:
        if args.action == "status":
            for key, title in (("current", "当前版本"), ("previous", "上一版本")):
                version = manager.link(key)
                print(title, version.name if version else "无")
            print("后台日志", host.log)
            if not (launch := host.running()):
                print(
                    "后台服务未运行。"
                    if host.health.active_instance() is None
                    else "有独立 QQ 实例运行中，未接管。"
                )
                return 1
            code, detail = host.health.check(launch=launch)
            print(detail)
            return code
        with manager.locked():
            launch = host.guard()
            if args.action == "down":
                if launch:
                    host.stop()
                print("后台服务已停止。" if launch else "后台服务未运行。")
            elif args.action == "rollback":
                manager.rollback()
            else:
                if not (manager.project / "uv.lock").is_file():
                    raise Failure(
                        "启动或更新需要在 Kasumi 源码仓库使用 uv run --locked kasumi up。"
                    )
                name = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
                print("正在构建独立版本", name, flush=True)
                manager.build(name)
                manager.activate(name)
            print("后台日志", host.log)
        return 0
    except Failure as exc:
        print(f"Kasumi: {exc}", file=sys.stderr)
    except (OSError, subprocess.SubprocessError) as exc:
        print(
            f"后台服务操作失败（{type(exc).__name__}），请检查构建环境和目录权限。", file=sys.stderr
        )
    if host.log.is_file() and not host.log.is_symlink():
        print("后台日志", host.log, file=sys.stderr)
    return 1
