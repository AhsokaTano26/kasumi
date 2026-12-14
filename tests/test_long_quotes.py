"""Check the actual SDK payload, not just the decoded QQ event."""

import json
import logging
from contextlib import closing
from dataclasses import replace

import httpx
import pytest
from test_engine import LocalChat, running
from test_quoted_images import quote
from test_runtime import response

from kasumi.channels.qq import decode
from kasumi.config import Chat, OpenAI, Settings
from kasumi.core.conversation import Message, Peer
from kasumi.core.engine import Engine
from kasumi.core.groups import GroupContext
from kasumi.core.sessions import Store
from kasumi.runtime.openai import Runtime


@pytest.mark.parametrize("message_type", [0, 101, 102, 103])
@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
async def test_5000_characters_reach_the_model_intact(message_type, protocol, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="kasumi")
    text = "正文" * 2498 + "末尾标记"
    frame = quote(text, msg_idx="private-index")
    if message_type != 103:
        frame["d"].update(content=text, message_type=message_type, msg_elements=[])
    msg = decode("42", frame)
    seen = []

    def provider(req):
        payload = json.loads(req.content)
        if protocol == "responses":
            seen.append(payload["input"][-1]["content"])
            return httpx.Response(200, json=response("收到"))
        seen.append(payload["messages"][-1]["content"])
        return httpx.Response(
            200,
            json={
                "id": "test",
                "model": "mini",
                "object": "chat.completion",
                "created": 0,
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "收到"},
                    }
                ],
            },
        )

    cfg = Settings(
        home=tmp_path, chat=Chat(debounce_ms=0), openai=OpenAI(api_key="private", protocol=protocol)
    )
    async with Runtime(cfg.openai, transport=httpx.MockTransport(provider)) as model:
        with closing(Store(cfg.database, 16, 18_000)) as store:
            app = Engine(cfg, store, model, LocalChat())
            try:
                app.submit(msg)
                await app.drain()
                assert not app.failed_turns
            finally:
                await app.close()
    [body] = seen
    assert text in body and "已截断" not in body
    assert f"本轮文本={len(body)}" in caplog.text
    if message_type:
        assert f"引用解析 {msg.log_id}" in caplog.text and "截断=False" in caplog.text
    assert "末尾标记" not in caplog.text and "private" not in caplog.text


async def test_debounce_keeps_the_end_of_multi_node_forwards_and_the_caption(tmp_path):
    async with running(tmp_path, chat=Chat(debounce_ms=50)) as (_, app, model, _, _):
        frame = quote("")
        frame["d"].update(
            message_type=102,
            content="/a stop",
            msg_elements=[
                {"msg_idx": "older", "content": "一" * 5000 + "第一段完"},
                {"msg_idx": "newer", "content": "二" * 70_000 + "第二段完"},
            ],
        )
        msg = decode("42", frame)
        app.submit(msg)
        app.submit(Message(msg.peer, "follow", "读到哪了"))
        await app.drain()
        [prompt] = model.prompts
        assert prompt.text.startswith("读到哪了")
        assert prompt.text.index("第一段完") < prompt.text.index("第二段完")
        assert "/a stop" in prompt.text and "已截断" not in prompt.text


@pytest.mark.parametrize("group", [None, "room"])
def test_index_only_long_quote_is_scoped_and_not_an_ambient_history_expansion(group):
    ctx = GroupContext(Chat(group_context={"room": 10}))
    peer = Peer("42", "alice", group)
    source = "长" * 4998 + "终点"
    ctx.add(Message(peer, "one", source, index="known", ambient=bool(group)))
    other = Peer("42", "bob", group) if group else peer
    question = Message(other, "two", "问题", ref="known")
    _, recent = ctx.context(replace(question, ref=""), "sid")
    assert "终点" not in recent and len(recent) <= 2000
    prompt = ctx.expand(question)
    assert source in prompt.quote + ctx.context(prompt, "sid")[1]
    frame = quote("", msg_idx="known")
    node = replace(decode("42", frame), peer=other)
    assert source in ctx.expand(node).quote
    outsiders = (Peer("42", "bob", "other"), Peer("42", "bob"), Peer("1", "alice", group))
    for outsider in outsiders:
        assert source not in ctx.expand(replace(node, peer=outsider)).quote
    ctx.clear(peer)
    assert source not in ctx.expand(node).quote + ctx.context(question, "sid")[1]
    assert ctx.original_bytes == 0


