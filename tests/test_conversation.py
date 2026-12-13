import pytest

from kasumi.config import Access, Chat
from kasumi.core import conversation as chat


def test_peer_separates_bot_group_and_sender():
    owner = chat.Peer("1", "a")
    group = chat.Peer("1", "a", "g")
    peers = [owner, group, chat.Peer("1", "a", "j"), chat.Peer("1", "b", "g"), chat.Peer("2", "a")]
    assert len({p.key for p in peers}) == 5
    access = Access(owners=["a"], allowed_users=["b"], allowed_groups=["g"])
    assert owner.allowed(access) and owner.owner(access)
    assert group.allowed(access) and not group.owner(access)
    assert not peers[2].allowed(access) and peers[3].allowed(access)
    assert not chat.Peer("1", "c").allowed(access)
    assert not owner.allowed(Access(ignored_users=["a"], owners=["a"]))
    assert not owner.allowed(Access(private=False))
    assert not group.allowed(Access(groups=False))
    assert chat.Peer("terminal", "local").owner(Access())
    for user in ("../p", "", ":a/b", "not a name"):
        with pytest.raises(ValueError):
            chat.Peer("1", user)


def test_persona_changes_are_loaded_without_crossing_private_boundaries(tmp_path):
    (tmp_path / "SOUL.md").write_text("OWNER-SOUL")
    (tmp_path / "SOUL_LIGHT.md").write_text("PUBLIC-SOUL")
    memory = tmp_path / "memory"
    memory.mkdir()
    (memory / "1").mkdir()
    (memory / "1" / "alice.md").write_text("ALICE-MEM")
    (memory / "1" / "bob.md").write_text("BOB-MEM")
    (memory / "1" / "bobby.md").write_text("BOBBY-MEM")
    access = Access(owners=["alice"])

    def prompt(user, group=None, app="1"):
        return chat.persona(tmp_path, chat.Peer(app, user, group), access).instructions

    assert "ALICE-MEM" in prompt("alice") and "OWNER-SOUL" in prompt("alice")
    assert "BOB-MEM" in prompt("bob") and "BOBBY-MEM" not in prompt("bob")
    assert "ALICE-MEM" not in prompt("bob") and "OWNER-SOUL" not in prompt("bob")
    assert "BOB-MEM" not in prompt("bob", app="2")
    assert "PUBLIC-SOUL" in prompt("alice", "g") and "OWNER-SOUL" not in prompt("alice", "g")
    assert "ALICE-MEM" not in prompt("alice", "g")
    (tmp_path / "SOUL_LIGHT.md").write_text("NEW")
    assert "NEW" in prompt("bob")


def test_stickers_only_resolve_public_files_and_silence_must_be_explicit(tmp_path):
    folder = tmp_path / "stickers"
    folder.mkdir()
    smile = folder / "smile.png"
    smile.write_bytes(b"png")
    private = tmp_path / "private.png"
    private.write_bytes(b"sensitive")
    (folder / "alias.png").symlink_to(private)
    (folder / "ignore.txt").write_text("not an image")
    context = chat.persona(tmp_path, chat.Peer("1", "a"), Access())
    assert context.stickers == {"smile": smile}
    assert "smile" in context.instructions and "alias" not in context.instructions
    assert chat.bubbles("早上好[[split]]今天如何？[sticker:smile]", context.stickers, Chat()) == [
        "早上好",
        "今天如何？",
        smile,
    ]
    assert chat.bubbles(" [[noreply]] ", {}, Chat()) == []
    assert chat.bubbles("前[[noreply]]后", {}, Chat()) == ["前后"]
    assert chat.bubbles("OK[sticker:../private][sticker:missing]", context.stickers, Chat()) == [
        "OK"
    ]


def test_bubble_budget_folds_extra_breaks_before_truncating():
    assert chat.bubbles("a[[split]]b[[split]]c", {}, Chat(max_bubbles=2)) == ["a", "b\nc"]
    pieces = chat.bubbles("字" * 100, {}, Chat(bubble_chars=64))
    assert "".join(pieces) == "字" * 100
    assert max(map(len, pieces)) <= 64
    limited = chat.bubbles("字" * 300, {}, Chat(bubble_chars=64, max_bubbles=5))
    assert len(limited) == 4 and "截断" in limited[-1] and len(limited[-1]) <= 64
    assert len(chat.bubbles("字" * 300, {}, Chat(bubble_chars=64, max_bubbles=5), group=True)) == 5


def test_progress_leaves_room_for_final_text():
    parts = chat.bubbles("a[[split]]b[[split]]c", {}, Chat(), used=2)
    assert parts == ["a", "b\nc"]
    assert chat.bubbles("answer", {}, Chat(max_bubbles=1), used=1) == []
