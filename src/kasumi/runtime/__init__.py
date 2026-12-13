from dataclasses import dataclass
from typing import Literal, Protocol

from kasumi.core.sessions import History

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


class ModelError(Exception):
    """An actionable public message, safe to forward to the chat."""


class Backend(Protocol):
    async def generate(self, prompt: Request) -> str: ...
    async def route(self, active: str, incoming: str) -> Action: ...
