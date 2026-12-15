"""Read a fixed, private log tail. Return numbers and allowlisted event categories."""

import os
import re
import stat
import time
from collections import Counter, deque
from dataclasses import asdict, dataclass, field
from pathlib import Path

from kasumi.core.image_errors import ImageFailure
from kasumi.metrics import Counters

_LIMIT = 2 * 1024 * 1024
_ENTRY = re.compile(
    r"^([0-9-]{10} [0-9:]{8}),[0-9]{3} (?:INFO|WARNING|ERROR) kasumi\.([a-z_.]{1,64}) (.+)$"
)
_NUMBER = re.compile(
    r"(?:^| )(input_tokens|cached_tokens|cache_write_tokens|模型耗时|共同历史消息|"
    r"cache_missed_tokens|comparison_reusable_tokens|历史|图片|收到|成功)=([0-9]{1,10})(?:ms)?(?= |$)"
)
_REF = r"(?:#[0-9]+(?:\+#[0-9]+)*|-)"
_GENERATION = re.compile(_REF + r" 生成(完成|超时|失败|取消) ")
_IMAGE = re.compile(
    rf"图片下载(失败|重试) {_REF} 序号=[0-9]{{1,3}} 尝试=([12]) "
    r"耗时=([0-9]{1,9})ms 原因=(.+)"
)
_RECOVERY = re.compile(rf"图片下载恢复 {_REF} 序号=[0-9]{{1,3}} 尝试=2 来源=(?:当前附件|同群原图)")
_RATE = re.compile(
    r" 错误码=(rate_limit_exceeded|insufficient_quota|credit_balance_exhausted)(?= |$)"
)
_ERRORS = {
    "unconfirmed",
    "markdown_fallback",
    "attachment_error",
    "reconnect",
    "image_skipped",
    "retries",
}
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


type Event = dict[str, str | int]


@dataclass
class Recent:
    """Bounded, newest-first evidence. No raw text, timestamps, IDs, URLs or filenames."""

    images: deque[Event] = field(default_factory=lambda: deque(maxlen=6))
    errors: deque[Event] = field(default_factory=lambda: deque(maxlen=12))

    def record(self, current: bool, event: str, **data: int | str):
        entry = {"current": int(current), "event": event, **data}
        self.errors.appendleft(entry)
        if event == "image_failed":
            self.images.appendleft(entry)


class _Summary:
    def __init__(self, recent: Recent, *, current: bool):
        self.events = Counter()
        self.usage = Counters()
        self.reads = Counter()
        self.recent = recent
        self.current = current

    def add(self, logger: str, body: str):
        for prefix, name in _EVENTS.get(logger, {}).items():
            if body.startswith(prefix):
                self.events[name] += 1
                if name in _ERRORS:
                    self.recent.record(self.current, name)
                return
        if logger == "channels.qq" and (image := _IMAGE.fullmatch(body)):
            issue = ImageFailure.parse(image[4])
            event = "image_failed" if image[1] == "失败" else "image_retry"
            self.events[event] += 1
            self.events[event + "_" + issue.kind] += 1
            self.recent.record(
                self.current,
                event,
                attempt=int(image[2]),
                elapsed_ms=int(image[3]),
                **{k: v for k, v in asdict(issue).items() if v},
            )
        elif logger == "channels.qq" and _RECOVERY.fullmatch(body):
            self.events["image_recovered"] += 1
            self.recent.record(self.current, "image_recovered")
        elif logger == "runtime.usage" and (match := _GENERATION.match(body)):
            stage = {"完成": "completed", "超时": "timeouts", "失败": "failed", "取消": "cancelled"}
            self.events[stage[match[1]]] += 1
            row = {k: int(v) for k, v in _NUMBER.findall(body)}
            if "模型耗时" in row:
                self.events["max_ms"] = max(self.events["max_ms"], row["模型耗时"])
            if match[1] in ("超时", "失败"):
                details: Event = {}
                if "模型耗时" in row:
                    details["elapsed_ms"] = row["模型耗时"]
                if status := re.search(r" HTTP=([1-5][0-9]{2})(?= |$)", body):
                    details["http_status"] = int(status[1])
                    if status[1] == "429" and (code := _RATE.search(body)):
                        details["kind"] = "rate" if code[1] == "rate_limit_exceeded" else "quota"
                self.recent.record(
                    self.current,
                    "model_timeout" if match[1] == "超时" else "model_failed",
                    **details,
                )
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


def summaries(home: Path, started: int, recent: Recent | None = None) -> dict[str, dict[str, int]]:
    """Separate the current process from older runs. Never return a log line or an ID."""
    events = recent if recent is not None else Recent()
    current, before = _Summary(events, current=True), _Summary(events, current=False)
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
