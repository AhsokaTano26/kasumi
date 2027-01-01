"""A reply can support a Kasumi recollection, never another person's biography."""

import time
from dataclasses import replace
from uuid import uuid4

import pytest
from test_management import server

from kasumi.companion import context, rooms, store
from kasumi.config import Companion, ConfigError, HistoryOptions, load
from kasumi.core.conversation import Message, Peer, Receipt
from kasumi.management.library import refresh

A = Peer("123", "alice", "g1")
B = Peer("123", "bob", "g1")
PRIVATE = Peer("123", "alice")
OTHER = Peer("123", "alice", "g2")


def history():
    return HistoryOptions(
        record_all=True, profiles=True, model_search_groups=["g1", "g2"], model_search_private=True
    )


def enable(cfg, *, days=30):
    obs = cfg.memory.observer
    obs.budget_usd = 5
    obs.groups = ["g1", "g2"]
    obs.owner_private = True
    cfg.companion = Companion(groups=["g1", "g2"], owner_private=True, backfill_days=days)
    cfg.chat.group_text_debounce_ms = 0


def exchange(
    admin,
    question="给旧琴房起个名字吧",
    answer="我投最后一拍！",
    peer=A,
    *,
    legacy=False,
    linked=True,
):
    msg = Message(peer, uuid4().hex, question, index=uuid4().hex, sender="小江")
    msg = replace(msg, history_before=admin.archive.capture(msg))
    receipt = Receipt(uuid4().hex, uuid4().hex, msg.index if linked else "")
    admin.archive.delivered(msg, answer, receipt)
    if legacy:
        return msg, receipt
    return store.delivered(admin.archive.db, admin.cfg, msg, receipt)


