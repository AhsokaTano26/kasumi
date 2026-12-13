"""Public, operator-curated stickers. A manifest may label or hide, never select paths."""

import argparse
import html
import io
import json
import os
import re
import secrets
import tempfile
from pathlib import Path

from pydantic import Field, TypeAdapter, ValidationError

from kasumi.config import ConfigError, Options

MAX_BYTES = 4_000_000
SUFFIXES = {".jpeg": "JPEG", ".jpg": "JPEG", ".png": "PNG", ".gif": "GIF", ".webp": "WEBP"}
NAME = re.compile(r"[\w-]{1,40}")


class Label(Options):
    description: str = Field("", max_length=60, pattern=r"^[^\x00-\x1f\[\]]*$")
    enabled: bool = True


def _labels(folder: Path) -> dict[str, Label]:
    path = folder / "manifest.json"
    if path.is_symlink() or folder.is_symlink():
        raise ConfigError("表情目录和清单不能是软链接。")
    if not path.exists():
        return {}
    if not path.is_file() or path.stat().st_size > 128_000:
        raise ConfigError("表情清单过大或格式错误。")
    try:
        labels = TypeAdapter(dict[str, Label]).validate_json(path.read_bytes())
    except ValidationError:
        raise ConfigError("请检查 stickers/manifest.json 的格式。") from None
    if not all(NAME.fullmatch(k) for k in labels):
        raise ConfigError("表情清单中有无效 ID。")
    return labels


def _images(folder: Path, *, strict: bool = False) -> dict[str, Path]:
    images = {}
    if folder.is_dir() and not folder.is_symlink():
        for path in sorted(folder.iterdir()):
            if (
                NAME.fullmatch(path.stem)
                and path.suffix.lower() in SUFFIXES
                and not path.is_symlink()
                and path.is_file()
                and 0 < path.stat().st_size <= MAX_BYTES
            ):
                if strict and path.stem in images:
                    raise ConfigError("同一表情 ID 对应多张图片，请先处理重名。")
                images.setdefault(path.stem, path)
    return images


def catalogue(folder: Path) -> tuple[dict[str, Path], list[str]]:
    images = {}
    descriptions = []
    try:
        labels = _labels(folder)
        for key, path in _images(folder).items():
            label = labels.get(key, Label())
            if not label.enabled:
                continue
            images[key] = path
            descriptions.append(f"{key}（{label.description}）" if label.description else key)
            if len(images) == 64:
                break
    except (OSError, ConfigError):
        return {}, []
    return images, descriptions


def _check(path: Path) -> None:
    from PIL import Image

    if (
        path.is_symlink()
        or not path.is_file()
        or path.stat().st_size > MAX_BYTES
        or path.suffix.lower() not in SUFFIXES
    ):
        raise ConfigError("请提供不超过 4 MB 的 PNG、JPEG、GIF 或 WebP 图片。")
    try:
        with Image.open(path, formats=(SUFFIXES[path.suffix.lower()],)) as image:
            if image.width * image.height > 16_000_000:
                raise ValueError
            image.verify()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise ConfigError("表情图片无效、尺寸过大或与扩展名不符。") from None


def _thumbnail(path: Path, side: int) -> bytes:
    from PIL import Image, ImageOps

    if not 64 <= side <= 2048:
        raise ConfigError("静态表情长边限制为 64 至 2048 像素。")
    try:
        with Image.open(path, formats=(SUFFIXES[path.suffix.lower()],)) as image:
            if getattr(image, "is_animated", False):
                raise ConfigError("缩放只适用于静态图片。导入动图请去掉 --max-side。")
            image = ImageOps.exif_transpose(image).convert("RGBA")
            image.thumbnail((side, side), Image.Resampling.LANCZOS)
            output = io.BytesIO()
            image.save(output, format="WEBP", quality=90)
    except (OSError, SyntaxError, Image.DecompressionBombError):
        raise ConfigError("静态表情缩放失败，请检查文件或 WebP 支持。") from None
    if output.tell() > MAX_BYTES:
        raise ConfigError("缩放后仍超过 4 MB，请选择更短的长边。")
    return output.getvalue()


