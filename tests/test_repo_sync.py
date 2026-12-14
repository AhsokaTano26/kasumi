"""All fetches use disposable local repositories. No network or account required."""

import asyncio
import os
import subprocess
import threading

import pytest
from test_engine import ALICE, BOB
from test_tools import ask

from kasumi.config import Access, Repository, Settings, Tools
from kasumi.tools import Toolbox


def git(cwd, *args):
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=cwd,
        capture_output=True,
        check=True,
        env={
            "PATH": os.environ["PATH"],
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        },
        timeout=5,
        text=True,
    ).stdout.strip()


def publish(path, text, filename="demo.py"):
    (path / filename).write_text(text)
    git(path, "add", "--", filename)
    git(path, "commit", "-qm", text)


@pytest.fixture
def pair(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    publish(origin, "original")
    copy = tmp_path / "checkout"
    git(tmp_path, "clone", "--quiet", "--no-hardlinks", str(origin), str(copy))
    publish(origin, "published")
    return origin, copy


def tool(path, interval=300):
    repo = Repository(path=str(path), auto_pull_secs=interval)
    cfg = Settings(access=Access(owners=["alice"]), tools=Tools(repositories={"music": repo}))
    assert not Toolbox.build(cfg, BOB, "同步")
    return Toolbox.build(cfg, ALICE, "查询")


def head(repo):
    return git(repo, "rev-parse", "HEAD")


async def test_sync_disabled_until_explicitly_configured_and_uses_only_tracked_branch(pair):
    origin, copy = pair
    old = head(copy)
    assert "original" in await tool(copy, 0).invoke("repository", ask())
    assert head(copy) == old and not (copy / ".git/kasumi-sync").exists()
    git(origin, "branch", "unrelated")
    git(origin, "tag", "untouched")
    hook = copy / ".git/hooks/post-merge"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\ntouch hook-was-run\n")
    hook.chmod(0o700)
    box = tool(copy)
    assert "published" in await box.invoke("repository", ask())
    assert head(copy) == head(origin) and (copy / "demo.py").read_text() == "published"
    assert not (copy / "hook-was-run").exists()
    assert "unrelated" not in git(copy, "branch", "-r") and not git(copy, "tag")
    assert (copy / ".git/kasumi-sync").is_file()
    publish(origin, "second")
    assert "published" in await tool(copy).invoke("repository", ask())
    assert head(copy) != head(origin)
    os.utime(copy / ".git/kasumi-sync", (0, 0))
    assert "second" in await box.invoke("repository", ask())
    assert head(copy) == head(origin)


@pytest.mark.parametrize(
    "case",
    [
        "tracked",
        "staged",
        "untracked",
        "diverged",
        "detached",
        "missing",
        "busy",
        "symlink",
        "untrusted",
    ],
)
async def test_skip_nonfastforward_unsafe_or_dirty_checkout_but_query_local_head(pair, case):
    origin, copy = pair
    if case in {"tracked", "staged"}:
        (copy / "demo.py").write_text("personal")
        if case == "staged":
            git(copy, "add", "demo.py")
    elif case == "untracked":
        (copy / "draft").write_text("not committed")
    elif case == "diverged":
        publish(copy, "my changes", "mine.txt")
    elif case == "detached":
        git(copy, "checkout", "-q", "--detach")
    elif case == "missing":
        git(copy, "remote", "remove", "origin")
    elif case == "busy":
        (copy / ".git/MERGE_HEAD").write_text(head(copy) + "\n")
    elif case == "symlink":
        (copy / ".git/kasumi-sync").symlink_to(origin / "demo.py")
    elif case == "untrusted":
        git(copy, "remote", "set-url", "origin", "http://nonpublic.invalid/example")
    before = head(copy)
    content = (copy / "demo.py").read_text()
    answer = await tool(copy).invoke("repository", ask())
    assert "original" in answer and "personal" not in answer and str(copy) not in answer
    assert head(copy) == before and (copy / "demo.py").read_text() == content
    assert (origin / "demo.py").read_text() == "published"
    if case == "untracked":
        assert (copy / "draft").read_text() == "not committed"


async def test_concurrent_readers_and_new_edits_while_fetching(pair, monkeypatch):
    from kasumi.tools import repo_sync

    origin, copy = pair
    before = head(copy)
    fetch = repo_sync._fetch
    started = threading.Event()
    release = threading.Event()
    attempts = []

    def paused(*args):
        attempts.append(1)
        fetch(*args)
        started.set()
        assert release.wait(4)

    monkeypatch.setattr(repo_sync, "_fetch", paused)
    box = tool(copy)
    task = asyncio.create_task(box.invoke("repository", ask()))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        assert "original" in await tool(copy).invoke("repository", ask())
        (copy / "demo.py").write_text("typing")
    finally:
        release.set()
    assert "original" in await task
    assert head(copy) == before and (copy / "demo.py").read_text() == "typing"
    assert len(attempts) == 1


async def test_cancellation_during_fetch_disables_later_worktree_update(pair, monkeypatch):
    from kasumi.tools import repo_sync

    origin, copy = pair
    before = head(copy)
    fetch = repo_sync._fetch
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def paused(*args):
        fetch(*args)
        started.set()
        assert release.wait(4)

    from kasumi.tools import repository

    run = repository.run

    def record(*args, **kwargs):
        try:
            return run(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(repo_sync, "_fetch", paused)
    monkeypatch.setattr(repository, "run", record)
    task = asyncio.create_task(tool(copy).invoke("repository", ask()))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    assert await asyncio.to_thread(finished.wait, 3)
    assert head(copy) == before


async def test_sync_does_not_replace_an_ignored_file_added_upstream(pair):
    origin, copy = pair
    (copy / ".git/info/exclude").write_text("local.txt\n")
    (copy / "local.txt").write_text("ignore this")
    publish(origin, "upstream content", "local.txt")
    before = head(copy)
    answer = await tool(copy).invoke("repository", ask())
    assert (copy / "local.txt").read_text() == "ignore this" and head(copy) == before
    assert "本地 HEAD" in answer and "original" in answer


async def test_fetch_failure_does_not_expose_paths_or_loop_until_next_interval(pair):
    origin, copy = pair
    hidden = origin.with_name("offline")
    origin.rename(hidden)
    first = await tool(copy).invoke("repository", ask())
    assert "original" in first and "本地 HEAD" in first and str(origin) not in first
    hidden.rename(origin)
    assert await tool(copy).invoke("repository", ask()) == first
    os.utime(copy / ".git/kasumi-sync", (0, 0))
    assert "published" in await tool(copy).invoke("repository", ask())


async def test_skips_paths_marked_assume_unchanged(pair):
    _, copy = pair
    before = head(copy)
    git(copy, "update-index", "--assume-unchanged", "demo.py")
    (copy / "demo.py").write_text("unpublished")
    answer = await tool(copy).invoke("repository", ask())
    assert "本地 HEAD" in answer and head(copy) == before
    assert (copy / "demo.py").read_text() == "unpublished"
