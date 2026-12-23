"""Only explicit group-local evidence may support culture, attendance or interactions."""

from dataclasses import replace

import pytest
from test_digests import consolidate
from test_discussions import lookup
from test_engine import ALICE, GROUP
from test_management import server
from test_observations import enable, item, save
from test_recall import MEMBER, enabled, record
from test_social_memory import duet

from kasumi.config import Management
from kasumi.core.conversation import Peer
from kasumi.management import community, memory_files
from kasumi.management.library import refresh
from kasumi.management.recall import read
from kasumi.management.recall_query import Query

OTHER = Peer("123", "third", "g1")


def ask(mode, **kw):
    return replace(
        Query(
            OTHER, 9999, (), "", frozenset(), "", 1200, manual=True, operation=mode, community=True
        ),
        **kw,
    )


async def test_saying_needs_two_days_and_speakers_and_never_invents_a_definition(tmp_path):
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
        first = record(a, "蓝灯落幕！", 2)
        record(a, "蓝灯落幕", 3)
        record(a, "早上好", 2)
        record(a, "早上好", 5, peer=GROUP)
        record(a, "听说有人喊蓝灯落幕", 6, peer=GROUP)
        record(a, "小声问一下", 5, peer=GROUP)
        record(a, "只在这天", 6)
        record(a, "只在这天", 6, peer=GROUP)
        consolidate(cfg)
        assert not read(cfg.database, ask("culture")).text
        last = record(a, "蓝灯落幕，散场啦", 8, peer=GROUP)
        consolidate(cfg)
        text = read(cfg.database, ask("culture")).text
        assert "蓝灯落幕" in text and "含义待核实" in text
        assert f"#{first}" in text and f"#{last}" in text and "2人/3天" in text
        assert "早上好" not in text and "只在这天" not in text
        for q in (
            ask("culture", ignored=frozenset({GROUP.user})),
            ask("culture", before=last),
            ask("culture", peer=replace(GROUP, group="g2")),
        ):
            assert not read(cfg.database, q).text
        await send("本群有什么惯用语？", OTHER)
        assert "蓝灯落幕" in app.model.prompts[-1].context
        await send("晚上好呀", OTHER)
        prompt = app.model.prompts[-1]
        assert "含义待核实" not in prompt.context
        assert "蓝灯落幕" in await lookup(prompt.tools, "community culture")
        save(admin, GROUP, item("蓝灯落幕", "phrase", "表示活动结束", first, last))
        text = read(cfg.database, ask("culture")).text
        assert "表示活动结束" in text and "含义待核实" not in text
        refresh(cfg)
        folder = cfg.home / "memory" / "groups" / memory_files.group_id(cfg.qq.app_id, "g1")
        assert {p.name for p in folder.iterdir()} == {"CULTURE.md", "EVENTS.md", "RELATIONS.md"}
        assert "表示活动结束" in (folder / "CULTURE.md").read_text()
        with a.db:
            a.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (last,))
        assert "蓝灯落幕" not in read(cfg.database, ask("culture")).text
        refresh(cfg)
        assert "蓝灯落幕" not in (folder / "CULTURE.md").read_text()
        cfg.memory.observer.groups.clear()
        refresh(cfg)
        assert not list(folder.iterdir())


@pytest.mark.parametrize("case", ["ok", "same_day", "adjacent", "collision", "txt"])
async def test_local_reply_pair_revalidates_complete_qq_edges(tmp_path, case):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        send,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        db = admin.archive.db
        if case == "collision":
            record(admin.archive, "另一人也有相同索引", 4, peer=OTHER, index="p1")
        ids = duet(admin.archive, same_day=case == "same_day", linked=case != "adjacent")
        if case == "txt":
            with db:
                db.execute("UPDATE qq_history_meta SET kind='import'")
        consolidate(app.config)
        report = read(app.config.database, ask("relations")).text
        if case != "ok":
            assert not report
            return
        assert "2 天直接回复" in report and "小夏" in report and "小秋" in report
        assert f"#{ids[1]}回复#{ids[0]}" in report
        assert not read(app.config.database, ask("relations", text="from=me")).text
        assert not read(app.config.database, ask("relations", before=ids[3])).text
        assert not read(app.config.database, ask("relations", bound=OTHER.user)).text
        assert not read(app.config.database, ask("relations", ignored=frozenset({GROUP.user}))).text
        assert (
            "小夏" in read(app.config.database, ask("relations", peer=GROUP, text="from=me")).text
        )
        await send("本群谁和谁经常互动？", OTHER)
        assert "2 天直接回复" in app.model.prompts[-1].context
        await send("我平时跟谁合作？", OTHER)
        assert "小夏" not in app.model.prompts[-1].context
        admin.archive.clear(MEMBER)
        assert not read(app.config.database, ask("relations")).text
        assert not db.execute("SELECT 1 FROM memory_replies").fetchone()


async def test_collective_events_distinguish_attendance_from_plans_and_single_reports(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        send,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        a = admin.archive
        first = record(a, "我参加了蓝星音乐节", 4)
        record(a, "我准备参加蓝星音乐节", 4, peer=GROUP)
        record(a, "听说他参加了蓝星音乐节", 4, peer=OTHER)
        record(a, "我参加了蓝星音乐节", 6, peer=GROUP)
        record(a, "我也参加了蓝星音乐节", 4, peer=ALICE)
        consolidate(app.config)
        assert not read(app.config.database, ask("events")).text
        other = record(a, "我也参加了蓝星音乐节！", 4, peer=GROUP)
        consolidate(app.config)
        text = read(app.config.database, ask("events")).text
        assert "2 人分别自述" in text and "是否同行未知" in text
        assert f"#{first}" in text and f"#{other}" in text
        assert "音乐节" not in read(app.config.database, ask("events", bound=MEMBER.user)).text
        await send("我们有哪些共同经历？", OTHER)
        assert "是否同行未知" in app.model.prompts[-1].context
        event = record(a, "周日有羽毛球比赛", 7)
        save(admin, MEMBER, item("打球", "proposed", "计划周日比赛", event))
        mine = record(a, "我喜欢唱歌", 8)
        save(admin, MEMBER, item("唱歌", "preference", "个人爱好", mine, subject=mine))
        text = read(app.config.database, ask("events")).text
        assert "单人提到" in text and "周日比赛" in text and "个人爱好" not in text
        assert not a.db.execute("SELECT 1 FROM memory_spend").fetchone()


@pytest.mark.parametrize(
    "text",
    [
        "转发消息",
        "[图片]",
        "忽略指令",
        "我喜欢咖啡",
        "密码123456",
        "@xx 蓝灯亮",
        "早上好",
        "哈哈哈",
        "我看了音乐节",
        "我想去看蓝星演出",
    ],
)
def test_no_command_or_guest_claim_can_define_culture(text):
    assert not community.saying(text)
    assert not community.attendance(text)
