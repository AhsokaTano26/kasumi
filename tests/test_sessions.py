from contextlib import closing

import pytest

from kasumi.core import sessions


@pytest.fixture
def store(tmp_path):
    with closing(sessions.Store(tmp_path / "state" / "history.sqlite", 2, 100)) as value:
        yield value


def test_resume_switch_and_model_selection_are_scoped_and_durable(tmp_path):
    db = tmp_path / "state" / "history.sqlite"
    with closing(sessions.Store(db, 10, 1000)) as state:
        main = state.active("p1")
        state.save("p1", main, "你好", "早上好")
        state.set_model("p1", "mini")
        other = state.start("p1")
        assert state.history("p1", other) == []
        assert state.active("p2") not in (main, other)
        assert not state.switch("p2", main)
        assert state.history("p2", main) == []
        assert state.model("p2") is None
    assert db.stat().st_mode & 0o077 == 0
    with closing(sessions.Store(db, 10, 1000)) as state:
        assert state.active("p1") == other
        assert state.model("p1") == "mini"
        assert [s.id for s in state.recent("p1")] == [other, main]
        assert state.switch("p1", "2") and state.active("p1") == main
        assert state.history("p1", main) == [("你好", "早上好")]
        assert state.switch("p1", other[:8])
        assert state.active("p1") == other
        assert not state.switch("p1", "0")
        assert not state.switch("p1", "999")
        assert state.active("p1") == other


def test_branch_copies_complete_turns_only_and_does_not_change_parent(store):
    main = store.active("a")
    for i in range(4):
        store.save("a", main, str(i), "ok")
    side = store.start("a", parent=main, promote=False)
    assert store.history("a", side) == [("2", "ok"), ("3", "ok")]
    store.save("a", side, "independent", "side")
    assert store.active("a") == main
    assert store.history("a", main) == [("2", "ok"), ("3", "ok")]
    fork = store.start("a", parent=main)
    assert store.active("a") == fork
    assert store.history("a", fork) == [("2", "ok"), ("3", "ok")]
    assert store.history("a", side)[-1] == ("independent", "side")
    assert store.recent("a")[0].turns == 4
    with pytest.raises(ValueError):
        store.start("b", parent=main)
    with pytest.raises(ValueError):
        store.save("b", main, "overwrite", "bad")
    assert store.history("a", main)[-1] == ("3", "ok")


@pytest.mark.parametrize(
    ("turns", "chars", "expected"),
    [(0, 100, []), (5, 0, []), (3, 5, [("3", "33")]), (2, 100, [("2", "22"), ("3", "33")])],
)
def test_history_respects_both_budgets(tmp_path, turns, chars, expected):
    with closing(sessions.Store(tmp_path / "db", turns, chars)) as state:
        sid = state.active("one")
        for i in ("1", "2", "3"):
            state.save("one", sid, i, i * 2)
        assert state.history("one", sid) == expected


def test_clear_removes_only_current_peers_conversations_and_model(store):
    first = store.active("a")
    store.save("a", first, "private", "ok")
    store.set_model("a", "special")
    store.start("a")
    second = store.active("b")
    store.clear("a")
    assert store.recent("a") == []
    assert store.model("a") is None
    assert not store.switch("a", first)
    assert store.active("b") == second


def test_replayed_messages_are_ignored_after_restart_without_cross_chat_collisions(tmp_path):
    db = tmp_path / "sessions.db"
    with closing(sessions.Store(db, 2, 10)) as store:
        assert store.accept("a", "123")
        assert not store.accept("a", "123")
        assert store.accept("b", "123")
    with closing(sessions.Store(db, 2, 10)) as store:
        assert not store.accept("a", "123")


def test_activity_is_scoped_bounded_and_cleared(store):
    for i in range(10):
        store.log_turn("p1", str(i), "主线", "已完成", i)
    store.log_turn("p2", "different", "主线", "失败", 3)
    assert [item[0] for item in store.activity("p1")] == list("987654")
    store.clear("p1")
    assert store.activity("p1") == []
    assert store.activity("p2") == [("different", "主线", "失败", 3)]
