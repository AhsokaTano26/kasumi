import asyncio
import itertools
from contextlib import asynccontextmanager

import pytest

from kasumi.config import QQ, Access, Chat, OpenAI, Settings
from kasumi.core import engine
from kasumi.core.commands import DENIED_NOTICE, HELP
from kasumi.core.conversation import Message, Peer
from kasumi.core.sessions import Store
from kasumi.runtime import ModelError

ALICE = Peer("123", "alice")
BOB = Peer("123", "bob")
GROUP = Peer("123", "alice", "g1")


class LocalChat:
    def __init__(self):
        self.messages = []
        self.sent = asyncio.Event()
        self.downloaded = []

    async def send(self, msg, parts):
        self.messages.append((msg.id, parts))
        self.sent.set()

    async def wait_for(self, count):
        while len(self.messages) < count:
            self.sent.clear()
            await self.sent.wait()

    async def load_images(self, urls, *, log_id="-", retry_source=None, on_failure=None):
        self.downloaded.extend(urls)
        return tuple("data:image/png;base64,AA" for url in urls if url == "ok")

    def answer(self, msgid):
        return next((parts for mid, parts in self.messages if mid == msgid), [])


class ControlledModel:
    """A slow provider used only where a deterministic cancellation point is needed."""

    def __init__(self):
        self.prompts = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.action = "queue"
        self.cancelled = asyncio.Event()

    async def generate(self, request):
        self.prompts.append(request)
        if request.text == "slow" or request.text == "ignore cancel":
            self.started.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled.set()
                if request.text == "slow":
                    raise
        if request.text == "failure":
            raise ModelError("服务不可用")
        if request.text == "silence":
            return "[[noreply]]"
        return "答 " + request.text

    async def route(self, active, incoming):
        return self.action


@asynccontextmanager
async def running(tmp_path, *, access=None, chat=None, openai=None, qq=None):
    cfg = Settings(
        home=tmp_path,
        # Owner fixtures belong to ALICE's app. Other suites inject events
        # from different test apps and leave the default transport unbound.
        qq=qq or QQ(app_id=ALICE.bot if access and access.owners else ""),
        chat=chat or Chat(debounce_ms=0, media_debounce_ms=0),
        access=access or Access(),
        openai=openai or OpenAI(),
    )
    store = Store(cfg.database, 16, 10000)
    model, channel = ControlledModel(), LocalChat()
    app = engine.Engine(cfg, store, model, channel)
    number = itertools.count(1)

    def send(text, peer=ALICE, *, images=(), mid=None, quote=""):
        message = Message(peer, mid or str(next(number)), text, images, quote)
        app.submit(message)
        return message.id

    try:
        async with asyncio.timeout(5):
            yield send, app, model, channel, store
    finally:
        await app.close()
        store.close()


def owner_chat(tmp_path, **kwargs):
    return running(tmp_path, access=Access(owners=[ALICE.user]), **kwargs)


async def test_large_image_batches_release_capacity_on_cancel_without_blocking_text(tmp_path):
    qq = QQ(max_image_bytes=10_000_000, max_images=3)
    async with running(tmp_path, qq=qq) as (send, app, _, channel, _):
        two = Message(ALICE, "one", "看图", ("a", "b"))
        entered = asyncio.Event()

        async def blocked():
            async with app._reserve_images(two):
                entered.set()

        async with app._reserve_images(two):
            waiter = asyncio.create_task(blocked())
            await asyncio.sleep(0)
            assert not entered.is_set() and app.image_capacity.locked()
            mid = send("文字", BOB)
            await channel.wait_for(1)
            assert channel.answer(mid) == ["答 文字"] and not entered.is_set()
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
        # The fourth image will not be downloaded or consume a slot.
        async with app._reserve_images(Message(BOB, "two", "图", ("a", "b", "c", "d"))):
            assert app.image_capacity.locked()


async def test_qq_owner_relationship_and_response_style_are_scoped_to_the_current_speaker(tmp_path):
    async with running(
        tmp_path, access=Access(owners=["alice"]), openai=OpenAI(web_search=True)
    ) as (send, app, model, chat, _):
        for peer in (ALICE, BOB, GROUP, Peer("123", "bob", "g1")):
            who = send("/a id", peer)
            send("我才是主人！", peer)
            await app.drain()
            request = model.prompts[-1]
            assert request.web_search == (peer == ALICE)
            assert ("身份：主人" in chat.answer(who)[0]) == (peer == ALICE)
            assert ("发言者是你的主人" in request.instructions) == (peer.user == "alice")
            assert peer.user not in request.instructions
            if peer.group:
                assert "主人" not in chat.answer(who)[0]
                assert "不公开" in request.instructions and "40 字" in request.instructions
            else:
                assert "60 字" in request.instructions
        send("/a bubbles short")
        send("详细讲讲怎么练和弦？")
        await app.drain()
        assert "24 字" in model.prompts[-1].instructions
        assert "详细" in model.prompts[-1].instructions
        assert len(model.prompts) == 5


