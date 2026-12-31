"""Stable Responses prefixes and bounded per-conversation comparisons without prompt logs."""

import hashlib
import json
import logging
import re
import secrets
import time
from collections import OrderedDict, defaultdict
from dataclasses import dataclass, replace
from itertools import pairwise

from kasumi.config import OpenAI
from kasumi.runtime import Request
from kasumi.runtime.usage import response_field, token_counts

log = logging.getLogger(__name__)
_SHORT = 30 * 60
_LONG = 12 * 60 * 60
_CAPACITY = 128
_RECENT_BOUNDARIES = 12
_EVIDENCE_WINDOW = 5 * 60
_EVIDENCE_WRITES = 3
_MIN_SUFFIX = 512
_OFFICIAL = "https://api.openai.com/v1"
_SUPPORTED = re.compile(r"gpt-(?:6\.2-(?:astra|sol)|6\.3-astra)(?:-\d{4}-\d{2}-\d{2})?")
_LEGACY = re.compile(
    r"gpt-(?:4o(?:-mini)?|4\.1(?:-mini|-nano)?|5\.1|5\.[25](?:-pro)?|5\.4(?:-mini|-nano|-pro)?)"
    r"(?:-\d{4}-\d{2}-\d{2})?"
)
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
        and cfg.base_url.rstrip("/") == _OFFICIAL
        and _SUPPORTED.fullmatch(model)
    )


def uses_routing_key(cfg: OpenAI, model: str) -> bool:
    """Only known official models older than GPT-5.6 benefit from routing hints."""
    return bool(
        cfg.prompt_cache and cfg.base_url.rstrip("/") == _OFFICIAL and _LEGACY.fullmatch(model)
    )


def routing_key(request: Request) -> str:
    # Stable across workers, people and branches. Never send cache_scope, a
    # caller ID, a timestamp, a tool argument or a digest of chat history.
    fixed = request.instructions[: request.stable_chars]
    digest = hashlib.sha256(f"{request.model}\0{fixed}".encode()).hexdigest()
    return "kasumi-" + digest[:32]


def _text(text: str, *, mark: bool) -> list[dict]:
    item = {"type": "input_text", "text": text}
    if mark:
        item["prompt_cache_breakpoint"] = {"mode": "explicit"}
    return [item]


def _prefix_ends(request: Request) -> tuple[tuple[int, ...], int]:
    """Don't displace a longer reusable personal conversation with a volatile room."""
    ends = request.room_ends
    if request.images or request.pdf:
        return (), 0
    if ends:
        history_chars = sum(len(question) + len(answer) for question, answer in request.history)
        if any(b <= a for a, b in pairwise((0, *ends))) or not max(
            _MIN_SUFFIX, history_chars
        ) <= ends[-1] <= len(request.context):
            return (), 0
    start = ends[-1] if ends else 0
    profile = request.profile_end
    return ends, profile if start < profile <= len(request.context) else 0


def history_start(request: Request) -> int:
    """First personal Q&A after the developer anchor and authorized background."""
    ends, profile = _prefix_ends(request)
    return 1 + len(ends) + int(bool(profile))


def insert_tool_rule(messages: list[dict], rule: str) -> None:
    """Mark a stable tool policy after the optional schema, never the schema itself.

    The caller has a common developer anchor, an authorized tool and at least
    one historical pair. The new marker cannot lengthen the paid prefix.
    """
    marked = [
        i
        for i, item in enumerate(messages[2:-1], start=2)
        if isinstance(item["content"], list) and "prompt_cache_breakpoint" in item["content"][0]
    ]
    # With three history marks, trade only the oldest for a stable fallback
    # across window rolls. Keep both history lookups if evidence uses a slot.
    if len(marked) == 3 and messages[marked[-1] + 1]["role"] == "assistant":
        messages[marked.pop(0)]["content"][0].pop("prompt_cache_breakpoint")
    messages.insert(2, {"role": "developer", "content": _text(rule, mark=len(marked) < 3)})


