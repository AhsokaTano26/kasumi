"""Decode one owner-selected picture, strip metadata and bound animation work."""

import hashlib
import io
from dataclasses import dataclass

from PIL import Image, ImageOps

from kasumi.core.stickers import MAX_BYTES, SUFFIXES

MAX_SIDE = 1280
MAX_FRAMES = 100
MAX_PIXELS = 16_000_000


@dataclass(frozen=True, repr=False)
class Picture:
    data: bytes
    preview: bytes

    @property
    def digest(self) -> bytes:
        return hashlib.sha256(self.data).digest()


def _preview(frames: list[Image.Image]) -> bytes:
    """Only a small, metadata-free JPEG goes to the labeler."""
    size = 512 if len(frames) == 1 else 256
    count = min(len(frames), 4)
    paper = Image.new("RGB", (min(count, 2) * size, (1 + int(count > 2)) * size), "white")
    for i in range(count):
        index = round(i * (len(frames) - 1) / max(1, count - 1))
        tile = frames[index].copy()
        tile.thumbnail((size, size), Image.Resampling.LANCZOS)
        x = i % 2 * size + (size - tile.width) // 2
        y = i // 2 * size + (size - tile.height) // 2
        paper.paste(tile, (x, y), tile)
    out = io.BytesIO()
    paper.save(out, format="JPEG", quality=85)
    return out.getvalue()


def prepare(data: bytes) -> Picture:
    if not 0 < len(data) <= MAX_BYTES:
        raise ValueError
    frames, durations = [], []
    try:
        with Image.open(io.BytesIO(data), formats=tuple(set(SUFFIXES.values()))) as source:
            loop = source.info.get("loop")
            pixels = 0
            for i in range(MAX_FRAMES + 1):
                if i:
                    try:
                        source.seek(i)
                    except EOFError:
                        break
                pixels += source.width * source.height
                if i == MAX_FRAMES or pixels > MAX_PIXELS:
                    raise ValueError
                frame = ImageOps.exif_transpose(source).convert("RGBA")
                durations.append(max(10, min(int(source.info.get("duration", 100)), 60_000)))
                frame.info.clear()
                frame.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
                frames.append(frame)
        output = io.BytesIO()
        if len(frames) > 1:
            frames[0].save(
                output,
                format="GIF",
                save_all=True,
                append_images=frames[1:],
                duration=durations,
                disposal=2,
                **({"loop": loop} if isinstance(loop, int) and 0 <= loop <= 65535 else {}),
            )
        elif frames[0].getextrema()[3][0] == 255:
            flat = frames[0].convert("RGB")
            flat.save(output, format="PNG")
            if output.tell() > 1_000_000:
                output = io.BytesIO()
                flat.save(output, format="JPEG", quality=92)
        else:
            frames[0].save(output, format="PNG")
        if not 0 < output.tell() <= MAX_BYTES:
            raise ValueError
        return Picture(output.getvalue(), _preview(frames))
    except (OSError, EOFError, OverflowError, SyntaxError, TypeError, Image.DecompressionBombError):
        raise ValueError from None
