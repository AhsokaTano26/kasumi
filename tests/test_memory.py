from contextlib import closing

from kasumi.core.conversation import Peer
from kasumi.core.memory import recall
from kasumi.core.sessions import Store


def test_preferences_and_compressed_context_survive_restart(tmp_path):
    path = tmp_path / "chat.db"
    with closing(Store(path, 1, 1000)) as store:
        sid = store.active("a")
        for i in range(20):
            store.memory.command("a", "remember", f"项目 {i}")
            store.save("a", sid, f"计划 {i}", "答复" * 100, summary_chars=120)
    with closing(Store(path, 1, 1000)) as store:
        book = store.memory
        assert "项目 0" in book.command("a", "memory", "page 3")
        assert "项目" not in book.command("b", "memory", "")
        assert "计划 18" in book.summary("a", sid, 120)
        assert len(book.summary("a", sid, 1000)) <= 120
        assert not book.summary("b", sid, 120)
        assert "清空" in book.command("a", "forget", "all confirm")
        assert not book.entries("a")


def test_search_limits_priority_and_indirect_links(tmp_path):
    root = tmp_path / "memory"
    root.mkdir()
    private = tmp_path / "other"
    private.mkdir()
    (private / "test.md").write_text("不要泄露 private")
    (root / "1").symlink_to(private)
    (root / "shared").symlink_to(private)
    assert not recall(root, Peer("1", "a"), False, "private", [], 600)
    notes = ["其他"] * 12 + ["远期安排"]
    assert "远期安排" in recall(root, Peer("1", "b"), False, "什么安排", notes, 5)
    assert not recall(root, Peer("1", "b"), False, "什么安排", notes, 0)
