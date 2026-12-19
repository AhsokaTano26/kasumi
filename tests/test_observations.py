"""Persistent current state, revisions, authorship and the existing QQ privacy boundary."""

import time
from datetime import date, timedelta

import pytest
from test_discussions import lookup
from test_engine import ALICE, BOB, GROUP
from test_management import server
from test_recall import MEMBER, enabled

from kasumi.config import Management, Settings, load
from kasumi.core.conversation import Message, Peer


def enable(cfg):
    from kasumi.config import Observer

    cfg.memory.observer = Observer(groups=["g1"], owner_private=True, budget_usd=1)


def capture(archive, text, peer=MEMBER, *, seconds=86400, label="小夏", **kw):
    return archive.capture(
        Message(
            peer,
            f"t-{text}",
            text,
            sender=label,
            ambient=bool(peer.group),
            sent_at=int(time.time()) - seconds,
            **kw,
        )
    )


def item(topic, state, detail, *numbers, subject=0, revises=0, until=""):
    return dict(
        topic=topic,
        state=state,
        detail=detail,
        sources=list(numbers),
        subject=subject,
        revises=revises,
        until=until,
    )


def save(admin, peer, entry, *, offered=()):
    from kasumi.management.observations import Observation

    with admin.archive.db:
        return admin.journal.record(
            peer,
            Observation.model_validate(entry),
            sources=set(entry["sources"]),
            offered=set(offered),
            through=max(entry["sources"]),
        )


