"""Per-invocation accounting. Do not retain provider responses or log their text."""

import asyncio
import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar

import httpx
import openai

from kasumi import metrics
from kasumi.core import quota
from kasumi.runtime import pricing
from kasumi.runtime.diagnostics import failure_detail

log = logging.getLogger(__name__)
_active: ContextVar["ModelLog | None"] = ContextVar("active_model_call", default=None)
_NETWORK = {
    "connect_tcp": "建立连接",
    "start_tls": "TLS握手",
    "send_request_headers": "发送请求头",
    "send_request_body": "上传请求体",
    "receive_response_headers": "等待响应头",
    "receive_response_body": "读取响应体",
}


async def trace_model_request(request: httpx.Request):
    """The SDK client is shared. Associate each transport event with its own task."""
    if metrics := _active.get():
        request.extensions.setdefault("trace", metrics.network_event)


def response_field(obj, key: str):
    # Some SDK stream events leave nested response data as a dict.
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def token_counts(usage) -> dict[str, int]:
    """Normalize Responses and Chat Completions, keeping missing values distinct from 0."""
    inp, out = "input_tokens", "output_tokens"
    if response_field(usage, "completion_tokens") is not None:
        inp, out = "prompt_tokens", "completion_tokens"
    details = response_field(usage, inp + "_details")
    writes = response_field(details, "cache_write_tokens_details")
    fields = {
        "input_tokens": response_field(usage, inp),
        "output_tokens": response_field(usage, out),
        "total_tokens": response_field(usage, "total_tokens"),
        "cached_tokens": response_field(details, "cached_tokens"),
        "cache_write_tokens": response_field(details, "cache_write_tokens"),
        "ttl_30m_tokens": response_field(writes, "ttl_30m_tokens"),
        "ttl_12h_tokens": response_field(writes, "ttl_12h_tokens"),
        "reasoning_tokens": response_field(
            response_field(usage, out + "_details"), "reasoning_tokens"
        ),
    }
    return {k: v for k, v in fields.items() if type(v) is int and 0 <= v < 10**10}


