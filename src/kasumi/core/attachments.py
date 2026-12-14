"""Run bundled, non-interactive decoders under a time and output budget."""

import asyncio
import os
import re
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


# QQ sometimes serializes forwarded media into lines in an embedded text node.
# The filename, dimensions and signed URL are transient, never prompt text.
_ROW = re.compile(
    r"\[附件[ \t]*[0-9]{1,4}\][ \t]*类型[：:][ \t]*(?P<kind>[^ \t\r\n]+)(?P<fields>[^\r\n]*)"
)
_PHOTO = re.compile(
    r"[ \t]+文件名[：:][^\r\n]{1,1024}?[ \t]+URL[：:][ \t]*"
    r"(?P<url>(?:https:)?//multimedia\.nt\.qq\.com(?:\.cn)?/download\?[^\s<>\\#]{1,8100})[ \t]*",
    re.I,
)


def attachment_labels(text: str, *, images: list[str] | None = None) -> str:
    """Only the decoder of a current quote may collect image URLs. Never fetch here."""
    if "[附件" not in text:
        return text

    def label(row: re.Match[str]) -> str:
        if row["kind"] != "图片":
            return "[附件]"
        start = text.rfind("\n", 0, row.start()) + 1
        if images is not None and len(images) < 6 and not text[start : row.start()].strip():
            photo = _PHOTO.fullmatch(row["fields"])
            if photo and photo["url"] not in images:
                images.append(photo["url"])
        return "[图片]"

    return _ROW.sub(label, text)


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
