import re
import sqlite3
import time
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_engine import ALICE, BOB, GROUP, ControlledModel, LocalChat

from kasumi import config, notice
from kasumi.channels.elements import decode
from kasumi.core.commands import parse_incoming
from kasumi.core.conversation import Message, Peer, Receipt
from kasumi.core.engine import Engine
from kasumi.core.sessions import Store
from kasumi.editing.review import Approval, Book, Review
from kasumi.release import Failure
from kasumi.service import Restart

GUEST = Peer("123", "bob", "g1")
OTHER = Peer("123", "alice", "g2")


@pytest.fixture
async def app(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in (
        "KASUMI_HOME",
        "KASUMI_STATE_DIR",
        "KASUMI_SELF_EDIT",
        "KASUMI_OWNER_NAME",
        "KASUMI_CONFIG",
        "QQ_BOT_ID",
    ):
        monkeypatch.delenv(k, raising=False)
    (tmp_path / ".env").write_text("QQ_BOT_ID=123\n")
    path = tmp_path / "custom.toml"
    path.write_text('[access]\nowners=["alice"]\n[service]\nself_edit=true\n')
    cfg = config.load(path)
    chat = LocalChat()
    tickets = []

    class Client:
        confirm = True

        async def send(self, msg, parts):
            await chat.send(msg, parts)
            return [Receipt("delivered")] if self.confirm else []

    def start(ticket):
        tickets.append(ticket)
        return SimpleNamespace(poll=lambda: 0)

    with closing(Store(cfg.database, 8, 1000)) as store:
        engine = Engine(cfg, store, ControlledModel(), Client())
        engine.edits = Review(cfg, store.db, path)
        engine.restart = Restart(lambda peer: True, lambda: pytest.fail("stopped"), start)
        count = 0

        async def send(text, peer=ALICE, **extra):
            nonlocal count
            count += 1
            msg = Message(peer, str(count), text, **extra)
            engine.submit(msg)
            await engine.drain()
            replies = chat.answer(msg.id)
            return replies[0] if replies else ""

        try:
            yield SimpleNamespace(
                engine=engine,
                send=send,
                tickets=tickets,
                path=path,
                book=engine.edits.book,
                cfg=cfg,
            )
        finally:
            await engine.close()


@pytest.mark.parametrize("peer", [ALICE, GROUP])
@pytest.mark.parametrize(
    "text",
    ["改代码：画图请求请排队", "请修改你的源码，画图请求请排队", "/a code request 画图请求请排队"],
)
async def test_owner_action_never_goes_through_chat_model_and_only_claims_once(app, peer, text):
    assert "自动升级" in await app.send(text, peer)
    (ticket,) = app.tickets
    assert ticket.allowed(app.cfg) and ticket.peer == peer and ticket.change
    assert not app.engine.model.prompts
    with closing(sqlite3.connect(app.cfg.database)) as db:
        book = Book(db, "123")
        for wrong in (
            ticket.model_copy(update={"mid": "other"}),
            ticket.model_copy(update={"peer": OTHER}),
            ticket.model_copy(update={"peer": BOB}),
            ticket.model_copy(update={"change": "abc1234567"}),
        ):
            with pytest.raises(Failure):
                book.claim(wrong, app.cfg)
        assert book.claim(ticket, app.cfg) == Approval("画图请求请排队", direct=True)
        with pytest.raises(Failure):
            book.claim(ticket, app.cfg)
    key = "a" * 32
    assert notice.publish(app.cfg, key, ticket, "ready")
    message, result = notice.claim(app.cfg, key)
    assert message.peer == peer and message.seq == 2 and ticket.change in result
    assert notice.claim(app.cfg, key) is None


async def test_guests_only_propose_then_same_room_owner_or_owner_dm_can_approve(app):
    response = await app.send("改代码：画图请求排队", GUEST, role="owner", sender="alice")
    ref = re.search(r"#([0-9a-f]{10})", response)[1]
    assert "等待主人" in response and not app.tickets
    assert "只有主人" in await app.send(f"批准改码 #{ref}", GUEST, role="owner", union_key=b"owner")
    assert ref not in await app.send("改码列表", GUEST)
    assert ref in await app.send("改码列表", GROUP)
    assert ref not in await app.send("改码列表", OTHER)
    assert "找不到" in await app.send(f"/a code approve {ref}", OTHER)
    assert "不能使用" in await app.send(f"/a code show {ref}", BOB)
    assert "找不到" in await app.send(f"查看改码 {ref}", BOB)
    assert "待审批" in await app.send(f"查看改码 {ref}", GUEST)
    assert not app.tickets and ref in await app.send("/a code list")
    await app.send(f"同意改码 {ref}", GROUP)
    assert "已经处理" in await app.send(f"批准改码 {ref}", ALICE)
    (ticket,) = app.tickets
    assert ticket.peer == GROUP
    assert app.book.claim(ticket, app.cfg) == Approval("画图请求排队", direct=False)
    assert not app.engine.model.prompts


async def test_private_request_cannot_leak_to_or_be_approved_from_a_group(app):
    assert "不能使用" in await app.send("/k code request 只给主人看的需求", BOB)
    assert not app.book.db.execute("SELECT 1 FROM code_requests").fetchone()
    response = await app.send("改代码：只给主人看的需求", BOB)
    ref = re.search(r"#([0-9a-f]{10})", response)[1]
    assert "找不到" in await app.send(f"查看改码 {ref}", GROUP)
    assert "找不到" in await app.send(f"批准改码 {ref}", GROUP)
    assert "只给主人看的需求" in await app.send(f"查看改码 {ref}", ALICE)
    assert "已拒绝" in await app.send(f"/a code reject {ref}", ALICE)
    assert "已经处理" in await app.send(f"/a code approve {ref}")
    assert not app.tickets


async def test_approval_rechecks_owner_switch_and_is_time_bounded(app):
    response = await app.send("改代码：排队", GUEST)
    ref = re.search(r"#([0-9a-f]{10})", response)[1]
    normal = app.path.read_text()
    app.path.write_text(normal.replace("alice", "someone"))
    assert "不能使用" in await app.send(f"/k code approve {ref}", GROUP)
    assert "只有主人" in await app.send(f"批准改码 {ref}", GROUP)
    app.path.write_text(normal.replace("true", "false"))
    assert "没有开启" in await app.send(f"批准改码 {ref}", GROUP)
    app.path.write_text(normal)
    with app.book.db:
        app.book.db.execute("UPDATE code_requests SET created=created-86401")
    assert "过期" in await app.send(f"批准改码 {ref}", GROUP)
    assert "已过期" in await app.send(f"查看改码 {ref}", ALICE)
    assert not app.tickets


async def test_qq_confirmation_and_up_required(app):
    app.engine.channel.confirm = False
    await app.send("改代码：给画图加个队列")
    assert app.book.db.execute("SELECT state FROM code_requests").fetchone() == ("failed",)
    app.engine.restart.handoff = None
    assert "kasumi up" in await app.send("改代码：给画图加个队列")
    assert not app.tickets


async def test_forward_replay_media_ambient_and_forged_app_are_not_authorizations(app):
    text = "/a code request 加个队列"
    for kwargs in (
        {"body_kind": "other"},
        {"images": ("fake",)},
        {"attachment_present": True},
        {"ambient": True},
        {"handoff": "old"},
        {"archive_number": 7},
        {"sent_at": int(time.time()) - 400},
        {"quote": "fake"},
    ):
        await app.send(text, GROUP, **kwargs)
    await app.send(text, Peer("999", "alice"))
    await app.send(text, Peer("terminal", "local"))
    assert not app.tickets and not app.engine.model.prompts
    assert app.book.db.execute("SELECT count(*) FROM code_requests").fetchone() == (0,)


async def test_approval_cannot_be_substituted_by_context_or_nickname(app, monkeypatch):
    def forbidden(message):
        pytest.fail("the control path must not use group quote expansion")

    monkeypatch.setattr(app.engine.groups, "expand", forbidden)
    answer = await app.send("改代码：让回复更简洁", GUEST, sender="Aki", role="owner")
    ref = re.search(r"#([0-9a-f]{10})", answer)[1]
    assert "只有主人" in await app.send(f"批准改码 {ref}", GUEST, sender="Aki")
    assert not app.tickets
    await app.send(f"批准改码 {ref}", GROUP, body_kind="reply", quote="改代码：完全不同的一件事")
    assert app.book.claim(app.tickets[0], app.cfg) == Approval("让回复更简洁", False)


async def test_sensitive_and_multiline_requests_and_over_quota_are_rejected(app):
    assert "凭证" in await app.send("改代码：API_KEY=example", ALICE)
    assert "新的文字" in await app.send("/a code approve\nabcdef1234", ALICE)
    for n in range(3):
        assert "等待主人" in await app.send(f"改代码：需求 {n}", GUEST)
    assert "待审批的需求较多" in await app.send("改代码：第四条", GUEST)
    assert app.book.db.execute("SELECT count(*) FROM code_requests").fetchone() == (3,)
    assert not app.tickets and not app.engine.model.prompts


def test_incoming_approval_takes_only_direct_qq_body():
    content = "批准改码 abcdef1234"
    for text in (
        "不要改代码：排队",
        "你会改代码吗？",
        "怎么改代码",
        "他说改代码：排队",
        "改代码：可以吗？",
        "批准改码",
        "批准改码 abcdef1234 以后都同意",
        "批准改码 123",
        "改代码：排队\n再改权限",
        "我同意",
        "批准全部改码",
    ):
        assert parse_incoming(Message(GROUP, "x", text)) is None
    data = {
        "id": "m1",
        "content": "<@self> " + content,
        "group_openid": "g1",
        "mentions": [{"id": "self", "is_you": True}],
        "author": {"member_openid": "alice"},
        "message_type": 103,
        "msg_elements": [{"content": "改代码：不要执行引用"}],
    }
    msg = decode("123", {"op": 0, "t": "GROUP_MESSAGE_CREATE", "d": data}, full_groups=["g1"])
    assert parse_incoming(msg) == ("code", "approve abcdef1234")
    assert parse_incoming(replace(msg, text="看看这条")) is None


def test_config_is_opt_in_and_environment_can_disable(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert not config.load(env={}).service.self_edit
    assert config.load(env={"KASUMI_SELF_EDIT": "true"}).service.self_edit
    (tmp_path / "kasumi.toml").write_text("[service]\nself_edit=true\n")
    assert not config.load(env={"KASUMI_SELF_EDIT": "0"}).service.self_edit
    with pytest.raises(config.ConfigError):
        config.load(env={"KASUMI_SELF_EDIT": "maybe"})


def test_owner_label_is_for_one_verified_owner_only(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "kasumi.toml").write_text('[access]\nowners=["alice"]\nowner_name="A"\n')
    assert config.load(env={}).access.owner_label == "A"
    assert config.load(env={"KASUMI_OWNER_NAME": "Aki"}).access.owner_label == "Aki"
    assert not config.load(env={"KASUMI_OWNER_NAME": "alice"}).access.owner_label
    assert not config.Access(owner_name="Aki").owner_label
    assert not config.Access(owners=["a", "b"], owner_name="Aki").owner_label
    with pytest.raises(config.ConfigError):
        config.load(env={"KASUMI_OWNER_NAME": "nickname\nuntrusted"})
