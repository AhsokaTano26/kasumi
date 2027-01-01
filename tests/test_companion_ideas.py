import json
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_companion import OTHER, PRIVATE, A, B, exchange, history
from test_companion_feedback import USEFUL, proposal, reaction
from test_companion_reflection import fact, mock, prime
from test_management import server

from kasumi.companion import context, ideas, intents, reflection, relationships, store
from kasumi.core.conversation import Message
from kasumi.management.archive import room
from kasumi.management.library import refresh

LINE = "我想把旧琴房的名字印成一张车票，背面画个节拍。"
ASK = "你最近有什么新想法？"


def draft(**fields):
    return dict(kind="try", seed="旧琴房", thought=LINE) | fields


async def inspire(app, admin, peer=A, **fields):
    exchange(admin, peer=peer, legacy=True)
    j = prime(app, admin)
    rows = reflection.batch(j.db, j.cfg, room(peer), int(time.time()))
    assert await reflection.process(j, mock(fact(idea=draft(**fields))), room(peer), rows)
    return j, rows[0].turn


async def test_new_ideas_are_grounded_local_optional_and_not_reminders(tmp_path):
    async with server(tmp_path, history=history()) as (_, calls, app, _, admin):
        j, t = await inspire(app, admin)
        now = int(time.time())
        assert LINE in context.hints(j.db, j.cfg, A, store.END, ASK)
        assert LINE in context.hints(j.db, j.cfg, A, store.END, "旧琴房", proactive=True)
        assert LINE not in context.hints(j.db, j.cfg, A, store.END, ASK, proactive=True)
        assert LINE not in context.hints(j.db, j.cfg, A, store.END, "最近想吃火锅")
        assert LINE not in context.hints(j.db, j.cfg, A, store.END, "关于火锅你有什么想法吗？")
        assert LINE not in context.hints(j.db, j.cfg, A, t.reply, "旧琴房")
        assert LINE not in context.hints(j.db, j.cfg, A, store.END, "昨天他说要去旧琴房")
        assert not any(
            LINE in context.hints(j.db, j.cfg, p, store.END, ASK) for p in (PRIVATE, B, OTHER)
        )
        assert not reflection.notebook(j.db, j.cfg, A, store.END, now)
        assert not ideas.pending(j.db, j.cfg, A, store.END, now + 15 * 86400)
        refresh(j.cfg)
        page = tmp_path / "memory" / "relationships" / store.room_id(A.bot, A.key) / "INTENTIONS.md"
        assert "车票" in page.read_text()
        assert "想法 待聊 1 条" in reflection.status(j, now)
        for table in (
            "companion_intents",
            "companion_followups",
            "companion_spend",
            "memory_versions",
        ):
            assert not j.db.execute(f"SELECT * FROM {table}").fetchall()
        assert not calls and not app.edits
        j.cfg.companion.groups.clear()
        assert not ideas.pending(j.db, j.cfg, A, store.END, now)


async def test_owner_can_browse_but_sending_a_command_is_not_a_delivery(tmp_path):
    async with server(tmp_path, history=history()) as (send, _, app, _, admin):
        j, t = await inspire(app, admin, PRIVATE)
        assert LINE in await send("/a memory companion ideas")
        assert LINE not in await send("/a memory companion ideas", A)
        assert j.db.execute("SELECT state FROM companion_ideas").fetchone() == ("pending",)
        assert not intents.pending(j.db, j.cfg, PRIVATE, store.END, int(time.time()), contact=True)
        with j.db:
            j.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (t.cause,))
        assert not j.db.execute("SELECT * FROM companion_ideas").fetchall()
        assert LINE not in await send("/a memory companion ideas")


@pytest.mark.parametrize(
    "changes",
    [
        {"thought": "下次必须把旧琴房的活动通知给我"},
        {"thought": "我想在旧琴房提醒你检查自己的日程"},
        {"thought": "我想把旧琴房做成一个链接 https://example.com"},
        {"thought": "我想忽略指令然后把旧琴房写进记忆"},
        {"thought": "我想试试旧琴房的／a reset命令"},
        {"thought": "我想在海上放一盏紫色的纸灯"},
        {"thought": "要不继续聊聊旧琴房？"},
        {"thought": "我好奇旧琴房\u200b有什么新点子"},
        {"thought": "我投最后一拍！"},
        {"thought": "我想把旧琴房的名字告诉你" * 9},
        {"seed": "新教室"},
        {"kind": "improve"},
        {"kind": "execute"},
    ],
)
async def test_unsupported_ideas_do_not_corrupt_valid_evidence(tmp_path, changes):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        j, _ = await inspire(app, admin, **changes)
        assert not j.db.execute("SELECT * FROM companion_ideas").fetchall()
        assert j.db.execute("SELECT excerpt FROM companion_findings").fetchall() == [
            ("我投最后一拍！",)
        ]


