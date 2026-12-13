import pytest

from kasumi.core import commands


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
