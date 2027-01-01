from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, Protocol

from kasumi.core.drawing import Drawing, GeneratedImage
from kasumi.core.sessions import History

if TYPE_CHECKING:
    from kasumi.tools import Toolbox

type Action = Literal["queue", "interrupt", "fork_side", "fork_takeover", "steer"]


@dataclass(frozen=True)
class Request:
    model: str
    instructions: str
    history: History
    text: str
    images: tuple[str, ...] = ()
    web_search: bool = False
    pdf: str | None = None
    context: str = ""
    tools: "Toolbox | None" = field(default=None, repr=False, compare=False)
    progress: Callable[[str], None] | None = field(default=None, repr=False, compare=False)
    on_text: Callable[[str], Awaitable[None]] | None = field(
        default=None, repr=False, compare=False
    )
    log_id: str = field(default="-", repr=False, compare=False)
    markdown_citations: bool = False
    # In-process comparison scope only. Never forwarded as an API routing key.
    cache_scope: bytes = field(default=b"", repr=False, compare=False)
    stable_chars: int = 0
    history_offset: int = 0
    diagnostic: bool = False
    concise: bool = False  # Opt in for live chat only. Tools and internal jobs keep their budgets.
    # Eligible chat, ineligible turn. Never add a handler for this flag.
    drawing_blocked: bool = False
    # An explicitly authorized, single function turn. Deliver only its local receipt.
    required_action: str = ""
    # A scoped history lookup may need the same evidence across local tool calls.
    cache_context: bool = False
    # Static description only. The requested person could not be resolved.
    blocked_history_guide: str = field(default="", repr=False)
    # Exclusive offsets into context, set by the trusted room renderer only.
    room_ends: tuple[int, ...] = ()
    profile_end: int = 0
    evidence_end: int = 0
    # Layout hint only. A handler must still have been authorized for this message.
    group_owner_drawing: bool = False
    # The retained window hit the configured pair limit, not just a byte limit.
    history_full: bool = False
    # Unknown and shared rooms both keep their common blocks first.
    room_single_reader: bool = False
    # Public conditional rules only. Material, targets and privileges stay live.
    history_rules: str = field(default="", repr=False)
    # Age of this exact personal conversation, never provider metadata.
    idle_seconds: int | None = field(default=None, repr=False, compare=False)


class ModelError(Exception):
    """An actionable public message, safe to forward to the chat."""

    def __init__(self, message: str, *, stop_reason: str = ""):
        super().__init__(message)
        self.stop_reason = stop_reason


class Backend(Protocol):
    async def label_sticker(self, options: dict, log_id: str) -> tuple[str, dict[str, int]]: ...
    async def observe(self, options: dict) -> tuple[str, dict[str, int]]: ...
    async def chime(self, options: dict, log_id: str) -> tuple[str, dict[str, int]]: ...
    async def public_search(self, options: dict, log_id: str) -> tuple[str, dict[str, int]]: ...
    async def transcribe(self, audio: bytes, extension: str) -> str: ...
    async def list_models(self) -> list[str]: ...
    async def generate(self, prompt: Request) -> str | Drawing: ...
    async def draw(
        self, drawing: Drawing, images: tuple[str, ...], *, safety_id: str, log_id: str
    ) -> GeneratedImage: ...
    async def route(self, active: str, incoming: str) -> Action: ...
