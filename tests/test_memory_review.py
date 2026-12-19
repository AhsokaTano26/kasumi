"""One-off supervised enrichment shares the monthly ledger, never the chat balance."""

import json
import time
from datetime import timedelta

import pytest
from test_management import server
from test_observations import enable, item
from test_observer_worker import backend, result
from test_recall import MEMBER, enabled, record

from kasumi.config import Management
from kasumi.runtime.pricing import USD


async def test_paid_sample_guard_is_persistent_bounded_and_inside_overall_cap(tmp_path):
    from kasumi.management.observer import Grant, _period, charged

    seen = []

    async def handler(req):
        seen.append(1)
        return result()

    options = dict(model="gpt-6-luna", input="虚构", max_output_tokens=100)
    for ix in (1, 2):
        async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
            enable(app.config)
            j = admin.journal
            _, reset, _ = _period(j, int(time.time()))
            async with backend(handler) as rt:

                def manual(k, *, limit=30_000_000, until=reset, name="trial", j=j):
                    return charged(j, rt, options, grant=Grant(name, until, limit, 2), key=k)

                assert await manual("outside", until=reset + timedelta(days=32)) is None
                assert await manual("over", limit=1) is None
                assert await manual(str(ix))
                assert await manual(str(ix)) is None
                assert len(seen) == ix
                if ix == 2:
                    assert await manual("third") is None
                    # This other grant is also subject to the overall cap.
                    with j.db:
                        j.db.execute(
                            "INSERT INTO memory_spend(bot,stamp,amount) VALUES('123',?,?)",
                            (int(time.time()), USD - 160000),
                        )
                    assert await manual("remaining", name="review") is None
                    assert not j.db.execute("SELECT 1 FROM quota_usage").fetchone()
                    assert j.db.execute("SELECT sum(amount) FROM memory_spend").fetchone() == (USD,)
                    assert len(seen) == 2


