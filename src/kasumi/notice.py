"""A single passive QQ reply, addressed only to the worker that completed a restart."""

import asyncio
import logging
import os
import re
import stat
import tempfile
import time
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from kasumi.config import Settings
from kasumi.core.conversation import Channel, Message, Peer

log = logging.getLogger(__name__)
RESUME_ENV = "_KASUMI_RESTART_NOTICE"
type Result = Literal["ready", "recovered", "failed"]
TEXT = {
    "starting": "⭐ 让星光在琴弦上歇一会儿吧。香橙去重启一下，帮我记住这一拍哦♪",
    "ready": "⭐ 星光落回琴弦，香橙重新上线啦！我们从刚才那一拍接着唱吧♪",
    "recovered": "⚠ Kasumi 新版本启动失败，已恢复原版本。",
    "failed": "⚠ Kasumi 重启未完成，原版本仍在线。",
}


class Ticket(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    peer: Peer
    mid: str = Field(min_length=1, max_length=1024)
    index: str = Field(pattern=r"^[a-zA-Z0-9_+./=-]{0,512}$")
    seq: int = Field(ge=2, le=100)
    issued: int
    change: str = Field(default="", pattern=r"^(?:[a-f0-9]{10})?$")

    @classmethod
    def from_message(cls, message: Message, *, change: str = ""):
        return cls(
            peer=message.peer,
            mid=message.id,
            index=message.index,
            seq=message.seq + 1,
            issued=int(time.time()),
            change=change,
        )

    def allowed(self, settings: Settings) -> bool:
        return (
            self.peer.bot == settings.qq.app_id
            and self.peer.user in settings.access.owners
            and self.peer.allowed(settings.access)
            and (not self.change or settings.service.self_edit)
        )


class Notice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    ticket: Ticket
    result: Result


def path_for(settings: Settings, key: str) -> Path:
    if not re.fullmatch("[a-f0-9]{32}", key):
        raise ValueError("重启回执标识无效")
    return settings.database.parent / f".restart-{key}.json"


def publish(settings: Settings, key: str, ticket: Ticket, result: Result) -> Path | None:
    if not (ticket.peer.group or ticket.change) or not ticket.allowed(settings):
        return None
    path = path_for(settings, key)
    data = Notice(ticket=ticket, result=result).model_dump_json()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(data)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return path


def claim(settings: Settings, key: str) -> tuple[Message, str] | None:
    """Consume before sending. A timeout or reconnect must never replay a receipt."""
    try:
        path = path_for(settings, key)
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_mode & 0o077
            or info.st_size > 8192
        ):
            raise ValueError
        payload = path.read_bytes()
        path.unlink()
        item = Notice.model_validate_json(payload)
        ticket = item.ticket
        if (
            not (ticket.peer.group or ticket.change)
            or not ticket.allowed(settings)
            or not 0 <= int(time.time()) - ticket.issued <= 270
        ):
            raise ValueError
    except FileNotFoundError:
        return None
    except (ValueError, OSError):
        log.warning("重启回执无效、已过期或权限变更，跳过发送")
        return None
    text = TEXT[item.result]
    if ticket.change:
        result = {
            "ready": "检查通过，已上线啦！",
            "failed": f"没有完成升级，原版本仍在线。可发「查看改码 {ticket.change}」了解原因。",
            "recovered": "新版本启动失败，已重新启用原版本。",
        }[item.result]
        text = f"改码 #{ticket.change} · {result}"
    return Message(
        ticket.peer,
        ticket.mid,
        "",
        seq=ticket.seq,
        index=ticket.index,
        markdown=settings.qq.markdown,
    ), text


async def deliver(channel: Channel, message: Message, text: str):
    try:
        async with asyncio.timeout(15):
            receipts = await channel.send(message, [text])
        if receipts and receipts[0].id:
            log.info("重启结果已回复原会话")
            return
    except Exception as exc:
        log.warning("原会话重启回执未确认（%s）", type(exc).__name__)
        return
    log.warning("原会话重启回执未确认")
