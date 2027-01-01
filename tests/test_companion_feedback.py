import json
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_companion import OTHER, PRIVATE, A, B, exchange, history
from test_companion_reflection import fact, mock, prime
from test_management import server

from kasumi.companion import context, feedback, reflection, store
from kasumi.companion import review_passes as passes
from kasumi.core.conversation import Message
from kasumi.management import observer

USEFUL = "你拿夜车比节拍，我一下就跟上了"


def reaction(admin, r, text, peer=A, *, ambient=False):
    return admin.archive.capture(Message(peer, uuid4().hex, text, ref=r.index, ambient=ambient))


def proposal(text=USEFUL, lesson="example", effect="helped", **fields):
    return fact(
        **(
            dict(
                kind="reflection",
                lesson=lesson,
                evidence=dict(source="feedback", quote=text, effect=effect),
            )
            | fields
        )
    )


async def test_semantic_feedback_without_any_literal_trigger_and_same_author_only(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        _, r = exchange(admin, legacy=True)
        reaction(admin, r, "我没听懂，再说一次")
        reaction(admin, r, "别人的意见先不管", B)
        n = reaction(admin, r, USEFUL, ambient=True)
        j = prime(app, admin)
        batch = reflection.batch(j.db, j.cfg, "g:g1", int(time.time()))
        submitted = json.loads(reflection.options(batch)["input"])[0]
        assert submitted["earlier_reactions"] == ["我没听懂，再说一次"]
        assert submitted["feedback"] == USEFUL
        assert await reflection.process(j, mock(proposal()), "g:g1", batch)
        assert j.db.execute("SELECT lesson,support,effect FROM companion_signals").fetchall() == [
            ("example", n, "helped")
        ]
        for p in (PRIVATE, OTHER, B):
            assert not context.hints(j.db, j.cfg, p, store.END, "旧琴房")
        assert "具体例子" not in context.hints(j.db, j.cfg, A, n, "旧琴房")
        assert "具体例子" in context.hints(j.db, j.cfg, A, n + 1, "旧琴房")
        assert "具体例子" not in context.hints(j.db, j.cfg, A, n + 1, "星空")
        reaction(admin, r, "其实我刚才看错了")
        assert not j.db.execute("SELECT * FROM companion_signals").fetchone()


@pytest.mark.parametrize(
    ("words", "quote"),
    [
        ("你没有搞错，是我弄错了", "你没有搞错"),
        ("我没说你太长了", "你太长了"),
        ("谢谢你！", "谢谢你"),
        ("我这句是反话，真有用", "真有用"),
        ("朋友说他都看不懂", "看不懂"),
        ("其实讲到后面我跟不上", "你弄错了"),
        ("密码输错了", "输错了"),
        ("他说这次你举的例子很好", "例子很好"),
    ],
)
async def test_negative_controls_do_not_invent_feedback_or_discard_independent_opinion(
    tmp_path, words, quote
):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        _, r = exchange(admin, legacy=True)
        reaction(admin, r, words)
        j = prime(app, admin)
        batch = reflection.batch(j.db, j.cfg, "g:g1", int(time.time()))
        assert await reflection.process(j, mock(proposal(quote, kind="opinion")), "g:g1", batch)
        assert not j.db.execute("SELECT * FROM companion_signals").fetchone()
        assert j.db.execute("SELECT excerpt, lesson FROM companion_findings").fetchone() == (
            "我投最后一拍！",
            "none",
        )


async def test_most_recent_reaction_wins_and_repeating_independent_feedback_generalizes(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        for _ in range(3):
            _, r = exchange(admin, legacy=True)
            reaction(admin, r, USEFUL)
        reaction(admin, r, "算了，我刚才看错了")
        j = prime(app, admin)
        batch = reflection.batch(j.db, j.cfg, "g:g1", int(time.time()))
        replies = [proposal(id=i) for i in (1, 2, 3)]
        assert await reflection.process(j, mock(*replies), "g:g1", batch)
        rows = j.db.execute("SELECT support FROM companion_signals").fetchall()
        assert len(rows) == 2
        assert "多次反馈" in context.hints(j.db, j.cfg, A, store.END, "说说露营")
        assert "多次反馈" not in context.hints(
            j.db, j.cfg, A, store.END, "说说露营", proactive=True
        )
        with j.db:
            j.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", rows[0])
        assert "多次反馈" not in context.hints(j.db, j.cfg, A, store.END, "说说露营")


async def test_explains_improvement_only_when_asked_and_only_to_the_speaker(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        for words in ("能不能像讲故事一样，拿个具体东西打个比方", USEFUL):
            _, r = exchange(admin, legacy=True)
            reaction(admin, r, words)
        j = prime(app, admin)
        samples = reflection.batch(j.db, j.cfg, "g:g1", int(time.time()))
        assert await reflection.process(
            j, mock(proposal(samples[0].feedback, effect="adjust"), proposal(id=2)), "g:g1", samples
        )
        q = "你最近有什么反思？"
        reply = context.hints(j.db, j.cfg, A, store.END, q)
        assert USEFUL in reply and "后来得到了肯定" in reply
        assert USEFUL not in context.hints(j.db, j.cfg, A, store.END, q, proactive=True)
        assert USEFUL not in context.hints(j.db, j.cfg, B, store.END, q)
        assert USEFUL not in context.hints(j.db, j.cfg, A, store.END, "旧琴房叫什么")


async def test_ambiguous_receipt_or_wrong_author_never_counts(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        _, r = exchange(admin, legacy=True)
        msg, _ = exchange(admin, peer=B, legacy=True)
        admin.archive.delivered(msg, "这里故意重复了序号", r)
        reaction(admin, r, USEFUL)
        j = prime(app, admin)
        batch = reflection.batch(j.db, j.cfg, "g:g1", int(time.time()))
        assert all(not item.replies for item in batch)


async def test_style_expires_without_resurrecting_a_corrected_statement(tmp_path, monkeypatch):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        _, r = exchange(admin, legacy=True)
        reaction(admin, r, "琴房的名字根本不是那一个")
        j = prime(app, admin)
        now = int(time.time())
        samples = reflection.batch(j.db, j.cfg, "g:g1", now)
        finding = proposal(samples[0].feedback, lesson="verify", effect="adjust", kind="opinion")
        assert await reflection.process(j, mock(finding), "g:g1", samples)
        assert "先核实" in context.hints(j.db, j.cfg, A, store.END, "旧琴房叫什么")
        monkeypatch.setattr(context, "time", SimpleNamespace(time=lambda: now + 31 * 86400))
        answer = context.hints(j.db, j.cfg, A, store.END, "旧琴房叫什么")
        assert "先核实" not in answer and "最后一拍" not in answer


async def test_direct_preference_at_start_of_next_turn_does_not_count_same_quote_twice(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        for _ in range(2):
            exchange(admin, legacy=True)
        j = prime(app, admin)
        now = int(time.time())
        samples = reflection.batch(j.db, j.cfg, "g:g1", now)
        assert await reflection.process(j, mock(), "g:g1", samples)
        with j.db:
            for sample in samples:
                feedback.save(
                    j.db,
                    sample.turn.reply,
                    samples[-1].turn.cause,
                    "旧琴房",
                    "concise",
                    feedback.Evidence(source="heard", quote="旧琴房", effect="adjust"),
                )
        assert "多次反馈" not in context.hints(j.db, j.cfg, A, store.END, "去露营")


async def test_new_quoted_feedback_after_first_review_gets_one_extra_pass(tmp_path, monkeypatch):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        j = prime(app, admin)
        msg, r = exchange(admin, legacy=True)
        t = store.delivered(j.db, j.cfg, msg, r)
        after = t.stamp + feedback.WINDOW
        first = reflection.batch(j.db, j.cfg, "g:g1", after)
        assert await reflection.process(j, mock(fact()), "g:g1", first)
        reaction(admin, r, USEFUL, B)
        assert not reflection.batch(j.db, j.cfg, "g:g1", after, passes.LATE)
        reaction(admin, r, USEFUL)
        assert not reflection.batch(j.db, j.cfg, "g:g1", after - 1, passes.LATE)
        late = reflection.batch(j.db, j.cfg, "g:g1", after, passes.LATE)
        assert len(late) == 1
        clock = SimpleNamespace(time=lambda: after)
        monkeypatch.setattr(reflection, "time", clock)
        monkeypatch.setattr(observer, "time", clock)
        assert await reflection.Worker().step(j, mock(proposal(next="follow")))
        assert not await reflection.process(j, mock(proposal()), "g:g1", late, passes.LATE)
        assert not reflection.batch(j.db, j.cfg, "g:g1", after, passes.LATE)
        assert j.db.execute("SELECT count(*) FROM companion_signals").fetchone() == (1,)
        assert j.db.execute("SELECT count(*) FROM companion_findings").fetchone() == (1,)
        assert j.db.execute("SELECT count(*) FROM companion_intents").fetchone() == (0,)
        assert j.db.execute("SELECT count(*) FROM memory_spend").fetchone() == (2,)
        assert not j.db.execute("PRAGMA foreign_key_check").fetchall()
