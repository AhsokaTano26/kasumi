"""Offline packaging rehearsal. Run with a populated uv cache, outside pytest."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Replace the network boundaries only in the disposable source checkout.
STUB = """
from pathlib import Path
from kasumi.core.conversation import Receipt

async def _offline(self):
    with Path("started").open("a") as out:
        out.write(VERSION + "\\n")
    if VERSION == "broken":
        raise SystemExit(8)
    self.ready = True
    while True:
        if Path("restart").exists():
            Path("restart").unlink()
            self._dispatch({"op": 0, "t": "GROUP_AT_MESSAGE_CREATE", "s": 1, "d": {
                "id": "owner-restart", "group_openid": "group1", "content": "重启一下",
                "author": {"member_openid": "alice"},
            }})
        await asyncio.sleep(0.1)

async def _send(self, message, parts):
    Path("ack").write_text("confirmed")
    return [Receipt("delivered")]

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
    home = tmp / "home"
    links = home / "background"
    gateway = source / "src/kasumi/channels/gateway.py"
    original = gateway.read_text()
    config = source / "override.toml"
    config.write_text('[access]\nowners=["alice"]\n[history]\nrecord_all=true\n')
    (source / ".env").write_text(
        f"KASUMI_HOME={home}\nQQ_BOT_ID=123\nQQ_BOT_SECRET=offline-only\nOPENAI_API_KEY=offline-only\n"
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if k in ("HOME", "PATH", "LANG", "UV_CACHE_DIR", "TMPDIR")
    }
    env["UV_OFFLINE"] = "1"
    env["UV_PYTHON"] = sys.executable

    def invoke(action, status=0):
        cmd = ["uv", "run", "--locked", "kasumi", "--config", config.name, action]
        result = subprocess.run(
            cmd, cwd=source, env=env, text=True, capture_output=True, timeout=75
        )
        print(action, result.returncode, result.stdout.strip(), flush=True)
        assert result.returncode == status, result.stderr
        return result

    def update(version):
        gateway.write_text(original + "\nVERSION = " + repr(version) + "\n" + STUB)

    def state():
        return json.loads((home / "state/qq-123.json").read_text())

    def started():
        return (source / "started").read_text().splitlines()

    try:
        update("one")
        invoke("up")
        assert started() == ["one"]
        one = (links / "current").resolve(strict=True)
        launch = state()["launch"]
        instance = state()["instance"]
        update("two")
        (source / "restart").touch()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            status = state()
            if status["instance"] != instance and status["status"] == "ready":
                break
            time.sleep(0.1)
        else:
            raise AssertionError("Owner restart failed")
        assert (source / "ack").read_text() == "confirmed"
        assert status["launch"] == launch and started() == ["one", "one"]
        invoke("status")
        invoke("up")
        two = (links / "current").resolve(strict=True)
        assert one != two and (links / "previous").resolve(strict=True) == one
        assert started() == ["one", "one", "two"], started()
        update("broken")
        assert "已恢复" in invoke("up", 1).stderr
        assert (links / "current").resolve(strict=True) == two
        assert (links / "previous").resolve(strict=True) == one
        assert started()[-2:] == ["broken", "two"]
        invoke("rollback")
        assert started()[-1] == "one" and (links / "current").resolve(strict=True) == one
        assert "offline-only" not in (links / "kasumi.log").read_text()
        print("Verified isolated builds, owner restart, update, automatic and manual rollback")
    finally:
        if (links / "worker.lock").is_file():
            invoke("down")
            invoke("health", 1)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="kasumi offline ") as folder:
        verify(Path(folder))
