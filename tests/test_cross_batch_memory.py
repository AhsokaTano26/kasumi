"""Response payloads must include the evidence the model needs across days."""

import json

from test_discussions import lookup
from test_engine import ALICE, GROUP
from test_management import server
from test_observations import enable, item
from test_observer_worker import backend, result, worker
from test_recall import MEMBER, enabled, record

from kasumi.config import Management
from kasumi.core.conversation import Peer


def cross_day(a):
    old = [
        record(a, "我今晚练了半小时单簧管", 1, index="old1"),
        record(a, "我跟你合一遍低声部吧", 1, peer=GROUP, sender="秋", ref="old1"),
        record(a, "收琴咯", 2),
        record(a, "我一直喜欢喝浅烘咖啡", 2),
    ]
    return old


def advance(a, last):
    with a.db:
        a.db.execute("INSERT OR REPLACE INTO memory_progress VALUES('123','g:g1',?)", (last,))


async def test_brings_back_unrecorded_evidence_after_restart_without_an_extra_call(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        enable(app.config)
        a = admin.archive
        old = cross_day(a)
        for i in range(156):
            n = record(a, "这边好热闹" + str(i), 3, index=f"noise{i}")
        advance(a, n)
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        enable(app.config)
        a = admin.archive
        new = [
            record(a, "单簧管练习继续，今天又过了一整首", 26, index="today"),
            record(a, "我帮你把低声部重新合上", 26, peer=GROUP, sender="秋", ref="today"),
            record(a, "又到散场了，收琴咯", 26, peer=GROUP, sender="秋"),
            record(a, "咖啡我改喝深烘了，不再喝浅烘", 26),
        ]
        batches = []

        async def handler(req):
            body = json.loads(req.content)
            data = json.loads(body["input"])
            batches.append(data)
            supported = {m["id"] for m in data["context"]}
            assert set(old) <= supported
            assert len(supported) <= 22
            assert set(new) == {m["id"] for m in data["messages"]}
            assert MEMBER.user not in body["input"] and "小夏" not in body["input"]
            assert all(
                w in body["instructions"]
                for w in ("interest", "phrase", "interaction", "preference")
            )
            people = {m["id"]: m["speaker"] for m in data["context"] + data["messages"]}
            assert people[old[0]] == people[new[0]] != people[new[1]] == people[old[1]]
            assert any(m.get("reply") == old[0] for m in data["context"])
            return result(
                item("单簧管", "interest", "持续练习单簧管", old[0], new[0], subject=new[0]),
                item("合奏", "interaction", "一起排练低声部", *old[:2], *new[:2]),
                item("收琴咯", "phrase", "表示结束排练", old[2], new[2]),
                item("咖啡", "preference", "现在改喝深烘", new[3], subject=new[3]),
            )

        async with backend(handler) as rt:
            assert await worker(admin, rt).step()
        assert len(batches) == 1
        assert a.db.execute("SELECT count(*) FROM memory_versions").fetchone() == (4,)
        await send("群里说收琴咯是什么意思", GROUP)
        p = app.model.prompts[-1]
        assert "表示结束排练" in p.context
        assert "现在改喝深烘" in await lookup(p.tools, "timeline name=小夏")


async def test_rereading_old_words_is_scoped_filtered_and_bounded(tmp_path):
    opts = enabled(profiles=True, model_search_groups=["g1", "g2"])
    async with server(tmp_path, Management(), history=opts) as (_, _, app, _, admin):
        enable(app.config)
        a = admin.archive
        no = Peer("123", "denied", "g1")
        app.config.access.ignored_users.append(no.user)
        secret = [
            record(a, "我喜欢旧相机", 1, peer=ALICE),
            record(a, "我喜欢旧相机", 1, peer=Peer("123", "guest", "g2")),
            record(a, "我最近在学旧相机修复", 2, peer=no),
            record(a, "我每天都在修复旧相机", 2),
            record(a, "我喜欢修复旧相机", 3),
            record(a, "我喜欢旧相机，密码在这里", 4),
        ]
        with a.db:
            a.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (secret[3],))
            a.db.execute("INSERT INTO memory_fallback VALUES(?)", (secret[4],))
        visible = record(a, "我每周在学旧相机修复", 4)
        advance(a, visible)
        fresh = record(a, "今天又去修复了旧相机", 38)

        async def handler(req):
            data = json.loads(json.loads(req.content)["input"])
            sources = {m["id"] for m in data["context"]}
            assert visible in sources
            assert not sources.intersection(secret)
            return result(
                item("旧相机", "interest", "继续修旧相机", secret[3], fresh, subject=fresh)
            )

        async with backend(handler) as rt:
            await worker(admin, rt).step()
        assert not a.db.execute("select 1 from memory_versions").fetchone()


async def test_preference_correction_supersedes_prior_even_if_model_omits_revision_id(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        enable(app.config)
        a = admin.archive
        n = record(a, "我喜欢拿铁半糖", 5)
        next_text = "我现在改喝无糖了"

        async def handler(req):
            msg = json.loads(json.loads(req.content)["input"])["messages"][0]
            if msg["id"] == n:
                return result(item("拿铁", "preference", "喜欢半糖拿铁", n, subject=n))
            return result(
                item("拿铁", "preference", "现在喝无糖拿铁", msg["id"], subject=msg["id"])
            )

        async with backend(handler) as rt:
            run = worker(admin, rt)
            await run.step()
            record(a, next_text, 19)
            await run.step()
        assert a.db.execute(
            "select count(distinct series),count(*) from memory_versions"
        ).fetchone() == (1, 2)
        await send("@小夏 喜欢什么咖啡", GROUP)
        p = app.model.prompts[-1]
        assert "现在喝无糖拿铁" in p.context and "喜欢半糖拿铁" not in p.context
        assert "已取代" in await lookup(p.tools, "timeline 拿铁")


async def test_first_note_may_correct_its_own_old_source_but_never_an_invented_version(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        enable(app.config)
        a = admin.archive
        prev = record(a, "我平时喝燕麦拿铁都点全糖", 14)
        advance(a, prev)
        now = record(a, "从今天起我喝燕麦拿铁都要无糖，之前的全糖口味换掉了", 35)

        async def handler(req):
            data = json.loads(json.loads(req.content)["input"])
            assert not data["current"] and prev in {m["id"] for m in data["context"]}
            return result(
                item(
                    "燕麦拿铁口味", "preference", "现在要无糖", prev, now, subject=now, revises=prev
                ),
                item("别的口味", "preference", "凭空改写", prev, now, subject=now, revises=946),
            )

        async with backend(handler) as rt:
            assert await worker(admin, rt).step()
        assert a.db.execute("select detail from memory_versions").fetchall() == [("现在要无糖",)]


def test_phrase_context_keeps_the_original_explanation():
    from kasumi.management.associations import suggest
    from kasumi.management.evidence import Source

    lines = [
        Source(1, "c", 86400, "我们说蓝灯落幕，表示今天排练结束", 0),
        Source(2, "d", 86400, "蓝灯落幕", 0),
        Source(3, "a", 12 * 86400, "蓝灯落幕", 0),
    ]
    assert any(c.kind == "phrase" and 1 in c.ids for c in suggest(lines, 2, group=True))
