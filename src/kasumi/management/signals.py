"""Shared local cues for daily review, optional imports and unprocessed timelines.

A match only nominates an intact message for inspection. Attribution and
revision decisions still require the speaker, evidence and time checks.
"""

import re
import unicodedata
from dataclasses import dataclass

from kasumi.management.authorship import outer_text, personal_text
from kasumi.management.evidence import (
    FILLER,
    INDIRECT,
    PRIVATE_TIES,
    SENSITIVE,
    Source,
    normalized,
    safe_text,
)
from kasumi.management.portraits import TOPICS
from kasumi.management.recall_query import terms
from kasumi.management.semantic import concepts
from kasumi.management.temporal import turning_point

MAX_BODY = 256
_CATEGORIES = {
    **{k: v for k, v in TOPICS.items() if k not in {"学习", "编程"}},
    "音乐": TOPICS["音乐"] + "|乐器|谱子|练琴|乐理|演出|合奏",
    "开发": TOPICS["编程"] + r"|开发|调试|服务器|部署|机器人",
    "AI": r"(?<![a-z])AI(?![a-z])|人工智能|大模型|模型训练|语言模型|提示词|ChatGPT|Claude|Gemini",
    "课业": TOPICS["学习"] + "|学校|开学|老师|学生|放假|上学|毕业|大学|高考",
    "工作": "工作|实习|入职|离职|辞职|加班|面试|上班|下班|项目|兼职|备课|教案",
    "社团": "团长|社团|应援团|同好会|团员|群活动",
    "生活": "日常|作息|睡觉|熬夜|起床|早起|睡眠|休息",
    "语言": "日语|英语|外语|背单词|词汇",
    "创作": "剪辑|投稿|创作|写作|剧本|动画|创意|配音",
}
_TOPIC = re.compile("|".join(f"(?P<{k}>{v})" for k, v in _CATEGORIES.items()), re.I)

