from contextlib import closing

from test_engine import ControlledModel, LocalChat

from kasumi.channels.qq import decode
from kasumi.config import Chat, Settings
from kasumi.core.conversation import Message, Peer
from kasumi.core.engine import Engine
from kasumi.core.sessions import Store

A = Peer("1", "a", "room")
B = Peer("1", "b", "room")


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
    msg = decode("1", frame, full_groups=["room"])
    assert not msg.ambient and msg.text == "/a status"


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


async def test_group_context_is_incremental_peer_scoped_has_no_passive_inference(tmp_path):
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
        await send(B, "d", "好的")
        assert "下午排练" not in model.prompts[-1].context
        await send(A, "e", "大家说什么")
        assert "什么时候" in model.prompts[-1].context
        for peer in [Peer("1", "a"), Peer("1", "a", "other"), Peer("2", "a", "room")]:
            await send(peer, "f", "什么时候", ref="X")
            assert "下午排练" not in str(model.prompts[-1])
        await app.close()


async def test_respond_only_to_known_bot_reply_and_avoid_repeat_loop(tmp_path):
    cfg = Settings(home=tmp_path, chat=Chat(debounce_ms=0, group_context={"room": 10}))
    with closing(Store(cfg.database, 16, 18000)) as store:
        model, channel = ControlledModel(), LocalChat()

        async def send(msg, parts):
            channel.messages.append((msg.id, parts))
            return ["own" + msg.id]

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
    from test_engine import ALICE, BOB, running

    async with running(tmp_path) as (send, app, model, chat, _):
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
