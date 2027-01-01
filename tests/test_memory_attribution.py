"""A group joke can be part of the conversation without becoming a personal fact."""

import json
import time

import pytest
from test_discussions import lookup
from test_engine import GROUP
from test_management import server
from test_memory_library import path_for
from test_observations import enable, item, save
from test_recall import MEMBER, enabled

from kasumi.config import Management
from kasumi.core.conversation import Message, Peer
from kasumi.management import observer
from kasumi.management.library import refresh
from kasumi.management.observations import versions
from kasumi.management.portraits import statements


def line(a, peer, text, age, **kw):
    return a.capture(
        Message(
            peer,
            f"entry-{age}-{peer.user}",
            text,
            ambient=True,
            sender="小夏" if peer == MEMBER else "琴友",
            sent_at=int(time.time()) - age,
            **kw,
        )
    )


@pytest.mark.parametrize(
    "text",
    [
        "我喜欢你",
        "我很喜欢你呀！",
        "我喜欢她",
        "我讨厌他们",
        "我喜欢大家",
        "我喜欢这个",
        "我喜欢那张图",
        "我最喜欢你发的这个了",
        "我喜欢开会（反话）",
        "我喜欢加班，才怪。",
        "我喜欢熬夜，骗你的",
        "我喜欢罚站。[表情：狗头]",
        "我喜欢洗碗，开个玩笑",
        "我喜欢你们俩",
    ],
)
def test_do_not_convert_contextual_or_ironic_speech_into_preferences(text):
    assert not list(statements(text))


@pytest.mark.parametrize(
    "word", ["吉他", "他山之石", "这首歌15", "奶茶", "C++", "古典音乐", "模仿秀", "写台词"]
)
def test_keep_specific_interests(word):
    assert ("interest:" + word.casefold(), "喜欢" + word) in list(statements("我喜欢" + word))


