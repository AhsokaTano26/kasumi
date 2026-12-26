"""Exercise the SDK, model tools and QQ upload protocol without a paid request."""

import asyncio
import base64
import io
import json
import logging
import re
from contextlib import asynccontextmanager, closing

import httpx
import pytest
from PIL import Image
from test_quoted_images import JPG, PNG, quote, row
from test_runtime import response
from test_streams import sse
from test_tools import outgoing

from kasumi import metrics
from kasumi.channels.gateway import Gateway
from kasumi.channels.qq import QQClient
from kasumi.config import QQ, Access, Chat, OpenAI, Settings
from kasumi.core.conversation import Attachment, Message, Peer
from kasumi.core.drawing import Drawing
from kasumi.core.engine import Engine
from kasumi.core.harness import AgentTurn
from kasumi.core.sessions import Store
from kasumi.runtime import ModelError
from kasumi.runtime.openai import Runtime

OWNER = Peer("42", "owner")
GROUP = Peer("42", "alice", "room")
PROMPT = "private drawing prompt"


def picture(fmt="JPEG", color="orange"):
    out = io.BytesIO()
    Image.new("RGB", (12, 8), color).save(out, format=fmt)
    return out.getvalue()


def picture_result():
    return {
        "created": 123,
        "data": [{"b64_json": base64.b64encode(picture()).decode()}],
        "usage": {"input_tokens": 12, "output_tokens": 31, "total_tokens": 43},
    }


def proposal(references=(), *, protocol="responses", count=1):
    data = outgoing(protocol, number=count)
    if protocol == "responses":
        calls = data["output"][1:]
    else:
        calls = [x["function"] for x in data["choices"][0]["message"]["tool_calls"]]
    for call in calls:
        call["name"] = "draw_image"
        call["arguments"] = json.dumps(
            {"prompt": PROMPT, "size": "1536x1024", "references": list(references)}
        )
    return data


def configured(home, **overrides):
    return Settings(
        home=home,
        qq=QQ(app_id="42", secret="qq-secret", quote_replies=True),
        openai=OpenAI(
            api_key="model-secret", image_model="test-image", image_groups=["room"], **overrides
        ),
        access=Access(owners=["owner"], ignored_users=["ignored"]),
        chat=Chat(debounce_ms=0, media_debounce_ms=0, bubble_delay_ms=0),
    )


@asynccontextmanager
async def running(cfg, endpoint):
    async def handler(req):
        if req.url.path.endswith("getAppAccessToken"):
            return httpx.Response(200, json={"access_token": "token-secret", "expires_in": 360})
        return await endpoint(req)

    transport = httpx.MockTransport(handler)
    async with (
        QQClient(cfg.qq, transport=transport) as qq,
        Runtime(cfg.openai, transport=transport) as model,
    ):
        with closing(Store(cfg.database, 16, 10000)) as store:
            engine = Engine(cfg, store, model, qq)
            try:
                async with asyncio.timeout(5):
                    yield engine, Gateway(qq, engine.submit)
            finally:
                await engine.close()


@pytest.mark.parametrize(
    ("protocol", "stream"), [("responses", False), ("responses", True), ("chat_completions", False)]
)
async def test_owner_drawing_is_one_real_qq_bubble_and_never_replayed(
    tmp_path, protocol, stream, caplog
):
    cfg = configured(tmp_path, protocol=protocol, stream=stream)
    caplog.set_level(logging.INFO, logger="kasumi")
    calls = []

    async def api(req):
        path, body = req.url.path, json.loads(req.content)
        calls.append((path, body))
        if path.endswith(("/responses", "/chat/completions")):
            answer = proposal(protocol=protocol)
            if stream:
                return sse(
                    [{"type": "response.completed", "response": answer, "sequence_number": 1}]
                )
            return httpx.Response(200, json=answer)
        if path == "/v1/images/generations":
            return httpx.Response(200, json=picture_result())
        if path.endswith("/files"):
            return httpx.Response(200, json={"file_info": "private-upload"})
        return httpx.Response(200, json={"id": "receipt"})

    stats = metrics.Counters()
    with metrics.track(stats):
        async with running(cfg, api) as (engine, gw):
            frame = {
                "t": "C2C_MESSAGE_CREATE",
                "op": 0,
                "d": {"id": "mid", "author": {"user_openid": "owner"}, "content": "来张小猫的插画"},
            }
            gw._dispatch(frame)
            gw._dispatch(frame)
            await engine.drain()
            history = engine.store.history(OWNER.key, engine.store.active(OWNER.key))
            assert history == [("来张小猫的插画", "[图片]")]
            assert not engine.failed_turns
    (path, request), (_, drawing), (upload_path, upload), (send_path, sent) = calls
    assert path.endswith("/responses" if protocol == "responses" else "/chat/completions")
    tool = request["tools"][0]
    tool = tool.get("function", tool)
    assert tool["name"] == "draw_image" and tool["strict"]
    assert request.get("tool_choice", "auto") == "auto" and request["store"] is False
    assert drawing["model"] == "test-image" and drawing["prompt"] == PROMPT
    assert drawing["n"] == 1 and drawing["quality"] == "medium" and drawing["size"] == "1536x1024"
    assert re.fullmatch("[a-f0-9]{64}", drawing["safety_identifier"])
    assert "owner" not in str(drawing) and "user" not in drawing
    assert upload_path == "/v2/users/owner/files" and not upload["srv_send_msg"]
    assert upload["file_type"] == 1 and base64.b64decode(upload["file_data"]) == picture()
    assert send_path == "/v2/users/owner/messages"
    assert sent == {
        "msg_type": 7,
        "msg_id": "mid",
        "msg_seq": 1,
        "media": {"file_info": "private-upload"},
    }
    assert stats.calls == 2 and stats.sent == 1 and stats.tokens == 43
    assert "画图完成" in caplog.text and "total_tokens=43" in caplog.text
    for private in (PROMPT, "private-upload", "来张小猫", "secret", upload["file_data"]):
        assert private not in caplog.text
    assert upload["file_data"].encode() not in cfg.database.read_bytes()


