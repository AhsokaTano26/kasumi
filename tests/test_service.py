import asyncio
import json
import os
import subprocess
import sys
import time

import pytest
from test_cli import cli
from test_engine import running

from kasumi.config import QQ, ConfigError, Settings
from kasumi.service import Health, serve


class FakeGateway:
    def __init__(self):
        self.ready = False
        self.started = asyncio.Event()

    async def run(self):
        self.ready = True
        self.started.set()
        await asyncio.Event().wait()


def test_health_cli_uses_fresh_state_not_credentials_or_network(tmp_path):
    cfg = Settings(home=tmp_path / "state", qq=QQ(app_id="123"))
    health = Health(cfg)
    env = {"QQ_BOT_ID": "123"}
    assert cli(tmp_path, "health", env=env).returncode != 0
    with health.exclusive():
        health.write("ready", foreground=1, background=0)
        assert cli(tmp_path, "health", env=env).returncode == 0
        assert cli(tmp_path, "health", "--idle", env=env).returncode == 3
        assert cli(tmp_path, "health", env={"QQ_BOT_ID": "555"}).returncode != 0
        old = json.loads(health.path.read_text())
        old["time"] = int(time.time()) - 60
        health.path.write_text(json.dumps(old))
        assert cli(tmp_path, "health", env=env).returncode != 0
        health.path.write_text("null")
        assert cli(tmp_path, "health", env=env).returncode != 0


@pytest.mark.skipif(os.name != "posix", reason="flock")
def test_proc_lock_rejects_duplicates_and_detects_abrupt_exit_and_stale_heartbeat(tmp_path):
    cfg = Settings(home=tmp_path / "state", qq=QQ(app_id="123"))
    env = {"QQ_BOT_ID": "123"}
    check = Health(cfg)
    assert cli(tmp_path, "health", "--stopped", env=env).returncode == 0
    first = Health(cfg)
    with first.exclusive():
        first.write("ready")
        assert check.check()[0] == 0
        assert cli(tmp_path, "health", "--stopped", env=env).returncode == 3
        with pytest.raises(ConfigError, match="AppID"), Health(cfg).exclusive():
            pytest.fail("duplicate gateway was admitted")
        with Health(Settings(home=cfg.home, qq=QQ(app_id="456"))).exclusive():
            assert check.check()[0] == 0
    # As after a crash, the last heartbeat still says 'ready'.
    assert check.check()[0] == 1
    assert cli(tmp_path, "health", "--stopped", env=env).returncode == 0
    replacement = Health(cfg)
    with replacement.exclusive():
        assert check.check()[0] == 1
        replacement.write("ready")
        assert check.check()[0] == 0
        replacement.write("stopping")
        assert cli(tmp_path, "health", "--stopped", env=env).returncode == 3


@pytest.mark.skipif(os.name != "posix", reason="flock")
@pytest.mark.parametrize("max_bytes", [4_000_000, 10_000_000])
def test_duplicate_run_is_rejected_before_opening_the_database(tmp_path, max_bytes):
    cfg = Settings(home=tmp_path / "state", qq=QQ(app_id="123"))
    (tmp_path / "kasumi.toml").write_text(f"[qq]\nmax_image_bytes={max_bytes}\n")
    env = {"QQ_BOT_ID": "123", "QQ_BOT_SECRET": "local", "OPENAI_API_KEY": "local"}
    with Health(cfg).exclusive():
        result = cli(tmp_path, "run", env=env)
        assert result.returncode == 2 and "已有相同 AppID" in result.stderr
        assert not cfg.database.exists()


async def test_health_io_error_on_shutdown_does_not_interrupt_turns(tmp_path, monkeypatch):
    async with running(tmp_path) as (send, app, model, chat, store):
        app.config.qq.app_id = "123"
        gateway = FakeGateway()
        task = asyncio.create_task(serve(app, gateway))
        await gateway.started.wait()
        msg = send("slow")
        await model.started.wait()

        def offline(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(Health, "write", offline)
        task.cancel()
        await asyncio.sleep(0.03)
        model.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert chat.answer(msg) == ["答 slow"]
        assert not model.cancelled.is_set()


@pytest.mark.skipif(os.name != "posix", reason="flock")
def test_kernel_unlocks_after_exit_without_finalizers(tmp_path):
    subprocess.run(
        [
            sys.executable,
            "-c",
            """import os
from pathlib import Path
from kasumi.config import QQ, Settings
from kasumi.service import Health
h = Health(Settings(home=Path.cwd(), qq=QQ(app_id='123')))
with h.exclusive():
    h.write('ready')
    os._exit(0)
""",
        ],
        cwd=tmp_path,
        check=True,
        timeout=10,
    )
    health = Health(Settings(home=tmp_path, qq=QQ(app_id="123")))
    assert json.loads(health.path.read_text())["status"] == "ready"
    assert health.active_instance() is None and health.check()[0] == 1
    with health.exclusive():
        health.write("ready")
        assert health.check()[0] == 0


def test_write_failure_keeps_old_heartbeat_and_cleans_temporary_file(tmp_path, monkeypatch):
    def no_space(*args):
        raise OSError("disk full")

    health = Health(Settings(home=tmp_path, qq=QQ(app_id="123")))
    health.write("connecting")
    monkeypatch.setattr(os, "replace", no_space)
    with pytest.raises(OSError):
        health.write("ready")
    assert list(health.path.parent.iterdir()) == [health.path]
    assert json.loads(health.path.read_text())["status"] == "connecting"


async def test_shutdown_finishes_current_and_queued_turns_before_closing(tmp_path):
    async with running(tmp_path) as (send, app, model, chat, store):
        app.config.qq.app_id = "123"
        gw = FakeGateway()
        task = asyncio.create_task(serve(app, gw))
        await gw.started.wait()
        send("slow")
        await model.started.wait()
        mid = send("/a queue after")
        path = Health(app.config).path
        task.cancel()
        await asyncio.sleep(0.03)
        model.release.set()
        await asyncio.gather(task, return_exceptions=True)
        assert chat.answer(mid) == ["答 after"]
        assert not model.cancelled.is_set()
        assert json.loads(path.read_text())["status"] == "stopped"
        assert "after" not in path.read_text()
        assert not app.tasks and not app.jobs


async def test_shutdown_timeout_cancels_model_and_returns_unfinished_work(tmp_path):
    async with running(tmp_path) as (send, app, model, chat, store):
        app.config.qq.app_id = "123"
        app.config.service.shutdown_seconds = 0.02
        gw = FakeGateway()
        task = asyncio.create_task(serve(app, gw))
        await gw.started.wait()
        send("slow")
        await model.started.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert model.cancelled.is_set() and not chat.messages


def test_sqlite_online_backup_keeps_only_committed_state_without_overwriting(tmp_path):
    import sqlite3
    from contextlib import closing

    from kasumi.core.sessions import Store

    cfg = Settings(home=tmp_path / "state")
    dest = tmp_path / "backup.sqlite3"
    with closing(Store(cfg.database, 16, 1000)) as store:
        sid = store.active("123::a")
        store.save("123::a", sid, "标题", "内容")
        store.db.execute("UPDATE sessions SET title='未提交'")
        assert cli(tmp_path, "backup", str(dest)).returncode == 0
        store.db.rollback()
        store.save("123::a", sid, "新消息", "新回答")
        assert cli(tmp_path, "backup", str(dest)).returncode != 0
        assert dest.stat().st_mode & 0o077 == 0
    with closing(sqlite3.connect(dest)) as copy:
        assert copy.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert copy.execute("SELECT title FROM sessions").fetchone() == ("标题",)
