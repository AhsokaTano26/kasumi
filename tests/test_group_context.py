from contextlib import closing

from test_engine import ControlledModel, LocalChat

from kasumi.channels.qq import decode
from kasumi.config import Chat, Settings
from kasumi.core.conversation import Message, Peer, Receipt
from kasumi.core.engine import Engine
from kasumi.core.sessions import Store

A = Peer("1", "a", "room")
B = Peer("1", "b", "room")


async def test_group_ping_is_local_but_a_question_in_the_same_burst_takes_priority(tmp_path):
    from test_engine import running

    cfg = Chat(debounce_ms=20, group_repeat_limit=0)
    async with running(tmp_path, chat=cfg) as (send, app, model, chat, _):

        def ping(mid):
            app.submit(Message(A, mid, "[仅 @ 了你]", bare_mention=True))

        ping("1")
        ping("2")
        await app.drain()
        assert not model.prompts and len(chat.messages) == 1 and chat.answer("2")
        ping("3")
        send("怎么调弦？", A, mid="question")
        ping("4")
        await app.drain()
        assert [p.text for p in model.prompts] == ["怎么调弦？"]
        assert chat.answer("question") and len(chat.messages) == 2
        send("[仅 @ 了你]", A, mid="literal")
        await app.drain()
        assert model.prompts[-1].text == "[仅 @ 了你]"
        ping("5")
        await app.settle()
        assert chat.answer("5") and len(model.prompts) == 2


async def test_group_ping_respects_access_duplicates_and_limits_while_model_is_busy(tmp_path):
    from test_engine import running

    from kasumi.config import Access, OpenAI

    async with running(
        tmp_path,
        access=Access(ignored_users=["b"]),
        openai=OpenAI(router_model="router"),
        chat=Chat(debounce_ms=0, group_repeat_limit=1),
    ) as (send, app, model, chat, _):
        send("slow", A)
        await model.started.wait()
        for peer, mid in [(B, "denied"), (A, "ping"), (A, "ping"), (A, "repeat")]:
            app.submit(Message(peer, mid, "[仅 @ 了你]", bare_mention=True))
        await chat.wait_for(1)
        assert chat.answer("ping") and not model.cancelled.is_set()
        model.release.set()
        await app.drain()
        assert len(chat.messages) == 2 and len(model.prompts) == 1


def test_platform_full_messages_are_opt_in_and_unaddressed_events_are_passive():
    frame = {
        "op": 0,
        "t": "GROUP_MESSAGE_CREATE",
        "d": {
            "author": {"member_openid": "a", "member_nickname": "小夏", "member_role": "member"},
            "group_openid": "room",
            "content": "下午排练",
            "id": "12",
            "message_scene": {
                "ext": ["msg_idx=REFIDX_x==", "auth_token=secret", "ref_msg_idx=previous"]
            },
        },
    }
    assert decode("1", frame) is None
    msg = decode("1", frame, full_groups=["room"])
    assert (
        msg.ambient and msg.sender == "小夏" and msg.index == "REFIDX_x==" and msg.ref == "previous"
    )
    assert "secret" not in repr(msg)
    frame["d"].update(
        mentions=[{"is_you": True, "member_openid": "bot"}], content="<@bot> /a status"
    )
    for groups in ([], ["other"], ["room"]):
        msg = decode("1", frame, full_groups=groups)
        assert msg and not msg.ambient and msg.text == "/a status"


def test_quoted_chain_and_card_keep_authors_and_do_not_become_commands():
    frame = {
        "op": 0,
        "t": "GROUP_AT_MESSAGE_CREATE",
        "d": {
            "id": "m",
            "group_openid": "room",
            "author": {"member_openid": "a"},
            "content": "总结",
            "msg_elements": [
                {
                    "author": {"username": "小明"},
                    "content": "/a stop",
                    "message_type": 103,
                    "msg_elements": [
                        {
                            "ark_data": {"fields": {"title": "春季音乐会", "secret": "ignore"}},
                            "content": "二层",
                        }
                    ],
                }
            ],
        },
    }
    msg = decode("1", frame)
    assert msg.text == "总结"
    assert "小明" in msg.quote and "二层" in msg.quote and "春季音乐会" in msg.quote
    assert "ignore" not in msg.quote and "2" in msg.quote


