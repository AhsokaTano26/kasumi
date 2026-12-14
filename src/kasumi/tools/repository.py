"""Read a curated Git snapshot. Neither revision names nor git arguments come from the model."""

import os
import re
import subprocess
import time
from pathlib import Path
from typing import Literal

from pydantic import Field

from kasumi.config import Options, Repository
from kasumi.core.patterns import pattern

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
    action: Literal["tree", "find", "read", "search", "regex", "status", "log"]
    path: str
    query: str
    start: int
    limit: int = Field(0, ge=0, le=200)
    depth: int = Field(0, ge=0, le=20)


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


def _search(root: Path, files: dict[str, tuple[str, int]], args: Query, limit: int) -> str:
    query = args.query
    if not query or len(query) > 120:
        raise ValueError
    expression = pattern(query) if args.action == "regex" else None
    term = query.casefold()
    skip = args.start - 1
    take = args.limit or 100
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
    deadline = time.monotonic() + 1
    for name, oid in selected.items():
        head = raw.index(b"\n", pos)
        part, kind, length = raw[pos:head].split()
        if kind != b"blob" or part.decode() != oid or int(length) != files[name][1]:
            raise ValueError
        end = head + 1 + int(length)
        for number, line in _lines(raw[head + 1 : end]):
            if expression:
                if time.monotonic() >= deadline:
                    raise TimeoutError
                match = expression.search(line, timeout=0.01)
                offset = match.start() if match else -1
            else:
                offset = line.casefold().find(term)
            if offset < 0:
                continue
            if skip:
                skip -= 1
                continue
            start = max(0, offset - 80)
            body += f"{name}:{number} {line[start : start + 300]}\n"
            take -= 1
            if len(body) >= limit or not take:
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
                if len(body) >= limit or (args.limit and i >= args.start + args.limit - 1):
                    break
        return body or "无可读文字。"
    if args.action in {"tree", "find"}:
        entries = list(files)
        if args.action == "find":
            if not 1 <= len(args.query) <= 120:
                raise ValueError
            term = args.query.casefold()
            entries = [name for name in entries if term in name.casefold()]
        elif args.depth:
            depth = args.depth + (path.count("/") + 1 if path else 0)
            entries = list(
                dict.fromkeys(
                    "/".join(name.split("/")[:depth]) + "/" if name.count("/") >= depth else name
                    for name in entries
                )
            )
        offset = args.start - 1
        return "\n".join(entries[offset : offset + (args.limit or 200)]) or "没有可列出的文件。"
    if args.action in {"search", "regex"}:
        return _search(root, files, args, limit)
    if args.action == "log":
        if path and not files:
            raise ValueError
        log = _git(
            root,
            "--literal-pathspecs",
            "log",
            f"-{min(50, args.limit or 10)}",
            f"--skip={args.start - 1}",
            "--format=%h %as %s",
            "HEAD",
            "--",
            *([path] if path else []),
        )
        return "\n".join(v for _, v in _lines(log)) or "没有提交记录。"
    head = _git(root, "log", "-1", "--format=%h %as %s", "HEAD")
    changes = _git(
        root, "status", "--porcelain=v1", "--no-renames", "--ignore-submodules=all", "-uno", "-z"
    )
    touched = [s for s in changes.decode(errors="replace").split("\0") if s[3:] in files]
    return "\n".join(
        filter(
            None,
            [
                repository.name or args.repo,
                repository.description,
                "HEAD " + " ".join(v for _, v in _lines(head)),
                "\n".join(touched) or "可见跟踪文件无变更。",
            ],
        )
    )
