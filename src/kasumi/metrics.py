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


@contextmanager
def track(stats: Counters):
    token = current.set(stats)
    try:
        yield
    finally:
        current.reset(token)
