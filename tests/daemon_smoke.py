"""Offline packaging rehearsal. Run with a populated uv cache, outside pytest."""

import json
import os
import pty
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from kasumi.service import active_id

ROOT = Path(__file__).resolve().parents[1]

# Replace the network boundaries only in the disposable source checkout.
STUB = """
import json
import os
import sys
from pathlib import Path
from kasumi.core.conversation import Receipt

async def _offline(self):
    if sys.platform == "darwin":
        assert os.getenv("MallocLargeCache") == "0"
    with Path("started").open("a") as out:
        out.write(VERSION + "\\n")
    if VERSION == "broken":
        raise SystemExit(8)
    self.ready = True
    while True:
        if Path("restart").exists():
            mid = Path("restart").read_text()
            Path("restart").unlink()
            self._dispatch({"op": 0, "t": "GROUP_AT_MESSAGE_CREATE", "s": 1, "d": {
                "id": mid, "group_openid": "group1", "content": "重启一下吧",
                "message_type": 103, "msg_elements": [{"msg_idx": "earlier", "content": "晚上好"}],
                "author": {"member_openid": "alice"},
            }})
        await asyncio.sleep(0.1)

async def _send(self, message, parts):
    with Path("ack").open("a") as out:
        out.write(json.dumps([VERSION, message.peer.group, message.id, message.seq, parts]) + "\\n")
    return [Receipt("delivered-" + message.id + str(message.seq))]

Gateway.run = _offline
QQClient.send = _send
"""