class ModelLog:
    """One summary for a generation, including all tool rounds but not tool execution."""

    def __init__(self, kind: str, model: str, log_id: str = "-"):
        self.kind, self.model, self.log_id = kind, model, log_id
        self.elapsed = 0.0
        self.rounds: list[dict[str, int]] = []
        self.search_calls = 0
        self.tools_changed: bool | None = None
        self.deferred_context = False
        self.explicit = False
        self.tool_breakpoints = 0
        self.observed = 0
        self.completed = False
        self.retries = self.resumes = 0
        self.phase = "准备请求"
        self.network = ""
        self.request_sent = False
        self.deadline: asyncio.Timeout | None = None
        self.idle: asyncio.Timeout | None = None
        self.timeout_seconds = self.idle_seconds = 0.0

    def __enter__(self):
        self.start = time.monotonic()
        return self

    async def network_event(self, event: str, _info: dict):
        # Do not read trace metadata. It can carry headers, URLs and exceptions.
        _, _, name = event.partition(".")
        if name.endswith(".started") and (stage := _NETWORK.get(name.removesuffix(".started"))):
            self.network = stage
            # A redirect or another transport operation can start a new TCP
            # connection after the POST. Do not lose the fact we began sending.
            if name.startswith(("send_request_", "receive_response_")):
                self.request_sent = True

    def budget(self, seconds: float, *, idle: bool = False) -> asyncio.Timeout:
        # Elapsed time alone cannot identify which of two nested timers fired.
        timer = asyncio.timeout(seconds)
        if idle:
            self.idle, self.idle_seconds = timer, seconds
        else:
            self.deadline, self.timeout_seconds = timer, seconds
        return timer

    @contextmanager
    def measure(self, options: dict | None = None):
        account = quota.current.get()
        if account:
            quote = pricing.estimate(self.kind, self.model, options or {})
            # Prefer the normal short write over reducing the answer budget for
            # a premium prefix. Refusal here still precedes the first HTTP call.
            extended = pricing.long_prefix(options or {})
            reservation, held = account.reserve(
                pricing.Estimate(quote.maximum) if extended else quote
            )
            if options and quote.output and held < quote.maximum:
                key = (
                    "max_output_tokens"
                    if "max_output_tokens" in options
                    else "max_completion_tokens"
                )
                options[key] = (held - quote.base) // quote.output
        self.completed = False
        searches = self.search_calls
        self.phase = "等待模型响应"
        self.rounds.append({})
        token = _active.set(self)
        start = time.monotonic()
        try:
            yield
        finally:
            self.elapsed += time.monotonic() - start
            _active.reset(token)
            if account:
                counts = self.rounds[-1]
                calls = self.search_calls - searches
                billed = counts
                if counts.get("cache_write_tokens") and "ttl_12h_tokens" not in counts and extended:
                    # If the split is missing, reserve the higher rate for unattributed
                    # writes. Keep the provider's actual counters untouched in logs.
                    unknown = max(0, counts["cache_write_tokens"] - counts.get("ttl_30m_tokens", 0))
                    billed = counts | {"ttl_12h_tokens": unknown}
                amount = pricing.cost(self.model, billed, calls)
                # No response (connect error, rejected format, cancellation) releases
                # the hold. A completed response without usage must not be free.
                fallback = self.completed and not (
                    counts.get("input_tokens") and "output_tokens" in counts
                )
                if fallback:
                    amount = max(amount, quote.minimum)
                account.settle(reservation, amount)
                log.info(
                    "个人额度结算 %s %s 估算美元=%.6f 用量来源=%s",
                    self.log_id,
                    self.kind,
                    amount / pricing.USD,
                    "预估"
                    if fallback or billed is not counts
                    else "接口"
                    if counts or calls
                    else "释放预留",
                )

    def observe(self, response):
        self.phase = "处理模型结果"
        self.network = ""
        if response is not None:
            self.observed += 1
            self.completed = response_field(response, "status") in (None, "completed")
        self.rounds[-1] = token_counts(response_field(response, "usage"))
        output = response_field(response, "output")
        if isinstance(output, list):
            self.search_calls += sum(
                response_field(item, "type") == "web_search_call" for item in output
            )

    def _diagnosis(self, exc: BaseException) -> str:
        reason = failure_detail(exc)
        if isinstance(exc, TimeoutError):
            if self.deadline and self.deadline.expired():
                reason = "原因=整轮超时"
            elif self.idle and self.idle.expired():
                reason = f"原因=流式空闲超时 空闲上限={self.idle_seconds:g}s"
        wall = round((time.monotonic() - self.start) * 1000)
        network = f" 网络阶段={self.network}" if self.network else ""
        return (
            f" {reason} 阶段={self.phase}{network} 整轮耗时={wall}ms"
            f" 整轮上限={self.timeout_seconds:g}s"
        )

    def __exit__(self, exc_type, exc, tb):
        if isinstance(exc, quota.QuotaExceeded) and not self.rounds:
            return
        failure = exc is not None and not isinstance(
            exc, (asyncio.CancelledError, quota.QuotaExceeded)
        )
        value = (
            pricing.cache_value(self.model, self.rounds, self.search_calls)
            if self.kind == "生成" and exc_type is None and self.observed == len(self.rounds)
            else None
        )
        if stats := metrics.current.get():
            stats.model(self.elapsed, failure, self.search_calls, self.rounds)
            if self.kind == "生成" and exc_type is None:
                stats.cache(self.rounds)
                if value:
                    stats.priced_records += 1
                    stats.chat_cost += value.total
                    stats.read_credit += value.credit
                    stats.write_premium += value.premium
        if isinstance(exc, asyncio.CancelledError):
            result = "取消"
        elif isinstance(exc, quota.QuotaExceeded):
            result = "额度不足"
        elif isinstance(exc, (TimeoutError, openai.APITimeoutError, httpx.TimeoutException)):
            result = "超时"
        else:
            result = "完成" if exc_type is None else "失败"

        def total(key):
            if key in {"ttl_30m_tokens", "ttl_12h_tokens"}:
                if any(
                    key not in row and row.get("cache_write_tokens") != 0 for row in self.rounds
                ):
                    return "-"
                return sum(row.get(key, 0) for row in self.rounds)
            if not self.rounds or any(key not in row for row in self.rounds):
                return "-"
            return sum(row[key] for row in self.rounds)

        attempts = (
            f" 重试={self.retries} 续读={self.resumes}"
            if (failure or self.retries or self.resumes)
            else ""
        )
        breakdown = ""
        if self.kind == "生成" and self.rounds:
            first = self.rounds[0]
            breakdown = (
                f" 首轮输入={first.get('input_tokens', '-')} 首轮读取={first.get('cached_tokens', '-')}"
                f" ttl_30m_tokens={total('ttl_30m_tokens')} ttl_12h_tokens={total('ttl_12h_tokens')}"
                f" 显式缓存={int(self.explicit)} 续轮断点={self.tool_breakpoints}"
            )
            if self.deferred_context:
                breakdown += f" 资料后置=1 首轮写入={first.get('cache_write_tokens', '-')}"
            if value:
                breakdown += (
                    f" 对话估算美元={value.total / pricing.USD:.9f}"
                    f" 读取节省美元={value.credit / pricing.USD:.9f}"
                    f" 写入溢价美元={value.premium / pricing.USD:.9f}"
                    f" 缓存净省美元={(value.credit - value.premium) / pricing.USD:.9f}"
                )
        log.log(
            logging.WARNING if failure else logging.INFO,
            "%s %s%s model=%s%s%s 模型耗时=%dms 轮次=%d 用量返回=%d/%d "
            "input_tokens=%s output_tokens=%s total_tokens=%s cached_tokens=%s reasoning_tokens=%s "
            "web_search_calls=%s cache_write_tokens=%s%s%s",
            self.log_id,
            self.kind,
            result,
            self.model,
            self._diagnosis(exc) if failure else "",
            attempts,
            round(self.elapsed * 1000),
            len(self.rounds),
            sum(map(bool, self.rounds)),
            len(self.rounds),
            total("input_tokens"),
            total("output_tokens"),
            total("total_tokens"),
            total("cached_tokens"),
            total("reasoning_tokens"),
            self.search_calls if self.rounds and self.observed == len(self.rounds) else "-",
            total("cache_write_tokens"),
            f" 工具切换={int(self.tools_changed)}" if self.tools_changed is not None else "",
            breakdown,
        )
