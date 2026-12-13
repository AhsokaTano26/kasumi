"""Build isolated releases. Only explicit activate/rollback commands manage a launchd agent."""

import argparse
import fcntl
import hashlib
import os
import plistlib
import re
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]


class Failure(Exception):
    pass


class LaunchAgent:
    def __init__(self, home: Path, seconds: int):
        self.home = home
        self.seconds = seconds
        self.label = "local.kasumi." + hashlib.sha256(str(home).encode()).hexdigest()[:12]
        self.plist_file = Path.home() / "Library/LaunchAgents" / f"{self.label}.plist"
        self.created = False
        self.domain = f"gui/{os.getuid()}"
        self.path = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

    def env(self):
        return {
            "KASUMI_HOME": str(self.home),
            "HOME": str(Path.home()),
            "PATH": self.path,
            "LANG": "en_US.UTF-8",
        }

    def plist(self):
        return plistlib.dumps(
            {
                "Label": self.label,
                "WorkingDirectory": str(self.home),
                "ProgramArguments": [str(self.home / "service/current/bin/kasumi"), "run"],
                "EnvironmentVariables": self.env(),
                "RunAtLoad": True,
                "KeepAlive": True,
                "ThrottleInterval": 15,
                "ExitTimeOut": 100,
                "StandardOutPath": str(self.home / "service/kasumi.log"),
                "StandardErrorPath": str(self.home / "service/kasumi.log"),
            }
        )

    def command(self, version: Path, *args: str) -> int:
        return subprocess.run(
            [str(version / "bin/kasumi"), *args],
            cwd=self.home,
            env=self.env(),
            stdout=subprocess.DEVNULL,
            timeout=self.seconds,
        ).returncode

    def check(self, version: Path):
        if self.plist_file.is_symlink() or self.plist_file.exists():
            self._owned()
        if self.command(version, "--check"):
            raise Failure("新版本离线配置检查失败。")

    def require_stopped(self, version: Path):
        if self.command(version, "health", "--stopped"):
            raise Failure("未能确认本地 QQ 网关已退出，请先检查手动启动的服务。")

    def wait_idle(self, version: Path, *, allow_offline: bool = False):
        until = time.monotonic() + self.seconds
        while time.monotonic() < until:
            result = self.command(version, "health", "--idle")
            if result == 0 or (result == 1 and allow_offline):
                return
            if result != 3:
                raise Failure("旧版本未就绪，请先检查服务状态。")
            time.sleep(2)
        raise Failure("旧版本仍有任务，未切换。")

    def backup(self, version: Path):
        name = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6] + ".sqlite3"
        if self.command(version, "backup", str(self.home / "backups" / name)):
            raise Failure("数据库备份失败，未切换。")

    def wait_online(self, version: Path):
        until = time.monotonic() + self.seconds
        while time.monotonic() < until:
            if self.command(version, "health") == 0:
                return
            time.sleep(2)
        raise Failure("新版本未能连接 QQ。")

    def start(self, version: Path):
        if sys.platform != "darwin":
            raise Failure("启动 launchd 服务需要 macOS。")
        self.plist_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not self.plist_file.exists():
            with self.plist_file.open("xb") as f:
                f.write(self.plist())
            self.created = True
        self._owned()
        subprocess.run(
            ["launchctl", "bootstrap", self.domain, str(self.plist_file)],
            check=True,
            timeout=self.seconds,
        )

    def _owned(self):
        if (
            self.plist_file.is_symlink()
            or not self.plist_file.is_file()
            or self.plist_file.read_bytes() != self.plist()
        ):
            raise Failure("服务描述文件缺失或已修改，保留现状。")

    def discard_first_install(self):
        if self.created:
            self._owned()
            self.plist_file.unlink()

    def stop(self):
        if sys.platform != "darwin":
            raise Failure("停止 launchd 服务需要 macOS。")
        if not self.plist_file.exists() and not self.plist_file.is_symlink():
            raise Failure("服务描述文件缺失，无法安全停止旧服务。")
        self._owned()
        target = self.domain + "/" + self.label
        if not subprocess.run(
            ["launchctl", "print", target], capture_output=True, timeout=10
        ).returncode:
            subprocess.run(
                ["launchctl", "bootout", target], check=True, timeout=max(self.seconds, 105)
            )
        # launchctl may return while the former process is still writing its shutdown state.
        old = self.home / "service/current"
        until = time.monotonic() + max(self.seconds, 105)
        while time.monotonic() < until:
            if (
                self.command(old, "health", "--stopped") == 0
                and subprocess.run(
                    ["launchctl", "print", target], capture_output=True, timeout=10
                ).returncode
            ):
                return
            time.sleep(1)
        raise Failure("旧服务尚未停止。")


class Manager:
    def __init__(self, home: Path, host: LaunchAgent):
        self.root = home / "service"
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
        os.replace(tmp, self.root / name)

    def build(self, name: str):
        dest = self.version(name, prepared=False)
        dest.mkdir(parents=True, mode=0o700, exist_ok=False)
        subprocess.run(
            ["uv", "sync", "--locked", "--no-dev", "--no-editable", "--no-sources"],
            cwd=PROJECT,
            check=True,
            env={**os.environ, "UV_PROJECT_ENVIRONMENT": str(dest)},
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
        if old:
            self.switch("previous", old)
        print("已切换并确认 QQ 连接", new.name)

    def rollback(self):
        previous = self.link("previous")
        if not previous:
            raise Failure("没有可用的上一版本。")
        self.activate(previous.name, rollback=True)


def main():
    parser = argparse.ArgumentParser(description="Kasumi 独立构建与 macOS 服务发布")
    parser.add_argument("--home", type=Path, default=Path.home() / ".kasumi")
    parser.add_argument("--timeout", type=int, default=120)
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("build", "check", "activate", "rollback", "status"):
        target = sub.add_parser(name)
        if name in ("build", "check", "activate"):
            target.add_argument("version")
        if name == "activate":
            target.add_argument("--wake-user")
            target.add_argument("--wake")
    args = parser.parse_args()
    if not 5 <= args.timeout <= 1800:
        parser.error("超时应在 5 至 1800 秒之间。")
    if args.action == "activate" and bool(args.wake_user) != bool(args.wake):
        parser.error("升级后唤醒需同时提供 --wake-user 和 --wake。")
    if args.action in {"activate", "rollback"} and sys.platform != "darwin":
        parser.error("launchd 发布仅在 macOS 上可用。")
    home = args.home.expanduser().resolve()
    host = LaunchAgent(home, args.timeout)
    manager = Manager(home, host)
    try:
        if args.action == "status":
            for key in ("current", "previous"):
                current = manager.link(key)
                print(key, current.name if current else "无")
            print("launchd", host.label)
            return 0
        with manager.locked():
            if args.action == "build":
                manager.build(args.version)
            elif args.action == "check":
                host.check(manager.version(args.version))
                print("离线检查通过。")
            elif args.action == "rollback":
                manager.rollback()
            else:
                manager.activate(args.version)
                if args.wake and host.command(
                    manager.version(args.version), "wake", "--user", args.wake_user, args.wake
                ):
                    raise Failure("新版已上线，后续任务登记失败。")
    except Failure as exc:
        print(exc, file=sys.stderr)
        return 1
    except (OSError, subprocess.SubprocessError) as exc:
        print(
            f"发布失败（{type(exc).__name__}），请检查版本路径、权限与服务日志。", file=sys.stderr
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
