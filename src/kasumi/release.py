"""Isolated builds, atomic release links and health-gated rollback for local services."""

import fcntl
import hashlib
import os
import re
import signal
import subprocess
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path


class Failure(Exception):
    pass


class PanelClosed(Failure):
    """Cancellation by the attached terminal, including during a release."""


def run_step(args, *, guard=None, timeout=None, check=False, **options):
    """Keep a slow fetch, build or preflight bounded by its terminal's lifetime."""
    if guard is None:
        return subprocess.run(args, timeout=timeout, check=check, **options)
    guard()
    end = time.monotonic() + timeout if timeout is not None else None
    with subprocess.Popen(args, start_new_session=True, **options) as job:
        try:
            while True:
                guard()
                remaining = end - time.monotonic() if end is not None else 0.25
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(args, timeout)
                try:
                    stdout, stderr = job.communicate(timeout=min(remaining, 0.25))
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if job.poll() is None:
                # Only signal the fresh process group created above. This covers
                # child transports and build tools without trusting a stored PID.
                with suppress(ProcessLookupError):
                    os.killpg(job.pid, signal.SIGTERM)
                try:
                    job.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    with suppress(ProcessLookupError):
                        os.killpg(job.pid, signal.SIGKILL)
                    job.wait()
        result = subprocess.CompletedProcess(args, job.returncode, stdout, stderr)
        if check:
            result.check_returncode()
        return result


def release_name() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]


@contextmanager
def _switch_window():
    """Finish stopping or spawning before acting on terminal cancellation."""
    cancelled = False
    checking = False

    def handle(signum, frame):
        nonlocal cancelled
        if checking:
            raise KeyboardInterrupt
        cancelled = True

    def checkpoint(health_check=None):
        nonlocal checking
        if cancelled:
            raise Failure("终端取消了发布。")
        if health_check:
            checking = True
            try:
                health_check()
            finally:
                checking = False

    with ExitStack() as stack:
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                previous = signal.signal(sig, handle)
                stack.callback(signal.signal, sig, previous)
        yield checkpoint


