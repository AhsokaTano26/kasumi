"""Local concept retrieval never changes the scope or author of a history request."""

from dataclasses import replace

import pytest
from test_digests import consolidate
from test_discussions import lookup
from test_engine import ALICE, GROUP
from test_management import server
from test_observations import capture, enable, item, save
from test_recall import MEMBER, enabled, record

from kasumi.config import ConfigError, Management, Settings, load
from kasumi.management import chronicle, semantic
from kasumi.management.recall import read
from kasumi.management.recall_query import Query


def ask(text, **kw):
    q = Query(GROUP, 2**62, (), "", frozenset(), text, 1700, manual=True, semantic=True)
    return replace(q, **kw)


def test_semantic_setting_and_closed_default_scope(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert Settings().history.semantic_search
    assert not chronicle.targets(Settings())
    (tmp_path / "kasumi.toml").write_text("[history]\nsemantic_search=false\n")
    assert not load(env={}).history.semantic_search
    assert load(env={"KASUMI_SEMANTIC_SEARCH": "true"}).history.semantic_search
    assert not load(env={"KASUMI_SEMANTIC_SEARCH": "0"}).history.semantic_search
    with pytest.raises(ConfigError):
        load(env={"KASUMI_SEMANTIC_SEARCH": "maybe"})
    assert semantic.concepts("ＬＬＭ") == semantic.concepts("语言模型")
    assert not semantic.concepts("fullmetal")
    assert not semantic.tags("我听说他还在练吉他")


async def test_default_scope_live_model_tool_and_disable(tmp_path):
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
        source = record(a, "我最近在练科目三", 10)
        record(a, "我刚开始学车", 11, peer=GROUP, sender="阿秋")
        record(a, "我还在学车，私聊限定", 12, peer=ALICE)
        consolidate(cfg)
        await send("之前谁提过驾照？", GROUP)
        prompt = app.model.prompts[-1]
        assert "近义线索" in prompt.context and "科目三" in prompt.context
        assert "私聊限定" not in prompt.context
        query = "recall name=小夏 驾照"
        result = await lookup(prompt.tools, query)
        assert f"#{source} " in result and "科目三" in result and "学车" not in result
        assert "近义线索" not in await lookup(prompt.tools, "stats 驾照")
        assert "科目三" not in await lookup(prompt.tools, "驾照")
        for field in ("profiles", "semantic_search"):
            setattr(cfg.history, field, False)
            assert "科目三" not in await lookup(prompt.tools, query)
            setattr(cfg.history, field, True)
        cfg.memory.observer.groups.clear()
        assert "科目三" not in await lookup(prompt.tools, query)
        assert "科目三" in await lookup(prompt.tools, "recall name=小夏 科目三")


async def test_sources_are_filtered_before_and_after_index_lookup(tmp_path):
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
        source = record(a, "我想学摄影", 5)
        record(a, "我买了新相机", 6, peer=GROUP, sender="阿秋")
        record(a, "我还想在家学摄影", 11, peer=replace(MEMBER, group="g2"))
        for i, line in enumerate(
            [
                "听说我喜欢摄影",
                "她喜欢摄影",
                "我需要借相机吗",
                "如果我学摄影",
                "摄影密码 123456",
                "摄影" + "啦" * 180,
                "看这里\n[引用]\n我喜欢摄影",
            ]
        ):
            record(a, line, 7, index=str(i))
        consolidate(cfg)
        db, path = a.db, cfg.database
        q = ask("name=小夏 拍照")
        result = read(path, q)
        assert result.count == 1 and result.subject == MEMBER.user and "我想学摄影" in result.text
        assert "相机" not in result.text and "家学" not in result.text
        for query in (
            replace(q, semantic=False),
            replace(q, text="name=小夏 拍照 after=2000-01-01"),
            replace(q, before=source),
            replace(q, text="拍照", bound=MEMBER.user, ignored=frozenset({MEMBER.user})),
            replace(q, text="拍照", bound=MEMBER.user, peer=replace(GROUP, group="g2")),
            replace(q, text="拍照", bound=MEMBER.user, peer=replace(GROUP, bot="456")),
            replace(q, text="之前谁说过拍照", seen="我想学摄影", manual=False),
        ):
            assert "学摄影" not in read(path, query).text
        assert read(path, ask("拍照", bound=GROUP.user)).count == 1
        scoped = read(path, ask("之前提过拍照吗", bound=MEMBER.user, manual=False))
        assert scoped.count == 1 and "我想学摄影" in scoped.text
        assert (
            read(path, ask("拍照", operation="stats")).text
            == read(path, ask("拍照", operation="stats", semantic=False)).text
        )
        assert not read(path, ask("拍照", manual=False)).text
        assert not read(path, ask("逐字匹配拍照")).text
        with db:
            db.execute("UPDATE qq_history SET body='我想学日文' WHERE n=?", (source,))
        assert not read(path, q).text
        consolidate(cfg)
        assert "日文" in read(path, ask("日语")).text
        with db:
            db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (source,))
        assert not read(path, ask("日语")).text
        assert not db.execute("SELECT 1 FROM memory_concepts WHERE n=?", (source,)).fetchone()
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


async def test_verified_note_can_bridge_wording_but_not_corrections_or_expiry(tmp_path):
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
        first = capture(a, "周六去东区借两支话筒")
        before = save(
            admin, MEMBER, item("诗歌朗诵会", "decided", "周六取设备", first, subject=first)
        )
        quote = capture(a, "小河边要换地方了")
        save(
            admin,
            MEMBER,
            item("写生课", "open", "待换地点", quote, subject=quote, until="2020-01-01"),
        )
        q = ask("name=小夏 诗歌朗诵会")
        assert "话筒" in read(cfg.database, q).text
        for query in (
            replace(q, semantic=False),
            replace(q, text="写生课"),
            replace(q, text="from=me 诗歌朗诵会"),
            replace(q, before=first),
            replace(q, text="诗歌朗诵会", ignored=frozenset({MEMBER.user})),
        ):
            assert read(cfg.database, query).count == 0
        last = capture(a, "我改去西区了", seconds=10)
        save(
            admin,
            MEMBER,
            item("诗歌朗诵会", "decided", "改西区", last, subject=last, revises=before),
            offered=[before],
        )
        result = read(cfg.database, q)
        assert "改去西区" in result.text and "话筒" not in result.text
        assert "话筒" in read(cfg.database, replace(q, before=last)).text
        with a.db:
            a.db.execute("DELETE FROM qq_history WHERE n=?", (last,))
        assert not read(cfg.database, q).text


async def test_nearby_topics_never_override_a_direct_hit_or_expand_the_budget(tmp_path):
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
        record(a, "我最近在写代码", 10)
        for i in range(18):
            record(a, f"我学编程的第{i}天", 11 + i)
        consolidate(cfg)
        for budget in (220, 800, 2000):
            result = read(cfg.database, ask("写代码", budget=budget))
            assert "我最近在写代码" in result.text
            assert 0 < result.text.count("近义线索") <= 2
            assert len(result.text) <= budget and result.count <= 3
        assert not a.db.execute("SELECT 1 FROM memory_spend").fetchone()
