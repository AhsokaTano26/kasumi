"""Parse a command before merging chat text or expanding quoted messages."""

import re
from typing import NamedTuple

from kasumi.core.conversation import Message

HELP = """Kasumi · 私聊直接发消息，群里请 @我。
/a new [问题]  开新会话
/a ls · /a 序号或ID · /a #固定编号  列出、切换会话
/a last  重新显示上次回答
/a status [页码]  查看阶段、耗时和排队数
/a quota  查个人余量和恢复时间，全量接收的指定群可免 @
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
    "code",
    "diagnose",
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
    "quota",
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
_ALIASES = {
    "bg": "jobs",
    "cancel": "stop",
    "side": "fork",
    "帮助": "help",
    "limit": "quota",
    "额度": "quota",
}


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


_EDIT = re.compile(
    r"(?:(?:kasumi|香橙|香澄|户山香橙|户山香澄)[，, ]*)?"
    r"(?:(?:请|麻烦|拜托)?你?(?:帮我)?(?:修改|改)(?:一下)?"
    r"(?:(?:你自己|你|自己|kasumi)的)?(?:源代码|源码|代码)|提交改码需求)"
    r"[ \t，,:：]+([^\r\n]+)",
    re.IGNORECASE,
)
_REVIEW = re.compile(
    r"(批准|同意|拒绝|驳回|查看)(?:改码|改代码|代码修改)(?:需求|申请)?[ \t]*#?([a-f0-9]{10})[。！!]*",
    re.IGNORECASE,
)


def direct_text(message: Message) -> bool:
    """Only the outer QQ sender's typed text, before quote expansion or routing."""
    return bool(
        message.id.strip()
        and not (
            message.ambient
            or message.bare_mention
            or message.record_only
            or message.attachment_present
            or message.archive_number
            or message.handoff
        )
        and (
            message.body_kind == "reply"
            or (
                message.body_kind == "text"
                and not (message.has_media or message.quote or message.ref or message.embedded)
            )
        )
    )


_DIAGNOSIS = re.compile(
    r"(?:(?:kasumi|香橙|香澄)[，, ]*)?(?:(?:请|麻烦)?你?(?:能不能|可以|能)?(?:帮我)?(?:自己)?"
    r"(?:查查|查|检查|查看|看下|看看|看|分析|诊断|排查|自查|核对|读一下|读取)"
    r"(?:一下|下)?[^。？?!！\n]{0,24}(?:运行日志|日志|源码|源代码|缓存命中|命中率|缓存读取)"
    r"|自检(?:缓存|日志|运行状态)|(?:排查|自查|诊断)[：:]"
    r"|(?:为什么|为啥|怎么)(?:你(?:自己)?的?)?(?:现在|最近|当前)?的?缓存(?:读取)?命中率"
    r"|(?:你(?:自己)?的?)?(?:现在|最近|当前)?(?:的)?缓存命中率(?:怎么|为什么|为啥|是多少|多少|如何|咋))",
    re.I,
)


def diagnosis(message: Message) -> Command | None:
    """Called only for an authorized account, before any quoting, replay or merging."""
    if not direct_text(message):
        return None
    text = message.text.strip()
    if len(text) <= 800 and text.isprintable() and _DIAGNOSIS.match(text):
        return Command("diagnose", text)
    return None


def parse_incoming(message: Message) -> Command | None:
    if command := parse(message.text):
        return command
    if not direct_text(message) or len(message.text) > 800:
        return None
    text = message.text.strip()
    if len(text) <= 64 and _RESTART.fullmatch(re.sub(r"[ \t　]", "", text)):
        return Command("restart", "")
    if match := _REVIEW.fullmatch(text):
        action = {
            "批准": "approve",
            "同意": "approve",
            "拒绝": "reject",
            "驳回": "reject",
            "查看": "show",
        }
        return Command("code", action[match[1]] + " " + match[2].lower())
    if text in {"改码列表", "查看改码列表", "待审批改码"}:
        return Command("code", "list")
    if match := _EDIT.fullmatch(text):
        task = match[1].strip()
        if (
            task
            and not task.endswith(("?", "？"))
            and not task.startswith(
                ("不要", "别", "先不", "不需要", "怎么", "是否", "是什么意思", "可以吗", "有什么")
            )
        ):
            return Command("code", "request " + task)
    return None