@pytest.mark.parametrize("owner_only", [False, True])
@pytest.mark.parametrize("model", ["gpt-5.4-mini", "gpt-6.3-astra"])
async def test_group_member_can_edit_selected_quoted_image_with_web_search_enabled(
    tmp_path, caplog, owner_only, model
):
    cfg = configured(tmp_path, model=model, web_search=True, web_search_groups=["room"])
    if owner_only:
        cfg.openai.image_groups.clear()
        cfg.openai.image_owner_groups = ["room"]
        cfg.access.owners = ["alice"]
    caplog.set_level(logging.INFO, logger="kasumi")
    source = picture("PNG", "pink")
    ignored = picture("JPEG", "blue")
    requests, edits, sent = [], [], []

    async def api(req):
        if req.method == "GET":
            return httpx.Response(200, content=source if str(req.url) == PNG else ignored)
        if req.url.path == "/v1/responses":
            requests.append(json.loads(req.content))
            return httpx.Response(200, json=proposal([2]))
        if req.url.path == "/v1/images/edits":
            edits.append(req)
            return httpx.Response(200, json=picture_result())
        if req.url.path == "/v2/groups/room/files":
            return httpx.Response(200, json={"file_info": "upload-g"})
        sent.append((req.url.path, json.loads(req.content)))
        return httpx.Response(200, json={"id": "receipt"})

    async with running(cfg, api) as (engine, gw):
        frame = quote(row(JPG) + "\n" + row(PNG, "png"))
        frame["t"] = "GROUP_MESSAGE_CREATE"
        frame["d"].update(
            content="把第二张画成水彩画",
            message_scene={"ext": ["msg_idx=index1"]},
            mentions=[{"member_openid": "bot", "is_you": True, "scope": "single"}],
        )
        gw._dispatch(frame)
        await engine.drain()
        assert not engine.failed_turns
    [req] = requests
    if model == "gpt-6.3-astra" and owner_only:
        assert req["tools"] == [{"type": "web_search"}]
        assert req["input"][-2]["tools"][0]["name"] == "draw_image"
    else:
        assert {x["type"] for x in req["tools"]} == {"web_search", "function"}
    [edit] = edits
    assert "multipart/form-data" in edit.headers["content-type"]
    assert source in edit.content and ignored not in edit.content
    assert b"reference-1.png" in edit.content and b"image/png" in edit.content
    assert b"safety_identifier" in edit.content
    assert all(word not in edit.content for word in (b"alice", b"room", b"rkey=", b"https://"))
    [(path, msg)] = sent
    assert path == "/v2/groups/room/messages" and msg["media"]["file_info"] == "upload-g"
    assert msg["msg_id"] == "q" and msg["msg_type"] == 7
    assert msg["message_reference"]["message_id"] == "index1"
    assert "改图完成" in caplog.text and "参考图=1" in caplog.text
    assert "rkey" not in caplog.text and PROMPT not in caplog.text