class Manager:
    def __init__(
        self, home: Path, host, *, directory: str = "service", project: Path | None = None
    ):
        self.root = home / directory
        self.project = project or Path(__file__).resolve().parents[2]
        self.host = host
        self._lock = None
        self.progress = None
        self.guard = None
        self.restore_running = True

    @contextmanager
    def locked(self):
        if self.root.is_symlink():
            raise Failure("发布路径不能是符号链接。")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(self.root / "release.lock", flags, 0o600), "r+b") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Failure("已有发布任务正在执行。") from None
            self._lock = f
            try:
                self.phase("prepare")
                yield
            finally:
                self._lock = None

    def phase(self, name: str):
        """Readers only consider this short status while the release lock is held."""
        if self._lock:
            try:
                self._lock.seek(0)
                self._lock.write(name.encode("ascii"))
                self._lock.truncate()
                self._lock.flush()
            except OSError:
                pass  # The display cannot block recovery.
        if self.progress:
            try:
                self.progress(name)
            except (OSError, Failure):
                self.progress = None

    def version(self, name: str, *, prepared=True) -> Path:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", name):
            raise Failure("版本名仅允许字母、数字、点、短横线和下划线。")
        releases = self.root / "releases"
        path = releases / name
        if releases.is_symlink() or path.is_symlink() or self.root.is_symlink():
            raise Failure("发布路径不能是符号链接。")
        if prepared and not (
            (path / ".complete").is_file()
            and (path / "bin/kasumi").is_file()
            and os.access(path / "bin/kasumi", os.X_OK)
        ):
            raise Failure("该版本未完成构建。")
        return path

    def link(self, name: str) -> Path | None:
        link = self.root / name
        if link.is_symlink():
            path = link.resolve()
            if path != self.version(path.name):
                raise Failure("版本链接指向未受管理的路径。")
            return path
        if link.exists():
            raise Failure("保留已有的非版本文件，请检查发布目录。")
        return None

    def switch(self, name: str, path: Path):
        tmp = self.root / (".link-" + uuid.uuid4().hex)
        tmp.symlink_to(path, target_is_directory=True)
        try:
            os.replace(tmp, self.root / name)
        finally:
            tmp.unlink(missing_ok=True)

    def build(self, name: str, *, checkout: Path | None = None):
        from kasumi.source import digest, record_origin

        self.phase("build")
        build_root = checkout or self.project
        before = digest(build_root)
        dest = self.version(name, prepared=False)
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        dest.mkdir(parents=True, mode=0o700, exist_ok=False)
        env = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(dest)}
        env.pop("VIRTUAL_ENV", None)
        # Source-only updates must invalidate the non-editable local wheel even
        # when neither the distribution version nor pyproject.toml changed.
        run_step(
            [
                "uv",
                "sync",
                "--quiet",
                "--locked",
                "--no-dev",
                "--no-editable",
                "--no-sources",
                # Source inspection rejects hard links, including links into uv's cache.
                "--link-mode",
                "copy",
                "--reinstall-package",
                "kasumi",
            ],
            cwd=build_root,
            check=True,
            guard=self.guard,
            env=env,
        )
        if self.host.command(dest, "--help"):
            raise Failure("新版本无法运行。")
        record_origin(dest, build_root, before, origin=self.project)
        (dest / ".complete").touch(mode=0o600, exist_ok=False)
        print("已构建", dest, flush=True)

    def _config_revision(self):
        # Moving a setting from .env into TOML can keep its effective value
        # identical while making an older, strict parser reject the whole file.
        files = {}
        for path in self.host.config_files():
            try:
                with path.open("rb") as source:
                    files[path] = hashlib.file_digest(source, "sha256").digest()
            except FileNotFoundError:
                files[path] = None
        return files

    def check_versions(self, new: Path, old: Path | None, *, rollback: bool = False):
        """Test the actual executables, including the one required for recovery."""
        revision = self._config_revision()
        targets = [("上一版本" if rollback else "候选版本", new)]
        if old and old != new and self.restore_running:
            targets.append(("当前版本", old))
        for label, version in targets:
            try:
                self.host.check(version)
            except PanelClosed:
                raise
            except (Failure, OSError, subprocess.SubprocessError) as exc:
                reason = str(exc) if isinstance(exc, Failure) else type(exc).__name__
                risk = "，无法保证失败后恢复" if version != new else ""
                raise Failure(
                    f"{label} {version.name} 离线检查失败{risk}，未切换。{reason}"
                ) from exc

        def verify():
            if revision != self._config_revision():
                raise Failure("离线检查期间配置已变更，未切换。请重新检查。")

        verify()
        return verify

    def activate(
        self, name: str, *, rollback: bool = False, restart: bool = False, before_switch=None
    ):
        new = self.version(name)
        old = self.link("current")
        self.link("previous")
        if old == new and not restart:
            raise Failure("该版本已是当前版本。")
        self.phase("check")
        verify_config = self.check_versions(new, old, rollback=rollback)
        self.host.prepare_switch()
        if old:
            self.phase("drain")
            self.host.wait_idle(old, allow_offline=rollback)
            if old != new:
                self.phase("backup")
                self.host.backup(new if rollback else old)
        else:
            self.host.require_stopped(new)
        with _switch_window() as checkpoint:
            if before_switch:
                before_switch()
            verify_config()
            checkpoint()
            self._switch_and_verify(old, new, checkpoint)
        print("已切换并确认 QQ 连接", new.name)

    def _switch_and_verify(self, old: Path | None, new: Path, checkpoint):
        self.phase("switch")
        if old:
            self.host.stop()
        try:
            checkpoint()
            if old != new:
                self.switch("current", new)
            self.host.start(new)
            self.phase("verify")
            checkpoint(lambda: self.host.wait_online(new))
            if old and old != new:
                self.switch("previous", old)
        except (Failure, OSError, subprocess.SubprocessError, KeyboardInterrupt) as original:
            self.phase("recover")
            try:
                if self.link("current") == new:
                    self.host.stop()
                if old:
                    if old != new:
                        self.switch("current", old)
                    if self.restore_running:
                        self.host.start(old)
                        self.host.wait_online(old)
                elif self.link("current") == new:
                    (self.root / "current").unlink()
                    self.host.discard_first_install()
            except PanelClosed:
                raise
            except (Failure, OSError, subprocess.SubprocessError) as recovery:
                raise Failure("升级和恢复均未确认，请检查服务日志、版本链接和备份。") from recovery
            result = "升级失败，已恢复上一版本。" if old else "首次启动失败，已取消本次切换。"
            if old and not self.restore_running:
                result = "启动失败，保留原版本和停服状态。"
            cause = str(original) if isinstance(original, Failure) else type(original).__name__
            raise Failure(f"{result} 原因 · {cause}") from original

    def rollback_target(self) -> Path:
        previous = self.link("previous")
        if not previous:
            raise Failure("没有可用的上一版本。")
        return previous

    def rollback(self):
        self.activate(self.rollback_target().name, rollback=True)
