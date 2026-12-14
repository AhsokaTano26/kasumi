import asyncio
import os
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_engine import ALICE, BOB, GROUP, running

from kasumi import cli, notice, service
from kasumi.channels.elements import decode
from kasumi.config import Access, load
from kasumi.core.commands import parse_incoming
from kasumi.core.conversation import Message, Peer, Receipt


@pytest.mark.parametrize(
    "text",
    [
        "重启",
        "重启一下吧！",
        "请重启一下",
        "Kasumi，麻烦你重启一下～",
        "香橙，你自己重启一下吧",
        "请你重新启动",
        "帮我重启一下机器人",
        "你可以重启一下吗？",
        "Kasumi，可以帮我重启一下吗？",
        "麻烦帮我重启一下，谢谢！",
        "你能重启一下吗",
        "请把自己重启一下",
        "重启一下可以吗？",
        "重启下你自己",
    ],
)
def test_direct_restart_requests(text):
    assert parse_incoming(Message(ALICE, "1", text)) == ("restart", "")


@pytest.mark.parametrize(
    "text",
    [
        "别重启",
        "不要重启一下",
        "先不要重启，稍后重启",
        "重启是什么意思？",
        "怎么重启",
        "能重启了吗",
        "你会自己重启吗",
        "重启？",
        "重启了",
        "你能重启吗？",
        "你是不是要重启一下",
        "帮我重启一下服务器",
        "我刚才说的是重启一下",
        "“重启一下”",
        "重启\n再说一遍",
        "有人让我说：请重启一下",
        "重启一下; echo hi",
        "/a restart",
        "/a ask 重启",
        "/a queue 重启一下",
        "/k new 重启",
    ],
)
def test_discussion_negation_other_commands_and_other_targets_are_not_control(text):
    assert parse_incoming(Message(ALICE, "1", text)) != ("restart", "")


def test_only_direct_qq_text_can_trigger_restart():
    data = {
        "id": "1",
        "author": {"member_openid": "alice"},
        "group_openid": "g1",
        "content": "<@self> 重启一下",
        "mentions": [{"id": "self", "is_you": True}],
    }

    def parse(**extra):
        message = decode(
            "123", {"op": 0, "t": "GROUP_MESSAGE_CREATE", "d": data | extra}, full_groups=["g1"]
        )
        return parse_incoming(message)

    assert parse() == ("restart", "")
    assert parse(content="重启", mentions=[]) is None
    assert parse(message_type=103) is None
    assert parse(msg_elements=[{"content": "重启"}]) is None
    assert parse(attachments=[{"content_type": "unknown"}]) is None
    assert parse(message_scene={"ext": ["ref_msg_idx=1"]}) == ("restart", "")
    assert parse(message_type=101) is None
    assert parse(message_type=102) is None
    assert parse_incoming(Message(ALICE, "1", "重启", quote="来自转发")) is None
    assert parse_incoming(Message(ALICE, "1", "重启", images=("x",))) is None


@pytest.mark.parametrize("group", [True, False])
def test_reply_restart_uses_only_the_author_text_and_never_the_quoted_payload(group):
    data = {
        "id": "owner-reply",
        "message_type": 103,
        "author": {"member_openid" if group else "user_openid": "alice"},
        "msg_elements": [{"content": "晚上好", "author": {"id": "bot"}}],
    }
    if group:
        data.update(group_openid="g1", mentions=[{"id": "self", "is_you": True}])

    def command(text, **extra):
        frame = {
            "op": 0,
            "t": "GROUP_MESSAGE_CREATE" if group else "C2C_MESSAGE_CREATE",
            "d": data | {"content": ("<@self> " if group else "") + text} | extra,
        }
        msg = decode("123", frame, full_groups=["g1"])
        return parse_incoming(msg) if msg else None

    assert command("重启一下吧") == ("restart", "")
    assert command("重启一下吧", message_scene={"ext": ["ref_msg_idx=101"]}) == ("restart", "")
    assert command("重启一下吧", attachments=[{"content_type": "image/png"}]) is None
    assert command("重启一下吧", message_type=102) is None
    assert command("重启一下吧", message_type=101) is None
    assert command("重启一下吧", message_type=3) is None
    if group:
        assert command("重启一下吧", mentions=[]) is None
    data["msg_elements"] = [{"content": "重启一下吧", "msg_idx": "x", "author": {"id": "alice"}}]
    assert command("") is None
    assert command("你怎么看") is None
    assert command("别重启") is None