async def test_review_fills_only_authorized_missing_traits_once_without_rewinding(tmp_path):
    from kasumi.core.conversation import Peer
    from kasumi.management.observer import Grant, _period
    from kasumi.management.review import plan_review, review

    async with server(tmp_path, Management(), history=enabled()) as (_, calls, app, _, admin):
        enable(app.config)
        j = admin.journal
        a = admin.archive
        n = record(a, "我特别喜欢杏仁茶", 2)
        record(a, "我特别喜欢柠檬茶", 2, peer=Peer("123", "ab", "g2"))
        record(a, "我特别喜欢桂花茶", 2, peer=Peer("123", "def"))
        hidden = record(a, "我特别喜欢奶茶", 3)
        fail = record(a, "我特别喜欢抹茶", 4)
        end = record(a, "这次复盘截点", 4)
        later = record(a, "我特别喜欢茉莉花茶", 5)
        with j.db:
            j.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (hidden,))
            j.db.execute("INSERT INTO memory_fallback VALUES(?)", (fail,))
            j.db.execute("INSERT INTO memory_progress VALUES('123','g:g1',?)", (later,))
        _, reset, _ = _period(j, int(time.time()))
        grant = Grant("history", reset, USD // 10, 20)
        runs = []

        async def handler(req):
            req = json.loads(req.content)
            body = json.loads(req["input"])
            assert [s["id"] for s in body["messages"]] == [n]
            assert not body["current"] and not body["context"] and not req.get("tools")
            assert not j.db.in_transaction
            runs.append(1)
            return result(
                item("茶饮", "preference", "喜欢杏仁茶", n, subject=n),
                item("旧活动", "open", "不能新增旧事件", n),
                item("茶饮", "preference", "相同来源", n, subject=n),
            )

        async with backend(handler) as rt:
            planned = list(plan_review(j, end))
            assert len(planned) == 1
            assert not j.db.execute("SELECT 1 FROM memory_spend").fetchone()
            for _ in range(2):
                await review(j, rt, planned, grant)
        assert len(runs) == 1
        assert j.db.execute("select detail from memory_versions").fetchall() == [("喜欢杏仁茶",)]
        assert j.db.execute("select through_n from memory_progress").fetchall() == [(later,)]
        assert j.db.execute("select sum(amount) from memory_spend").fetchone() == (80000,)
        assert not calls
        from kasumi.management.observer import status

        report = status(j)
        assert "偏好 1" in report and "其中专项 1 批 $0.000080" in report
        assert "杏仁茶" not in report


async def test_review_does_not_disclose_removed_sources_or_send_after_revocation(tmp_path):
    from kasumi.management.observer import Grant, _period
    from kasumi.management.review import plan_review, review

    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        enable(app.config)
        n = record(admin.archive, "我最喜欢山地车", 2)
        j = admin.journal
        with j.db:
            j.db.execute("INSERT INTO memory_progress VALUES('123','g:g1',?)", (n,))
        plan = list(plan_review(j, n))
        assert len(plan) == 1
        _, reset, _ = _period(j, int(time.time()))
        grant = Grant("history", reset, USD // 10, 20)
        async with backend(lambda r: pytest.fail("must not send")) as rt:
            app.config.memory.observer.groups = []
            await review(j, rt, plan, grant)
            app.config.memory.observer.groups = ["g1"]
            admin.archive.clear(MEMBER)
            await review(j, rt, plan, grant)
        assert not j.db.execute("SELECT 1 FROM memory_spend").fetchone()


async def test_selected_history_includes_the_last_correction_and_explanation(tmp_path):
    from test_engine import GROUP

    from kasumi.management.review import plan_review

    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        enable(app.config)
        a = admin.archive
        previous = record(a, "我平时喝燕麦拿铁都点全糖", 2)
        meaning = record(a, "收摊时喊一声蓝灯落幕，表示排练结束", 2)
        record(a, "蓝灯落幕", 2, peer=GROUP)
        for i in range(20):
            record(a, f"我最喜欢冰茶的第{i}款", 3, index=f"tea{i}", peer=GROUP)
        latest = record(a, "从今天起我喝燕麦拿铁都要无糖，之前的全糖口味换掉了", 23)
        final = record(a, "散场！蓝灯落幕", 23, peer=GROUP)
        with a.db:
            a.db.execute("INSERT INTO memory_progress VALUES('123','g:g1',?)", (final,))
        plans = list(plan_review(admin.journal, final))
        assert any({previous, latest} <= p.ids for p in plans)
        assert any({meaning, final} <= p.ids for p in plans)
        assert len({n for p in plans for n in p.ids}) == sum(len(p.ids) for p in plans)
        assert all(len(p.ids) <= 32 for p in plans)


async def test_supplement_rechecks_after_network_and_keeps_charges_once(tmp_path):
    from kasumi.management.observer import Grant, _period
    from kasumi.management.review import plan_review, review

    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        enable(app.config)
        a = admin.archive
        n = record(a, "我最喜欢茉莉奶茶", 2)
        j = admin.journal
        with a.db:
            a.db.execute("INSERT INTO memory_progress VALUES('123','g:g1',?)", (n,))
        _, reset, _ = _period(j, int(time.time()))
        grant = Grant("history", reset, USD // 10, 20)
        planned = list(plan_review(j, n))

        async def handler(req):
            with a.db:
                a.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (n,))
            return result(item("饮料", "preference", "茉莉奶茶", n, subject=n))

        async with backend(handler) as rt:
            assert (await review(j, rt, planned, grant))["unavailable"] == 1
            assert (await review(j, rt, planned, grant))["already_attempted"] == 1
        assert not a.db.execute("SELECT 1 FROM memory_versions").fetchone()
        assert a.db.execute("SELECT count(*),sum(amount) FROM memory_spend").fetchone() == (
            1,
            80000,
        )


async def test_only_strip_a_verified_author_prefix_never_transfer_a_preference(tmp_path):
    from test_engine import GROUP

    from kasumi.management.observer import Grant, _period
    from kasumi.management.review import plan_review, review

    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        enable(app.config)
        a = admin.archive
        first = record(a, "我平时喝燕麦拿铁都点全糖", 2)
        nick = record(a, "大家以后叫我小岚就好", 3, peer=GROUP)
        newer = record(a, "从今天起我喝燕麦拿铁都要无糖，之前的全糖口味换掉了", 4)
        j = admin.journal
        with a.db:
            a.db.execute("INSERT INTO memory_progress VALUES('123','g:g1',?)", (newer,))
        _, reset, _ = _period(j, int(time.time()))
        grant = Grant("history", reset, USD // 10, 20)

        async def handler(req):
            return result(
                item("称呼错误", "preference", "P1 希望大家叫他小岚", nick, subject=nick),
                item("语气", "preference", "P2喜欢P1的语气", nick, subject=nick),
                item("称呼", "preference", "P2 希望大家叫自己小岚", nick, subject=nick),
                item(
                    "甜度", "preference", "P1 以前点全糖，现在改无糖", first, newer, subject=newer
                ),
            )

        async with backend(handler) as rt:
            await review(j, rt, plan_review(j, newer), grant)
        assert a.db.execute("SELECT detail FROM memory_versions ORDER BY id").fetchall() == [
            ("希望大家叫自己小岚",),
            ("以前点全糖，现在改无糖",),
        ]