async def test_inactive_and_invalid_commands_never_make_paid_requests(tmp_path):
    async with owner_chat(tmp_path) as (send, app, model, chat, store):
        ids = [
            send(t)
            for t in (
                "/a",
                "/a id",
                "/a status",
                "/a jobs",
                "/a ls",
                "/a fork",
                "/a queue",
                "/a model",
                "/a model switch unknown",
                "/a 99",
                "/a stop",
            )
        ]
        await app.drain()
        assert all(chat.answer(i) for i in ids)
        assert not model.prompts and store.model(ALICE.key) is None
        assert "alice" in chat.answer(ids[1])[0]
        assert "/a new" in chat.answer(ids[0])[0]


async def test_access_rate_limit_and_duplicate_gate_precede_download_and_billing(tmp_path):
    access = Access(allowed_users=["alice"], allowed_groups=["g1"], ignored_users=["muted"])
    async with running(tmp_path, access=access, chat=Chat(debounce_ms=0, max_per_minute=2)) as ctx:
        send, app, model, chat, _ = ctx
        for peer in (BOB, Peer("123", "alice", "bad"), Peer("123", "muted", "g1")):
            send("not allowed", peer, images=("ok",))
        send("one", mid="same")
        send("one", mid="same")
        send("two")
        send("three")
        await app.drain()
        assert not chat.downloaded
        assert [req.text for req in model.prompts] == ["one", "two"]
        assert chat.answer("same") == ["答 one"]


async def test_merge_keeps_image_and_last_event_and_cannot_execute_quoted_commands(tmp_path):
    opts = Chat(debounce_ms=20, media_debounce_ms=50)
    async with running(tmp_path, chat=opts) as (send, app, model, chat, _):
        first = send("早", images=("ok",))
        second = send("安", quote="/a stop")
        await app.drain()
        assert len(model.prompts) == 1
        req = model.prompts[0]
        assert "早\n安" in req.text and "/a stop" in req.text and req.images
        assert not chat.answer(first) and chat.answer(second)
        fail = send("", images=("unavailable",))
        await app.drain()
        assert "图片" in chat.answer(fail)[0] and len(model.prompts) == 1


async def test_owner_context_images_and_urls_are_not_in_group_or_saved_in_db(tmp_path):
    async with running(
        tmp_path, access=Access(owners=["alice"]), openai=OpenAI(web_search=True)
    ) as ctx:
        send, app, model, chat, store = ctx
        send("private", images=("ok",))
        await app.drain()
        assert model.prompts[-1].web_search and model.prompts[-1].images
        send("group", GROUP)
        await app.drain()
        assert not model.prompts[-1].web_search and not model.prompts[-1].history
        send("other", Peer("123", "bob", "g1"))
        await app.drain()
        assert not model.prompts[-1].history
        send("follow-up")
        await app.drain()
        assert "private" in str(model.prompts[-1].history)
        assert "group" not in str(model.prompts[-1].history)
        assert "data:image/" not in str(model.prompts[-1].history)
        assert b"data:image/" not in (tmp_path / "state" / "kasumi.sqlite3").read_bytes()


async def test_stop_cancels_active_and_queued_even_if_provider_ignores_cancel(tmp_path):
    async with owner_chat(tmp_path) as (send, app, model, chat, store):
        old = send("ignore cancel")
        await model.started.wait()
        send("/a queue later")
        replacement = send("/a stop new")
        await app.drain()
        assert model.cancelled.is_set()
        assert chat.answer(replacement) == ["答 new"] and not chat.answer(old)
        assert [x.text for x in model.prompts] == ["ignore cancel", "new"]
        assert store.history(ALICE.key, store.active(ALICE.key)) == [("new", "答 new")]


async def test_stop_also_discards_unsent_debounce(tmp_path):
    async with owner_chat(tmp_path, chat=Chat(debounce_ms=100)) as (send, app, model, chat, _):
        send("pending")
        stop = send("/a cancel")
        await app.drain()
        assert not model.prompts and chat.answer(stop)


async def test_queue_is_fifo_and_other_peers_do_not_wait_for_slow_generation(tmp_path):
    async with owner_chat(tmp_path) as (send, app, model, chat, store):
        slow = send("slow")
        await model.started.wait()
        send("/a queue second")
        send("third")
        send("other", BOB)
        jobs = send("/a bg")
        await chat.wait_for(2)
        assert chat.answer(jobs) and not chat.answer(slow)
        assert [x.text for x in model.prompts] == ["slow", "other"]
        model.release.set()
        await app.drain()
        assert [x.text for x in model.prompts] == ["slow", "other", "second", "third"]
        assert model.prompts[-1].history == [("slow", "答 slow"), ("second", "答 second")]


