"""Turn a model's reply into bounded, readable QQ messages."""

import re
from pathlib import Path

from kasumi.config import Chat
from kasumi.core.drawing import GeneratedImage
from kasumi.core.local_images import LocalImage, select
from kasumi.core.sticker_store import SavedSticker

type Bubble = str | Path | LocalImage | GeneratedImage | SavedSticker

_URL = re.compile(r"https?://[^\s，。！？；、（）【】《》「」“”<>]+", re.I)
_INLINE = re.compile(
    r"\[([^\[\]\n]+)\]\((https?://[^\s()\[\]<>]+)\)|\*\*[^*\n]+\*\*|__[^_\n]+__|~~[^~\n]+~~|"
    + _URL.pattern,
    re.I,
)
_FENCE = re.compile(r"(?m)^[ \t]*```([\w.+-]*)[ \t]*\r?$")
_CONTROL = re.compile(r"(\[\[split\]\]|\[(?:sticker|image):[^\]\n]*\])")
_THOUGHT = re.compile(r"<(think|thinking|analysis)\b[^>]*>.*?(?:</\1\s*>|\Z)", re.I | re.S)
_STRUCTURED = re.compile(r"(?m)^ {0,3}(?:#{1,2}|[-+*>]|\d+\.)\s|```|\*\*|__|~~|\]\(")
_OPEN = "（([【《「『“‘"
_CLOSE = "）)]】》」』”’"
_END = "？！。!?…"
_SUFFIX = "\n…（已截断，可请我继续）"


class LiteralCode(str):
    """A single plain-text bubble whose operators must survive rich-text conversion."""


def _sections(text: str) -> list[tuple[bool, str]]:
    """Unwrap Markdown, show plain diagrams as quotes and isolate actual source code."""
    sections = []
    prose = []
    cursor = 0
    fences = _FENCE.finditer(text)
    for opening in fences:
        prose.append(text[cursor : opening.start()])
        closing = next(fences, None)
        body = text[opening.end() : closing.start() if closing else len(text)].strip("\r\n")
        cursor = closing.end() if closing else len(text)
        language = opening[1].lower()
        if language in ("md", "markdown"):
            prose.append(body)
        elif language in ("text", "txt", "plaintext") and not re.search(r"\*\*|__|~~", body):
            quoted = _CONTROL.sub(lambda m: m[0].replace("[", "［"), body)
            prose.append("\n".join("> " + line for line in quoted.splitlines()))
        else:
            if prior := "".join(prose).strip():
                sections.append((False, prior))
            prose.clear()
            if body.strip():
                sections.append((True, body))
    prose.append(text[cursor:])
    if tail := "".join(prose).strip():
        sections.append((False, tail))
    return sections


def has_code(text: str) -> bool:
    return bool(_FENCE.search(text))


def clean_reply(text: str, *, markdown: bool = False) -> str:
    text = _THOUGHT.sub("", text).strip()
    text = re.sub(r"(?im)^[ \t`\"'“”]*\[\[noreply\]\][ \t`\"'“”。.！!]*$", "", text)
    text = re.sub(r"(?i)\[\[noreply\]\]", "", text)
    if has_code(text):
        # Keep the boundaries in history so /a last also sends code literally.
        literal = _FENCE.sub("", text).strip()
        return text.strip() if markdown and literal else literal
    if markdown:
        return text.strip()
    return re.sub(r"\*\*([^*\n]+)\*\*", r"\1", text).strip()


