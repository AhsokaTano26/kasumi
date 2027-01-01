"""Review a live, bounded snapshot without uploading or changing archived messages."""

import json

import pytest
from test_companion import OTHER, PRIVATE, A, enable, exchange, history
from test_management import server
from test_memory_attribution import line
from test_observations import capture, item, save
from test_recall import MEMBER

from kasumi.core.conversation import Peer
from kasumi.management import memory_review


async def test_complete_local_review_counts_history_and_quarantines_only_derived_records(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        cfg = app.config
        enable(cfg)
        a = admin.archive
        line(a, A, "居然又通宵！我喜欢通宵听歌。", 200)
        echo = line(a, MEMBER, "我喜欢通宵听歌", 190)
        bad = line(a, MEMBER, "我喜欢你", 180)
        good = line(a, MEMBER, "我喜欢拉小提琴", 170)
        imported = line(a, OTHER, "我正在学打鼓", 150)
        hidden = line(a, OTHER, "我觉得今晚不错", 140)
        capture(a, "我喜欢看话剧", PRIVATE)
        capture(a, "这是另外一个人的私聊", Peer("123", "bob"))
        line(a, Peer("123", "visit", "elsewhere"), "这是范围外的另一个群", 101)
        save(admin, MEMBER, item("乐器", "preference", "喜欢拉小提琴", good, subject=good))
        turn = exchange(admin)
        assert turn
        with a.db:
            a.db.execute("UPDATE qq_history_meta SET kind='import' WHERE n=?", (imported,))
            a.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (hidden,))
            stamp = a.db.execute("SELECT stamp FROM qq_history WHERE n=?", (bad,)).fetchone()[0]
            body = json.loads(
                a.db.execute(
                    "SELECT body FROM qq_portraits WHERE peer=?", (MEMBER.key,)
                ).fetchone()[0]
            )
            body["facts"]["interest:你"] = [stamp, bad, "喜欢你"]
            a.db.execute(
                "UPDATE qq_portraits SET body=? WHERE peer=?", (json.dumps(body), MEMBER.key)
            )
            a.db.execute(
                """INSERT INTO memory_versions VALUES(123,'123','g:g1',123,'夜宵','preference',
                         '喜欢通宵听歌',?,?,'',?)""",
                (MEMBER.user, stamp, echo),
            )
            a.db.execute("INSERT INTO memory_support VALUES(123,?)", (echo,))
        before = a.db.total_changes
        report = memory_review.scan(cfg)
        assert report.counts["rooms"] == 3 and report.counts["messages"] == 8
        assert report.counts["imports"] == 1 and report.counts["turns"] == 1
        assert report.counts["notes"] == 2 and report.counts["sources"] == 2
        assert report.counts["excluded_notes"] == report.counts["excluded_facts"] == 1
        assert report.counts["retained_notes"] == 1
        assert report.reasons["疑似复读前文"] >= 1
        assert not (cfg.home / "memory" / "people" / "REVIEW.md").exists()
        path = memory_review.publish(cfg, report)
        assert path.stat().st_mode & 0o077 == 0
        text = path.read_text()
        assert f"#{echo}" in text and f"#{bad}" in text and "复读" in text
        assert all(
            x not in text
            for x in ("喜欢", "话剧", MEMBER.user, "其他人", "今晚", "小提琴", "private-identifier")
        )
        assert a.db.total_changes == before
        assert a.db.execute("SELECT count(*) FROM memory_versions").fetchone()[0] == 2
        assert not list(cfg.home.glob(".review-*"))
        # A saved report must never overwrite the maintainer's own document.
        path.write_text("手写内容")
        with pytest.raises(ValueError):
            memory_review.publish(cfg, report)
        assert path.read_text() == "手写内容"


async def test_review_never_runs_outside_authorized_groups_or_after_permissions_change(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        cfg = app.config
        enable(cfg)
        a = admin.archive
        line(a, OTHER, "我喜欢你", 170)
        cfg.memory.observer.groups = ["g1"]
        cfg.memory.observer.owner_private = False
        report = memory_review.scan(cfg)
        assert report.counts["rooms"] == 1 and report.counts["messages"] == 0
        cfg.history.model_search_groups = []
        with pytest.raises(ValueError):
            memory_review.publish(cfg, report)
        assert not list(cfg.home.glob("memory/people/*.md"))
        assert not memory_review.scan(cfg).counts["rooms"]


async def test_review_explains_legacy_exclusions_without_copying_sensitive_sources(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        cfg = app.config
        enable(cfg)
        a = admin.archive
        hidden = line(a, MEMBER, "我预约了医院的检查", 300)
        okay = line(a, MEMBER, "我刚才看了你的分享", 200)
        maybe = line(a, MEMBER, "我喜欢滑冰大概吧", 150)
        with a.db:
            a.db.execute(
                """UPDATE qq_portraits SET body=json_set(body,'$.facts."interest:滑冰大概吧"',
                    json_array((SELECT stamp FROM qq_history WHERE n=?),?,'喜欢滑冰大概吧'))
                    WHERE peer=?""",
                (maybe, maybe, MEMBER.key),
            )
            for key, n, kind, claim in [
                (76, hidden, "event", "已预约检查"),
                (77, okay, "preference", "喜欢你"),
            ]:
                a.db.execute(
                    "INSERT INTO memory_versions VALUES(?,'123','g:g1',?,'旧记录',?,?,?,1,'',?)",
                    (key, key, kind, claim, MEMBER.user, n),
                )
                a.db.execute("INSERT INTO memory_support VALUES(?,?)", (key, n))
        review = memory_review.scan(cfg)
        assert review.counts["excluded_notes"] == 2
        text = review.document()
        assert "来源不完整或不宜用于整理" in text
        assert "称呼、指代或玩笑不能单独作为偏好依据" in text
        assert "原话仍有保留" in text
        assert all(w not in text for w in ("预约", "医院", "分享", "喜欢你", "旧记录", "滑冰"))
