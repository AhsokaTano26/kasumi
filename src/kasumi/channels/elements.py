"""Extract only documented message fields. Auxiliary text is never command input."""

import hashlib
import logging
import re
from collections.abc import Sequence
from datetime import datetime
from itertools import count
from typing import Any
from urllib.parse import urlsplit

from kasumi.channels.inline import addressed_users, joint_call, mentions, render
from kasumi.core.attachments import DOCUMENTS, attachment_labels
from kasumi.core.conversation import Attachment, Embedded, Message, Peer

log = logging.getLogger(__name__)
_arrivals = count(1)

INDEX = re.compile(r"[a-zA-Z0-9_+./=-]{1,512}")
CARDS = {
    "tuwen": "图文 H5",
    "feed": "图文卡片",
    "miniapp": "小程序",
    "map": "位置卡片",
    "contact_card": "好友名片",
    "video_share": "视频分享",
    "music_together": "一起听歌",
    "picture": "图片",
}
KINDS = {3: "卡片", 101: "并行消息", 102: "聊天记录", 103: "引用"}
MAX_NODES = 4096
MAX_DEPTH = 16


def _string(value: object, limit: int = 200) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def _union_key(app_id: str, value: object) -> bytes | None:
    """Only the sending author's QQ association may link different local OpenIDs."""
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value):
        return None
    if value.casefold() in {"null", "undefined", "none"} or not value.strip("0"):
        return None
    return hashlib.sha256(f"{app_id}\0{value}".encode()).digest()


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
            if name in {"msg_idx", "ref_msg_idx"} and INDEX.fullmatch(value):
                result[name] = value
    return result


def _card(obj: dict) -> str:
    ark = obj.get("ark_data")
    if not isinstance(ark, dict):
        return ""
    name = _string(ark.get("ark_name"), 40) or CARDS.get(_string(ark.get("ark_type")), "")
    values = [name, _string(ark.get("prompt"))]
    fields = ark.get("fields")
    if isinstance(fields, dict):
        values.extend(
            _string(fields.get(key))
            for key in ("title", "desc", "nickname", "address", "source", "tag")
        )
        tags = fields.get("tags")
        if isinstance(tags, list):
            values.extend(_string(tag, 40) for tag in tags[:5])
        else:
            values.append(_string(tags, 80))
        try:
            link = urlsplit(_string(fields.get("jump_url"), 1024))
            if (
                link.scheme in {"http", "https"}
                and link.hostname
                and not link.username
                and not link.password
            ):
                values.append(link._replace(query="", fragment="").geturl()[:240])
        except ValueError:
            pass
    info = " · ".join(dict.fromkeys(filter(None, values)))[:900]
    return f"[分享卡片] {info}" if info else ""


def _filename(item: dict) -> str:
    name = item.get("filename")
    if not isinstance(name, str):
        return ""
    name = name.strip()
    return name if len(name) <= 255 else name[:238] + "…" + name[-16:]


def _asset(item: dict, mime: str) -> Attachment | None:
    name = _filename(item)
    stem, _, suffix = name.rpartition(".")
    ext = suffix.lower() if stem else ""
    source = item.get("voice_wav_url" if mime == "voice" else "url")
    if not isinstance(source, str) or not 0 < len(source) <= 8192:
        return None
    if mime == "voice":
        kind = "wav"
    elif mime == "image/gif" or (mime in {"image", "file"} and ext == "gif"):
        kind = "gif"
    elif mime == "video/mp4" or (mime in {"video", "file"} and ext == "mp4"):
        kind = "mp4"
    elif mime.startswith("image/") or mime == "image":
        kind = "image"
    elif mime == "application/pdf" or (
        mime in {"file", "application/octet-stream", ""} and ext == "pdf"
    ):
        kind = "pdf"
    elif ext in DOCUMENTS - {"pdf"} and mime != "video":
        kind = ext
    elif mime == "file" and ext in {"png", "jpg", "jpeg", "webp"}:
        kind = "image"
    else:
        return None
    size = item.get("size")
    if isinstance(size, str) and size.isascii() and size.isdecimal() and len(size) <= 18:
        size = int(size)
    return Attachment(kind, source, name, size if type(size) is int and size > 0 else 0)


