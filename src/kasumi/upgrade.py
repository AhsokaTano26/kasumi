"""Short-lived release controller started by a verified QQ owner request."""

import os
import subprocess
import sys
import time
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from kasumi import notice, source
from kasumi.config import ConfigError, load
from kasumi.daemon import Daemon
from kasumi.release import Failure, Manager, release_name
from kasumi.service import LAUNCH_ENV, PANEL_ENV


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    config: str | None
    instance: str = Field(pattern=r"^[a-f0-9]{32}$")
    ticket: notice.Ticket


def spawn(config: Path | None, instance: str, ticket: notice.Ticket) -> subprocess.Popen:
    # The original worker keeps serving while we check/build. Never pass its lock,
    # arbitrary QQ content, or reply metadata on the command line.
    request = Request(config=str(config) if config else None, instance=instance, ticket=ticket)
    payload = request.model_dump_json().encode()
    process = subprocess.Popen(
        [sys.executable, "-I", "-m", "kasumi.upgrade"],
        stdin=subprocess.PIPE,
        close_fds=True,
        start_new_session=True,
    )
    with process.stdin as pipe:
        pipe.write(payload)
    return process


def _confirm(host: Daemon, ticket: notice.Ticket, result: notice.Result):
    if not (ticket.peer.group or ticket.change):
        return
    try:
        launch = host.running()
        target = host.health.active_instance()
        if (
            launch
            and target
            and host.health.check(launch=launch)[0] == 0
            and (result == "failed" or (host.verified and launch == host.launch))
        ):
            notice.publish(host.settings, target, ticket, result)
    except (OSError, Failure, ConfigError):
        print("未能转交重启结果，保留已确认的版本。", flush=True)


def apply(host: Daemon, launch: str, instance: str, version: Path, ticket: notice.Ticket):
    manager = Manager(host.settings.home.resolve(), host, directory="background")
    manager.guard = host.check_panel if host.panel else None

    def verify():
        host.check_panel()
        current = load(host.config)
        if (
            not launch
            or host.guard() != launch
            or host.health.active_instance() != instance
            or manager.link("current") != version
            or not ticket.allowed(current)
            or current.home.resolve() != host.settings.home.resolve()
            or current.database.resolve() != host.settings.database.resolve()
        ):
            raise Failure("重启请求与当前实例或权限不匹配。")

    with manager.locked():
        verify()
        try:
            manager.phase("source")
            manager.project, installed = source.read_origin(version)
            if ticket.change:
                from kasumi.editing.deploy import deploy

                deploy(manager, ticket, installed, verify)
            else:
                print("重启检查 ·", source.sync(manager.project, guard=manager.guard), flush=True)
                changed = source.digest(manager.project) != installed
                name = release_name() if changed else version.name
                if changed:
                    print("源码已变化，正在构建独立版本", name, flush=True)
                    manager.build(name)
                else:
                    print("源码未变化，复用当前版本", name, flush=True)
                verify()
                manager.activate(name, restart=not changed)
        except (Failure, OSError, ConfigError, subprocess.SubprocessError):
            if host.running() == launch:
                _confirm(host, ticket, "failed")
            elif manager.link("current") == version and host.verified:
                _confirm(host, ticket, "recovered")
            raise
        _confirm(host, ticket, "ready")


def main() -> int:
    try:
        launch = os.environ.pop(LAUNCH_ENV, "")
        request = Request.model_validate_json(sys.stdin.buffer.read(16384))
        if not 0 <= int(time.time()) - request.ticket.issued <= 60:
            raise Failure("重启请求已过期。")
        config = Path(request.config) if request.config else None
        host = Daemon(load(config), config, 120)
        host.panel = os.environ.pop(PANEL_ENV, "")
        apply(host, launch, request.instance, Path(sys.prefix).resolve(), request.ticket)
        return 0
    except Failure as exc:
        print("重启检查失败 ·", exc, flush=True)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"重启检查失败（{type(exc).__name__}）", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
