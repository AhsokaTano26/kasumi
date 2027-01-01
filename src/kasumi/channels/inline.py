"""Display-only decoding of literal QQ inline text. Do not infer a reaction event."""

import re
from collections.abc import Iterable

# QQ's published type-1 IDs. The group/C2C event schema does not promise to
# provide these, so only interpret tokens actually present in the text.
# https://bot.q.qq.com/wiki/develop/api-v2/openapi/emoji/model.html
FACES = dict(
    pair.split("=", 1)
    for pair in """
4=得意 5=流泪 8=睡觉 9=大哭 10=尴尬 12=调皮 14=微笑 16=酷 21=可爱
23=傲慢 24=饿了 25=困 26=惊恐 27=流汗 28=憨笑 29=悠闲 30=奋斗 32=疑问
33=嘘 34=晕 38=敲打 39=再见 41=发抖 42=爱情 43=跳跳 49=拥抱 53=蛋糕
60=咖啡 63=玫瑰 66=爱心 74=太阳 75=月亮 76=赞 78=握手 79=胜利 85=飞吻
89=西瓜 96=冷汗 97=擦汗 98=抠鼻 99=鼓掌 100=糗大了 101=坏笑 102=左哼哼
103=右哼哼 104=打哈欠 106=委屈 109=左亲亲 111=可怜 116=示爱 118=抱拳
120=拳头 122=爱你 123=NO 124=OK 125=转圈 129=挥手 144=喝彩 147=棒棒糖
171=茶 173=泪奔 174=无奈 175=卖萌 176=小纠结 179=doge 180=惊喜 181=骚扰
182=笑哭 183=我最美 201=点赞 203=托脸 212=托腮 214=啵啵 219=蹭一蹭
222=抱抱 227=拍手 232=佛系 240=喷脸 243=甩头 246=加油抱抱 262=脑阔疼
264=捂脸 265=辣眼睛 266=哦哟 267=头秃 268=问号脸 269=暗中观察 270=emm
271=吃瓜 272=呵呵哒 273=我酸了 277=汪汪 278=汗 281=无眼笑 282=敬礼
284=面无表情 285=摸鱼 287=哦 289=睁眼 290=敲开心 293=摸锦鲤 294=期待
297=拜谢 298=元宝 299=牛啊 305=右亲亲 306=牛气冲天 307=喵喵 314=仔细分析
315=加油 318=崇拜 319=比心 320=庆祝 322=拒绝 324=吃糖 326=生气
""".split()
)

TOKEN = re.compile(r"<(?:@([A-Za-z0-9_-]{1,128})|emoji:([0-9]{1,10}))>")
_STICKER = re.compile(r'<faceType=6,faceId="\d{1,10}",ext="[A-Za-z0-9+/=_-]{0,4096}">')
_INVITATION = re.compile(
    r"(?:你们|大家|都)?(?:来)?(?:看(?:看|一下)?|瞧瞧|猜猜|接梗)(?:这(?:个|张)?(?:表情包?|图|梗)?)?[吧呀啊吗]?"
    r"|(?:你们|大家)(?:怎么看|觉得呢|好呀?|在吗)"
)


def joint_call(text: str, names: dict[str, str]) -> bool:
    """Only examine the outer caption after QQ has independently addressed Kasumi."""
    if len(text) > 2048:
        return False
    other = False

    def strip_token(match: re.Match[str]) -> str:
        nonlocal other
        ident = match[1]
        if ident in names:
            other |= bool(names[ident])
            return " "
        return " " if match[2] else match[0]

    caption = TOKEN.sub(strip_token, text).strip(" \t\r\n\u200b\ufeff，。！？、,!?~～")
    # Some deliveries contain only the visible handles. These are never IDs.
    if re.fullmatch(r"(?:@[A-Za-z0-9_.-]{1,40}\s*){2,32}", caption):
        return True
    return other and (not caption or bool(_INVITATION.fullmatch(caption)))


def mentions(items: Iterable[dict]) -> dict[str, str]:
    names = {}
    for member in items:
        ident = member.get("member_openid") or member.get("id")
        if member.get("scope") == "all" or ident == "all":
            continue
        if not isinstance(ident, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", ident):
            continue
        if member.get("is_you") is True:
            names[ident] = ""
            continue
        fallback = "机器人" if member.get("bot") is True else "群友"
        for key in ("member_nickname", "username"):
            raw = member.get(key)
            if isinstance(raw, str) and (name := " ".join(raw.split())[:40]):
                names[ident] = name
                break
        else:
            names[ident] = f"{fallback}…{ident[-6:]}"
    return names


def addressed_users(text: str, items: Iterable[dict]) -> tuple[str, ...]:
    """Intersect top-level QQ entities with their tokens. Display text has no authority."""
    users = {
        item.get("member_openid") or item.get("id")
        for item in items
        if not (item.get("bot") or item.get("is_you") or item.get("scope") == "all")
        and isinstance(item.get("member_openid") or item.get("id"), str)
    }
    if not users:
        return ()
    return tuple(
        dict.fromkeys(m[1] for m in TOKEN.finditer(text) if m[1] != "all" and m[1] in users)
    )


def render(text: str, names: dict[str, str], *, nested: bool = False) -> str:
    def replace(match: re.Match[str]) -> str:
        member, face = match.groups()
        if face:
            return f"[表情：{FACES.get(face, face)}]"
        if member == "all":
            return "@全体成员"
        name = names.get(member, "群友…" + member[-6:])
        if not name:
            return "@Kasumi" if nested else " "
        return "@" + name

    return TOKEN.sub(replace, _STICKER.sub("[表情包]", text))


def plain_text(text: str) -> str:
    # A quoted user string or model output must not trigger a QQ mention.
    text = re.sub(r"(?i)<\s*(?:qqbot-at-everyone\b[^>]*|@all)>", "@全体成员", text)
    return re.sub(r"(?i)<\s*(?:qqbot-at-user\b[^>]*|@!?[a-z0-9_-]+)>", "@群友", text)
