import importlib.util
import plistlib
import signal
import subprocess
import sys
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "release", Path(__file__).resolve().parents[1] / "scripts/release.py"
)
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


class TestHost:
    __test__ = False

    def __init__(self):
        self.actions = []
        self.broken = set()
        self.incompatible = {"invalid"}
        self.busy = False
        self.active = ""

    def check(self, version):
        self.actions.append(("check", version.name))
        if version.name in self.incompatible:
            raise release.Failure("bad config")

    def require_stopped(self, version):
        if self.active:
            raise release.Failure("already running")

    def prepare_switch(self):
        pass

    def config_files(self):
        return ()

    def wait_idle(self, version, *, allow_offline=False):
        self.actions.append(("idle", version.name))
        if version.name in self.broken and not allow_offline:
            raise release.Failure("offline")
        if self.busy:
            raise release.Failure("busy")

    def backup(self, version):
        self.actions.append(("backup", version.name))

    def stop(self):
        self.actions.append(("stop", self.active))
        self.active = ""

    def discard_first_install(self):
        self.actions.append(("discard", None))

    def start(self, version):
        self.active = version.name
        self.actions.append(("start", self.active))

    def wait_online(self, version):
        self.actions.append(("health", version.name))
        if version.name in self.broken:
            raise release.Failure("offline")


@pytest.fixture
def releases(tmp_path):
    host = TestHost()
    manager = release.Manager(tmp_path, host)
    for name in ("one", "two", "invalid"):
        path = manager.root / "releases" / name / "bin"
        path.mkdir(parents=True)
        (path / "kasumi").write_text("fixture")
        (path / "kasumi").chmod(0o700)
        (path.parent / ".complete").touch()
    return manager, host


def test_switch_and_rollback_preserves_installations_and_checks_health(releases):
    manager, host = releases
    manager.activate("one")
    manager.activate("two")
    assert host.actions[-7:] == [
        ("check", "two"),
        ("check", "one"),
        ("idle", "one"),
        ("backup", "one"),
        ("stop", "one"),
        ("start", "two"),
        ("health", "two"),
    ]
    assert manager.link("current").name == "two" and manager.link("previous").name == "one"
    manager.rollback()
    assert host.actions[-7:-5] == [("check", "one"), ("check", "two")]
    assert manager.link("current").name == "one" and manager.link("previous").name == "two"
    assert host.active == "one"
    assert (manager.root / "releases/two/bin/kasumi").is_file()


@pytest.mark.parametrize("manual", [True, False])
def test_incompatible_recovery_release_keeps_the_live_worker_and_both_links(releases, manual):
    manager, host = releases
    manager.activate("one")
    manager.activate("two")
    host.incompatible.add("two")
    host.actions.clear()
    with pytest.raises(release.Failure, match="当前版本.*two.*恢复"):
        if manual:
            manager.rollback()
        else:
            manager.activate("one")
    assert host.actions == [("check", "one"), ("check", "two")]
    assert manager.link("current").name == host.active == "two"
    assert manager.link("previous").name == "one"


def test_stopped_broken_installation_does_not_block_a_repair(releases):
    manager, host = releases
    manager.activate("one")
    manager.activate("two")
    host.stop()
    host.incompatible.add("two")
    manager.restore_running = False
    manager.rollback()
    assert manager.link("current").name == host.active == "one"


def test_restart_verifies_the_same_release_without_replacing_rollback_target(releases):
    manager, host = releases
    manager.activate("one")
    manager.activate("two")
    host.actions.clear()
    manager.activate("two", restart=True)
    assert host.actions == [(key, "two") for key in ["check", "idle", "stop", "start", "health"]]
    assert manager.link("current").name == "two" and manager.link("previous").name == "one"
    with pytest.raises(release.Failure):
        manager.activate("two")


def test_slow_release_step_is_cancelled_and_reaped_when_the_terminal_goes_away(tmp_path):
    from kasumi.release import run_step

    started = tmp_path / "started"

    def check():
        if started.exists():
            raise release.Failure("panel closed")

    with pytest.raises(release.Failure, match="panel closed"):
        run_step(
            [
                sys.executable,
                "-c",
                "import os,time,pathlib;pathlib.Path('started').write_text(str(os.getpid()));time.sleep(10)",
            ],
            cwd=tmp_path,
            guard=check,
            timeout=5,
        )
    with pytest.raises(ProcessLookupError):
        release.os.kill(int(started.read_text()), 0)
    with pytest.raises(subprocess.TimeoutExpired):
        run_step(
            [sys.executable, "-c", "import time;time.sleep(10)"],
            guard=lambda: None,
            timeout=0.1,
        )


def test_automatic_rollback_health_check_and_no_switch_on_preflight_failure(releases):
    manager, host = releases
    manager.activate("one")
    host.broken.add("two")
    with pytest.raises(release.Failure, match="已恢复"):
        manager.activate("two")
    assert host.active == "one" and manager.link("current").name == "one"
    assert ("health", "one") == host.actions[-1]
    assert manager.link("previous") is None
    host.actions.clear()
    with pytest.raises(release.Failure):
        manager.activate("invalid")
    assert host.actions == [("check", "invalid")]
    host.busy = True
    with pytest.raises(release.Failure):
        manager.activate("two")
    assert host.active == "one"