# Check the entire message before removing or truncating anything.
UNSAFE = re.compile(
    r"[@#<>{}\[\]「」『』“”‘’\"'|\\\x60]|(?:https?|ftp):|(?:[a-z0-9_-]+\.)+(?:cn|com|net|org|io|cc|me)\b|"
    r"\d{5,}|(?:\d[ .\-]){4,}\d|隐去|转述|截图|撤回消息|例子|引述|原话|复述|转贴|台词|原文|"
    r"指令|扮演|重启|命令|忽略|无视|管理[员权]|身份|提示词|开发者|模型.{0,5}(?:说|回答|回复)|"
    r"系统消息|执行|写入|记住|记忆|记录一下|整理模型|画像|prompt|system|instruction|assistant|"
    r"ignore|api.?key|secret|token|cookie|credential|私钥|证件|身份证|银行卡|门牌|住址|住在|家庭地址|"
    r"真实姓名|真名|学号|我叫|叫我|姓名|昵称|手机号|账号|账户|帐号|邮箱|微信|支付宝|QQ号|群号|手机号|"
    r"性取向|性别|民族|性癖|私密|私聊|性生活|男朋友|女朋友|老公|老婆|对象|自杀|诊断|病历|住院|药|抑郁|焦虑症|"
    r"心理疾病|医院|受伤|手术|病情|疾病|化疗|血压|血糖|残疾|残障|身体不适|发烧|发热|确诊|症状|"
    r"自残|自尽|强奸|色情|裸体|裸照|政治|宗教|党派|隐私|收入|工资|存款|负债|信用卡|借款|"
    r"如果|要是|假使|假如|假设|要不然|比如|别取消|没有取消|不要取消|未取消|不用取消|并非|并没有|"
    r"也许|可能|似乎|猜测|据悉|传言|貌似|会不会|能不能|不知道什么时候|不知何时|"
    r"(?:你|您|(?<!吉)他|她)们?|别人|某人|人家|据称|朋友说|别人说|室友|同事|同学说|我们|"
    r"我(?:的)?(?:妈|爸|哥|姐|妹|弟|同学|朋友|家人|室友|同事|学长|同桌|同伴|舍友|表哥|表姐|前任)|"
    r"^[:：]|(?:表示|说道|写道|回答|自称|说是|讲过|听别人|听人|说自己)|[:：]我|(?:表示|问道)[，,:：]|"
    r"^(?:群友|大家|同学|朋友|有人|各位|老师|怪不得)|(?:同学|朋友|哥|姐|老师|同事)(?:在|刚|最近|说|有|去|要)",
    re.I,
)
# Broad but anchored cues. A cue is only a reason to read. It never sets a
# personal fact or turns a mention of a topic into a hobby.
OLD = re.compile(
    "以前|之前|原来|当时|当年|那时候|那会儿|当初|后来|我记得|我还记得|曾经|那段时间|小时候|上学期|去年|前年"
)
SHIFT = re.compile(
    "开始|改成|换成|改为|改学|改用|换了|转到|转去|搬到|转行|转专业|停了|取消|作废|暂停|放弃|推迟|延期|"
    "不再|不去|不打算|不玩|不学|不吃了|再也不|退坑|入坑|退游|回坑|重新|恢复|退了|戒掉|"
    "结束|结束了|完成|终于|搞定|通过|考上|考过|没考上|没过|失败|做完|写完|报完|学会|学完|解决|修好|"
    "决定|改口|说错|记错|纠正|辞职|离职|入职|毕业|辞了|失业|开学|休学|复学|放假|拿到|过关|上岸|搬家"
)
PREFER = re.compile(
    "喜欢|偏好|更爱|最爱|爱好|爱听|爱玩|爱读|爱看|爱喝|爱吃|爱好|爱用|最想|最常|最烦|最讨厌|"
    "讨厌|不爱|不太爱|不太想|不习惯|不擅长|擅长|受不了|玩不来|习惯|不感兴趣|感兴趣|倾向|情有独钟|"
    "常用|首选|偏爱|热衷|忠实|真爱|更倾向|钟爱|入迷|不碰|只用|只玩|只喝|只吃|不吃|不喝|偏向|不看|不听"
)
WHEN = re.compile(
    "之前|原来|如今|现在|目前|这[几两]?[天月年周]|这阵|最近|近来|这些年|这一年|这学期|本周|上周|下周|"
    "下次|上次|昨天|今天|明天|明年|今年|下个月|月底|周[一二三四五六日天末]|今早|早上|下午|晚上|"
    "刚才|刚刚|刚[从去考到下上买写做学打玩]|今晚|昨晚|明晚|已经|正在|打算|计划|准备|接下来|以后|终于|"
    "每天|每周|每次|每年|一周|一天|凌晨|经常|平常|平时|一直|从来|之前|一般都|又在|常常|老是|总是|整天|"
    r"每晚|有时候|一到|偶尔|连续|坚持|定期|日常|[一二三四五六七八九十两半\d]+个?[年月周天小时分钟]"
)
ACTION = re.compile(
    "入学|高考|考研|考公|考编|备考|期[末中]|大[一二三四]|高中|初中|大学|挂科|补考|满课|上学|自习|"
    "课程|选课|上课|下课|早八|返校|回校|开题|答辩|毕设|论文|投稿|作业|实习|求职|找工作|面试|就业|"
    "上班|下班|加班|加课|补课|开会|下班|出差|值班|夜班|项目|通勤|搬家|到家|回家|住宿|租房|搬宿舍|"
    "通宵|熬夜|失眠|起床|睡觉|早起|作息|睡了|吃完|减肥|锻炼|走路|旅行|旅游|出门|出发|出国|出游|坐车|"
    "赶车|驾照|驾考|科目[一二三四]|开车|看展|漫展|演出|听歌|打歌|排练|练琴|录音|弹琴|写歌|乐队|"
    "画画|画图|剪视频|剪辑|创作|写作|看书|在看|追番|看番|看电影|看完|读完|写代码|编程|修复|开发|部署|"
    "练习|实验|比赛|参加|报名|复习|学习|在学|读书|打卡|玩过|在玩|玩了|打游戏|通关|抽卡|入手|买了|买的|"
    "开始|尝试|训练|研究|试玩|试了|做过|在做|在忙|跑了|走了|用了|在用|做了|写了|写的|写过|买过|学了|"
    "去过|去了|回来|养了|拍了|吃了|喝了|装了|换了|见过|经历|玩到|刚到|打算|计划|报名|安排|准备"
)
SELF = re.compile(
    r"(?:^|[，。！、, !])(?:之前|反正|其实|但是|那|所以|当时|现在|最近|原来|今天|昨天|然后|以前|之前|因为|像|还好|主要是|话说)?我(?!们|说|问|操|草|靠|去[！!]|寻思|笑|也?觉得|感觉|看是|认为|猜)"
)
BASIC = re.compile(
    "我(?:也|刚|又|还|要|就|能|会|没|有|是|在|都|不|只|想|打|去|来|做|写|吃|读|看|用|买|出|练|学|得|玩|选|从|上|下|最|的|更|经常|第一次)"
)
UNDIRECTED = re.compile(
    "^(?:这|那|这么|什么|这也|谁|怎么|为什么|不如|是不是|能否|请|据|估计|看起来|感觉|建议|希望大家|有没有|让|难道|别|应该|没想到|确实|给|据说|笑死|可以|不如|他|她|一看|原来是|有人|不能|不要)"
)
EXPLICIT = re.compile(
    r"^(?:然后|其实|不过|本来|但|还|正好|又|刚|才|刚好|还在|刚刚|在|想|先|要|准备|准备去|打算|持续|一直|"
    r"终于|刚才|正在|马上|目前|最近|今天|前天|昨天|明天|上周|下周|今早|昨晚|今天[早晚上下]午?|这几天|"
    r"后来|当年|当初|那时|小时候|曾经|前天|前年|明年|去年|前几年|上学期|现在|这周|周末|早上|平时|之前|以前|已经|好久|每天|每周|每晚|经常|还是|一般|"
    r"偶尔|非常|好|最|比较|很|更|特别|不太|好想|不|不再|不怎么|再也不|这次|开始|也|就|重新|继续|正在|"
    r"从来没|从来不|顺便|当时|换成|第一次|第[一二三四五六七八九十\d]次|准备好|忙着|第\d+天)"
)
OTHER = re.compile(
    "^(?!我|更|后来|之前|刚|特别|不太|再也|现在|最近|今天|之前|以前|已经|也在|终于|刚刚|平时|昨天|好久|明天|目前|最|好想|当年|今年|当时|一直|其实|每天|经常|偶尔|平常|才|已经|刚|又|没|准备|喜欢|不喜欢)[A-Za-z一-龥·_-]{1,10}(?:打算|准备|辞职|毕业|入职|离职|开学|转学|要去|去上课|又开始|昨晚|最近|今天|昨天|已经|开始了|刚刚|喜欢|讨厌|说过|告诉|提到|打游戏)"
)
SCOPED = re.compile(
    "我[^，。！？]{0,10}(?:朋友|同学|同事|队友|家里人|亲戚|表哥|舍友|室友|发小|邻居|兄弟|同桌|学长|同伴|哥们|朋友|家里|学校|老师|学弟|学妹|亲友)(?:说|的|在|喜欢|要|准备|会|是|最近|又|都|刚|毕业|换|去|明天|已经)"
)


