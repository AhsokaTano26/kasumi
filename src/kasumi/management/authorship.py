"""Separate an author's own words from quoted or reported speech.

This is deliberately conservative for personal facts. The complete original is
still in the archive, available for ordinary discussion and explicit history.
"""

import re

# Check the complete outer statement before splitting it into sentences or
# shortening an excerpt. Otherwise "小夏说，我喜欢…" can become "我喜欢…".
_RELAY = re.compile(
    r"据说|转述|听说|转发|转自|代发|复读|举例|原话|引用|开玩笑|反话|玩梗|假如|假设|如果我|"
    r"(?m:^\s*(?:>|＞|【?聊天记录|\[(?:转发|引用|第 \d+ 层|节点 \d+)|"
    r"[^：:\n]{1,40}[：:]\s*(?:[\n“「『\"']|我)))|"
    r"(?:他|她|别人|有人|同学|朋友)(?:曾经?|刚才|之前|刚刚)?(?:说|表示|提到|告诉)|"
    r"我(?:刚|最近|之前)?听.{1,12}说|"
    r"^(?:昨天|今天|最近|之前|以前|刚才|原来|听说)?(?:[小老阿][\u3400-\u9fff]{1,3}|[a-zA-Z]{2,16})"
    r"(?:已经|今天|昨天|最近|终于|以前|刚|也)?(?:考过|考上|通过|学会|开始|完成|放弃|改学|拿到|毕业|入职|上岸)|"
    r"(?:说|表示|声称|写道|告诉我|回复)[过了道]?[，,：:\s]*[「『“\"']?(?:我|他|她)|"
    r"^(?:他|她|别人|有人|这人|那位|这位群友)(?!们?和我)|"
    r"^@[^，。！？、,!?@ ]{1,40}\s*(?:说|喜欢|爱吃|讨厌|擅长)|"
    r"[“「\"『‘']\s*我|(?:你|他|她)(?:最|很|不)?喜欢|"
    r"^(?!我|自己|最近|一直|特别|非常|现在|目前|以前|(?:更|更不|最|不太|很)(?:喜欢|爱吃|讨厌|擅长))"
    r"[\w·-]{1,16}?(?:最|很|不)?(?:喜欢|爱吃|讨厌|擅长)|"
    r"(?i:\b(?:she|he|they|someone)\s+(?:said|says|told)\b|\b(?:forwarded|quoted)\s+(?:from|message)\b)"
)
_QUESTION = re.compile(r"[?？]|(?:是吗|对吗|了吗|吗|么|嘛|呢)[。！!]*$")
TENTATIVE = re.compile(
    r"大概|貌似|或许|(?<![不尽])可能(?!性)|也许|好像|不一定|说不准|看起来|"
    r"没准|说不定|大概率|似乎|还在考虑|尚未决定|没想好|没定下来|不确定"
)
_RELATIVE = re.compile(
    r"(?:喜欢|讨厌|爱吃|爱好是|在学|擅长|爱上|偏爱|爱着|最爱|我爱)\s*"
    r"(?:(?:你|您|他|她|它|咱|我)(?:们|俩|仨)?(?:[的这那]|发的|说的|推荐的|本人|自己)|"
    r"(?:(?:你|您|他|她|它|咱|我)们?[俩仨]?|大伙儿?|大家|自己|对方|"
    r"[这那](?:个|些|样|种|一?张图|一?首歌|一?句(?:话)?|一?位|一?款|个表情包?)?)"
    r"(?:了|呀|啊|哦|啦|哟|呢|嘛|吧|哈|耶|的|哎|嘿)*(?!\w))"
)
_JOKE = re.compile(
    r"开(?:个|了个)?玩笑|反话|反讽|玩梗|接梗|复读|复制粘贴|才怪|骗你[的呢]|别当真|狗头|阴阳怪气|"
    r"被[这那](?:样|么)(?:叫|称呼)|(?:才|可|真)太?喜欢.{1,24}[（(]|"
    r"[说讲]笑|逗你玩|开涮|口嗨|整活|我(?:只?是|在)?模仿(?!秀)|(?:这句|这是|原)台词|"
    r"我[是就]学.{1,10}说"
)


def contextual(text: str) -> bool:
    """A reaction to the interlocutor or an unnamed object is not a stable preference."""
    return bool(_RELATIVE.search(text) or _JOKE.search(text))


def outer_text(text: str) -> str:
    return text.partition("\n[引用]\n")[0].partition(" [附件 ")[0].strip()


def indirect(text: str) -> bool:
    return bool(_RELAY.search(text) or contextual(text))


def personal_text(text: str) -> str:
    """An eligible authored excerpt is still not proof that it describes its author."""
    text = outer_text(text)
    if not text or indirect(text) or _QUESTION.search(text):
        return ""
    return text
