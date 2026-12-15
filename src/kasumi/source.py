"""Track runtime inputs and fast-forward only the deployment's configured upstream."""

import hashlib
import json
import os
import re
import stat
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

from kasumi.release import Failure, run_step


def digest(project: Path) -> str:
    package = project / "src/kasumi"
    if (
        not (package / "__init__.py").is_file()
        or (project / "src").is_symlink()
        or package.is_symlink()
    ):
        raise Failure("未找到原发布使用的 Kasumi 源码。")
    paths = [project / "uv.lock", project / "pyproject.toml"]

    def collect(folder: Path):
        for path in folder.iterdir():
            if (
                path.name.startswith(".")
                or path.name == "__pycache__"
                or path.suffix in (".pyc", ".pyo")
            ):
                continue
            if path.is_symlink():
                raise Failure("源码目录包含符号链接，未自动发布。")
            if path.is_dir():
                collect(path)
            else:
                paths.append(path)

    collect(package)
    result = hashlib.sha256()
    for path in sorted(paths):
        if not stat.S_ISREG(path.lstat().st_mode):
            raise Failure("构建输入需要是普通文件。")
        result.update(os.fsencode(path.relative_to(project)) + b"\0")
        with path.open("rb") as stream:
            result.update(hashlib.file_digest(stream, "sha256").digest())
    return result.hexdigest()


def record_origin(version: Path, project: Path, before: str, *, origin: Path | None = None):
    if digest(project) != before:
        raise Failure("构建期间源码发生变化，保留当前版本，请重试。")
    manifest = version / ".source.json"
    manifest.touch(mode=0o600, exist_ok=False)
    manifest.write_text(
        json.dumps({"project": str((origin or project).resolve()), "digest": before})
    )


def read_origin(version: Path) -> tuple[Path, str]:
    manifest = version / ".source.json"
    try:
        if manifest.is_symlink() or not manifest.is_file() or manifest.stat().st_size > 16384:
            raise ValueError
        data = json.loads(manifest.read_text())
        project = Path(data["project"])
        if (
            not project.is_absolute()
            or project.resolve(strict=True) != project
            or not re.fullmatch("[0-9a-f]{64}", data["digest"])
        ):
            raise ValueError
        return project, data["digest"]
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise Failure("无法核对原发布的源码目录，请在终端执行 kasumi up。") from exc


def _git(root: Path, *args: str, guard=None) -> str:
    # The deployment checkout is selected locally by 'up'. Do not change the
    # separate read-only repository tool's protocol or credential permissions.
    env = {k: os.environ[k] for k in ("HOME", "PATH", "SSH_AUTH_SOCK", "TMPDIR") if k in os.environ}
    env.update(
        LC_ALL="C",
        GIT_TERMINAL_PROMPT="0",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_ALLOW_PROTOCOL="file:https:ssh",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_SSH_COMMAND="ssh -oBatchMode=yes -oStrictHostKeyChecking=yes -oConnectTimeout=5",
    )
    proc = run_step(
        [
            "git",
            "--no-pager",
            "--no-optional-locks",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "submodule.recurse=false",
            "-c",
            "http.followRedirects=false",
            "-c",
            "credential.helper=",
            *args,
        ],
        cwd=root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        guard=guard,
        timeout=15,
        env=env,
        check=True,
    )
    return os.fsdecode(proc.stdout).rstrip("\n")


def require_idle_git(project: Path):
    gitdir = Path(_git(project, "rev-parse", "--absolute-git-dir"))
    if any(
        (gitdir / name).exists()
        for name in (
            "index.lock",
            "MERGE_HEAD",
            "CHERRY_PICK_HEAD",
            "REVERT_HEAD",
            "rebase-merge",
            "rebase-apply",
            "sequencer",
            "BISECT_LOG",
        )
    ):
        raise Failure("源码仓库正在进行其他 Git 操作，保留当前版本。")


def _branch(project: Path):
    require_idle_git(project)
    ref = _git(project, "symbolic-ref", "--quiet", "HEAD")
    fields = _git(
        project,
        "for-each-ref",
        "--format=%(refname)%00%(objectname)%00%(upstream)%00%(upstream:remotename)%00%(upstream:remoteref)",
        ref,
    ).split("\0")
    local, commit, upstream, remote, branch = fields
    if (
        local != ref
        or not ref.startswith("refs/heads/")
        or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", remote)
        or not branch.startswith("refs/heads/")
        or not upstream.startswith(f"refs/remotes/{remote}/")
    ):
        raise ValueError
    url = _git(project, "remote", "get-url", remote)
    parts = urlsplit(url)
    if (
        parts.password
        or parts.query
        or parts.fragment
        or not (
            (parts.scheme == "https" and parts.hostname and not parts.username)
            or (parts.scheme == "ssh" and parts.hostname)
            or re.fullmatch(r"(?:[\w.-]+@)?[a-zA-Z0-9][\w.-]*:[^:\s]+", url)
            or (
                parts.scheme in ("", "file") and not parts.netloc and Path(parts.path).is_absolute()
            )
        )
    ):
        raise ValueError
    return ref, commit, upstream, remote, branch, url


def sync(project: Path, *, guard=None) -> str:
    """Keep local edits and commits. Never stash, reset, rebase or push."""
    if not (project / ".git").exists():
        return "没有 Git 上游，使用本机源码"
    try:
        before = _branch(project)
        _, commit, upstream, remote, branch, _ = before
        _git(
            project,
            "fetch",
            "--quiet",
            "--no-tags",
            "--no-prune",
            "--no-recurse-submodules",
            "--no-auto-maintenance",
            "--no-write-fetch-head",
            "--refmap=",
            "--",
            remote,
            f"{branch}:{upstream}",
            guard=guard,
        )
        target = _git(project, "rev-parse", "--verify", upstream + "^{commit}")
        if target == commit:
            return "与远端一致"
        if not re.fullmatch("[a-f0-9]{40}|[a-f0-9]{64}", target):
            raise ValueError
        try:
            _git(project, "merge-base", "--is-ancestor", commit, target)
        except subprocess.CalledProcessError:
            return "本地领先或分支已分叉，保留本机源码"
        status = _git(project, "status", "--porcelain=v1", "-z", "--untracked-files=normal")
        if any(entry and entry != "?? .idea/" for entry in status.split("\0")):
            return "工作区有改动，保留本机源码"
        if _branch(project) != before:
            raise Failure("检查更新期间分支或上游发生变化，保留当前版本。")
        if guard:
            guard()
        _git(
            project,
            "merge",
            "--quiet",
            "--ff-only",
            "--no-autostash",
            "--no-overwrite-ignore",
            "--no-edit",
            target,
        )
        return "已快进到远端版本"
    except (ValueError, OSError, subprocess.SubprocessError):
        return "未能同步远端，使用本机源码"