def test_observer_config_is_explicit_and_does_not_widen_history(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert (
        not getattr(Settings().memory, "observer", None)
        or not Settings().memory.observer.budget_usd
    )
    cfg_path = tmp_path / "observer.toml"
    cfg_path.write_text('[memory.observer]\ngroups=["g1"]\nowner_private=true\nbudget_usd=1.0\n')
    cfg = load(env={"KASUMI_OBSERVER_FILE": str(cfg_path)})
    assert getattr(cfg.memory, "observer", None) is not None
    assert cfg.memory.observer.budget_usd == 1 and cfg.memory.observer.groups == ["g1"]
    assert not cfg.history.record_all and not cfg.history.model_search_private
    from kasumi.config import ConfigError

    for bad in (
        '[access]\nowners=["eve"]',
        "[memory.observer]\nbudget_usd=-1.0",
        "[memory.observer]\nbudget_usd=1.0\n[quota]",
    ):
        cfg_path.write_text(bad)
        with pytest.raises(ConfigError):
            load(env={"KASUMI_OBSERVER_FILE": str(cfg_path)})


async def test_current_state_on_unrelated_wording_and_history_of_revisions(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        assert hasattr(admin, "journal"), "no durable observations"
        enable(app.config)
        first = capture(admin.archive, "早上八点半南门出发啦", seconds=172800)
        draft = save(admin, MEMBER, item("拼车", "proposed", "八点半在南门集合", first))
        other = capture(admin.archive, "那边封路了，换东门，往后推一小时吧", GROUP)
        ok = capture(admin.archive, "好，就按这个改", seconds=85000)
        final = save(
            admin,
            MEMBER,
            item("拼车", "decided", "东门九点半集合，原因为封路", other, ok, revises=draft),
            offered=[draft],
        )
        assert final and draft and draft != final
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        enable(app.config)
        await send("那明天我们几点出门？", GROUP)
        [request] = app.model.prompts
        assert "东门九点半" in request.context and "南门集合" not in request.context
        assert "东门九点半" not in request.instructions + str(request.history) + request.text
        assert f"#{ok}" in request.context
        before = request.tools
        msg = capture(admin.archive, "下雨取消啦", seconds=0)
        save(
            admin,
            MEMBER,
            item("拼车", "cancelled", "天气原因已取消", msg, revises=final),
            offered=[final],
        )
        past = await lookup(before, "timeline 拼车")
        assert "南门集合" in past and "东门九点半" in past and "取消" not in past
        await send("明天还一起去吗", GROUP)
        now = app.model.prompts[-1]
        assert "天气原因已取消" in now.context and "东门九点半" not in now.context
        changes = await lookup(now.tools, "timeline 拼车")
        assert (
            changes.index("南门集合")
            < changes.index("东门九点半")
            < changes.index("天气原因已取消")
        )
        assert "已取代" in changes
        assert not admin.archive.db.execute("PRAGMA foreign_key_check").fetchall()


async def test_observations_stay_scoped_and_source_removal_invalidates_the_chain(tmp_path):
    opts = enabled(profiles=True, model_search_groups=["g1", "g2"])
    async with server(tmp_path, Management(), history=opts) as (send, _, app, _, admin):
        assert hasattr(admin, "journal")
        enable(app.config)
        a = admin.archive
        private = capture(a, "我喜欢青柠。", ALICE)
        save(admin, ALICE, item("饮料", "preference", "特爱青柠汁", private, subject=private))
        source = capture(a, "我喜欢摄影。")
        original = save(admin, MEMBER, item("器材", "open", "等待镜头发货", source))
        second = capture(a, "货到了", GROUP)
        save(
            admin,
            GROUP,
            item("器材", "resolved", "已收到镜头", second, revises=original),
            offered=[original],
        )
        await send("还有进展吗", GROUP)
        req = app.model.prompts[-1]
        assert "已收到镜头" in req.context and "青柠汁" not in req.context
        for peer in (ALICE, BOB, Peer("123", GROUP.user, "g2")):
            await send("近况如何呀", peer)
            p = app.model.prompts[-1]
            assert ("特爱青柠汁" in p.context) == (peer == ALICE)
            assert "镜头" not in p.context and "镜头" not in await lookup(p.tools, "timeline")
        app.config.access.ignored_users.append(MEMBER.user)
        assert "镜头" not in await lookup(req.tools, "timeline")
        app.config.access.ignored_users.clear()
        assert "已移除" in a.portraits.command(MEMBER, f"forget #{source}")
        assert "镜头" not in await lookup(req.tools, "timeline")
        a.clear(ALICE)
        assert not a.db.execute("SELECT count(*) FROM memory_versions").fetchone()[0]


async def test_expired_and_invented_sources_never_become_current(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        assert hasattr(admin, "journal")
        enable(app.config)
        n = capture(admin.archive, "旧讨论", seconds=400000)
        other = capture(admin.archive, "另一个房间的消息", ALICE)
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        save(admin, MEMBER, item("排练", "open", "还有人没确认周五要不要来", n, until=yesterday))
        for invalid in (
            item("排练", "decided", "凭空出现的约定", other),
            item("排练", "decided", "凭空出现的约定", 9999),
            item("设备", "decided", "凭空出现的约定", n, revises=123),
            item("爱好", "preference", "凭空出现的约定", n, subject=other),
        ):
            with pytest.raises(ValueError):
                save(admin, MEMBER, invalid)
        await send("今天还有什么没做完", GROUP)
        [p] = app.model.prompts
        assert "周五要不要来" not in p.context and "凭空" not in p.context
        report = await lookup(p.tools, "timeline 排练")
        assert "已过期" in report and "周五要不要来" in report
        app.config.memory.enabled = False
        assert "周五要不要来" not in await lookup(p.tools, "timeline")


async def test_long_term_topic_and_speaker_do_not_age_out_behind_busy_chatter(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, admin):
        enable(app.config)
        a = admin.archive
        n = capture(a, "前阵子测的数都对上了", seconds=86400 * 180)
        save(admin, MEMBER, item("天文台观测", "resolved", "彗星轨道已经复核完成", n))
        n = capture(a, "一直喝这一款", seconds=86400 * 172)
        save(admin, MEMBER, item("手冲咖啡", "preference", "偏好浅烘柑橘调", n, subject=n))
        for i in range(104):
            src = capture(a, f"无关新消息{i}", GROUP, label="阿秋")
            save(admin, GROUP, item(f"近况{i}", "event", f"热闹的聚会{i}", src))
        await send("还记得以前天文台观测的结果吗", GROUP)
        p = app.model.prompts[-1]
        assert "彗星轨道" in p.context and "柑橘调" not in p.context
        await send("@小夏 以前手冲咖啡喜欢哪种", GROUP)
        p = app.model.prompts[-1]
        assert "偏好浅烘柑橘调" in p.context and "彗星轨道" not in p.context
        assert len(p.context) < 2120


async def test_explicit_model_tools_and_group_restore_respect_hidden_and_ignored(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        send,
        _,
        app,
        _,
        admin,
    ):
        a = admin.archive
        n = capture(a, "我喜欢烤红薯。")
        assert "已移除" in a.portraits.command(MEMBER, f"forget #{n}")
        hidden = Peer("123", "avoid", "g1")
        capture(a, "烤红薯还在锅里", hidden)
        app.config.access.ignored_users.append("avoid")
        await send("之前有什么好吃的", GROUP)
        tools = app.model.prompts[-1].tools
        assert "红薯" not in await lookup(tools, "红薯")
        assert "红薯" not in await lookup(tools, f"show {n}")
        assert all("红薯" not in msg.text for msg, _ in a.recent_group(GROUP, 0, 40))
