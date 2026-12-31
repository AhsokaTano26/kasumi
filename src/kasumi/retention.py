"""Read-only inventory and conservative retention of managed background artifacts."""

import logging
import os
import re
import shutil
import stat
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from kasumi import source
from kasumi.config import Settings
from kasumi.core.budget import BEIJING
from kasumi.release import Failure, Manager

log = logging.getLogger(__name__)
RECENT = 7
WEEKS = 4
LOG_BYTES = 32 * 1024 * 1024
LOG_FILES = 3
_NAME = re.compile(r"\d{8}-\d{6}-[a-f0-9]{8}", re.ASCII)
_VENV = {
    ".complete",
    ".source.json",
    ".gitignore",
    ".lock",
    "CACHEDIR.TAG",
    "pyvenv.cfg",
    "bin",
    "include",
    "lib",
    "lib64",
    "share",
    "man",
}


def _stamp(name: str) -> datetime | None:
    if _NAME.fullmatch(name):
        try:
            return datetime.strptime(name[:15], "%Y%m%d-%H%M%S")
        except ValueError:
            pass
    return None


def private_folder(path: Path) -> bool:
    try:
        info = path.lstat()
        return (
            stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.geteuid()
            and not info.st_mode & 0o077
            and path.resolve(strict=True) == path
        )
    except (OSError, RuntimeError):
        return False


