"""Local storage policy. Every removal test operates in its own disposable home."""

import json
import os
import sqlite3
import sys
import time
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

import pytest
from test_cli import cli

from kasumi import maintenance, retention
from kasumi.config import QQ, ConfigError, Service, Settings, load
from kasumi.core.budget import BEIJING
from kasumi.daemon import Daemon
from kasumi.release import Failure, Manager
from kasumi.service import Health, instance_lock
from kasumi.tools import telemetry


def file(path, data=b""):
    path.write_bytes(data)
    path.chmod(0o600)
    return path


def release(root, n, project=None):
    version = root / "releases" / f"20261230-000000-{n:08x}"
    version.mkdir(mode=0o700)
    (version / "bin").mkdir()
    file(version / "bin/kasumi", b"launcher").chmod(0o700)
    file(version / "pyvenv.cfg")
    file(
        version / ".source.json",
        json.dumps({"project": str(project or root.parent.parent), "digest": "0" * 64}).encode(),
    )
    file(version / ".complete")
    return version


def snapshot(root, n, stamp=None, *, tag=True):
    stamp = stamp if stamp is not None else time.time()
    name = datetime.fromtimestamp(stamp, BEIJING).strftime("%Y%m%d-%H%M%S") + f"-{n:08x}.sqlite3"
    path = file(root.parent / "backups" / name)
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE example(i int)")
    os.utime(path, (stamp, stamp))
    if tag:
        retention.record_backup(root, path)
    return path


@pytest.fixture
def setup(tmp_path):
    cfg = Settings(
        home=tmp_path.resolve() / "state", qq=QQ(app_id="123"), service=Service(auto_cleanup=True)
    )
    manager = Manager(cfg.home, None, directory="background")
    root = manager.root
    root.mkdir(mode=0o700, parents=True)
    (root / "releases").mkdir(mode=0o700)
    (cfg.home / "backups").mkdir(mode=0o700)
    versions = [release(root, i) for i in range(3)]
    manager.switch("current", versions[2])
    manager.switch("previous", versions[1])
    file(root / "kasumi.log")
    return cfg, manager, versions


def test_default_is_off_and_cli_preview_never_initializes_a_service(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert not load(env={}).service.auto_cleanup
    assert load(env={"KASUMI_AUTO_CLEANUP": "true"}).service.auto_cleanup
    with pytest.raises(ConfigError):
        load(env={"KASUMI_AUTO_CLEANUP": "maybe"})
    result = cli(tmp_path, "cleanup", "--dry-run")
    assert "保留所有文件" in result.stderr and not (tmp_path / "state").exists()


def test_recent_plus_four_weekly_snapshots_and_no_manual_sweeps(tmp_path, setup):
    cfg, manager, versions = setup
    root = manager.root
    now = time.time() + 2
    snapshots = [
        snapshot(root, i, now - days * 86400)
        for i, days in enumerate(
            [0, 1, 2, 3, 4, 5, 6, 7, 8, 10, 13, 14, 15, 21, 22, 25, 27, 31, 45, 60, 67]
        )
    ]
    manual = file(cfg.home / "backups" / "do-not-print-my-name.sqlite3", b"private")
    lookalike = snapshot(root, 300, now - 150 * 86400, tag=False)
    skipped = release(root, 300)
    file(skipped / "manual.bak", b"manual")
    assert len(retention.inventory(cfg).weekly) == 4
    before = set(cfg.home.rglob("*"))
    result = cli(tmp_path, "cleanup", "--dry-run", env={"KASUMI_AUTO_CLEANUP": "true"})
    assert result.returncode == 0 and "仅预览" in result.stdout and "7 份自动备份" in result.stdout
    assert "4 份周快照" in result.stdout and "do-not-print" not in result.stdout
    assert before == set(cfg.home.rglob("*"))
    plan = retention.inventory(cfg)
    assert [b.path for b in plan.backups[:7]] == snapshots[:7]
    assert len({b.week for b in plan.weekly}) == 4
    assert len(plan.expired) == len(snapshots) - 11
    for keep in plan.weekly:
        assert keep.info.st_mtime_ns == max(
            b.info.st_mtime_ns for b in plan.backups[7:] if b.week == keep.week
        )
    removed, releases, freed = retention.prune(plan)
    assert removed == len(snapshots) - 11 and releases == 1 and freed == plan.size
    assert all(p.exists() for p in snapshots[:7])
    assert all(p.path.exists() for p in plan.weekly)
    assert manual.read_bytes() == b"private" and lookalike.exists()
    assert not versions[0].exists() and skipped.is_dir()
    assert manager.link("current") == versions[-1] and manager.link("previous") == versions[-2]
    assert not retention.inventory(cfg).size


def test_old_controller_adoption_requires_real_log_receipt_and_stable_identity(setup):
    cfg, manager, _ = setup
    root = manager.root
    proven = snapshot(root, 41, tag=False)
    fake = snapshot(root, 42, tag=False)
    stale = snapshot(root, 43, time.time() - 3600, tag=False)
    data = f"数据库备份已校验 {proven}\n资料 数据库备份已校验 {fake}\n数据库备份已校验 {stale}\n"
    file(root / "kasumi.log", data.encode())
    plan = retention.inventory(cfg)
    assert [e.path for e in plan.backups] == [proven]
    retention.prune(plan)
    file(root / "kasumi.log")
    assert [e.path for e in retention.inventory(cfg).backups] == [proven]
    original = proven.read_bytes()
    proven.unlink()
    file(proven, original)
    file(root / "kasumi.log", data.encode())
    assert not retention.inventory(cfg).backups


def test_manual_backup_named_like_daemon_backup_is_not_registered(setup):
    cfg, manager, _ = setup
    cfg.database.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(cfg.database)) as db:
        db.execute("CREATE TABLE m(x)")
    from kasumi.service import backup

    manual = cfg.home / "backups" / "20261230-115530-11111111.sqlite3"
    backup(cfg, manual)
    Daemon(cfg, None, 5).backup(manager.link("current"))
    plan = retention.inventory(cfg)
    assert len(plan.backups) == 1 and plan.backups[0].path != manual
    assert manual.exists() and plan.protected_backups == 1


