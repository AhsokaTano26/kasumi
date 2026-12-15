import asyncio
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from test_edit_workspace import TARGET, checkout, edit, proposal, read
from test_engine import GROUP

from kasumi import source
from kasumi.config import QQ, Access, Service, Settings
from kasumi.core.conversation import Message
from kasumi.editing import deploy
from kasumi.editing.review import Book
from kasumi.editing.workspace import ChangeError
from kasumi.notice import Ticket
from kasumi.release import Failure, Manager
from kasumi.runtime import Request


@pytest.mark.parametrize(
    "scenario",
    [
        "stale",
        "tests",
        "during_generation",
        "before_switch",
        "after_write",
        "other_writer",
        "invalid_build",
        "ok",
    ],
)
def test_release_rechecks_original_owner_and_exact_tested_bytes(tmp_path, monkeypatch, scenario):
    root = checkout(tmp_path)
    monkeypatch.chdir(root)
    settings = Settings(
        home=root / ".kasumi",
        qq=QQ(app_id=GROUP.bot),
        access=Access(owners=[GROUP.user]),
        service=Service(self_edit=True),
    )
    settings.database.parent.mkdir(parents=True)
    manager = Manager(settings.home, SimpleNamespace(settings=settings), project=root)
    installed = source.digest(root)
    target = root / TARGET
    msg = Message(GROUP, "m", "改代码：测试")
    version = tmp_path / "version"
    passed = []
    with closing(sqlite3.connect(settings.database)) as db:
        book = Book(db, GROUP.bot)
        ref = book.add(msg, "测试", owner=True)
        assert book.decide(msg, ref, True, settings)
        ticket = Ticket.from_message(msg, change=ref)

        def guard():
            if scenario == "after_write" and "changed" in target.read_text():
                settings.access.owners.clear()
            if not ticket.allowed(settings):
                raise Failure("revoked")

        async def generate(cfg, request, verify):
            assert cfg == settings and scenario != "stale"
            await read(request)
            if scenario == "during_generation":
                settings.access.owners.clear()
            return proposal(edit())

        def check(controller, folder):
            assert controller is manager and "changed" in (folder / TARGET).read_text()
            assert not any(
                (folder / p).exists() for p in (".env", "kasumi.toml", ".git", ".kasumi")
            )
            assert "original" in target.read_text()
            passed.append("tests")
            if scenario == "tests":
                raise ChangeError("本地回归测试未通过。")

        def build(name, *, checkout):
            assert passed == ["tests"] and "original" in target.read_text()
            version.mkdir()
            if scenario == "invalid_build":
                (checkout / TARGET).write_text("tampered")
            source.record_origin(version, checkout, source.digest(checkout), origin=root)
            passed.append("build")

        def activate(name, *, before_switch):
            assert passed == ["tests", "build"] and "original" in target.read_text()
            if scenario == "before_switch":
                settings.access.owners.clear()
            if scenario == "other_writer":
                target.write_text("developer edit")
            before_switch()
            assert "changed" in target.read_text()
            passed.append("live")

        monkeypatch.setattr(deploy, "generate", generate)
        monkeypatch.setattr(deploy, "check", check)
        monkeypatch.setattr(manager, "build", build)
        monkeypatch.setattr(manager, "version", lambda name: version)
        monkeypatch.setattr(manager, "activate", activate)
        if scenario == "stale":
            installed = "0" * 64
        if scenario == "ok":
            deploy.deploy(manager, ticket, installed, guard)
            assert passed == ["tests", "build", "live"] and TARGET in book.managed()
            diff = settings.home / "changes" / (ref + ".diff")
            assert "+    return 'changed'" in diff.read_text()
            assert diff.stat().st_mode & 0o077 == 0
            assert db.execute("SELECT state FROM code_requests").fetchone() == ("live",)
        else:
            with pytest.raises(Failure):
                deploy.deploy(manager, ticket, installed, guard)
            assert "live" not in passed and not book.managed()
            assert db.execute("SELECT state FROM code_requests").fetchone() == ("failed",)
            if scenario in {"stale", "during_generation"}:
                assert not passed
            if scenario == "tests":
                assert passed == ["tests"]
            expected = "developer edit" if scenario == "other_writer" else "original"
            assert expected in target.read_text()
        with pytest.raises(Failure):
            deploy.deploy(manager, ticket, installed, guard)


async def test_credential_revoked_between_tool_calls_stops_the_provider(monkeypatch):
    revoked = False
    called = []

    class Model:
        def __init__(self, config):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            called.append("closed")

        async def generate(self, req):
            nonlocal revoked
            req.progress("定位代码")
            called.append("first")
            revoked = True
            req.progress("阅读源码")
            pytest.fail("source must not be forwarded")

    def verify():
        if revoked:
            raise Failure("revoked")

    monkeypatch.setattr(deploy, "Runtime", Model)
    with pytest.raises(Failure, match="revoked"):
        await asyncio.wait_for(deploy.generate(Settings(), Request("test", "", [], ""), verify), 2)
    assert called == ["first", "closed"]


def test_check_uses_fixed_commands_without_private_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "private")
    monkeypatch.setenv("QQ_BOT_SECRET", "private")
    manager = Manager(tmp_path, None, project=tmp_path / "project")
    commands = []

    def run(command, *, env, cwd, **kwargs):
        assert cwd == tmp_path and env["HOME"] == str(tmp_path)
        assert "OPENAI_API_KEY" not in env and "QQ_BOT_SECRET" not in env
        assert not kwargs.get("shell")
        commands.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(deploy, "run_step", run)
    deploy.check(manager, tmp_path)
    assert len(commands) == 2 and commands[0][0].endswith("/ruff")
    assert commands[1][0].endswith("/python") and "-I" in commands[1]


def test_local_lint_diagnostics_never_expose_paths_or_code(tmp_path, monkeypatch):
    manager = Manager(tmp_path, None, project=tmp_path / "project")
    issue = {
        "code": "F841",
        "location": {"row": 71},
        "message": "private source",
        "filename": str(tmp_path / TARGET),
    }

    def run(command, **kwargs):
        assert "--output-format=json" in command
        return SimpleNamespace(returncode=1, stdout=json.dumps([issue]).encode())

    monkeypatch.setattr(deploy, "run_step", run)
    with pytest.raises(ChangeError) as err:
        deploy.check(manager, tmp_path)
    assert str(err.value) == "Ruff 检查未通过（F841，bubbles.py 第 71 行）。"
    for invalid in (
        {"code": "bad id private"},
        {"filename": "/external/path"},
        {"location": {"row": "text"}},
    ):
        assert deploy._lint_hint(json.dumps([issue | invalid]).encode(), tmp_path) == ""
    assert deploy._lint_hint(b"unavailable", tmp_path) == ""


def test_no_generation_during_git_work_or_dirty_checks(tmp_path):
    root = checkout(tmp_path)
    conflict = root / ".git/MERGE_HEAD"
    conflict.touch()
    with pytest.raises(Failure, match="其他 Git 操作"):
        deploy._check_checkout(root)
    conflict.unlink()
    (root / "pyproject.toml").write_text("edited")
    with pytest.raises(ChangeError, match="本地改动"):
        deploy._check_checkout(root)
