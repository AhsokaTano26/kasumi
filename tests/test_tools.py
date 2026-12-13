import json
import subprocess

import httpx
import pytest
from test_engine import ALICE, BOB, GROUP, running
from test_runtime import request, response

from kasumi.config import Access, OpenAI, Repository, Settings, Tools
from kasumi.core.conversation import Peer
from kasumi.runtime import ModelError
from kasumi.runtime.openai import Runtime
from kasumi.tools import Toolbox


@pytest.fixture
def repo(tmp_path):
    src = tmp_path / "public"
    src.mkdir()

    def git(*args):
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=src,
            capture_output=True,
            check=True,
            timeout=5,
        )

    git("init", "-q")
    (src / "demo.py").write_text("第一行\nMUSIC = 'piano'\n")
    (src / "nested").mkdir()
    (src / "nested" / "song.txt").write_text("piano lines")
    (src / ".env").write_text("hidden-piano")
    (src / "alias.py").symlink_to(src / ".env")
    (src / "passwords.txt").write_text("hidden-piano")
    (src / "raw.dat").write_bytes(b"piano\0data")
    git("add", "--force", ".")
    git("commit", "-qm", "first release")
    (src / "demo.py").write_text("unreleased")
    (src / "scratch.txt").write_text("piano draft")
    return src


def configured(repo):
    return Settings(
        access=Access(owners=["alice"]),
        tools=Tools(
            repositories={
                "music": Repository(path=str(repo), groups=["g1"]),
                "personal": Repository(path=str(repo)),
            }
        ),
    )


def ask(action="read", path="demo.py", query="", ref="music", start=1):
    return json.dumps(dict(repo=ref, action=action, path=path, query=query, start=start))


async def test_repo_scope_uses_only_head_regular_files_and_keeps_private_aliases_private(repo):
    config = configured(repo)
    assert not Toolbox.build(config, BOB, "问题") and not Toolbox.build(
        config, Peer("123", "alice", "g2"), "问题"
    )
    owner = Toolbox.build(config, ALICE, "问题")
    guest = Toolbox.build(config, GROUP, "问题")
    assert "personal" in str(owner.definitions()) and "personal" not in str(guest.definitions())

    async def run(*args, **kwargs):
        return await guest.invoke("repository", ask(*args, **kwargs))

    assert "piano" in await run() and "unreleased" not in await run()
    assert "第一行" not in await run(start=2)
    assert "piano" not in await run(ref="personal")
    for path in (
        ".env",
        "./.env",
        "alias.py",
        "../public/demo.py",
        "/etc/passwd",
        "passwords.txt",
        "raw.dat",
        "scratch.txt",
    ):
        value = await run(path=path)
        assert "piano" not in value and "draft" not in value and str(repo) not in value
    result = await run("search", "", "piano")
    assert "demo.py:2" in result and "nested/song.txt" in result
    assert "hidden" not in result and "scratch" not in result and "raw.dat" not in result
    tree = await run("tree", "")
    assert "demo.py" in tree and ".env" not in tree
    assert "first release" in await run("log", "")
    status = await run("status", "")
    assert "demo.py" in status and "scratch" not in status
    assert "piano" not in await guest.invoke("repository", '{"action":"read"}')
    assert "piano" not in await guest.invoke("unknown", ask())
    assert not Toolbox.build(Settings(), ALICE, "问题")


