"""The subset of QQ Markdown used for chat, without actions or remote images."""

import re
from html import unescape
from urllib.parse import urlsplit

from kasumi.channels.inline import plain_text

_LINK = re.compile(r"(?<!!)\[([^\[\]\n<>]+)\]\((https?://[^\s<>\\()\[\]]+)\)", re.I)
_SPECIAL = re.compile(r"[\[<`]|(?:mqqapi|qqbot-media|javascript|data):", re.I)


def supported(text: str) -> bool:
    """Opt in only ordinary text, emphasis, lists, quotes and direct HTTP links."""
    if unescape(text) != text:
        return False
    for link in _LINK.finditer(text):
        try:
            url = urlsplit(link[2])
            if not url.hostname or url.username is not None or url.port == 0:
                return False
        except ValueError:
            return False
    # Only recognized links can contain a left bracket. This also excludes
    # reference links, image embeds and QQ client commands.
    return not _SPECIAL.search(_LINK.sub("", text))


def fallback(text: str) -> str:
    """Keep a readable answer if the platform declines the rich format."""
    text = plain_text(text)
    if "```" in text:
        return re.sub(r"(?m)^[ \t]*```[\w.+-]*[ \t]*$", "", text).strip()
    text = re.sub(
        r"\[([^\[\]\n]+)\]\((?:mqqapi|qqbot-media|javascript|data):[^)\n]*\)",
        r"\1",
        text,
        flags=re.I,
    )
    text = _LINK.sub(r"\1 (\2)", text)
    text = re.sub(r"(?m)^ {0,3}#{1,2} +", "", text)
    return re.sub(r"(\*\*|__|~~|`)([^\n]+?)\1", r"\2", text).strip()