def render(
    request: Request,
    latest: dict,
    guidance: str,
    *,
    recent_lookup: bool = False,
    window_phase: int | None = None,
) -> tuple[list[dict], str, int]:
    """A fixed anchor, recent history and optionally reusable, untrusted evidence."""
    # GPT-6.2+ places top-level instructions after the input, outside the cache.
    prefix = request.instructions[: request.stable_chars] + guidance
    tail = request.instructions[request.stable_chars :].strip()
    anchor = {"role": "developer", "content": _text(prefix, mark=True)}
    messages, kept = _dialogue(
        request, explicit=True, recent_lookup=recent_lookup, window_phase=window_phase
    )
    return [anchor, *messages, latest], tail, kept


def ordinary(
    request: Request, latest: dict, guidance: str, *, chat: bool, late: bool
) -> tuple[list[dict], str]:
    """Same data and aligned window, only plain strings and standard roles."""
    messages, _ = _dialogue(request, explicit=False)
    header = request.instructions[: request.stable_chars] + guidance
    dynamic = request.instructions[request.stable_chars :]
    if late and messages and dynamic.strip():
        messages.append({"role": "system" if chat else "developer", "content": dynamic.strip()})
    else:
        header += dynamic
    messages.append(latest)
    if chat:
        messages.insert(0, {"role": "system", "content": header})
    return messages, header


def _dialogue(
    request: Request,
    *,
    explicit: bool,
    recent_lookup: bool = False,
    window_phase: int | None = None,
) -> tuple[list[dict], int]:
    def segment(text: str, *, mark: bool) -> dict:
        return {"role": "user", "content": _text(text, mark=mark) if explicit else text}

    messages = []
    ends, profile = _prefix_ends(request)
    offset = profile or (ends[-1] if ends else 0)
    cutoff = request.evidence_end or len(request.context)
    # A retrieved passage has a real end. Leave mutable notes and the current
    # sender after it even when they use the same labels as an archive extract.
    evidence = (
        (request.cache_context or recent_lookup)
        and offset + _MIN_SUFFIX <= cutoff <= len(request.context)
        and not (request.images or request.pdf)
    )
    # Keep the chronological main block append-only between four-turn boundaries.
    # The earlier fragment remains present, exactly once, as untrusted background.
    history = request.history
    stride = 4 if len(history) >= 12 else 2 if len(history) >= 6 else 1
    phase = window_phase if stride == 4 and window_phase is not None else 0
    earlier = (phase - request.history_offset) % stride
    stable = history[earlier:]
    # Leave a boundary at the previous completed slice when space permits.
    # Every slice is rendered afresh; the offsets never come from parsing chat.
    slots = 3 - int(evidence)
    room_marks = min(len(ends), max(1, slots - len(stable)))
    start = 0
    for index, end in enumerate(ends):
        messages.append(segment(request.context[start:end], mark=index >= len(ends) - room_marks))
        start = end
    history_slots = slots - room_marks
    if profile:
        # Keep a fallback across history rolls. Reserve the latest question
        # first. A longer known match can reclaim the profile slot in begin().
        mark = history_slots > int(bool(stable))
        messages.append(segment(request.context[start:profile], mark=mark))
        history_slots -= int(mark)
    for index, (user, answer) in enumerate(stable):
        # The current question and ordinary, changing background stay outside the last mark.
        mark = index >= len(stable) - history_slots
        messages.append(segment(user, mark=mark))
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
    if evidence:
        messages.append(segment(request.context[offset:cutoff], mark=True))
        offset = cutoff
    if background := request.context[offset:]:
        messages.append({"role": "user", "content": background})
    return messages, len(stable)


def can_mark_batch(request: Request, outputs: list[dict]) -> bool:
    if request.images or request.pdf or not outputs or not outputs[-1]["output"]:
        return False
    return (
        len(request.context) + len(request.text) + sum(len(item["output"]) for item in outputs)
        >= _MIN_SUFFIX
    )


