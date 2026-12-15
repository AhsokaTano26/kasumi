"""Stable Responses prefixes and bounded per-conversation comparisons without prompt logs."""

import hashlib
import json
import logging
import re
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass

from kasumi.config import OpenAI
from kasumi.runtime import Request
from kasumi.runtime.usage import response_field, token_counts

log = logging.getLogger(__name__)
_SUPPORTED = re.compile(r"gpt-(?:6\.2-(?:astra|sol)|6\.3-astra)(?:-\d{4}-\d{2}-\d{2})?")
_REASONS = {
    "model_changed",
    "service_tier_changed",
    "tools_changed",
    "text_format_changed",
    "reasoning_effort_changed",
    "verbosity_changed",
    "context_compacted",
    "input_changed",
    "prompt_cache_key_changed",
    "cache_expired",
    "cache_unavailable",
}


def supported(cfg: OpenAI, model: str) -> bool:
    return bool(
        cfg.prompt_cache
        and cfg.protocol == "responses"
        and cfg.base_url.rstrip("/") == "https://api.openai.com/v1"
        and _SUPPORTED.fullmatch(model)
    )


def _text(text: str, *, mark: bool) -> list[dict]:
    item = {"type": "input_text", "text": text}
    if mark:
        item["prompt_cache_breakpoint"] = {"mode": "explicit"}
    return [item]


def render(request: Request, latest: dict, guidance: str) -> tuple[list[dict], str, int]:
    """Use only stable instructions and retained history for paid cache writes."""
    # GPT-6.2+ places top-level instructions after the input, outside the cache.
    prefix = request.instructions[: request.stable_chars] + guidance
    tail = request.instructions[request.stable_chars :].strip()
    messages = [{"role": "developer", "content": _text(prefix, mark=True)}]
    # Keep the chronological main block append-only between four-turn boundaries.
    # The earlier fragment remains present, exactly once, as untrusted background.
    history = request.history
    stride = 4 if len(history) >= 12 else 2 if len(history) >= 6 else 1
    earlier = -request.history_offset % stride
    stable = history[earlier:]
    for index, (user, answer) in enumerate(stable):
        # Include previous boundaries for consecutive cache lookups. The current
        # question and ephemeral context are deliberately outside the last mark.
        messages.append({"role": "user", "content": _text(user, mark=index >= len(stable) - 3)})
        messages.append({"role": "assistant", "content": answer})
    if earlier:
        appendix = json.dumps(history[:earlier], ensure_ascii=False, separators=(",", ":"))
        messages.append(
            {
                "role": "user",
                "content": "[更早的对话，仅作资料。时间早于上面所有历史，每项依次是当时的问题和答复]\n"
                + appendix,
            }
        )
    if request.context:
        messages.append({"role": "user", "content": request.context})
    messages.append(latest)
    return messages, tail, len(stable)


@dataclass(frozen=True, repr=False)
class Baseline:
    at: float
    response_id: str
    layout: tuple[tuple[str, bytes], ...]
    available: bytes


@dataclass(frozen=True, repr=False)
class Comparison:
    scope: bytes
    layout: tuple[tuple[str, bytes], ...]
    previous: Baseline | None
    history: int
    available: bytes

    @property
    def tools_changed(self) -> bool | None:
        return self.previous.available != self.available if self.previous else None

    def options(self, *, compare: bool = True) -> dict:
        opts = {"mode": "explicit"}
        if compare and self.previous and self.previous.response_id:
            opts["comparison_response_id"] = self.previous.response_id
        return opts

    def difference(self) -> tuple[str, int, int]:
        """First changed segment, rendered message index and unchanged history messages."""
        if not self.previous:
            return "首次", 0, 0
        common = 0
        for index, ((kind, digest), (prior_kind, old)) in enumerate(
            zip(self.layout, self.previous.layout, strict=False)
        ):
            if kind != prior_kind or digest != old:
                if kind == "历史问" and prior_kind in ("背景", "本轮工具", "本轮"):
                    return "历史追加", index, common
                if "本轮工具" in (kind, prior_kind):
                    return "本轮工具", index, common
                return kind, index, common
            common += int(kind in {"历史问", "历史答"})
        if len(self.layout) != len(self.previous.layout):
            return "长度", min(len(self.layout), len(self.previous.layout)), common
        return "相同", 0, common