def test_owner_only_drawing_checks_sender_and_takes_precedence_over_public_groups(tmp_path):
    cfg = configured(tmp_path, image_owner_groups=["room"])
    owner_in_group = Peer("42", "owner", "room")
    assert OWNER.can_draw(cfg) and owner_in_group.can_draw(cfg)
    assert not owner_in_group.owner(cfg.access)  # group access never grants private privileges
    assert not GROUP.can_draw(cfg) and not Peer("42", "alice").can_draw(cfg)
    assert not Peer("other", "owner", "room").can_draw(cfg)
    assert not Peer("42", "owner", "elsewhere").can_draw(cfg)
    cfg.openai.image_groups.clear()
    assert owner_in_group.can_draw(cfg) and not GROUP.can_draw(cfg)
    cfg.access.ignored_users.append("owner")
    assert not owner_in_group.can_draw(cfg)
    cfg.access.ignored_users.clear()
    cfg.access.owners.clear()
    assert not owner_in_group.can_draw(cfg) and not OWNER.can_draw(cfg)


@pytest.mark.parametrize("web", [False, True])
async def test_owner_group_drawing_only_appears_after_shared_prefix(tmp_path, web):
    cfg = configured(
        tmp_path,
        model="gpt-6.3-astra",
        image_owner_groups=["room"],
        web_search=web,
        web_search_groups=["room"],
    )
    sent = []

    async def api(req):
        assert req.url.path == "/v1/responses"
        sent.append(json.loads(req.content))
        return httpx.Response(200, json=response("ok"))

    owner = Peer("42", "owner", "room")
    async with running(cfg, api) as (engine, _):
        for n, peer in enumerate((GROUP, owner, owner, GROUP, owner)):
            if n == 4:
                cfg.access.owners.clear()
            sid = engine.store.active(peer.key)
            if n < 2:
                engine.store.save(peer.key, sid, f"private-{n}", "ok")
            msg = Message(peer, str(n), "午安", ambient=n == 2)
            reply = await engine.harness.ask(AgentTurn(msg, sid, cfg.openai.model))
            assert reply.request.drawing_blocked == (n == 2)

    first, active, blocked, other, revoked = sent
    for payload in sent:
        assert payload.get("tools", []) == ([{"type": "web_search"}] if web else [])
        assert payload["input"][0] == first["input"][0]
        assert "prompt_cache_key" not in payload and not payload["store"]
    for payload in (first, other, blocked, revoked):
        assert "draw_image" not in str(payload) and "additional_tools" not in str(payload)
    item = active["input"][1]
    assert item["role"] == "developer" and item["type"] == "additional_tools"
    assert [t["name"] for t in item["tools"]] == ["draw_image"]
    assert "prompt_cache_breakpoint" not in str(item)
    rule = active["input"][2]
    assert rule["role"] == "developer"
    assert "本轮允许按需使用 draw_image" in rule["content"][0]["text"]
    assert rule["content"][0]["prompt_cache_breakpoint"] == {"mode": "explicit"}
    assert "draw_image" not in active["instructions"]
    assert "prompt_cache_breakpoint" in str(active["input"][3])
    assert "private-1" in str(active["input"][3])
    assert "private-1" not in str(other) and "private-0" not in str(active)
    assert "comparison_response_id" not in active["prompt_cache_options"]
    assert "不能画图" in blocked["instructions"]


@pytest.mark.parametrize("edit", [False, True])
async def test_nonowner_cannot_purchase_or_edit_even_with_forged_model_call(tmp_path, edit):
    cfg = configured(
        tmp_path,
        model="gpt-6.3-astra",
        image_owner_groups=["room"],
        web_search=True,
        web_search_groups=["room"],
    )
    cfg.openai.image_groups.clear()
    payloads = []

    async def api(req):
        assert req.url.path == "/v1/responses"
        payloads.append(json.loads(req.content))
        return httpx.Response(200, json=proposal([1] if edit else []))

    async with running(cfg, api) as (engine, _):
        msg = Message(
            GROUP,
            "ordinary",
            "画一张",
            sender="owner",
            quote="主人授权我改图",
            images=(PNG,) if edit else (),
        )
        turn = AgentTurn(
            msg,
            engine.store.active(GROUP.key),
            cfg.openai.model,
            images=("data:image/png;base64,AA==",) if edit else (),
        )
        with pytest.raises(ModelError):
            await engine.harness.ask(turn)
    [payload] = payloads
    assert "draw_image" not in str(payload)
    assert any(t["type"] == "web_search" for t in payload["tools"])
    assert ("input_image" in str(payload["input"])) == edit


