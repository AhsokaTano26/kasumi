"""Build isolated releases. Only explicit activate/rollback commands manage a launchd agent."""

import argparse
import hashlib
import os
import plistlib
import subprocess
import sys
import time
import uuid
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from kasumi.release import Failure, Manager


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
            stderr=subprocess.DEVNULL if args == ("--check",) else None,
            timeout=self.seconds,
        ).returncode

    def config_files(self):
        return self.home / ".env", self.home / "kasumi.toml"

    def check(self, version: Path):
        if self.command(version, "--check"):
            raise Failure("请用该版本执行 --check 核对配置。")

    def prepare_switch(self):
        if self.plist_file.is_symlink() or self.plist_file.exists():
            self._owned()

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
                host.prepare_switch()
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
