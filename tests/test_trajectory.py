"""Person-specific long-range recall through the real frontend and history reader."""

from dataclasses import replace
from datetime import datetime

import pytest
from test_engine import GROUP
from test_management import server
from test_memory_library import path_for
from test_observations import enable, item, save
from test_recall import MEMBER, enabled

from kasumi.config import Management
from kasumi.core.budget import BEIJING
from kasumi.core.conversation import Message, Peer
from kasumi.management import chronicle, library
from kasumi.management.observations import Observation
from kasumi.management.recall import read
from kasumi.management.recall_query import Query

OTHER = Peer(MEMBER.bot, "also-in-band", MEMBER.group)


def day(year, month, d=6):
    return int(datetime(year, month, d, 12, tzinfo=BEIJING).timestamp())


def say(admin, text, when, *, who=MEMBER, label="小夏", old=False):
    n = admin.archive.capture(
        Message(who, f"{when}-{text}", text, sender=label, sent_at=when, ambient=True)
    )
    if old:
        with admin.archive.db:
            admin.archive.db.execute("UPDATE qq_history_meta SET kind='import' WHERE n=?", (n,))
    return n


def remember(admin, n, topic, detail, *, old=False, state="event", who=MEMBER):
    value = item(topic, state, detail, n, subject=n)
    if not old:
        return save(admin, who, value)
    with admin.journal.db:
        return admin.journal.record(
            who,
            Observation.model_validate(value),
            sources={n},
            offered=set(),
            through=n,
            historical=True,
        )


def crowded(admin):
    """Old imports were appended after a dense month in the live archive."""
    for i in range(105):
        n = say(admin, f"我在画第{i}张插画", day(2026, 9) + i)
        remember(admin, n, "绘画", f"练习插画第{i}张")
    now = say(admin, "我已经完成了画展布置", day(2026, 9, 24))
    remember(admin, now, "展览", "完成首次个人画展", state="resolved")
    admin.journal.cfg.history.import_review_groups = ["g1"]
    early = say(admin, "以前每天去排练", day(2025, 3), old=True)
    remember(admin, early, "音乐", "曾固定参加乐团排练", old=True)
    mid = say(admin, "后来改学版画了", day(2025, 12), old=True)
    remember(admin, mid, "转向", "当时改学木刻版画", old=True)
    return early, mid


def question(text, **kw):
    return Query(
        GROUP, 1_000_000, (MEMBER.user,), "", frozenset(), text, 1800, state_chars=600, **kw
    )


def assert_lifetime(text):
    assert "曾固定参加乐团排练" in text
    assert "当时改学木刻版画" in text
    assert "完成首次个人画展" in text
    assert text.index("乐团排练") < text.index("木刻版画") < text.index("首次个人画展")
    assert "导入旧记录" in text


async def test_broad_portrait_spans_before_limit_in_first_model_input(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        send,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        crowded(admin)
        for text in (
            "看看小夏的画像",
            "分析一下小夏长期的状态变化",
            "讲讲小夏这个人",
            "小夏是个怎样的人",
        ):
            await send(text, GROUP)
            assert_lifetime(app.model.prompts[-1].context)
        library.refresh(app.config)
        folder = path_for(app.config, admin, MEMBER)
        assert_lifetime((folder / "TIMELINE.md").read_text())
        assert "乐团排练" not in (folder / "CURRENT.md").read_text()


@pytest.mark.parametrize("manual", [False, True])
async def test_member_overview_balances_recall_and_checks_evidence_again(tmp_path, manual):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        _,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        early, mid = crowded(admin)
        n = say(admin, "我以前去学飞行", day(2025, 5), who=OTHER)
        remember(admin, n, "其他同名人", "同名者的飞行经历", who=OTHER)
        q = question(
            "from=mentioned" if manual else "这位群友的画像",
            manual=manual,
            operation="timeline" if manual else "recall",
        )
        out = read(app.config.database, q)
        assert out.subject == MEMBER.user and len(out.text) <= q.budget
        assert_lifetime(out.text)
        assert "本群所指成员的时间线" in out.text
        assert "飞行" not in out.text
        if not manual:
            current = read(app.config.database, question("这位群友今日近况")).text
            assert "乐团排练" not in current and "木刻版画" not in current
        else:
            recent = read(
                app.config.database, replace(q, text="from=mentioned after=2026-09-01")
            ).text
            assert "乐团排练" not in recent and "木刻版画" not in recent
        assert "乐团排练" not in read(app.config.database, replace(q, before=early)).text
        with admin.archive.db:
            admin.archive.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (mid,))
        assert "版画" not in read(app.config.database, q).text
        assert (
            "乐团排练"
            not in read(app.config.database, replace(q, ignored=frozenset({MEMBER.user}))).text
        )


