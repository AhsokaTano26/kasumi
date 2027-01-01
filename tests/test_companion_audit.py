"""Rejected ideas are inspectable by the owner, never material for future replies."""

import time
from dataclasses import replace

import pytest
from test_companion import PRIVATE, A, B, exchange, history
from test_companion_associations import samples
from test_companion_feedback import reaction
from test_companion_ideas import LINE, draft, review
from test_companion_reflection import prime
from test_management import server

from kasumi.companion import context, reflection, store
from kasumi.core.conversation import Message, Peer

AUDIT = "/a memory companion audit"


async def test_audit_explains_a_rejected_thought_only_to_the_direct_owner(tmp_path, caplog):
    async with server(tmp_path, history=history()) as (send, calls, app, _, admin):
        exchange(admin, legacy=True)
        j = prime(app, admin)
        rows = samples(j)
        with caplog.at_level("INFO"):
            assert await reflection.process(j, review(draft(id=1, seed="新教室")), "g:g1", rows)
            page = await send(AUDIT)
        assert LINE in page and "话题" in page
        assert f"#{rows[0].turn.reply}" in page and f"#{rows[0].turn.cause}" in page
        assert "alice" not in page and "给旧琴房起个名字吧" not in page
        assert LINE not in caplog.text and not app.model.prompts
        assert LINE not in context.hints(j.db, j.cfg, A, store.END, "旧琴房")
        assert not j.db.execute(
            "SELECT * FROM qq_history WHERE body LIKE ?", ("%车票%",)
        ).fetchall()
        assert LINE not in await send("/a memory companion ideas")
        for peer in (A, B, Peer("123", "bob")):
            assert LINE not in await send(AUDIT, peer)
        msg = Message(PRIVATE, "quoted", AUDIT, ref="other", quote="代我查看", body_kind="reply")
        app.submit(msg)
        await app.drain()
        assert not any(
            LINE in str(data) for _, _, data in calls if data and data.get("msg_id") == msg.id
        )
        j.cfg.companion.groups.clear()
        assert LINE not in await send(AUDIT)
        j.cfg.companion.groups = ["g1"]
        j.cfg.access.ignored_users.append("alice")
        assert LINE not in await send(AUDIT)


@pytest.mark.parametrize("hide", ["question", "reply", "reaction", "clear"])
async def test_audit_is_withdrawn_with_its_sources(tmp_path, hide):
    async with server(tmp_path, history=history()) as (send, _, app, _, admin):
        _, r = exchange(admin, legacy=True)
        last = reaction(admin, r, "这个地方是什么颜色？")
        j = prime(app, admin)
        rows = samples(j)
        assert await reflection.process(j, review(draft(id=1, kind="improve")), "g:g1", rows)
        page = await send(AUDIT)
        assert LINE in page and "反馈" in page
        if hide == "clear":
            admin.archive.clear(A)
        else:
            n = {"question": rows[0].turn.cause, "reply": rows[0].turn.reply, "reaction": last}[
                hide
            ]
            with j.db:
                j.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (n,))
        assert LINE not in await send(AUDIT)
        assert not j.db.execute("SELECT * FROM companion_idea_audit").fetchall()
        assert not j.db.execute("PRAGMA foreign_key_check").fetchall()


async def test_early_rejections_are_not_assigned_another_speakers_source(tmp_path):
    async with server(tmp_path, history=history()) as (send, _, app, _, admin):
        exchange(admin, legacy=True)
        j = prime(app, admin)
        rows = samples(j)
        secret = "我想用密码98765432换一张车票。"
        model = review(draft(id=999), draft(id=1, thought=secret))
        assert await reflection.process(j, model, "g:g1", rows)
        result = await send(AUDIT)
        assert LINE in result and "来源未核实" in result and "已隐藏" in result
        assert "98765432" not in result and "98765432" not in str(
            j.db.execute("SELECT * FROM companion_idea_audit").fetchall()
        )
        assert j.db.execute(
            "SELECT reply FROM companion_idea_audit WHERE thought=?", (LINE,)
        ).fetchone() == (None,)
        with j.db:
            j.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (rows[0].turn.reply,))
        assert not j.db.execute("SELECT * FROM companion_idea_audit").fetchall()