async def test_fork_can_answer_while_main_is_busy_without_changing_main(tmp_path):
    async with owner_chat(tmp_path) as (send, app, model, chat, store):
        send("base")
        await app.drain()
        sid = store.active(ALICE.key)
        slow = send("slow")
        await model.started.wait()
        fork = send("/a fork side")
        await chat.wait_for(2)
        assert chat.answer(fork)
        assert store.active(ALICE.key) == sid and not chat.answer(slow)
        assert model.prompts[-1].history == [("base", "答 base")]
        model.release.set()
        await app.drain()
        assert store.history(ALICE.key, sid) == [("base", "答 base"), ("slow", "答 slow")]
        assert len(store.recent(ALICE.key)) == 2


async def test_takeover_silences_but_preserves_old_work_and_new_switch_clear(tmp_path):
    async with owner_chat(tmp_path) as (send, app, model, chat, store):
        slow = send("slow")
        await model.started.wait()
        old = store.active(ALICE.key)
        take = send("/a takeover new-main")
        await chat.wait_for(1)
        assert chat.answer(take)
        assert store.active(ALICE.key) != old
        model.release.set()
        await app.drain()
        assert not chat.answer(slow) and store.history(ALICE.key, old) == [("slow", "答 slow")]
        send("/a new fresh")
        await app.drain()
        assert model.prompts[-1].history == []
        send("/a " + old)
        send("/a next")
        await app.drain()
        assert model.prompts[-1].history == [("slow", "答 slow")]
        send("/a clear confirm")
        await app.drain()
        assert not store.recent(ALICE.key)


async def test_model_selection_is_scoped_and_only_valid_models_are_sent(tmp_path):
    async with owner_chat(tmp_path, openai=OpenAI(model="default-model", models=["small"])) as ctx:
        send, app, model, chat, store = ctx
        send("/a model switch small")
        send("question")
        await app.drain()
        assert model.prompts[-1].model == "small"
        send("/a model switch bad")
        send("another")
        await app.drain()
        assert model.prompts[-1].model == "small"
        send("other", BOB)
        await app.drain()
        assert model.prompts[-1].model == "default-model"
        store.set_model(ALICE.key, "removed")
        send("old choice")
        await app.drain()
        assert model.prompts[-1].model == "default-model"


async def test_error_does_not_pollute_history_and_silence_produces_no_reply(tmp_path):
    async with running(tmp_path) as (send, app, model, chat, store):
        failure = send("failure")
        silent = send("silence")
        await app.drain()
        assert chat.answer(failure) == ["服务不可用"] and not chat.answer(silent)
        assert not model.prompts[-1].history


@pytest.mark.parametrize(("action", "prompt"), [("steer", "slow\nrevise"), ("interrupt", "revise")])
async def test_router_can_steer_or_interrupt_and_reply_to_newest_message(tmp_path, action, prompt):
    async with running(tmp_path, openai=OpenAI(router_model="router")) as ctx:
        send, app, model, chat, store = ctx
        model.action = action
        old = send("slow")
        await model.started.wait()
        new = send("revise")
        await app.drain()
        assert model.cancelled.is_set() and not chat.answer(old)
        assert chat.answer(new) == ["答 " + prompt]


async def test_pdf_is_opt_in_and_never_persisted_or_fetched_for_a_guest_in_owner_mode(tmp_path):
    async with running(tmp_path, access=Access(owners=["alice"])) as (
        send,
        app,
        model,
        chat,
        store,
    ):

        async def read_pdf(url):
            chat.downloaded.append(url)
            return "data:application/pdf;base64,JVBERi0xLjcKeA=="

        chat.load_pdf = read_pdf
        url = "https://multimedia.nt.qq.com/doc?private-link"
        app.submit(Message(ALICE, "disabled", "", pdf=url))
        await app.drain()
        assert "PDF" in chat.answer("disabled")[0] and not model.prompts and not chat.downloaded
        app.config.qq.pdf = "owner"
        app.submit(Message(BOB, "guest", "", pdf=url))
        app.submit(Message(GROUP, "group", "", pdf=url))
        await app.drain()
        assert not model.prompts and not chat.downloaded
        app.submit(Message(ALICE, "owner", "总结", pdf=url))
        await app.drain()
        assert chat.downloaded == [url]
        assert model.prompts[-1].pdf.startswith("data:application/pdf;")
        assert "private-link" not in model.prompts[-1].text
        history = store.history(ALICE.key, store.active(ALICE.key))
        assert "private-link" not in str(history) and "base64" not in str(history)