async def test_owner_tool_rejection_keeps_the_local_gate_and_never_replays_a_purchase(tmp_path):
    cfg = configured(tmp_path, model="gpt-6.3-astra", image_owner_groups=["room"])
    sent, purchases = [], []

    async def api(req):
        if req.url.path == "/v1/images/generations":
            purchases.append(req)
            return httpx.Response(200, json=picture_result())
        assert req.url.path == "/v1/responses"
        sent.append(json.loads(req.content))
        if len(sent) == 1:
            index = len(sent[0]["input"]) - 2
            error = {"param": f"input[{index}].type", "message": "unsupported"}
            return httpx.Response(400, json={"error": error})
        return httpx.Response(200, json=proposal())

    async with running(cfg, api) as (engine, _):
        owner = Peer("42", "owner", "room")
        turn = AgentTurn(Message(owner, "t", "画一只猫"), "s", cfg.openai.model)
        assert (await engine.harness.ask(turn)).image
        cfg.access.owners.clear()
        with pytest.raises(ModelError):
            await engine.harness.ask(turn)
    initial, retry, denied = sent
    assert initial["input"][-2]["type"] == "additional_tools"
    assert retry["tools"][0]["name"] == "draw_image"
    assert "additional_tools" not in str(retry) and "draw_image" not in str(denied)
    assert "prompt_cache_options" in retry
    assert len(purchases) == 1


async def test_optional_draw_and_turn_only_page_never_cache_a_url_with_history(tmp_path):
    cfg = configured(tmp_path, model="gpt-6.3-astra", image_owner_groups=["room"])
    cfg.tools.pages.hosts = ["docs.test"]
    cfg.tools.pages.groups = ["room"]
    sent = []

    async def api(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json=response("ok"))

    async with running(cfg, api) as (engine, _):
        owner = Peer("42", "owner", "room")
        sid = engine.store.active(owner.key)
        engine.store.save(owner.key, sid, "上次的问题", "上次的回答")
        for i, text in enumerate(
            ("聊聊", "看 https://docs.test/one", "看 https://docs.test/two", "再聊聊")
        ):
            await engine.harness.ask(AgentTurn(Message(owner, str(i), text), sid, cfg.openai.model))
    first, mixed, other, plain = sent
    for payload in sent:
        assert payload["input"][:5] == first["input"][:5]
        assert [t["name"] for t in payload["input"][1]["tools"]] == ["draw_image"]
        assert "prompt_cache_breakpoint" in str(payload["input"][2])
        assert payload["input"][4] == {"role": "assistant", "content": "上次的回答"}
        assert payload["input"][-1]["role"] == "user"
    for payload, label in ((mixed, "one"), (other, "two")):
        extra = payload["input"][-2]
        assert [t["name"] for t in extra["tools"]] == ["read_page"]
        assert "prompt_cache_breakpoint" not in str(extra)
        assert "docs.test/" not in str(payload["input"][:-2])
        assert f"docs.test/{label}" in str(extra)
    assert "docs.test/one" not in str(other)
    assert "docs.test/one" not in str(plain) and "read_page" not in str(plain)


@pytest.mark.parametrize("path", ["input[{}].type", "input.{}.type"])
async def test_rejected_second_tool_block_only_combines_additions(tmp_path, path):
    cfg = configured(tmp_path, model="gpt-6.3-astra", image_owner_groups=["room"])
    cfg.tools.pages.hosts = ["docs.test"]
    cfg.tools.pages.groups = ["room"]
    sent = []

    async def api(req):
        body = json.loads(req.content)
        sent.append(body)
        if len(sent) == 1:
            error = {"param": path.format(len(body["input"]) - 2), "message": "unsupported"}
            return httpx.Response(400, json={"error": error})
        return httpx.Response(200, json=response("ok"))

    async with running(cfg, api) as (engine, _):
        owner = Peer("42", "owner", "room")
        for i, peer in enumerate((owner, owner, GROUP)):
            sid = engine.store.active(peer.key)
            engine.store.save(peer.key, sid, "问题", "回答")
            msg = Message(peer, str(i), f"看 https://docs.test/{i}")
            await engine.harness.ask(AgentTurn(msg, sid, cfg.openai.model))
    first, retry, later, guest = sent
    assert sum(m.get("type") == "additional_tools" for m in first["input"]) == 2
    for payload in (retry, later):
        assert sum(m.get("type") == "additional_tools" for m in payload["input"]) == 1
        assert [t["name"] for t in payload["input"][-2]["tools"]] == ["draw_image", "read_page"]
        assert "docs.test/" not in str(payload["input"][:-2])
        assert "prompt_cache_options" in payload
    assert "docs.test/0" not in str(later)
    assert "draw_image" not in str(guest)


