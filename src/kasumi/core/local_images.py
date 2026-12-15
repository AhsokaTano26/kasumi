"""Resolve QQ images only via explicitly shared directories. No global file search."""

import io
import os
import re
import stat
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from kasumi.config import Settings
from kasumi.core.stickers import SUFFIXES

if TYPE_CHECKING:
    from kasumi.core.conversation import Peer

MAX_SOURCE = 20_000_000
DIRECT_LIMIT = 4_900_000
IMAGE_MARKER = re.compile(r"\[image:([^\]\n]*)\]")


def folders(cfg: Settings, peer: "Peer") -> dict[str, Path]:
    if peer.bot != cfg.qq.app_id:
        return {}
    return {
        name: folder.path
        for name, folder in cfg.image_folders.items()
        if peer.permitted(folder, cfg.access)
    }


@dataclass(frozen=True)
class LocalImage:
    root: Path = field(repr=False)
    parts: tuple[str, ...] = field(repr=False)

    def read(self) -> bytes:
        if os.open not in os.supports_dir_fd or self.root.is_symlink():
            raise ValueError
        # Keep parent descriptors open until after reading so a replacement
        # symlink cannot redirect an approved name between validation and use.
        with ExitStack() as stack:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            directory = os.open(self.root, flags | os.O_DIRECTORY)
            stack.callback(os.close, directory)
            for name in self.parts[:-1]:
                directory = os.open(name, flags | os.O_DIRECTORY, dir_fd=directory)
                stack.callback(os.close, directory)
            fd = os.open(self.parts[-1], flags, dir_fd=directory)
            with os.fdopen(fd, "rb") as src:
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_nlink != 1
                    or not 0 < info.st_size <= MAX_SOURCE
                ):
                    raise ValueError
                data = src.read(MAX_SOURCE + 1)
                if len(data) != info.st_size:
                    raise ValueError
        return encode_upload(data, SUFFIXES[Path(self.parts[-1]).suffix.lower()])


def select(roots: dict[str, Path], value: str) -> LocalImage | None:
    value = value.strip()
    if not roots or len(value) > 768 or re.search(r"[\x00-\x1f\\\[\]]", value):
        return None
    if value.startswith("/"):
        path = Path(value)
        root = next((root for root in roots.values() if path.is_relative_to(root)), None)
        if root is None:
            return None
        relative = str(path.relative_to(root))
    else:
        alias, _, relative = value.partition("/")
        root = roots.get(alias)
    parts = tuple(relative.split("/"))
    if (
        not root
        or len(parts) > 12
        or any(not p or p.startswith(".") for p in parts)
        or Path(parts[-1]).suffix.lower() not in SUFFIXES
    ):
        return None
    return LocalImage(root, parts)


def encode_upload(data: bytes, fmt: str) -> bytes:
    from PIL import Image, ImageOps

    try:
        with Image.open(io.BytesIO(data), formats=[fmt]) as original:
            if original.width * original.height > 24_000_000:
                raise ValueError
            # Whole-file image upload is specified for PNG/JPEG. Render the first
            # frame and strip metadata, including EXIF location and comments.
            source = ImageOps.exif_transpose(original)
            alpha = source.has_transparency_data
            photo = source.convert("RGBA" if alpha else "RGB")
            photo.info.clear()
            for side in (4096, 2048, 1024):
                photo.thumbnail((side, side), Image.Resampling.LANCZOS)
                out = io.BytesIO()
                photo.save(out, format="PNG" if alpha or fmt == "PNG" else "JPEG", quality=90)
                if out.tell() <= DIRECT_LIMIT:
                    return out.getvalue()
    except (Image.DecompressionBombError, SyntaxError, OverflowError, EOFError) as error:
        raise ValueError from error
    raise ValueError
