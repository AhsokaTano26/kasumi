"""Only use disposable local Git remotes for source update tests."""

import subprocess

import pytest
from test_repo_sync import git, head, publish

from kasumi import source
from kasumi.release import Failure, Manager


@pytest.fixture
def checkout(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    package = origin / "src/kasumi"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    (origin / "pyproject.toml").write_text('[project]\nname="kasumi"\n')
    (origin / "uv.lock").write_text("lock")
    (origin / ".gitignore").write_text(".env\nkasumi.toml\n__pycache__/\n")
    git(origin, "add", ".")
    publish(origin, "original", "src/kasumi/app.py")
    copy = tmp_path / "working tree"
    git(tmp_path, "clone", "--quiet", "--no-hardlinks", str(origin), str(copy))
    return origin, copy


def test_release_source_digest_counts_runtime_files_only(checkout):
    _, project = checkout
    initial = source.digest(project)
    for name in [".env", "kasumi.toml", "notes.md", "test.py", "src/kasumi/__pycache__/a.pyc"]:
        path = project / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("private")
    assert source.digest(project) == initial
    for name in ("src/kasumi/app.py", "uv.lock", "pyproject.toml"):
        path = project / name
        original = path.read_bytes()
        path.write_bytes(b"new")
        assert source.digest(project) != initial
        path.write_bytes(original)
    new = project / "src/kasumi/feature.py"
    new.write_text("# untracked")
    assert source.digest(project) != initial
    new.unlink()
    assert source.digest(project) == initial
    new.symlink_to(project / ".env")
    with pytest.raises(Failure):
        source.digest(project)


def test_build_snapshots_checkout_and_fails_if_files_change_during_install(checkout, monkeypatch):
    _, project = checkout

    class Host:
        def command(self, *args):
            return 0

    manager = Manager(project.parent / "home", Host(), directory="background", project=project)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: None)
    manager.build("one")
    record = manager.root / "releases/one"
    assert source.read_origin(record) == (project, source.digest(project))
    assert (record / ".source.json").stat().st_mode & 0o077 == 0

    def mutate(*args, **kwargs):
        (project / "src/kasumi/app.py").write_text("different")

    monkeypatch.setattr(subprocess, "run", mutate)
    with pytest.raises(Failure, match="构建期间"):
        manager.build("two")
    assert not (manager.root / "releases/two/.complete").exists()


def test_remote_fast_forward_is_targeted_and_does_not_touch_private_files(checkout):
    origin, project = checkout
    (project / ".env").write_text("private")
    (project / ".idea").mkdir()
    (project / ".idea/demo").touch()
    hook = project / ".git/hooks/post-merge"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\ntouch unwanted-hook\n")
    hook.chmod(0o700)
    before = source.digest(project)
    publish(origin, "new", "src/kasumi/app.py")
    git(origin, "branch", "extra")
    git(origin, "tag", "extra-tag")
    assert "快进" in source.sync(project)
    assert head(project) == head(origin) and source.digest(project) != before
    assert "extra" not in git(project, "branch", "-r")
    assert not git(project, "tag")
    assert not (project / "unwanted-hook").exists()
    assert (project / ".env").read_text() == "private" and (project / ".idea/demo").exists()
    assert "一致" in source.sync(project)


@pytest.mark.parametrize(
    "case",
    [
        "dirty",
        "staged",
        "untracked",
        "diverged",
        "ahead",
        "detached",
        "missing",
        "offline",
        "ignored",
    ],
)
def test_remote_never_discards_or_overwrites_local_state(checkout, case):
    origin, project = checkout
    app = project / "src/kasumi/app.py"
    if case != "ahead":
        publish(origin, "upstream", "src/kasumi/app.py")
    if case in ("ahead", "diverged"):
        publish(project, "local", "other.py")
    elif case in ("dirty", "staged"):
        app.write_text("my change")
        if case == "staged":
            git(project, "add", ".")
    elif case == "untracked":
        (app.parent / "new.py").touch()
    elif case == "detached":
        git(project, "checkout", "-q", "--detach")
    elif case == "offline":
        git(project, "remote", "set-url", "origin", str(origin / "not-found"))
    elif case == "missing":
        git(project, "remote", "remove", "origin")
    elif case == "ignored":
        (project / ".env").write_text("do not change")
        (origin / ".env").write_text("remote config")
        git(origin, "add", "-f", ".env")
        git(origin, "commit", "-qm", "ignored")
    before = head(project), source.digest(project), git(project, "status", "--short")
    result = source.sync(project)
    assert str(project) not in result and str(origin) not in result
    assert before == (head(project), source.digest(project), git(project, "status", "--short"))
    if case == "ignored":
        assert (project / ".env").read_text() == "do not change"


def test_git_busy_blocks_partial_source_and_ssh_uses_only_noninteractive_git(checkout, monkeypatch):
    origin, project = checkout
    lock = project / ".git/index.lock"
    lock.touch()
    with pytest.raises(Failure):
        source.sync(project)
    lock.unlink()
    git(project, "remote", "set-url", "origin", "git@github.com:example/kasumi.git")
    monkeypatch.setenv("OPENAI_API_KEY", "do-not-inherit")
    monkeypatch.setenv("QQ_BOT_SECRET", "private")
    real = subprocess.run
    calls = []

    def run(cmd, **kwargs):
        if "fetch" in cmd:
            calls.append((cmd, kwargs["env"]))
            raise subprocess.TimeoutExpired(cmd, 10)
        return real(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    result = source.sync(project)
    assert "远端" in result
    [(cmd, env)] = calls
    assert cmd[-2:] == ["origin", "refs/heads/main:refs/remotes/origin/main"]
    assert "ssh" in env["GIT_ALLOW_PROTOCOL"] and "BatchMode=yes" in env["GIT_SSH_COMMAND"]
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert "QQ_BOT_SECRET" not in env and "OPENAI_API_KEY" not in env