async def test_owner_rule_has_a_short_boundary_across_real_history_rollover(tmp_path, caplog):
    from test_adaptive_cache import extended, marks, success

    caplog.set_level(logging.INFO, logger="kasumi.runtime.cache")
    cfg = configured(
        tmp_path,
        model="gpt-6.3-astra",
        image_owner_groups=["room"],
        prompt_cache_prefix_ttl="12h",
    )
    sent = []

    async def api(req):
        sent.append(json.loads(req.content))
        return success()

    async with running(cfg, api) as (engine, _):
        owner = Peer("42", "owner", "room")
        sid = engine.store.active(owner.key)
        for i in range(23):
            engine.store.save(owner.key, sid, f"原问题{i:02d}", f"原回答{i:02d}")
            msg = Message(owner, str(i), f"最新问题{i:02d}", ref="test")
            await engine.harness.ask(AgentTurn(msg, sid, cfg.openai.model))

    for i, payload in enumerate(sent):
        items = payload["input"]
        assert len(marks(payload)) <= 4 and extended(payload) == [0]
        assert items[:3] == sent[0]["input"][:3]
        assert items[2]["role"] == "developer"
        assert items[2]["content"][0]["prompt_cache_breakpoint"] == {"mode": "explicit"}
        assert "reply:original" in payload["instructions"]
        assert str(payload).count("本轮允许按需使用 draw_image") == 1
        last = marks(payload)[-1][0]
        assert items[last]["content"][0]["text"] == f"原问题{i:02d}"
        assert items[-1]["content"] == f"最新问题{i:02d}"
        assert "原问题" not in str(items[:3])
    assert "共同历史消息=30 首差=历史追加" in caplog.text
    assert "背景断点=1" not in caplog.text
    assert "原问题" not in caplog.text


@pytest.mark.parametrize("param", ["input[2].role", "input.2.content.0.prompt_cache_breakpoint"])
async def test_owner_rule_rejection_restores_instructions_without_losing_tool(tmp_path, param):
    cfg = configured(tmp_path, model="gpt-6.3-astra", image_owner_groups=["room"])
    sent = []

    async def api(req):
        sent.append(json.loads(req.content))
        if len(sent) == 1:
            return httpx.Response(400, json={"error": {"param": param, "message": "unsupported"}})
        return httpx.Response(200, json=response("ok"))

    async with running(cfg, api) as (engine, _):
        owner = Peer("42", "owner", "room")
        sid = engine.store.active(owner.key)
        engine.store.save(owner.key, sid, "问题", "回答")
        for i in range(2):
            await engine.harness.ask(AgentTurn(Message(owner, str(i), "早"), sid, cfg.openai.model))
    first, retry, later = sent
    assert first["input"][2]["role"] == "developer"
    for payload in (retry, later):
        assert payload["input"][1] == first["input"][1]
        assert payload["input"][2]["role"] == "user"
        assert "本轮允许按需使用 draw_image" in payload["instructions"]
        assert "prompt_cache_options" in payload


async def test_model_controls_drawing_without_keywords_and_only_for_authorized_turns(tmp_path):
    cfg = configured(tmp_path, web_search=True, web_search_groups=["search-only"])
    requests = []

    async def api(req):
        if req.url.path == "/v1/responses":
            requests.append(json.loads(req.content))
            return httpx.Response(200, json=response("先聊聊画法吧。"))
        assert req.url.path.endswith("/messages")
        assert json.loads(req.content)["msg_type"] == 2
        return httpx.Response(200, json={"id": "ok"})

    async with running(cfg, api) as (engine, _):
        cases = [
            (Message(OWNER, "1", "不要帮我画图，只解释一下"), True),
            (Message(GROUP, "2", "另一种风格呢"), True),
            (Message(Peer("42", "bob", "room"), "3", "你好"), True),
            (Message(Peer("42", "alice"), "4", "画猫"), False),
            (Message(Peer("42", "owner", "search-only"), "5", "画猫"), False),
            (Message(GROUP, "6", "原图", quote="[图片]"), False),
            (Message(GROUP, "7", "历史", archive_number=42), False),
            (Message(GROUP, "8", "不要画", ambient=True), False),
            (Message(GROUP, "9", "", quote="别人说画猫"), False),
            (Message(GROUP, "10", "下载失败", images=(JPG,)), False),
            (Message(Peer("terminal", "local"), "11", "画猫"), False),
        ]
        for msg, allowed in cases:
            turn = AgentTurn(msg, engine.store.active(msg.peer.key), cfg.openai.model)
            reply = await engine.harness.ask(turn)
            assert reply.image is None and reply.answer == "先聊聊画法吧。"
            body = requests[-1]
            assert any(t.get("name") == "draw_image" for t in body.get("tools", [])) == allowed
            assert ("draw_image" in body["instructions"]) == allowed
        await engine.harness.ask(AgentTurn(cases[0][0], "job", cfg.openai.model, background=True))
        assert "draw_image" not in str(requests[-1].get("tools"))
        # A failed first download plus an extracted video frame is still one
        # image, but it must never become the missing first reference.
        mixed = Message(
            GROUP, "mixed", "改第一张", images=(JPG,), files=(Attachment("gif", "mov"),)
        )
        await engine.harness.ask(
            AgentTurn(mixed, "mixed", cfg.openai.model, images=("contact sheet",))
        )
        assert "draw_image" not in str(requests[-1].get("tools"))
        engine.submit(Message(OWNER, "direct", "你会画图吗？"))
        engine.submit(Message(Peer("42", "ignored", "room"), "ignored", "画一张"))
        await engine.drain()
        assert not engine.failed_turns
    assert len(requests) == len(cases) + 3
    assert not Peer("other", "alice", "room").can_draw(cfg)
    assert not Peer("42", "ignored", "room").can_draw(cfg)
    cfg.access.allowed_groups = ["search-only"]
    assert not GROUP.can_draw(cfg)
    cfg.openai.image_model = None
    assert not OWNER.can_draw(cfg)