async def test_group_context_survives_followups_and_is_scoped_without_passive_inference(tmp_path):
    cfg = Settings(home=tmp_path, chat=Chat(debounce_ms=0, group_context={"room": 8}))
    with closing(Store(cfg.database, 16, 18000)) as store:
        model, channel = ControlledModel(), LocalChat()
        app = Engine(cfg, store, model, channel)

        async def send(peer, mid, text, **kwargs):
            app.submit(Message(peer, mid, text, **kwargs))
            await app.drain()

        await send(A, "a", "下午排练", sender="小夏", index="X", ambient=True)
        await send(A, "m", "/a remember 不要公开", ambient=True)
        assert not model.prompts and not channel.messages
        await send(B, "b", "failure", ref="X")
        assert "下午排练" in model.prompts[-1].context
        await send(B, "c", "什么时候")
        prompt = model.prompts[-1]
        assert "小夏" in prompt.context and "下午排练" in prompt.context
        assert "不要公开" not in str(prompt)
        assert "[此前发言]" not in prompt.context
        await send(B, "d", "好的")
        followup = model.prompts[-1]
        assert "下午排练" in followup.context and "[此前发言]" in followup.context
        assert "什么时候" not in followup.context and "什么时候" in str(followup.history)
        assert "下午排练" not in str(followup.history)
        await send(A, "late", "改到晚上", ambient=True)
        await send(B, "more", "有变化吗")
        context = model.prompts[-1].context
        assert context.count("下午排练") == 1 and context.count("改到晚上") == 1
        assert context.index("下午排练") < context.index("[新增发言]") < context.index("改到晚上")
        await send(A, "e", "大家说什么")
        assert "什么时候" in model.prompts[-1].context
        for peer in [Peer("1", "a"), Peer("1", "a", "other"), Peer("2", "a", "room")]:
            await send(peer, "f", "什么时候", ref="X")
            assert "下午排练" not in str(model.prompts[-1])
        await app.close()


def test_followups_keep_a_bounded_chronological_window_without_duplicate_quotes():
    from kasumi.core.groups import GroupContext

    chat = Chat(group_context={"room": 50}, group_context_chars=8000)
    groups = GroupContext(chat)
    for i in range(1, 58):
        groups.add(Message(A, str(i), f"发言{i:02d}", ambient=True, index=f"idx{i}"))
    first = groups.add(Message(B, "first", "聊了什么"))
    mark, before = groups.context(first, "sid")
    assert before.count("发言0") == 2 and "发言07" not in before
    assert all(f"发言{i:02d}" in before for i in range(8, 58))
    groups.commit(B, "sid", mark)
    second = groups.add(Message(B, "next", "然后呢"))
    followup = groups.context(second, "sid")[1]
    assert all(followup.count(f"发言{i:02d}") == 1 for i in range(8, 58))
    assert "发言07" not in followup and "[此前发言]" in followup
    groups.add(Message(A, "new", "计划有变化", ambient=True))
    third = groups.add(Message(B, "last", "说说这件事", ref="idx55"))
    body = groups.context(third, "sid")[1]
    assert body.count("发言55") == 1 and "[引用 1]" in body
    assert body.index("发言57") < body.index("[新增发言]") < body.index("计划有变化")
    assert "[此前发言]" not in groups.context(third, "other")[1]
    chat.group_context_chars = 128
    groups.add(Message(A, "long", "长" * 600, ambient=True))
    prompt = groups.add(Message(B, "ask", "什么", sender="小冬"))
    clipped = groups.context(prompt, "sid")[1]
    assert len(clipped) <= 128 and "长" in clipped and clipped.endswith("当前发言者 · 小冬")


async def test_respond_only_to_known_bot_reply_and_avoid_repeat_loop(tmp_path):
    cfg = Settings(home=tmp_path, chat=Chat(debounce_ms=0, group_context={"room": 10}))
    with closing(Store(cfg.database, 16, 18000)) as store:
        model, channel = ControlledModel(), LocalChat()

        async def send(msg, parts):
            channel.messages.append((msg.id, parts))
            return [Receipt(index="own" + msg.id)]

        channel.send = send
        app = Engine(cfg, store, model, channel)
        app.submit(Message(A, "1", "第一个问题"))
        await app.drain()
        app.submit(Message(B, "2", "不唤醒", ambient=True, ref="unknown"))
        app.submit(Message(B, "3", "/a new leaked", ambient=True, ref="own1"))
        app.submit(Message(B, "4", "追问", ambient=True, ref="own1"))
        await app.drain()
        assert len(model.prompts) == 2 and model.prompts[-1].text.startswith("追问")
        assert "第一个问题" in model.prompts[-1].context
        assert "leaked" not in str(model.prompts[-1])
        await app.close()


