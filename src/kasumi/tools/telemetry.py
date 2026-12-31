"""Read a fixed, private log tail. Return numbers and allowlisted event categories."""

import os
import re
import stat
import time
from collections import Counter, OrderedDict, deque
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
    r"首轮输入|首轮读取|首轮写入|资料后置|轮次|ttl_12h_tokens|显式缓存|续轮断点|群分块|"
    r"cache_missed_tokens|comparison_reusable_tokens|web_search_calls|工具切换|历史|图片|收到|成功)=([0-9]{1,10})(?:ms)?(?= |$)"
)
_REF = r"(?:#[0-9]+(?:\+#[0-9]+)*|-)"
_GENERATION = re.compile(_REF + r" 生成(完成|超时|失败|取消) ")
_INPUT = re.compile(rf"模型输入 ({_REF}) ")
_TIMEOUT_TAGS = {
    "原因": (
        "kind",
        {
            "整轮超时": "deadline",
            "流式空闲超时": "idle",
            "连接超时": "connect",
            "读取超时": "read",
            "写入超时": "write",
            "连接池等待超时": "pool",
            "请求超时": "request",
            "网络超时": "network",
        },
    ),
    "阶段": (
        "phase",
        {
            "等待模型响应": "waiting",
            "接收流式响应": "stream",
            "恢复模型输出": "resume",
            "发送流式回复": "delivery",
            "执行本地工具": "tool",
            "等待重试": "retry",
            "处理模型结果": "processing",
        },
    ),
    "网络阶段": (
        "network",
        {
            "建立连接": "connect",
            "TLS握手": "tls",
            "发送请求头": "send_headers",
            "上传请求体": "upload",
            "等待响应头": "headers",
            "读取响应体": "body",
        },
    ),
}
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
    "runtime.openai": {
        "端点拒绝工具限制，": "tool_restriction_rejected",
        "端点拒绝附加工具，": "additional_tools_rejected",
        "端点拒绝第二组附加工具，": "split_additions_rejected",
        "端点拒绝工具说明断点，": "tool_rule_rejected",
        "端点拒绝工具结果断点，": "tool_breakpoint_rejected",
        "端点拒绝检索范围参数，": "search_size_rejected",
        "端点拒绝长时缓存，": "long_prefix_rejected",
        "端点拒绝缓存对照参数，": "comparison_rejected",
        "端点拒绝缓存路由键，": "routing_key_rejected",
        "端点拒绝缓存参数，": "cache_rejected",
        "端点拒绝后置指令，": "late_instructions_rejected",
    },
}
_RULE_LOCATIONS = {"前缀": "rules_prefix", "当轮": "rules_live", "省略": "rules_omitted"}
_CHANGES = {
    "首次": "first",
    "模型或工具": "tools_changed",
    "本轮工具": "additional_tools_changed",
    "工具说明": "additional_tools_changed",
    "常驻指令": "instructions_changed",
    "历史问": "history_changed",
    "历史答": "history_changed",
    "历史追加": "appended",
    "群摘录": "room_changed",
    "人物档案": "profile_changed",
    "历史证据": "evidence_changed",
    "背景": "context_changed",
    "本轮": "question_changed",
    "相同": "same",
    "长度": "length_changed",
}


def _part(path: Path, limit: int) -> bytes | None:
    if path.resolve(strict=True) != path:
        return None
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
        ):
            return None
        offset = max(0, info.st_size - limit)
        stream.seek(offset)
        data = stream.read(limit)
    return data.partition(b"\n")[2] if offset else data


def _tail(home: Path) -> bytes:
    if os.name != "posix":
        return b""
    root = home.resolve() / "background"
    current = root / "kasumi.log"
    before = current.lstat()
    data = _part(current, _LIMIT)
    if data is None:
        return b""
    if before.st_size < _LIMIT and (root / "log-history").is_dir():
        from kasumi.retention import archives

        # Only refill unused space after rotation and don't splice partial
        # lines or count the same inode twice during a concurrent cutover.
        try:
            files = archives(root)
            available = _LIMIT - len(data) - 1
            if files and available > 0 and not os.path.samestat(before, files[0].info):
                prior = _part(files[0].path, available)
                if prior and os.path.samestat(before, current.lstat()):
                    data = prior + b"\n" + data
        except (OSError, RuntimeError):
            pass
    return data


type Event = dict[str, str | int]


def _timeout_fields(body: str) -> Event:
    """Only copy known categories and bounded counters, never provider text."""
    tags = dict(part.split("=", 1) for part in body.split() if "=" in part)
    details: Event = {}
    for tag, (key, allowed) in _TIMEOUT_TAGS.items():
        if category := allowed.get(tags.get(tag)):
            details[key] = category
    for tag, key in (("整轮上限", "limit_ms"), ("空闲上限", "idle_ms")):
        if m := re.fullmatch(r"([0-9]{1,3}(?:\.[0-9]{1,6})?)s", tags.get(tag, "")):
            if 0 < (ms := round(float(m[1]) * 1000)) <= 300_000:
                details[key] = ms
    if m := re.fullmatch(r"([0-9]{1,9})ms", tags.get("整轮耗时", "")):
        details["wall_ms"] = int(m[1])
    for tag, key in (("重试", "retries"), ("续读", "resumes")):
        if re.fullmatch("[0-2]", tags.get(tag, "")):
            details[key] = int(tags[tag])
    return details