async def test_even_a_repeat_without_first_person_is_not_a_personal_experience(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        send,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        a = admin.archive
        line(a, GROUP, "终于考过科目三啦", 60)
        n = line(a, MEMBER, "终于考过科目三啦", 54)
        await send("小夏最近怎么样", GROUP)
        p = app.model.prompts[-1]
        assert "考过科目三" not in p.context
        assert "考过科目三" not in await lookup(p.tools, "recent")
        assert "考过科目三" in a.search(GROUP, f"show {n}", read_only=True)


async def test_legacy_portrait_and_observer_recheck_the_same_conversation(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        send,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        a = admin.archive
        line(a, GROUP, "来看看这张图", 5000, index="photo")
        n = line(a, MEMBER, "我喜欢你", 4998, ref="photo", quote="[图片]")
        line(a, GROUP, "副团长？新称呼啊。其实我不怎么习惯被这样叫。再想想！", 4800)
        repeated = line(a, MEMBER, "其实我不怎么习惯被这样叫。", 4788)
        good = line(a, MEMBER, "我喜欢弹贝斯", 4500)
        batch = await observer._pending(admin.journal, "g:g1", int(time.time()))
        assert (
            "复读"
            in next(m for m in batch.data["messages"] if m["id"] == repeated)["context_check"]
        )
        with a.db:
            stamp = a.db.execute("select stamp from qq_history where n=?", (n,)).fetchone()[0]
            body = json.loads(
                a.db.execute(
                    "select body from qq_portraits where peer=?", (MEMBER.key,)
                ).fetchone()[0]
            )
            body["facts"]["interest:你"] = [stamp, n, "喜欢你"]
            a.db.execute(
                "update qq_portraits set body=? where peer=?", (json.dumps(body), MEMBER.key)
            )
            a.db.execute(
                """INSERT INTO memory_versions VALUES(1,'123','g:g1',1,'称谓','preference',
                '不习惯被叫副团长',?,?, '',?)""",
                (MEMBER.user, stamp, repeated),
            )
            a.db.execute("INSERT INTO memory_support VALUES(1,?)", (repeated,))
        for number in (n, repeated):
            with pytest.raises(ValueError):
                save(
                    admin, MEMBER, item("称谓", "preference", "喜欢某称谓", number, subject=number)
                )
        save(admin, MEMBER, item("乐器", "preference", "爱弹贝斯", good, subject=good))
        refresh(app.config)
        folder = path_for(app.config, admin, MEMBER)
        for name in ("PROFILE.md", "CURRENT.md", "TIMELINE.md"):
            page = (folder / name).read_text()
            assert "贝斯" in page and "喜欢你" not in page and "被叫副团长" not in page
        assert "喜欢你" not in a.portraits.command(MEMBER, "")
        assert "喜欢你" not in a.portraits.context(MEMBER)
        await send("分析一下小夏的画像", GROUP)
        p = app.model.prompts[-1]
        for text in (p.context, await lookup(p.tools, "timeline"), await lookup(p.tools, "recent")):
            assert "贝斯" in text
            assert all(w not in text for w in ("喜欢你", "被叫副团长", "被这样叫"))
        assert "我喜欢你" in a.search(GROUP, f"show {n}", read_only=True)
        assert "被这样叫" in a.search(GROUP, f"show {repeated}", read_only=True)


async def test_context_loop_checks_parent_of_parent_and_nearby_repetition_across_batches(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        _,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        a = admin.archive
        line(a, GROUP, "主角的台词是：我喜欢冬天吃冰棒。然后他跑了", 9000, index="start")
        parent = line(a, GROUP, "这句够离谱的", 8000, index="parent", ref="start")
        repeated = line(a, MEMBER, "我喜欢冬天吃冰棒", 6400, ref="parent")
        line(a, GROUP, "我喜欢薄荷糖", 6200)
        also = line(a, MEMBER, "我喜欢薄荷糖！", 6188)
        with a.db:
            a.db.execute("insert into memory_progress values('123','g:g1',?)", (parent,))
        batch = await observer._pending(admin.journal, "g:g1", int(time.time()))
        checks = {m["id"]: m.get("context_check", "") for m in batch.data["messages"]}
        assert "复读" in checks[repeated] and "复读" in checks[also]
        assert "琴友" not in str(batch.data) and MEMBER.user not in str(batch.data)
        for n in (repeated, also):
            with pytest.raises(ValueError):
                save(admin, MEMBER, item("吃的", "preference", "爱吃零食", n, subject=n))
        assert "薄荷糖" not in a.portraits.context(MEMBER)
        assert "冰棒" not in a.portraits.context(MEMBER)


async def test_followup_retraction_invalidates_old_inference_only_after_the_correction(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        _,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        a = admin.archive
        n = line(a, MEMBER, "我喜欢通宵写作业", 4000, index="claim")
        save(admin, MEMBER, item("作业", "preference", "喜欢通宵写作业", n, subject=n))
        line(a, GROUP, "开玩笑的", 3992)
        cutoff = line(a, MEMBER, "刚刚那句是反话，别当真", 3980, ref="claim")
        assert versions(a.db, MEMBER, cutoff, frozenset())
        assert not versions(a.db, MEMBER, cutoff + 1, frozenset())
        assert "通宵写作业" not in a.portraits.context(MEMBER)
        assert "通宵写作业" in a.portraits.speaker(MEMBER, reports_before=cutoff).text


async def test_repetition_is_room_local_and_independent_later_statement_still_counts(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        _,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        a = admin.archive
        line(a, GROUP, "我喜欢在公园拍鸟", 90000)
        line(a, Peer("123", "other", "g2"), "我喜欢在公园拍鸟", 5010)
        line(a, MEMBER, "我喜欢在公园拍鸟", 5004)
        n = line(a, MEMBER, "我喜欢在公园拍鸟", 5000)
        line(a, GROUP, "我喜欢在公园拍鸟", 4998)
        save(admin, MEMBER, item("拍鸟", "preference", "喜欢在公园拍鸟", n, subject=n))
        assert "在公园拍鸟" in a.portraits.context(MEMBER)


async def test_short_claim_in_a_copied_longer_sentence_and_ambiguous_replies(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        _,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        a = admin.archive
        line(a, GROUP, "我喜欢咖啡因含量低的饮料。", 4500)
        real = line(a, MEMBER, "我喜欢咖啡", 4490)
        save(admin, MEMBER, item("口味", "preference", "喜欢咖啡", real, subject=real))
        line(a, GROUP, "我喜欢吃蛋糕", 3900, index="same")
        line(a, Peer("123", "third", "g1"), "我喜欢听音乐", 3850, index="same")
        n = line(a, MEMBER, "我喜欢吃蛋糕", 3400, ref="same")
        save(admin, MEMBER, item("甜点", "preference", "喜欢吃蛋糕", n, subject=n))
        line(a, MEMBER, "开玩笑的", 3380, ref="unrelated")
        assert len(versions(a.db, MEMBER, n + 2, frozenset())) == 2
