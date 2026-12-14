"""Isolated builds, atomic release links and health-gated rollback for local services."""

import fcntl
import os
import re
import subprocess
import uuid
from contextlib import contextmanager
from pathlib import Path


class Failure(Exception):
    pass


class Manager:
    def __init__(
        self, home: Path, host, *, directory: str = "service", project: Path | None = None
    ):
        self.root = home / directory
        self.project = project or Path(__file__).resolve().parents[2]
        self.host = host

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
            yield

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

    def build(self, name: str):
        dest = self.version(name, prepared=False)
        dest.mkdir(parents=True, mode=0o700, exist_ok=False)
        env = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(dest)}
        env.pop("VIRTUAL_ENV", None)
        subprocess.run(
            ["uv", "sync", "--locked", "--no-dev", "--no-editable", "--no-sources"],
            cwd=self.project,
            check=True,
            env=env,
        )
        if self.host.command(dest, "--help"):
            raise Failure("新版本无法运行。")
        (dest / ".complete").touch(mode=0o600, exist_ok=False)
        print("已构建", dest)

    def activate(self, name: str, *, rollback: bool = False):
        new = self.version(name)
        old = self.link("current")
        self.link("previous")
        if old == new:
            raise Failure("该版本已是当前版本。")
        self.host.check(new)
        if old:
            self.host.wait_idle(old, allow_offline=rollback)
            self.host.backup(new if rollback else old)
            self.host.stop()
        else:
            self.host.require_stopped(new)
        try:
            self.switch("current", new)
            self.host.start(new)
            self.host.wait_online(new)
            if old:
                self.switch("previous", old)
        except (Failure, OSError, subprocess.SubprocessError, KeyboardInterrupt) as original:
            try:
                if self.link("current") == new:
                    self.host.stop()
                if old:
                    self.switch("current", old)
                    self.host.start(old)
                    self.host.wait_online(old)
                elif self.link("current") == new:
                    (self.root / "current").unlink()
                    self.host.discard_first_install()
            except (Failure, OSError, subprocess.SubprocessError) as recovery:
                raise Failure("升级和恢复均未确认，请检查服务日志、版本链接和备份。") from recovery
            raise Failure(
                "升级失败，已恢复上一版本。" if old else "首次启动失败，已取消本次切换。"
            ) from original
        print("已切换并确认 QQ 连接", new.name)

    def rollback(self):
        previous = self.link("previous")
        if not previous:
            raise Failure("没有可用的上一版本。")
        self.activate(previous.name, rollback=True)
