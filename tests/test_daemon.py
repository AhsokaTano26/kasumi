"""Exercise the detached process boundary with temporary homes and no network."""

import io
import os
import signal
import stat
import sys
import time
from contextlib import closing
from types import SimpleNamespace

import pytest
from test_cli import cli

from kasumi import cli as kasumi_cli
from kasumi import daemon, dashboard, service
from kasumi.config import load
from kasumi.core.conversation import Peer
from kasumi.core.sessions import Store
from kasumi.release import Failure, Manager

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX background services")

ENV = {"QQ_BOT_ID": "123", "QQ_BOT_SECRET": "test-qq-value", "OPENAI_API_KEY": "test-ai-value"}

# Use the real CLI, service lock, SQLite database and shutdown handler in a
# detached interpreter. Replace the network gateway even for failed candidates.
WORKER = """
import asyncio, os, sys, time
from pathlib import Path
from kasumi.channels.gateway import Gateway
from kasumi.cli import main
from kasumi import service

service.HEARTBEAT_SECONDS = 0.25

version = Path(__file__).resolve().parents[1].name
if version == 'invalid' and '--check' in sys.argv:
    sys.exit(2)
if version == 'legacy':
    import tomllib
    path = Path(sys.argv[sys.argv.index('--config') + 1] if '--config' in sys.argv else 'kasumi.toml')
    if 'unlimited_users' in tomllib.loads(path.read_text()).get('access', {}):
        print('access.unlimited_users: Extra inputs are not permitted', file=sys.stderr)
        print('private diagnostics: must-not-escape', file=sys.stderr)
        sys.exit(2)
if version == 'blocked' and 'run' in sys.argv:
    time.sleep(30)

async def local_gateway(self):
    import logging
    logging.getLogger("kasumi.channels.gateway").info("QQ WebSocket 已就绪 · 模拟网关")
    if version == 'exit':
        sys.exit(4)
    self.ready = version != 'offline'
    if version == 'unstable':
        await asyncio.sleep(0.3)
        os._exit(6)
    if version == 'frozen':
        await asyncio.sleep(0.12)
        time.sleep(30)
    await asyncio.Event().wait()

Gateway.run = local_gateway
sys.exit(main())
"""