def _extract(
    data: dict, auxiliary: bool, names: dict[str, str], log_id: str, group_files: bool
) -> tuple[
    tuple[str, ...],
    str,
    str | None,
    tuple[Attachment, ...],
    tuple[Embedded, ...],
    tuple[Attachment, ...],
    str,
]:
    assets = []
    images, notes = [], []
    files = []
    pdf = None
    issue = ""
    todo = [(data, 0)]
    embedded = []
    seen = set()
    truncated = False
    raw_chars = 0
    for number in range(MAX_NODES):
        if not todo:
            break
        obj, depth = todo.pop()
        index = obj.get("msg_idx")
        if not depth or not isinstance(index, str) or not INDEX.fullmatch(index):
            index = ""
        if index and index in seen:
            continue
        if index:
            seen.add(index)
        typ = obj.get("message_type")
        kind = KINDS.get(typ, "") if type(typ) is int else ""
        body = []
        forwarded: list[str] = []
        documents: list[tuple[str, str]] = []
        if depth or auxiliary:
            local = names | mentions(_items(obj.get("mentions"))) if depth else names
            # The WebSocket bounds the event. Keep complete nodes, including
            # attachment rows near the end, until the model checks its token limit.
            raw = obj.get("content")
            raw = raw.strip() if isinstance(raw, str) else ""
            raw_chars += len(raw)
            if depth or typ in (101, 102, "101", "102"):
                raw = attachment_labels(
                    raw, images=forwarded, documents=documents if group_files else None
                )
                if (
                    group_files
                    and raw in {"[文件]", "[群文件]"}
                    and not (documents or obj.get("attachments"))
                ):
                    issue = "引用中只有文件标记，请重新发送原文件并 @ 我。"
            body.append(render(raw, local, nested=True))
        body.append(_card(obj))
        for item in _items(obj.get("attachments"), 6):
            mime = _string(item.get("content_type")).partition(";")[0].strip().lower()
            if depth:
                media = mime.partition("/")[0]
                label = {"voice": "语音", "image": "图片", "video": "视频"}.get(media, "文件")
                body.append(f"[{label}]")
            if mime == "voice" and (asr := _string(item.get("asr_refer_text"), 800)):
                body.append("[语音转写] " + asr)
                continue
            asset = _asset(item, mime)
            if (
                group_files
                and not asset
                and mime in {"file", "application/pdf", "application/octet-stream"}
            ):
                issue = (
                    "这种群文件暂不支持，请转成 PDF、Office 文档或 TXT 再发。"
                    if item.get("url")
                    else "QQ 没有提供群文件下载地址，请重新发送文件并 @ 我。"
                )
            if not asset or asset in assets or len(assets) >= 12:
                continue
            assets.append(asset)
            if asset.kind == "image":
                images.append(asset.url)
            elif asset.kind in {"gif", "mp4"}:
                files.append(asset)
            elif not depth:
                if asset.kind == "pdf":
                    pdf = pdf or asset.url
                elif asset.kind != "wav" or not any(f.kind == "wav" for f in files):
                    files.append(asset)
        for url in forwarded:
            if url not in images and len(assets) < 12:
                images.append(url)
                assets.append(Attachment("image", url))
        for name, url in documents:
            asset = _asset({"filename": name, "url": url}, "file")
            if not asset or asset.kind not in DOCUMENTS:
                issue = "这种群文件暂不支持，请转成 PDF、Office 文档或 TXT 再发。"
            if asset and asset.kind in DOCUMENTS and asset not in assets and len(assets) < 12:
                assets.append(asset)
        text = " ".join(filter(None, body))
        if depth:
            label = _label(obj.get("author"))
            if index and (not label or not text):
                embedded.append(Embedded(index, number, not text))
            label = " ".join(label.split()) or "来源未标注"
            if text or kind or index:
                notes.append(
                    f"[第 {depth} 层 · 节点 {number} · {kind or '消息'} · {label}] {text or '[未附正文]'}"
                )
        elif text or auxiliary:
            notes.append(f"[{kind or '分享'}] {text}" if auxiliary else text)
        children = obj.get("msg_elements")
        if isinstance(children, list) and depth < MAX_DEPTH:
            remaining = MAX_NODES - number - 1
            if len(children) > remaining:
                truncated = True
            todo.extend((node, depth + 1) for node in reversed(list(_items(children, remaining))))
        elif children:
            truncated = True
    summary = "\n".join(notes)
    if truncated or todo:
        truncated = True
        summary += "\n[部分内容已截断，引用层级或节点数超过上限]"
    if summary:
        log.log(
            logging.WARNING if truncated else logging.INFO,
            "引用解析 %s 节点=%d 原文=%d 整理后=%d 截断=%s",
            log_id,
            len(notes),
            raw_chars,
            len(summary),
            truncated,
        )
    return (
        tuple(dict.fromkeys(images))[:6],
        summary,
        pdf,
        tuple(dict.fromkeys(files))[:3],
        tuple(embedded),
        tuple(assets),
        issue,
    )


