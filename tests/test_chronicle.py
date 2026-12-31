"""No gateway or external services. Imports use the same source binding as real QQ TXT files."""

import json
import sqlite3
import time
from contextlib import closing
from dataclasses import replace

import httpx
import openai
import pytest
from test_observations import item
from test_observer_worker import backend, result
from test_qq_export import MEMBER, query
from test_qq_export import exported as exported_fixture

from kasumi.config import load
from kasumi.management import chronicle, import_review
from kasumi.management.evidence import read as observer_rows
from kasumi.management.library import refresh
from kasumi.management.observations import Journal, versions
from kasumi.management.observer import ObserverWorker, status
from kasumi.management.qq_export import apply_export, examine, undo_export
from kasumi.management.recall import read
from kasumi.runtime.pricing import USD

exported = exported_fixture


def filled(exported, *, paid=True):
    cfg, db, archive, path = exported
    cfg.memory.observer.groups = ["band"]
    cfg.memory.observer.budget_usd = 1
    if paid:
        cfg.history.import_review_groups = ["band"]
    j = Journal(cfg, archive)
    batch = apply_export(db, cfg, path, examine(db, cfg, path), "band")
    with db:
        db.execute("INSERT INTO memory_progress VALUES('123','g:band',15)")
    return j, batch


def test_daily_cursor_resumption_import_undo_and_live_reader(exported):
    j, batch = filled(exported, paid=False)
    db, cfg = j.db, j.cfg
    q = replace(query("看看夏天的画像"), mentioned=(MEMBER.user,))
    initial = read(cfg.database, q)
    assert "喜欢吉他" in initial.text
    assert not chronicle.advance(db, cfg, "g:other").examined
    assert chronicle.advance(db, cfg, "g:band", limit=9).examined == 9
    with closing(sqlite3.connect(cfg.database)) as db2:
        db2.execute("PRAGMA foreign_keys=ON")
        assert chronicle.advance(db2, cfg, "g:band").old == 5
        assert not chronicle.advance(db2, cfg, "g:band").examined
    assert read(cfg.database, q) == initial
    assert "含导入 5 条" in status(j) and "候选 3 条" in status(j)
    assert len(chronicle.monthly(db, MEMBER)) == 2
    assert not list(observer_rows(db, cfg, "g:band", "h.n>?", (15,)))
    assert db.execute("SELECT through_n FROM memory_progress").fetchone() == (15,)
    assert not db.execute("SELECT 1 FROM memory_spend").fetchall()
    refresh(cfg)
    folder = cfg.home / "memory" / "people" / j.archive.portraits.person_id(MEMBER)
    assert "2025-06" in (folder / "TIMELINE.md").read_text()
    assert undo_export(db, cfg, batch) == 6
    assert db.execute("SELECT count(*) FROM memory_signals").fetchone() == (15,)
    assert not db.execute("PRAGMA foreign_key_check").fetchall()
    refresh(cfg)
    assert "2025-06" not in (folder / "TIMELINE.md").read_text()


async def test_finished_import_review_all_scopes_and_no_current_state(exported):
    j, batch = filled(exported, paid=False)
    db, cfg = j.db, j.cfg
    chronicle.advance(db, cfg, "g:band")
    requests = []

    async def answer(req):
        raw = json.loads(req.content)
        assert raw["model"] == "gpt-6-luna" and not raw["store"] and "tools" not in raw
        data = json.loads(raw["input"])
        requests.append(data)
        assert not data["context"] and not data["current"]
        assert len(data["messages"]) == 3 and "夏天" not in raw["input"]
        rows = {m["text"]: m["id"] for m in data["messages"]}
        assert set(rows) == {"我喜欢吉他", "我喜欢跳舞", "我喜欢游泳"}
        n = rows["我喜欢吉他"]
        return result(
            item("乐器", "preference", "当时喜欢弹吉他", n, subject=n),
            item("错误", "preference", "混入另一个人", n, rows["我喜欢游泳"], subject=n),
            item("错误", "event", "全群", n),
            item("错误", "event", "新发言", 1, subject=1),
        )

    async with backend(answer) as rt:
        worker = ObserverWorker(j, rt)
        assert not await worker.step()
        cfg.history.import_review_groups = ["other"]
        assert not await worker.step()
        cfg.history.import_review_groups = ["band"]
        with db:
            db.execute("UPDATE qq_import_batches SET finished=0")
        assert not await worker.step()
        with db:
            db.execute("UPDATE qq_import_batches SET finished=1")
        assert await worker.step()
        assert not await ObserverWorker(Journal(cfg, j.archive), rt).step()
        assert len(requests) == 1
    assert db.execute("SELECT count(*),sum(amount) FROM memory_spend").fetchone() == (1, 80000)
    assert not versions(db, MEMBER, 1000, frozenset())
    [v] = versions(db, MEMBER, 1000, frozenset(), history=True)
    assert v.historical and v.author == MEMBER.user
    report = read(cfg.database, query("乐器", manual=True, operation="timeline"))
    assert "导入旧记录" in report.text and "当时喜欢弹吉他" in report.text
    profile = read(
        cfg.database, replace(query("看看夏天的画像", state_chars=600), mentioned=(MEMBER.user,))
    )
    assert "当时喜欢弹吉他" in profile.text and "混入" not in profile.text
    assert "当时喜欢弹吉他" not in read(cfg.database, query("今日近况", state_chars=600)).text
    assert "旧记录补整理 1 批" in status(j)
    undo_export(db, cfg, batch)
    assert not db.execute("SELECT 1 FROM memory_historical").fetchone()
    assert db.execute("SELECT amount FROM memory_spend").fetchone() == (80000,)


