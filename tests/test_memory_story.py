"""Concrete memories for people, separate provenance for the program."""

import re
from datetime import datetime

import pytest
from test_engine import GROUP
from test_management import server
from test_memory_library import path_for
from test_observations import enable, item, save
from test_recall import MEMBER, enabled, record

from kasumi.config import Management
from kasumi.core.budget import BEIJING
from kasumi.management import observer
from kasumi.management.library import refresh
from kasumi.management.observations import versions


def day(d):
    return int(datetime(2025, 12, d, 12, tzinfo=BEIJING).timestamp()) // 86400


@pytest.mark.parametrize(
    ("raw", "mistake"),
    [
        ("今天凑单买了杯奶茶", "喜欢喝奶茶"),
        ("我只是替同学带了一盒巧克力", "最爱巧克力"),
        ("我不喜欢甜豆浆", "偏爱甜豆浆"),
        ("这回只点了一次沙拉", "比较偏好沙拉"),
        ("我昨天去了一次剧社", "似乎对表演很有兴趣"),
    ],
)
async def test_weak_or_reversed_preference_becomes_only_a_dated_quote(tmp_path, raw, mistake):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        _,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        a = admin.archive
        n = record(a, raw, day(3))
        save(admin, MEMBER, item(mistake, "preference", mistake, n, subject=n))
        refresh(app.config)
        page = (path_for(app.config, admin, MEMBER) / "CURRENT.md").read_text()
        [v] = versions(a.db, MEMBER, n + 1, frozenset())
        for text in (page, v.render(MEMBER, "2025-12-12")):
            assert raw in text and mistake not in text and "本人自述" not in text
        assert v.detail == mistake and v.sources == (n,)


async def test_short_reply_can_recover_topic_but_not_borrow_the_other_speakers_story(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        _,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        a = admin.archive
        n = record(a, "真想吃街角那碗18块的砂锅面", day(8))
        old = record(a, "今晚去吃番茄锅", day(12), peer=GROUP, sender="其他人", index="supper")
        m = record(a, "真想吃…", day(12), ref="supper", quote="今晚去吃番茄锅")
        detail = "想吃砂锅面，聊到番茄锅时也说想吃，可见其倾向于期待聚餐"
        save(admin, MEMBER, item("吃饭", "interest", detail, n, m, subject=n))
        refresh(app.config)
        current = path_for(app.config, admin, MEMBER) / "CURRENT.md"
        s = current.read_text()
        assert "番茄锅" in s and "真想吃…" in s and "砂锅面" in s
        assert all(w not in s for w in ("今晚去吃", "其他人", "可见", "聚餐"))
        with a.db:
            a.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (old,))
        refresh(app.config)
        assert "番茄锅" not in current.read_text()
        [v] = versions(a.db, MEMBER, m + 1, frozenset())
        assert "番茄锅" not in v.render(MEMBER, "2025-12-12")


async def test_recollections_keep_the_two_occasions_and_leave_judgments_out(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        send,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        a = admin.archive
        n = record(a, "想吃街角那碗18块的砂锅面", day(8))
        m = record(a, "你们一说番茄锅，我又馋了", day(12))
        detail = "可见其倾向于期待聚餐，尚不足以确定稳定口味偏好，不排除偏爱重口味"
        save(admin, MEMBER, item("聚餐", "interest", detail, n, m, subject=n))
        refresh(app.config)
        folder = path_for(app.config, admin, MEMBER)
        for name in ("CURRENT.md", "TIMELINE.md"):
            raw = (folder / name).read_text()
            visible = re.sub(r"<!--.*?-->", "", raw, flags=re.S)
            assert all(
                s in visible for s in ("12 月 8 日", "18块", "砂锅面", "12 日", "番茄锅", "馋")
            )
            assert visible.index("砂锅面") < visible.index("番茄锅")
            assert all(
                s not in visible
                for s in ("尚不足", "不排除", "可见其", "推测", "线索", "〔", "整理于", f"#{n}")
            )
        [memo] = versions(a.db, MEMBER, m + 1, frozenset())
        assert memo.detail == detail and memo.state == "interest" and set(memo.sources) == {m, n}
        await send("看看小夏的画像", GROUP)
        p = app.model.prompts[-1]
        assert "砂锅面" in p.context and "番茄锅" in p.context
        assert "尚不足" not in p.context and "多日兴趣线索" not in p.context
        assert "像朋友" in p.instructions and "像朋友" in observer.INSTRUCTIONS
        with a.db:
            a.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (n,))
        refresh(app.config)
        assert "砂锅面" not in (folder / "CURRENT.md").read_text()


async def test_memory_keeps_negation_and_original_source_for_hedged_old_summaries(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        _,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        n = record(admin.archive, "我不喝加糖豆浆", day(4))
        save(
            admin,
            MEMBER,
            item("饮料", "preference", "不喝加糖豆浆，可见其倾向于控制摄糖量", n, subject=n),
        )
        refresh(app.config)
        page = (path_for(app.config, admin, MEMBER) / "CURRENT.md").read_text()
        assert "不喝加糖豆浆" in page and "控制摄糖量" not in page
        assert f"#{n}" in page