def verify(tmp: Path):
    source = tmp / "source"
    source.mkdir()
    for name in ("README.md", "LICENSE", "pyproject.toml", "uv.lock"):
        shutil.copyfile(ROOT / name, source / name)
    shutil.copytree(
        ROOT / "src", source / "src", ignore=shutil.ignore_patterns("__pycache__", ".env*")
    )
    home = source / ".kasumi"
    links = home / "background"
    gateway = source / "src/kasumi/channels/gateway.py"
    original = gateway.read_text()
    config = source / "override.toml"
    config.write_text(
        '[access]\nowners=["alice"]\n[history]\nrecord_all=true\n[qq]\nmax_image_bytes=10_000_000\n'
    )
    credentials = "QQ_BOT_ID=123\nQQ_BOT_SECRET=offline-only\nOPENAI_API_KEY=offline-only\nKASUMI_AUTO_CLEANUP=true\n"
    (source / ".env").write_text(credentials + "KASUMI_UNLIMITED_USERS=friend-17\n")
    env = {
        k: v
        for k, v in os.environ.items()
        if k in ("HOME", "PATH", "LANG", "UV_CACHE_DIR", "TMPDIR")
    }
    env["UV_OFFLINE"] = "1"
    env["UV_PYTHON"] = sys.executable

    def invoke(action, status=0, *, check=False):
        cmd = ["uv", "run", "--locked", "kasumi", "--config", config.name]
        if check:
            cmd.append("--check")
        cmd.append(action)
        if action == "up":
            cmd.append("--detach")
        result = subprocess.run(
            cmd, cwd=source, env=env, text=True, capture_output=True, timeout=75
        )
        print(action, result.returncode, result.stdout.strip(), flush=True)
        assert result.returncode == status, result.stderr
        return result

    def update(version, target=gateway):
        target.write_text(original + "\nVERSION = " + repr(version) + "\n" + STUB)

    def state():
        return json.loads((home / "state/qq-123.json").read_text())

    def cleaned(count):
        until = time.monotonic() + 12
        while time.monotonic() < until:
            if (links / "kasumi.log").read_text().count(
                "升级后清理 自动备份="
            ) == count and active_id(links / "release.lock") is None:
                return
            time.sleep(0.1)
        raise AssertionError((links / "kasumi.log").read_text()[-1500:])

    def started():
        return (source / "started").read_text().splitlines()

    def request(mid, expected, after):
        before = state()
        temp = source / ".trigger"
        temp.write_text(mid)
        temp.replace(source / "restart")
        until = time.monotonic() + 60
        path = source / "ack"
        while time.monotonic() < until:
            replies = (
                [json.loads(row) for row in path.read_text().splitlines()] if path.exists() else []
            )
            matching = [row for row in replies if row[2] == mid]
            if len(matching) >= 2:
                first, last = matching
                assert first[1:4] == ["group1", mid, 1] and "重启" in first[4][0]
                assert last == [after, "group1", mid, 2, [expected]], last
                status = state()
                assert status["status"] == "ready" and status["instance"] != before["instance"]
                assert status["launch"] != before["launch"]
                print("Verified restart", mid, after, expected, flush=True)
                return
            time.sleep(0.1)
        raise AssertionError((links / "kasumi.log").read_text()[-2000:])

    def git(folder, *args):
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Kasumi Offline",
                "-c",
                "user.email=offline@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "core.hooksPath=/dev/null",
                *args,
            ],
            cwd=folder,
            env=env | {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
            check=True,
            capture_output=True,
        )

    @contextmanager
    def terminal():
        master, slave = pty.openpty()
        termios.tcsetwinsize(slave, (24, 80))
        output = bytearray()

        def drain():
            try:
                while data := os.read(master, 8192):
                    output.extend(data)
            except OSError:
                pass  # Linux reports EIO once the last terminal writer exits.

        proc = subprocess.Popen(
            ["uv", "run", "--locked", "kasumi", "--config", config.name, "up"],
            cwd=source,
            env=env | {"TERM": "xterm-256color"},
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
        )
        os.close(slave)
        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        try:
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise AssertionError(output.decode(errors="replace")[-1200:])
                if (
                    active_id(links / "panel.lock")
                    and active_id(links / "release.lock") is None
                    and "在线".encode() in output
                ):
                    break
                time.sleep(0.1)
            else:
                raise AssertionError(output.decode(errors="replace")[-1200:])
            assert b"Ctrl+C" in output and b"QQ WebSocket" in output and b"\x1b[?25l" in output
            assert b"offline-only" not in output and b"group1" not in output
            yield proc, output
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGINT)
                proc.wait(timeout=25)
            reader.join(timeout=2)
            os.close(master)

    def stopped():
        deadline = time.monotonic() + 8
        paths = [links / name for name in ("worker.lock", "panel.lock", "release.lock")]
        paths.append(home / "state/qq-123.lock")
        while time.monotonic() < deadline:
            if all(active_id(path) is None for path in paths):
                return
            time.sleep(0.1)
        raise AssertionError("Leaked a dashboard, worker or upgrade lock")

    try:
        # Simulate an installed controller predating the private backup receipts.
        daemon = source / "src/kasumi/daemon.py"
        current_daemon = daemon.read_text()
        daemon.write_text(current_daemon.replace("record_backup(self.root, folder / name)", "pass"))
        update("one")
        invoke("up")
        assert started() == ["one"]
        assert (home / "state/kasumi.sqlite3").is_file()
        assert home.stat().st_mode & 0o077 == 0
        one = (links / "current").resolve(strict=True)
        success = "⭐ 星光落回琴弦，香橙重新上线啦！我们从刚才那一拍接着唱吧♪"
        request("unchanged", success, "one")
        assert started() == ["one", "one"] and one == (links / "current").resolve(strict=True)
        assert not (links / "previous").exists()
        daemon.write_text(current_daemon)
        update("two")
        request("changed", success, "two")
        invoke("status")
        two = (links / "current").resolve(strict=True)
        assert one != two and (links / "previous").resolve(strict=True) == one
        assert started() == ["one", "one", "two"], started()
        cleaned(1)
        assert len(list((links / "backup-receipts").iterdir())) == 1
        assert "仅预览" in invoke("cleanup").stdout
        migrated = config.read_text().replace("[access]", '[access]\nunlimited_users=["friend-17"]')
        config.write_text(migrated)
        (source / ".env").write_text(credentials)
        original_instance = state()["instance"]
        check = invoke("rollback", check=True)
        assert "回滚配置检查通过" in check.stdout and "免额度成员 1 人" in check.stdout
        assert "friend-17" not in check.stdout + check.stderr
        assert state()["instance"] == original_instance
        update("broken")
        request("rollback", "⚠ Kasumi 新版本启动失败，已恢复原版本。", "two")
        assert (links / "current").resolve(strict=True) == two
        assert (links / "previous").resolve(strict=True) == one
        assert started()[-2:] == ["broken", "two"]
        invoke("rollback")
        assert started()[-1] == "one" and (links / "current").resolve(strict=True) == one
        assert len(list((links / "releases").iterdir())) == 3
        cleaned(1)
        assert config.read_text() == migrated and (source / ".env").read_text() == credentials
        assert "免额度成员 1 人" in invoke("rollback", check=True).stdout
        assert len((source / "ack").read_text().splitlines()) == 6
        assert not list((home / "state").glob(".restart-*.json"))
        assert "offline-only" not in (links / "kasumi.log").read_text()
        print("Verified isolated builds, owner restart, update, automatic and manual rollback")
        update("panel")
        (source / ".gitignore").write_text(
            ".venv/\n__pycache__/\n.env\noverride.toml\nack\nrestart\nstarted\n"
        )
        git(source, "init", "-q", "-b", "main")
        git(source, "add", "src", "pyproject.toml", "uv.lock", "README.md", "LICENSE", ".gitignore")
        git(source, "commit", "-qm", "panel")
        origin = tmp / "local remote"
        git(tmp, "clone", "-q", "--no-hardlinks", str(source), str(origin))
        git(source, "remote", "add", "origin", str(origin))
        git(source, "fetch", "-q", "origin")
        git(source, "branch", "--set-upstream-to=origin/main", "main")
        with terminal() as (panel, output):
            owner = active_id(links / "panel.lock")
            assert started()[-1] == "panel"
            cleaned(2)
            assert len(list((links / "releases").iterdir())) == 2
            update("remote", origin / gateway.relative_to(source))
            git(origin, "commit", "-qam", "fast forward")
            request("fast-forward", success, "remote")
            cleaned(3)
            assert len(list((links / "releases").iterdir())) == 2
            assert active_id(links / "panel.lock") == owner and panel.poll() is None
            assert "VERSION = " + repr("remote") in gateway.read_text()
            assert "已快进到远端版本" in (links / "kasumi.log").read_text()
        assert b"\x1b[?25h" in output and b"\x1b[?1049l" in output
        stopped()
        print("Verified foreground PTY, local Git fast-forward and Ctrl+C after handoff")
        with terminal() as (panel, _):
            before = (links / "current").resolve(strict=True)
            cleaned(4)
            update("interrupt")
            (source / "restart").write_text("during-upgrade")
            deadline = time.monotonic() + 35
            while time.monotonic() < deadline:
                if active_id(links / "release.lock") == "verify" and started()[-1] == "interrupt":
                    break
                time.sleep(0.1)
            else:
                raise AssertionError("Candidate never reached stability check")
            os.killpg(panel.pid, signal.SIGINT)
            panel.wait(timeout=15)
        stopped()
        assert (links / "current").resolve(strict=True) == before
        assert len(list((links / "releases").iterdir())) == 3
        assert (source / "ack").read_text().count("during-upgrade") == 1
        assert not list((home / "state").glob(".restart-*.json"))
        print("Verified Ctrl+C during upgrade restores links without relaunch or success notice")
        with terminal() as (panel, _):
            panel.kill()
            panel.wait(timeout=10)
        stopped()
        print("Verified worker exits on abrupt loss of terminal process")
    finally:
        if (links / "worker.lock").is_file():
            invoke("down")
            invoke("health", 1)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="kasumi offline ") as folder:
        verify(Path(folder))