@pytest.mark.parametrize("other", [False, True])
async def test_import_caps_including_reservation_and_reset(exported, other):
    j, _ = filled(exported)
    db, cfg = j.db, j.cfg
    chronicle.advance(db, cfg, "g:band")
    calls = []
    with db:
        ident = db.execute(
            "INSERT INTO memory_spend(bot,stamp,amount) VALUES(?,?,?)",
            ("123", int(time.time()), (USD if other else import_review.LIMIT) - 100),
        ).lastrowid
        if not other:
            db.execute("INSERT INTO memory_extra VALUES(?,'123','imports','fake')", (ident,))

    async def answer(req):
        calls.append(1)
        assert db.execute("SELECT count(*) FROM memory_import_review").fetchone() == (3,)
        return result(usage=False)

    async with backend(answer) as rt:
        assert not await import_review.process(j, rt)
        assert not calls and not db.execute("SELECT 1 FROM memory_import_review").fetchone()
        with db:
            db.execute("UPDATE memory_spend SET stamp=1")
        assert await import_review.process(j, rt)
        assert len(calls) == 1 and not await import_review.process(j, rt)
        held = db.execute("SELECT amount FROM memory_spend ORDER BY id DESC LIMIT 1").fetchone()[0]
        assert 0 < held <= import_review.LIMIT


async def test_withdrawn_while_in_flight_charged_but_not_published(exported):
    j, _ = filled(exported)
    db, cfg = j.db, j.cfg
    chronicle.advance(db, cfg, "g:band")

    async def answer(req):
        msg = json.loads(json.loads(req.content)["input"])["messages"][0]
        with db:
            db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (msg["id"],))
        return result(item("隐去", "event", "已撤回", msg["id"], subject=msg["id"]))

    async with backend(answer) as rt:
        assert await import_review.process(j, rt)
    assert not db.execute("SELECT 1 FROM memory_versions").fetchone()
    assert db.execute("SELECT count(*) FROM memory_signals WHERE imported=1").fetchone() == (4,)
    assert db.execute("SELECT count(*) FROM memory_spend").fetchone() == (1,)


def test_import_permission_defaults_off_and_does_not_authorize_a_room(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert load(env={}).history.import_review_groups == []
    cfg = load(env={"KASUMI_IMPORT_REVIEW_GROUPS": "band, other"})
    assert cfg.history.import_review_groups == ["band", "other"]
    assert not chronicle.targets(cfg) and not cfg.history.model_search_groups


async def test_no_review_until_local_scan_and_no_duplicate_after_timeout(exported):
    j, _ = filled(exported)
    db, cfg = j.db, j.cfg
    chronicle.advance(db, cfg, "g:band", limit=17)
    calls = []

    class Interrupted:
        async def observe(self, options):
            calls.append(1)
            raise TimeoutError

    assert not await import_review.process(j, Interrupted())
    chronicle.advance(db, cfg, "g:band")
    with pytest.raises(TimeoutError):
        await import_review.process(j, Interrupted())
    assert not await import_review.process(Journal(cfg, j.archive), Interrupted())
    assert calls == [1] and db.execute("SELECT amount FROM memory_spend").fetchone()[0] > 0
    assert not db.execute("SELECT 1 FROM memory_versions").fetchone()


async def test_unsent_import_can_be_processed_once(exported):
    j, _ = filled(exported)
    db = j.db
    chronicle.advance(db, j.cfg, "g:band")

    async def disconnect(request):
        await request.extensions["trace"]("connection.connect_tcp.started", {})
        raise httpx.ConnectError("offline", request=request)

    async with backend(disconnect) as rt:
        with pytest.raises(openai.APIConnectionError):
            await import_review.process(j, rt)
    assert not db.execute("SELECT 1 FROM memory_import_review").fetchone()
    assert not db.execute("SELECT 1 FROM memory_extra").fetchone()
    assert db.execute("SELECT amount FROM memory_spend").fetchone() == (0,)
    async with backend(lambda _: result()) as rt:
        assert await import_review.process(j, rt)
        assert not await import_review.process(j, rt)
    assert db.execute("SELECT sum(amount) FROM memory_spend").fetchone() == (80000,)