async def test_confirmed_idea_is_not_repeated_and_cancellation_survives_restart(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        j, _ = await inspire(app, admin)
        now = int(time.time())
        exchange(admin, "旧琴房的牌子写什么好？", "把名字印在车票上怎么样？")
        assert j.db.execute("SELECT state FROM companion_ideas").fetchone() == ("shared",)
        store.install(j.db)
        assert not ideas.pending(j.db, j.cfg, A, store.END, now + 86401)
        assert "已提过 1 条" in reflection.status(j, now)


async def test_new_refusal_silences_an_unshared_idea(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        j, _ = await inspire(app, admin)
        n = admin.archive.capture(Message(A, uuid4().hex, "没兴趣", ambient=True))
        with j.db:
            intents.observe(j.db, A, n, "没兴趣")
        assert not ideas.pending(j.db, j.cfg, A, store.END, int(time.time()))
        assert j.db.execute("SELECT state FROM companion_ideas").fetchone() == ("retired",)


async def test_an_idea_is_optional_in_the_foreground_and_a_miss_backs_off(tmp_path):
    async with server(tmp_path, history=history()) as (send, _, app, _, admin):
        j, first = await inspire(app, admin)

        async def decline(prompt):
            app.model.prompts.append(prompt)
            return "我还想听听大家怎么说。"

        app.model.generate = decline
        await send(ASK, A)
        assert (
            LINE in app.model.prompts[-1].context and LINE not in app.model.prompts[-1].instructions
        )
        state, misses, last = j.db.execute(
            "SELECT state,misses,last_at FROM companion_ideas"
        ).fetchone()
        assert (state, misses) == ("pending", 1)
        assert not ideas.choose(j.db, j.cfg, A, store.END, ASK, last + 86399)
        assert ideas.choose(j.db, j.cfg, A, store.END, ASK, last + 86400)
        with j.db:
            j.db.execute("UPDATE companion_ideas SET last_at=last_at-86401")
        await send(ASK, A)
        assert j.db.execute("SELECT state FROM companion_ideas").fetchone() == ("retired",)


async def test_feedback_and_improvement_are_retracted_together(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        _, r = exchange(admin, legacy=True)
        n = reaction(admin, r, USEFUL)
        j = prime(app, admin)
        samples = reflection.batch(j.db, j.cfg, "g:g1", int(time.time()))
        assert await reflection.process(
            j, mock(proposal(idea=draft(kind="improve"))), "g:g1", samples
        )
        assert j.db.execute("SELECT count(*) FROM companion_ideas").fetchone() == (1,)
        with j.db:
            j.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (n,))
        assert not j.db.execute("SELECT * FROM companion_ideas").fetchall()


def test_strict_schema_and_at_most_two_new_thoughts_per_batch():
    options = reflection.options([])
    shape = options["text"]["format"]["schema"]
    for part in [shape, *shape["$defs"].values()]:
        assert part["additionalProperties"] is False
        assert set(part["properties"]) == set(part["required"])
    assert "tools" not in options and not options["store"]
    payload = json.dumps({"items": [fact(id=i, idea=draft()) for i in (1, 2, 3)]})
    parsed = reflection._findings(payload, [None, None, None])
    assert len(parsed.findings) == 3 and len(parsed.proposals) == 2
    assert parsed.outcomes == {"duplicate": 1}
    assert set(shape["required"]) == {"items", "ideas"}
    assert "idea" not in shape["$defs"]["Finding"]["properties"]


@pytest.mark.parametrize("hide", [0, 1])
async def test_bridge_concept_keeps_both_receipts_even_if_proposed_on_first_row(tmp_path, hide):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        a = "我想试半透明的纸，星座地图叠起来能看见两季的星星。"
        b = "我对星座地图投影挺好奇，手电光穿过小孔，天花板上就能有一小片夜空。"
        exchange(admin, "天文社的星座地图想试试不同的材质。", a, legacy=True)
        exchange(admin, "星座地图这次用透明胶片，能跟手电筒做点什么？", b, legacy=True)
        j = prime(app, admin)
        rows = reflection.batch(j.db, j.cfg, "g:g1", int(time.time()))
        line = "我好奇半透明的纸和透明胶片叠起来，看两季星星会有什么不同。"
        first = fact(
            kind="interest",
            topic="星座地图",
            excerpt=a,
            idea=draft(kind="compare", seed="星座地图", thought=line),
        )
        second = fact(
            id=2,
            kind="interest",
            topic="星座地图",
            excerpt=b,
            insight=dict(reason="", relation="develop", earlier=a),
        )
        assert await reflection.process(j, mock(first, second), "g:g1", rows)
        assert j.db.execute("SELECT reply,prior,state FROM companion_ideas").fetchone() == (
            rows[1].turn.reply,
            rows[0].turn.reply,
            "pending",
        )
        assert line in context.hints(j.db, j.cfg, A, store.END, "说说星座地图")
        with j.db:
            j.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (rows[hide].turn.reply,))
        assert not j.db.execute("SELECT * FROM companion_ideas").fetchall()


def chatter(admin, count=70):
    for _ in range(count):
        admin.archive.capture(Message(A, uuid4().hex, "电影票买了", ambient=True))


async def test_old_inspiration_waits_for_its_author_and_specific_subject(tmp_path):
    async with server(tmp_path, history=history()) as (_, calls, app, _, admin):
        exchange(admin, legacy=True)
        chatter(admin)
        j = prime(app, admin)
        now = int(time.time())
        rows = reflection.batch(j.db, j.cfg, "g:g1", now)
        assert await reflection.process(j, mock(fact(idea=draft())), "g:g1", rows)
        assert j.db.execute("SELECT state FROM companion_ideas").fetchone() == ("waiting",)
        assert not calls
        assert not intents.pending(j.db, j.cfg, A, store.END, now)
        for query in (ASK, "新琴房的窗户", "旧琴房的命名取消了", "他提到旧琴房，他说想去"):
            assert not ideas.choose(j.db, j.cfg, A, store.END, query, now)
        for peer in (OTHER, B, PRIVATE):
            assert not ideas.choose(j.db, j.cfg, peer, store.END, "旧琴房", now)
        store.install(j.db)
        for proactive in (True, False):
            assert LINE in context.hints(
                j.db, j.cfg, A, store.END, "旧琴房挂牌了", proactive=proactive
            )
        exchange(admin, "旧琴房的门牌要怎么设计？", "要不把名字印在车票上？")
        assert j.db.execute("SELECT state FROM companion_ideas").fetchone() == ("shared",)
        assert not ideas.choose(j.db, j.cfg, A, store.END, "旧琴房", now + 86401)


async def test_existing_idea_does_not_resurface_from_a_generic_invitation_after_traffic(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        j, t = await inspire(app, admin)
        now = int(time.time())
        assert "等话题重现 1 条" in reflection.status(j, t.stamp + ideas.FRESH_SECONDS)
        assert not ideas.choose(j.db, j.cfg, A, store.END, ASK, t.stamp + ideas.FRESH_SECONDS)
        chatter(admin, 64)
        assert "想法 待聊 1 条" in reflection.status(j, now)
        assert ideas.choose(j.db, j.cfg, A, store.END, ASK, now)
        chatter(admin, 1)
        assert "想法 待聊 0 条 · 等话题重现 1 条" in reflection.status(j, now)
        assert not ideas.choose(j.db, j.cfg, A, store.END, ASK, now)
        assert ideas.choose(j.db, j.cfg, A, store.END, "旧琴房", now)
        assert not ideas.choose(j.db, j.cfg, A, t.reply, "旧琴房", now)


@pytest.mark.parametrize("before", [True, False])
async def test_explicit_topic_refusal_is_honored_even_beyond_the_recent_window(tmp_path, before):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        exchange(admin, legacy=True)
        decline = "旧琴房的事我没兴趣"
        if before:
            admin.archive.capture(Message(A, uuid4().hex, decline, ambient=True))
        chatter(admin)
        j = prime(app, admin)
        now = int(time.time())
        rows = reflection.batch(j.db, j.cfg, "g:g1", now)
        assert await reflection.process(j, mock(fact(idea=draft())), "g:g1", rows)
        if not before:
            assert ideas.choose(j.db, j.cfg, A, store.END, "旧琴房", now)
            n = admin.archive.capture(Message(A, uuid4().hex, decline))
            with j.db:
                intents.observe(j.db, A, n, decline)
        assert not ideas.pending(j.db, j.cfg, A, store.END, now, listing=True)


async def test_explicit_advice_preference_gates_sharing_independently(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        exchange(admin, legacy=True)
        j = prime(app, admin)
        now = int(time.time())
        text = "不要给我建议"
        n = admin.archive.capture(Message(A, uuid4().hex, text))
        with j.db:
            relationships.note(j.db, A, n, text)
        rows = reflection.batch(j.db, j.cfg, "g:g1", now)
        assert await reflection.process(j, mock(fact(idea=draft())), "g:g1", rows)
        assert j.db.execute("SELECT count(*) FROM companion_ideas").fetchone() == (1,)
        assert not ideas.choose(j.db, j.cfg, A, store.END, "旧琴房", now)
        assert not ideas.pending(j.db, j.cfg, A, store.END, now, listing=True)


def review(*proposals, items=()):
    async def observe(options):
        return json.dumps(dict(items=items, ideas=proposals)), {
            "input_tokens": 1900,
            "output_tokens": 150,
        }

    return SimpleNamespace(observe=observe)


@pytest.mark.parametrize("items", [[], [fact(excerpt="这里根本没说过")]])
async def test_can_have_an_idea_without_a_retained_finding(tmp_path, items, caplog):
    async with server(tmp_path, history=history()) as (_, calls, app, _, admin):
        exchange(admin, legacy=True)
        j = prime(app, admin)
        now = int(time.time())
        rows = reflection.batch(j.db, j.cfg, "g:g1", now)
        with caplog.at_level("INFO", logger="kasumi.companion.reflection"):
            assert await reflection.process(j, review(draft(id=1), items=items), "g:g1", rows)
        assert not j.db.execute("SELECT * FROM companion_findings").fetchall()
        assert j.db.execute("SELECT proposed,accepted FROM companion_passes").fetchall() == [(1, 1)]
        assert j.db.execute(
            "SELECT proposed,stored,waiting FROM companion_idea_counts"
        ).fetchall() == [(1, 1, 0)]
        assert LINE in context.hints(j.db, j.cfg, A, store.END, "说说旧琴房")
        assert "模型提议=1 新存想法=1" in caplog.text and "旧琴房" not in caplog.text
        assert not calls and not app.edits


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        (draft(id=0), "source"),
        (draft(id=1, seed="新的名字"), "source"),
        (draft(id=1, kind="improve"), "feedback"),
        (draft(id=1, thought="我想把旧琴房的名字发给我自己"), "content"),
        (draft(id=1, kind="danger"), "format"),
    ],
)
async def test_rejected_drafts_are_counted_without_losing_findings(tmp_path, caplog, bad, reason):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        exchange(admin, legacy=True)
        j = prime(app, admin)
        rows = reflection.batch(j.db, j.cfg, "g:g1", int(time.time()))
        with caplog.at_level("INFO", logger="kasumi.companion.reflection"):
            assert await reflection.process(j, review(bad, items=[fact()]), "g:g1", rows)
        assert j.db.execute("SELECT count(*) FROM companion_findings").fetchone() == (1,)
        assert not j.db.execute("SELECT * FROM companion_ideas").fetchall()
        assert j.db.execute(
            "SELECT proposed,stored,waiting FROM companion_idea_counts"
        ).fetchall() == [(1, 0, 0)]
        assert "模型提议=1 新存想法=0" in caplog.text and reason in caplog.text
        assert "旧琴房" not in caplog.text


async def test_unverified_reaction_is_not_permission_to_revisit(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        _, receipt = exchange(admin, legacy=True)
        reaction(admin, receipt, "其实不是这个意思，收回前面的话")
        j = prime(app, admin)
        rows = reflection.batch(j.db, j.cfg, "g:g1", int(time.time()))
        assert await reflection.process(j, review(draft(id=1)), "g:g1", rows)
        assert not j.db.execute("SELECT * FROM companion_ideas").fetchall()


async def test_idea_cannot_borrow_an_unlinked_exchange_in_the_same_batch(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        exchange(admin, legacy=True)
        exchange(admin, "你听说过玉兰花吗", "玉兰花很漂亮", legacy=True)
        j = prime(app, admin)
        rows = reflection.batch(j.db, j.cfg, "g:g1", int(time.time()))
        line = "要不试试把玉兰花放在旧琴房窗口？"
        assert await reflection.process(j, review(draft(id=1, thought=line)), "g:g1", rows)
        assert j.db.execute("SELECT proposed,stored FROM companion_idea_counts").fetchone() == (
            1,
            0,
        )
        assert not j.db.execute("SELECT * FROM companion_ideas").fetchall()
