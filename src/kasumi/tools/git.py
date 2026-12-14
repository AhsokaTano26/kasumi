"""Use only the trusted checkout's Git configuration and a minimal environment."""

import os
import subprocess
from pathlib import Path


def git(root: Path, *args: str, stdin: bytes = b"") -> bytes:
    result = subprocess.run(
        [
            "git",
            "--no-pager",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "log.showSignature=false",
            "-c",
            "credential.helper=",
            "-c",
            "http.followRedirects=false",
            "-c",
            "submodule.recurse=false",
            *args,
        ],
        cwd=root,
        input=stdin,
        timeout=5,
        capture_output=True,
        check=True,
        env={
            "PATH": os.getenv("PATH", os.defpath),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ALLOW_PROTOCOL": "https:file",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "LC_ALL": "C",
        },
    )
    return result.stdout