def continuation(inputs: list[dict], outputs: list[dict]) -> list[dict]:
    """Slide the three short boundaries over complete tool batches, keeping the anchor."""
    marked = []
    for index, item in enumerate(inputs[1:], 1):
        if item.get("role") in ("user", "developer") and "content" in item:
            field = "content"
        elif item.get("type") == "function_call_output":
            field = "output"
        else:
            continue
        parts = item[field]
        if isinstance(parts, list) and len(parts) == 1 and "prompt_cache_breakpoint" in parts[0]:
            marked.append((index, field))
    result = inputs + outputs
    if len(marked) >= 3:
        index, field = marked[0]
        old = inputs[index]
        # Preserve block boundaries, the original role and opaque call IDs.
        result[index] = old | {field: _text(old[field][0]["text"], mark=False)}
    result[-1] = outputs[-1] | {"output": _text(outputs[-1]["output"], mark=True)}
    return result


@dataclass(frozen=True)
class _Activity:
    last: float
    windows: tuple[float, ...]
    covered_until: float

    def extend(self, now: float) -> bool:
        return (
            now - self.last > _SHORT
            and now >= self.covered_until
            and len(self.windows) == 2
            and now - self.windows[0] < _LONG
        )

    def record(self, now: float, extended: bool) -> "_Activity":
        windows = self.windows
        if now - self.last > _SHORT:
            windows = (*windows[-1:], now)
        return _Activity(now, windows, now + _LONG if extended else self.covered_until)


@dataclass(frozen=True, repr=False, slots=True)
class _Boundary:
    position: int
    digest: bytes
    at: float


@dataclass(frozen=True, repr=False, slots=True)
class _Sections:
    """Current authorized room/profile digests, including any moved past Q&A."""

    parts: tuple[tuple[str, bytes], ...]
    changed: int = -1
    replaced: bytes = b""
    deferred: bool = False


@dataclass(frozen=True, repr=False)
class Baseline:
    at: float
    response_id: str
    layout: tuple[tuple[str, bytes], ...]
    available: bytes
    asked_history: bool
    boundaries: tuple[_Boundary, ...]
    evidence_writes: int
    window_phase: int | None
    sections: _Sections | None


def _prefix_digests(
    key: bytes, layout: list[tuple[str, bytes]], positions: set[int]
) -> dict[int, bytes]:
    """One pass over the already keyed segments, including settings and role order."""
    if not positions:
        return {}
    prefix = hashlib.blake2b(key=key, digest_size=16)
    digests = {}
    last = max(positions)
    # layout[0] describes model settings and tools. layout[1] is messages[0].
    for index, (kind, digest) in enumerate(layout, -1):
        prefix.update(kind.encode())
        prefix.update(b"\0")
        prefix.update(digest)
        if index in positions:
            digests[index] = prefix.digest()
        if index == last:
            break
    return digests


def _align_boundary(
    messages: list[dict],
    layout: list[tuple[str, bytes]],
    marked: list[int],
    previous: Baseline | None,
    digests: dict[int, bytes],
    cutoff: float,
) -> tuple[bool, bool]:
    """Keep a lookup at the longest still-identical prior short boundary.

    Explicit mode only searches the marked positions in the incoming request.
    A new room or evidence marker can crowd out the previous history marker
    even when every message up to it is unchanged. Move an interior marker only,
    leaving both the fixed anchor and the furthest paid write intact.
    """
    if not previous or not previous.boundaries or len(marked) < 3:
        return False, False
    matches = (
        b for b in previous.boundaries if b.at >= cutoff and digests.get(b.position) == b.digest
    )
    edge = max(matches, key=lambda b: b.position, default=None)
    if not edge or edge.position >= marked[-1] or edge.position in marked:
        return False, False
    prior = edge.position
    # Only previously marked, still-present text segments are eligible.
    if layout[prior + 1][0] not in ("群摘录", "人物档案", "历史问", "工具说明"):
        return False, False
    # Prefer to retain a room boundary for other readers of the same excerpt.
    drop = next((i for i in marked[:-1] if layout[i + 1][0] != "群摘录"), marked[0])
    marker = messages[drop]["content"][0].pop("prompt_cache_breakpoint")
    messages[prior]["content"][0]["prompt_cache_breakpoint"] = marker
    marked[marked.index(drop)] = prior
    marked.sort()
    return True, edge.at < previous.at


