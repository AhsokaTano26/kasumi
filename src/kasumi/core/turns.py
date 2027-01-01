"""Foreground turn state, transient progress and limited follow-up previews."""

import asyncio
import re
import time
from collections import deque
from dataclasses import dataclass, field, replace

from kasumi.core.conversation import Message, Peer

# Only these names are accepted from a model backend. Stage history must never
# contain model deltas, reasoning, tool arguments, paths or tool results.
PUBLIC_STAGES = frozenset(
    {
        "生成回答",
        "准备绘图",
        "绘制图片",
        "修改图片",
        "等待模型服务恢复",
        "恢复模型输出",
        "撰写回答",
        "检索网页",
        "准备工具参数",
        "整理工具结果",
        "查询代码仓库",
        "查询本群成员",
        "查询本地历史",
        "提交画像材料",
        "读取指定网页",
        "查询哔哩哔哩",
        "转写视频音频",
        "转写语音",
    }
)


def public_stage(value: str) -> str:
    return value if value in PUBLIC_STAGES else "处理任务"


@dataclass
class Job:
    sid: str
    peer: Peer
    queue: deque[Message] = field(default_factory=deque)
    current: Message | None = None
    task: asyncio.Task | None = None
    silent: bool = False
    delivering: bool = False
    live: bool = False
    started: float = field(default_factory=time.monotonic)
    stage: str = "等待处理"
    model: str = ""
    used: int = 0
    report_to: str | None = None
    seen: int = 0
    group_seen: int = 0
    merge_until: float = 0
    progressed: bool = False
    phases: deque[tuple[int, str]] = field(default_factory=lambda: deque(maxlen=6))

    def begin(self) -> None:
        self.current = self.queue.popleft()
        self.delivering = self.progressed = self.live = False
        self.used = self.seen = self.group_seen = 0
        self.started = time.monotonic()
        self.phases.clear()
        self.enter("等待推理名额")

    def enter(self, stage: str) -> None:
        self.stage = stage
        if not self.phases or self.phases[-1][1] != stage:
            self.phases.append((self.elapsed, stage))

    def advance(self, stage: str) -> None:
        self.enter(public_stage(stage))
        if stage not in {"生成回答", "等待模型服务恢复"}:
            self.progressed = True

    def trace(self) -> str:
        return " → ".join(f"{seconds}秒 {label}" for seconds, label in self.phases)

    @property
    def drawing(self) -> bool:
        return self.stage in {"准备绘图", "绘制图片", "修改图片", "发送图片"}

    @property
    def elapsed(self) -> int:
        return int(time.monotonic() - self.started)

    def role(self, active: str) -> str:
        return "后台" if self.silent else ("主线" if self.sid == active else "分支")


def preview(message: Message, limit: int = 64) -> str:
    return compact(message.text, limit) or "附件或引用"


def compact(body: str, limit: int) -> str:
    text = re.sub(r"(?i)(?:https?://|data:)\S+", "[链接]", " ".join(body.split()))
    return text[:limit] + "…" if len(text) > limit else text


def snapshot(job: Job | None, action: str) -> str:
    if job is None:
        return ""
    current = job.current or (job.queue[0] if job.queue else None)
    if not current:
        return ""
    return (
        f"{action}时的主线快照 · {job.stage} · 已用 {job.elapsed} 秒 · 排队 {max(0, len(job.queue) - int(job.current is None))} 条"
        f"\n最近阶段「{job.trace() or job.stage}」"
        f"\n原问题摘要「{preview(current, 400)}」。尚无最终结果，不要猜测执行细节或重复处理原任务。"
    )


@dataclass
class Pending:
    message: Message
    started: float
    task: asyncio.Task
    subject: Message | None = None


def merge(first: Message, last: Message) -> Message:
    # Keep the real question's reply ID, quote and attachments in either order.
    if first.bare_mention:
        return replace(
            last,
            history_before=first.history_before or last.history_before,
            union_key=last.union_key or first.union_key,
        )
    if last.bare_mention:
        return replace(first, union_key=first.union_key or last.union_key)
    return replace(
        last,
        history_before=first.history_before or last.history_before,
        mentioned_users=tuple(dict.fromkeys(first.mentioned_users + last.mentioned_users)),
        joint_call=(first.joint_call or last.joint_call)
        and (first.joint_call or not first.text.strip())
        and (last.joint_call or not last.text.strip()),
        text="\n".join(filter(None, (first.text, last.text))),
        quote="\n".join(filter(None, (first.quote, last.quote))),
        ref=last.ref or first.ref,
        attachment_present=first.attachment_present or last.attachment_present,
        pdf=last.pdf or first.pdf,
        images=tuple(dict.fromkeys(first.images + last.images)),
        assets=tuple(dict.fromkeys(first.assets + last.assets))[:12],
        files=tuple(dict.fromkeys(first.files + last.files)),
        file_issue=first.file_issue or last.file_issue,
        names=tuple(dict.fromkeys(first.names + last.names)),
        handoff=last.handoff or first.handoff,
        sender=last.sender or first.sender,
        username=last.username or first.username,
        union_key=last.union_key or first.union_key,
        role=last.role or first.role,
        scene=last.scene or first.scene,
    )


def route_text(message: Message) -> str:
    """Keep URLs, credentials in media references and private notes out of routing."""
    parts = [preview(message, 700)]
    if message.has_media:
        parts.append("[附带媒体]")
    if message.quote:
        parts.append(f"[引用] {compact(message.quote, 180)}")
    return "\n".join(parts)


def status_page(body: str, command: str, arg: str) -> str:
    pages = []
    current = ""
    for line in body.splitlines():
        if current and len(current) + 1 + len(line) > 1100:
            pages.append(current)
            current = ""
        current = (current + "\n" + line) if current else line
    pages.append(current)
    page = int(arg or 1) if not arg or (arg.isdecimal() and len(arg) <= 4) else 0
    if not 1 <= page <= len(pages):
        return f"页码范围为 1 至 {len(pages)}。"
    suffix = f"\n第 {page}/{len(pages)} 页。/a {command} 页码" if len(pages) > 1 else ""
    return pages[page - 1] + suffix