def _cut(text: str, start: int, size: int, style: str, spans: re.Pattern[str]) -> int:
    """Choose a readable cut without breaking a URL or a short parenthesis."""
    end = min(len(text), start + size)
    target = 1 if style == "short" else min(100, size // 2)
    if end == len(text) and (
        style in {"plain", "packed"} or style == "smart" and end - start <= target
    ):
        return end
    if style == "plain" and (line := text.rfind("\n", start + 1, end + 1)) > start:
        return line + 1 if line < end else end
    depth = 0
    previous = 0
    i = start
    while i < end:
        if span := spans.match(text, i):
            if span.end() > end:
                return i if i > start else end
            i = span.end()
            previous = i
            continue
        ch = text[i]
        i += 1
        if style == "packed":
            continue
        if ch in _OPEN:
            depth += 1
        elif ch in _CLOSE:
            depth = max(0, depth - 1)
        elif depth == 0:
            strong = ch in _END or ch == "\n" or (ch == "." and i < len(text) and text[i].isspace())
            if strong:
                while i < end and text[i] in _END + _CLOSE:
                    i += 1
                if style != "plain" and i - start >= target:
                    # A trailing playful “（” belongs to the preceding sentence.
                    if end == len(text) and text[i:].strip() == "（":
                        return end
                    return i
            if strong or ch.isspace() or ch in "，、；,;":
                previous = i
    if end == len(text) or style == "packed":
        return end
    return previous if previous > start else end


def _wrap(
    body: str, size: int, style: str, prefix: str = "", *, markdown: bool = False
) -> list[str]:
    spans = _INLINE if markdown else _URL

    def fit_span(m: re.Match[str]) -> str:
        if len(m[0]) <= size:
            return m[0]
        if markdown and m[1]:
            return m[1] + "\n" + (m[2] if len(m[2]) <= size else "（链接过长，已省略）")
        if m[0].startswith(("**", "__", "~~")):
            return m[0][2:-2]
        return "（链接过长，已省略）"

    body = spans.sub(fit_span, body)
    pieces = []
    start = 0
    while start < len(body):
        stop = _cut(body, start, size, style, spans)
        if not start and prefix and body.startswith(prefix):
            stop = max(stop, len(prefix))
        chunk = body[start:stop]
        # A leading indent after a line break belongs to the next line of code.
        if style == "plain" and start and body[start - 1] == "\n":
            chunk = chunk.rstrip()
        else:
            chunk = chunk.strip()
        if chunk:
            pieces.append(chunk)
        start = stop
    return pieces


def _fit(
    parts: list[Bubble], size: int, limit: int, prefix: str = "", *, markdown: bool = False
) -> list[Bubble]:
    if len(parts) <= limit:
        return parts
    tail = "\n".join(item for item in parts[limit - 1 :] if isinstance(item, str))
    if len(tail) <= size:
        return [*parts[: limit - 1], tail] if tail else parts[:limit]
    # Fall back to the hard character budget before dropping any text.
    merged = "\n".join(item for item in parts if isinstance(item, str))
    chunks = _wrap(merged, size, "plain", prefix, markdown=markdown)
    if len(chunks) <= limit:
        return list(chunks)
    end = chunks[limit - 1]
    cut = min(len(end), size - len(_SUFFIX))
    for span in (_INLINE if markdown else _URL).finditer(end):
        if span.start() < cut < span.end():
            cut = span.start()
            break
    return [*chunks[: limit - 1], end[:cut].rstrip() + _SUFFIX]


def bubbles(
    text: str,
    stickers: dict[str, Path | SavedSticker],
    chat: Chat,
    *,
    group: bool = False,
    used: int = 0,
    style: str | None = None,
    images: dict[str, Path] | None = None,
    prefix: str = "",
    markdown: bool = False,
) -> list[Bubble]:
    limit = min(chat.max_bubbles, 5 if group else 4) - used
    if limit <= 0:
        return []
    size = chat.bubble_chars
    style = style or chat.bubble_style
    if markdown and has_code(text):
        sections = _sections(clean_reply(text, markdown=True))
        if any(code for code, _ in sections):
            # Keep a short lead-in with a literal example. For a formatted explanation,
            # only the intervening code needs a text bubble.
            rich = any(not code and (_STRUCTURED.search(s) or len(s) > 60) for code, s in sections)
            if rich:
                mixed: list[Bubble] = []
                for code, body in sections:
                    if code:
                        mixed.extend(LiteralCode(p) for p in _wrap(body, size, "plain"))
                    else:
                        mixed.extend(
                            bubbles(
                                body,
                                stickers,
                                chat,
                                group=group,
                                style="plain",
                                images=images,
                                prefix=prefix if not mixed else "",
                                markdown=True,
                            )
                        )
                mixed = _one_sticker(mixed)
                if len(mixed) <= limit:
                    return mixed
            # When separate sends would exceed QQ's reply quota, preserve all the code
            # and as much prose as fits, without interpreting text inside source files.
            literal = "\n".join(s if code else clean_reply(s) for code, s in sections)
            chunks = _fit(list(_wrap(literal, size, "plain", prefix)), size, limit, prefix)
            return [LiteralCode(chunk) for chunk in chunks if isinstance(chunk, str)]
        text = "\n".join(s for _, s in sections)
    if has_code(text):
        markdown, style = False, "plain"
    cleaned = clean_reply(text, markdown=markdown)
    tokens = _CONTROL.split(cleaned)
    parts: list[Bubble] = []
    for token in tokens:
        if token.startswith("[sticker:"):
            if image := stickers.get(token[9:-1]):
                parts.append(image)
        elif token.startswith("[image:"):
            if photo := select(images or {}, token[7:-1]):
                parts.append(photo)
            elif images:
                parts.append("[图片不可用]")
        elif token != "[[split]]" and token.strip():
            # Keep short lists and emphasis with their body until a hard limit.
            mode = "plain" if markdown and _STRUCTURED.search(token) else style
            parts.extend(
                _wrap(token.strip(), size, mode, prefix if not parts else "", markdown=markdown)
            )
    parts = _one_sticker(parts)
    # A few words split into several notifications read poorly, especially in
    # groups. Preserve deliberate short/plain mode, stickers and long answers.
    if style == "smart" and len(parts) > 1 and all(isinstance(p, str) for p in parts):
        if sum(map(len, parts)) + len(parts) - 1 <= min(size, 100):
            limit = min(limit, 1 if group else 2)
    if (
        len(parts) > limit
        and sum(len(s) + 1 for s in parts[limit - 1 :] if isinstance(s, str)) > size + 1
    ):
        # Reflow the original text without adding newlines at soft breaks.
        original = _CONTROL.sub("\n", cleaned).strip()
        mode = "packed" if len(original) <= size * limit else "plain"
        parts = _wrap(original, size, mode, prefix, markdown=markdown)
    return _fit(parts, size, limit, prefix, markdown=markdown)


def _one_sticker(parts: list[Bubble]) -> list[Bubble]:
    chosen = False
    result = []
    for part in parts:
        if isinstance(part, Path | SavedSticker):
            if chosen:
                continue
            chosen = True
        result.append(part)
    return result


def fit_stream(
    parts: list[Bubble], prefix: str, remaining: int | None, chat: Chat, used: int
) -> list[Bubble]:
    """Preserve an acknowledged prefix even if QQ reports less space than expected."""
    if not prefix or remaining is None or not parts or not isinstance(parts[0], str):
        return parts
    first = parts[0]
    boundary = len(prefix) + remaining
    if len(first) <= boundary:
        return parts
    left = min(4, chat.max_bubbles) - used - 1
    if left <= 0:
        suffix = _SUFFIX if remaining >= len(_SUFFIX) else "…"[:remaining]
        return [first[: boundary - len(suffix)] + suffix]
    return [first[:boundary], *_fit([first[boundary:], *parts[1:]], chat.bubble_chars, left)]