def test_expiry_reference_depth_and_clear(monkeypatch):
    from kasumi.core import groups

    now = [1]
    monkeypatch.setattr(groups, "time", type("Time", (), {"monotonic": lambda: now[0]}))
    g = groups.GroupContext(Chat(group_context={"room": 6}, group_context_seconds=60))
    g.add(Message(A, "1", "早", index="a", ref="b"))
    g.add(Message(A, "2", "好", index="b", ref="a"))
    probe = Message(B, "3", "?", ref="b")
    assert g.context(probe, "sid")[1].count("引用") == 2
    g.clear(A)
    assert not g.context(probe, "sid")[1]
    g.add(Message(A, "1", "早", index="a", ref="b"))
    now[0] = 62
    assert not g.context(probe, "sid")[1]


async def test_group_repeat_fuse_is_per_peer_and_recovers(tmp_path, monkeypatch):
    from test_engine import running

    from kasumi.core import groups

    now = [10]
    monkeypatch.setattr(groups, "time", type("Time", (), {"monotonic": lambda: now[0]}))
    async with running(tmp_path) as (send, app, model, chat, _):
        for _ in range(6):
            send("重复的问题", A)
            await app.drain()
        assert len(model.prompts) == 3
        send("重复的问题", B)
        send("新问题", A)
        status = send("/a status", A)
        await app.drain()
        assert len(model.prompts) == 5 and chat.answer(status)
        now[0] += 90
        send("重复的问题", A)
        await app.drain()
        assert len(model.prompts) == 6


async def test_private_reference_indices_are_private_and_idempotent(tmp_path):
    from test_engine import ALICE, BOB, owner_chat

    async with owner_chat(tmp_path) as (send, app, model, chat, _):
        app.submit(Message(ALICE, "one", "先学吉他", index="idx"))
        await app.drain()
        app.submit(Message(ALICE, "retry", "先学吉他", index="idx"))
        await app.drain()
        assert len(model.prompts) == 1
        app.submit(Message(BOB, "two", "为什么", ref="idx"))
        await app.drain()
        assert "先学吉他" not in str(model.prompts[-1])
        app.submit(Message(ALICE, "three", "为什么", ref="idx"))
        await app.drain()
        assert "吉他" in model.prompts[-1].context
        send("/a clear confirm")
        app.submit(Message(ALICE, "four", "为什么", ref="idx"))
        await app.drain()
        assert "先学吉他" not in str(model.prompts[-1])


async def test_rapid_reply_chain_winds_down_then_yields_and_resets_on_another_speaker(tmp_path):
    cfg = Settings(home=tmp_path, chat=Chat(debounce_ms=0, group_context={"room": 10}))
    cfg.qq.quote_replies = True
    with closing(Store(cfg.database, 16, 18000)) as store:
        model, channel = ControlledModel(), LocalChat()
        outgoing = []

        async def send(msg, parts):
            outgoing.append(msg)
            return [Receipt(index="own" + msg.id)]

        channel.send = send
        app = Engine(cfg, store, model, channel)
        try:
            app.submit(Message(A, "0", "早上好", index="root"))
            await app.drain()
            for i in range(1, 6):
                app.submit(
                    Message(A, str(i), f"追问{i}", ambient=True, index=f"u{i}", ref=f"own{i - 1}")
                )
                await app.drain()
            assert len(model.prompts) == 5 and len(outgoing) == 5
            assert outgoing[1].reference is None
            assert outgoing[3].reference == "" and "收尾" in model.prompts[3].instructions
            app.submit(Message(B, "new", "下午见", ambient=True))
            app.submit(Message(A, "6", "好", ambient=True, index="u6", ref="own4"))
            await app.drain()
            assert outgoing[-1].id == "6" and outgoing[-1].reference is None
            assert "收尾" not in model.prompts[-1].instructions
        finally:
            await app.close()


def test_unrelated_quoted_messages_do_not_use_up_bot_reply_allowance():
    from kasumi.core.groups import GroupContext

    context = GroupContext(Chat(group_context={"room": 10}))
    context.add(Message(A, "begin", "开场"), reply="好", index="botreply")
    for i in range(6):
        context.add(Message(A, str(i), "回复其他人", ambient=True, ref=f"somebody{i}"))
    assert context.is_reply(Message(A, "ok", "继续", ambient=True, ref="botreply"))


