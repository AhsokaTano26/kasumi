"""Optional public lookups using an operator-installed bili CLI without a logged-in profile."""

import asyncio
import json
import os
import re
import signal
import tempfile
from pathlib import Path
from typing import Literal

from kasumi.config import Options


class Query(Options):
    action: Literal[
        "video",
        "subtitles",
        "comments",
        "summary",
        "related",
        "search",
        "user",
        "user-videos",
        "hot",
        "rank",
    ]
    target: str


def arguments(query: Query, question: str) -> list[str]:
    name, target = query.action, query.target
    if name in {"hot", "rank"}:
        if target or not any(
            s in question.lower() for s in ("b站", "bilibili", "哔哩哔哩", "热门", "排行")
        ):
            raise ValueError
        return [name, "--max", "10", "--json"]
    if (
        not target
        or not target.isprintable()
        or target not in question
        or target.startswith("-")
        or len(target) > 80
    ):
        raise ValueError
    if name == "search":
        args = ["search", "--type", "video", "--max", "10"]
    elif name in ("user", "user-videos"):
        if not re.fullmatch(r"[0-9]{1,18}", target):
            raise ValueError
        args = [name] if name == "user" else [name, "--max", "10"]
    else:
        if not re.fullmatch(r"(?:BV[0-9a-zA-Z]{10}|av[0-9]{1,16})", target):
            raise ValueError
        flags = {
            "subtitles": "--subtitle",
            "comments": "--comments",
            "summary": "--ai",
            "related": "--related",
        }
        args = ["video"]
        if name in flags:
            args.append(flags[name])
    return [*args, "--json", "--", target]


def public(value):
    if isinstance(value, dict):
        return {
            k: public(v)
            for k, v in value.items()
            if not re.search(
                r"(?i)token|cookie|secret|authorization|session|headers|playurl|base_url", k
            )
        }
    if isinstance(value, list):
        return [public(v) for v in value]
    return value


async def _call(executable: str, argv: list[str], work: str) -> bytes | None:
    env = {
        "HOME": work,
        "TMPDIR": work,
        "LANG": "C.UTF-8",
        "XDG_CONFIG_HOME": work,
        "XDG_CACHE_HOME": work,
        "PATH": os.getenv("PATH", os.defpath),
    }
    proc = await asyncio.create_subprocess_exec(
        executable,
        *argv,
        cwd=work,
        env=env,
        start_new_session=os.name == "posix",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        buf = bytearray()
        while piece := await proc.stdout.read(65536):
            buf.extend(piece)
            if len(buf) > 1_000_000:
                raise ValueError
        return None if await proc.wait() else bytes(buf)
    finally:
        if proc.returncode is None:
            try:
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except ProcessLookupError:
                pass
            await proc.stdout.read()
            await proc.wait()


async def run(executable: str, query: Query, question: str) -> str:
    argv = arguments(query, question)
    with tempfile.TemporaryDirectory(prefix="kasumi-bili-") as work:
        if not (buf := await _call(executable, argv, work)):
            return "哔哩哔哩没有返回可用的公开内容。"
        return json.dumps(public(json.loads(buf)), ensure_ascii=False)


class Audio(Options):
    target: str


def audio_targets(allowed: list[str], question: str) -> list[str]:
    if not allowed or not re.search(r"转写|听写|转文字|语音转文本|\btranscribe\b", question, re.I):
        return []
    ids = re.findall(r"(?<![A-Za-z0-9])BV[A-Za-z0-9]{10}(?![A-Za-z0-9])", question)
    return [target for target in dict.fromkeys(ids) if target in allowed][:4]


def _track(folder: Path) -> tuple[bytes, str]:
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError
    files = list(folder.iterdir())
    if len(files) != 1:
        raise ValueError
    clip = files[0]
    if clip.is_symlink() or not clip.is_file() or not 0 < clip.stat().st_size <= 24_000_000:
        raise ValueError
    with clip.open("rb") as source:
        body = source.read(24_000_001)
    ext = clip.suffix.lower().removeprefix(".")
    signatures = {
        "m4a": body[4:8] == b"ftyp",
        "mp3": body.startswith(b"ID3")
        or (len(body) >= 2 and body[0] == 255 and body[1] & 224 == 224),
        "flac": body.startswith(b"fLaC"),
        "ogg": body.startswith(b"OggS"),
        "webm": body.startswith(b"\x1aE\xdf\xa3"),
        "wav": body.startswith(b"RIFF") and body[8:12] == b"WAVE",
    }
    if len(body) > 24_000_000 or not signatures.get(ext):
        raise ValueError
    return body, ext


async def audio(executable: str, target: str) -> tuple[bytes, str]:
    if not re.fullmatch(r"BV[A-Za-z0-9]{10}", target):
        raise ValueError
    with tempfile.TemporaryDirectory(prefix="kasumi-bili-") as work:
        raw = await _call(executable, ["video", "--json", "--", target], work)
        if not raw:
            raise ValueError
        video = json.loads(raw)["data"]["video"]
        seconds = video["duration_seconds"]
        if video["bvid"] != target or type(seconds) is not int or not 1 <= seconds <= 1200:
            raise ValueError
        out = Path(work) / "audio"
        out.mkdir(mode=0o700)
        if (
            await _call(executable, ["audio", "--no-split", "-o", str(out), "--", target], work)
            is None
        ):
            raise ValueError
        return await asyncio.to_thread(_track, out)