@pytest.mark.parametrize(
    "change",
    ["missing", "outside", "unready", "hardlink", "journal", "rewrite", "symlink", "link-change"],
)
def test_refuse_incomplete_or_changed_backup_or_release(setup, tmp_path, change):
    cfg, manager, versions = setup
    root = manager.root
    path = snapshot(root, 111)
    if change == "missing":
        path.unlink()
    elif change == "outside":
        (versions[0] / ".source.json").write_text(
            json.dumps({"project": str(tmp_path.parent), "digest": "f" * 64})
        )
    elif change == "unready":
        (versions[0] / ".complete").unlink()
    elif change == "hardlink":
        os.link(path, tmp_path / "outside")
    elif change == "journal":
        file(Path(str(path) + "-wal"))
    elif change == "symlink":
        (versions[0] / ".complete").unlink()
        (versions[0] / ".complete").symlink_to(versions[2] / ".complete")
    plan = retention.inventory(cfg)
    if change in {"unready", "outside", "symlink"}:
        assert not plan.releases
        retention.prune(plan)
    else:
        if change == "rewrite":
            path.write_bytes(b"manual replacement")
        elif change == "link-change":
            manager.switch("previous", versions[0])
        with pytest.raises(Failure):
            retention.prune(plan)
    assert all(v.is_dir() for v in versions)


@contextmanager
def activation(setup, monkeypatch, *, phase="verify", rollback=False):
    cfg, manager, versions = setup
    root = manager.root
    admin = Health(cfg)
    monkeypatch.setattr(sys, "prefix", str(versions[2]))
    if rollback:
        manager.switch("previous", versions[2])
    with instance_lock(root / "worker.lock") as (launch, _), admin.exclusive():
        admin.launch = launch
        admin.write("ready")
        with manager.locked():
            manager.phase(phase)
            seen = maintenance.witness(cfg, admin)
            if seen:
                assert maintenance.finish(cfg, admin, seen) is None
        yield cfg, manager, admin, seen


def test_release_commit_requires_previous_to_move_and_runs_only_once(setup, monkeypatch):
    cfg, manager, versions = setup
    manager.switch("previous", versions[0])
    snapshot(manager.root, 70)
    with activation(setup, monkeypatch) as (_, _, health, seen):
        assert seen and not maintenance.finish(cfg, health, seen)
        manager.switch("previous", versions[1])
        assert maintenance.finish(cfg, health, seen)
        assert not maintenance.finish(cfg, health, seen)
        assert not versions[0].exists() and versions[1].exists()


@pytest.mark.parametrize(
    "failure",
    [
        "disabled",
        "rollback",
        "recover",
        "manual",
        "new-lock",
        "other-worker",
        "offline",
        "panel",
        "stop",
        "source",
    ],
)
def test_restart_and_failed_switch_are_not_successful_upgrades(setup, monkeypatch, failure):
    cfg, manager, versions = setup
    if failure == "disabled":
        cfg.service.auto_cleanup = False
    root = manager.root
    snapshot(root, 71)
    manager.switch("previous", versions[0])
    with activation(
        setup,
        monkeypatch,
        phase="recover" if failure == "recover" else "verify",
        rollback=failure == "rollback",
    ) as (_, _, health, seen):
        if failure in ("disabled", "rollback", "recover"):
            assert not seen
            return
        assert seen
        if failure != "manual":
            manager.switch("previous", versions[1])
        if failure == "new-lock":
            file(root / "replacement", b"verify").replace(root / "release.lock")
        if failure == "other-worker":
            health.launch = "a" * 32
        if failure == "offline":
            health.write("connecting")
        if failure == "panel":
            health.panel = "b" * 32
        if failure == "stop":
            file(root / f"{health.launch}.stop")
        if failure == "source":
            manager.switch("current", versions[1])
        assert not maintenance.finish(cfg, health, seen)
        assert all(v.is_dir() for v in versions)


