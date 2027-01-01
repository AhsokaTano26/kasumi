"""Share a person's dated experiences without sharing a second room or directory."""

from dataclasses import replace

import pytest
from test_companion import enable, exchange, history
from test_discussions import lookup
from test_management import server
from test_observations import item, save
from test_recall import MEMBER, record

from kasumi.config import load
from kasumi.core.conversation import Message, Peer
from kasumi.management import linked_memory, recall
from kasumi.management.recall_query import Query

HERE = Peer("123", "visitor", "g1")
THERE = Peer("123", MEMBER.user, "g2")
PARTNER = Peer("123", "partner-id", "g2")
OUTSIDE = Peer("123", MEMBER.user, "g3")


def start(cfg):
    enable(cfg)
    cfg.history.cross_group_profiles = ["g1", "g2"]
    cfg.openai.web_search = True
    cfg.openai.web_search_groups = ["g1", "g2"]
    cfg.openai.image_model = "gpt-image-1"
    cfg.openai.image_groups = ["g1"]


def examples(admin):
    a = admin.archive
    record(a, "叫我阿夏吧。我喜欢乌龙茶", 10)
    record(a, "叫我外地名吧", 9, peer=THERE, sender="海那头")
    raw = record(a, "我在练落日奏鸣曲，昨晚刚学会左手伴奏", 11, peer=THERE, sender="海那头")
    n = record(a, "我以前参加过器乐展演", 13, peer=THERE, sender="海那头")
    save(admin, THERE, item("乐器", "event", "参加器乐展演", n, subject=n))
    record(a, "我喜欢小笼包", 14, peer=THERE, sender="海那头")
    record(a, "我最喜欢棒球", 13, peer=PARTNER, sender="小夏")
    record(a, "我喜欢游泳", 14, peer=OUTSIDE, sender="深水区")
    record(a, "我最喜欢剥石榴", 15, peer=Peer("123", MEMBER.user), sender="家中昵称")
    return raw


def query(text="看看小夏的画像", **kw):
    return replace(Query(HERE, 10000, (), "", frozenset(), text, 1800, state_chars=600), **kw)


