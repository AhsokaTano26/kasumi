"""Estimated Standard API costs in integer billionths of a US dollar."""

import re
from dataclasses import dataclass

USD = 1_000_000_000
SEARCH = USD // 100


@dataclass(frozen=True)
class Rates:
    input: int
    cached: int
    output: int
    long_context: bool = False


# https://developers.openai.com/api/docs/pricing/ · 2026-12-17
# Each value is nanodollars per token, e.g. 8,000 means $8 per million.
_ASTRA = Rates(8000, 400, 40000, True)
_STANDARD = {
    "gpt-6.3-astra": _ASTRA,
    "gpt-6.2-astra": _ASTRA,
    "gpt-6.2-sol": Rates(2000, 100, 10000, True),
    "gpt-6.1-terra": Rates(1000, 50, 5000, True),
    "gpt-6.1-sol": Rates(2000, 100, 10000, True),
    "gpt-6-astra": Rates(10000, 1000, 50000, True),
    "gpt-6-sol": Rates(2000, 200, 10000, True),
    "gpt-6-luna": Rates(100, 10, 500, True),
    "gpt-5.6-sol": Rates(5000, 500, 30000, True),
    "gpt-5.6-terra": Rates(2000, 200, 12000, True),
    "gpt-5.6-luna": Rates(200, 20, 1200, True),
    "gpt-5.5": Rates(5000, 500, 30000, True),
    "gpt-5.5-pro": Rates(30000, 30000, 180000, True),
    "gpt-5.4-pro": Rates(30000, 30000, 180000, True),
    "gpt-5.4": Rates(2500, 250, 15000, True),
    "gpt-5.4-mini": Rates(750, 75, 4500),
    "gpt-5.4-nano": Rates(200, 20, 1250),
    "gpt-5.2": Rates(1750, 175, 14000),
    "gpt-5.2-pro": Rates(21000, 21000, 168000),
    "gpt-5.1": Rates(1250, 125, 10000),
    "gpt-4.1": Rates(2000, 500, 8000),
    "gpt-4.1-mini": Rates(400, 100, 1600),
    "gpt-4o": Rates(2500, 1250, 10000),
    "gpt-4o-mini": Rates(150, 75, 600),
    "gpt-4o-transcribe": Rates(6000, 6000, 10000),
    "gpt-4o-transcribe-diarize": Rates(6000, 6000, 10000),
    "gpt-4o-mini-transcribe": Rates(3000, 3000, 5000),
    "gpt-image-2.6-sunburst": Rates(8000, 2000, 30000),
    "gpt-image-2.6-flare": Rates(8000, 2000, 30000),
}


def priced_text_model(model: str) -> bool:
    name = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", model)
    return name in _STANDARD and not (name.startswith("gpt-image-") or "transcribe" in name)


def rates(model: str, tokens: int) -> Rates:
    name = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", model)
    price = _STANDARD.get(name, _ASTRA)
    if tokens > 272_000 and price.long_context:
        return Rates(price.input * 2, price.cached * 2, price.output * 3 // 2)
    return price


def cost(model: str, usage: dict[str, int], searches: int = 0) -> int:
    """One provider exchange. Reasoning is already included in output_tokens."""
    inp = usage.get("input_tokens", 0)
    price = rates(model, inp)
    cached = usage.get("cached_tokens", 0)
    if cached > inp:
        cached = 0
    # Cache writes replace ordinary input. Unspecified TTL defaults to 30 minutes.
    short = usage.get("ttl_30m_tokens", 0)
    long = usage.get("ttl_12h_tokens", 0)
    writes = min(inp - cached, max(short + long, usage.get("cache_write_tokens", 0)))
    long = min(writes, long)
    plain = inp - cached - writes
    total = plain * price.input + cached * price.cached
    total += (writes + long) * price.input * 5 // 4
    total += usage.get("output_tokens", 0) * price.output
    return total + searches * SEARCH


@dataclass(frozen=True)
class CacheValue:
    total: int
    credit: int
    premium: int


def cache_value(model: str, rounds: list[dict[str, int]], searches: int) -> CacheValue | None:
    """Standard price estimate per response vs identical input with no reads or writes."""
    if not rounds or not priced_text_model(model):
        return None
    total = searches * SEARCH
    credit = premium = 0
    for usage in rounds:
        inp = usage.get("input_tokens", -1)
        read = usage.get("cached_tokens", -1)
        written = usage.get("cache_write_tokens", -1)
        short = usage.get("ttl_30m_tokens")
        long = usage.get("ttl_12h_tokens")
        if (
            inp <= 0
            or read < 0
            or written < 0
            or read + written > inp
            or usage.get("output_tokens", -1) < 0
        ):
            return None
        # An unreported split may include premium long writes. Never silently
        # count them as short writes, or guess a missing read counter is zero.
        if (short or 0) < 0 or (long or 0) < 0 or (short or 0) + (long or 0) != written:
            return None
        price = rates(model, inp)
        actual = cost(model, usage)
        saved = read * (price.input - price.cached)
        plain = inp * price.input + usage["output_tokens"] * price.output
        total += actual
        credit += saved
        premium += actual - plain + saved
    return CacheValue(total, credit, premium)


def _tokens(item: object) -> int:
    """Local admission estimate only. Never serialize a second copy of media or call the API."""
    if isinstance(item, str):
        return (len(item.encode("utf-8")) + 2) // 3
    if isinstance(item, list):
        return sum(map(_tokens, item))
    if isinstance(item, dict):
        if item.get("type") in ("input_image", "image_url"):
            return 2048
        if item.get("type") in ("input_file", "file"):
            return 8192
        return 4 + sum(_tokens(v) + _tokens(k) for k, v in item.items())
    return 0


def long_prefix(options: dict) -> bool:
    inputs = options.get("input")
    if not isinstance(inputs, list) or not inputs or not isinstance(inputs[0], dict):
        return False
    first = inputs[0]
    content = first.get("content")
    return bool(
        first.get("role") == "developer"
        and isinstance(content, list)
        and content
        and isinstance(content[0], dict)
        and content[0].get("prompt_cache_breakpoint", {}).get("ttl") == "12h"
    )


@dataclass(frozen=True)
class Estimate:
    base: int
    output: int = 0
    limit: int = 0

    @property
    def minimum(self) -> int:
        return self.base + self.output * min(self.limit, 256)

    @property
    def maximum(self) -> int:
        return self.base + self.output * self.limit


def estimate(kind: str, model: str, options: dict) -> Estimate:
    if kind in ("画图", "改图"):
        return Estimate(USD // 5)
    if kind == "转写":
        return Estimate(12_000_000)  # Two minutes of QQ voice at $0.006/min.
    tokens = 32 + sum(
        _tokens(options.get(key)) for key in ("instructions", "input", "messages", "tools")
    )
    price = rates(model, tokens)
    base = tokens * price.input
    if options.get("extra_body"):
        base = base * 5 // 4  # Allow for a cold 30-minute cache write.
        if long_prefix(options):
            # 12h replaces the 30m rate only up to the first developer boundary.
            fixed = 32 + _tokens(options.get("tools")) + _tokens(options["input"][0])
            base += fixed * price.input * 5 // 4
    tools = options.get("tools")
    if (
        options.get("tool_choice") != "none"
        and isinstance(tools, list)
        and any(t.get("type") == "web_search" for t in tools)
    ):
        base += SEARCH
    limit = options.get("max_output_tokens") or options.get("max_completion_tokens") or 256
    return Estimate(base, price.output, limit)