def outgoing(protocol, number=1, broken=False):
    calls = [
        {
            "type": "function",
            "id": f"call_{i}",
            "function": {"name": "repository", "arguments": "{" if broken else ask()},
        }
        for i in range(number)
    ]
    if protocol == "responses":
        r = response()
        r["output"] = [
            {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "opaque"}
        ] + [
            {"type": "function_call", "id": f"fc_{i}", "call_id": call["id"], **call["function"]}
            for i, call in enumerate(calls)
        ]
        return r
    return {
        "id": "id",
        "object": "chat.completion",
        "model": "mini",
        "created": 42,
        "choices": [
            {
                "index": 0,
                "finish_reason": "tool_calls",
                "message": {"role": "assistant", "content": None, "tool_calls": calls},
            }
        ],
    }


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
async def test_official_sdk_tool_call_round_trip_and_stage_update(repo, protocol):
    payloads = []
    stages = []

    async def endpoint(req):
        payloads.append(json.loads(req.content))
        if len(payloads) == 1:
            return httpx.Response(200, json=outgoing(protocol))
        return httpx.Response(
            200,
            json=response("答复")
            if protocol == "responses"
            else {
                "id": "id",
                "object": "chat.completion",
                "model": "mini",
                "created": 42,
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "答复"},
                    }
                ],
            },
        )

    box = Toolbox.build(configured(repo), GROUP, "问题")
    async with Runtime(
        OpenAI(api_key="example", protocol=protocol), transport=httpx.MockTransport(endpoint)
    ) as runtime:
        assert await runtime.generate(request(tools=box, progress=stages.append)) == "答复"
    assert len(payloads) == 2 and all(p["store"] is False for p in payloads)
    assert any("仓库" in s for s in stages)
    first, last = payloads
    spec = first["tools"][0]
    if protocol == "responses":
        assert last["input"][-1]["type"] == "function_call_output"
        assert last["input"][-1]["call_id"] == "call_0"
        assert last["input"][-3]["encrypted_content"] == "opaque"
        body = last["input"][-1]["output"]
    else:
        spec = spec["function"]
        assert (
            last["messages"][-1]["role"] == "tool"
            and last["messages"][-1]["tool_call_id"] == "call_0"
        )
        body = last["messages"][-1]["content"]
    assert (
        "piano" in body and spec["strict"] and spec["parameters"]["additionalProperties"] is False
    )
    assert str(repo) not in str(payloads) and "personal" not in str(payloads)


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
async def test_invalid_tool_arguments_do_not_loop_or_leak_paths(repo, protocol):
    payloads = []

    async def endpoint(req):
        payloads.append(json.loads(req.content))
        return httpx.Response(200, json=outgoing(protocol, broken=True))

    config = configured(repo)
    config.tools.max_rounds = 1
    async with Runtime(
        OpenAI(api_key="example", protocol=protocol), transport=httpx.MockTransport(endpoint)
    ) as runtime:
        with pytest.raises(ModelError, match="工具"):
            await runtime.generate(request(tools=Toolbox.build(config, GROUP, "问题")))
    assert len(payloads) == 2 and str(repo) not in str(payloads)
    assert "piano" not in str(payloads)


async def test_engine_passes_scope_only_to_authorized_turns_and_jobs(tmp_path, repo):
    async with running(tmp_path, access=Access(owners=["alice"])) as (
        send,
        app,
        model,
        chat,
        store,
    ):
        app.config.tools = configured(repo).tools
        send("访客", BOB)
        send("主人", ALICE)
        send("群里", GROUP)
        send("/a bg 异步检查")
        await app.drain()
        await app.workers.wait()
        prompts = {p.text: p.tools for p in model.prompts}
        assert not prompts["访客"]
        assert "personal" not in str(prompts["群里"].definitions())
        assert all("personal" in str(prompts[p].definitions()) for p in ["主人", "异步检查"])


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
async def test_multiple_calls_exceeding_budget_are_never_executed(repo, protocol):
    config = configured(repo)
    config.tools.max_calls = 1
    box = Toolbox.build(config, GROUP, "问题")

    async def no_calls(*args):
        pytest.fail("over-budget tools should not start")

    box.invoke = no_calls

    async def endpoint(req):
        return httpx.Response(200, json=outgoing(protocol, number=2))

    async with Runtime(
        OpenAI(api_key="example", protocol=protocol), transport=httpx.MockTransport(endpoint)
    ) as runtime:
        with pytest.raises(ModelError, match="上限"):
            await runtime.generate(request(tools=box))


async def test_incorrect_argument_types_and_untrusted_state_never_widen_scope(repo):
    config = configured(repo)
    config.tools.repositories["music"].owner = False
    assert "music" not in str(Toolbox.build(config, ALICE, "问").definitions())
    box = Toolbox.build(config, GROUP, "问")
    args = json.loads(ask())
    for bad in ({"start": "1"}, {"shell": "not allowed"}, {"repo": ".."}, {"action": "write"}):
        assert "piano" not in await box.invoke("repository", json.dumps(args | bad))