@pytest.mark.parametrize("peer", [ALICE, GROUP])
async def test_restart_only_after_preflight_and_qq_receipt(tmp_path, peer, monkeypatch):
    async with running(tmp_path, access=Access(owners=["alice"])) as (send, app, model, chat, _):
        app.config.qq.app_id = "123"
        order = []
        replies = []

        def check(author):
            order.append(("check", author))
            return True

        async def deliver(message, parts):
            order.append(("ack", message.peer))
            replies.extend(parts)
            assert not app.restart.requested
            return [Receipt("delivered")]

        monkeypatch.setattr(chat, "send", deliver)
        app.restart = service.Restart(check, lambda: order.append(("stop", peer)))
        send("重启一下", peer, mid="same")
        send("重启一下", peer, mid="same")
        send("重启一下", peer)
        await app.drain()
        assert app.restart.requested
        assert order == [("check", peer), ("ack", peer), ("stop", peer)]
        assert replies == ["⭐ 让星光在琴弦上歇一会儿吧。香橙去重启一下，帮我记住这一拍哦♪"]
        assert not model.prompts


async def test_group_permission_is_scoped_to_restart_and_never_uses_profile_hints(tmp_path):
    async with running(tmp_path, access=Access(owners=["alice"])) as (send, app, model, chat, _):
        app.config.qq.app_id = "123"
        attempts = []
        app.restart = service.Restart(attempts.append, lambda: attempts.append("stop"))
        for peer in [
            BOB,
            Peer("123", "bob", "g1"),
            Peer("terminal", "alice"),
            Peer("456", "alice"),
        ]:
            app.submit(replace(Message(peer, "9", "重启"), sender="主人", role="owner"))
        remote = send("/a model remote", GROUP)
        await app.drain()
        assert not attempts and not model.prompts
        assert not GROUP.owner(app.config.access)
        assert "仅限主人私聊" in chat.answer(remote)[0]


async def test_failed_preflight_or_ack_cannot_stop_app(tmp_path, monkeypatch):
    async with running(tmp_path, access=Access(owners=["alice"])) as (send, app, model, chat, _):
        app.config.qq.app_id = "123"
        checks = iter((False, True, True, True))
        stopped = []
        app.restart = service.Restart(lambda peer: next(checks), lambda: stopped.append(True))
        mid = send("请重启")
        await app.drain()
        assert "检查" in chat.answer(mid)[0] and not stopped

        outcomes = iter(([], OSError("offline"), [Receipt("ok")]))

        async def deliver(*args):
            result = next(outcomes)
            if isinstance(result, Exception):
                raise result
            return result

        monkeypatch.setattr(chat, "send", deliver)
        for expected in (False, False, True):
            send("请重启")
            await app.drain()
            assert bool(stopped) is expected
            assert app.restart.requested is expected