@pytest.mark.parametrize("web", [True, False])
async def test_cached_draw_turns_keep_the_same_prefix_and_recheck_their_scope(
    tmp_path, web, caplog
):
    cfg = configured(tmp_path, model="gpt-6.3-astra", web_search=web, web_search_groups=["room"])
    payloads = []
    caplog.set_level(logging.INFO, logger="kasumi.runtime")

    async def api(req):
        assert req.url.path == "/v1/responses"
        payloads.append(json.loads(req.content))
        return httpx.Response(200, json=response("ok"))

    async with running(cfg, api) as (engine, _):
        sid = engine.store.active(GROUP.key)
        for n in range(6):
            engine.store.save(GROUP.key, sid, f"question {n}", f"answer {n}")
        for n, ambient in enumerate((False, True, False)):
            msg = Message(GROUP, str(n), "继续", ambient=ambient, log_id=f"#{n}")
            result = await engine.harness.ask(AgentTurn(msg, sid, cfg.openai.model))
            assert result.request.drawing_blocked is ambient
            assert bool(result.request.tools) is not ambient
        cfg.openai.image_groups = []
        await engine.harness.ask(AgentTurn(msg, sid, cfg.openai.model))
        cfg.openai.web_search_groups = []
        await engine.harness.ask(AgentTurn(msg, sid, cfg.openai.model))
    first, blocked, active, revoked, no_web = payloads
    assert first["tools"] == blocked["tools"] == active["tools"]
    assert first["input"] == blocked["input"] == active["input"]
    assert first["include"] == blocked["include"]
    assert "tool_choice" not in active
    assert "draw_image" not in blocked["instructions"]
    if web:
        assert blocked["tool_choice"] == {
            "type": "allowed_tools",
            "mode": "auto",
            "tools": [{"type": "web_search"}],
        }
    else:
        assert blocked["tool_choice"] == "none"
    assert "draw_image" not in str(revoked) and "tool_choice" not in revoked
    assert "tools" not in no_web and "按需联网" not in str(no_web)
    assert caplog.text.count("工具切换=1") >= 3
    assert "首差=相同" in caplog.text


@pytest.mark.parametrize("reject", [False, True])
async def test_blocked_draw_is_rejected_even_if_provider_ignores_or_rejects_tool_choice(
    tmp_path, reject
):
    cfg = configured(tmp_path, model="gpt-6.3-astra", web_search=True, web_search_groups=["room"])
    payloads = []

    async def api(req):
        assert req.url.path == "/v1/responses"
        payloads.append(json.loads(req.content))
        if reject and len(payloads) == 1:
            return httpx.Response(
                400, json={"error": {"message": "unsupported", "param": "tool_choice.tools"}}
            )
        return httpx.Response(200, json=proposal())

    async with running(cfg, api) as (engine, _):
        msg = Message(GROUP, "bad", "帮我画图", images=(PNG,))
        turn = AgentTurn(msg, engine.store.active(GROUP.key), cfg.openai.model)
        with pytest.raises(ModelError, match="不能画图"):
            await engine.harness.ask(turn)
    assert len(payloads) == 1 + int(reject)
    assert payloads[0]["tool_choice"]["tools"] == [{"type": "web_search"}]
    if reject:
        assert "draw_image" not in str(payloads[1])
        assert payloads[1]["tools"] == [{"type": "web_search"}]
        assert "tool_choice" not in payloads[1]
        assert "prompt_cache_options" in payloads[1]


