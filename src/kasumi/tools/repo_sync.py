"""Optional fast-forward of a trusted dedicated checkout, never driven by model arguments."""

import os
import re
import stat
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from kasumi.tools.git import git

SKIPPED = "[自动同步已跳过，结果基于本地 HEAD]\n"
BUSY = (
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "BISECT_LOG",
    "rebase-merge",
    "rebase-apply",
    "sequencer",
    "index.lock",
)


@dataclass(frozen=True)
class Branch:
    ref: str
    commit: str
    upstream: str
    remote: str
    source: str


def _branch(root: Path) -> Branch:
    if any((root / ".git" / name).exists() for name in BUSY):
        raise ValueError
    ref = git(root, "symbolic-ref", "--quiet", "HEAD").decode().strip()
    if not ref.startswith("refs/heads/"):
        raise ValueError
    fields = (
        git(
            root,
            "for-each-ref",
            "--format=%(refname)%00%(objectname)%00%(upstream)%00%(upstream:remotename)%00%(upstream:remoteref)",
            ref,
        )
        .decode()
        .strip()
        .split("\0")
    )
    if len(fields) != 5:
        raise ValueError
    current = Branch(*fields)
    if (
        ref != current.ref
        or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", current.remote)
        or not current.source.startswith("refs/heads/")
        or not current.upstream.startswith(f"refs/remotes/{current.remote}/")
    ):
        raise ValueError
    url = git(root, "remote", "get-url", current.remote).decode().strip()
    parsed = urlsplit(url)
    local = (not parsed.scheme or (parsed.scheme == "file" and not parsed.netloc)) and Path(
        parsed.path
    ).is_absolute()
    if not local and not (
        parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password
    ):
        raise ValueError
    if (
        parsed.query
        or parsed.fragment
        or git(
            root,
            "status",
            "--porcelain=v1",
            "--untracked-files=normal",
            "--ignore-submodules=none",
            "-z",
        )
    ):
        raise ValueError
    return current


def _fetch(root: Path, branch: Branch):
    # No tags, no other branches, no fallback pull strategy, no custom refspecs.
    git(
        root,
        "fetch",
        "--quiet",
        "--no-tags",
        "--no-prune",
        "--no-recurse-submodules",
        "--no-auto-maintenance",
        "--no-write-fetch-head",
        "--refmap=",
        "--",
        branch.remote,
        f"{branch.source}:{branch.upstream}",
    )


def _update(root: Path, cancelled: threading.Event | None):
    before = _branch(root)
    _fetch(root, before)
    new = git(root, "rev-parse", "--verify", before.upstream + "^{commit}").decode().strip()
    if new == before.commit:
        return
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", new):
        raise ValueError
    git(root, "merge-base", "--is-ancestor", before.commit, new)
    if before != _branch(root) or (cancelled and cancelled.is_set()):
        raise ValueError
    git(
        root,
        "merge",
        "--quiet",
        "--ff-only",
        "--no-autostash",
        "--no-overwrite-ignore",
        "--no-edit",
        new,
    )


def synchronize(root: Path, interval: int, cancelled: threading.Event | None) -> str:
    if not interval:
        return ""
    folder = root / ".git"
    if (
        os.name != "posix"
        or not folder.is_dir()
        or folder.is_symlink()
        or (cancelled and cancelled.is_set())
    ):
        return SKIPPED
    import fcntl

    try:
        path = folder / "kasumi-sync"
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CREAT
        fd = os.open(path, flags, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return SKIPPED
            previous = os.read(fd, 16)
            if previous:
                if previous not in {b"ok", b"no"}:
                    return SKIPPED
                if 0 <= time.time() - info.st_mtime < interval:
                    return "" if previous == b"ok" else SKIPPED
            # Record both success and failure so a burst of questions cannot force fetches.
            os.pwrite(fd, b"no", 0)
            _update(root, cancelled)
            os.pwrite(fd, b"ok", 0)
            return ""
        finally:
            os.close(fd)
    except (OSError, subprocess.SubprocessError, ValueError):
        return SKIPPED
