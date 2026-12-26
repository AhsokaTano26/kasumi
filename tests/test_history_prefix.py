"""History definitions may be stable. Actual lookup permissions stay per turn."""

import json
from dataclasses import replace

import httpx
import pytest
from test_engine import GROUP
from test_management import server
from test_prompt_cache import MODEL
from test_recall import enabled, record
from test_runtime import response

from kasumi.config import Management, OpenAI
from kasumi.core.conversation import Peer
from kasumi.runtime import ModelError
from kasumi.runtime.calls import Calls
from kasumi.runtime.openai import Runtime


async def examples(tmp_path):
    opts = enabled(profiles=True)
    async with server(tmp_path, Management(), history=opts) as (send, _, app, _, admin):
        record(admin.archive, "我喜欢小提琴", 3)
        await send("午安", GROUP)
        await send("分析一下小冬的状态变化", GROUP)
        normal, ambiguous = app.model.prompts[-2:]
        assert "qq_history" in normal.tools.functions
        assert "无法唯一" in ambiguous.context
        assert not ambiguous.tools or "qq_history" not in ambiguous.tools.functions
        opts.model_search_groups.clear()
        await send("分析一下小冬的状态变化", GROUP)
        denied = app.model.prompts[-1]
        return [replace(req, model=MODEL) for req in (normal, ambiguous, denied)]


async def wire(requests, *, reject=False, **kwargs):
    sent = []

    async def endpoint(request):
        sent.append(json.loads(request.content))
        if reject and len(sent) == 1:
            return httpx.Response(400, json={"error": {"param": "tool_choice", "message": "no"}})
        return httpx.Response(200, json=response("ok"))

    cfg = OpenAI(api_key="testing", web_search=True, **kwargs)
    async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as runtime:
        for req in requests:
            assert await runtime.generate(req) == "ok"
    return sent


@pytest.mark.parametrize("search", [False, True])
async def test_ambiguous_target_preserves_only_the_definition_in_an_authorized_room(
    tmp_path, search
):
    normal, ambiguous, denied = await examples(tmp_path)
    first, restricted, revoked = await wire(
        [replace(r, web_search=search) for r in (normal, ambiguous, denied)]
    )
    assert first["tools"] == restricted["tools"]
    assert first["input"][0] == restricted["input"][0]
    assert "qq_history" in str(first["tools"])
    assert "qq_history" not in str(revoked.get("tools"))
    assert restricted["tool_choice"] == (
        {"type": "allowed_tools", "mode": "auto", "tools": [{"type": "web_search"}]}
        if search
        else "none"
    )
    assert "qq_history" in restricted["instructions"]
    assert "核对发言者和日期" in restricted["instructions"]
    assert "本轮核对人物事实归属" not in str(restricted["input"][0])
    assert "小冬" not in str(restricted["tools"])


async def test_multiple_disabled_tools_are_removed_if_restriction_is_rejected(tmp_path):
    _, ambiguous, _ = await examples(tmp_path)
    turn = replace(ambiguous, drawing_blocked=True, web_search=True)
    first, retry, later = await wire([turn, turn], reject=True)
    assert [t.get("name") for t in first["tools"]] == ["draw_image", "qq_history", None]
    assert first["tool_choice"]["tools"] == [{"type": "web_search"}]
    assert all("tool_choice" not in t and len(t["tools"]) == 1 for t in (retry, later))
    assert all(
        "qq_history" not in str(t.get("tools"))
        for t in await wire([turn], base_url="https://compat.invalid/v1")
    )


async def test_blocked_history_has_no_execution_path_even_if_a_registry_is_reused(tmp_path):
    normal, ambiguous, _ = await examples(tmp_path)
    loop = Calls(replace(ambiguous, tools=normal.tools))
    for chat in (False, True):
        assert "qq_history" not in str(loop.schemas(chat=chat))
        with pytest.raises(ModelError, match="无法唯一"):
            await loop.outputs([("id", "qq_history", '{"query":"recent"}')], chat=chat)


async def test_unauthorized_chat_never_gets_an_inactive_history_guide(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (_, _, _, _, admin):
        assert admin.history_guide(GROUP)
        assert not admin.history_guide(Peer("123", GROUP.user, "elsewhere"))
        assert not admin.history_guide(Peer("456", GROUP.user, GROUP.group))
        admin.cfg.access.ignored_users.append(GROUP.user)
        assert not admin.history_guide(GROUP)