@dataclass
class Recent:
    """Bounded, newest-first evidence. No raw text, timestamps, IDs, URLs or filenames."""

    images: deque[Event] = field(default_factory=lambda: deque(maxlen=6))
    timeouts: deque[Event] = field(default_factory=lambda: deque(maxlen=6))
    errors: deque[Event] = field(default_factory=lambda: deque(maxlen=12))

    def record(self, current: bool, event: str, **data: int | str):
        entry = {"current": int(current), "event": event, **data}
        self.errors.appendleft(entry)
        if event == "image_failed":
            self.images.appendleft(entry)
        elif event == "model_timeout":
            self.timeouts.appendleft(entry)


class _Summary:
    def __init__(self, recent: Recent, *, current: bool):
        self.events = Counter()
        self.usage = Counters()
        self.reads = Counter()
        self.recent = recent
        self.current = current
        # A log number is local to one running instance. Only join in-flight
        # model inputs in this scan, and never include the number in a report.
        self.images: OrderedDict[str, int] = OrderedDict()

    def _phases(self, row: dict[str, int]):
        """Only split a complete generation. Joining comparison lines by log id is ambiguous."""
        rounds = row.get("轮次", 0)
        initial, read = row.get("首轮输入", 0), row.get("首轮读取", -1)
        remaining, cached = row["input_tokens"] - initial, row["cached_tokens"] - read
        if not (
            1 <= rounds <= 13
            and initial > 0
            and 0 <= read <= initial
            and 0 <= cached <= remaining
            and (rounds == 1) == (remaining == 0)
        ):
            return
        self.events["initial_records"] += 1
        self.events["initial_input"] += initial
        self.events["initial_cached"] += read
        self.events["initial_zero"] += int(read == 0)
        if row.get("显式缓存") == 1:
            self.events["explicit_records"] += 1
            if row.get("资料后置") == 1:
                # A subset of initial_*. Never add comparison lines or tool
                # follow-ups. A missing write count isn't a zero-cost write.
                self.events["deferred_records"] += 1
                self.events["deferred_input"] += initial
                self.events["deferred_cached"] += read
                written = row.get("首轮写入", -1)
                later = row.get("cache_write_tokens", -1) - written
                if 0 <= written <= initial - read and 0 <= later <= remaining - cached:
                    self.events["deferred_write_records"] += 1
                    self.events["deferred_written"] += written
            if 0 < row.get("续轮断点", 0) < rounds:
                self.events["tool_breakpoints"] += row["续轮断点"]
        elif row.get("显式缓存") == 0:
            self.events["regular_records"] += 1
        if rounds > 1:
            self.events["continuation_records"] += rounds - 1
            self.events["continuation_input"] += remaining
            self.events["continuation_cached"] += cached

    def add(self, logger: str, body: str):
        if logger == "cli" and body.startswith("模型请求 "):
            self.images.clear()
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
            images = self.images.pop(body.partition(" ")[0], None)
            stage = {"完成": "completed", "超时": "timeouts", "失败": "failed", "取消": "cancelled"}
            self.events[stage[match[1]]] += 1
            row = {k: int(v) for k, v in _NUMBER.findall(body)}
            if "模型耗时" in row:
                self.events["max_ms"] = max(self.events["max_ms"], row["模型耗时"])
            if match[1] in ("超时", "失败"):
                details: Event = {}
                if match[1] == "超时":
                    details.update(_timeout_fields(body))
                    if images is not None:
                        details["images"] = images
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
                    self._phases(row)
                    long = row.get("ttl_12h_tokens", -1)
                    if 0 <= long <= row.get("cache_write_tokens", -1):
                        self.events["long_writes"] += long
                    for label, include in (
                        ("search", row.get("web_search_calls", 0) > 0),
                        ("changed_tools", row.get("工具切换") == 1),
                    ):
                        if include:
                            self.events[label + "_records"] += 1
                            self.events[label + "_input"] += row["input_tokens"]
                            self.events[label + "_cached"] += row["cached_tokens"]
        elif logger == "runtime.cache" and body.startswith("缓存对照 "):
            self.events["comparisons"] += 1
            tags = dict(part.split("=", 1) for part in body.split() if "=" in part)
            if change := _CHANGES.get(tags.get("首差")):
                self.events[change] += 1
            if tags.get("首差") == "首次" and tags.get("cached_tokens") == "0":
                self.events["first_zero"] += 1
            if tags.get("前缀时长") == "12h":
                self.events["long_prefix"] += 1
            if tags.get("背景断点") == "1":
                self.events["context_marked"] += 1
            if tags.get("档案分段") == "1":
                self.events["profile_records"] += 1
            if tags.get("证据分段") == "1":
                self.events["evidence_records"] += 1
                if tags.get("跳过证据断点") == "1":
                    self.events["skipped_evidence_records"] += 1
            if tags.get("断点对齐") == "1":
                self.events["aligned_records"] += 1
                if tags.get("跨轮对齐") == "1":
                    self.events["resumed_records"] += 1
            if tags.get("工具后置") == "1":
                self.events["late_tools_records"] += 1
            if tags.get("跳过个人写入") == "1":
                self.events["cold_trimmed"] += 1
            if rule := _RULE_LOCATIONS.get(tags.get("历史规则")):
                self.events[rule] += 1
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
                elif name == "群分块" and 0 < int(value) <= 100:
                    self.events["room_records"] += 1
                elif name in ("cache_missed_tokens", "comparison_reusable_tokens"):
                    self.events[name] += int(value)
        elif logger == "core.harness" and body.startswith("模型输入 "):
            fields = dict(_NUMBER.findall(body))
            if (ref := _INPUT.match(body)) and ref[1] != "-" and "图片" in fields:
                self.images[ref[1]] = int(fields["图片"])
                if len(self.images) > 128:
                    self.images.popitem(last=False)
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