def install(manager, name):
    path = manager.version(name, prepared=False)
    (path / "bin").mkdir(parents=True)
    exe = path / "bin/kasumi"
    exe.write_text(f"#!{sys.executable}\n" + WORKER)
    exe.chmod(0o700)
    (path / ".complete").touch()
    return path


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("KASUMI_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(daemon, "STABILITY_SECONDS", 0.4)
    monkeypatch.setattr(daemon, "POLL_SECONDS", 0.04)
    config = tmp_path / "custom.toml"
    config.write_text('[access]\nowners=["alice"]\n')
    settings = load(config)
    host = daemon.Daemon(settings, config, 5)
    manager = Manager(settings.home, host, directory="background")
    for version in ("one", "two", "invalid", "exit", "unstable", "offline", "blocked", "frozen"):
        install(manager, version)
    try:
        yield manager, host
    finally:
        if host.running():
            host.stop()


def test_worker_and_rollback_keep_the_controllers_home(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    settings = load(env={})
    host = daemon.Daemon(settings, None, 5)
    env = host.env(tmp_path / "version")
    assert env["KASUMI_HOME"] == str(tmp_path / ".kasumi")
    assert load(env=env).database == settings.database


def test_foreground_follows_the_workers_private_log_across_replacement(deployment, monkeypatch):
    manager, host = deployment
    stream = io.StringIO()
    monkeypatch.setattr(stream, "isatty", lambda: True)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr(dashboard.shutil, "get_terminal_size", lambda: (94, 36))
    monkeypatch.setattr(sys, "stdout", stream)
    panel = daemon.Foreground(host, manager)
    with panel.screen:
        for name in ("one", "two"):
            with manager.locked():
                manager.activate(name)
            panel.draw(None)
            frame = stream.getvalue().rsplit("\x1b[H", 1)[1]
            assert "Ctrl+C" in frame and name in frame and "实时日志" in frame
            assert frame.count("模拟网关") == (1 if name == "one" else 2)
            assert not any(secret in frame for secret in ("test-qq-value", "test-ai-value"))


def test_cli_refuses_to_take_over_manual_gateway_before_build_or_backup(tmp_path):
    from kasumi.config import QQ, Settings

    health = service.Health(Settings(home=tmp_path / "state", qq=QQ(app_id="123")))
    with health.exclusive():
        health.write("ready")
        for action in ("up", "down", "rollback"):
            result = cli(tmp_path, action, env=ENV)
            assert result.returncode == 1 and "接管" in result.stderr
            assert health.active_instance() == health.instance
            assert "test-qq-value" not in result.stderr and "test-ai-value" not in result.stderr
        assert not (tmp_path / "state" / "background" / "releases").exists()
        assert not (tmp_path / "state" / "backups").exists()
    assert not (tmp_path / "state" / "background" / "current").is_symlink()


def test_cli_status_and_check_do_not_create_a_service_or_mutate_links(tmp_path):
    help_text = cli(tmp_path, "up", "--help")
    assert help_text.returncode == 0 and "--detach" in help_text.stdout
    assert cli(tmp_path, "--check", "up", env=ENV).returncode == 0
    assert cli(tmp_path, "--check", "up", "--detach", env=ENV).returncode == 0
    result = cli(tmp_path, "--check", "up", "--log-level", "debug", env=ENV)
    assert result.returncode == 0 and "日志等级 DEBUG" in result.stdout
    result = cli(tmp_path, "status", env=ENV)
    assert "未运行" in result.stdout
    assert "test-qq-value" not in result.stdout and "test-ai-value" not in result.stdout
    assert not (tmp_path / "state").exists()
    assert cli(tmp_path, "up", "--timeout", "0", env=ENV).returncode == 2
    assert cli(tmp_path, "up").returncode == 2


def test_check_rollback_requires_a_pair_without_creating_missing_home(tmp_path):
    for args in [("--check", "rollback"), ("rollback", "--check")]:
        result = cli(tmp_path, *args, env=ENV)
        assert result.returncode != 0 and "上一版本" in result.stderr
    assert not (tmp_path / "state").exists()


def test_check_rollback_runs_both_installed_parsers_without_opening_service_files(
    deployment, tmp_path
):
    manager, host = deployment
    host.config.write_text('[access]\nowners=["alice"]\nunlimited_users=["friend-17"]\n')
    manager.switch("current", manager.version("two"))
    manager.switch("previous", manager.version("one"))
    legacy = install(manager, "legacy")

    def check():
        result = cli(tmp_path, "--config", host.config.name, "--check", "rollback", env=ENV)
        assert not any(
            word in result.stdout + result.stderr
            for word in [
                "must-not-escape",
                "friend-17",
                ENV["QQ_BOT_SECRET"],
                ENV["OPENAI_API_KEY"],
            ]
        )
        assert not host.log.exists() and not host.lock.exists()
        assert not (manager.root / "release.lock").exists()
        assert not (host.settings.home / "backups").exists()
        assert not host.settings.database.exists()
        return result

    result = check()
    assert result.returncode == 0 and "免额度成员 1 人" in result.stdout
    assert "当前版本 two" in result.stdout and "上一版本 one" in result.stdout
    for key, label in [("previous", "上一版本"), ("current", "当前版本")]:
        original = manager.link(key)
        manager.switch(key, legacy)
        result = check()
        assert result.returncode != 0 and f"{label} legacy" in result.stderr
        assert "access.unlimited_users" in result.stderr
        assert manager.link(key) == legacy
        manager.switch(key, original)


def test_legacy_worker_does_not_get_stranded_when_moving_exemption_into_toml(deployment, tmp_path):
    manager, host = deployment
    legacy = install(manager, "legacy")
    env = tmp_path / ".env"
    env.write_text("KASUMI_UNLIMITED_USERS=friend-17\n")
    host.settings = load(host.config)
    with manager.locked():
        manager.activate(legacy.name)
        first = host.running()
        # Same effective settings for the controller, different schema on disk.
        host.config.write_text('[access]\nowners=["alice"]\nunlimited_users=["friend-17"]\n')
        env.write_text("")
        assert load(host.config) == host.settings
        with pytest.raises(Failure, match="当前版本.*legacy.*access.unlimited_users"):
            manager.activate("two")
        assert host.running() == first and host.health.check(launch=first)[0] == 0
        assert manager.link("current") == legacy and not manager.link("previous")
        assert not (host.settings.home / "backups").exists()


def test_same_effective_settings_cannot_change_format_between_check_and_stop(
    deployment, tmp_path, monkeypatch
):
    manager, host = deployment
    legacy = install(manager, "legacy")
    env = tmp_path / ".env"
    env.write_text("KASUMI_UNLIMITED_USERS=friend-17\n")
    host.settings = load(host.config)
    with manager.locked():
        manager.activate(legacy.name)
        original = host.running()

        def migrate(version):
            host.config.write_text('[access]\nowners=["alice"]\nunlimited_users=["friend-17"]\n')
            env.write_text("")
            assert load(host.config) == host.settings

        monkeypatch.setattr(host, "backup", migrate)
        with pytest.raises(Failure, match="配置已变更"):
            manager.activate("two")
        assert manager.link("current") == legacy and host.running() == original
        assert host.health.check(launch=original)[0] == 0


def test_rollback_probe_refuses_a_concurrent_switch(deployment, tmp_path):
    manager, host = deployment
    manager.switch("current", manager.version("two"))
    manager.switch("previous", manager.version("one"))
    with manager.locked():
        result = cli(tmp_path, "--config", host.config.name, "--check", "rollback", env=ENV)
        assert result.returncode != 0 and "已有发布任务" in result.stderr
    assert not host.log.exists() and not host.lock.exists()


def action(host, *, detach=False):
    return SimpleNamespace(action="up", timeout=5, config=host.config, detach=detach)


@pytest.mark.parametrize("interrupt", [signal.SIGINT, signal.SIGHUP, signal.SIGTERM])
def test_up_lives_with_terminal_and_shuts_down_before_return(
    deployment, monkeypatch, interrupt, capsys
):
    manager, host = deployment
    monkeypatch.setattr(daemon, "release_name", lambda: "one")
    monkeypatch.setattr(Manager, "build", lambda *args: None)
    original = signal.getsignal(interrupt)
    seen = []

    def draw(self, data, current, previous, phase):
        if phase is None and data.get("status") == "ready":
            assert current == "one" and host.running()
            assert service.active_id(host.root / "panel.lock")
            assert service.active_id(host.root / "release.lock") is None
            seen.append(phase)
            signal.getsignal(interrupt)(interrupt, None)

    monkeypatch.setattr(dashboard.Screen, "draw", draw)
    assert daemon.execute(host.settings, action(host)) == 0
    assert seen == [None] and signal.getsignal(interrupt) == original
    assert not host.running() and not host.health.active_instance()
    assert service.active_id(host.root / "panel.lock") is None
    assert "已停止" in capsys.readouterr().out


def test_detach_remains_an_explicit_opt_in_and_competing_panels_are_rejected(
    deployment, monkeypatch
):
    manager, host = deployment
    monkeypatch.setattr(daemon, "release_name", lambda: "one")
    monkeypatch.setattr(Manager, "build", lambda *args: None)
    assert daemon.execute(host.settings, action(host, detach=True)) == 0
    old = host.running()
    assert old and not service.active_id(host.root / "panel.lock")
    with service.instance_lock(host.root / "panel.lock"):
        for detach in (True, False):
            assert daemon.execute(host.settings, action(host, detach=detach)) == 1
    assert host.running() == old and host.health.check()[0] == 0


def test_failed_foreground_activation_preserves_preexisting_detached_worker(
    deployment, monkeypatch
):
    manager, host = deployment
    with manager.locked():
        manager.activate("one")
    monkeypatch.setattr(daemon, "release_name", lambda: "exit")
    monkeypatch.setattr(Manager, "build", lambda *args: None)
    assert daemon.execute(host.settings, action(host)) == 1
    time.sleep(0.5)
    assert host.running() and host.health.check()[0] == 0
    assert manager.link("current").name == "one"


def test_panel_loss_ends_worker_and_prevents_upgrade_from_reviving_it(deployment):
    manager, host = deployment
    with service.instance_lock(host.root / "panel.lock") as (token, _):
        host.panel = token
        with manager.locked():
            manager.activate("one")
    assert host.process.wait(timeout=5) == 0
    assert not host.running() and not host.health.active_instance()
    with pytest.raises(Failure, match="面板"):
        host.start(manager.version("two"))
    assert not host.running()


def test_failed_foreground_activation_does_not_revive_a_previously_stopped_release(
    deployment, monkeypatch
):
    manager, host = deployment
    with manager.locked():
        manager.activate("one")
        host.stop()
    monkeypatch.setattr(daemon, "release_name", lambda: "exit")
    monkeypatch.setattr(Manager, "build", lambda *args: None)
    assert daemon.execute(host.settings, action(host)) == 1
    assert not host.running() and not host.health.active_instance()
    assert manager.link("current").name == "one"


def test_real_process_survives_controller_exit_switches_and_rolls_back(deployment, tmp_path):
    manager, host = deployment
    with manager.locked():
        manager.activate("one")
    first = host.running()
    assert first and host.health.check(launch=first)[0] == 0
    assert host.health.check(launch="another-launch")[0] != 0
    assert os.getsid(host.process.pid) == host.process.pid
    assert host.log.stat().st_mode & 0o077 == 0
    assert (
        "test-qq-value" not in host.log.read_text() and "test-ai-value" not in host.log.read_text()
    )
    # A new controller has no handle to the original subprocess.
    second = daemon.Daemon(host.settings, host.config, 5)
    manager.host = second
    with manager.locked():
        manager.activate("two")
    assert second.running() != first and host.process.wait(timeout=3) == 0
    assert manager.link("current").name == "two"
    assert manager.link("previous").name == "one"
    snapshots = list((host.settings.home / "backups").glob("*.sqlite3"))
    assert len(snapshots) == 1 and stat.S_IMODE(snapshots[0].stat().st_mode) == 0o600
    with manager.locked():
        manager.rollback()
    assert manager.link("current").name == "one" and manager.link("previous").name == "two"
    result = cli(tmp_path, "--config", "custom.toml", "status", env=ENV)
    assert result.returncode == 0 and "one" in result.stdout and "two" in result.stdout
    assert "已就绪" in result.stdout and "kasumi.log" in result.stdout
    result = cli(tmp_path, "--config", "custom.toml", "down", env=ENV)
    assert result.returncode == 0, result.stderr
    assert not second.running() and host.health.active_instance() is None
    assert second.process.wait(timeout=3) == 0
    assert manager.link("current").name == "one"
    with manager.locked():
        manager.activate("two")
    assert host.running()


def test_bad_preflight_early_exit_and_flapping_release(deployment):
    manager, host = deployment
    with manager.locked():
        manager.activate("one")
        original = host.running()
        with pytest.raises(Failure, match="离线"):
            manager.activate("invalid")
        assert host.running() == original
        assert not (host.settings.home / "backups").exists()
        for name in ("exit", "unstable"):
            with pytest.raises(Failure, match="已恢复"):
                manager.activate(name)
            assert manager.link("current").name == "one"
            assert not manager.link("previous")
            assert host.running() and host.running() != original
            assert host.health.check(launch=host.running())[0] == 0


def test_first_failure_releases_both_locks_and_does_not_commit_link(deployment):
    manager, host = deployment
    with manager.locked():
        with pytest.raises(Failure, match="首次启动失败"):
            manager.activate("exit")
    assert not host.running() and not host.health.active_instance()
    assert not manager.link("current") and not manager.link("previous")
    assert not list(manager.root.glob("*.stop"))


def test_managed_qq_restart_excludes_concurrent_release_and_stop(deployment, monkeypatch):
    manager, host = deployment
    alice = Peer("123", "alice", "g1")
    with manager.locked():
        manager.activate("one")
        monkeypatch.setenv(service.LAUNCH_ENV, host.running())
        assert not kasumi_cli.check_restart(host.settings, host.config, alice)
    assert kasumi_cli.check_restart(host.settings, host.config, alice)
    with manager.locked():
        assert not kasumi_cli.check_restart(host.settings, host.config, alice)


@pytest.mark.parametrize("version", ["blocked", "frozen"])
def test_stuck_candidate_never_blocks_automatic_recovery(deployment, version):
    manager, host = deployment
    host.seconds = 2
    with manager.locked():
        manager.activate("one")
        began = time.monotonic()
        with pytest.raises(Failure, match="已恢复"):
            manager.activate(version)
        assert time.monotonic() - began < 15
        assert manager.link("current").name == "one"
        assert host.health.check(launch=host.running())[0] == 0


def test_startup_timeout_rolls_back_without_leaving_a_second_worker(deployment):
    manager, host = deployment
    host.seconds = 2
    with manager.locked():
        manager.activate("one")
        with pytest.raises(Failure, match="已恢复"):
            manager.activate("offline")
        assert manager.link("current").name == "one"
        assert host.health.check(launch=host.running())[0] == 0
        assert not list(manager.root.glob("*.stop"))


def test_unready_gateway_or_busy_tasks_abort_before_backup_and_stop(deployment, monkeypatch):
    manager, host = deployment
    with manager.locked():
        manager.activate("one")
        first = host.running()
        original_check = host.health.check
        for status, reason in ((1, "未就绪"), (3, "任务")):
            host.seconds = 0.1
            monkeypatch.setattr(host.health, "check", lambda *a, code=status, **kw: (code, ""))
            with pytest.raises(Failure, match=reason):
                host.wait_idle(manager.version("one"))
            assert host.running() == first
        host.seconds = 5
        monkeypatch.setattr(host.health, "check", original_check)

        def broken(*args):
            raise OSError("disk full")

        monkeypatch.setattr(daemon, "backup", broken)
        with pytest.raises(Failure, match="备份"):
            manager.activate("two")
    assert host.running() == first and manager.link("current").name == "one"


def test_first_install_backs_up_existing_database_and_rejects_wrong_target(deployment):
    manager, host = deployment

    with closing(Store(host.settings.database, 8, 1000)) as store:
        store.active("123::alice")
    with manager.locked():
        manager.activate("one")
    assert len(list((host.settings.home / "backups").glob("*.sqlite3"))) == 1
    active = host.running()
    changed = host.settings.model_copy(deep=True)
    changed.qq.app_id = "456"
    foreign = daemon.Daemon(changed, host.config, 5)
    with pytest.raises(Failure, match="不匹配"):
        foreign.stop()
    assert host.running() == active and host.health.check(launch=active)[0] == 0


def test_release_and_launch_locks_reject_concurrent_actions_and_unowned_paths(deployment):
    manager, host = deployment
    with manager.locked():
        with pytest.raises(Failure, match="发布任务"), manager.locked():
            pytest.fail("concurrent upgrade entered")
        target = host.settings.home / "unrelated"
        target.write_text("do not modify")
        host.log.symlink_to(target)
        with pytest.raises(Failure):
            manager.activate("one")
        assert target.read_text() == "do not modify" and not host.running()
        assert not manager.link("current")
