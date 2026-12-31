"""Local candidate ranking for short replies. No chat text is retained here."""

import re
import unicodedata
from dataclasses import dataclass

# Bridges for common conversational reactions, including older, caption-only
# collections. The owner's model supplies the more specific phrases per image.
_REACTIONS = (
    r"紧张|惊慌|害怕|担心|忐忑|慌了|发抖|瑟瑟|心跳加速|手心.{0,4}汗|压力山大|慌得|怕了",
    r"高兴|开心|兴奋|太好[啦了]|好耶|好消息|喜悦|快乐|开[心怀]到|狂喜",
    r"庆祝|恭喜|通过[啦了]|录取|上岸|拿下|夺冠|成功[了啦]|撒花|考上|圆梦|干杯|赢了|祝贺",
    r"笑死|好笑|大笑|笑喷|笑疯|笑出|绷不住|哈哈|乐死|乐了|笑不活|玩梗|搞笑|幽默",
    r"疑惑|不懂|没懂|看不懂|懵|问号|困惑|啥意思|怎么回事|什么情况|[说讲]啥|啊[?？]|[?？]{2,}",
    r"震惊|惊讶|惊呆|瞳孔|意外|天[哪啊]|竟然|居然|离谱|没想到|真的假的",
    r"无语|沉默|翻白眼|无奈|说不出|扶额|省略号|服了|麻了",
    r"尴尬|捂脸|脸红|社死|不好意思|丢脸|害羞|害臊|脚趾|羞涩",
    r"抱抱|安慰|别哭|别怕|没关系|没事的|摸头|陪你|辛苦|拍拍|搞砸|心疼|抱住你",
    r"难过|伤心|委屈|心碎|想哭|眼泪|流泪|哭泣|呜呜|哭了|沮丧",
    r"感谢|多谢|谢谢|谢[啦了呀啊]|致谢|感激|帮大忙|救了我|感恩",
    r"困[倦死啦了]|哈欠|好困|打瞌睡|想睡|睡觉|眼皮.{0,4}打架|晚安|熬夜|睡了",
    r"好累|太累|累[死了]|疲惫|精疲力尽|没电|没力气|躺平|不想动|歇会",
    r"冻|零下|结冰|寒冷|好冷|太冷|冷死|冰棍|降温",
    r"好热|太热|热死|融化|中暑|高温|热化",
    r"欢迎|早上好|早安|你好|打招呼|我来[了啦]|报到",
    r"再见|拜拜|回见|告别|先走|撤了|下次见|挥手|下线",
    r"爱了|喜欢|可爱|心动|心心|比心|太萌|好萌|贴贴",
    r"期待|快点来|等不及|迫不及待|盼着|星星眼|好想要",
    r"点赞|鼓掌|真棒|太棒|厉害|牛[哇啊]|好强|优秀|佩服|赞美|夸奖|太强",
    r"赞同|同意|确实|没错|点头|就是|对对|说得对|支持|附议",
    r"鼓励|加油|冲鸭|冲啊|打气|你可以|坚持住|相信你",
    r"气死|生气|愤怒|火大|恼火|气人|炸毛|愤愤",
    r"围观|吃瓜|看戏|八卦|搬凳|小板凳|前排",
    r"好吃|美食|干饭|饿了|好饿|开饭|吃饭|馋|夜宵",
    r"祈祷|好运|保佑|求求|拜托|许愿|欧气",
    r"下班|摸鱼|周末|放假|休息日|不想上班|不想上学",
    r"道歉|对不起|我错了|抱歉|认错|我的锅|原谅",
)
_PATTERNS = tuple(re.compile(pattern) for pattern in _REACTIONS)
_LOUD = re.compile(r"[!?]{2,}|(.)\1{2}|超级|特别|太.{1,5}了|极了|爆炸|疯了")


@dataclass(frozen=True, slots=True)
class Terms:
    text: str
    pairs: set[str]
    reactions: set[int]

    @classmethod
    def parse(cls, text: str) -> "Terms":
        text = unicodedata.normalize("NFKC", text).casefold()
        pairs = {pair[1] for pair in re.finditer(r"(?=([^\W_]{2}))", text)}
        reactions = {i for i, pattern in enumerate(_PATTERNS) if pattern.search(text)}
        return cls(text, pairs, reactions)

    def affinity(self, other: "Terms") -> int:
        return 5 * len(self.reactions & other.reactions) + min(8, len(self.pairs & other.pairs))


@dataclass(frozen=True, slots=True)
class Traits:
    emotion: str
    scene: str
    tone: str
    intensity: int
    keywords: str

    def hint(self) -> str:
        level = ("轻", "中", "强")[self.intensity - 1]
        return f"{self.emotion}·{self.scene}·{self.tone}·{level}"


def relevance(
    title: str, description: str, traits: Traits | None, current: Terms, recent: Terms
) -> tuple[int, int]:
    tags = ""
    if traits:
        tags = " ".join((traits.emotion, traits.scene, traits.tone, traits.keywords))
    terms = Terms.parse(" ".join((title, description, tags)))
    direct = current.affinity(terms)
    context = recent.affinity(terms)
    if traits:
        for phrase in traits.keywords.split():
            if len(phrase) >= 2 and phrase.casefold() in current.text:
                direct += 6
    # A terse reaction benefits more from the immediately preceding conversation.
    score = direct * 4 + min(context, 10) * (2 if len(current.text) <= 12 else 1)
    if not score or not traits:
        return score, 0
    desired = 3 if _LOUD.search(current.text) else 1 if "有点" in current.text else 2
    return score, 2 - abs(traits.intensity - desired)
