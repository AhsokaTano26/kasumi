import asyncio
import uuid
from collections.abc import Callable
from pathlib import Path

from kasumi.core.conversation import Attachment, Bubble, ImageRetrySource, Message, Peer
from kasumi.core.engine import Engine
from kasumi.core.image_errors import ImageFailure


class Terminal:
    """A local conversation with its own history. It cannot send QQ messages."""

    async def push(self, peer: Peer, text: str) -> None:
        print(text, flush=True)

    async def typing(self, message: Message, seconds: int) -> None:
        pass

    async def send(self, message: Message, parts: list[Bubble]) -> None:
        for part in parts:
            print(f"[表情 {part.stem}]" if isinstance(part, Path) else part, flush=True)

    async def load_images(
        self,
        urls: tuple[str, ...],
        *,
        log_id: str = "-",
        retry_source: ImageRetrySource | None = None,
        on_failure: Callable[[ImageFailure], None] | None = None,
    ) -> tuple[str, ...]:
        return ()

    async def load_pdf(self, url: str) -> str | None:
        return None

    async def load_voice(self, url: str) -> bytes | None:
        return None

    async def load_attachment(self, file: Attachment) -> str | None:
        return None

    async def load_group_file(self, group: str, file: Attachment) -> str:
        raise ValueError("终端没有 QQ 群文件。")

    async def run(self, engine: Engine, prompt: str | None) -> None:
        async def ask(text: str) -> None:
            engine.submit(Message(Peer("terminal", "local"), uuid.uuid4().hex, text))
            await engine.drain()

        if prompt is not None:
            await ask(prompt.strip())
            return
        print("Kasumi · 本地会话，输入 /a 查看命令，/exit 退出。")
        while True:
            try:
                line = (await asyncio.to_thread(input, "> ")).strip()
            except EOFError:
                break
            if line == "/exit":
                break
            if line:
                await ask(line)
