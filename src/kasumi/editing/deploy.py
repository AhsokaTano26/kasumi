"""One approved change, under the same release lock as up, restart and rollback."""

import asyncio
import json
import os
import re
import sqlite3
import subprocess
import tempfile
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from kasumi import source
from kasumi.config import Settings
from kasumi.editing.review import Approval, Book
from kasumi.editing.workspace import WRITABLE, ChangeError, Changes, Snapshot, _raw
from kasumi.notice import Ticket
from kasumi.release import Failure, Manager, release_name, run_step
from kasumi.runtime import ModelError, Request
from kasumi.runtime.openai import Runtime
from kasumi.tools.git import git

_COPY = re.compile(
    r"(?:pyproject\.toml|uv\.lock|README\.md|LICENSE|tests/test_\w+\.py|"
    r"src/kasumi/(?:[a-z_]+/)?\w+\.py|src/kasumi/templates/(?:\w+\.md|kasumi\.toml))"
)
_TESTS = (
    "commands",
    "conversation",
    "engine",
    "group_context",
    "background",
    "harness",
    "harness_flow",
    "prompt_cache",
    "diagnose",
    "inspection",
    "quoted_images",
    "model_logging",
    "drawing",
    "live",
    "qq_markdown",
    "edit_review",
)


async def generate(settings: Settings, request: Request, guard: Callable[[], None]) -> str:
    async with Runtime(settings.openai) as model:
        guard()
        # Recheck before reading a source slice and before returning it to the model.
        guarded = replace(request, progress=lambda _: guard())
        task = asyncio.create_task(model.generate(guarded))
        try:
            while not task.done():
                guard()
                await asyncio.wait([task], timeout=0.5)
            result = task.result()
            if not isinstance(result, str):
                raise ChangeError("改码模型未返回文本。")
            return result
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


def _check_checkout(root: Path):
    source.require_idle_git(root)
    if git(
        root,
        "status",
        "--porcelain=v1",
        "--untracked-files=no",
        "--",
        "tests",
        "pyproject.toml",
        "uv.lock",
    ):
        raise ChangeError("测试或构建文件有本地改动。")


def stage(root: Path, folder: Path, changes: Changes, installed: str) -> str:
    """Copy tracked build inputs and tests. Never copy the .env, .git or runtime home."""
    _check_checkout(root)
    for item in git(
        root,
        "ls-tree",
        "-rz",
        "HEAD",
        "--",
        "src/kasumi",
        "tests",
        "pyproject.toml",
        "uv.lock",
        "README.md",
        "LICENSE",
    ).split(b"\0"):
        if not item:
            continue
        meta, _, raw_name = item.partition(b"\t")
        name = os.fsdecode(raw_name)
        if not _COPY.fullmatch(name) or not meta.startswith(b"100644 blob "):
            continue
        dest = folder / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(_raw(root / name))
    if source.digest(folder) != installed:
        raise ChangeError("待测副本与运行版本不一致。")
    for name, (before, after) in changes.files.items():
        path = folder / name
        if path.read_bytes() != before:
            raise ChangeError("候选文件与原始快照不一致。")
        path.write_bytes(after)
    return source.digest(folder)


def _lint_hint(output: bytes, folder: Path) -> str:
    """Only forward Ruff's diagnostic ID and a validated business module location."""
    try:
        first = json.loads(output)[0]
        code = first["code"]
        row = first["location"]["row"]
        name = Path(first["filename"]).relative_to(folder).as_posix()
        if (
            name in WRITABLE
            and re.fullmatch(r"[A-Z]{1,8}[0-9]{1,5}", code)
            and type(row) is int
            and 0 < row < 256000
        ):
            return f"（{code}，{Path(name).name} 第 {row} 行）"
    except (KeyError, IndexError, TypeError, ValueError, RecursionError):
        pass
    return ""