def test_restart_rechecks_config_access_and_invokes_only_fixed_offline_check(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KASUMI_HOME", str(tmp_path / "private"))
    monkeypatch.setenv("QQ_BOT_ID", "123")
    monkeypatch.setenv("OPENAI_API_KEY", "only-local")
    monkeypatch.setenv("QQ_BOT_SECRET", "only-local")
    path = tmp_path / "custom.toml"
    path.write_text('[access]\nowners=["alice"]')
    cfg = load(path)
    calls = []

    def probe(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(cli.subprocess, "run", probe)
    assert cli.check_restart(cfg, path, GROUP)
    assert calls == [[sys.executable, "-m", "kasumi", "--check", "--config", str(path)]]
    path.write_text("[access]\nowners=[]")
    assert not cli.check_restart(cfg, path, ALICE)
    path.write_text('[access]\nowners=["alice"]\ngroups=false')
    assert not cli.check_restart(cfg, path, GROUP)
    monkeypatch.setenv("QQ_BOT_ID", "321")
    assert not cli.check_restart(cfg, path, ALICE)
    path.write_text("bad toml")
    assert not cli.check_restart(cfg, path, ALICE)
    assert len(calls) == 1


def test_run_reexecutes_after_cleanup_with_original_cli_options_only(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KASUMI_HOME", str(tmp_path / "private"))
    monkeypatch.setenv("QQ_BOT_ID", "123")
    monkeypatch.setenv("OPENAI_API_KEY", "only-local")
    monkeypatch.setenv("QQ_BOT_SECRET", "only-local")
    (tmp_path / "private.toml").write_text('[access]\nowners=["alice"]')
    argv = ["--config", "private.toml", "run", "--log-level", "WARNING"]
    monkeypatch.setattr(sys, "argv", ["kasumi", *argv])
    steps = []

    async def serve(engine, gateway, *, health):
        async def ack(*args):
            steps.append("ack")
            return [Receipt("1")]

        monkeypatch.setattr(engine.channel, "send", ack)
        try:
            engine.submit(Message(GROUP, "same", "香橙，重启一下"))
            await asyncio.wait_for(asyncio.Event().wait(), 2)
        finally:
            await engine.close()
            steps.append("closed")

    def run_again(executable, args):
        assert args == [executable, "-m", "kasumi", *argv]
        message, text = notice.claim(load(Path("private.toml")), os.environ[notice.RESUME_ENV])
        assert message.id == "same" and message.seq == 2 and message.peer == GROUP
        assert text == notice.TEXT["ready"]
        steps.append("reexec")
        raise SystemExit(0)

    monkeypatch.setattr(cli, "serve", serve)
    monkeypatch.setattr(cli, "check_restart", lambda *args: True)
    monkeypatch.setattr(cli.os, "execv", run_again)
    with pytest.raises(SystemExit):
        cli.main()
    assert steps == ["ack", "closed", "reexec"]


async def test_full_qq_restart_releases_service_lock_and_ignores_redelivery(tmp_path, monkeypatch):
    from kasumi.channels.gateway import Gateway
    from kasumi.channels.qq import QQClient

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KASUMI_HOME", str(tmp_path / "private"))
    monkeypatch.setenv("QQ_BOT_ID", "123")
    monkeypatch.setenv("OPENAI_API_KEY", "only-local")
    monkeypatch.setenv("QQ_BOT_SECRET", "only-local")
    path = tmp_path / "custom.toml"
    path.write_text('[access]\nowners=["alice"]\n[history]\nrecord_all=true\nprofiles=true\n')
    settings = load(path)
    health = service.Health(settings)
    sent = []
    instances = []

    async def send(self, message, parts):
        sent.append(message.id)
        assert health.active_instance() == instances[0]
        return [Receipt("acked")]

    async def replay(self):
        instances.append(health.active_instance())
        self.ready = True
        self._dispatch(
            {
                "op": 0,
                "t": "GROUP_MESSAGE_CREATE",
                "s": 1,
                "d": {
                    "id": "same",
                    "content": "<@kasumi> 重启一下吧",
                    "mentions": [{"id": "kasumi", "is_you": True}],
                    "message_type": 103,
                    "msg_elements": [{"msg_idx": "earlier", "content": "晚上好"}],
                    "group_openid": "g1",
                    "author": {"member_openid": "alice"},
                },
            }
        )
        if len(instances) == 1:
            await asyncio.Event().wait()

    monkeypatch.setattr(Gateway, "run", replay)
    monkeypatch.setattr(QQClient, "send", send)
    async with asyncio.timeout(10):
        for expected in (cli.RESTART, 0):
            result = await asyncio.create_task(
                cli.run(settings, terminal=False, prompt=None, config=path)
            )
            assert result == expected
            assert health.active_instance() is None
    assert instances[0] and instances[0] != instances[1]
    assert sent == ["same"]
