"""Read a curated Git snapshot. Neither revision names nor git arguments come from the model."""

import os
import re
import subprocess
from pathlib import Path
from typing import Literal

from kasumi.config import Options, Repository

BLOCKED = re.compile(
    r"(^|/)(?:\.|node_modules/|vendor/|__pycache__/|id_(?:rsa|ed25519)|kasumi\.toml)|"
    r"(?:secret|credential|password|token|private_key|passwd)|\.(?:pem|key|crt|p12|pfx|env|kdbx|db|sqlite3?)$",
    re.I,
)
SENSITIVE = re.compile(
    r"(?:-----BEGIN .*PRIVATE KEY-----|(?:api[_-]?key|password|access[_-]?token|secret)\s*[:=]\s*\S+|sk-[\w-]{20,})",
    re.I,
)


class Query(Options):
    repo: str
    action: Literal["tree", "read", "search", "status", "log"]
    path: str
    query: str
    start: int


def _git(root: Path, *args: str, stdin: bytes = b"") -> bytes:
    result = subprocess.run(
        [
            "git",
            "--no-pager",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "log.showSignature=false",
            *args,
        ],
        cwd=root,
        input=stdin,
        timeout=5,
        capture_output=True,
        check=True,
        env={
            "PATH": os.getenv("PATH", os.defpath),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "LC_ALL": "C",
        },
    )
    return result.stdout


def _files(root: Path) -> dict[str, tuple[str, int]]:
    if root.is_symlink() or not (root / ".git").exists():
        raise ValueError
    prefix = _git(root, "rev-parse", "--show-toplevel").decode().strip()
    if Path(prefix).resolve() != root.resolve():
        raise ValueError
    files = {}
    for item in _git(root, "ls-tree", "-rlz", "HEAD").split(b"\0"):
        if not item:
            continue
        attrs, _, name = item.partition(b"\t")
        mode, kind, oid, size = attrs.split()
        if mode not in (b"100644", b"100755") or kind != b"blob" or int(size) > 512_000:
            continue
        path = name.decode(errors="replace")
        if BLOCKED.search(path) or not path.isprintable() or "\ufffd" in path:
            continue
        files[path] = (oid.decode("ascii"), int(size))
    return files


def _lines(raw: bytes):
    if b"\0" in raw:
        return
    try:
        lines = raw.decode("utf-8-sig").splitlines()
    except UnicodeError:
        return
    for n, line in enumerate(lines, 1):
        yield n, "[已隐藏]" if SENSITIVE.search(line) else line


def _search(root: Path, files: dict[str, tuple[str, int]], query: str, limit: int) -> str:
    if not query or len(query) > 120:
        raise ValueError
    selected = {}
    remaining = 8_000_000
    for name, (oid, size) in files.items():
        if len(selected) >= 1500 or remaining < size:
            break
        selected[name] = oid
        remaining -= size
    batch = "\n".join(selected.values()).encode() + b"\n"
    raw = _git(root, "cat-file", "--batch", stdin=batch)
    pos = 0
    body = ""
    for name, oid in selected.items():
        head = raw.index(b"\n", pos)
        part, kind, length = raw[pos:head].split()
        if kind != b"blob" or part.decode() != oid or int(length) != files[name][1]:
            raise ValueError
        end = head + 1 + int(length)
        for number, line in _lines(raw[head + 1 : end]):
            if query.casefold() in line.casefold():
                body += f"{name}:{number} {line[:300]}\n"
                if len(body) >= limit:
                    return body
        pos = end + 1
    if len(selected) < len(files):
        body += "[只检索了部分文件，可用 path 限定目录]"
    return body or "没有命中。"


def run(repository: Repository, args: Query, limit: int) -> str:
    root = Path(repository.path)
    files = _files(root)
    path = args.path.rstrip("/")
    if (
        args.path.startswith("/")
        or "\\" in path
        or ".." in path.split("/")
        or not 1 <= args.start <= 1_000_000
    ):
        raise ValueError
    if path:
        files = {k: v for k, v in files.items() if k == path or k.startswith(path + "/")}
    if args.action == "read":
        if path not in files:
            raise ValueError
        blob = _git(root, "cat-file", "blob", files[path][0])
        body = ""
        for i, line in _lines(blob):
            if i >= args.start:
                body += f"{i} {line}\n"
                if len(body) >= limit:
                    break
        return body or "无可读文字。"
    if args.action == "tree":
        return "\n".join(list(files)[args.start - 1 : args.start + 199]) or "没有可列出的文件。"
    if args.action == "search":
        return _search(root, files, args.query, limit)
    if args.action == "log":
        log = _git(root, "log", "-10", "--format=%h %as %s", "HEAD").decode(errors="replace")
        return "\n".join(v for _, v in _lines(log.encode()))
    changes = _git(
        root, "status", "--porcelain=v1", "--no-renames", "--ignore-submodules=all", "-uno", "-z"
    )
    return (
        "\n".join(s for s in changes.decode(errors="replace").split("\0") if s[3:] in files)
        or "跟踪文件无变更。"
    )