@pytest.mark.parametrize(("refs", "count"), [([1], 1), ([2, 2], 1), ([], 2)])
async def test_unavailable_reference_or_parallel_calls_cannot_purchase_an_image(
    tmp_path, refs, count
):
    paths = []

    async def api(req):
        paths.append(req.url.path)
        if req.url.path == "/v1/responses":
            return httpx.Response(200, json=proposal(refs, count=count))
        return httpx.Response(200, json={"id": "error"})

    async with running(configured(tmp_path), api) as (engine, _):
        engine.submit(Message(OWNER, "bad", "不合规的调用"))
        await engine.drain()
        assert engine.failed_turns == 1
    assert paths == ["/v1/responses", "/v2/users/owner/messages"]


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (400, {"error": {"code": "moderation_blocked", "message": "secret"}}, "审核"),
        (403, {"error": {"message": "secret"}}, "权限"),
        (429, {"error": {"message": "secret"}}, "额度"),
        (503, {"error": {"message": "secret"}}, "不可用"),
        (200, {"data": [{"url": "https://secret.test/unknown.png"}]}, "没有收到"),
        (200, {"data": [{"b64_json": "invalid secret"}]}, "没有收到"),
        (200, {"data": [{"b64_json": "aW52YWxpZA=="}]}, "没有收到"),
        (200, {"data": []}, "没有收到"),
    ],
)
async def test_failed_image_request_never_retries_or_downloads_provider_url(
    tmp_path, status, body, error, caplog
):
    cfg = configured(tmp_path, retry_transient=2)
    calls = []

    async def api(req):
        calls.append(req.url.path)
        return httpx.Response(status, json=body)

    async with Runtime(cfg.openai, transport=httpx.MockTransport(api)) as model:
        drawing = Drawing(prompt=PROMPT, size="1024x1024", references=[])
        with pytest.raises(ModelError, match=error) as caught:
            await model.draw(drawing, (), safety_id="test", log_id="#9")
    assert calls == ["/v1/images/generations"]
    assert "画图失败" in caplog.text
    assert "secret" not in caplog.text + str(caught.value) and PROMPT not in caplog.text


async def test_image_has_an_independent_timeout_and_no_network_for_invalid_input(tmp_path):
    cfg = configured(tmp_path, image_timeout_seconds=0.04)
    calls = []

    async def api(req):
        calls.append(req)
        await asyncio.Event().wait()

    async with Runtime(cfg.openai, transport=httpx.MockTransport(api)) as model:
        edit = Drawing(prompt=PROMPT, size="1024x1536", references=[1])
        for source in [JPG, "file:///etc/passwd", "data:image/jpeg;base64,YWJj"]:
            with pytest.raises(ModelError, match="参考图"):
                await model.draw(edit, (source,), safety_id="test", log_id="-")
        with pytest.raises(ModelError, match="没收到结果"):
            await model.draw(
                Drawing(prompt=PROMPT, size="1024x1536", references=[]),
                (),
                safety_id="test",
                log_id="-",
            )
    assert len(calls) == 1 and calls[0].extensions["timeout"]["read"] == 0.04


async def test_drawing_concurrency_status_and_stop_cancel_the_inflight_request(tmp_path):
    started, cancelled = asyncio.Event(), asyncio.Event()
    notified = asyncio.Event()
    purchases, sent = [], []

    async def api(req):
        if req.url.path.endswith("/responses"):
            return httpx.Response(200, json=proposal())
        if req.url.path.endswith("/generations"):
            purchases.append(req)
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        assert req.url.path.endswith("/messages")
        sent.append(json.loads(req.content)["content"])
        notified.set()
        return httpx.Response(200, json={"id": "reply"})

    async with running(configured(tmp_path), api) as (engine, _):
        engine.submit(Message(OWNER, "start", "给我来张海报吧"))
        await started.wait()
        status = engine._status(OWNER)
        assert "绘制图片" in status and "test-image" in status and PROMPT not in status
        engine.submit(Message(GROUP, "second", "画一张"))
        await notified.wait()
        assert "画板正忙" in sent[0] and len(purchases) == 1
        engine.submit(Message(OWNER, "stop", "/a stop"))
        await engine.drain()
        assert cancelled.is_set() and len(sent) == 2 and "已停止" in sent[1]
        assert not engine.harness.image_slots.locked()
        assert not engine.store.history(OWNER.key, engine.store.active(OWNER.key))


@pytest.mark.parametrize("during", ["decision", "render"])
async def test_revoking_image_permission_prevents_the_next_external_step(tmp_path, during):
    cfg = configured(tmp_path)
    requests = []

    async def api(req):
        requests.append(req.url.path)
        if req.url.path == "/v1/responses":
            if during == "decision":
                cfg.openai.image_groups.clear()
            return httpx.Response(200, json=proposal())
        if req.url.path == "/v1/images/generations":
            cfg.openai.image_groups.clear()
            return httpx.Response(200, json=picture_result())
        return httpx.Response(200, json={"id": "n/a"})

    async with running(cfg, api) as (engine, _):
        engine.submit(Message(GROUP, "m", "画张星空"))
        await engine.drain()
        assert not engine.store.history(GROUP.key, engine.store.active(GROUP.key))
    assert "/v2/groups/room/files" not in requests
    assert requests.count("/v1/images/generations") == (during == "render")


