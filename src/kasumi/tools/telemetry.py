"""Read a fixed, private log tail. Only predefined counters leave this module."""

import os
import re
import stat
import time
from collections import Counter
from pathlib import Path

from kasumi.metrics import Counters

_LIMIT = 2 * 1024 * 1024
_ENTRY = re.compile(
    r"^([0-9-]{10} [0-9:]{8}),[0-9]{3} (?:INFO|WARNING|ERROR) kasumi\.([a-z_.]{1,64}) (.+)$"
)
_NUMBER = re.compile(
    r"(?:^| )(input_tokens|cached_tokens|cache_write_tokens|模型耗时|共同历史消息|"
    r"cache_missed_tokens|comparison_reusable_tokens|历史|图片|收到|成功)=([0-9]{1,10})(?:ms)?(?= |$)"
)
_GENERATION = re.compile(r"(?:#[0-9]+(?:\+#[0-9]+)*|-) 生成(完成|超时|失败|取消) ")
_EVENTS = {
    "channels.qq": {
        "发送成功 ": "sent",
        "发送未确认 ": "unconfirmed",
        "改发纯文本 ": "markdown_fallback",
        "QQ 附件读取失败": "attachment_error",
    },
    "channels.gateway": {"将在 ": "reconnect", "QQ WebSocket 已就绪": "ready"},
    "channels.elements": {"收到消息 ": "received"},
    "core.engine": {
        "已过滤 ": "filtered",
        "仅归档 ": "archived",
        "不回复 ": "silent",
        "跳过图片 ": "image_skipped",
    },
    "runtime.streams": {"模型重试 ": "retries"},
}
_CHANGES = {
    "首次": "first",
    "模型或工具": "tools_changed",
    "常驻指令": "instructions_changed",
    "历史问": "history_changed",
    "历史答": "history_changed",
    "历史追加": "appended",
    "背景": "context_changed",
    "本轮": "question_changed",
    "相同": "same",
    "长度": "length_changed",
}


def _tail(home: Path) -> bytes:
    if os.name != "posix":
        return b""
    path = home.resolve() / "background" / "kasumi.log"
    if path.resolve(strict=True) != path:
        return b""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
        ):
            return b""
        offset = max(0, info.st_size - _LIMIT)
        stream.seek(offset)
        data = stream.read(_LIMIT)
    return data.partition(b"\n")[2] if offset else data


class _Summary:
    def __init__(self):
        self.events = Counter()
        self.usage = Counters()
        self.reads = Counter()

    def add(self, logger: str, body: str):
        for prefix, field in _EVENTS.get(logger, {}).items():
            if body.startswith(prefix):
                self.events[field] += 1
                return
        if logger == "runtime.usage" and (match := _GENERATION.match(body)):
            stage = {"完成": "completed", "超时": "timeouts", "失败": "failed", "取消": "cancelled"}
            self.events[stage[match[1]]] += 1
            row = {k: int(v) for k, v in _NUMBER.findall(body)}
            if "模型耗时" in row:
                self.events["max_ms"] = max(self.events["max_ms"], row["模型耗时"])
            if match[1] == "完成":
                before = self.usage.cache_records
                self.usage.cache([row])
                if self.usage.cache_records > before:
                    self.reads[row["cached_tokens"]] += 1
        elif logger == "runtime.cache" and body.startswith("缓存对照 "):
            self.events["comparisons"] += 1
            tags = dict(part.split("=", 1) for part in body.split() if "=" in part)
            if change := _CHANGES.get(tags.get("首差")):
                self.events[change] += 1
            for kind in ("cache_hit", "cache_miss", "comparison_response_not_found", "unavailable"):
                if tags.get("diagnostic") == kind:
                    self.events[kind] += 1
            if tags.get("reason") in ("input_changed", "tools_changed", "cache_expired"):
                self.events["server_" + tags["reason"]] += 1
            for name, value in _NUMBER.findall(body):
                if name == "共同历史消息":
                    self.events["max_shared_messages"] = max(
                        self.events["max_shared_messages"], int(value)
                    )
                elif name in ("cache_missed_tokens", "comparison_reusable_tokens"):
                    self.events[name] += int(value)
        elif logger == "core.harness" and body.startswith("模型输入 "):
            fields = dict(_NUMBER.findall(body))
            self.events["model_inputs"] += 1
            self.events["max_history"] = max(self.events["max_history"], int(fields.get("历史", 0)))
            self.events["images_to_model"] += int(fields.get("图片", 0))
        elif logger == "core.engine" and body.startswith("读取图片 "):
            fields = dict(_NUMBER.findall(body))
            self.events["images_received"] += int(fields.get("收到", 0))
            self.events["images_loaded"] += int(fields.get("成功", 0))

    def report(self) -> dict[str, int]:
        result = dict(self.events)
        if self.reads:
            tokens, count = self.reads.most_common(1)[0]
            result.update(
                cache_records=self.usage.cache_records,
                cache_input=self.usage.cache_input,
                cached=self.usage.cached,
                write_records=self.usage.write_records,
                cache_written=self.usage.cache_written,
                zero_hits=self.reads[0],
                modal_read=tokens,
                modal_count=count,
            )
        return result


def summaries(home: Path, started: int) -> dict[str, dict[str, int]]:
    """Separate the current process from older runs. Never return a log line or an ID."""
    current, before = _Summary(), _Summary()
    cutoff = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started))
    try:
        lines = _tail(home).split(b"\n")
    except (OSError, RuntimeError):
        return {}
    for raw in lines:
        if len(raw) > 4096:
            continue
        if m := _ENTRY.fullmatch(raw.decode("utf-8", errors="replace")):
            (current if m[1] >= cutoff else before).add(m[2], m[3])
    return {"current": current.report(), "before": before.report()}