def test_long_quote_cache_expiry_eviction_and_link_redaction(monkeypatch, caplog):
    from kasumi.core import groups

    now = [0]
    monkeypatch.setattr(groups, "time", type("Clock", (), {"monotonic": lambda: now[0]}))
    # The redacted URL marker widens the first string to two bytes per character.
    monkeypatch.setattr(groups, "_ORIGINAL_BYTES", 3200)
    caplog.set_level(logging.INFO, logger="kasumi")
    ctx = GroupContext(Chat(group_context={"room": 8}, group_context_seconds=60))
    peer = Peer("42", "alice", "room")
    source = "a" * 1400 + " https://private.invalid/?key=private-value end-of-message"
    ctx.add(Message(peer, "m", source, index="a", ambient=True))
    question = Message(peer, "q", "?", ref="a", log_id="#10")
    original = ctx.context(question, "sid")[1]
    assert "end-of-message" in original and "private" not in original
    ctx.add(Message(peer, "n", "b" * 1400, index="b", ambient=True))
    assert ctx.original_bytes <= 3200
    assert "仅保留摘要" in ctx.context(question, "sid")[1]
    assert "仅摘要=True" in caplog.text and "end-of-message" not in caplog.text
    now[0] = 61
    ctx.add(Message(peer, "more", "hello", index="c", ambient=True))
    assert ctx.original_bytes == 0
    assert "b" * 400 not in ctx.context(replace(question, ref="b"), "sid")[1]


@pytest.mark.parametrize("boundary", ["nodes", "depth"])
def test_structural_bounds_mark_incomplete_qq_records_even_without_a_text_cap(boundary, caplog):
    from kasumi.channels.elements import MAX_DEPTH, MAX_NODES

    frame = quote("top")
    if boundary == "nodes":
        frame["d"]["msg_elements"] = [{"content": "private-value"}] * MAX_NODES
    else:
        node = frame["d"]["msg_elements"][0]
        for _ in range(MAX_DEPTH):
            child = {"content": "private-value"}
            node["msg_elements"] = [child]
            node = child
    msg = decode("42", frame)
    assert "部分内容已截断" in msg.quote
    assert "截断=True" in caplog.text and "private-value" not in caplog.text


async def test_over_limit_fails_clearly_without_retrying_a_partial_quote(tmp_path, caplog):
    text = "文" * 70_000 + "原文终点"
    lengths = []

    def provider(req):
        last = json.loads(req.content)["input"][-1]["content"]
        assert last.endswith(text)
        lengths.append(len(last))
        return httpx.Response(
            400,
            json={"error": {"code": "context_length_exceeded", "message": "private-data"}},
        )

    cfg = Settings(
        home=tmp_path,
        chat=Chat(debounce_ms=0),
        openai=OpenAI(api_key="private", retry_transient=1),
    )
    channel = LocalChat()
    async with Runtime(cfg.openai, transport=httpx.MockTransport(provider)) as model:
        with closing(Store(cfg.database, 16, 18_000)) as store:
            app = Engine(cfg, store, model, channel)
            try:
                msg = decode("42", quote(text))
                app.submit(msg)
                await app.drain()
                assert len(lengths) == 1 and "上下文" in channel.answer(msg.id)[0]
                assert not store.history(msg.peer.key, store.active(msg.peer.key))
            finally:
                await app.close()
    assert "原因=上下文过长" in caplog.text and "HTTP=400" in caplog.text
    assert "原文终点" not in caplog.text and "private" not in caplog.text
