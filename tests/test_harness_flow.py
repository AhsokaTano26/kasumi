"""Replay a full QQ delivery through the normal CLI wiring, SQLite and the real OpenAI SDK."""

import json
import logging
import sqlite3
from contextlib import closing

import httpx
import pytest
from test_engine import ALICE, GROUP
from test_full_history import ambient
from test_management import server
from test_quoted_images import JPG, quote, row
from test_runtime import response

from kasumi import cli
from kasumi.channels import qq
from kasumi.config import QQ, Chat, HistoryOptions, Management, OpenAI, Settings
from kasumi.core.conversation import Message
from kasumi.runtime import openai


@pytest.mark.parametrize("peer", [GROUP, ALICE])
async def test_model_can_request_older_history_after_reopening_without_a_user_command(
    tmp_path, peer, caplog
):
    opts = HistoryOptions(record_all=True, model_search_groups=["g1"], model_search_private=True)
    async with server(tmp_path, Management(), history=opts) as (_, _, _, _, admin):
        admin.archive.capture(Message(peer, "old", "场地定在弦月厅", sent_at=1))
        other = ALICE if peer.group else GROUP
        admin.archive.capture(Message(other, "unrelated", "场地定在别处", sent_at=2))

    requests = []

    def endpoint(req):
        payload = json.loads(req.content)
        requests.append(payload)
        if len(requests) == 1:
            call = {
                "type": "function_call",
                "name": "qq_history",
                "call_id": "read_history",
                "arguments": '{"query":"场地定在"}',
            }
            return httpx.Response(200, json=response() | {"output": [call]})
        return httpx.Response(200, json=response("弦月厅。"))

    caplog.set_level(logging.INFO, logger="kasumi")
    async with server(tmp_path, Management(), history=opts) as (send, _, app, _, _):
        app.config.openai.model = "gpt-6.3-astra"
        async with openai.Runtime(
            OpenAI(api_key="fixture"), transport=httpx.MockTransport(endpoint)
        ) as runtime:
            app.harness.backend = runtime
            result = await send("上次说的场地定在哪里来着？", peer)
            assert "弦月厅" in result
    first, continued = requests
    assert first["tools"] == continued["tools"] and first["tools"][0]["name"] == "qq_history"
    # The app recalls a relevant older message before the first generation.
    # The model can still call the exact search for further evidence.
    assert "弦月厅" in str(first["input"][-2]) and "别处" not in str(requests)
    assert "弦月厅" not in str(first["input"][:-2]) + str(first["input"][-1])
    assert "历史召回" in caplog.text
    output = continued["input"][-1]
    assert output["type"] == "function_call_output" and output["call_id"] == "read_history"
    assert "弦月厅" in output["output"] and "来着" not in output["output"]
    assert "历史检索" in caplog.text
    assert all(s not in caplog.text for s in ("弦月厅", "场地定在", "别处"))


@pytest.mark.parametrize("aligned", [True, False])
async def test_full_group_quoted_photo_profile_and_markdown_replay(
    tmp_path, monkeypatch, caplog, aligned
):
    cfg = Settings(
        home=tmp_path,
        qq=QQ(app_id="42", secret="fixture-only"),
        openai=OpenAI(api_key="fixture-only", prompt_cache=aligned),
        chat=Chat(debounce_ms=0, bubble_delay_ms=0),
        history=HistoryOptions(record_all=True, profiles=True),
    )
    sent, requests, downloads = [], [], []

    def respond(req):
        if req.method == "GET":
            downloads.append(str(req.url))
            return httpx.Response(200, content=b"\xff\xd8\xffimage")
        if req.url.path.endswith("/responses"):
            requests.append(json.loads(req.content))
            return httpx.Response(
                200, json=response("## 看图结果\n\n**第一步**\n```text\nA -> B\n```\n\n见 [1]")
            )
        if req.url.path.endswith("getAppAccessToken"):
            return httpx.Response(200, json={"access_token": "fixture", "expires_in": 360})
        assert req.url.path == "/v2/groups/room/messages"
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"id": "sent-1"})

    for module, name in ((qq, "QQClient"), (openai, "Runtime")):
        factory = getattr(module, name)
        monkeypatch.setattr(
            module,
            name,
            lambda opts, factory=factory: factory(opts, transport=httpx.MockTransport(respond)),
        )

    async def replay(engine, gateway, *, health):
        assert health.active_instance() == health.instance
        # A profile can follow its speaker. The rest of this ordinary message must not.
        gateway._dispatch(ambient("我喜欢木吉他。排练地点在青松路。", "earlier", user="alice"))
        for user, text in (("alice", "请叫我小夏吧。"), ("bob", "我叫小冬。")):
            frame = ambient(text, "ambient-" + user, user=user)
            frame["d"]["group_openid"] = "room"
            gateway._dispatch(frame)
        photo = quote("我叫小明。\n" + row(JPG))
        photo["t"] = "GROUP_MESSAGE_CREATE"
        photo["d"]["mentions"] = [{"member_openid": "bot", "is_you": True, "scope": "single"}]
        gateway._dispatch(photo)
        await engine.drain()
        assert engine.failed_turns == 0

    monkeypatch.setattr(cli, "serve", replay)
    caplog.set_level(logging.INFO, logger="kasumi")
    # The second run delivers the same frames after reopening the database.
    for _ in range(2):
        assert await cli.run(cfg, terminal=False, prompt=None) == 0
    assert len(requests) == len(sent) == len(downloads) == 1
    assert requests[0]["text"] == {"verbosity": "low"}
    assert "看图" in requests[0]["instructions"] and "80 字" in requests[0]["instructions"]
    assert "prompt_cache_options" not in requests[0]
    assert "prompt_cache_breakpoint" not in str(requests[0])
    assert ("prompt_cache_key" in requests[0]) is aligned
    if aligned:
        context, dynamic, question = requests[0]["input"]
        assert dynamic["role"] == "developer"
        assert "时间为" in dynamic["content"] and "时间为" not in requests[0]["instructions"]
        assert "身份只以本轮" in dynamic["content"]
        assert all(
            word not in dynamic["content"]
            for word in ("小夏", "小冬", "小明", "木吉他", "data:image")
        )
    else:
        context, question = requests[0]["input"]
        assert "时间为" in requests[0]["instructions"]
    assert context["role"] == question["role"] == "user"
    assert "小夏" in context["content"] and "小冬" not in context["content"]
    assert "木吉他" in context["content"] and "青松路" not in str(requests[0])
    assert "木吉他" not in requests[0]["instructions"]
    assert "小明" not in context["content"]
    assert [part["type"] for part in question["content"]] == ["input_text", "input_image"]
    assert sent[0]["msg_type"] == 2 and "> A -> B" in sent[0]["markdown"]["content"]
    with closing(sqlite3.connect(cfg.database)) as db:
        assert db.execute("SELECT count(*) FROM qq_history").fetchone() == (5,)
        assert db.execute("SELECT count(*) FROM qq_portraits").fetchone() == (3,)
        assert db.execute("SELECT body FROM qq_history WHERE sender='bot'").fetchone() == (
            sent[0]["markdown"]["content"],
        )
        saved = str(db.execute("SELECT body FROM qq_history").fetchall())
        assert "data:image" not in saved and "rkey" not in saved
    assert "图片=1 PDF=0" in caplog.text
    assert all(
        item not in caplog.text
        for item in (
            "小夏",
            "小冬",
            "小明",
            "木吉他",
            "青松路",
            "rkey",
            "fixture-only",
            "data:image",
        )
    )