def _write(path: Path, data: bytes) -> None:
    if path.is_symlink():
        raise ConfigError("表情库输出文件不能是软链接。")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data)
    os.replace(tmp.name, path)


def _save(folder: Path, labels: dict[str, Label]) -> None:
    data = json.dumps({k: v.model_dump() for k, v in labels.items()}, ensure_ascii=False, indent=2)
    if len(data.encode()) > 128_000:
        raise ConfigError("表情清单过大。")
    _write(folder / "manifest.json", data.encode())


def _sync(folder: Path, images: dict[str, Path], labels: dict[str, Label]) -> None:
    lines = [
        "# Kasumi 表情目录",
        "",
        "此文件由 `kasumi stickers sync` 生成。聊天中只加载前 64 张已启用的表情。",
        "",
    ]
    for key, path in images.items():
        label = labels.get(key, Label())
        state = "启用" if label.enabled else "停用"
        description = html.escape(label.description)
        lines.append(f"- `{key}` · {state} · `{path.name}` {description}".rstrip())
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    _write(folder / "catalogue.md", ("\n".join(lines) + "\n").encode())


def commands(actions) -> None:
    menu = actions.add_parser("stickers", help="管理公开表情库")
    sub = menu.add_subparsers(dest="operation", required=True)
    for name in ("list", "check", "sync", "add", "remove", "describe", "enable", "disable"):
        item = sub.add_parser(name)
        if name not in ("list", "check", "sync"):
            item.add_argument("key")
        if name == "add":
            item.add_argument("image", type=Path)
            item.add_argument("--description", default="")
            item.add_argument("--max-side", type=int, help="静态图缩小为 WebP，指定最长边像素")
        if name == "describe":
            item.add_argument("description")


def manage(folder: Path, args: argparse.Namespace) -> None:
    labels = _labels(folder)
    op = args.operation
    images = _images(folder, strict=op != "list")
    if op in ("list", "check", "sync"):
        if op != "list" and (set(labels) - set(images)):
            raise ConfigError("清单中有缺失或不合规的图片。")
        for key, path in images.items():
            if op != "list":
                _check(path)
            entry = labels.get(key, Label())
            print(key, "启用" if entry.enabled else "停用", path.name, entry.description)
        if op == "sync":
            _sync(folder, images, labels)
            print("已更新", folder / "catalogue.md")
        print(f"共 {len(images)} 张表情，每轮使用最多 64 张已启用表情。")
        return
    key = args.key
    if not NAME.fullmatch(key):
        raise ConfigError("表情 ID 限 1 至 40 个字母、数字、汉字、下划线或连字符。")
    if op != "add" and key not in images:
        raise ConfigError("表情不存在。")
    if op == "remove":
        removed = folder / ".removed"
        if removed.is_symlink():
            raise ConfigError("表情回收目录不能是软链接。")
        removed.mkdir(mode=0o700, exist_ok=True)
        path = images[key]
        saved = removed / f"{key}-{secrets.token_hex(6)}{path.suffix}"
        labels.pop(key, None)
        path.rename(saved)
        try:
            _save(folder, labels)
        except (ConfigError, OSError):
            saved.rename(path)
            raise
        print("已移出表情库，图片保留在", saved)
        return
    old = labels.get(key, Label())
    try:
        labels[key] = Label(
            description=getattr(args, "description", old.description),
            enabled=old.enabled if op == "describe" else op != "disable",
        )
    except ValidationError:
        raise ConfigError("描述限 60 字的单行文字，不含方括号。") from None
    if op == "add":
        if key in images:
            raise ConfigError("表情 ID 已存在。")
        _check(args.image)
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        resize = args.max_side is not None
        dest = folder / (key + (".webp" if resize else args.image.suffix.lower()))
        data = _thumbnail(args.image, args.max_side) if resize else args.image.read_bytes()
        with dest.open("xb") as f:
            f.write(data)
        try:
            _save(folder, labels)
        except (ConfigError, OSError):
            dest.unlink()
            raise
    else:
        _save(folder, labels)
    print("已更新表情", key)
