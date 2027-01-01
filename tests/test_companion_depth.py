import json
import time
from types import SimpleNamespace

import pytest
from test_companion import OTHER, PRIVATE, A, B, exchange, history
from test_companion_reflection import body, fact, mock, prime
from test_management import server

from kasumi.companion import context, depth, reflection, store


def revised(**fields):
    return fact(
        id=2,
        excerpt="我这次改投慢半拍",
        insight=dict(reason="因为空一拍更有悬念", relation="revise", earlier="我投最后一拍")
        | fields,
    )


async def pair(admin, app):
    exchange(admin, legacy=True)
    exchange(
        admin, "给旧琴房的名字再投一次？", "我这次改投慢半拍，因为空一拍更有悬念。", legacy=True
    )
    j = prime(app, admin)
    return j, reflection.batch(j.db, j.cfg, "g:g1", int(time.time()))


async def test_reason_and_revision_are_visible_in_the_correct_temporal_scope(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        j, examples = await pair(admin, app)
        rows = json.loads(reflection.options(examples)["input"])
        assert rows[0]["prior"] is None
        assert rows[1]["prior"]["me"] == "我投最后一拍！"
        assert set(rows[1]["prior"]) == {"day", "heard", "me"}
        assert await reflection.process(j, mock(fact(), revised()), "g:g1", examples)
        before, after = (x.turn.reply for x in examples)
        ask = "旧琴房的名字后来为什么会改变呢"
        notes = context.hints(j.db, j.cfg, A, store.END, ask)
        assert "更早我说过「我投最后一拍」" in notes and "慢半拍" in notes and "悬念" in notes
        assert "最后一拍" not in context.hints(j.db, j.cfg, A, store.END, "旧琴房叫什么")
        assert "最后一拍" not in context.hints(j.db, j.cfg, A, store.END, ask, proactive=True)
        assert "慢半拍" not in context.hints(j.db, j.cfg, A, after, ask)
        assert not any(context.hints(j.db, j.cfg, p, store.END, ask) for p in (B, PRIVATE, OTHER))
        doc = context.pages(j.db, j.cfg)[store.room_id(A.bot, "g:g1")]["REFLECTIONS.md"]
        assert f"前次 #{before}" in doc and "悬念" in doc
        with j.db:
            j.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (before,))
        assert not j.db.execute("SELECT * FROM companion_depth").fetchall()
        assert "最后一拍" not in context.hints(j.db, j.cfg, A, store.END, ask)
        assert j.db.execute("SELECT reply FROM companion_findings").fetchall() == [(after,)]


async def test_made_up_explanation_never_replaces_a_valid_excerpt(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        j, examples = await pair(admin, app)
        change = revised(reason="因为我知道你住在琴房", earlier="我选海边")
        assert await reflection.process(j, mock(fact(), change), "g:g1", examples)
        assert not j.db.execute("SELECT * FROM companion_depth").fetchall()
        notes = context.hints(j.db, j.cfg, A, store.END, "旧琴房的名字")
        assert "慢半拍" in notes and "海边" not in notes and "住在" not in notes


async def test_prior_must_still_be_visible_when_the_model_returns(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        j, examples = await pair(admin, app)

        async def changed(options):
            with j.db:
                j.db.execute(
                    "UPDATE qq_history_meta SET hidden=1 WHERE n=?", (examples[0].turn.cause,)
                )
            return body(fact(), revised()), {"input_tokens": 150, "output_tokens": 50}

        assert await reflection.process(j, SimpleNamespace(observe=changed), "g:g1", examples)
        assert not j.db.execute("SELECT * FROM companion_findings").fetchall()
        assert j.db.execute("SELECT state FROM companion_reviews").fetchall() == [("skipped",)]


@pytest.mark.parametrize("peer", [B, PRIVATE, OTHER])
async def test_prior_cannot_cross_people_chats_or_unrelated_topics(tmp_path, peer):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        j = prime(app, admin)
        exchange(admin, peer=peer)
        exchange(admin, "露营带什么好", "我想带一把木吉他。")
        current = exchange(admin, "旧琴房改名了吗", "我投慢半拍！")
        assert depth.prior(j.db, j.cfg, current) is None


async def test_across_batches_with_topic_stop_and_no_model_ids(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        exchange(admin, legacy=True)
        j = prime(app, admin)
        samples = reflection.batch(j.db, j.cfg, "g:g1", int(time.time()))
        assert await reflection.process(j, mock(fact()), "g:g1", samples)
        new = exchange(admin, "旧琴房改名了吗", "我选树上。")
        assert depth.prior(j.db, j.cfg, new).reply == samples[0].turn.reply
        exchange(admin, "别再提这件事了", "好，我们不聊这个。")
        exchange(admin, "我们继续聊", "好呀。")
        latest = exchange(admin, "旧琴房改名了吗", "我想选云朵。")
        assert not depth.prior(j.db, j.cfg, latest)


async def test_renaming_same_room_can_change_both_the_proposal_and_the_extracted_topic(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        exchange(
            admin,
            "旧琴房准备给乐队排练，你想给旧琴房起什么名字？",
            "我投月光站台，因为排练时窗边能照进月亮。",
            legacy=True,
        )
        exchange(
            admin,
            "旧琴房的名字再选一次吧，新装了会响的风铃。",
            "我改主意了，想叫风铃站台，因为推门就有一声叮。",
            legacy=True,
        )
        j = prime(app, admin)
        batch = reflection.batch(j.db, j.cfg, "g:g1", int(time.time()))
        old = fact(topic="月光站台", excerpt="我投月光站台")
        note = fact(
            id=2,
            kind="reflection",
            topic="风铃站台",
            excerpt="我改主意了，想叫风铃站台",
            insight=dict(reason="因为推门就有一声叮", relation="revise", earlier="我投月光站台"),
        )
        assert await reflection.process(j, mock(old, note), "g:g1", batch)
        latest = context.hints(j.db, j.cfg, A, store.END, "旧琴房叫什么？")
        assert "风铃站台" in latest and "月光站台" not in latest
        why = context.hints(j.db, j.cfg, A, store.END, "旧琴房的名字为什么改了？")
        assert "月光站台" in why and "风铃站台" in why and "一声叮" in why
