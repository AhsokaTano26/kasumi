"""Extract only documented message fields. Auxiliary text is never command input."""

import re
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from kasumi.core.attachments import DOCUMENTS
from kasumi.core.conversation import Attachment, Message, Peer


def _string(value: object, limit: int = 200) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def _timestamp(value: object) -> int | None:
    if not isinstance(value, str) or len(value) > 48:
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return int(stamp.timestamp()) if stamp.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def _items(value: object, limit: int = 32):
    if isinstance(value, list):
        for item in value[:limit]:
            if isinstance(item, dict):
                yield item


def _label(author: object) -> str:
    if not isinstance(author, dict):
        return ""
    return _string(author.get("member_nickname"), 40) or _string(author.get("username"), 40)


def indices(data: dict) -> dict[str, str]:
    scene = data.get("message_scene")
    ext = scene.get("ext") if isinstance(scene, dict) else None
    result = {}
    if isinstance(ext, list):
        for raw in ext[:16]:
            if not isinstance(raw, str):
                continue
            name, _, value = raw.partition("=")
            if name in {"msg_idx", "ref_msg_idx"} and re.fullmatch(
                r"[a-zA-Z0-9_+./=-]{1,512}", value
            ):
                result[name] = value
    return result


def _card(obj: dict) -> str:
    ark = obj.get("ark_data")
    if not isinstance(ark, dict):
        return ""
    values = [_string(ark.get(key)) for key in ("ark_name", "prompt")]
    fields = ark.get("fields")
    if isinstance(fields, dict):
        values.extend(_string(fields.get(key)) for key in ("title", "desc", "source", "jump_url"))
    info = " · ".join(dict.fromkeys(filter(None, values)))
    return f"[分享卡片] {info}" if info else ""


def _extract(data: dict) -> tuple[tuple[str, ...], str, str | None, tuple[Attachment, ...]]:
    images, notes = [], []
    files = []
    pdf = None
    todo = [(data, 0)]
    for _ in range(32):
        if not todo:
            break
        obj, depth = todo.pop()
        body = []
        if depth:
            body.append(_string(obj.get("content"), 2000))
        body.append(_card(obj))
        for item in _items(obj.get("attachments"), 6):
            url = item.get("url")
            mime = _string(item.get("content_type")).lower()
            if mime == "voice":
                if asr := _string(item.get("asr_refer_text"), 800):
                    body.append("[语音转写] " + asr)
                elif (
                    not depth
                    and (wav := item.get("voice_wav_url"))
                    and isinstance(wav, str)
                    and len(wav) <= 8192
                    and not any(f.kind == "wav" for f in files)
                ):
                    files.append(Attachment("wav", wav))
                continue
            if not isinstance(url, str) or not 0 < len(url) <= 8192:
                continue
            ext = _string(item.get("filename")).lower().rpartition(".")[2]
            if mime == "image/gif" or (mime in {"image", "file"} and ext == "gif"):
                files.append(Attachment("gif", url))
            elif mime == "video/mp4" or (mime in {"video", "file"} and ext == "mp4"):
                files.append(Attachment("mp4", url))
            elif mime.startswith("image/") or mime == "image":
                images.append(url)
            elif (
                not depth
                and not pdf
                and (
                    mime == "application/pdf"
                    or (mime == "file" and _string(item.get("filename")).lower().endswith(".pdf"))
                )
            ):
                pdf = url
            elif not depth and ext in DOCUMENTS - {"pdf"} and mime not in {"voice", "video"}:
                files.append(Attachment(ext, url))
        if text := " ".join(filter(None, body)):
            label = _label(obj.get("author")) or "来源未标注"
            notes.append(f"[第 {depth} 层引用或转发 · {label}] {text}" if depth else text)
        if depth < 5:
            todo.extend(
                (node, depth + 1) for node in reversed(list(_items(obj.get("msg_elements"))))
            )
    return (
        tuple(dict.fromkeys(images))[:6],
        "\n".join(notes)[:3000],
        pdf,
        tuple(dict.fromkeys(files))[:3],
    )


def decode(
    app_id: str, frame: dict[str, Any], *, full_groups: Sequence[str] = ()
) -> Message | None:
    kind = frame.get("t")
    if frame.get("op") != 0 or kind not in (
        "C2C_MESSAGE_CREATE",
        "GROUP_AT_MESSAGE_CREATE",
        "GROUP_MESSAGE_CREATE",
    ):
        return None
    data = frame.get("d")
    if (
        not isinstance(data, dict)
        or not isinstance(author := data.get("author"), dict)
        or author.get("bot")
    ):
        return None
    group = kind != "C2C_MESSAGE_CREATE"
    gid = data.get("group_openid") if group else None
    if group and (not isinstance(gid, str) or not gid):
        return None
    full = kind == "GROUP_MESSAGE_CREATE"
    if full and gid not in full_groups:
        return None
    user = author.get("member_openid" if group else "user_openid") or author.get("id")
    msg_id, content = data.get("id"), data.get("content", "")
    if (
        not isinstance(user, str)
        or not isinstance(msg_id, str)
        or not msg_id.strip()
        or not isinstance(content, str)
    ):
        return None
    try:
        peer = Peer(app_id, user, gid)
    except ValueError:
        return None
    addressed = not full
    self_mention = False
    for member in _items(data.get("mentions")):
        ident = _string(member.get("member_openid") or member.get("id"), 128)
        if member.get("is_you") is True:
            addressed = True
            self_mention = True
            if ident:
                content = content.replace(f"<@{ident}>", " ")
        elif ident and (name := _label(member)):
            content = content.replace(f"<@{ident}>", f"@{name}")
    imgs, quote, pdf, files = _extract(data)
    refs = indices(data)
    text = content.strip()
    if not (text or imgs or quote or pdf or files or refs.get("ref_msg_idx")):
        # GROUP_AT strips the leading bot mention and normally excludes it from
        # mentions. A valid empty text event is different from unreadable media.
        bare = self_mention or (not full and data.get("message_type") == 0 and "content" in data)
        if (
            not (group and addressed and bare)
            or data.get("attachments")
            or data.get("msg_elements")
        ):
            return None
        text = "[仅 @ 了你]"
    scene = data.get("message_scene")
    source = scene.get("source") if isinstance(scene, dict) else None
    return Message(
        peer,
        msg_id,
        text,
        imgs,
        quote,
        pdf,
        sender=_label(author),
        attachment_present=bool(data.get("attachments")),
        sent_at=_timestamp(data.get("timestamp")),
        username=_string(author.get("username"), 40),
        scene=source
        if isinstance(source, str) and re.fullmatch(r"[a-zA-Z_]{1,32}", source)
        else "",
        role=_string(author.get("member_role"), 16),
        index=refs.get("msg_idx", ""),
        ref=refs.get("ref_msg_idx", ""),
        ambient=not addressed,
        files=files,
        names=tuple(
            name
            for item in _items(data.get("attachments"), 6)
            if (name := _string(item.get("filename"), 100))
        ),
    )