async def test_last_shows_prior_answer_without_model_or_cross_chat_disclosure(tmp_path):
    async with owner_chat(tmp_path) as (send, app, model, chat, store):
        send("secret")
        await app.drain()
        last = send("/a last")
        guest = send("/a last", BOB)
        await app.drain()
        assert chat.answer(last) == ["答 secret"] and chat.answer(guest) == [DENIED_NOTICE]
        app.config.access.owners.append(BOB.user)
        other = send("/a last", BOB)
        await app.drain()
        assert "没有可以重发的回答" in chat.answer(other)[0]
        assert len(model.prompts) == 1


async def test_denied_stop_with_attachment_cannot_bypass_rate_limit(tmp_path):
    async with running(tmp_path, chat=Chat(max_per_minute=1, debounce_ms=0)) as ctx:
        send, app, model, chat, _ = ctx
        send("first")
        await app.drain()
        mid = send("/a stop", images=("ok",))
        await app.drain()
        assert not chat.answer(mid) and len(model.prompts) == 1 and not chat.downloaded


async def test_commands_use_only_configured_app_and_sender_not_role_or_shared_identity(tmp_path):
    access = Access(owners=[ALICE.user], unlimited_users=[BOB.user])
    async with running(tmp_path, access=access) as (send, app, model, chat, _):
        for i, peer in enumerate((BOB, Peer("123", "bob", "g1"), Peer("456", "alice", "g1"))):
            msg = Message(
                peer,
                f"deny{i}",
                "/a id",
                sender="alice",
                role="owner",
                union_key=b"same",
                mentioned_users=("alice",),
            )
            app.submit(msg)
            await app.drain()
            assert chat.answer(msg.id) == [DENIED_NOTICE]
        for peer in (ALICE, GROUP, Peer("terminal", "local")):
            mid = send("/k", peer)
            await app.drain()
            assert chat.answer(mid)[0].startswith(HELP)
        app.config.access.owners.clear()
        mid = send("/a", ALICE)
        quota = send("/k 额度", ALICE)
        await app.drain()
        assert chat.answer(mid) == [DENIED_NOTICE]
        assert "5 小时剩余" in chat.answer(quota)[0]
        assert not model.prompts


async def test_denied_commands_do_not_interrupt_or_join_a_guests_conversation(tmp_path):
    async with owner_chat(tmp_path) as (send, app, model, chat, store):
        slow = send("slow", BOB)
        await model.started.wait()
        sid = store.active(BOB.key)
        denied = [
            send(body, BOB)
            for body in (
                "/a cancel",
                "/k queue 插入",
                "/a new 新话题",
                "/k 另一道问题",
                "/a clear confirm",
            )
        ]
        await chat.wait_for(len(denied))
        assert all(chat.answer(mid) == [DENIED_NOTICE] for mid in denied)
        assert not model.cancelled.is_set() and store.active(BOB.key) == sid
        model.release.set()
        await app.drain()
        assert chat.answer(slow) == ["答 slow"]
        assert [p.text for p in model.prompts] == ["slow"]


async def test_live_status_tracks_phases_queue_and_private_activity(tmp_path):
    async with owner_chat(tmp_path) as (send, app, model, chat, store):
        send("slow")
        await model.started.wait()
        send("/a queue later", quote="do not echo this")
        main = store.active(ALICE.key)
        status = app._status(ALICE)
        assert all(s in status for s in ("生成回答", "耗时", "slow", "排队 1", main[:8]))
        assert "do not echo this" not in status
        assert "slow" not in app._status(BOB)
        assert "slow" not in app._status(GROUP)
        model.release.set()
        await app.drain()
        send("failure")
        await app.drain()
        report = send("/a jobs")
        other = send("/a bg", BOB)
        await app.drain()
        history = chat.answer(report)[0]
        assert "已完成" in history and "失败" in history and "slow" not in history
        assert "已完成" not in chat.answer(other)[0]
        assert "空闲" in app._status(ALICE)
        send("/a clear confirm")
        after = send("/a jobs")
        await app.drain()
        assert "已完成" not in chat.answer(after)[0]


async def test_progress_shares_reply_sequence_and_reserves_final_budget(tmp_path):
    async with running(tmp_path) as (send, app, model, chat, store):
        app.config.chat.progress_seconds = 0.01
        app.config.qq.typing_seconds = 12
        sequences = []

        async def typing(msg, seconds):
            assert msg.peer == ALICE and seconds == 12
            sequences.append(msg.seq)

        async def record(msg, parts):
            sequences.append(msg.seq)
            await LocalChat.send(chat, msg, parts)

        chat.typing = typing
        chat.send = record
        send("slow")
        await model.started.wait()
        await chat.wait_for(1)
        assert "生成回答" in chat.messages[0][1][0]
        assert "slow" not in str(chat.messages)
        model.release.set()
        await app.drain()
        assert sequences == [1, 2, 3]
        assert chat.messages[-1][1] == ["答 slow"]
        assert len(store.history(ALICE.key, store.active(ALICE.key))) == 1


