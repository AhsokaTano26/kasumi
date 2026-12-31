"""Parse a command before merging chat text or expanding quoted messages."""

import re
from typing import NamedTuple

from kasumi.core.conversation import Message

HELP = """Kasumi · 私聊直接发消息，群里请 @我。
除查询本人额度外，以下命令仅限主人使用。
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
/a sticker add [序号]  附图或引用图片收藏，所有聊天可用
/a sticker list [页码] · /a sticker status  查看收藏和标注预算
/a sticker relabel #编号  主模型重新标注单张表情，计入标注预算
/a qq  管理帮助（主人私聊）
/a members [关键词]  在已开启的群查询本群成员
/a request 内容  向主人登记请求（需开启）
/a history 关键词 · /a read 编号 问题  检索已开启的本地归档
/a history show · /a read quoted file=1 问题  查看引用消息或重读其附件
/a remember 内容 · /a memory [关键词] · /a forget 编号  私聊笔记
/a profile  查看本人在当前聊天的画像，群内结果公开可见
/a profile status [page=页码]  列出我提交的画像补充和进度，群里只列本群
/a profile status 编号  原群 @ 查进度，提交人私聊查详情，可加 page=页码
/a profile forget 编号  在原聊天移除自述或撤销补充，支持 YYYYMMDD-SHA 和旧数字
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
    "sticker",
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
    "stickers": "sticker",
    "表情": "sticker",
}


class Command(NamedTuple):
    name: str
    argument: str


QUOTA_QUERY = Command("quota", "")
DENIED = Command("denied", "")
DENIED_NOTICE = "当前账号不能使用这条命令。可以用 /a quota 查询自己的额度。"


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


_SUBJECT = r"(?:[\w·\-]{1,40}?|@[^@，。！？!?\n]{1,40}?)"
_REFERENCE = (
    r"(?:把|将)?(?:(?:引用|转发)的)?"
    r"(?:这(?:些|段|条|份|个|几条)?|上面|刚才|以下|那条|它们?)?的?"
    r"(?:引用|转发|消息|内容|聊天记录|材料|发言|原话|记录|话)?"
)
_MATERIAL = re.compile(
    r"(?:(?:kasumi|香橙|香澄)[，, ]*)?(?:(?:请|麻烦|拜托)?你?(?:帮我)?)"
    rf"{_REFERENCE}"
    r"(?:也?(?:记[录住]?|整理)(?:一下|下来|下)?[，, ]*)?"
    r"(?:(?:请|让|叫|告诉|交给|转给|通知)(?:后面|后台|负责)?(?:那个)?(?:整理|记忆)?的?小?模型[，, ]*)?"
    rf"(?:也|再)?(?:帮我)?{_REFERENCE}"
    r"(?:(?:加[进到入]|记[入进到]|写入|补[进到]|添加到|补充[进到]?|放到|更新到?|归入)"
    rf"(?P<who>{_SUBJECT})的?(?:个人)?画像"
    rf"|给(?P<person>{_SUBJECT})(?:补充|更新|完善|添加)(?:一下)?(?:个人)?画像)"
    r"(?:里|中)?(?:吧|哦|一下)?[。！!~～]*",
    re.I,
)


def material_subject(text: str) -> str:
    if (
        "画像" not in text
        or len(text) > 200
        or re.search(r"取消|撤回|撤销|不要|不用|别再|停止|拒绝|禁止|放弃|跳过", text)
    ):
        return ""
    match = _MATERIAL.fullmatch(re.sub(r"[ \t　]+", "", text.strip()))
    return (match["who"] or match["person"]) if match else ""


def material_target(message: Message) -> str:
    """Only an explicit instruction in the outer QQ message may start a handoff."""
    if not message.peer.group or not direct_text(message):
        return ""
    return material_subject(message.text)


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


_COLLECT = re.compile(
    r"(?:(?:kasumi|香橙|香澄)[，,]?)?(?:请|麻烦)?你?(?:帮我)?"
    r"(?:(?:把|将)?(?P<before>这[个张只]?|第[0-9]{1,2}张)?(?:图片?|表情包?)?"
    r"(?:收藏|收录)(?:一下|起来|下来)?(?:为|成|到|进)?(?:表情包?库?)?"
    r"|(?:收藏|收录)(?:一下)?(?P<after>这[个张只]?|第[0-9]{1,2}张)(?:图片?|表情包?)?"
    r"|(?:收藏|收录|保存|添加)(?:一下)?(?P<as_sticker>这[个张只]?|第[0-9]{1,2}张)?"
    r"(?:图片?)?(?:到|为|成|进)?表情包?库?"
    r"|(?:把|将)?(?P<add>这[个张只]?|第[0-9]{1,2}张)?(?:图片?|表情包?)?"
    r"(?:加入|加到|添加到|存入|存到|放进)表情包?库)"
    r"(?:吧|哦|啦)?[。！!~～]*",
    re.I,
)


def collect_request(message: Message) -> Command | None:
    """An explicit request in the original QQ envelope, never text from a quote."""
    if (
        not message.id.strip()
        or message.ambient
        or message.record_only
        or message.archive_number
        or message.handoff
        or len(message.text) > 64
    ):
        return None
    text = re.sub(r"[ \t　]+", "", message.text.strip())
    if "表情" not in text and not (
        message.images or message.ref or any(f.kind == "gif" for f in message.files)
    ):
        return None
    if match := _COLLECT.fullmatch(text):
        selected = next((g for g in match.groups() if g and g.startswith("第")), None)
        return Command("sticker", f"add {selected[1:-1]}" if selected else "add")
    return None


def parse_incoming(message: Message, *, owner: bool = False) -> Command | None:
    """Authorize slash commands before the natural-language workflows.

    A rejected command must never become a prompt, including the parser's
    catch-all 'ask'. Discard the arguments before capturing the archive.
    """
    if command := parse(message.text):
        return command if owner or command == QUOTA_QUERY else DENIED
    if command := collect_request(message):
        return command if owner else DENIED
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
