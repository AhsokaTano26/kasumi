"""Manage isolated QQ releases, either attached to the terminal or detached."""

import io
import os
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stdout
from pathlib import Path

from kasumi.config import Settings, config_files
from kasumi.dashboard import Screen
from kasumi.metrics import cache_cost_label, cache_label
from kasumi.release import Failure, Manager, PanelClosed, release_name, run_step
from kasumi.service import (
    LAUNCH_ENV,
    PANEL_ENV,
    Health,
    active_id,
    backup,
    image_worker_env,
    instance_lock,
)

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
        self.panel = ""
        self.attach_version = ""

    def check_panel(self):
        if self.panel and active_id(self.root / "panel.lock") != self.panel:
            raise PanelClosed("前台面板已退出，取消启动。")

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
        for key in ("PYTHONPATH", "PYTHONHOME", "UV_PROJECT_ENVIRONMENT", LAUNCH_ENV, PANEL_ENV):
            env.pop(key, None)
        # An older release can have a different default during rollback.
        env["KASUMI_HOME"] = str(self.settings.home.absolute())
        env.update(
            VIRTUAL_ENV=str(version), PYTHONSAFEPATH="1", PYTHONNOUSERSITE="1", PYTHONUNBUFFERED="1"
        )
        releases = str(self.root / "releases") + os.sep
        search = env.get("PATH", os.defpath).split(os.pathsep)
        env["PATH"] = os.pathsep.join(
            [str(version / "bin"), *(p for p in search if not p.startswith(releases))]
        )
        if self.level:
            env["KASUMI_LOG_LEVEL"] = self.level
        return env

    def _probe(self, version: Path, *args: str) -> subprocess.CompletedProcess:
        return run_step(
            self.argv(version, *args),
            guard=self.check_panel if self.panel else None,
            env=self.env(version),
            timeout=self.seconds,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

    def command(self, version: Path, *args: str) -> int:
        return self._probe(version, *args).returncode

    def config_files(self) -> tuple[Path, ...]:
        return config_files(self.config)

    def check(self, version: Path):
        result = self._probe(version, "--check")
        if result.returncode:
            # Older strict parsers report the dotted path. Only repeat names in
            # our schema, never arbitrary validation messages, IDs or values.
            fields = set()
            for section, name in re.findall(
                r"^([a-z_]+)\.([a-z_0-9]+): Extra inputs are not permitted$",
                result.stderr.decode("utf-8", "replace"),
                re.MULTILINE,
            ):
                if section in Settings.model_fields and name in getattr(
                    type(getattr(self.settings, section)), "model_fields", {}
                ):
                    fields.add(f"{section}.{name}")
            if fields:
                raise Failure("不支持配置项 " + "、".join(sorted(fields)) + "。")
            raise Failure("请用该版本执行 --check 核对配置。")

    def prepare_switch(self):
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
            self.check_panel()
            result, _ = self.health.check(idle=True, launch=launch)
            if result == 0 or (allow_offline and result == 1):
                return
            if result != 3:
                raise Failure("旧版本未就绪，未切换。")
            time.sleep(POLL_SECONDS)
        raise Failure("旧版本仍有任务，未切换。")

    def backup(self, version: Path):
        name = release_name() + ".sqlite3"
        folder = self.settings.home / "backups"
        if folder.is_symlink():
            raise Failure("备份目录不能是符号链接。")
        try:
            backup(self.settings, folder / name)
        except (OSError, sqlite3.Error) as exc:
            raise Failure("数据库备份失败，未切换。") from exc
        if self.settings.service.auto_cleanup:
            from kasumi.retention import record_backup

            record_backup(self.root, folder / name)
        print("数据库备份已校验", folder / name, flush=True)

    def start(self, version: Path):
        if self.guard():
            raise Failure("旧进程尚未退出。")
        env = self.env(version)
        env.update(image_worker_env(self.settings))
        # A failed first attachment must restore the existing detached service
        # without tying it to the terminal that failed to update it.
        if self.panel and (not self.attach_version or self.attach_version == version.name):
            self.check_panel()
            env[PANEL_ENV] = self.panel
        with self._open_log() as stream, instance_lock(self.lock) as (launch, fd):
            # The gateway retains this descriptor after the controller exits and
            # across a requested exec. A stale PID is never used to stop a process.
            self.process = subprocess.Popen(
                self.argv(version, "run"),
                env={**env, LAUNCH_ENV: launch},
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
            self.check_panel()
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


class Foreground:
    def __init__(self, host: Daemon, manager: Manager):
        self.host, self.manager = host, manager
        self.screen = Screen(sys.stdout, log=host.log)
        self.attached = False

    def draw(self, phase: str | None):
        launch = self.host.running()
        current = self.manager.link("current")
        previous = self.manager.link("previous")
        self.screen.draw(
            self.host.health.snapshot(launch) if launch else {},
            current.name if current else "",
            previous.name if previous else "",
            phase,
        )

    @contextmanager
    def lifetime(self):
        def interrupt(signum, frame):
            raise KeyboardInterrupt

        with (
            instance_lock(self.host.root / "panel.lock") as (token, fd),
            ExitStack() as signals,
            self.screen,
        ):
            self.host.panel = token
            self.manager.progress = self.draw
            self.manager.guard = self.host.check_panel
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                signals.callback(signal.signal, sig, signal.signal(sig, interrupt))
            try:
                yield
            except KeyboardInterrupt:
                if not self.attached:
                    raise
            finally:
                self.manager.progress = None
                if self.attached:
                    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                        signal.signal(sig, signal.SIG_IGN)
                    self.shutdown(fd)
        if self.attached:
            print("Kasumi 已停止。", flush=True)

    def shutdown(self, fd: int):
        # Invalidate the lifetime token while keeping the lock exclusive. Workers
        # and any in-flight upgrade immediately see that this terminal is closing.
        os.ftruncate(fd, 0)
        try:
            self.draw("stop")
        except (OSError, Failure):
            pass
        until = time.monotonic() + max(
            self.host.seconds, self.host.settings.service.shutdown_seconds + 10
        )
        while active_id(self.host.root / "release.lock") is not None:
            if time.monotonic() >= until:
                raise Failure("仍在等待当前发布任务退出，请检查服务日志。")
            time.sleep(POLL_SECONDS)
        with self.manager.locked():
            self.host.stop()

    def follow(self) -> int:
        while True:
            if self.host.process is not None:
                self.host.process.poll()
            phase = active_id(self.host.root / "release.lock")
            if phase is None and not self.host.running():
                # The worker lock is intentionally free mid-upgrade.
                if active_id(self.host.root / "release.lock") is None:
                    return 0 if self.host.health.stopped() else 1
                continue
            self.draw(phase)
            time.sleep(POLL_SECONDS)


def execute(settings: Settings, args) -> int:
    host = Daemon(settings, args.config, args.timeout, getattr(args, "log_level", None))
    manager = Manager(settings.home.resolve(), host, directory="background")
    try:
        if args.action == "rollback" and getattr(args, "check", False):
            if active_id(host.root / "release.lock") is not None:
                raise Failure("已有发布任务正在执行，请稍后重新检查。")
            previous = manager.rollback_target()
            current = manager.link("current")
            if not current or current == previous:
                raise Failure("缺少独立的当前版本和上一版本。")
            manager.check_versions(previous, current, rollback=True)
            if manager.link("current") != current or manager.link("previous") != previous:
                raise Failure("检查期间版本已切换，请重新检查。")
            print(f"回滚配置检查通过 · 当前版本 {current.name} · 上一版本 {previous.name}")
            return 0
        if args.action == "status":
            for key, title in (("current", "当前版本"), ("previous", "上一版本")):
                version = manager.link(key)
                print(title, version.name if version else "无")
            print("后台日志", host.log)
            print("数据库", settings.database)
            if not (launch := host.running()):
                print(
                    "后台服务未运行。"
                    if host.health.active_instance() is None
                    else "有独立 QQ 实例运行中，未接管。"
                )
                return 1
            code, detail = host.health.check(launch=launch)
            print(detail)
            if stats := host.health.snapshot(launch).get("stats"):
                print(cache_label(stats))
                if cost := cache_cost_label(stats):
                    print(cost)
            return code
        panel = None
        with ExitStack() as lifetime:
            with manager.locked():
                launch = host.guard()
                manager.restore_running = bool(launch)
                owner = active_id(host.root / "panel.lock")
                if args.action == "down":
                    manager.phase("stop")
                    if launch:
                        host.stop()
                    print("后台服务已停止。" if launch else "后台服务未运行。")
                elif args.action == "rollback":
                    if owner == "":
                        raise Failure("前台面板正在停止。")
                    host.panel = owner or ""
                    manager.rollback()
                else:
                    if owner is not None:
                        raise Failure("已有前台面板，请在原终端按 Ctrl+C 停止，或由主人请求重启。")
                    if not (manager.project / "uv.lock").is_file():
                        raise Failure(
                            "启动或更新需要在 Kasumi 源码仓库使用 uv run --locked kasumi up。"
                        )
                    name = release_name()
                    if not args.detach:
                        panel = Foreground(host, manager)
                        lifetime.enter_context(panel.lifetime())
                        host.attach_version = name
                    with redirect_stdout(io.StringIO()) if panel else nullcontext():
                        print("正在构建独立版本", name, flush=True)
                        manager.build(name)
                        manager.activate(name)
                        if panel:
                            panel.attached = True
                if not panel:
                    print("后台日志", host.log)
            if panel:
                return panel.follow()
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