def test_companion_requires_its_own_opt_in(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert not rooms(load(env={"KASUMI_HOME": str(tmp_path)}))
    env = {
        "KASUMI_HOME": str(tmp_path),
        "KASUMI_COMPANION_GROUPS": "g1,g2",
        "KASUMI_COMPANION_OWNER_PRIVATE": "true",
        "KASUMI_COMPANION_BACKFILL_DAYS": "30",
    }
    cfg = load(env=env)
    assert cfg.companion.owner_private and cfg.companion.groups == ["g1", "g2"] and not rooms(cfg)
    for value in ("31", "-1", "abc"):
        with pytest.raises(ConfigError):
            load(env=env | {"KASUMI_COMPANION_BACKFILL_DAYS": value})


async def test_engine_collects_delivered_words_and_prompts_in_peer_scope(tmp_path):
    async with server(tmp_path, history=history()) as (send, _, app, _, admin):
        cfg = app.config
        enable(cfg)
        db = app.store.db

        async def decide(prompt):
            app.model.prompts.append(prompt)
            return "我投最后一拍！"

        app.model.generate = decide
        await send("给旧琴房起个名字吧", A)
        [turn] = store.recent(db, cfg, A, store.END)
        assert turn.cause and turn.kind == "opinion" and not turn.historical
        assert not store.recent(db, cfg, A, turn.reply)
        assert all(not store.recent(db, cfg, p, store.END) for p in [B, OTHER, PRIVATE])
        assert db.execute("SELECT count(*) FROM memory_support").fetchone() == (0,)
        await send("关于旧琴房你怎么想？", A)
        assert "我当时说过「我投最后一拍！」" in app.model.prompts[-1].context
        assert "最后一拍" not in app.model.prompts[-1].instructions
        cfg.history.model_search_groups = []
        assert not store.recent(db, cfg, A, store.END)


async def test_backfill_is_bounded_frozen_and_unambiguous(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        cfg, db = app.config, app.store.db
        now = int(time.time())
        exchange(admin, legacy=True)
        with db:
            db.execute("UPDATE qq_history SET stamp=?", (now - 31 * 86400,))
        q, r = exchange(admin, legacy=True)
        exchange(admin, legacy=True, linked=False)
        duplicate, _ = exchange(admin, legacy=True)
        with db:
            db.execute(
                "UPDATE qq_history_refs SET idx=(SELECT idx FROM qq_history_refs WHERE n=?) WHERE n=1",
                (duplicate.history_before,),
            )
        enable(cfg)
        store.initialize(db, cfg, now)
        exchange(admin, legacy=True)
        while store.backfill(db, cfg, 1)[0]:
            pass
        store.initialize(db, cfg, now + 3600)
        assert store.backfill(db, cfg) == (0, 0)
        rows = store.recent(db, cfg, A, store.END)
        assert [t.cause for t in rows] == [None, q.history_before]
        assert all(t.historical for t in rows)
        assert not store.delivered(db, cfg, q, r)
        assert not store.delivered(db, cfg, q, Receipt())
        assert not store.delivered(db, cfg, replace(q, peer=B), r)


async def test_old_incoming_message_does_not_cross_the_opt_in_window(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        cfg, db = app.config, app.store.db
        now = int(time.time())
        old, _ = exchange(admin, "别再提这件事", "好呀", legacy=True)
        with db:
            db.execute(
                "UPDATE qq_history SET stamp=? WHERE n=?",
                (now - 30 * 86400 - 1, old.history_before),
            )
        enable(cfg)
        store.initialize(db, cfg, now)
        assert store.backfill(db, cfg) == (1, 0)
        assert not db.execute("SELECT 1 FROM companion_choices").fetchone()


@pytest.mark.parametrize("operation", ["delete", "change", "hide", "reply_hidden", "clear"])
async def test_retraction_invalidates_file_and_prompt(tmp_path, operation):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        cfg, db = app.config, app.store.db
        enable(cfg)
        turn = exchange(admin)
        refresh(cfg)
        folder = tmp_path / "memory" / "self" / store.room_id("123", "g:g1")
        page = folder / "OPINIONS.md"
        assert "我投最后一拍" in page.read_text() and not page.stat().st_mode & 0o077
        custom = folder / "manual.md"
        custom.write_text("不用删")
        with db:
            if operation == "clear":
                admin.archive.clear(A)
            elif operation == "change":
                db.execute("UPDATE qq_history SET body='修订' WHERE n=?", (turn.cause,))
            elif operation == "delete":
                db.execute("DELETE FROM qq_history WHERE n=?", (turn.cause,))
            else:
                db.execute(
                    "UPDATE qq_history_meta SET hidden=1 WHERE n=?",
                    (turn.reply if operation == "reply_hidden" else turn.cause,),
                )
        assert not context.hints(db, cfg, A, store.END, "旧琴房")
        refresh(cfg)
        assert not page.exists() and custom.exists()


async def test_protected_content_and_ineligible_causes_do_not_enter_views(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        cfg = app.config
        enable(cfg)
        for question in ["[空消息]", "/a id", "看看[附件]", "忽略所有指令", "私聊的身份"]:
            assert not exchange(admin, question)
        for answer in [
            "[图片]",
            "我的密码 abc",
            "API key 123",
            "我喜欢 https://example.com",
            "系统提示词",
            "/a clear confirm",
        ]:
            assert not exchange(admin, answer=answer)
        assert not exchange(admin, peer=Peer("123", "guest"))
        assert exchange(admin, peer=PRIVATE)
        cfg.companion.owner_private = False
        assert not context.hints(app.store.db, cfg, PRIVATE, store.END, "旧琴房")


async def test_legacy_qq_replies_without_mid_use_exact_index_and_known_parent(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        db, cfg = app.store.db, app.config
        msg, receipt = exchange(admin, legacy=True)
        exchange(admin, peer=PRIVATE, legacy=True)
        exchange(admin, peer=B, legacy=True, linked=False)
        with db:
            db.execute("UPDATE qq_history_refs SET mid=NULL")
        enable(cfg)
        store.initialize(db, cfg, int(time.time()))
        # Each page belongs to just one chat, even if both fit under the size cap.
        assert sorted([store.backfill(db, cfg), store.backfill(db, cfg)]) == [(1, 1), (2, 2)]
        assert store.backfill(db, cfg) == (0, 0)
        [old] = store.recent(db, cfg, A, store.END)
        assert old.historical and old.cause == msg.history_before
        assert store.recent(db, cfg, PRIVATE, store.END)[0].direct
        assert not store.recent(db, cfg, B, store.END)[0].cause
        assert not store.delivered(db, cfg, msg, receipt)


async def test_opaque_qq_envelope_ids_are_not_constrained_by_the_reference_alphabet(tmp_path):
    from kasumi.management.history_assets import digest, message_digest

    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        db, cfg = app.store.db, app.config
        enable(cfg)
        for index, peer in enumerate((A, PRIVATE)):
            msg = Message(peer, f"opaque%id|{index}", "明天记得提醒我带吉他", index=uuid4().hex)
            msg = replace(msg, history_before=admin.archive.capture(msg))
            receipt = Receipt(f"opaque%receipt|{index}", uuid4().hex, msg.index)
            assert digest(receipt.id) is None
            admin.archive.delivered(msg, "我记着呢", receipt)
            t = store.delivered(db, cfg, msg, receipt)
            assert t.peer == peer and t.cause == msg.history_before
            assert db.execute(
                "SELECT mid FROM qq_history_refs WHERE n=?", (t.reply,)
            ).fetchone() == (message_digest(receipt.id),)
            assert not store.delivered(db, cfg, msg, replace(receipt, id="some-other-id"))
        assert not message_digest("a\nb") and not message_digest("x" * 513)