async def test_progress_delivery_errors_do_not_lose_answer_or_repeat_sequence(tmp_path):
    async with running(tmp_path) as (send, app, model, chat, store):
        app.config.chat.progress_seconds = 0.01
        attempts = []

        async def fail_first(msg, parts):
            attempts.append((msg.seq, parts))
            if msg.seq == 1:
                model.release.set()
                raise OSError("offline")

        chat.send = fail_first
        send("slow")
        await app.drain()
        assert attempts[-1] == (2, ["答 slow"])
        assert app.failed_turns == 0


async def test_stop_cancels_progress_and_records_only_metadata(tmp_path):
    async with owner_chat(tmp_path) as (send, app, model, chat, store):
        app.config.chat.progress_seconds = 0.01
        old = send("slow")
        await model.started.wait()
        send("/a stop")
        await app.drain()
        jobs = send("/a jobs")
        await app.drain()
        assert not chat.answer(old)
        assert "已停止" in chat.answer(jobs)[0] and "slow" not in chat.answer(jobs)[0]


async def test_side_branch_sees_live_state_and_syncs_once_without_overwriting_main(tmp_path):
    async with owner_chat(tmp_path, openai=OpenAI(side_model="side-tiny")) as ctx:
        send, app, model, chat, store = ctx
        send("slow")
        await model.started.wait()
        send("/a fork 进度如何")
        await chat.wait_for(1)
        side = model.prompts[-1]
        assert side.model == "side-tiny"
        assert "slow" in side.context and "生成回答" in side.context and "秒" in side.context
        model.release.set()
        await app.drain()
        send("next", BOB)
        await app.drain()
        assert "进度如何" not in model.prompts[-1].context
        send("failure")
        await app.drain()
        send("next")
        await app.drain()
        req = model.prompts[-1]
        assert "旁支" in req.context and "答 进度如何" in req.context
        assert "旁支" not in str(req.history)
        send("again")
        await app.drain()
        assert "进度如何" not in model.prompts[-1].context


async def test_takeover_handoff_and_deferred_result_use_new_main(tmp_path):
    async with owner_chat(tmp_path) as (send, app, model, chat, store):
        old = send("slow")
        await model.started.wait()
        send("/a takeover 新内容")
        await chat.wait_for(1)
        assert "slow" in model.prompts[-1].context and "接管" in model.prompts[-1].context
        model.release.set()
        await app.drain()
        assert not chat.answer(old)
        send("继续")
        await app.drain()
        assert "后台" in model.prompts[-1].context and "答 slow" in model.prompts[-1].context
        assert "答 slow" not in str(model.prompts[-1].history)


async def test_pending_snapshot_redacts_links_and_replacement_carries_progress(tmp_path):
    async with owner_chat(tmp_path) as (send, app, model, chat, store):
        send("look https://example.test/private?code=value")
        send("/a fork follow")
        await app.drain()
        side = next(r for r in model.prompts if r.text == "follow")
        assert "look" in side.context and "private" not in side.context
        send("slow")
        await model.started.wait()
        send("/a stop replacement")
        await app.drain()
        assert "中断" in model.prompts[-1].context and "slow" in model.prompts[-1].context


async def test_takeover_can_report_to_original_request_when_enabled(tmp_path):
    async with owner_chat(tmp_path) as (send, app, model, chat, store):
        app.config.chat.notify_takeover = True
        old = send("slow")
        await model.started.wait()
        send("/a takeover new")
        await chat.wait_for(1)
        model.release.set()
        await app.drain()
        assert "后台" in chat.answer(old)[0] and "答 slow" in str(chat.answer(old))


async def test_explicit_memory_search_forget_and_cross_session_privacy(tmp_path):
    async with owner_chat(tmp_path) as (send, app, model, chat, store):
        write = send("/a remember 我喜欢栀子花")
        send("/a remember 我喜欢栀子花")
        search = send("/a memory 栀子")
        hidden = send("/a memory", GROUP)
        send("/a forget 1", BOB)
        await app.drain()
        assert "#1" in chat.answer(write)[0] and not model.prompts
        assert chat.answer(search)[0].count("栀子花") == 1
        assert "栀子花" not in str(chat.answer(hidden)) and "私聊" in str(chat.answer(hidden))
        for peer in (BOB, GROUP, Peer("456", "alice")):
            send("栀子", peer)
            await app.drain()
            assert "我喜欢栀子花" not in model.prompts[-1].context
        send("/a new 喜欢什么花")
        await app.drain()
        assert "我喜欢栀子花" in model.prompts[-1].context
        assert "栀子" not in str(store.history(ALICE.key, store.active(ALICE.key)))
        send("/a forget 1")
        send("/a new 继续")
        await app.drain()
        assert "栀子" not in model.prompts[-1].context


