import pytest

from kasumi.core import commands
from kasumi.core.conversation import Message, Peer


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("/a", ("help", "")),
        ("/a help", ("help", "")),
        ("/a new 写一首歌\n关于春天", ("new", "写一首歌\n关于春天")),
        ("/k ls", ("ls", "")),
        ("/a bg", ("jobs", "")),
        ("/a side how", ("fork", "how")),
        ("/a cancel", ("stop", "")),
        ("/a MODEL switch model-A", ("model", "switch model-A")),
        ("/a 1", ("switch", "1")),
        ("/a 901efabc", ("switch", "901efabc")),
        ("/a 普通问题", ("ask", "普通问题")),
        ("/a 2 加 2", ("ask", "2 加 2")),
        ("/another", None),
        ("/ask hi", None),
        ("hi", None),
    ],
)
def test_commands_require_token_boundary_and_preserve_prompt(text, want):
    assert commands.parse(text) == want


@pytest.mark.parametrize("prefix", ["/a", "/k"])
def test_only_self_quota_queries_are_public_even_for_aliases_and_implicit_asks(prefix):
    peer = Peer("123", "guest", "group")
    public = {"quota", "额度", "limit", "QUOTA", "LiMit"}
    for body in sorted(commands._COMMANDS | commands._ALIASES.keys() | public) + [
        "",
        "1",
        "#12",
        "abc123de",
        "普通问题",
        "unknown",
        "bg 排队",
        "new 问题",
        "quota bob",
        "limit SET 2027-01-11 20",
        "额度\n/a status",
        "quota\n更多内容",
    ]:
        msg = Message(peer, "m", f"  {prefix}\t{body}  ")
        parsed = commands.parse(msg.text)
        assert parsed and commands.parse_incoming(msg, owner=True) == parsed
        if body in public:
            assert commands.parse_incoming(msg) == ("quota", "")
        else:
            assert commands.parse_incoming(msg) == commands.DENIED, msg.text