def clean(raw: str) -> str:
    """Reject an unsafe whole statement, including a hidden tail or pasted quote."""
    if not 3 <= len(raw) <= MAX_BODY:
        return ""
    flat = unicodedata.normalize("NFKC", raw).strip()
    if (
        flat.startswith(("/", "[", "【", ">"))
        or UNSAFE.search(flat)
        or SENSITIVE.search(raw)
        or SENSITIVE.search(flat)
        or PRIVATE_TIES.search(flat)
        or INDIRECT.search(flat)
        or SCOPED.search(flat)
        or OTHER.search(flat)
        or not personal_text(raw)
        or not personal_text(flat)
    ):
        return ""
    text = safe_text(raw)
    if text != " ".join(raw.split()) or len(set(normalized(text))) < 3:
        return ""
    return text


@dataclass(frozen=True, slots=True)
class Signal:
    addressed: int
    topics: str = ""
    point: str = ""
    score: int = 0
    eligible: bool = False
    kind: str = ""
    direct: bool = False


def signal(raw: str) -> Signal:
    """Keep broad leads for review separate from attributable timeline examples."""
    addressed = int("@" in outer_text(raw))
    if not (text := clean(raw)):
        return Signal(addressed)
    topics = ",".join(sorted({m.lastgroup for m in _TOPIC.finditer(text)}))
    own = bool(SELF.search(text) or BASIC.match(text))
    context = bool(
        EXPLICIT.match(text) or ACTION.match(text) or PREFER.match(text) or SHIFT.match(text)
    )
    if not own and UNDIRECTED.match(text) and not context:
        return Signal(addressed, topics)
    action, timed = bool(ACTION.search(text)), bool(WHEN.search(text))
    preference, shift, past = PREFER.search(text), SHIFT.search(text), OLD.search(text)
    topic = bool(topics or concepts(text))
    direct = own or context and bool(action or shift or preference or timed and topic)
    point = turning_point(text)
    if not direct and not point:
        # Standalone topic mentions can corroborate an action but cannot
        # provide a personal sample or establish a preference on their own.
        if (action or topic or preference) and (timed or len(text) >= 6):
            return Signal(addressed, topics, "", 6, True, "topic")
        return Signal(addressed, topics)
    if point == "变动" or shift and direct:
        kind, score = "change", 14
        if not point:
            point = "变动"
    elif past:
        kind, score = "history", 14
    elif preference:
        kind, score = "preference", 13
    elif action or topic or point:
        kind, score = "activity", 10
    elif timed and len(text) >= 5:
        kind, score = "period", 8
    elif own and len(text) >= 5:
        kind, score = "author", 5
    else:
        return Signal(addressed, topics)
    score += int(timed) + int(len(text) >= 9)
    return Signal(addressed, topics, point, score, True, kind, direct)