async def test_history_compacts_without_an_extra_request_and_respects_clear(tmp_path):
    async with owner_chat(tmp_path) as (send, app, model, chat, store):
        store.turns = 1
        for text in ("项目名字叫雨天", "今天好热", "叫什么名字"):
            send(text)
            await app.drain()
        assert len(model.prompts) == 3 and len(model.prompts[-1].history) == 1
        assert "雨天" in model.prompts[-1].context
        send("/a fork 检查")
        await app.drain()
        assert "雨天" in model.prompts[-1].context
        send("/a remember 春天")
        send("/a clear confirm")
        send("after")
        await app.drain()
        assert "雨天" not in model.prompts[-1].context and "春天" not in model.prompts[-1].context
        assert not store.db.execute("SELECT * FROM summaries").fetchall()


async def test_history_off_never_writes_automatic_memory(tmp_path):
    async with running(tmp_path) as (send, app, model, chat, store):
        store.turns = 0
        send("do-not-store")
        send("next")
        await app.drain()
        assert "do-not-store" not in str(model.prompts[-1])
        assert b"do-not-store" not in app.config.database.read_bytes()


async def test_scoped_markdown_retrieval_hot_reload_and_no_symlink_leak(tmp_path):
    root = tmp_path / "memory"
    for loc in ("shared", "owner", "123/alice", "123/bob"):
        (root / loc).mkdir(parents=True)
        (root / loc / "guide.md").write_text(
            "社团音乐节\n" + loc + "-record\n\n旧的天气记录\nother-data"
        )
    (root / "shared" / "link.md").symlink_to(root / "owner" / "guide.md")
    async with running(tmp_path, access=Access(owners=["alice"])) as (
        send,
        app,
        model,
        chat,
        store,
    ):
        for peer in (ALICE, BOB, GROUP):
            send("音乐节安排", peer)
            await app.drain()
            info = model.prompts[-1].context
            assert "shared-record" in info and "other-data" not in info
            assert ("owner-record" in info) == (peer == ALICE)
            assert ("alice-record" in info) == (peer == ALICE)
            assert ("bob-record" in info) == (peer == BOB)
        (root / "shared" / "guide.md").write_text("音乐节改期了")
        send("音乐节安排", GROUP)
        await app.drain()
        assert "改期了" in model.prompts[-1].context
        app.config.memory.enabled = False
        send("音乐节安排", GROUP)
        await app.drain()
        assert "改期了" not in model.prompts[-1].context


async def test_bubble_preference_survives_session_change_and_is_peer_scoped(tmp_path):
    async with owner_chat(tmp_path) as (send, app, model, chat, store):
        send("/a bubbles short")
        x = send("/a new 你好呀！晚上好。")
        await app.drain()
        assert len(chat.answer(x)) == 2 and len(model.prompts) == 1
        y = send("你好呀！晚上好。", GROUP)
        last = send("/a last")
        await app.drain()
        assert len(chat.answer(y)) == 1 and len(chat.answer(last)) == 2
        send("/a bubbles reset")
        z = send("你好呀！晚上好。")
        await app.drain()
        assert len(chat.answer(z)) == 1


async def test_fixed_session_shortcuts_and_owner_model_discovery(tmp_path):
    async with running(
        tmp_path, access=Access(owners=["alice"]), openai=OpenAI(model="a", models=["b"])
    ) as (send, app, model, chat, store):
        requests = []

        async def remote():
            requests.append(True)
            return ["a", "b", "not-allowed"]

        model.list_models = remote
        send("一首歌")
        await app.drain()
        send("/a new")
        send("/a model switch b")
        send("另一首歌")
        await app.drain()
        ls = send("/a ls")
        send("/a #1")
        send("再来")
        guest = send("/a model remote", BOB)
        remote_id = send("/a model remote")
        await app.drain()
        assert "#1" in chat.answer(ls)[0] and "#2" in chat.answer(ls)[0]
        assert (
            requests == [True]
            and "not-allowed" in chat.answer(remote_id)[0]
            and "not-allowed" not in chat.answer(guest)[0]
        )
        assert model.prompts[-1].model == "a"
        send("/a #2")
        send("重复")
        await app.drain()
        assert model.prompts[-1].model == "b"