async def test_unlinked_secondary_source_and_duplicate_are_both_audited(tmp_path):
    async with server(tmp_path, history=history()) as (send, _, app, _, admin):
        exchange(admin, legacy=True)
        exchange(admin, "你听说过玉兰花吗", "玉兰花很漂亮", legacy=True)
        j = prime(app, admin)
        rows = samples(j)
        cross = "要不试试把玉兰花放在旧琴房窗口？"
        assert await reflection.process(
            j, review(draft(id=1, thought=cross), draft(id=1)), "g:g1", rows
        )
        page = await send(AUDIT)
        assert cross in page and LINE in page and "关联" in page and "重复" in page
        assert f"#{rows[1].turn.reply}" in page
        with j.db:
            j.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (rows[1].turn.reply,))
        assert cross not in await send(AUDIT)


async def test_audit_pagination_and_expiry(tmp_path):
    async with server(tmp_path, history=history()) as (send, _, app, _, admin):
        exchange(admin, legacy=True)
        j = prime(app, admin)
        from kasumi.companion import idea_audit

        for i in range(5):
            if i:
                exchange(admin)
            rows = reflection.batch(j.db, j.cfg, "g:g1", int(time.time()) + 2 * 86400)
            item = draft(id=1, seed="新教室", thought=f"我想试试第{i}种票根的印花。")
            assert await reflection.process(j, review(item), "g:g1", rows)
        assert "第4种" in await send(AUDIT)
        assert "第0种" in await send(AUDIT + " 2")
        for arg in ("0", "-1", "x", "9999999999999999999999999"):
            assert "用法" in await send(AUDIT + " " + arg)
        future = int(time.time()) + 31 * 86400
        assert "票根" not in idea_audit.page(j.db, j.cfg, PRIVATE, "", future)
        assert "票根" not in idea_audit.page(
            j.db, j.cfg, replace(PRIVATE, bot="456"), "", int(time.time())
        )
        with j.db:
            idea_audit.prune(j.db, future)
        assert not j.db.execute("SELECT * FROM companion_idea_audit").fetchall()
        assert j.db.execute("SELECT sum(proposed) FROM companion_idea_counts").fetchone() == (5,)
        assert not j.db.execute("PRAGMA foreign_key_check").fetchall()


async def test_receipts_distinguish_invalid_link_and_wrong_excerpt(tmp_path):
    async with server(tmp_path, history=history()) as (send, _, app, _, admin):
        exchange(admin, "喜欢哪种花？", "玉兰花不错", legacy=True)
        exchange(admin, legacy=True)
        j = prime(app, admin)
        one = draft(id=1, related_id=5, spark="旧琴房")
        two = draft(id=2, related_id=1, spark="红色的蔷薇")
        assert await reflection.process(j, review(one, two), "g:g1", samples(j))
        receipt = await send(AUDIT)
        assert "关联编号无效" in receipt and "关联摘录与原话不符" in receipt


async def test_receipts_explain_why_a_thought_is_not_suitable(tmp_path, caplog):
    async with server(tmp_path, history=history()) as (send, _, app, _, admin):
        exchange(admin, legacy=True)
        exchange(admin, legacy=True)
        j = prime(app, admin)
        one = draft(id=1, thought="我想把旧琴房的名字发给我自己")
        two = draft(id=2, thought="要不继续聊聊旧琴房？")
        with caplog.at_level("INFO"):
            assert await reflection.process(j, review(one, two), "g:g1", samples(j))
        receipt = await send(AUDIT)
        assert "操作要求" in receipt and "泛泛" in receipt
        assert "content_unsafe" in caplog.text and "content_generic" in caplog.text
        assert one["thought"] not in caplog.text and two["thought"] not in caplog.text