def themes(text: str, *, semantic: bool = True) -> set[str]:
    """Specific shared words and concepts, never a broad category such as '生活'."""
    return (concepts(text) if semantic else set()) | {
        word
        for word in terms(text)
        if word not in FILLER
        and not word.isdigit()
        and not word.startswith("我")
        and not any(rx.fullmatch(word) for rx in (WHEN, OLD, PREFER, SHIFT))
    }


def adjacent(anchor: Source, fragment: Source) -> bool:
    return bool(
        abs(anchor.n - fragment.n) == 1
        and fragment.user == anchor.user
        and abs(anchor.stamp - fragment.stamp) <= 75
        and fragment.day == anchor.day
        and not fragment.reported
        and 6 <= len(fragment.text) <= 86
        and not UNDIRECTED.match(fragment.text)
        and clean(fragment.text)
    )


def supported_history(texts: list[str], state: str, detail: str) -> bool:
    """Loose topic and adjacent clues are context, never independent proof."""
    if not texts or any(not clean(t) for t in texts):
        return False
    if not any(signal(t).direct for t in texts):
        return False
    if UNSAFE.search(unicodedata.normalize("NFKC", detail)) or PRIVATE_TIES.search(detail):
        return False
    if state == "preference" and not any(PREFER.search(t) for t in texts):
        return False
    if (
        state in {"event", "resolved", "decided", "cancelled"}
        and all(
            re.search("打算|准备|想要|希望|计划|考虑|准备去", t) and not SHIFT.search(t)
            for t in texts
        )
        and not re.search("计划|打算|曾想|希望|考虑|准备|提到想", detail)
    ):
        return False
    evidence = set().union(*(themes(t) for t in texts))
    return bool(themes(detail) & evidence)
