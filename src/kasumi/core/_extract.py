"""Child process entry point. Reads an attachment from stdin, writes text or a JPEG."""

import io
import math
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath

CELL = (320, 200)


def limits():
    if os.name == "posix":
        import resource

        resource.setrlimit(resource.RLIMIT_CPU, (10, 12))
        resource.setrlimit(resource.RLIMIT_FSIZE, (40_000_000, 40_000_000))
        if sys.platform.startswith("linux"):
            resource.setrlimit(resource.RLIMIT_AS, (768 * 1024**2, 768 * 1024**2))


def board(frames):
    from PIL import Image, ImageDraw

    if not frames:
        return b""
    w, h = CELL
    result = Image.new("RGB", (min(3, len(frames)) * w, math.ceil(len(frames) / 3) * h), "#20242c")
    draw = ImageDraw.Draw(result)
    for number, frame in enumerate(frames):
        x, y = number % 3 * w, number // 3 * h
        result.paste(frame, (x + (w - frame.width) // 2, y + (h - frame.height) // 2))
        draw.rectangle((x, y, x + 28, y + 18), fill="#20242c")
        draw.text((x + 5, y + 2), str(number + 1), fill="white")
    buffer = io.BytesIO()
    result.save(buffer, format="JPEG", quality=85)
    return buffer.getvalue()


def animation(data):
    from PIL import Image

    with Image.open(io.BytesIO(data), formats=("GIF",)) as source:
        if source.width * source.height > 16_000_000 or source.n_frames > 300:
            return b""
        count = min(6, source.n_frames)
        frames = []
        for i in range(count):
            source.seek(round((source.n_frames - 1) * i / max(1, count - 1)))
            # Transparent stickers often use black outlines and black as the
            # transparent palette colour. Dropping alpha erases the outlines.
            frame = source.convert("RGBA")
            frame.thumbnail(CELL)
            matte = Image.new("RGB", frame.size, "white")
            matte.paste(frame, mask=frame.getchannel("A"))
            frames.append(matte)
        return board(frames)


def video(data):
    from PIL import Image

    if data[4:8] != b"ftyp":
        return b""
    # Fixed file name, local MP4 demuxer and local protocol only.
    with tempfile.TemporaryDirectory(prefix="kasumi-clip-") as work:
        source = Path(work) / "clip.mp4"
        source.write_bytes(data)
        flags = ["-v", "error", "-protocol_whitelist", "file", "-f", "mov"]
        duration = float(
            subprocess.check_output(
                [
                    "ffprobe",
                    *flags,
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(source),
                ],
                timeout=3,
            )
        )
        if not 0 < duration <= 600:
            return b""
        w, h = CELL
        vf = f"fps={9 / duration:.7f},scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"
        pixels = subprocess.check_output(
            [
                "ffmpeg",
                "-nostdin",
                "-threads",
                "1",
                "-filter_threads",
                "1",
                *flags,
                "-i",
                str(source),
                "-map",
                "0:v:0",
                "-an",
                "-sn",
                "-vf",
                vf,
                "-frames:v",
                "9",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "pipe:1",
            ],
            timeout=10,
        )
        size = w * h * 3
        return board(
            [
                Image.frombytes("RGB", CELL, pixels[i : i + size])
                for i in range(0, len(pixels), size)
            ]
        )


class TextHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.ignored = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self.ignored += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head"):
            self.ignored = max(0, self.ignored - 1)

    def handle_data(self, data):
        if not self.ignored:
            self.parts.append(data.strip())


def html(data):
    parser = TextHTML()
    parser.feed(data.decode("utf-8-sig", errors="replace"))
    return "\n".join(filter(None, parser.parts))


def office(kind, data):
    from defusedxml.ElementTree import fromstring

    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        files = archive.infolist()
        if len(files) > 1200 or sum(f.file_size for f in files) > 40_000_000:
            raise ValueError
        for item in files:
            path = PurePosixPath(item.filename)
            if (
                path.is_absolute()
                or ".." in path.parts
                or item.file_size > 10_000_000
                or item.file_size > max(1_000_000, item.compress_size * 200)
                or item.flag_bits & 1
            ):
                raise ValueError

        def parse(name):
            return fromstring(archive.read(name), forbid_dtd=True)

        def tag(t):
            return t.tag.rsplit("}", 1)[-1]

        def paragraphs(tree, labels):
            for el in tree.iter():
                if tag(el) in labels:
                    yield "".join(el.itertext()).strip()

        if kind == "docx":
            yield from paragraphs(parse("word/document.xml"), {"p"})
        elif kind in {"odt", "ods", "odp"}:
            yield from paragraphs(parse("content.xml"), {"p", "h"})
        elif kind == "epub":
            for f in files:
                if f.filename.lower().endswith((".xhtml", ".html", ".htm")):
                    yield html(archive.read(f))
        else:
            if kind == "xlsx":
                names = r"xl/worksheets/sheet(\d+)\.xml"
                shared = []
                if "xl/sharedStrings.xml" in archive.namelist():
                    shared = list(paragraphs(parse("xl/sharedStrings.xml"), {"si"}))
            else:
                names = r"ppt/slides/slide(\d+)\.xml"
            ordered = sorted(
                (int(m[1]), f.filename) for f in files if (m := re.fullmatch(names, f.filename))
            )
            for n, name in ordered:
                root = parse(name)
                if kind == "pptx":
                    yield f"[幻灯片 {n}]"
                    yield from paragraphs(root, {"t"})
                    continue
                yield f"[工作表 {n}]"
                for row in root.iter():
                    if tag(row) != "row":
                        continue
                    items = []
                    for cell in row:
                        if tag(cell) != "c":
                            continue
                        value = "".join(paragraphs(cell, {"v", "t"}))
                        if cell.get("t") == "s" and value.isdecimal() and int(value) < len(shared):
                            value = shared[int(value)]
                        items.append(value)
                    yield "\t".join(items)


def document(kind, data):
    if kind == "pdf":
        from pypdf import PdfReader

        if not data.startswith(b"%PDF-"):
            return
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            return
        for page in reader.pages[:40]:
            yield page.extract_text()
    elif kind in ("txt", "md", "csv"):
        if b"\0" not in data:
            try:
                yield data.decode("utf-8-sig")
            except UnicodeError:
                yield data.decode("gb18030")
    elif kind in ("html", "htm"):
        yield html(data)
    elif kind == "rtf":
        from striprtf.striprtf import rtf_to_text

        if data.startswith(b"{\\rtf"):
            yield rtf_to_text(data.decode("latin1"))
    elif kind == "doc":
        if data.startswith(b"\xd0\xcf\x11\xe0"):
            yield subprocess.check_output(["antiword", "-"], input=data, timeout=5).decode(
                "utf-8", errors="replace"
            )
    else:
        yield from office(kind, data)


def main():
    limits()
    kind = sys.argv[1]
    data = sys.stdin.buffer.read(32_000_001)
    if len(data) > 32_000_000:
        return
    if kind in ("mp4", "gif"):
        sys.stdout.buffer.write(video(data) if kind == "mp4" else animation(data))
        return
    body = ""
    for piece in document(kind, data):
        if piece.strip():
            body += piece.strip()[:32000] + "\n"
            if len(body) >= 32000:
                break
    sys.stdout.buffer.write(body[:32000].strip().encode())


if __name__ == "__main__":
    main()
