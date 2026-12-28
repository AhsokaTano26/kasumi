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


def test_default_character_is_shared_but_custom_personas_can_replace_it(tmp_path):
    from kasumi.config import initialize

    access = Access(owners=["alice"])

    def voice(user, group=None):
        return chat.persona(tmp_path, chat.Peer("1", user, group), access).instructions

    for initialized in (False, True):
        if initialized:
            initialize(tmp_path)
        for prompt in (voice("alice"), voice("bob"), voice("alice", "g")):
            assert "户山香澄" in prompt and "Poppin'Party" in prompt and "吉他" in prompt
            assert "alice" not in prompt and "bob" not in prompt
    (tmp_path / "SOUL_LIGHT.md").write_text("我叫小雨")
    assert "我叫小雨" in voice("bob") and "户山香澄" not in voice("bob")
    assert "户山香澄" in voice("alice")


def test_smart_chat_folds_bursts_without_dropping_content_or_fragments(tmp_path):
    text = "哇！[[split]]你真的弹下来了！[[split]]哪一段最开心？"
    assert chat.bubbles(text, {}, Chat()) == ["哇！", "你真的弹下来了！\n哪一段最开心？"]
    assert chat.bubbles(text, {}, Chat(), group=True) == ["哇！\n你真的弹下来了！\n哪一段最开心？"]
    assert len(chat.bubbles(text, {}, Chat(), style="short", group=True)) == 3
    assert len(chat.bubbles(text, {}, Chat(), style="plain", group=True)) == 3
    sticker = tmp_path / "hey.png"
    assert chat.bubbles("哇！[sticker:hey]来啦！", {"hey": sticker}, Chat(), group=True) == [
        "哇！",
        sticker,
        "来啦！",
    ]
    long = "先从这个和弦开始。" * 35
    assert "".join(chat.bubbles(long, {}, Chat(), group=True)) == long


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


@pytest.mark.parametrize("markdown", [True, False])
def test_playful_final_parenthesis_stays_with_its_sentence(markdown):
    short = Chat(bubble_style="short")
    for text in ("我就再听一遍（", "我就再听一遍！（", "我就再听一遍！ （"):
        assert chat.bubbles(text, {}, short, markdown=markdown) == [text]
    assert chat.bubbles("再听一遍！（真的）", {}, short, markdown=markdown) == [
        "再听一遍！",
        "（真的）",
    ]
    quoted = "原文「答应了（）」和 f()"
    assert chat.bubbles(quoted, {}, short, markdown=markdown) == [quoted]


def test_markdown_maintains_structure_and_removes_only_internal_control_markers():
    body = "## 今天\n\n" + "- 试试 **这个节奏！**\n" * 8 + "- [曲谱](https://example.com/score)"
    raw = "<analysis>私密</analysis>" + body + "[[split]]**加油！**[[noreply]]"
    assert chat.bubbles(raw, {}, Chat(), markdown=True) == [body, "**加油！**"]
    assert chat.bubbles(raw, {}, Chat(), markdown=True, style="short") == [body, "**加油！**"]
    assert chat.bubbles("**早安！**[[split]]来啦！", {}, Chat(), markdown=True, group=True) == [
        "**早安！**\n来啦！"
    ]
    assert chat.bubbles("**早安！**", {}, Chat()) == ["早安！"]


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


@pytest.mark.parametrize(
    "span",
    [
        "[指法](https://example.org/handbook)",
        "**这是要完整保留的重点**",
        "~~之前的安排~~",
    ],
)
def test_qq_markdown_wraps_before_a_link_or_emphasis_that_fits_another_bubble(span):
    first = "甲" * 58
    text = first + span + " 再见"
    assert chat.bubbles(text, {}, Chat(bubble_chars=64), markdown=True) == [first, span + " 再见"]
    assert (
        chat.bubbles(text, {}, Chat(bubble_chars=64, max_bubbles=1), markdown=True)[0].count("**")
        % 2
        == 0
    )


def test_qq_markdown_wraps_a_list_at_newlines_and_never_sends_an_empty_fence():
    first = "甲" * 57
    rest = "1. 第一项要保留完整\n2. 第二项"
    assert chat.bubbles(first + "\n" + rest, {}, Chat(bubble_chars=64), markdown=True) == [
        first,
        rest,
    ]
    assert chat.bubbles("```\n[[noreply]]\n```", {}, Chat(), markdown=True) == []


def test_short_first_line_does_not_waste_the_remaining_reply_budget():
    text = "答\n" + "一" * 120
    parts = chat.bubbles(
        text, {}, Chat(bubble_chars=64, max_bubbles=2, bubble_style="plain"), markdown=True
    )
    assert len(parts) == 2 and "".join(parts) == text


def test_fenced_code_keeps_indentation_at_the_start_of_each_new_bubble():
    code = "def foo():\n" + '    item_one = "hello world"\n' * 5 + "    return item_one"
    parts = chat.bubbles("```python\n" + code + "\n```", {}, Chat(bubble_chars=64), markdown=True)
    assert "\n".join(parts) == code
