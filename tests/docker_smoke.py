"""Offline production-image check. Run with the restricted container flags in docs/operations.md."""

import asyncio
import io
import os
import subprocess

from PIL import Image

from kasumi.config import load
from kasumi.core.attachments import extract
from kasumi.core.sessions import Store


def main():
    assert os.geteuid() != 0
    subprocess.run(["kasumi", "init"], check=True)
    env = {
        **os.environ,
        "QQ_BOT_ID": "123",
        "QQ_BOT_SECRET": "offline",
        "OPENAI_API_KEY": "offline",
    }
    subprocess.run(["kasumi", "--check"], env=env, check=True)
    cfg = load()
    db = Store(cfg.database, 16, 4000)
    db.active("terminal::local")
    db.close()
    subprocess.run(["kasumi", "backup", str(cfg.home / "duplicate.sqlite3")], check=True)
    raw = subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-threads",
            "1",
            "-filter_threads",
            "1",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=160x90:duration=1:rate=12",
            "-c:v",
            "mpeg4",
            "-movflags",
            "frag_keyframe+empty_moov",
            "-f",
            "mp4",
            "pipe:1",
        ],
        timeout=6,
    )
    image = asyncio.run(extract("mp4", raw))
    assert image, "MP4 worker did not return a storyboard"
    assert Image.open(io.BytesIO(image)).size == (960, 600)
    assert asyncio.run(extract("txt", "中文".encode())).decode() == "中文"
    print("Offline image checks passed")


if __name__ == "__main__":
    main()