def test_sharing_is_explicit_and_bounded_by_both_history_permissions(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert load(env={}).history.cross_group_profiles == []
    cfg = load(env={"KASUMI_CROSS_GROUP_PROFILES": "g1, g2,g3"})
    assert cfg.history.cross_group_profiles == ["g1", "g2", "g3"]
    assert not linked_memory.groups(cfg)
    cfg.history = history()
    start(cfg)
    cfg.qq.app_id = "123"
    assert linked_memory.groups(cfg) == {"g1", "g2"}
    cfg.memory.observer.groups = ["g1"]
    assert "g2" not in linked_memory.groups(cfg)
    cfg.memory.observer.groups = ["g1", "g2"]
    cfg.access.allowed_groups = ["g2"]
    assert "g1" not in linked_memory.groups(cfg)


async def test_ordinary_member_first_model_input_contains_only_confirmed_person(tmp_path):
    async with server(tmp_path, history=history()) as (send, _, app, _, admin):
        start(app.config)
        raw = examples(admin)
        for text in ("小夏最近怎么样？", "看看小夏的画像", "说说小夏的长期状态变化"):
            await send(text, HERE)
            p = app.model.prompts[-1]
            assert "落日奏鸣曲" in p.context and "器乐展演" in p.context and "小笼包" in p.context
            assert all(
                x not in p.context
                for x in (
                    "海那头",
                    "外地名",
                    "深水区",
                    "游泳",
                    "棒球",
                    "家中昵称",
                    "剥石榴",
                    THERE.user,
                    "g2",
                    f"#{raw} ",
                )
            )
            assert "本群称呼" in p.instructions and "不逐字" in p.instructions
            assert not p.web_search and not p.on_text
            assert set(p.tools.functions) == {"qq_history"}
            assert "落日奏鸣曲" not in await lookup(p.tools, f"show {raw}")
            assert "落日奏鸣曲" not in await lookup(p.tools, "recent")
        await send("他还喜欢什么？", HERE)
        assert "小笼包" in app.model.prompts[-1].context
        await send("只看本群，看看小夏的画像", HERE)
        assert "乌龙茶" in app.model.prompts[-1].context
        assert "落日奏鸣曲" not in app.model.prompts[-1].context
        await send("今天几点了", HERE)
        assert "落日奏鸣曲" not in app.model.prompts[-1].context
        await send("来看看我的画像", Peer("123", MEMBER.user))
        assert "落日奏鸣曲" not in app.model.prompts[-1].context
        await send("看我的画像", MEMBER)
        p = app.model.prompts[-1]
        assert "外地名" not in p.context and "剥石榴" not in p.context
        assert "乌龙茶" in p.context


@pytest.mark.parametrize(
    "mode",
    [
        "unlisted",
        "unreadable",
        "unobserved",
        "disabled",
        "ignored",
        "ambiguous",
        "unbound",
        "collision",
        "newer",
        "export",
        "hidden",
        "actor_missing",
        "hidden_home",
        "other_bot",
        "manual",
    ],
)
async def test_both_sides_must_be_visible_authorized_and_unambiguous(tmp_path, mode):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        cfg = app.config
        start(cfg)
        a = admin.archive
        home = record(a, "我正在练唱歌", 1)
        q = query()
        source = THERE
        if mode == "unlisted":
            cfg.history.cross_group_profiles = ["g1"]
        if mode == "unreadable":
            cfg.history.model_search_groups = ["g1"]
        if mode == "unobserved":
            cfg.memory.observer.groups = ["g1"]
        if mode == "disabled":
            cfg.history.share_profiles = False
        if mode == "ignored":
            cfg.access.ignored_users = [MEMBER.user]
        if mode == "ambiguous":
            record(a, "我在吃饭", 2, peer=Peer("123", "someone", "g1"))
        if mode == "unbound":
            source = Peer("123", "same-name", "g2")
        if mode == "other_bot":
            source = Peer("456", MEMBER.user, "g2")
        if mode == "export":
            source = Peer("123", "export_legacy", "g2")
        if mode == "manual":
            q = replace(q, text="from=mentioned", mentioned=(MEMBER.user,), manual=True)
        if mode == "newer":
            q = replace(q, before=home + 1)
        n = record(a, "我在学习荷兰语", 3, peer=source)
        with a.db:
            if mode == "hidden":
                a.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (n,))
            if mode == "hidden_home":
                a.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (home,))
            if mode == "actor_missing":
                a.db.execute("DELETE FROM qq_portraits WHERE peer=?", (MEMBER.key,))
            if mode == "collision":
                record(a, "我也会", 2, peer=PARTNER, sender="旁人")
                a.db.execute("UPDATE qq_portraits SET union_key=x'01'")
        r = await admin.recall._result(q, "-")
        assert not r.shared and "荷兰语" not in r.text


