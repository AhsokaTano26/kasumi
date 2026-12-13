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


def test_smart_bubbles_short_mode_urls_brackets_and_markup():
    short = Chat(bubble_style="short", bubble_chars=96)
    url = "https://example.org/music?id=42&list=abc"
    first = "先看看（真的？好呀！）这个链接 " + url + "。"
    message = first + "然后再告诉我结果！"
    pieces = chat.bubbles(message, {}, short)
    assert pieces == [first, "然后再告诉我结果！"]
    assert chat.bubbles(message, {}, Chat(bubble_style="plain")) == [message]
    assert chat.bubbles(" **好的**！[[split]]收到。", {}, short) == ["好的！", "收到。"]
    assert chat.bubbles(" <think>隐藏内容</think> 明白", {}, short) == ["明白"]
    assert chat.bubbles("[[NOREPLY]]。", {}, short) == []
    assert chat.bubbles("有正文。\n[[noreply]]！", {}, Chat()) == ["有正文。"]
    assert chat.bubbles("```python\nprint(1)\n```", {}, short) == ["print(1)"]


def test_smart_bubbles_do_not_lose_text_to_stickers_or_short_breaks(tmp_path):
    short = Chat(bubble_style="short", bubble_chars=64, max_bubbles=2)
    msg = "第一句话。" * 18
    parts = chat.bubbles(msg, {}, short)
    assert len(parts) <= 2 and "".join(parts).replace("\n", "") == msg
    parts = chat.bubbles("[sticker:happy][sticker:happy]重要信息", {"happy": tmp_path / "s"}, short)
    assert "重要信息" in str(parts)
    link = "https://example.org/" + "x" * 44
    parts = chat.bubbles("看看这个 " + link + " 好用", {}, Chat(bubble_chars=64))
    assert link in parts


def test_long_punctuation_and_incomplete_thought_dont_leak():
    assert chat.bubbles("你好<think>private", {}, Chat()) == ["你好"]
    assert chat.bubbles("<analysis>private</analysis>正文", {}, Chat()) == ["正文"]
    assert (
        chat.bubbles("链接 https://example.org/" + "a" * 100 + "。", {}, Chat(bubble_chars=64))[
            0
        ].find("https://")
        < 0
    )
