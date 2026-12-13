"""Optional public lookups using an operator-installed bili CLI without a logged-in profile."""

import asyncio
import json
import os
import re
import signal
import tempfile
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


async def run(executable: str, query: Query, question: str) -> str:
    argv = arguments(query, question)
    with tempfile.TemporaryDirectory(prefix="kasumi-bili-") as work:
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
            if await proc.wait():
                return "哔哩哔哩没有返回可用的公开内容。"
            return json.dumps(public(json.loads(buf)), ensure_ascii=False)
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