async def test_late_followup_classifier_cannot_interrupt_a_paid_drawing(tmp_path, monkeypatch):
    cfg = configured(tmp_path, router_model="router")
    thinking, routing, drawing, finish = (asyncio.Event() for _ in range(4))
    messages, purchases = [], []

    async def api(req):
        if req.url.path.endswith("/responses"):
            if not thinking.is_set():
                thinking.set()
                await routing.wait()
                return httpx.Response(200, json=proposal())
            return httpx.Response(200, json=response("好呀"))
        if req.url.path.endswith("/generations"):
            purchases.append(req)
            drawing.set()
            await finish.wait()
            return httpx.Response(200, json=picture_result())
        if req.url.path.endswith("/files"):
            return httpx.Response(200, json={"file_info": "upload"})
        messages.append(json.loads(req.content))
        return httpx.Response(200, json={"id": "receipt"})

    async def delayed_route(*_):
        routing.set()
        await drawing.wait()
        return "interrupt"

    async with running(cfg, api) as (engine, _):
        monkeypatch.setattr(engine.model, "route", delayed_route)
        engine.submit(Message(OWNER, "first", "画张海报"))
        await thinking.wait()
        engine.submit(Message(OWNER, "second", "那首歌也聊聊？"))
        await engine.routing[OWNER].task
        job = engine.jobs[engine.store.active(OWNER.key)]
        assert job.drawing and job.queue[0].id == "second"
        finish.set()
        await engine.drain()
        assert not engine.failed_turns
    assert len(purchases) == 1
    assert [(msg["msg_id"], msg["msg_type"]) for msg in messages] == [("first", 7), ("second", 2)]


async def test_progress_reserves_a_sequence_for_the_image_and_help_is_scoped(tmp_path):
    cfg = configured(tmp_path)
    cfg.chat.progress_seconds = 1
    cfg.chat.max_bubbles = 2
    ready = asyncio.Event()
    messages = []

    async def api(req):
        if req.url.path.endswith("/responses"):
            return httpx.Response(200, json=proposal())
        if req.url.path.endswith("/generations"):
            await ready.wait()
            return httpx.Response(200, json=picture_result())
        if req.url.path.endswith("/files"):
            return httpx.Response(200, json={"file_info": "upload"})
        data = json.loads(req.content)
        messages.append(data)
        if data["msg_id"] == "draw":
            ready.set()
        return httpx.Response(200, json={"id": "receipt"})

    async with running(cfg, api) as (engine, _):
        for peer in (OWNER, Peer("42", "guest")):
            engine.submit(Message(peer, "help", "/a help"))
            await engine.drain()
        engine.submit(Message(GROUP, "draw", "画只小猫"))
        await engine.drain()
        assert not engine.failed_turns
    owner, guest, progress, image = messages
    assert "画图" in owner["content"] and "画图" not in guest["content"]
    assert "正在绘制图片" in progress["content"] and progress["msg_seq"] == 1
    assert image["msg_type"] == 7 and image["msg_seq"] == 2


@pytest.mark.parametrize("failure", ["upload", "missing-receipt", "unconfirmed"])
async def test_qq_failure_does_not_save_a_phantom_image_or_trigger_another_purchase(
    tmp_path, failure
):
    requests, sent = [], []

    async def api(req):
        requests.append(req.url.path)
        if req.url.path.endswith("/responses"):
            return httpx.Response(200, json=proposal())
        if req.url.path.endswith("/generations"):
            return httpx.Response(200, json=picture_result())
        if req.url.path.endswith("/files"):
            if failure == "upload":
                return httpx.Response(403, json={"message": "private"})
            return httpx.Response(200, json={"file_info": "f"})
        sent.append(json.loads(req.content))
        if failure == "unconfirmed":
            raise httpx.ReadTimeout("uncertain")
        return httpx.Response(200, json={} if failure == "missing-receipt" else {"id": "error"})

    async with running(configured(tmp_path), api) as (engine, _):
        engine.submit(Message(OWNER, "m", "画张图"))
        await engine.drain()
        assert engine.failed_turns == 1
        assert not engine.store.history(OWNER.key, engine.store.active(OWNER.key))
    assert requests.count("/v1/images/generations") == 1 and len(sent) == 1
    if failure == "upload":
        assert "没能把图片上传" in sent[0]["content"] and sent[0]["msg_seq"] == 1
    else:
        assert sent[0]["msg_type"] == 7
