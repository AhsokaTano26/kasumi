import asyncio
import json
import os
import subprocess

import httpx
import pytest
from test_runtime import response
from test_tools import outgoing

from kasumi.config import Access, OpenAI, Settings
from kasumi.editing.review import Approval
from kasumi.editing.workspace import ChangeError, Snapshot, _validate
from kasumi.runtime.openai import Runtime

TARGET = "src/kasumi/core/bubbles.py"
SECOND = "src/kasumi/core/drawing.py"
PROTECTED = "src/kasumi/core/commands.py"


@pytest.fixture
def repo(tmp_path):
    return checkout(tmp_path, traps=True)


def checkout(tmp_path, *, traps=False):
    root = tmp_path / "checkout"
    (root / TARGET).parent.mkdir(parents=True)
    for name in (TARGET, SECOND, PROTECTED):
        (root / name).write_text("def message():\n    return 'original'\n")
    (root / "src/kasumi/__init__.py").touch()
    (root / "uv.lock").touch()
    (root / "pyproject.toml").write_text('[project]\nname = "kasumi"\n')
    (root / ".env").write_text("OPENAI_API_KEY=not-for-model\n")
    (root / "kasumi.toml").write_text('[access]\nowners=["actualowner"]')
    if traps:
        (root / "src/kasumi/core/local.py").write_text("LOCAL_DRAFT = True")
        (root / "src/kasumi/core/secret.py").write_text("secret='not-for-model'")
        (root / "src/kasumi/core/links.py").symlink_to(root / ".env")

    def git(*args):
        subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.name=Kasumi",
                "-c",
                "user.email=offline@example.invalid",
                *args,
            ],
            env={
                "PATH": os.environ["PATH"],
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
            },
            cwd=root,
            capture_output=True,
            check=True,
        )

    git("init", "-q")
    git(
        "add",
        TARGET,
        SECOND,
        PROTECTED,
        "src/kasumi/__init__.py",
        "uv.lock",
        "pyproject.toml",
    )
    if traps:
        git("add", "src/kasumi/core/secret.py", "src/kasumi/core/links.py")
    git("commit", "-qm", "initial")
    return root


def edit(path=TARGET, start=2, end=2, text="    return 'changed'"):
    return {"path": path, "start": start, "end": end, "text": text}


def proposal(*edits):
    return json.dumps({"edits": list(edits)})


async def read(request, path=TARGET):
    return await request.tools.invoke(
        "read_source", json.dumps({"path": path, "start": 1, "limit": 80})
    )


async def test_model_sees_only_tracked_safe_source_and_no_chat_context(repo):
    snapshot = Snapshot.capture(repo)
    req = snapshot.request(Settings(), Approval("改一下回复", True), "#1")
    assert req.history == [] and not req.context and not req.web_search and not req.images
    assert set(req.tools.functions) == {"read_source", "search_source"}
    assert "actualowner" not in req.text and "not-for-model" not in req.text
    assert "original" in await read(req)
    results = await req.tools.invoke("search_source", '{"query":"def message"}')
    assert TARGET in results and "not-for-model" not in results
    for path in (
        ".env",
        "kasumi.toml",
        "src/kasumi/core/secret.py",
        "src/kasumi/core/links.py",
        "src/kasumi/core/local.py",
        "../.env",
        str(repo / TARGET),
    ):
        assert path not in req.text
        assert "未授权" in await read(req, path)
    assert "不可用" in await req.tools.invoke("write_source", "{}")


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
@pytest.mark.parametrize("direct", [True, False])
async def test_sdk_reads_only_scoped_source_after_approval(repo, protocol, direct):
    payloads = []

    async def endpoint(req):
        payloads.append(json.loads(req.content))
        if len(payloads) == 1:
            result = outgoing(protocol)
            tool = (
                result["output"][-1]
                if protocol == "responses"
                else result["choices"][0]["message"]["tool_calls"][0]["function"]
            )
            tool.update(
                name="read_source", arguments=json.dumps({"path": TARGET, "start": 1, "limit": 2})
            )
        elif protocol == "responses":
            result = response(proposal(edit()))
        else:
            result = outgoing(protocol)
            result["choices"] = [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": proposal(edit())},
                }
            ]
        return httpx.Response(200, json=result)

    config = Settings(
        access=Access(owners=["privateid"], owner_name="Aki"),
        openai=OpenAI(api_key="local-mock", protocol=protocol, web_search=protocol == "responses"),
    )
    snapshot = Snapshot.capture(repo)
    req = snapshot.request(config, Approval("修改气泡", direct), "#test")
    assert ("主人「Aki」本人直接提出" in req.instructions) == direct
    assert ("申请人没有主人权限" in req.instructions) == (not direct)
    async with Runtime(config.openai, transport=httpx.MockTransport(endpoint)) as api:
        answer = await api.generate(req)
    changes = snapshot.prepare(answer)
    assert "changed" in changes.diff and "original" in (repo / TARGET).read_text()
    assert len(payloads) == 2
    for payload in payloads:
        specs = [tool.get("function", tool) for tool in payload["tools"]]
        assert sorted(t["name"] for t in specs) == ["read_source", "search_source"]
        assert all(t["strict"] and not t["parameters"]["additionalProperties"] for t in specs)
        assert payload["store"] is False
    assert "original" in str(payloads[-1]) and "original" not in str(payloads[0])
    assert not any(
        s in str(payloads) for s in ["privateid", "not-for-model", str(repo), "local-mock"]
    )


