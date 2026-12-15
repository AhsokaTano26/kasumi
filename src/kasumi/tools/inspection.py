"""Select verified Python sources from this running package, never a user-supplied path."""

import base64
import hashlib
import re
from importlib import metadata
from pathlib import Path

from kasumi.config import Settings
from kasumi.editing.workspace import READABLE, Snapshot, _raw
from kasumi.tools.repository import BLOCKED, SENSITIVE

_PRIVATE = re.compile(
    r"\b[a-f0-9]{32,}\b|(?:sk|resp|sess|proj)[_-][\w-]{8,}|"
    r"(?<![\w/])[A-Za-z0-9+/_-]{64,}={0,2}(?!\w)|"
    r"(?:(?:token|password|passwd|secret|api[_-]?key|authorization|cookie)['\"]?\s*[:=]\s*['\"]\S)"
    r"|bearer\s+\S+|(?:https?|file)://|/(?:Users|home|private|var)/|[a-z]:\\Users\\"
    r"|-----[A-Z ]*PRIVATE KEY-----",
    re.I,
)


def private_line(line: str, cfg: Settings) -> bool:
    return bool(
        SENSITIVE.search(line)
        or _PRIVATE.search(line)
        or any(
            secret and secret in line
            for secret in (
                cfg.qq.secret.get_secret_value(),
                cfg.openai.api_key.get_secret_value(),
                cfg.openai.router_api_key.get_secret_value(),
            )
        )
    )


def _installed(package: Path) -> Snapshot:
    # A release lives in its own wheel. HEAD/the checkout can already be newer,
    # or the worker may have rolled back to an older, known-good release.
    files = {}
    for item in metadata.distribution("kasumi").files or ():
        name = "src/" + item.as_posix()
        if not READABLE.fullmatch(name) or BLOCKED.search(name) or len(files) >= 160:
            continue
        path = package.parent / item.as_posix()
        if not item.hash or item.hash.mode != "sha256" or item.locate().resolve() != path:
            continue
        raw = _raw(path)
        digest = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).rstrip(b"=").decode()
        if digest == item.hash.value and b"\0" not in raw:
            files[name] = raw.decode("utf-8").splitlines(keepends=True)
    return Snapshot(package, files)


def runtime_source(cfg: Settings) -> Snapshot:
    package = Path(__file__).resolve().parents[1]
    if package.parent.name == "src" and (package.parents[1] / ".git").is_dir():
        source = Snapshot.capture(package.parents[1], read_only=True)
    else:
        source = _installed(package)
    # Remove sensitive values before *either* search or reading, keeping line numbers.
    for lines in source.files.values():
        pem = False
        for i, line in enumerate(lines):
            if "-----BEGIN " in line and "PRIVATE KEY-----" in line:
                pem = True
            if pem or len(line) > 1200 or private_line(line, cfg):
                lines[i] = "[已隐藏]\n"
            if "-----END " in line and "PRIVATE KEY-----" in line:
                pem = False
    return source
