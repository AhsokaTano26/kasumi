import asyncio
import json
import time

from test_cli import cli
from test_engine import running

from kasumi.config import QQ, Settings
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
