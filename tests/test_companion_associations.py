"""An idea can be an analogy. Its inspiration must still be revocable."""

import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_companion import OTHER, PRIVATE, A, B, exchange, history
from test_companion_feedback import USEFUL, proposal, reaction
from test_companion_ideas import LINE, draft, review
from test_companion_reflection import prime
from test_management import server

from kasumi.companion import context, ideas, intents, reflection, store

FREE = "我想把名字印成一张车票，背面画个节拍。"


def samples(j):
    return reflection.batch(j.db, j.cfg, "g:g1", int(time.time()))


@pytest.mark.parametrize("other", ["我想把伞带回家。", "我打算把伞带回家。"])
async def test_unrelated_sentence_starter_does_not_change_the_outcome(tmp_path, other):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        exchange(admin, legacy=True)
        exchange(admin, other, "好，路上小心。", legacy=True)
        j = prime(app, admin)
        rows = samples(j)
        assert await reflection.process(j, review(draft(id=1)), "g:g1", rows)
        assert j.db.execute("SELECT thought,prior FROM companion_ideas").fetchall() == [
            (LINE, None)
        ]


@pytest.mark.parametrize(
    ("seed", "spark", "expected"),
    [
        ("旧琴房", "给旧琴房起个名字", True),
        ("最后一拍", "我投最后一拍", True),
        ("旧琴房", "小屋尽头的邮筒", False),
        ("旧琴房", "我投最后一拍", True),
        ("教室", "我投最后一拍", False),
    ],
)
async def test_an_analogy_can_leave_the_original_words_behind(tmp_path, seed, spark, expected):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        exchange(admin, legacy=True)
        j = prime(app, admin)
        rows = samples(j)
        item = draft(id=1, thought=FREE, seed=seed, spark=spark, related_id=0)
        assert await reflection.process(j, review(item), "g:g1", rows)
        assert (FREE in context.hints(j.db, j.cfg, A, store.END, seed)) == expected
        for peer in (B, PRIVATE, OTHER):
            assert FREE not in context.hints(j.db, j.cfg, peer, store.END, seed)
        assert not j.db.execute("SELECT * FROM companion_findings").fetchall()
        assert not j.db.execute("SELECT * FROM companion_intents").fetchall()


@pytest.mark.parametrize("hide", [0, 1])
async def test_deliberate_association_keeps_both_same_author_references(tmp_path, hide):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        exchange(admin, "我在学做玉兰花书签", "花瓣可以压平保存。", legacy=True)
        exchange(admin, legacy=True)
        j = prime(app, admin)
        rows = samples(j)
        item = draft(
            id=2, related_id=1, spark="玉兰花书签", thought="要不把玉兰花书签做成一把琴键？"
        )
        assert await reflection.process(j, review(item), "g:g1", rows)
        assert j.db.execute("SELECT reply,prior FROM companion_ideas").fetchall() == [
            (rows[1].turn.reply, rows[0].turn.reply)
        ]
        with j.db:
            j.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (rows[hide].turn.cause,))
        assert not j.db.execute("SELECT * FROM companion_ideas").fetchall()


@pytest.mark.parametrize("other", [0, 2, 3, 7])
async def test_claimed_detail_from_a_missing_or_different_turn_is_not_evidence(tmp_path, other):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        exchange(admin, "我在学做玉兰花书签", "花瓣可以压平保存。", legacy=True)
        exchange(admin, legacy=True)
        exchange(admin, "去海边", "可以看日落", legacy=True)
        j = prime(app, admin)
        item = draft(
            id=2, related_id=other, spark="玉兰花书签", thought="要不把玉兰花书签放在旧琴房窗口？"
        )
        assert await reflection.process(j, review(item), "g:g1", samples(j))
        assert not j.db.execute("SELECT * FROM companion_ideas").fetchall()


@pytest.mark.parametrize(
    "words",
    [
        "那个门牌还可以用什么材料？",
        "谢谢你！",
        "旧琴房的照片我发了",
        "门牌换一个颜色呢？",
        "我算了下差不多够",
        "不是没兴趣，接着讲",
        "你说的活动取消了吗？",
    ],
)
async def test_an_ordinary_reply_is_neither_a_signal_nor_a_veto(tmp_path, words):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        _, receipt = exchange(admin, legacy=True)
        reaction(admin, receipt, words)
        j = prime(app, admin)
        rows = samples(j)
        assert await reflection.process(j, review(draft(id=1)), "g:g1", rows)
        assert not j.db.execute("SELECT * FROM companion_signals").fetchall()
        assert LINE in context.hints(j.db, j.cfg, A, store.END, "旧琴房")


