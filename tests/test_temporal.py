"""Time, authorship and correction regressions across imports and live messages."""

import time
from dataclasses import replace
from datetime import timedelta

import pytest
from test_management import server
from test_observations import capture, enable, item, save
from test_qq_export import MEMBER, START, query, write
from test_qq_export import exported as exported_fixture
from test_recall import MEMBER as LIVE
from test_recall import enabled

from kasumi.config import Management
from kasumi.management.observations import Journal, versions
from kasumi.management.qq_export import apply_export, examine, prepare
from kasumi.management.recall import read

exported = exported_fixture


@pytest.mark.parametrize("budget", [600, 1200, 2000, 8000])
def test_short_correction_survives_monthly_sampling(exported, tmp_path, budget):
    cfg, db, archive, _ = exported
    Journal(cfg, archive)
    changes = [
        (START, "夏天(100)", "我已经决定参加月底的乐队演出，负责吉他和编曲"),
        (START + timedelta(days=14), "夏天(100)", "我不参加了，演出取消了"),
        (START + timedelta(days=15), "冬天(200)", "我昨天刚在音乐节上台了"),
        (START + timedelta(days=16), "夏天(100)", "听说演出又恢复了"),
        (START + timedelta(days=17), "夏天(100)", "我取消了吗？\n[引用]\n已经复演"),
        (START + timedelta(days=36), "夏天(100)", "我最近在学摄影，每周出去拍照"),
    ]
    overlap = [
        (
            START + timedelta(days=90, seconds=i),
            "夏天(100)" if i < 12 else "冬天(200)",
            f"这次练习的是第{i}号曲子",
        )
        for i in range(15)
    ]
    src, prepared = tmp_path / "old.txt", tmp_path / "old.gz"
    write(src, changes + overlap)
    prepare(src, prepared)
    apply_export(db, cfg, prepared, examine(db, cfg, prepared), "band")
    (n,) = db.execute("SELECT n FROM qq_history WHERE body LIKE '我不参加%'").fetchone()
    q = replace(query("看看夏天的画像"), budget=budget, mentioned=(MEMBER.user,))
    res = read(cfg.database, q)
    assert res.subject == MEMBER.user and len(res.text) <= budget
    assert res.text.index("乐队演出") < res.text.index("演出取消了")
    assert f"15日#{n}" in res.text
    assert not any(x in res.text for x in ("音乐节", "复演", "又恢复", "取消了吗"))
    assert "取消" not in read(cfg.database, replace(q, before=n)).text
    with db:
        db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (n,))
    assert "取消" not in read(cfg.database, q).text


async def test_revision_history_dates_and_temporal_access(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        enable(app.config)
        a = admin.archive
        start = capture(a, "我准备考驾照", seconds=86400 * 80)
        old = save(admin, LIVE, item("驾照", "open", "准备驾考", start, subject=start))
        finish = capture(a, "我已经通过路考了", seconds=86400 * 45)
        new = save(
            admin,
            LIVE,
            item("路考", "resolved", "通过路考", finish, subject=finish, revises=old),
            offered=[old],
        )
        (latest,) = versions(a.db, LIVE, finish + 1, frozenset())
        assert latest.id == new and latest.recorded_at >= latest.stamp + 44 * 86400
        assert latest.recorded_at <= time.time() + 1
        q = replace(query("驾照", operation="timeline", manual=True), peer=LIVE)
        report = read(app.config.database, q).text
        assert report.index("准备驾考") < report.index("通过路考")
        assert "已取代" in report and "整理于" in report and f"#{finish}" in report
        before = read(app.config.database, replace(q, before=finish)).text
        assert "通过路考" not in before and "已取代" not in before.splitlines()[-1]
        automatic = replace(
            q, manual=False, text="我的驾照经历有什么变化", bound=LIVE.user, state_chars=600
        )
        context = read(app.config.database, automatic).text
        assert "通过路考" in context and "已取代" in context
        now = read(app.config.database, replace(automatic, text="我的驾照情况呢")).text
        assert "通过路考" in now and "准备驾考" not in now
        with a.db:
            a.db.execute("DELETE FROM qq_history WHERE n=?", (finish,))
        assert not versions(a.db, LIVE, finish + 1, frozenset())
        assert not a.db.execute("SELECT 1 FROM memory_recorded").fetchall()


def test_only_unambiguous_replies_can_close_events():
    from kasumi.management.observations import Observation
    from kasumi.management.observer import _attach_revision

    def update(aliases, extra=(), *, subject=9):
        entry = Observation.model_validate(item("展览", "cancelled", "取消", 9, subject=subject))
        _attach_revision(
            entry,
            {
                "messages": [dict(id=9, reply=3, speaker=aliases[9])],
                "current": [
                    dict(id=41, linked=[3], topic="展览", state="decided", subject="P1"),
                    *extra,
                ],
            },
            aliases,
        )
        return entry.revises

    assert update({3: "P1", 9: "P1"}) == 41
    assert not update({3: "P1", 9: "P2"})
    assert not update({3: "P1", 9: "P1"}, subject=0)
    assert not update(
        {3: "P1", 9: "P1"}, [dict(id=42, linked=[3], topic="展览", state="open", subject="P1")]
    )