async def test_union_alias_timeline_revocations_and_names_are_room_local(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        cfg = app.config
        start(cfg)
        a = admin.archive
        other = Peer("123", "second-openid", "g2")
        for p, label, words in ((MEMBER, "小夏", "请叫我小夏"), (other, "海那头", "我喜欢圆号")):
            a.capture(Message(p, p.key, words, ambient=True, sender=label, union_key=b"same"))
        record(a, "我叫外地名", 11, peer=other, sender="海那头")
        record(a, "我正在做扭蛋", 12, peer=Peer("123", "same-name", "g2"), sender="小夏")
        hints = a.portraits.context(MEMBER)
        assert "外地名" not in hints and "小夏" in hints
        r = await admin.recall._result(query(), "-")
        assert r.shared and "圆号" in r.text
        assert all(w not in r.text for w in ("外地名", "海那头", "扭蛋", other.user))
        a.clear(other)
        assert "圆号" not in (await admin.recall._result(query(), "-")).text


async def test_anonymizes_pair_work_and_only_kasumis_own_verified_reflection(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        start(app.config)
        a = admin.archive
        record(a, "我正在练琴", 1)
        ids = []
        for d in (2, 4):
            idx = f"score-{d}"
            ids.append(record(a, "我来整理鼓谱", d, index=idx, peer=THERE, sender="海那头"))
            ids.append(record(a, "低音部分交给我了", d, ref=idx, peer=PARTNER, sender="阿东"))
        save(admin, THERE, item("合作", "interaction", "一起检查鼓谱", *ids))
        t = exchange(admin, "之前那段编曲讲错了", "我弄混了编曲的作者", peer=THERE)
        with a.db:
            a.db.execute("INSERT INTO memory_spend(bot,stamp,amount) VALUES('123',1,0)")
            charge = a.db.execute("SELECT max(id) FROM memory_spend").fetchone()[0]
            a.db.execute("INSERT INTO companion_reviews VALUES(?,?,'done')", (t.reply, charge))
            a.db.execute(
                "INSERT INTO companion_findings VALUES(?,NULL,'reflection','编曲','我弄混了编曲的作者','attribution',1)",
                (t.reply,),
            )
        r = await admin.recall._result(query(), "-")
        assert (
            "一起检查鼓谱" in r.text
            and "互动" in r.text
            and "反思" in r.text
            and "核对谁说的" in r.text
        )
        assert all(
            x not in r.text for x in ("阿东", "低音部分", PARTNER.user, "海那头", "编曲讲错了")
        )
        app.config.companion.groups = ["g1"]
        r = await admin.recall._result(query(), "-")
        assert "核对谁说的" not in r.text and "一起检查鼓谱" in r.text
        with a.db:
            a.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (ids[-1],))
        assert "一起检查鼓谱" not in (await admin.recall._result(query(), "-")).text


async def test_do_not_send_identifiers_private_details_or_verbatim_cross_group_answers(tmp_path):
    async with server(tmp_path, history=history()) as (send, _, app, _, admin):
        start(app.config)
        a = admin.archive
        examples(admin)
        record(a, "我正在画花", 12, peer=PARTNER, sender="D-阿东")
        for i, line in enumerate(
            (
                "我和阿东一起在练架子鼓",
                "我最喜欢海那头的相册",
                "我最喜欢云间茶馆群",
                "我在医院住院",
                "我家地址在东风路四号",
                "我的QQ号1234567",
                "我喜欢你",
                "我喜欢加班，才怪",
                "我爱看动漫\n[引用]\n引用里的暗号",
                "我叫大树",
                "我喜欢 @房东 的小猫",
                "我喜欢私聊里才有的暗号",
            )
        ):
            record(a, line, 30 + i, peer=THERE, sender="海那头")
        r = await admin.recall._result(query(), "-")
        assert r.shared and "落日奏鸣曲" in r.text
        assert all(
            x not in r.text
            for x in (
                "阿东",
                "海那头",
                "架子鼓",
                "相册",
                "云间茶馆",
                "住院",
                "东风路",
                "1234567",
                "喜欢你",
                "喜欢加班",
                "暗号",
                "大树",
                "房东",
                "小猫",
                "私聊里",
            )
        )

        async def leak(req):
            assert not req.on_text
            return "海那头说过「我在练落日奏鸣曲，昨晚刚学会左手伴奏」"

        app.model.generate = leak
        answer = await send("小夏最近怎么样", HERE)
        assert answer and "海那头" not in answer and "昨晚刚学会" not in answer


async def test_scope_change_mid_lookup_discards_the_extra_material(tmp_path, monkeypatch):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        start(app.config)
        examples(admin)
        original = recall.read

        def change(*args, **kwargs):
            r = original(*args, **kwargs)
            assert r.shared and "落日奏鸣曲" in r.text
            app.config.memory.observer.groups = ["g1"]
            return r

        monkeypatch.setattr(recall, "read", change)
        r = await admin.recall._result(query(), "-")
        assert not r.shared and "落日奏鸣曲" not in r.text


async def test_a_third_room_cannot_lend_a_union_key_or_a_nickname(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        start(app.config)
        a = admin.archive
        record(a, "我在练乐器", 1)
        for p, label, words in (
            (OUTSIDE, "路人", "我喜欢杂志"),
            (Peer("123", "alt", "g2"), "路人甲", "我喜欢北欧音乐"),
        ):
            a.capture(
                Message(p, p.key, words, ambient=True, sender=label, union_key=b"from-outside")
            )
        r = await admin.recall._result(query(), "-")
        assert "北欧音乐" not in r.text and not r.shared


async def test_day_to_day_recognition_keeps_group_interest_but_uses_only_local_names(tmp_path):
    async with server(tmp_path, history=history()) as (send, _, app, _, admin):
        start(app.config)
        examples(admin)
        await send("今天想吃点什么呀", MEMBER)
        p = app.model.prompts[-1]
        assert "小笼包" in p.context and "乌龙茶" in p.context and "阿夏" in p.context
        assert all(s not in p.context for s in ("海那头", "剥石榴", "游泳", "外地名", "家中昵称"))
        app.config.memory.observer.groups = ["g1"]
        await send("晚上吃什么呢", MEMBER)
        assert "小笼包" not in app.model.prompts[-1].context


async def test_short_cross_group_clips_are_guarded_and_post_generation_revocation_wins(tmp_path):
    async with server(tmp_path, history=history()) as (send, _, app, _, admin):
        start(app.config)
        examples(admin)
        r = await admin.recall._result(query(budget=440), "-")
        assert r.shared and len(r.text) <= 440
        assert not r.shared.safe_answer("别的群里也是这样", "")
        assert r.shared.safe_answer("小夏还喜欢跑步吗？", "小夏")

        async def revoke(req):
            assert "落日奏鸣曲" in req.context
            app.config.history.cross_group_profiles = ["g1"]
            return "他还在弹琴"

        app.model.generate = revoke
        assert "他还在弹琴" not in await send("看看小夏的画像", HERE)


async def test_cross_group_person_corrections_and_statement_dates_survive_a_busy_month(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        start(app.config)
        a = admin.archive
        record(a, "我在听音乐", 1)
        old = record(a, "我喜欢泡芙", 30, peer=THERE, sender="海那头")
        first = save(admin, THERE, item("口味", "preference", "喜欢泡芙", old, subject=old))
        now = record(a, "我改成吃麻薯了", 64, peer=THERE, sender="海那头")
        save(
            admin,
            THERE,
            item("口味", "preference", "现在改成吃麻薯", now, subject=now, revises=first),
            offered=[first],
        )
        for i in range(125):
            record(a, f"随便聊两句{i}", 90, peer=THERE, sender="海那头", index=f"x-{i}")
        r = await admin.recall._result(query(), "-")
        assert "麻薯" in r.text and "喜欢泡芙" not in r.text


async def test_cross_room_public_reply_patterns_never_name_the_other_member(tmp_path):
    from kasumi.management import chronicle

    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        start(app.config)
        a = admin.archive
        record(a, "在这里聊聊天", 1)
        for d in (2, 4):
            idx = f"duet-{d}"
            record(a, "收工啦，今天也辛苦了", d, peer=THERE, sender="海那头", index=idx)
            record(a, "明天排练再见", d, peer=PARTNER, sender="阿东", ref=idx)
        chronicle.advance(a.db, app.config, "g:g2")
        r = await admin.recall._result(query(), "-")
        assert r.shared and "互动" in r.text and "直接回复" in r.text
        assert all(word not in r.text for word in ("阿东", "海那头", "明天排练", PARTNER.user))
        app.config.access.ignored_users = [PARTNER.user]
        r = await admin.recall._result(query(ignored=frozenset([PARTNER.user])), "-")
        assert "直接回复" not in r.text
