"""Run bundled, non-interactive decoders under a time and output budget."""

import asyncio
import os
import signal
import sys
import tempfile
from pathlib import Path

WORKER = Path(__file__).resolve().with_name("_extract.py")
MOTION = {"mp4", "gif"}
DOCUMENTS = {
    "pdf",
    "doc",
    "docx",
    "pptx",
    "xlsx",
    "odt",
    "odp",
    "ods",
    "epub",
    "txt",
    "md",
    "csv",
    "rtf",
    "html",
    "htm",
}


async def extract(kind: str, data: bytes, *, seconds: float = 16) -> bytes:
    if not data or len(data) > 32_000_000 or kind not in MOTION | DOCUMENTS:
        return b""
    with tempfile.TemporaryDirectory(prefix="kasumi-media-") as work:
        return await _run(kind, data, seconds, work)


async def _run(kind: str, data: bytes, seconds: float, work: str) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-B",
        str(WORKER),
        kind,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=os.name == "posix",
        cwd=work,
        env={"PATH": os.environ.get("PATH", os.defpath), "LANG": "C.UTF-8", "TMPDIR": work},
    )
    try:
        async with asyncio.timeout(seconds):
            output, _ = await proc.communicate(data)
        return output if not proc.returncode and len(output) <= 1_000_000 else b""
    except TimeoutError:
        return b""
    finally:
        if proc.returncode is None:
            try:
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
