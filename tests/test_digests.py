"""Calendar consolidation should be deterministic and never change events."""

from dataclasses import replace
from datetime import datetime, timedelta

from test_discussions import lookup
from test_engine import ALICE, GROUP
from test_management import server
from test_observations import capture, enable, item, save
from test_recall import MEMBER, enabled

from kasumi.config import Management
from kasumi.core.budget import BEIJING
from kasumi.core.conversation import Message
from kasumi.management import chronicle, digests
from kasumi.management.recall import read
from kasumi.management.recall_query import Query


def consolidate(cfg):
    for i in range(100):
        result = chronicle.step(cfg, i)
        if not result.examined and not result.periods:
            return
    raise AssertionError("local consolidation never became idle")


async def test_incremental_days_weeks_months_and_tool_scope(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        send,
        _,
        app,
        _,
        admin,
    ):
        cfg = app.config
        enable(cfg)
        a = admin.archive
        when = datetime(2026, 2, 28, 23, 50, tzinfo=BEIJING)
        rows = [
            (MEMBER, 0, "我已经决定参加乐队演出，负责吉他和编曲"),
            (MEMBER, 1, "继续练吉他"),
            (GROUP, 3, "我最近在学习做咖啡"),
            (MEMBER, 20, "我不参加了，演出取消了"),
            (MEMBER, 30, "今天在家练吉他"),
            (MEMBER, 1441, "我最近在学摄影和构图"),
            (ALICE, 1450, "我准备在家唱歌"),
        ]
        ids = []
        for i, (peer, minutes, text) in enumerate(rows):
            ids.append(
                a.capture(
                    Message(
                        peer,
                        f"msg-{i}",
                        text,
                        ambient=bool(peer.group),
                        sender="小夏" if peer == MEMBER else "阿秋",
                        sent_at=int((when + timedelta(minutes=minutes)).timestamp()),
                    )
                )
            )
        consolidate(cfg)
        assert not a.db.execute("SELECT 1 FROM memory_digest_queue").fetchone()
        assert not a.db.execute("SELECT 1 FROM memory_spend").fetchone()
        assert not digests.rebuild(a.db, "123", "g:g1")
        q = Query(GROUP, ids[-1] + 1, (), "", frozenset(), "", 1800, manual=True, operation="week")
        text = read(cfg.database, q).text
        assert "2026-02-23 起一周" in text and "音乐（2天）" in text and "6 条/2 天" in text
        assert "演出取消了" in text and "在家唱歌" not in text
        limited = read(cfg.database, replace(q, before=ids[3])).text
        assert "演出取消了" not in limited and "3 条/1 天" in limited
        after = read(
            cfg.database, replace(q, operation="day", text="name=小夏 after=2026-03-01")
        ).text
        assert "咖啡" not in after and "2026-02" not in after
        month = read(
            cfg.database, replace(q, operation="month", ignored=frozenset({GROUP.user}))
        ).text
        assert "2026-02" in month and "2026-03" in month and "咖啡" not in month
        await send("总结一下本群月报", GROUP)
        request = app.model.prompts[-1]
        assert "月回顾" in request.context
        assert "演出取消了" in await lookup(request.tools, "digest week name=小夏")
        assert "演出取消了" not in await lookup(request.tools, "digest week from=me")
        with a.db:
            a.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (ids[3],))
        assert a.db.execute("SELECT COUNT(*) FROM memory_digest_queue").fetchone() == (3,)
        assert "演出取消了" not in read(cfg.database, q).text
        consolidate(cfg)
        assert "演出取消了" not in read(cfg.database, q).text
        assert "5 条/2 天" in read(cfg.database, q).text
        cfg.memory.observer.groups = []
        assert "演出" not in await lookup(request.tools, "digest month")
        assert not a.db.execute("PRAGMA foreign_key_check").fetchall()


async def test_tentative_completion_hint_requires_exactly_one_first_party_open_item(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        send,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        a = admin.archive
        original = capture(a, "我准备考驾照", MEMBER, seconds=21 * 86400)
        old = save(
            admin, MEMBER, item("驾照考试", "open", "预约了路考", original, subject=original)
        )
        for peer, detail in ((ALICE, "法语笔试"), (GROUP, "乐理测验")):
            n = capture(a, "我准备参加" + detail, peer, seconds=7 * 86400)
            save(admin, peer, item(detail, "open", "还在练习", n, subject=n))
        await send("终于过了！！！", MEMBER)
        req = app.model.prompts[-1]
        assert "未经确认" in req.context and "驾照考试" in req.context
        assert "法语笔试" not in req.context and "乐理测验" not in req.context
        assert a.db.execute("SELECT count(*) FROM memory_versions").fetchone() == (3,)
        other = capture(a, "我还要考韩语", seconds=3 * 86400)
        newer = save(admin, MEMBER, item("韩语考试", "open", "备考中", other, subject=other))
        q = Query(MEMBER, 100, (), "", frozenset(), "总算考过了！", 600, state_chars=220)
        ambiguous = read(app.config.database, q).text
        assert (
            "询问所指" in ambiguous and "驾照考试" not in ambiguous and "韩语考试" not in ambiguous
        )
        closed = capture(a, "韩语考试已经取消", seconds=1200)
        save(
            admin,
            MEMBER,
            item("韩语考试", "cancelled", "取消", closed, subject=closed, revises=newer),
            offered=[newer],
        )
        assert "驾照考试" in read(app.config.database, q).text
        done = capture(a, "我拿到驾照了", seconds=600)
        save(
            admin,
            MEMBER,
            item("驾驶证", "resolved", "拿到了", done, subject=done, revises=old),
            offered=[old],
        )
        assert "驾照考试" not in read(app.config.database, q).text
        assert "试探询问" not in read(app.config.database, replace(q, text="听说他终于过了")).text


async def test_period_queue_merges_duplicate_days_and_never_emits_unverified_claims(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        _,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        a = admin.archive
        for n in range(12):
            capture(a, "听说他今天通过了" + str(n), seconds=30)
        chronicle.advance(a.db, app.config, "g:g1")
        assert a.db.execute("SELECT count(*) FROM memory_digest_queue").fetchone() == (3,)
        assert digests.rebuild(a.db, "123", "g:g1") == 3
        q = Query(MEMBER, 100, (), "", frozenset(), "", 180, manual=True, operation="day")
        text = read(app.config.database, q).text
        assert "12 条" in text and "听说" not in text and len(text) <= 180
        a.clear(MEMBER)
        assert not read(app.config.database, q).text
        consolidate(app.config)
        assert not a.db.execute("SELECT 1 FROM memory_digests").fetchone()


async def test_tentative_connection_checks_unsorted_live_turns_before_the_next_scan(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        _,
        _,
        app,
        _,
        admin,
    ):
        cfg = app.config
        enable(cfg)
        a = admin.archive
        first = capture(a, "我准备参加海边夜跑", seconds=7200)
        save(admin, MEMBER, item("夜跑", "open", "准备参加", first, subject=first))
        consolidate(cfg)
        q = Query(MEMBER, 100, (), "", frozenset(), "终于过了", 600, state_chars=220)
        capture(a, "我不参加了", GROUP, seconds=1200)
        assert "夜跑" in read(cfg.database, q).text
        changed = capture(a, "我不参加了", MEMBER, seconds=600)
        assert "询问所指" in read(cfg.database, q).text
        assert "夜跑" in read(cfg.database, replace(q, before=changed)).text
        consolidate(cfg)
        assert "询问所指" in read(cfg.database, q).text
        with a.db:
            a.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (changed,))
        assert "夜跑" in read(cfg.database, q).text