@pytest.mark.parametrize("improve", [False, True])
async def test_followup_after_saving_does_not_discard_an_idea(tmp_path, improve):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        _, receipt = exchange(admin, legacy=True)
        support = reaction(admin, receipt, USEFUL)
        j = prime(app, admin)
        rows = samples(j)
        item = draft(id=1, kind="improve" if improve else "try")
        assert await reflection.process(j, review(item, items=[proposal()]), "g:g1", rows)
        for words in ("那还有什么材料可选？", "旧琴房的照片我发了"):
            n = reaction(admin, receipt, words)
            with j.db:
                intents.observe(j.db, A, n, words)
            assert ideas.choose(j.db, j.cfg, A, store.END, "旧琴房", int(time.time()))
        if improve:
            with j.db:
                j.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (support,))
            assert not j.db.execute("SELECT * FROM companion_ideas").fetchall()
        else:
            n = reaction(admin, receipt, "还是不聊了，别再说这个了")
            with j.db:
                intents.observe(j.db, A, n, "还是不聊了，别再说这个了")
            assert not ideas.choose(j.db, j.cfg, A, store.END, "旧琴房", int(time.time()))


async def test_a_refusal_by_quote_only_closes_the_intended_idea(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        _, first = exchange(admin, legacy=True)
        exchange(admin, "我在学做玉兰花书签", "花瓣可以压平保存。", legacy=True)
        j = prime(app, admin)
        rows = samples(j)
        second = draft(id=2, seed="玉兰花", thought="我好奇玉兰花做成剪影会怎样？")
        assert await reflection.process(j, review(draft(id=1), second), "g:g1", rows)
        n = reaction(admin, first, "别问了")
        with j.db:
            intents.observe(j.db, A, n, "别问了")
        assert [i.topic for i in ideas.pending(j.db, j.cfg, A, store.END, int(time.time()))] == [
            "玉兰花"
        ]


async def test_unrelated_classifier_phrase_does_not_count_as_a_borrowed_detail(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        exchange(admin, legacy=True)
        exchange(admin, "把烟花画成一张画", "可以做成一张海报。", legacy=True)
        j = prime(app, admin)
        item = draft(id=1, spark="给旧琴房起个名字", thought="我想把名字印成一张发光的车票。")
        assert await reflection.process(j, review(item), "g:g1", samples(j))
        assert item["thought"] in context.hints(j.db, j.cfg, A, store.END, "旧琴房")


@pytest.mark.parametrize(("words", "kept"), [("下一段呢？", True), ("我不想再聊这个了", False)])
async def test_quotation_arriving_during_review_does_not_approve_stale_feedback(
    tmp_path, words, kept
):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        _, receipt = exchange(admin, legacy=True)
        reaction(admin, receipt, USEFUL)
        j = prime(app, admin)

        async def observe(options):
            reaction(admin, receipt, words)
            return await review(draft(id=1), items=[proposal()]).observe(options)

        assert await reflection.process(j, SimpleNamespace(observe=observe), "g:g1", samples(j))
        assert bool(j.db.execute("select 1 from companion_ideas").fetchone()) is kept
        assert not j.db.execute("select * from companion_signals").fetchall()


async def test_secondary_source_can_be_declined_by_topic_after_saving(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        _, receipt = exchange(admin, "我去做玉兰花书签", "花瓣可以压平保存。", legacy=True)
        exchange(admin, legacy=True)
        j = prime(app, admin)
        item = draft(id=2, related_id=1, spark="玉兰花书签", thought="要不把玉兰花书签印在琴键上？")
        assert await reflection.process(j, review(item), "g:g1", samples(j))
        assert ideas.pending(j.db, j.cfg, A, store.END, int(time.time()))
        text = "别再提玉兰花书签了"
        n = reaction(admin, replace(receipt, index=""), text)
        with j.db:
            intents.observe(j.db, A, n, text)
        assert not ideas.pending(j.db, j.cfg, A, store.END, int(time.time()))


@pytest.mark.parametrize(("words", "kept"), [("我再找找照片", True), ("别再提了", False)])
async def test_a_late_quote_on_either_source_respects_its_meaning(tmp_path, words, kept):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        _, first = exchange(admin, "我去做玉兰花书签", "花瓣可以压平保存。", legacy=True)
        exchange(admin, legacy=True)
        j = prime(app, admin)
        item = draft(id=2, related_id=1, spark="玉兰花书签", thought="要不把玉兰花书签印在琴键上？")

        async def observe(options):
            reaction(admin, first, words)
            return await review(item).observe(options)

        assert await reflection.process(j, SimpleNamespace(observe=observe), "g:g1", samples(j))
        assert bool(j.db.execute("SELECT 1 FROM companion_ideas").fetchone()) is kept


async def test_withdrawal_of_spark_before_review_stops_the_idea(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        _, receipt = exchange(admin, legacy=True)
        reaction(admin, replace(receipt, index=""), "别再提最后一拍了")
        j = prime(app, admin)
        item = draft(id=1, spark="我投最后一拍", thought=FREE)
        assert await reflection.process(j, review(item), "g:g1", samples(j))
        assert not j.db.execute("SELECT 1 FROM companion_ideas").fetchone()
