"""In-process counters for one gateway lifetime, independent of logging verbosity."""

import os
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field


@dataclass(slots=True)
class Counters:
    started: int = field(default_factory=lambda: int(time.time()))
    ack: int = 0
    received: int = 0
    sent: int = 0
    calls: int = 0
    failed: int = 0
    last_ms: int = 0
    searches: int = 0
    input: int = 0
    output: int = 0
    tokens: int = 0
    measured: int = 0
    cache_records: int = 0
    cache_input: int = 0
    cached: int = 0
    cache_written: int = 0
    write_records: int = 0
    priced_records: int = 0
    chat_cost: int = 0
    read_credit: int = 0
    write_premium: int = 0

    def cache(self, rounds: list[dict[str, int]]):
        """Count whole successful text generations, with the same denominator as the log."""
        if not rounds or not all(
            0 <= row.get("cached_tokens", -1) <= row.get("input_tokens", -1) for row in rounds
        ):
            return
        total = sum(row["input_tokens"] for row in rounds)
        if not total:
            return
        self.cache_records += 1
        self.cache_input += total
        self.cached += sum(row["cached_tokens"] for row in rounds)
        if all("cache_write_tokens" in row for row in rounds):
            self.cache_written += sum(row["cache_write_tokens"] for row in rounds)
            self.write_records += 1

    def model(self, elapsed: float, failure: bool, searches: int, rounds: list[dict[str, int]]):
        self.calls += 1
        self.failed += int(failure)
        self.last_ms = round(elapsed * 1000)
        self.searches += searches
        for row in rounds:
            self.input += row.get("input_tokens", 0)
            self.output += row.get("output_tokens", 0)
            if "total_tokens" in row:
                self.tokens += row["total_tokens"]
            elif "input_tokens" in row and "output_tokens" in row:
                self.tokens += row["input_tokens"] + row["output_tokens"]
            else:
                continue
            self.measured += 1

    def snapshot(self) -> dict[str, int]:
        data = asdict(self)
        if os.name == "posix":
            import resource

            peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            data["peak_mib"] = round(peak / (1024**2 if sys.platform == "darwin" else 1024))
        return data


FIELDS = frozenset(Counters.__slots__) | {"peak_mib"}
current: ContextVar[Counters | None] = ContextVar("gateway_metrics", default=None)


def cache_label(stats: dict[str, int]) -> str:
    total = stats.get("cache_input", 0)
    read = stats.get("cached", -1)
    if total and 0 <= read <= total:
        return f"缓存命中 {read / total:.1%}  读取 {read:,} / {total:,}"
    return "缓存命中 –"


def cache_cost_label(stats: dict[str, int]) -> str:
    """Only complete, priced main generations, in billionths of a dollar."""
    count = stats.get("priced_records", 0)
    samples = stats.get("cache_records", 0)
    if (
        not 0 < count <= samples
        or not {"read_credit", "write_premium", "chat_cost"} <= stats.keys()
    ):
        return ""

    def amount(value: int) -> str:
        return f"${value / 1e9:.4f}" if value < 1_000_000_000 else f"${value / 1e9:.2f}"

    saved = stats["read_credit"]
    extra = stats["write_premium"]
    net = saved - extra
    word = "净省" if net >= 0 else "净增"
    coverage = "" if count == samples else f" ({count}/{samples})"
    return (
        f"缓存{word} {amount(abs(net))}  读取省 {amount(saved)}  写入溢价 {amount(extra)}"
        f"  对话约 {amount(stats['chat_cost'])}{coverage}"
    )


@contextmanager
def track(stats: Counters):
    token = current.set(stats)
    try:
        yield
    finally:
        current.reset(token)