def test_log_rotation_tracks_both_descriptors_only_and_keeps_diagnostics(setup, monkeypatch):
    cfg, manager, _ = setup
    root = manager.root
    live = root / "kasumi.log"
    monkeypatch.setattr(retention, "LOG_BYTES", 32)
    monkeypatch.setattr(telemetry, "_LIMIT", 90)
    folder = root / "log-history"
    folder.mkdir(mode=0o700)
    protected = file(folder / "20261231-123456-1234abcd.log", b"archived manually")
    with live.open("ab", buffering=0) as one, live.open("ab", buffering=0) as two:
        fds = (one.fileno(), two.fileno())
        for i in range(5):
            one.write(f"line-stdout-{i} -----------\n".encode())
            two.write(f"line-stderr-{i} -----------\n".encode())
            old = live.read_bytes()
            assert retention.inventory(cfg).rotate
            assert len(retention.inventory(cfg).logs) == int(i >= 3)
            maintenance.maintain_logs(root, fds)
            assert not live.read_bytes() and live.stat().st_mode & 0o077 == 0
            files = retention.archives(root)
            assert len(files) == min(i + 1, 3) and files[0].path.read_bytes() == old
            assert all(b"archived manually" not in f.path.read_bytes() for f in files)
            one.write(b"after\n")
            tail = telemetry._tail(cfg.home)
            assert (
                len(tail) <= 90
                and f"line-stderr-{i}".encode() in tail
                and tail.endswith(b"after\n")
            )
        assert protected.read_bytes() == b"archived manually"
        retention.archives(root)[0].path.chmod(0o644)
        assert b"line-stderr-4" not in telemetry._tail(cfg.home)
        live.chmod(0o644)
        assert not telemetry._tail(cfg.home)


def test_rotation_never_overwrites_foreign_or_misdirected_log(setup, tmp_path, monkeypatch):
    _, manager, _ = setup
    root = manager.root
    live = file(root / "kasumi.log", b"logs")
    other = file(tmp_path / "other", b"manual")
    monkeypatch.setattr(retention, "LOG_BYTES", 1)
    with live.open("ab", buffering=0) as one, other.open("ab", buffering=0) as two:
        assert not maintenance._rotate(root, (one.fileno(), two.fileno()))
        (root / "log-history").symlink_to(tmp_path, target_is_directory=True)
        assert not maintenance._rotate(root, (one.fileno(),))
    assert live.read_bytes() == b"logs" and other.read_bytes() == b"manual"


def test_rotation_failure_preserves_existing_file_and_writers(setup, monkeypatch):
    _, manager, _ = setup
    root = manager.root
    live = file(root / "kasumi.log", b"logs")
    monkeypatch.setattr(retention, "LOG_BYTES", 1)

    def fail(*_):
        raise OSError("disk busy")

    monkeypatch.setattr(maintenance.os, "replace", fail)
    with live.open("ab", buffering=0) as stream:
        with pytest.raises(OSError):
            maintenance._rotate(root, (stream.fileno(),))
        stream.write(b"tail")
    assert live.read_bytes() == b"logstail" and live.stat().st_nlink == 1
    assert not retention.archives(root) and not list(root.glob(".new-log-*"))


def test_nested_foreign_files_and_links_are_protected(setup, tmp_path):
    cfg, manager, versions = setup
    outside = file(tmp_path / "external", b"protect")
    (versions[0] / "bin" / "python").symlink_to(outside)
    manual = release(manager.root, 118)
    extra = file(manual / "bin" / "backup.sqlite3", b"private")
    snapshot(manager.root, 102)
    plan = retention.inventory(cfg)
    assert len(plan.releases) == 1 and plan.protected_releases == 1
    retention.prune(plan)
    assert not versions[0].exists() and outside.read_bytes() == b"protect"
    assert extra.read_bytes() == b"private"


def test_failed_verification_cannot_make_an_old_snapshot_look_fresh(setup):
    cfg, manager, versions = setup
    snapshot(manager.root, 75, time.time() - 86400)
    with pytest.raises(Failure):
        retention.prune(retention.inventory(cfg))
    assert all(v.exists() for v in versions)
