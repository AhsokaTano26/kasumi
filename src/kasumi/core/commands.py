"""Parse a command before merging chat text or expanding quoted messages."""

import re
from typing import NamedTuple

from kasumi.core.conversation import Message

HELP = """Kasumi · 私聊直接发消息，群里请 @我。
/a new [问题]  开新会话
/a ls · /a 序号或ID · /a #固定编号  列出、切换会话
/a last  重新显示上次回答
/a status [页码]  查看阶段、耗时和排队数
/a jobs [页码]  查看运行中和最近结束的任务
/a bg 任务一 || 任务二  主人私聊后台运行
/a after 10m 任务  延时后台运行
/a job 任务组ID [页码|cancel|retry]
/a stop [问题]  停止当前聊天的任务
/a stop current  只停本轮，保留队列和旁支
/a fork 问题  并行回答，不切换主会话
/a takeover 问题  切到新分支，旧任务静默完成
/a queue 问题  排在当前任务后
/a model · /a model remote · /a model switch 模型名
/a id  查看当前 OpenID
/a image 目录别名/文件名  发送已授权的本地图片
/a qq  管理帮助（主人私聊）
/a members [关键词]  在已开启的群查询本群成员
/a request 内容  向主人登记请求（需开启）
/a history 关键词 · /a read 编号 问题  检索已开启的本地归档
/a history show · /a read quoted file=1 问题  查看引用消息或重读其附件
/a remember 内容 · /a memory [关键词] · /a forget 编号  私聊笔记
/a profile  查看本人在当前聊天的画像，群内结果公开可见
/a bubbles [smart|short|plain|reset]  设置气泡
/a clear  查看清除历史的方法
也可以用 /k 代替 /a。"""

_COMMANDS = {
    "help",
    "qq",
    "members",
    "request",
    "history",
    "read",
    "id",
    "image",
    "ls",
    "last",
    "status",
    "new",
    "stop",
    "jobs",
    "job",
    "after",
    "fork",
    "takeover",
    "queue",
    "model",
    "memory",
    "profile",
    "remember",
    "forget",
    "bubbles",
    "clear",
}
_ALIASES = {"bg": "jobs", "cancel": "stop", "side": "fork", "帮助": "help"}


class Command(NamedTuple):
    name: str
    argument: str


def parse(text: str) -> Command | None:
    parts = text.strip().split(maxsplit=1)
    if not parts or parts[0] not in {"/a", "/k"}:
        return None
    if len(parts) == 1:
        return Command("help", "")
    body = parts[1]
    if re.fullmatch(r"(?:#[0-9]{1,9}|[0-9]{1,7}|[a-fA-F0-9]{8,16})", body):
        return Command("switch", body)
    key, *rest = body.split(maxsplit=1)
    if key.lower() == "bg" and rest:
        return Command("bg", rest[0])
    key = _ALIASES.get(key.lower(), key.lower())
    if key in _COMMANDS:
        return Command(key, rest[0] if rest else "")
    return Command("ask", body)


# Match an entire, direct request. Explanations, negations, other targets and
# questions about capability must remain ordinary chat.
_RESTART = re.compile(
    r"(?:(?:kasumi|香橙|户山香橙)[，,]?)?"
    r"(?:(?:请|麻烦|拜托)?你?(?:帮我)?(?:现在)?(?:把?自己)?"
    r"(?:重启|重新启动)(?:一下|下)?(?:你自己|自己|机器人|kasumi|香橙)?"
    r"(?:(?:吧|呀|啦|哦)?(?:[，,]?谢谢)?[!！。.~～]*|[，,]?(?:可以吗|好吗)[?？]*)"
    r"|你?(?:可以|能不能|能|可不可以)(?:帮我)?(?:自己)?"
    r"(?:重启|重新启动)(?:一下|下)(?:吗|么)?[?？]*)",
    re.IGNORECASE,
)


def parse_incoming(message: Message) -> Command | None:
    if command := parse(message.text):
        return command
    if (
        not message.ambient
        and not message.record_only
        and not message.attachment_present
        and (
            message.body_kind == "reply"
            or (
                message.body_kind == "text"
                and not (message.has_media or message.quote or message.ref or message.embedded)
            )
        )
        and not message.archive_number
        and len(message.text) <= 64
        and _RESTART.fullmatch(re.sub(r"[ \t　]", "", message.text.strip()))
    ):
        return Command("restart", "")
    return None
