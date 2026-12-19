"""Evidence, attribution, revisions and retrieval for long-running conversations."""

import pytest
from test_discussions import lookup
from test_engine import GROUP
from test_management import server
from test_observations import enable, item, save
from test_recall import MEMBER, enabled, record

from kasumi.config import Management
from kasumi.core.conversation import Peer
from kasumi.management.observations import Observation, versions


def duet(a, peer=GROUP, *, same_day=False, linked=True):
    day = 10 if same_day else 23
    return [
        record(a, "我来整理鼓谱", 10, index="p1"),
        record(a, "好的我来试鼓点", 10, peer=peer, sender="小秋", ref="p1" if linked else ""),
        record(a, "新的鼓谱整理好啦", day, index="p2"),
        record(
            a, "我试完鼓谱了，没问题", day, peer=peer, sender="小秋", ref="p2" if linked else ""
        ),
    ]


async def test_verified_interactions_readable_by_either_side_and_erased_on_clear(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        enable(app.config)
        ids = duet(admin.archive)
        save(admin, GROUP, item("编曲", "interaction", "两人多次合作校对鼓谱", *ids))
        await send("我平时跟谁合作编曲？", GROUP)
        p = app.model.prompts[-1]
        assert "两人多次合作校对鼓谱" in p.context and "小夏" in p.context
        assert "群内互动" in p.context and "当前发言者" in p.context
        for q in ("timeline from=me", "timeline name=小夏", "timeline name=小秋"):
            assert "合作校对鼓谱" in await lookup(p.tools, q)
        assert MEMBER.user not in p.context and GROUP.user not in p.context
        await send("我和谁一起校对鼓谱？", MEMBER)
        assert "小秋" in app.model.prompts[-1].context
        await send("你好呀", Peer("123", "friend", "g1"))
        assert "合作校对鼓谱" not in app.model.prompts[-1].context
        app.config.access.ignored_users.append(MEMBER.user)
        assert "合作校对鼓谱" not in await lookup(p.tools, "timeline")
        app.config.access.ignored_users.clear()
        admin.archive.clear(MEMBER)
        assert not admin.archive.db.execute("select 1 from memory_traits").fetchone()
        assert not admin.archive.db.execute("select 1 from memory_versions").fetchone()


@pytest.mark.parametrize("case", ["unlinked", "same_day", "ambiguous", "third_person", "intimacy"])
async def test_contacts_require_unambiguous_repeated_replies_not_a_personal_inference(
    tmp_path, case
):
    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        enable(app.config)
        a = admin.archive
        if case == "ambiguous":
            record(a, "另一个索引冲突的原作者", 9, peer=Peer("123", "zzz", "g1"), index="p1")
        ids = duet(a, same_day=case == "same_day", linked=case != "unlinked")
        if case == "third_person":
            ids.append(record(a, "我也想合作", 25, peer=Peer("123", "new", "g1")))
        detail = "他们是情侣" if case == "intimacy" else "一起校对鼓谱"
        note = item("鼓谱", "interaction", detail, *ids)
        Observation.model_validate(note)
        with pytest.raises(ValueError):
            save(admin, MEMBER, note)


async def test_people_and_phrases_have_separate_evidence_rules(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        enable(app.config)
        a = admin.archive
        one = record(a, "收琴咯，我又练了指弹", 10)
        same_day = record(a, "收琴咯，我在练指弹", 10)
        more = record(a, "收琴咯，今天继续练指弹", 25)
        guest = record(a, "收琴咯，大家走吧", 26, peer=GROUP)
        quote = record(a, "他说我喜欢喝甜咖啡", 27)
        joke = record(a, "开玩笑的，我最喜欢通宵", 28)
        for state, refs in [
            ("interest", [one, same_day]),
            ("interest", [one, guest]),
            ("pattern", [one, guest]),
            ("phrase", [one, more]),
            ("phrase", [one, same_day]),
            ("preference", [quote]),
            ("preference", [joke]),
        ]:
            with pytest.raises(ValueError):
                save(
                    admin,
                    MEMBER,
                    item(
                        "收琴咯",
                        state,
                        "不应写入",
                        *refs,
                        subject=0 if state == "phrase" else one if one in refs else refs[0],
                    ),
                )
        with pytest.raises(ValueError):
            save(admin, MEMBER, item("没有说过的话", "phrase", "凭空猜测", one, guest))
        save(admin, MEMBER, item("收琴咯", "phrase", "本群用来表示活动结束", one, guest))
        save(admin, MEMBER, item("指弹", "interest", "持续练习指弹", one, more, subject=more))
        visible = versions(a.db, MEMBER, quote + 1, frozenset())
        assert {v.state for v in visible} == {"interest", "phrase"}
        # Old releases must still be able to read and roll back this database.
        assert a.db.execute("SELECT DISTINCT state FROM memory_versions").fetchall() == [
            ("pattern",)
        ]


async def test_a_revision_timestamp_alone_cannot_supply_a_second_day(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        enable(app.config)
        a = admin.archive
        n = record(a, "我经常练习指弹", 10)
        old = save(admin, MEMBER, item("指弹", "event", "准备练习指弹", n, subject=n))
        single = record(a, "今天练习指弹", 32)
        with pytest.raises(ValueError):
            save(
                admin,
                MEMBER,
                item("指弹", "pattern", "经常练习指弹", single, subject=single, revises=old),
                offered=[old],
            )


async def test_old_interest_and_group_saying_surface_on_relevant_questions(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        enable(app.config)
        a = admin.archive
        x = record(a, "我每天练一会双簧管，散场就说折星星", 10)
        y = record(a, "今天又练了一小时双簧管", 21)
        z = record(a, "准备折星星了", 32, peer=GROUP, sender="小秋")
        save(admin, MEMBER, item("双簧管", "interest", "多次练习管乐", x, y, subject=x))
        save(admin, MEMBER, item("折星星", "phrase", "散场时常用的说法", x, z))
        for n in range(92):
            source = record(a, f"最近没完成的事项{n}", 45, index=f"c{n}")
            save(admin, MEMBER, item(f"任务{n}", "open", "仍未完成", source))
        await send("@小夏 平时都有哪些爱好", GROUP)
        p = app.model.prompts[-1]
        assert "多次练习管乐" in p.context
        assert "散场时常用" not in p.context
        await send("本群有哪些常用的梗呀", GROUP)
        p = app.model.prompts[-1]
        assert "散场时常用" in p.context
        assert "多次练习管乐" not in p.context
        assert len(p.context) < 2120
        await send("你好~", GROUP)
        assert "散场时常用" not in app.model.prompts[-1].context


async def test_public_collaborations_are_retrievable_on_a_group_question_only(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        enable(app.config)
        a = admin.archive
        ids = duet(a)
        save(admin, GROUP, item("鼓谱", "interaction", "一起校对鼓谱", *ids))
        n = record(a, "我喜欢茉莉茶", 24)
        save(admin, MEMBER, item("饮料", "preference", "最爱茉莉茶", n, subject=n))
        other = Peer("123", "other", "g1")
        await send("群里谁和谁经常合作？", other)
        output = app.model.prompts[-1].context
        assert "一起校对鼓谱" in output and "最爱茉莉茶" not in output
        await send("我跟谁合作过？", other)
        assert "一起校对鼓谱" not in app.model.prompts[-1].context
        await send("我和 @小夏 一起合作过吗？", other)
        assert "一起校对鼓谱" not in app.model.prompts[-1].context
        await send("我和 @小夏 一起合作过吗？", GROUP)
        assert "一起校对鼓谱" in app.model.prompts[-1].context
        app.config.access.ignored_users = [MEMBER.user]
        await send("本群有哪些合作搭档", other)
        assert "一起校对鼓谱" not in app.model.prompts[-1].context


async def test_personal_question_can_use_an_unambiguous_plain_name_in_this_room(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        enable(app.config)
        a = admin.archive
        n = record(a, "我喜欢古典吉他", 1)
        save(admin, MEMBER, item("曲风", "preference", "偏爱古典吉他", n, subject=n))
        await send("小夏喜欢什么音乐？", GROUP)
        assert "偏爱古典吉他" in app.model.prompts[-1].context
        record(a, "我喜欢电子音乐", 3, peer=Peer("123", "other", "g1"))
        await send("说说小夏的兴趣", GROUP)
        assert "偏爱古典吉他" not in app.model.prompts[-1].context
        assert "无法唯一" in app.model.prompts[-1].context
