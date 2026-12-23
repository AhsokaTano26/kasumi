"""Follow complete Kasumi log records in the foreground terminal only."""

import os
import re
import stat
from collections import deque
from pathlib import Path

# A slow terminal should catch up to the newest events rather than replaying
# an unbounded backlog. A split UTF-8 sequence stays in the unfinished line.
_LIMIT = 64 * 1024
_MAX_LINE = 8192
_RECORD = re.compile(
    r"^\d{4}-\d\d-\d\d (\d\d:\d\d:\d\d),\d{3} (DEBUG|INFO|WARNING|ERROR|CRITICAL) "
    r"kasumi(?:\.[a-zA-Z0-9_]+)* (.+)$"
)
_PRIVATE = re.compile(
    r"(?i)https?://|data:|authorization|bearer\s|api[_-]?key|password|secret|"
    r"(?:^|[\s_.-])(?:access[_-]?)?token\s*[:=]|sk-[\w-]{6,}|[a-z0-9_-]{28,}|"
    r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]"
)
_USAGE = re.compile(r"^(#\d+(?:\+#\d+)*|-) 生成(完成|超时|失败|取消) ")


def _record(raw: bytes) -> tuple[str, str, str] | None:
    if not raw or len(raw) > _MAX_LINE:
        return None
    text = raw.removesuffix(b"\r").decode("utf8", errors="replace")
    match = _RECORD.fullmatch(text)
    if not match:
        # Ignore subprocess output, third-party logs and traceback continuations.
        return None
    stamp, level, body = match.groups()
    if _PRIVATE.search(body):
        return stamp, level, "[详情已隐藏]"
    if usage := _USAGE.match(body):
        # Put the useful fields before the clipping boundary of an 80-column terminal.
        fields = dict(word.split("=", 1) for word in body.split() if "=" in word)
        parts = [usage[0].strip(), fields.get("模型耗时", "")]
        if usage[2] != "完成":
            parts.extend(fields.get(k, "") for k in ("原因", "阶段", "错误码"))
        for key, label in (
            ("input_tokens", "入"),
            ("output_tokens", "出"),
            ("cached_tokens", "缓存"),
            ("web_search_calls", "搜索"),
        ):
            if key in fields:
                parts.append(f"{label} {fields[key]}")
        body = "  ".join(filter(None, parts))
    return stamp, level, body


class LogFeed:
    """Read a private regular file from the start of this panel's lifetime."""

    def __init__(self, path: Path):
        self.path = path.absolute()
        self.rows: deque[tuple[str, str, str]] = deque(maxlen=128)
        self._reset()
        self._read(start=True)

    def _reset(self):
        self.rows.clear()
        self.identity = None
        self.offset = 0
        self.marker = b""
        self.partial: bytes | None = b""

    def latest(self) -> tuple[tuple[str, str, str], ...]:
        self._read()
        return tuple(self.rows)

    def _read(self, *, start=False):
        try:
            if self.path.resolve(strict=True) != self.path:
                self._reset()
                return
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(self.path, flags), "rb") as stream:
                info = os.fstat(stream.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_nlink != 1
                    or info.st_uid != os.getuid()
                    or info.st_mode & 0o077
                ):
                    self._reset()
                    return
                identity = info.st_dev, info.st_ino
                size = info.st_size
                # Detect both rename and copy-truncate, including when the
                # replacement is already longer than the previous file.
                stream.seek(self.offset - len(self.marker))
                if (
                    self.identity != identity
                    or size < self.offset
                    or stream.read(len(self.marker)) != self.marker
                ):
                    self._reset()
                    self.identity = identity
                if start:
                    self.offset = size
                    stream.seek(max(0, size - 64))
                    self.marker = stream.read(min(size, 64))
                    if size and not self.marker.endswith(b"\n"):
                        self.partial = None
                    return
                if size == self.offset:
                    return
                if size - self.offset > _LIMIT:
                    self.offset = size - _LIMIT
                    self.partial = None
                    self.rows.clear()
                stream.seek(self.offset)
                data = stream.read(size - self.offset)
                self.offset += len(data)
                self.marker = (self.marker + data)[-64:]
        except (OSError, ValueError, RuntimeError):
            # A disappearing, unreadable or unsafe log must not stop QQ.
            self._reset()
            return
        if self.partial is None:
            _, end, data = data.partition(b"\n")
            if not end:
                return
        else:
            data = self.partial + data
        *lines, rest = data.split(b"\n")
        self.partial = rest if len(rest) <= _MAX_LINE else None
        for line in lines:
            if row := _record(line):
                self.rows.append(row)