def decode(
    app_id: str,
    frame: dict[str, Any],
    *,
    full_groups: Sequence[str] = (),
    record_all: bool = False,
    group_file_groups: Sequence[str] = (),
) -> Message | None:
    kind = frame.get("t")
    if frame.get("op") != 0 or kind not in (
        "C2C_MESSAGE_CREATE",
        "GROUP_AT_MESSAGE_CREATE",
        "GROUP_MESSAGE_CREATE",
    ):
        return None
    # Correlate concurrent deliveries without logging any identifier from QQ.
    log_id = f"#{next(_arrivals)}"

    def filtered(reason: str) -> None:
        log.info("收到消息 %s %s · 已过滤 %s", log_id, kind, reason)

    data = frame.get("d")
    if not isinstance(data, dict) or not isinstance(author := data.get("author"), dict):
        return filtered("缺少消息或发送者")
    if author.get("bot"):
        return filtered("机器人发言")
    group = kind != "C2C_MESSAGE_CREATE"
    gid = data.get("group_openid") if group else None
    if group and (not isinstance(gid, str) or not gid):
        return filtered("缺少群标识")
    # Full delivery includes direct mentions. Only ambient messages require opt-in.
    names = mentions(_items(data.get("mentions"))) if group else {}
    addressed = kind != "GROUP_MESSAGE_CREATE" or "" in names.values()
    archive_only = not addressed and gid not in full_groups
    if archive_only and not record_all:
        return filtered("未直接 @ 且群未列入 full_groups")
    user = author.get("member_openid" if group else "user_openid") or author.get("id")
    msg_id, content = data.get("id"), data.get("content", "")
    if group and content is None:
        content = ""
    if (
        not isinstance(user, str)
        or not isinstance(msg_id, str)
        or not msg_id.strip()
        or not isinstance(content, str)
    ):
        return filtered("消息字段无效")
    try:
        peer = Peer(app_id, user, gid)
    except ValueError:
        return filtered("发送者或群标识无效")
    typ = data.get("message_type")
    auxiliary = typ in (3, 101, 102, "3", "101", "102") or isinstance(data.get("ark_data"), dict)
    imgs, quote, pdf, files, embedded, assets, issue = _extract(
        data, auxiliary, names, log_id, bool(gid and gid in group_file_groups)
    )
    refs = indices(data)
    if typ in (103, "103") and "ref_msg_idx" not in refs:
        parent = next(_items(data.get("msg_elements")), {}).get("msg_idx")
        if isinstance(parent, str) and INDEX.fullmatch(parent) and parent != refs.get("msg_idx"):
            refs["ref_msg_idx"] = parent
    text = "" if auxiliary else render(content, names).strip()
    if group and gid in group_file_groups:
        text = attachment_labels(text)
    # A QQ reply has its own top-level author and content. Never parse a nested
    # message, a forward or an unknown structured payload as a control request.
    body_kind = "other"
    if not auxiliary and typ in (None, 0, "0", 103, "103"):
        if refs.get("ref_msg_idx") or (typ in (103, "103") and quote):
            body_kind = "reply"
        elif typ in (None, 0, "0") and not data.get("msg_elements"):
            body_kind = "text"
    if re.fullmatch(r"[\s\u200b\ufeff]+", text):
        text = ""
    bare = not (text or imgs or quote or pdf or files or refs.get("ref_msg_idx") or issue)
    unsupported = False
    if bare:
        # GROUP_AT itself is the address. QQ strips the leading mention, so
        # neither an echo in mentions nor a redundant text field is required.
        if (
            not (group and addressed)
            or (typ is not None and str(typ) != "0")
            or data.get("attachments")
            or data.get("msg_elements")
            or data.get("ark_data")
        ):
            if not record_all or not (
                data.get("attachments")
                or data.get("msg_elements")
                or data.get("ark_data")
                or (typ is not None and str(typ) != "0")
            ):
                return filtered("空消息或不支持的内容")
            unsupported = True
            text = "[未解析的消息]"
        else:
            text = "[仅 @ 了你]"
    label = "私聊"
    if group:
        label = (
            "群聊 纯 @"
            if bare and not unsupported
            else ("群聊 直接 @" if addressed else "群聊 普通发言")
        )
    log.info("收到消息 %s %s %s", log_id, kind, label)
    log.debug(
        "消息结构 %s 图片=%d 文件=%d 引用=%s",
        log_id,
        len(imgs),
        len(files),
        bool(quote or refs.get("ref_msg_idx")),
    )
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
        mentions_present=bool(data.get("mentions")),
        joint_call=group and addressed and not auxiliary and joint_call(content, names),
        mentioned_users=addressed_users(content, _items(data.get("mentions")))
        if group and addressed and body_kind != "other"
        else (),
        attachment_present=bool(data.get("attachments")),
        body_kind=body_kind,
        sent_at=_timestamp(data.get("timestamp")),
        embedded=embedded,
        assets=assets,
        username=_string(author.get("username"), 40),
        # Account quotas can span QQ's different OpenIDs even with the archive off.
        union_key=_union_key(app_id, author.get("union_openid")),
        scene=source
        if isinstance(source, str) and re.fullmatch(r"[a-zA-Z_]{1,32}", source)
        else "",
        role=_string(author.get("member_role"), 16),
        index=refs.get("msg_idx", ""),
        ref=refs.get("ref_msg_idx", ""),
        ambient=not addressed,
        bare_mention=bare and not unsupported,
        record_only="unsupported" if unsupported else "ambient" if archive_only else "",
        log_id=log_id,
        files=files,
        file_issue=issue,
        names=tuple(
            name for item in _items(data.get("attachments"), 6) if (name := _filename(item))
        ),
    )
