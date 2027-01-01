"""Keep QQ file links transient. Index only filenames and opaque lookup digests."""

import hashlib
import re
from dataclasses import replace

from kasumi.core.conversation import Attachment, Message
from kasumi.core.groups import plain
from kasumi.management.history_query import positive


def digest(value: str) -> bytes | None:
    if not re.fullmatch(r"[a-zA-Z0-9_+./=:-]{1,512}", value):
        return None
    return hashlib.sha256(value.encode()).digest()


def message_digest(value: str) -> bytes | None:
    """QQ's envelope id is opaque. Only indices are constrained to the reply alphabet."""
    if (
        not isinstance(value, str)
        or not 0 < len(value) <= 512
        or not value.strip()
        or not value.isprintable()
    ):
        return None
    return hashlib.sha256(value.encode()).digest()


def inventory(msg: Message) -> tuple[Attachment, ...]:
    if msg.assets:
        return msg.assets
    assets = [Attachment("image", url) for url in msg.images]
    if msg.pdf:
        assets.append(Attachment("pdf", msg.pdf))
    assets.extend(msg.files)
    return tuple(
        replace(asset, name=msg.names[i]) if not asset.name and i < len(msg.names) else asset
        for i, asset in enumerate(assets)
    )


def descriptions(assets: tuple[Attachment, ...]) -> str:
    parts = []
    for i, asset in enumerate(assets, 1):
        label = plain(asset.name, 80) or asset.kind.upper()
        size = f" ({asset.size} B)" if asset.size else ""
        parts.append(f"{i}. {label}{size}")
    return "、".join(parts)


def read_asset(msg: Message, source: Message, prompt: str) -> Message:
    images, files, pdf, names = source.images, source.files, source.pdf, source.names
    if prompt.startswith("file="):
        option, _, prompt = prompt.partition(" ")
        index = positive(option[5:]) - 1
        assets = inventory(source)
        if index >= len(assets):
            raise ValueError("附件序号不存在。")
        asset = assets[index]
        images = (asset.url,) if asset.kind == "image" else ()
        pdf = asset.url if asset.kind == "pdf" else None
        files = () if images or pdf else (asset,)
        names = (asset.name,)
    if not (images or files or pdf):
        raise ValueError("请用 file=序号 指定要读取的转发附件。")
    if len(files) + bool(pdf) > 3:
        raise ValueError("每轮最多重读 3 个文件，请用 file=序号 指定附件。")
    return replace(
        msg,
        text=prompt.strip() or "请概括这份附件。",
        images=images,
        files=files,
        pdf=pdf,
        quote="",
        names=names,
        assets=(),
        embedded=(),
    )