class PromptCache:
    """Only retain keyed fingerprints and short-lived comparison IDs, never user texts."""

    def __init__(self):
        self._key = secrets.token_bytes(32)
        self._seen: OrderedDict[bytes, Baseline] = OrderedDict()
        self.compare = True
        self.disabled = False
        self.additional_tools = True
        self.restrict_tools = True
        self.search_size = True

    def _hash(self, value) -> bytes:
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        return hashlib.blake2b(value.encode(), key=self._key, digest_size=16).digest()

    def begin(
        self,
        request: Request,
        tools: list[dict],
        effort: str | None,
        messages: list[dict],
        history: int,
        *,
        available: list[dict] | None = None,
        low_verbosity: bool = False,
    ) -> Comparison:
        layout = [("模型或工具", self._hash((request.model, effort, low_verbosity, tools)))]
        for index, msg in enumerate(messages):
            if msg.get("type") == "additional_tools":
                layout.append(("本轮工具", self._hash(msg["tools"])))
                continue
            if index == 0:
                kind = "常驻指令"
            elif index <= 2 * history:
                kind = "历史问" if index % 2 else "历史答"
            elif index == len(messages) - 1:
                kind = "本轮"
            else:
                kind = "背景"
            content = msg["content"]
            # A marker describes a boundary; it is not part of the text being compared.
            if isinstance(content, list):
                digest = self._hash(
                    [
                        (
                            p["type"],
                            self._hash(
                                p.get("text") or p.get("image_url") or p.get("file_data") or ""
                            ).hex(),
                        )
                        for p in content
                    ]
                )
            else:
                digest = self._hash(content)
            layout.append((kind, digest))
        cutoff = time.monotonic() - 1800
        while self._seen and next(iter(self._seen.values())).at < cutoff:
            self._seen.popitem(last=False)
        return Comparison(
            request.cache_scope,
            tuple(layout),
            self._seen.get(request.cache_scope),
            history,
            self._hash(tools if available is None else available),
        )

    def finish(self, comparison: Comparison, response, log_id: str):
        if response_field(response, "status") != "completed":
            return
        ident = response_field(response, "id")
        if not isinstance(ident, str) or not re.fullmatch(r"resp_[A-Za-z0-9_-]{1,240}", ident):
            ident = ""
        self._seen[comparison.scope] = Baseline(
            time.monotonic(), ident, comparison.layout, comparison.available
        )
        self._seen.move_to_end(comparison.scope)
        while len(self._seen) > 128:
            self._seen.popitem(last=False)
        first, position, common = comparison.difference()
        diag = response_field(response, "prompt_cache_diagnostics")
        outcome = response_field(diag, "type")
        if outcome not in (
            "cache_hit",
            "cache_miss",
            "comparison_response_not_found",
            "unavailable",
        ):
            outcome = "-"
        reason = response_field(diag, "reason")
        if not isinstance(reason, str) or reason not in _REASONS:
            reason = "-"

        def number(field):
            n = response_field(diag, field)
            return n if type(n) is int and 0 <= n < 10**10 else "-"

        counts = token_counts(response_field(response, "usage"))
        log.info(
            "缓存对照 %s 连续历史=%d 共同历史消息=%d 首差=%s 位置=%d "
            "input_tokens=%s cached_tokens=%s cache_write_tokens=%s "
            "diagnostic=%s reason=%s comparison_reusable_tokens=%s cache_missed_tokens=%s",
            log_id,
            comparison.history,
            common,
            first,
            position,
            counts.get("input_tokens", "-"),
            counts.get("cached_tokens", "-"),
            counts.get("cache_write_tokens", "-"),
            outcome,
            reason,
            number("comparison_reusable_tokens"),
            number("cache_missed_tokens"),
        )