def private_file(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
        if (
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.geteuid()
            and info.st_nlink == 1
            and not info.st_mode & 0o077
            and path.resolve(strict=True) == path
        ):
            return info
    except (OSError, RuntimeError):
        pass
    return None


def _fingerprint(info: os.stat_result) -> str:
    return f"{info.st_dev}:{info.st_ino}:{info.st_ctime_ns}:{info.st_mtime_ns}:{info.st_size}"


@dataclass(frozen=True)
class Entry:
    path: Path
    info: os.stat_result
    size: int

    def unchanged(self) -> bool:
        try:
            return _fingerprint(self.info) == _fingerprint(self.path.lstat())
        except OSError:
            return False

    @property
    def week(self) -> tuple[int, int]:
        return datetime.fromtimestamp(self.info.st_mtime, BEIJING).isocalendar()[:2]


def _receipt(root: Path, path: Path) -> Path:
    return root / "backup-receipts" / path.stem


def record_backup(root: Path, path: Path) -> None:
    """Only Daemon.backup calls this after SQLite integrity_check. Never tag CLI backups."""
    if not private_folder(root) or path.parent != root.parent / "backups" or not _stamp(path.stem):
        return
    info = private_file(path)
    if not info or path.suffix != ".sqlite3":
        return
    receipt = _receipt(root, path)
    try:
        receipt.parent.mkdir(mode=0o700, exist_ok=True)
        if not private_folder(receipt.parent):
            return
        fd = os.open(receipt, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as out:
            out.write(_fingerprint(info))
    except FileExistsError:
        pass  # A replacement must never inherit the original's approval.
    except OSError:
        log.warning("未能保存自动备份凭据，保留备份文件")


def _recorded(root: Path, path: Path, info: os.stat_result) -> bool:
    receipt = _receipt(root, path)
    meta = private_file(receipt)
    return bool(
        meta
        and meta.st_size <= 160
        and private_folder(receipt.parent)
        and receipt.read_bytes() == _fingerprint(info).encode("ascii")
    )


def _legacy(root: Path) -> set[bytes]:
    """Older QQ-driven upgrades printed a full, exact path after successful backup."""
    logfile = root / "kasumi.log"
    info = private_file(logfile)
    if not info:
        return set()
    prefix = "数据库备份已校验 ".encode() + os.fsencode(root.parent / "backups") + b"/"
    names = set()
    with logfile.open("rb") as stream:
        # Bound work on an existing long-running installation. An omitted file is protected.
        if info.st_size > 2 * LOG_BYTES:
            stream.seek(info.st_size - 2 * LOG_BYTES)
            stream.readline()
        complete = True
        while line := stream.readline(8192):
            if complete and line.startswith(prefix) and line.endswith(b"\n"):
                names.add(line[len(prefix) : -1])
            complete = line.endswith(b"\n")
    return names


def _backup(root: Path, path: Path, legacy: set[bytes]) -> Entry | None:
    stamp = _stamp(path.stem)
    if not stamp or path.suffix != ".sqlite3" or not (info := private_file(path)):
        return None
    if not _recorded(root, path, info):
        receipt = _receipt(root, path)
        if (
            receipt.exists()
            or receipt.is_symlink()
            or os.fsencode(path.name) not in legacy
            or not any(
                -5 <= info.st_mtime - stamp.replace(tzinfo=zone).timestamp() <= 600
                for zone in (BEIJING, UTC, None)
            )
            or abs(info.st_ctime - info.st_mtime) > 600
        ):
            return None
    if any(os.path.lexists(str(path) + suffix) for suffix in ("-journal", "-wal", "-shm")):
        return None
    with path.open("rb") as stream:
        if stream.read(16) != b"SQLite format 3\0":
            return None
    return Entry(path, info, info.st_size)


def _managed(version: Path) -> Path | None:
    if (
        not _stamp(version.name)
        or not private_folder(version)
        or not private_file(version / ".source.json")
        or not private_file(version / ".complete")
        or not (version / "pyvenv.cfg").is_file()
        or (version / "pyvenv.cfg").is_symlink()
        or not (version / "bin" / "kasumi").is_file()
        or (version / "bin").is_symlink()
        or (version / "bin" / "kasumi").is_symlink()
    ):
        return None
    try:
        return source.read_origin(version)[0]
    except Failure:
        return None


def _tree_size(path: Path, device: int) -> int:
    """Count only private installation contents, without following venv symlinks."""
    size = 0
    with os.scandir(path) as entries:
        for entry in entries:
            info = entry.stat(follow_symlinks=False)
            if info.st_dev != device or info.st_uid != os.geteuid():
                raise ValueError
            if stat.S_ISDIR(info.st_mode):
                size += _tree_size(Path(entry.path), device)
            elif stat.S_ISREG(info.st_mode):
                if entry.name.endswith(
                    (".sqlite", ".sqlite3", ".db", ".bak", ".dump")
                ) or entry.name in {".env", "kasumi.toml.local"}:
                    raise ValueError
                size += info.st_size
            elif not stat.S_ISLNK(info.st_mode):
                raise ValueError
    return size


def _release(path: Path, project: Path) -> Entry | None:
    try:
        if _managed(path) != project or any(p.name not in _VENV for p in path.iterdir()):
            return None
        info = path.lstat()
        if info.st_dev != path.parent.stat().st_dev:
            return None
        return Entry(path, info, _tree_size(path, info.st_dev))
    except (OSError, ValueError, RecursionError):
        return None


def archives(root: Path) -> list[Entry]:
    folder = root / "log-history"
    if not private_folder(folder):
        return []
    found = []
    for p in folder.iterdir():
        if (
            p.suffix == ".log"
            and p.stem.startswith("kasumi-")
            and _stamp(p.stem[7:])
            and (info := private_file(p))
        ):
            found.append(Entry(p, info, info.st_size))
    return sorted(found, key=lambda x: x.info.st_mtime_ns, reverse=True)


@dataclass
class Plan:
    root: Path
    current: Path
    previous: Path
    project: Path
    backups: list[Entry] = field(default_factory=list)
    weekly: list[Entry] = field(default_factory=list)
    expired: list[Entry] = field(default_factory=list)
    releases: list[Entry] = field(default_factory=list)
    logs: list[Entry] = field(default_factory=list)
    protected_backups: int = 0
    protected_releases: int = 0
    rotate: bool = False

    @property
    def size(self) -> int:
        return sum(item.size for item in (*self.expired, *self.releases, *self.logs))

    def describe(self) -> str:
        lines = [
            f"保留当前版 {self.current.name} 和上版 {self.previous.name}",
            f"保留最近 {len(self.backups[:RECENT])} 份自动备份，另留 {len(self.weekly)} 份周快照。"
            f"跳过手工或来源未确认的备份目录项 {self.protected_backups} 个，其他版本 {self.protected_releases} 个。",
            f"后台日志 {'达到轮转阈值' if self.rotate else '暂不轮转'}，保留最近 {LOG_FILES} 卷归档。",
        ]
        for kind, items in (
            ("旧备份", self.expired),
            ("旧版本", self.releases),
            ("日志归档", self.logs),
        ):
            lines.extend(
                f"可清理 {kind} {item.path.name} · {item.size / 2**20:.1f} MiB" for item in items
            )
        lines.append(f"预计可释放 {self.size / 2**20:.1f} MiB。仅预览，未修改任何文件。")
        return "\n".join(lines)


def inventory(settings: Settings) -> Plan:
    manager = Manager(settings.home.resolve(), None, directory="background")
    root = manager.root
    folder = root.parent / "backups"
    if not private_folder(root) or not private_folder(root / "releases"):
        raise Failure("未发现可核实的私有后台发布目录，保留所有文件。")
    current = manager.link("current")
    previous = manager.link("previous")
    if not (
        current
        and previous
        and current != previous
        and (project := _managed(current))
        and _managed(previous) == project
    ):
        raise Failure("无法确认同一项目的当前版和独立上版，保留所有文件。")
    plan = Plan(root, current, previous, project)
    if private_folder(folder):
        legacy = _legacy(root)
        for path in sorted(folder.iterdir()):
            if item := _backup(root, path, legacy):
                plan.backups.append(item)
            else:
                plan.protected_backups += 1
    plan.backups.sort(key=lambda b: b.info.st_mtime_ns, reverse=True)
    weeks = set()
    for item in plan.backups[RECENT:]:
        if len(weeks) < WEEKS and item.week not in weeks:
            weeks.add(item.week)
            plan.weekly.append(item)
        else:
            plan.expired.append(item)
    for path in sorted((root / "releases").iterdir()):
        if path in (current, previous):
            continue
        if item := _release(path, project):
            plan.releases.append(item)
        else:
            plan.protected_releases += 1
    info = private_file(root / "kasumi.log")
    plan.rotate = bool(info and info.st_size >= LOG_BYTES)
    if plan.rotate:
        plan.logs = archives(root)[LOG_FILES - 1 :]
    return plan


def prune(plan: Plan) -> tuple[int, int, int]:
    """Caller owns the publication lock and has proved a successful upgrade."""
    root = plan.root
    manager = Manager(root.parent, None, directory="background")
    folders = (root, root / "releases", root.parent / "backups")

    def stable():
        if (
            not all(map(private_folder, folders))
            or manager.link("current") != plan.current
            or manager.link("previous") != plan.previous
            or _managed(plan.current) != plan.project
            or _managed(plan.previous) != plan.project
        ):
            raise Failure("版本或备份目录已改变，中止清理。")

    stable()
    if (
        not plan.backups
        or plan.backups[0].info.st_mtime_ns < (plan.current / ".complete").stat().st_mtime_ns
        or any(not item.unchanged() for item in plan.backups)
    ):
        raise Failure("缺少本次升级的完整自动备份凭据，保留所有文件。")
    # Adopt only the exact files confirmed by old controllers. Thereafter the
    # inode and change time must also match, even after the old log rotates.
    for entry in plan.backups:
        if not _recorded(root, entry.path, entry.info) and entry.unchanged():
            record_backup(root, entry.path)
    if any(not _recorded(root, b.path, b.info) for b in plan.backups):
        raise Failure("自动备份凭据未能完整核实，保留所有文件。")
    backups = releases = freed = 0
    for item in reversed(plan.expired):
        stable()
        if (
            item.path.parent != folders[2]
            or not item.unchanged()
            or not _backup(root, item.path, set())
        ):
            continue
        item.path.unlink()
        _receipt(root, item.path).unlink(missing_ok=True)
        backups += 1
        freed += item.size
    if shutil.rmtree.avoids_symlink_attacks:
        for item in plan.releases:
            stable()
            path = item.path
            if (
                path.parent != folders[1]
                or path in (plan.current, plan.previous)
                or not item.unchanged()
                or not (fresh := _release(path, plan.project))
                or fresh.size != item.size
                or not item.unchanged()
            ):
                continue
            shutil.rmtree(path)
            releases += 1
            freed += item.size
    return backups, releases, freed