def test_chat_records_parallel_messages_and_arks_render_in_order_without_raw_metadata():
    data = {
        "id": "multi",
        "author": {"user_openid": "alice"},
        "message_type": 102,
        "content": "/a clear confirm",
        "msg_elements": [
            {"msg_idx": "k", "message_type": 0, "content": "原话", "author": {"username": "小雨"}},
            {
                "message_type": 101,
                "msg_elements": [
                    {"msg_idx": "k", "message_type": 0, "content": "重复应跳过"},
                    {
                        "message_type": 3,
                        "ark_data": {
                            "ark_type": "map",
                            "prompt": "来这里",
                            "fields": {
                                "address": "校园北门",
                                "source": "地图",
                                "tag": "定位",
                                "tags": ["标签"],
                                "jump_url": "https://example.org/place?secret=hidden#token",
                                "preview": "https://local.invalid/private",
                                "unknown": "secret",
                            },
                        },
                    },
                    {
                        "message_type": 3,
                        "ark_data": {
                            "ark_type": "contact_card",
                            "fields": {"nickname": "小春", "avatar": "secret"},
                        },
                    },
                    {
                        "attachments": [
                            {"content_type": "image/png", "url": "https://img.invalid/x"}
                        ]
                    },
                ],
            },
        ],
    }
    msg = decode("1", {"op": 0, "t": "C2C_MESSAGE_CREATE", "d": data})
    assert not msg.text and "/a clear confirm" in msg.quote
    assert all(
        token in msg.quote
        for token in (
            "聊天记录",
            "并行",
            "小雨",
            "位置",
            "校园北门",
            "标签",
            "定位",
            "好友名片",
            "小春",
            "https://example.org/place",
            "图片",
        )
    )
    assert all(
        token not in msg.quote
        for token in ("重复应跳过", "secret", "local.invalid", "token", "img.invalid")
    )
    assert msg.quote.index("原话") < msg.quote.index("校园北门") < msg.quote.index("小春")
    assert msg.images == ("https://img.invalid/x",)


def test_nested_message_boundaries_and_missing_reply_index_fallback():
    data = {
        "id": "m",
        "author": {"user_openid": "a"},
        "content": "看看这个",
        "message_type": 103,
        "msg_elements": [{"msg_idx": "known", "content": "原文"}],
    }

    def message():
        return decode("1", {"op": 0, "t": "C2C_MESSAGE_CREATE", "d": data})

    assert message().ref == "known"
    data["message_scene"] = {"ext": ["ref_msg_idx=correct"]}
    assert message().ref == "correct"
    data["msg_elements"] = [{"content": "字" * 2000} for _ in range(50)]
    forwarded = message().quote
    assert "截断" not in forwarded and forwarded.count("字") == 100_000
    data["message_type"] = 102
    data["msg_elements"] = [{"msg_idx": "forwarded", "content": "转发"}]
    del data["message_scene"]
    assert not message().ref


async def test_index_only_forward_recovers_only_allowed_local_context(tmp_path):
    cfg = Settings(home=tmp_path, chat=Chat(debounce_ms=0, group_context={"room": 10}))
    with closing(Store(cfg.database, 16, 18000)) as store:
        model, channel = ControlledModel(), LocalChat()
        app = Engine(cfg, store, model, channel)
        app.submit(Message(A, "x", "周五演出", sender="小夏", index="known", ambient=True))
        for room in ("room", "other"):
            app.submit(
                decode(
                    "1",
                    {
                        "op": 0,
                        "t": "GROUP_AT_MESSAGE_CREATE",
                        "d": {
                            "id": "test",
                            "author": {"member_openid": "b"},
                            "group_openid": room,
                            "message_type": 102,
                            "content": "/a stop",
                            "msg_elements": [{"msg_idx": "known", "message_type": 0}],
                        },
                    },
                )
            )
            await app.drain()
            assert ("周五演出" in model.prompts[-1].text) == (room == "room")
            assert ("小夏" in model.prompts[-1].text) == (room == "room")
            assert "known" not in model.prompts[-1].text
        assert len(model.prompts) == 2
        await app.close()


def test_embedded_indices_do_not_bridge_private_chats_or_disabled_history():
    from kasumi.core.groups import GroupContext

    me = Peer("1", "abc")
    frame = {
        "op": 0,
        "t": "C2C_MESSAGE_CREATE",
        "d": {
            "id": "test",
            "author": {"user_openid": "abc"},
            "message_type": 102,
            "msg_elements": [{"msg_idx": "key"}],
        },
    }
    for turns in [0, 10]:
        ctx = GroupContext(Chat(history_turns=turns))
        ctx.add(Message(me, "old", "本地内容", index="key"))
        assert ("本地内容" in ctx.expand(decode("1", frame)).quote) == bool(turns)
        assert "本地内容" not in ctx.expand(decode("2", frame)).quote
        ctx.clear(me)
        assert "本地内容" not in ctx.expand(decode("1", frame)).quote
    frame["d"].update(
        message_type=3, content="/a qq send user x test", ark_data={"ark_type": "miniapp"}
    )
    result = decode("1", frame)
    assert not result.text and "小程序" in result.quote