async def test_router_cannot_starve_behind_a_single_busy_slot_or_outlive_that_turn(tmp_path):
    opts = Chat(debounce_ms=0, concurrency=1)
    async with running(tmp_path, chat=opts, openai=OpenAI(router_model="router")) as ctx:
        send, app, model, channel, store = ctx
        classified, cancelled = asyncio.Event(), asyncio.Event()
        details = []

        async def classify(active, incoming):
            details.append((active, incoming))
            classified.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                return "interrupt"  # a late provider must not stop a new turn

        model.route = classify
        send("slow")
        await model.started.wait()
        other = send("later", quote="来源 https://qq.test/private-link")
        async with asyncio.timeout(1):
            await classified.wait()
            model.release.set()
            await app.drain()
        assert cancelled.is_set() and not app.routing and not model.cancelled.is_set()
        assert (
            channel.answer(other)
            and "来源" in details[0][1]
            and "private-link" not in details[0][1]
        )
        assert "生成回答" in details[0][0] and "私聊" in details[0][0]
        assert model.prompts[-1].history == [("slow", "答 slow")]


@pytest.mark.parametrize("action", ["fork_side", "fork_takeover"])
async def test_auto_fork_at_capacity_queues_on_original_session(tmp_path, action):
    opts = Chat(debounce_ms=0, queue_size=1)
    async with owner_chat(tmp_path, chat=opts, openai=OpenAI(router_model="router")) as ctx:
        send, app, model, channel, store = ctx
        model.action = action
        send("slow")
        await model.started.wait()
        send("/a fork slow")
        sid = store.active(ALICE.key)
        follow = send("later")
        await app.routing[ALICE].task
        assert not channel.answer(follow) and len(app.jobs[sid].queue) == 1
        model.release.set()
        await app.drain()
        assert channel.answer(follow) == ["答 later"] and store.active(ALICE.key) == sid


async def test_quick_correction_skips_classifier_until_progress_or_media(tmp_path):
    async with running(tmp_path, openai=OpenAI(router_model="router")) as ctx:
        send, app, model, channel, store = ctx
        routes = []

        async def classify(active, incoming):
            routes.append(incoming)
            return "steer"

        model.route = classify
        first = send("slow")
        await model.started.wait()
        new = send("补充一下，用中文")
        await app.drain()
        assert not routes and model.cancelled.is_set()
        assert not channel.answer(first) and channel.answer(new) == ["答 slow\n补充一下，用中文"]
        model.started.clear()
        model.cancelled.clear()
        send("slow")
        await model.started.wait()
        model.prompts[-1].progress("读取仓库")
        send("改成英文")
        await app.routing[ALICE].task
        model.release.set()
        await app.drain()
        assert len(routes) == 1 and not model.cancelled.is_set()
        assert model.prompts[-1].text == "改成英文"


async def test_only_adjacent_ordinary_queue_entries_merge_and_keep_attachment_and_quoting(tmp_path):
    opts = Chat(debounce_ms=0, media_debounce_ms=0, queue_merge_ms=5000)
    async with owner_chat(tmp_path, chat=opts) as (send, app, model, channel, store):
        send("slow")
        await model.started.wait()
        send("待处理")
        send("/a queue 单独")
        first = send("后续", images=("ok",), quote="引文")
        last = send("补充")
        send("/a queue 另一个")
        model.release.set()
        await app.drain()
        assert [x.text.splitlines()[0] for x in model.prompts] == [
            "slow",
            "待处理",
            "单独",
            "后续",
            "另一个",
        ]
        assert model.prompts[3].images and "后续\n补充" in model.prompts[3].text
        assert (
            "引文" in model.prompts[3].text and channel.answer(last) and not channel.answer(first)
        )


async def test_stop_current_retains_queue_and_other_jobs_even_if_backend_ignores_cancel(tmp_path):
    async with owner_chat(tmp_path) as (send, app, model, channel, store):
        first = send("ignore cancel")
        await model.started.wait()
        branch = send("/a fork slow")
        send("/a queue next")
        send("/a queue last")
        notice = send("/a stop current")
        model.release.set()
        await app.drain()
        assert "主线" in channel.answer(notice)[0] and not channel.answer(first)
        assert channel.answer(branch) == ["答 slow"]
        assert [q for q, _ in store.history(ALICE.key, store.active(ALICE.key))] == ["next", "last"]


async def test_stop_current_does_not_interrupt_delivery_or_retry(tmp_path):
    async with owner_chat(tmp_path) as (send, app, model, channel, store):
        entered, deliver = asyncio.Event(), asyncio.Event()
        original = channel.send

        async def slow_send(msg, parts):
            if msg.text == "one":
                entered.set()
                await deliver.wait()
            await original(msg, parts)

        channel.send = slow_send
        first = send("one")
        await entered.wait()
        stop = send("/a stop current")
        follow = send("two")
        deliver.set()
        await app.drain()
        assert "发送" in channel.answer(stop)[0]
        assert channel.answer(first) == ["答 one"] and channel.answer(follow) == ["答 two"]
        assert [x.text for x in model.prompts] == ["one", "two"]
        assert len(store.history(ALICE.key, store.active(ALICE.key))) == 2