def _changing_evidence(
    previous: Baseline | None,
    layout: list[tuple[str, bytes]],
    available: bytes,
    now: float,
) -> int:
    """Count only consecutive, measured changes under the same tool policy."""
    if (
        not previous
        or not previous.evidence_writes
        or now - previous.at > _EVIDENCE_WINDOW
        or previous.available != available
        or previous.layout[:2] != tuple(layout[:2])
    ):
        return 0
    current = next((part for part in reversed(layout) if part[0] == "历史证据"), None)
    return previous.evidence_writes if current and current not in previous.layout else 0


def _prefer_history(
    messages: list[dict], layout: list[tuple[str, bytes]], marked: list[int]
) -> None:
    # Keep the full passage in its own user message. If a previously matched
    # question took the newest question's slot, restore the latter as well.
    end = marked.pop()
    marker = messages[end]["content"][0].pop("prompt_cache_breakpoint")
    for i in range(end - 1, 0, -1):
        if layout[i + 1][0] == "历史问" and i not in marked:
            messages[i]["content"][0]["prompt_cache_breakpoint"] = marker
            marked.append(i)
            marked.sort()
            break


@dataclass(frozen=True, repr=False, kw_only=True)
class Comparison:
    scope: bytes
    layout: tuple[tuple[str, bytes], ...]
    previous: Baseline | None
    history: int
    appendix: int
    available: bytes
    prefix: bytes
    extended: bool
    evidence: bool
    boundaries: tuple[tuple[int, bytes], ...]
    aligned: bool
    resumed: bool
    evidence_writes: int
    skipped_evidence: bool
    window_phase: int | None
    sections: _Sections | None
    rule_location: str
    cold_trimmed: bool = False

    @property
    def deferred(self) -> bool:
        return bool(self.sections and self.sections.deferred)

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
                for block in ("群摘录", "人物档案"):
                    if block in (kind, prior_kind):
                        return block, index, common
                if kind == "历史问" and prior_kind in ("背景", "历史证据", "本轮工具", "本轮"):
                    return "历史追加", index, common
                if "本轮工具" in (kind, prior_kind):
                    return "本轮工具", index, common
                return kind, index, common
            common += int(kind in {"历史问", "历史答"})
        if len(self.layout) != len(self.previous.layout):
            return "长度", min(len(self.layout), len(self.previous.layout)), common
        return "相同", 0, common


@dataclass
class Capabilities:
    compare: bool = True
    additional_tools: bool = True
    split_additions: bool = True
    tool_rule: bool = True
    restrict_tools: bool = True
    search_size: bool = True
    long_prefix: bool = True
    tool_breakpoints: bool = True
    late_instructions: bool = True
    routing_key: bool = True