def test_failure_recording_previous_version_rolls_back_and_cleans_temporary_link(
    releases, monkeypatch
):
    manager, host = releases
    manager.activate("one")
    replace = release.os.replace

    def fail_history(src, dst):
        if dst == manager.root / "previous":
            raise OSError("disk full")
        replace(src, dst)

    monkeypatch.setattr(release.os, "replace", fail_history)
    with pytest.raises(release.Failure, match="已恢复"):
        manager.activate("two")
    assert host.active == manager.link("current").name == "one"
    assert manager.link("previous") is None
    assert not list(manager.root.glob(".link-*"))


@pytest.mark.parametrize("stage", ["stop", "start", "wait_online"])
def test_interrupt_in_switch_window_restores_old_service_and_signal_handlers(
    releases, monkeypatch, stage
):
    manager, host = releases
    manager.activate("one")
    handlers = {
        sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)
    }
    action = getattr(host, stage)

    def interrupt_once(*args):
        action(*args)
        monkeypatch.setattr(host, stage, action)
        signal.getsignal(signal.SIGINT)(signal.SIGINT, None)

    monkeypatch.setattr(host, stage, interrupt_once)
    with pytest.raises((KeyboardInterrupt, release.Failure)):
        manager.activate("two")
    assert host.active == "one" and manager.link("current").name == "one"
    assert manager.link("previous") is None
    assert all(signal.getsignal(sig) == handler for sig, handler in handlers.items())


def test_first_install_cannot_claim_an_existing_unmanaged_gateway(releases):
    manager, host = releases
    host.active = "manual"
    with pytest.raises(release.Failure):
        manager.activate("one")
    assert host.active == "manual" and manager.link("current") is None
    assert host.actions == [("check", "one")]


def test_first_boot_failure_and_unmanaged_link_never_overwrite_existing_files(releases):
    manager, host = releases
    host.broken.add("one")
    with pytest.raises(release.Failure):
        manager.activate("one")
    assert manager.link("current") is None
    assert ("discard", None) in host.actions
    (manager.root / "current").write_text("original")
    with pytest.raises(release.Failure):
        manager.activate("two")
    assert (manager.root / "current").read_text() == "original"
    for invalid in ("../../outside", "../one", ".", "..", "not-built"):
        with pytest.raises(release.Failure):
            manager.activate(invalid)


def test_plist_is_fixed_to_private_directory_and_carries_no_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "not-in-plist")
    service = release.LaunchAgent(tmp_path, 90)
    data = plistlib.loads(service.plist())
    assert data["WorkingDirectory"] == str(tmp_path)
    assert data["ProgramArguments"] == [str(tmp_path / "service/current/bin/kasumi"), "run"]
    assert "not-in-plist" not in str(data)


def test_rollback_permitted_when_new_version_has_later_gone_offline(releases):
    manager, host = releases
    manager.activate("one")
    manager.activate("two")
    host.broken.add("two")
    manager.rollback()
    assert host.active == "one"


def test_failed_first_install_removes_only_its_own_unmodified_plist(tmp_path):
    host = release.LaunchAgent(tmp_path, 30)
    host.plist_file = tmp_path / "sample.plist"
    host.plist_file.write_bytes(host.plist())
    host.discard_first_install()
    assert host.plist_file.exists()
    host.created = True
    host.plist_file.write_text("changed outside")
    with pytest.raises(release.Failure):
        host.discard_first_install()
    assert host.plist_file.exists()
    host.plist_file.write_bytes(host.plist())
    host.discard_first_install()
    assert not host.plist_file.exists()


def test_release_lock_refuses_linked_service_or_lock(tmp_path):
    host = TestHost()
    manager = release.Manager(tmp_path, host)
    shared = tmp_path / "unmanaged"
    shared.mkdir()
    manager.root.symlink_to(shared, target_is_directory=True)
    with pytest.raises(release.Failure), manager.locked():
        pytest.fail("followed service symlink")
    assert not list(shared.iterdir())
    manager.root.unlink()
    manager.root.mkdir()
    (manager.root / "release.lock").symlink_to(shared / "outside")
    with pytest.raises((OSError, release.Failure)), manager.locked():
        pytest.fail("followed release lock symlink")
    assert not list(shared.iterdir())


def test_bootout_waits_until_gateway_finishes_draining(tmp_path, monkeypatch):
    from types import SimpleNamespace

    agent = release.LaunchAgent(tmp_path, 30)
    agent.plist_file = tmp_path / "test.plist"
    agent.plist_file.write_bytes(agent.plist())
    commands = []
    codes = iter([3, 0])

    def probe(version, *args):
        commands.append(args)
        return next(codes)

    def launchctl(command, **kwargs):
        return SimpleNamespace(returncode=int(command[1] == "print" and bool(commands)))

    monkeypatch.setattr(release.sys, "platform", "darwin")
    monkeypatch.setattr(release.subprocess, "run", launchctl)
    monkeypatch.setattr(agent, "command", probe)
    monkeypatch.setattr(release.time, "sleep", lambda _: None)
    agent.stop()
    assert commands == [("health", "--stopped")] * 2