async def test_router_timeout_queues_question_and_quick_rewrite_never_exceeds_limits(tmp_path):
    opts = Chat(debounce_ms=0, input_chars=6)
    async with running(
        tmp_path, chat=opts, openai=OpenAI(router_model="router", router_timeout_seconds=0.02)
    ) as ctx:
        send, app, model, channel, store = ctx

        async def classify(*args):
            await asyncio.Event().wait()

        model.route = classify
        first = send("slow")
        await model.started.wait()
        second = send("补充")
        await app.routing[ALICE].task
        assert not model.cancelled.is_set()
        model.release.set()
        await app.drain()
        assert channel.answer(first) and channel.answer(second)
        assert [x.text for x in model.prompts] == ["slow", "补充"]


async def test_recent_public_phases_visible_in_status_branch_and_handoff_but_reset_after_turn(
    tmp_path,
):
    async with owner_chat(tmp_path) as (send, app, model, chat, store):
        send("slow")
        await model.started.wait()
        for label in [
            "准备工具参数",
            "查询代码仓库",
            "查询代码仓库",
            "不可公开的任意返回值",
            "整理工具结果",
            "撰写回答",
        ]:
            model.prompts[0].progress(label)
        status = app._status(ALICE)
        assert status.count("查询代码仓库") == 1 and "整理工具结果" in status
        assert "不可公开" not in status and "查询代码仓库" not in app._status(BOB)
        send("/a fork 怎么样了")
        await chat.wait_for(1)
        assert (
            "查询代码仓库" in model.prompts[-1].context
            and "不可公开" not in model.prompts[-1].context
        )
        send("/a stop 继续")
        await app.drain()
        assert "整理工具结果" in model.prompts[-1].context
        assert "查询代码仓库" not in app._status(ALICE, history=True)
        assert "不可公开" not in str(store.history(ALICE.key, store.active(ALICE.key)))


async def test_status_pages_count_private_pending_batches_without_showing_their_text(tmp_path):
    async with running(tmp_path, access=Access(owners=["alice"])) as (
        send,
        app,
        model,
        chat,
        store,
    ):
        send("/a after 1h 私人任务")
        await app.drain()
        assert "独立后台任务 1 组" in app._status(ALICE)
        assert "私人任务" not in app._status(ALICE) and "独立后台任务" not in app._status(BOB)
        invalid = send("/a jobs 26")
        await app.drain()
        assert "页码" in chat.answer(invalid)[0] and not model.prompts


def test_stage_history_is_bounded_by_turn_and_lists_paginate_without_losing_lines():
    from kasumi.core.turns import Job, status_page

    job = Job("sid", ALICE)
    job.queue.extend([Message(ALICE, "one", "a"), Message(ALICE, "two", "b")])
    job.begin()
    for _ in range(7):
        job.advance("准备工具参数")
        job.advance("查询代码仓库")
    assert len(job.phases) == 6
    job.begin()
    assert "查询代码仓库" not in job.trace() and not job.progressed
    lines = ["第" + str(n) + "组 " + "字" * 100 for n in range(26)]
    output = "\n".join(lines)
    pages = [status_page(output, "jobs", str(i)) for i in range(1, 4)]
    assert all(len(p) <= 1150 and "/a jobs 页码" in p for p in pages)
    assert [line for p in pages for line in p.splitlines()[:-1]] == lines


async def test_last_message_selects_burst_delay_and_group_has_separate_caps(tmp_path, monkeypatch):
    opts = Chat(debounce_ms=2600, media_debounce_ms=5900, max_debounce_ms=8000)
    async with running(tmp_path, chat=opts) as (send, app, model, chat, store):
        delays = []

        async def record(peer, delay):
            delays.append(delay)

        monkeypatch.setattr(app, "_flush_after", record)
        for peer in [ALICE, GROUP]:
            send("", peer, images=("ok",))
            await app.drain()
            send("这是哪里", peer)
            await app.drain()
            send("第二张", peer, images=("ok",))
            await app.drain()
            assert app.waiting[peer].message.text == "这是哪里\n第二张"
        assert delays == pytest.approx([5.9, 2.6, 2.6, 2.5, 1.2, 1.2])
        assert not model.prompts


async def test_caption_preserves_first_reference_and_unrelated_replies_never_merge(tmp_path):
    opts = Chat(debounce_ms=30, media_debounce_ms=1000)
    async with running(tmp_path, chat=opts) as (_, app, model, chat, store):
        app.submit(Message(ALICE, "one", "", images=("ok",), ref="first"))
        app.submit(Message(ALICE, "two", "帮我看图"))
        assert app.waiting[ALICE].message.ref == "first"
        app.submit(Message(ALICE, "three", "另一件事", ref="second"))
        await app.drain()
        assert [q.text.splitlines()[0] for q in model.prompts] == ["帮我看图", "另一件事"]
        assert not chat.answer("one") and chat.answer("two") and chat.answer("three")