async def test_time_spread_with_unprocessed_originals_and_tight_budget(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        _,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        for i in range(19):
            start = day(2025 + i // 12, 1 + i % 12)
            body = {0: "以前一直在学钢琴", 9: "后来改学长笛了", 18: "刚通过乐理考试"}.get(
                i, "今天又在练习曲子"
            )
            say(admin, body, start)
        say(admin, "小明昨天去学小号", day(2025, 10, 10))
        say(admin, "听说今天考过了驾照", day(2026, 7, 7))
        q = replace(question("分析一下这位群友的状态变化"), budget=600)
        for indexed in (False, True):
            if indexed:
                chronicle.advance(admin.archive.db, app.config, "g:g1")
            out = read(app.config.database, q).text
            assert len(out) <= 600
            assert "钢琴" in out and "长笛" in out and "乐理考试" in out
            assert "小号" not in out and "驾照" not in out


@pytest.mark.parametrize(
    "text",
    [
        "分析下小夏的状态变化",
        "详细分析一下小夏的长期变化",
        "小夏从进群到现在都经历了什么",
        "帮小夏做一下人物画像",
        "总结一下小夏",
        "小夏以前和现在有什么不同",
        "小夏一路走来有哪些变化",
    ],
)
async def test_natural_name_alone_resolves_one_member_and_guides_first_response(tmp_path, text):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        send,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        old = say(admin, "我以前每天练小提琴", day(2025, 1))
        new = say(admin, "现在每周练习贝斯", day(2026, 9))
        remember(admin, old, "音乐", "每天练习小提琴")
        remember(admin, new, "乐队", "每周练习贝斯")
        await send(text, GROUP)
        prompt = app.model.prompts[-1]
        assert "每天练习小提琴" in prompt.context and "每周练习贝斯" in prompt.context
        assert "早期" in prompt.instructions and "空白" in prompt.instructions
        assert prompt.history == [] or not prompt.history


async def test_dated_current_question_does_not_get_whole_history(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        _,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        say(admin, "我以前每天练钢琴", day(2025, 1))
        say(admin, "我后来改学长笛了", day(2026, 7))
        say(admin, "我今天练习大提琴", day(2026, 8))
        mark = say(admin, "这位群友今日近况", day(2026, 8) + 5, who=GROUP, label="小雪")
        out = read(app.config.database, replace(question("这位群友今日近况"), before=mark))
        assert "大提琴" in out.text
        assert "钢琴" not in out.text and "长笛" not in out.text


async def test_latest_correction_takes_its_prior_along_even_if_other_months_are_busy(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        _,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        n = say(admin, "我打算参加室内乐演出", day(2025, 1))
        first = remember(admin, n, "演出", "打算参加室内乐", state="open")
        for m in range(2, 12):
            n = say(admin, f"我上了第{m}次素描课", day(2025, m))
            remember(admin, n, "绘画", f"上了第{m}次素描课")
        n = say(admin, "我不参加室内乐演出了", day(2026, 1))
        save(
            admin,
            MEMBER,
            item("演出", "cancelled", "已经退出了演出", n, subject=n, revises=first),
            offered=[first],
        )
        out = read(app.config.database, replace(question("这位群友的画像"), state_chars=320)).text
        assert "打算参加室内乐" in out and "已取代" in out and "已经退出了演出" in out
        assert out.index("打算参加室内乐") < out.index("已经退出了演出")


@pytest.mark.parametrize("text", ["介绍一下", "评价 @群友", "分析一下 @群友 这个人"])
async def test_qq_member_anchor_is_enough_without_month_or_subject_words(tmp_path, text):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        _,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        crowded(admin)
        out = read(app.config.database, question(text))
        assert out.longitudinal and out.subject == MEMBER.user
        assert_lifetime(out.text)


async def test_lots_of_recent_changes_cannot_hide_older_evidence(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        _,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        say(admin, "以前一直在学钢琴", day(2025, 1))
        for i in range(1, 18):
            for d in (1, 15):
                say(
                    admin,
                    f"我已经完成第{i}次吉他训练，今天开始尝试另外一首难度更高的曲子了，第{d}次练和弦，副歌部分反复练了好几遍，接下去还要继续练习几个新的和弦指法",
                    day(2025 + i // 12, 1 + i % 12, d),
                )
        say(admin, "我刚考过了吉他十级", day(2026, 7))
        q = replace(question("看看这位群友的画像"), budget=710)
        out = read(app.config.database, q).text
        assert "钢琴" in out and "吉他十级" in out
        assert "2025-10" in out and "2026-07" in out and len(out) <= 710


async def test_timeline_sampling_does_not_hide_active_preference_from_current_page(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        _,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        for i in range(84):
            n = say(admin, f"我现在开始练习第{i}首曲子", day(2018 + i // 12, 1 + i % 12))
            remember(admin, n, "音乐", f"练习第{i}首曲子")
        n = say(admin, "我喜欢无糖咖啡", day(2026, 8))
        remember(admin, n, "咖啡", "喜欢无糖咖啡", state="preference")
        n = say(admin, "我已经演出结束了", day(2026, 8, 10))
        remember(admin, n, "演出", "演出结束", state="resolved")
        library.refresh(app.config)
        folder = path_for(app.config, admin, MEMBER)
        assert "喜欢无糖咖啡" in (folder / "CURRENT.md").read_text()
        assert "练习第0首曲子" in (folder / "TIMELINE.md").read_text()


async def test_busy_mid_period_does_not_squeeze_out_first_and_last_self_reports(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        _,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        say(admin, "以前每天早上都在练钢琴", day(2025, 1))
        for m in range(2, 12):
            for d in (1, 3, 7):
                say(
                    admin,
                    f"我终于完成了第{m}首第{d}次独奏了，主要花时间练习了和弦转换，完整弹奏还需要练习",
                    day(2025, m, d),
                )
        say(admin, "最近每晚在学长笛吹奏", day(2025, 12))
        q = replace(question("这位群友的画像"), budget=580)
        out = read(app.config.database, q).text
        assert "钢琴" in out and "长笛" in out and "独奏" in out
        assert len(out) <= 580