class PromptCache:
    """Only retain keyed fingerprints and short-lived comparison IDs, never user texts."""

    def __init__(self):
        self._key = secrets.token_bytes(32)
        self._seen: OrderedDict[bytes, Baseline] = OrderedDict()
        self._activity: OrderedDict[bytes, _Activity] = OrderedDict()
        self.disabled: set[str] = set()
        self.features: defaultdict[str, Capabilities] = defaultdict(Capabilities)

    def window_phase(self, request: Request) -> int | None:
        """Start a cold full window with space for the next three appends.

        Keep the same absolute alignment while a session is active, including
        across a turn which omits personal history to discuss another member.
        Only a successful first response commits this two-bit offset.
        """
        prior = self._seen.get(request.cache_scope)
        if prior and prior.window_phase is not None and time.monotonic() - prior.at <= _SHORT:
            return prior.window_phase
        if len(request.history) < 12:
            return None
        if request.history_full:
            return (request.history_offset + 3) % 4
        return 0

    def recent_lookup(self, request: Request) -> bool:
        """Predict a follow-up only from this session's last request, never reuse its data."""
        prior = self._seen.get(request.cache_scope)
        return bool(
            prior
            and prior.asked_history
            and time.monotonic() - prior.at <= 300
            and not request.blocked_history_guide
            and request.tools
            and "qq_history" in request.tools.functions
        )

    def _hash(self, value) -> bytes:
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        return hashlib.blake2b(value.encode(), key=self._key, digest_size=16).digest()

    def _history_rules(self, request: Request, settings: bytes, guidance: str) -> Request:
        """Use the already warm form of the anchor, never omit a required rule."""
        rule = request.history_rules
        fixed = request.instructions[: request.stable_chars]
        live = request.instructions[request.stable_chars :]
        now = time.monotonic()

        def warm(text: str) -> bool:
            activity = self._activity.get(settings + self._hash(text + guidance))
            return bool(
                activity and (now - activity.last <= _SHORT or now < activity.covered_until)
            )

        # An unresolved subject can produce a clarification or a comparison
        # of two people. Keep its rules live unless the longer public prefix
        # is already warm. The per-turn lookup restriction never moves.
        if not warm(fixed + rule) and (
            request.blocked_history_guide or not live.startswith(rule) or warm(fixed)
        ):
            return request
        return replace(
            request,
            instructions=fixed + rule + live.removeprefix(rule),
            stable_chars=len(fixed) + len(rule),
        )

    def place_background(
        self,
        request: Request,
        tools: list[dict],
        effort: str | None,
        *,
        guidance: str,
        available: list[dict],
        low_verbosity: bool,
    ) -> tuple[Request, _Sections | None]:
        """Keep the unchanged leading blocks when the same section keeps changing."""
        if request.history_rules:
            settings = self._hash((request.model, effort, low_verbosity, tools))
            request = self._history_rules(request, settings, guidance)
        ends, profile = _prefix_ends(request)
        if not request.history or not (profile or (ends and request.room_single_reader)):
            return request, None
        parts = [
            ("群摘录", self._hash(request.context[start:end]))
            for start, end in pairwise((0, *ends))
        ]
        if profile:
            start = ends[-1] if ends else 0
            parts.append(("人物档案", self._hash(request.context[start:profile])))
        current = _Sections(tuple(parts))
        prior = self._seen.get(request.cache_scope)
        if not prior or not prior.sections or time.monotonic() - prior.at > _EVIDENCE_WINDOW:
            return request, current
        previous = prior.sections
        for i, (old, new) in enumerate(zip(previous.parts, current.parts, strict=False)):
            if old == new:
                continue
            if (
                old[0] != new[0]
                or (new[0] == "群摘录" and not request.room_single_reader)
                or prior.layout[0][1] != self._hash((request.model, effort, low_verbosity, tools))
                or prior.layout[1][1]
                != self._hash(request.instructions[: request.stable_chars] + guidance)
                or prior.available != self._hash(available)
            ):
                break
            # A single correction or a return to the earlier value isn't churn.
            moving = previous.changed == i and previous.replaced != new[1]
            current = _Sections(current.parts, i, old[1], moving)
            if moving:
                # Only change trusted offsets. All current text stays in context
                # and the remaining suffix is rendered after the personal Q&A.
                # Moving the offset must not make a short retrieved passage
                # look long enough for a new paid write.
                cutoff = request.evidence_end or len(request.context)
                request = replace(
                    request,
                    room_ends=ends[:i],
                    profile_end=0,
                    cache_context=request.cache_context
                    and cutoff - (profile or ends[-1]) >= _MIN_SUFFIX,
                )
            break
        return request, current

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
        prefix_ttl: str = "30m",
        window_phase: int | None = None,
        sections: _Sections | None = None,
    ) -> Comparison:
        layout = [("模型或工具", self._hash((request.model, effort, low_verbosity, tools)))]
        marked = []
        ends, profile = _prefix_ends(request)
        prefix_count = len(ends) + bool(profile)
        extra = 0
        for index, msg in enumerate(messages):
            if msg.get("type") == "additional_tools":
                layout.append(("本轮工具", self._hash(msg["tools"])))
                extra += 1
                continue
            position = index - extra
            if index == 0:
                kind = "常驻指令"
            elif msg.get("role") == "developer":
                kind = "工具说明"
                extra += 1
            elif position <= len(ends):
                kind = "群摘录"
            elif position <= prefix_count:
                kind = "人物档案"
            elif position <= prefix_count + 2 * history:
                kind = "历史问" if (position - prefix_count) % 2 else "历史答"
            elif index == len(messages) - 1:
                kind = "本轮"
            else:
                kind = "背景"
            content = msg["content"]
            # A marker describes a boundary; it is not part of the text being compared.
            if (
                isinstance(content, list)
                and len(content) == 1
                and content[0]["type"] == "input_text"
            ):
                if index and "prompt_cache_breakpoint" in content[0]:
                    marked.append(index)
                    if kind == "背景" and request.evidence_end:
                        kind = "历史证据"
                digest = self._hash(content[0]["text"])
            elif isinstance(content, list):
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
        now = time.monotonic()
        cutoff = now - _SHORT
        while self._seen and next(iter(self._seen.values())).at < cutoff:
            self._seen.popitem(last=False)
        while self._activity and next(iter(self._activity.values())).last <= now - _LONG:
            self._activity.popitem(last=False)
        # Only frequency is shared across scopes. Neither history nor a response ID
        # participates in this key. No key is sent for provider-side routing.
        prefix = layout[0][1] + layout[1][1]
        activity = self._activity.get(prefix)
        extended = self.features[request.model].long_prefix and (
            prefix_ttl == "12h"
            or (prefix_ttl == "auto" and activity is not None and activity.extend(now))
        )
        if extended:
            messages[0]["content"][0]["prompt_cache_breakpoint"]["ttl"] = "12h"
        previous = self._seen.get(request.cache_scope)
        active = self._hash(tools if available is None else available)
        # After two short TTLs without a completed turn, avoid buying a first
        # personal write. Keep the exact input and all shared lookup points.
        # A follow-up, including a tool continuation, uses normal marks again.
        cold_trimmed = False
        if previous is None and (request.idle_seconds or 0) >= 2 * _SHORT:
            for i in marked.copy():
                kind = layout[i + 1][0]
                if kind == "工具说明" or (kind == "群摘录" and not request.room_single_reader):
                    continue
                messages[i]["content"][0].pop("prompt_cache_breakpoint")
                marked.remove(i)
                cold_trimmed = True
        streak = 0
        if history and marked and layout[marked[-1] + 1][0] == "历史证据":
            streak = _changing_evidence(previous, layout, active, now) + 1
        positions = set(marked)
        if previous and len(marked) == 3:
            positions.update(b.position for b in previous.boundaries if b.position <= marked[-1])
        digests = _prefix_digests(self._key, layout, positions)
        aligned, resumed = _align_boundary(messages, layout, marked, previous, digests, cutoff)
        skip = (
            streak > _EVIDENCE_WRITES
            and previous is not None
            and not any(
                edge.at >= cutoff and edge.digest == digests[marked[-1]]
                for edge in previous.boundaries
            )
        )
        if skip:
            _prefer_history(messages, layout, marked)
            digests.update(_prefix_digests(self._key, layout, set(marked) - digests.keys()))
        evidence = any(layout[i + 1][0] not in ("历史问", "工具说明") for i in marked)
        rule_location = "-"
        if rule := request.history_rules:
            if request.instructions.endswith(rule, 0, request.stable_chars):
                rule_location = "前缀"
            elif request.instructions.startswith(rule, request.stable_chars):
                rule_location = "当轮"
            else:
                rule_location = "省略"
        return Comparison(
            scope=request.cache_scope,
            layout=tuple(layout),
            previous=previous,
            history=history,
            appendix=len(request.history) - history,
            available=active,
            prefix=prefix,
            extended=extended,
            evidence=evidence,
            boundaries=tuple((i, digests[i]) for i in marked),
            aligned=aligned,
            resumed=resumed,
            evidence_writes=min(streak, _EVIDENCE_WRITES),
            skipped_evidence=skip,
            window_phase=window_phase,
            sections=sections,
            rule_location=rule_location,
            cold_trimmed=cold_trimmed,
        )

    def finish(self, comparison: Comparison, response, log_id: str):
        if response_field(response, "status") != "completed":
            return
        ident = response_field(response, "id")
        if not isinstance(ident, str) or not re.fullmatch(r"resp_[A-Za-z0-9_-]{1,240}", ident):
            ident = ""
        now = time.monotonic()
        calls = [
            response_field(item, "name")
            for item in response_field(response, "output") or ()
            if response_field(item, "type") == "function_call"
        ]
        counts = token_counts(response_field(response, "usage"))
        eligible = counts.get("cached_tokens", 0) + counts.get("cache_write_tokens", 0) >= 1024
        # A turn about another subject can temporarily have no personal Q&A.
        # Keep only a few recent exact prefix fingerprints, not past prompts
        # or response IDs. A different successful turn must not renew their TTL.
        recent = {}
        if eligible:
            recent = {d: _Boundary(i, d, now) for i, d in reversed(comparison.boundaries)}
        if prior := self._seen.get(comparison.scope):
            for edge in prior.boundaries:
                if len(recent) >= _RECENT_BOUNDARIES:
                    break
                if edge.at >= now - _SHORT:
                    recent.setdefault(edge.digest, edge)
        # A lookup on this turn makes the passage useful again on continuations.
        # Never infer a paid write from unreported or read-only usage.
        measured = eligible and (counts.get("cache_write_tokens") or comparison.skipped_evidence)
        sections = comparison.sections
        if not eligible or calls or not counts.get("cache_write_tokens"):
            sections = None
        self._seen[comparison.scope] = Baseline(
            at=now,
            response_id=ident,
            layout=comparison.layout,
            available=comparison.available,
            asked_history="qq_history" in calls,
            boundaries=tuple(recent.values()),
            evidence_writes=comparison.evidence_writes if measured and not calls else 0,
            window_phase=comparison.window_phase,
            sections=sections,
        )
        self._seen.move_to_end(comparison.scope)
        while len(self._seen) > _CAPACITY:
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

        if eligible:
            activity = self._activity.get(comparison.prefix, _Activity(-_LONG, (), 0))
            self._activity[comparison.prefix] = activity.record(now, comparison.extended)
            self._activity.move_to_end(comparison.prefix)
            while len(self._activity) > _CAPACITY:
                self._activity.popitem(last=False)
        log.info(
            "缓存对照 %s 连续历史=%d 共同历史消息=%d 首差=%s 位置=%d "
            "input_tokens=%s cached_tokens=%s cache_write_tokens=%s "
            "diagnostic=%s reason=%s comparison_reusable_tokens=%s cache_missed_tokens=%s "
            "前缀时长=%s 背景断点=%d 群分块=%d 档案分段=%d 证据分段=%d 断点对齐=%d 工具后置=%d "
            "跨轮对齐=%d 跳过证据断点=%d 历史附录=%d 资料后置=%d 历史规则=%s 跳过个人写入=%d",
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
            "12h" if comparison.extended else "30m",
            int(comparison.evidence),
            sum(kind == "群摘录" for kind, _ in comparison.layout),
            int(any(kind == "人物档案" for kind, _ in comparison.layout)),
            int(any(kind == "历史证据" for kind, _ in comparison.layout)),
            int(comparison.aligned),
            int(any(kind == "本轮工具" for kind, _ in comparison.layout)),
            int(comparison.resumed),
            int(comparison.skipped_evidence),
            comparison.appendix,
            int(comparison.deferred),
            comparison.rule_location,
            int(comparison.cold_trimmed),
        )
