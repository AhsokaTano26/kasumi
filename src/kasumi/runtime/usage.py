"""Per-invocation accounting. Do not retain provider responses or log their text."""

import asyncio
import logging
import time
from contextlib import contextmanager

import openai

log = logging.getLogger(__name__)


def response_field(obj, key: str):
    # Some SDK stream events leave nested response data as a dict.
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def token_counts(usage) -> dict[str, int]:
    """Normalize Responses and Chat Completions, keeping missing values distinct from 0."""
    inp, out = "input_tokens", "output_tokens"
    if response_field(usage, "completion_tokens") is not None:
        inp, out = "prompt_tokens", "completion_tokens"
    fields = {
        "input_tokens": response_field(usage, inp),
        "output_tokens": response_field(usage, out),
        "total_tokens": response_field(usage, "total_tokens"),
        "cached_tokens": response_field(response_field(usage, inp + "_details"), "cached_tokens"),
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

    def __enter__(self):
        return self

    @contextmanager
    def measure(self):
        self.rounds.append({})
        start = time.monotonic()
        try:
            yield
        finally:
            self.elapsed += time.monotonic() - start

    def observe(self, response):
        self.rounds[-1] = token_counts(response_field(response, "usage"))
        output = response_field(response, "output")
        if isinstance(output, list):
            self.search_calls += sum(
                response_field(item, "type") == "web_search_call" for item in output
            )

    def __exit__(self, exc_type, exc, tb):
        if isinstance(exc, asyncio.CancelledError):
            result = "取消"
        elif isinstance(exc, (TimeoutError, openai.APITimeoutError)):
            result = "超时"
        else:
            result = "完成" if exc_type is None else "失败"

        def total(key):
            if not self.rounds or any(key not in row for row in self.rounds):
                return "-"
            return sum(row[key] for row in self.rounds)

        log.info(
            "%s %s%s model=%s 模型耗时=%dms 轮次=%d 用量返回=%d/%d "
            "input_tokens=%s output_tokens=%s total_tokens=%s cached_tokens=%s reasoning_tokens=%s "
            "web_search_calls=%d",
            self.log_id,
            self.kind,
            result,
            self.model,
            round(self.elapsed * 1000),
            len(self.rounds),
            sum(map(bool, self.rounds)),
            len(self.rounds),
            total("input_tokens"),
            total("output_tokens"),
            total("total_tokens"),
            total("cached_tokens"),
            total("reasoning_tokens"),
            self.search_calls,
        )