def check(manager: Manager, folder: Path):
    """Only fixed checks, fixed paths and a disposable HOME, without bot credentials."""
    bin_dir = manager.project / ".venv/bin"
    run_tests = (
        "import sys; from pathlib import Path; "
        "sys.path.insert(0, str(Path.cwd() / 'src')); import kasumi,pytest; "
        "assert Path(kasumi.__file__).resolve().is_relative_to(Path.cwd() / 'src'); "
        "sys.exit(pytest.main(sys.argv[1:]))"
    )
    for label, command in (
        (
            "Ruff 检查",
            [str(bin_dir / "ruff"), "check", "--no-cache", "--output-format=json", "src/kasumi"],
        ),
        (
            "本地回归测试",
            [
                str(bin_dir / "python"),
                "-I",
                "-B",
                "-c",
                run_tests,
                "-q",
                "-p",
                "pytest_asyncio.plugin",
                "-p",
                "no:cacheprovider",
                *(f"tests/test_{name}.py" for name in _TESTS),
            ],
        ),
    ):
        print(f"改码 · {label}", flush=True)
        result = run_step(
            command,
            cwd=folder,
            guard=manager.guard,
            timeout=75,
            env={
                "HOME": str(folder),
                "PATH": os.defpath,
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                "TMPDIR": str(folder),
                "LANG": "en_US.UTF-8",
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if "--output-format=json" in command else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if result.returncode:
            detail = _lint_hint(result.stdout, folder) if result.stdout else ""
            raise ChangeError(f"{label}未通过{detail}。")


def _audit(home: Path, ref: str, changes: Changes):
    folder = home / "changes"
    if folder.is_symlink():
        raise ChangeError("改动记录目录不能是链接。")
    folder.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(
        folder / (ref + ".diff"), os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(changes.diff)
        f.flush()
        os.fsync(f.fileno())


def _run(
    manager: Manager,
    ticket: Ticket,
    installed: str,
    verify: Callable[[], None],
    book: Book,
    approval: Approval,
) -> Changes:
    root = manager.project
    settings = manager.host.settings
    manager.phase("edit")
    verify()
    if root != Path.cwd() or source.digest(root) != installed:
        raise ChangeError("本地源码和运行版本不一致，请先核对。")
    _check_checkout(root)
    head = git(root, "rev-parse", "HEAD")
    snapshot = Snapshot.capture(root, managed=book.managed())
    request = snapshot.request(settings, approval, "#" + ticket.change)
    print(f"改码 #{ticket.change} · 已核实授权，开始生成", flush=True)
    answer = asyncio.run(generate(settings, request, verify))
    changes = snapshot.prepare(answer)
    verify()
    manager.phase("test")
    with tempfile.TemporaryDirectory(prefix="kasumi-edit-") as tmp:
        folder = Path(tmp).resolve()
        candidate = stage(root, folder, changes, installed)
        check(manager, folder)
        verify()
        if source.digest(folder) != candidate:
            raise ChangeError("测试期间候选文件发生变化。")
        name = release_name()
        manager.build(name, checkout=folder)
    if source.read_origin(manager.version(name)) != (root, candidate):
        raise ChangeError("构建版本与候选代码不匹配。")

    def install():
        verify()
        _check_checkout(root)
        if git(root, "rev-parse", "HEAD") != head or source.digest(root) != installed:
            raise ChangeError("检查期间源码发生变化。")
        _audit(settings.home, ticket.change, changes)
        changes.apply()
        if source.digest(root) != candidate:
            raise ChangeError("写入后源码与候选版本不一致。")
        verify()

    try:
        manager.activate(name, before_switch=install)
    except BaseException:
        changes.restore()
        raise
    return changes


def deploy(manager: Manager, ticket: Ticket, installed: str, verify: Callable[[], None]):
    settings = manager.host.settings
    try:
        with closing(
            sqlite3.connect(settings.database.as_uri() + "?mode=rw", uri=True, timeout=5)
        ) as db:
            book = Book(db, settings.qq.app_id)
            approval = book.claim(ticket, settings)
            try:
                changes = _run(manager, ticket, installed, verify, book, approval)
            except BaseException as error:
                # Never pass raw model text, test output, local paths or exceptions to QQ.
                reason = (
                    str(error)
                    if isinstance(error, ChangeError)
                    else (
                        "生成改动失败。"
                        if isinstance(error, ModelError)
                        else "检查或发布失败，请查看本地日志。"
                    )
                )
                book.finish(ticket.change, reason)
                print(f"改码 #{ticket.change} · {reason}（{type(error).__name__}）", flush=True)
                raise
            book.finish(
                ticket.change,
                f"检查通过，更新了 {len(changes.files)} 个文件。",
                files={k: v[1] for k, v in changes.files.items()},
            )
    except Failure:
        raise
    except Exception as exc:
        raise Failure(f"改码 #{ticket.change} 未完成（{type(exc).__name__}）。") from None