@pytest.mark.parametrize(
    "code",
    [
        "import os",
        "open('anything')",
        "exec('anything')",
        "return str.__mro__",
        "return (lambda: 1)()",
        "self.cfg = None",
        "return self.cfg.openai.api_key",
        "return '{0.__class__}'.format(value)",
        "return obj.get_secret_value()",
        "return [name for name in globals()]",
        "return 1\nraise RuntimeError",
    ],
)
def test_proposal_cannot_add_program_entrypoints_or_privileged_operations(code):
    with pytest.raises(ChangeError):
        _validate("def action():\n    return 1\n", "def action():\n    " + code + "\n", TARGET)


def test_preserve_permission_checks_and_allow_local_business_logic():
    original = (
        "def run(peer, text):\n    if not peer.allowed():\n        return None\n    return text\n"
    )
    for change in (
        original.replace("not peer.allowed()", "False"),
        original.replace("not peer.allowed()", "peer.allowed()"),
        original.replace("return None", "pass"),
        original.replace("text):", "other):"),
    ):
        with pytest.raises(ChangeError):
            _validate(original, change, TARGET)
    _validate(original, original.replace("return text", "return text.strip()[:100]"), TARGET)


async def test_patch_needs_seen_lines_and_leaves_worktree_unchanged_until_application(repo):
    snapshot = Snapshot.capture(repo)
    with pytest.raises(ChangeError):
        snapshot.prepare(proposal(edit()))
    await read(snapshot.request(Settings(), Approval("需求", True), "#1"))
    changes = snapshot.prepare(proposal(edit()))
    assert "original" in (repo / TARGET).read_text()
    assert "-    return 'original'" in changes.diff and "+    return 'changed'" in changes.diff
    changes.apply()
    assert "changed" in (repo / TARGET).read_text()
    assert "original" in (repo / SECOND).read_text()
    with pytest.raises(ChangeError):
        changes.apply()


@pytest.mark.parametrize(
    "invalid",
    [
        "not json",
        '{"edits":[]}',
        proposal(edit("../.env")),
        proposal(edit(".env")),
        proposal(edit(PROTECTED)),
        proposal(edit("src/kasumi/core/links.py")),
        proposal(edit("src/kasumi/core/local.py")),
        proposal(edit(start=0)),
        proposal(edit(end=50)),
        proposal(edit(), edit()),
        proposal(edit(text="    return (")),
        proposal(edit(text="\x00")),
        proposal(edit(text="    return 'original'")),
        proposal(edit(text="    return 'ok'"), edit(SECOND)),
        proposal(edit() | {"shell": "untrusted"}),
        proposal(edit() | {"start": True}),
    ],
)
async def test_reject_invalid_conflicting_or_unread_changes(repo, invalid):
    snapshot = Snapshot.capture(repo)
    await read(snapshot.request(Settings(), Approval("需求", True), "#1"))
    with pytest.raises(ChangeError):
        snapshot.prepare(invalid)
    assert "original" in (repo / TARGET).read_text()


async def test_uncommitted_work_and_changes_during_generation_are_preserved(repo):
    (repo / SECOND).write_text("local_changes = 'do not share'\n")
    snapshot = Snapshot.capture(repo)
    req = snapshot.request(Settings(), Approval("需求", True), "#1")
    assert "未授权" in await read(req, SECOND)
    await read(req)
    changes = snapshot.prepare(proposal(edit()))
    (repo / TARGET).write_text("changed_while_busy = True\n")
    with pytest.raises(ChangeError):
        changes.apply()
    assert "changed_while_busy" in (repo / TARGET).read_text()
    assert "do not share" in (repo / SECOND).read_text()


async def test_no_link_switch_or_partial_update(repo, monkeypatch):
    snapshot = Snapshot.capture(repo)
    req = snapshot.request(Settings(), Approval("需求", True), "#1")
    await asyncio.gather(read(req), read(req, SECOND))
    changes = snapshot.prepare(proposal(edit(), edit(SECOND)))
    replace = os.replace
    writes = 0

    def fail_second(src, dst, **kwargs):
        nonlocal writes
        writes += 1
        if writes == 2:
            raise OSError("failed")
        replace(src, dst, **kwargs)

    monkeypatch.setattr(os, "replace", fail_second)
    with pytest.raises((OSError, ChangeError)):
        changes.apply()
    assert writes >= 2
    assert all("original" in (repo / path).read_text() for path in (TARGET, SECOND))
    (repo / SECOND).unlink()
    (repo / SECOND).symlink_to(repo / ".env")
    with pytest.raises(ChangeError):
        changes.apply()
    assert "original" in (repo / TARGET).read_text()
    assert (repo / ".env").read_text() == "OPENAI_API_KEY=not-for-model\n"


async def test_rollback_never_overwrites_an_editor_change(repo):
    snapshot = Snapshot.capture(repo)
    req = snapshot.request(Settings(), Approval("需求", True), "#1")
    await asyncio.gather(read(req), read(req, SECOND))
    changes = snapshot.prepare(proposal(edit(), edit(SECOND)))
    changes.apply()
    (repo / TARGET).write_text("another editor saved this")
    with pytest.raises(ChangeError, match="人工检查"):
        changes.restore()
    assert (repo / TARGET).read_text() == "another editor saved this"
    assert "original" in (repo / SECOND).read_text()
