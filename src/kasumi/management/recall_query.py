"""Local query interpretation for automatic recall and the model's read-only history tool."""

import re
import shlex
import sqlite3
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta

from kasumi.core.budget import BEIJING
from kasumi.core.conversation import Peer
from kasumi.management.archive import room
from kasumi.management.history_assets import digest
from kasumi.management.history_query import timestamp
from kasumi.management.portraits import statements
from kasumi.management.records import valid

# Split conversational glue, not domains or task names. Adjacent Chinese characters
# match across different word boundaries without a tokenizer or another API call.
_GLUE = re.compile(
    r"上次|那次|以前|之前|原来|后来|最近|这段时间|前几天|当时|现在|过去|历史|聊天记录|"
    r"群里|群内|我们|咱们|大家|还记得|说过|提到|聊过|有没有|能不能|为什么|怎么样|怎么|什么|哪[里些个]|"
    r"时候|说说|聊聊|一下|帮忙|可以|给我|帮我|请问|关于|一直以来|根据|结合|群聊|聊天|记录|再往前|回顾|从头|"
    r"[我你他她它的了呀啊嘛呢吗么吧在是和与把被对给过从又都还要有就那这]"
)
_WORDS = re.compile(r"[a-z0-9][a-z0-9_+#-]{1,39}|[\u3400-\u9fff\u3040-\u30ff]{2,}")
_FOLLOW = re.compile(
    r"^(?:那|更早|再往|再早|后来|之后|然后|之前呢|再说|还有|继续|他还|她还|当时呢)"
)
_HISTORY = re.compile(
    r"上次|最早|更早|以前|之前|后来|当时|从前|过去|曾经|平时|回顾|历史|记得|说过|聊过|提过|一直以来|昨天|前天|上周|上星期|上个?月"
)
_PERIOD = re.compile(r"(昨天|(?<![以之从])前天|上周|上星期|上个?月)(?!之前|以后|以来|起)")
_TODAY = re.compile(r"(?<![到至从])(今天|今日)(?!之前|以后|以来|起)")
# Match the original text, including variation selectors and joined emoji.
# Never strip characters or compare an emoji prefix to another account's name.
_LABEL = (
    r"(这个人|这位群友|这个群友|[\w·.\u200d\ufe0e\ufe0f\u2600-\u27bf\U0001f000-\U0001faff-]{1,40}?)"
)
_NAMED = re.compile(rf"^(?:关于|请问|说说|聊聊)?{_LABEL}\s*(?={_HISTORY.pattern})")
_CHANGE = re.compile(
    r"时间线|时间轴|变迁|转变|变[化换]|阶段|前后对比|活跃|近况|状态|经历|画像|演变"
)
_OVERVIEW = re.compile(
    r"画像|人设|(?:什么|怎)样的?人|这人怎么样|如何评价|怎么评价|评价一下|"
    r"历程|一路走来|这些年|一直以来|时间线|时间轴|变迁|转变|变[化换]|阶段|前后对比|经历|演变|"
    r"以前.{0,5}现在|现在.{0,5}以前|从.{0,12}到现在|长期的?状态|长期以来"
)
_LONG = r"长期(?:以来)?|历年|这几年|这些年|一路走来|一直以来|从(?:进群|入群|最初|以前|前)到现在"
_ANALYZE = r"分析(?:一下|下)?|总结(?:一下|下)?|回顾|梳理|详细|介绍"
_NAMED_CHANGE = re.compile(
    rf"^(?:(?:请你?|帮我|能否|能不能|可以|给我|一下|{_ANALYZE}|说说|看看|聊聊|关于|群里的?|对比|你觉得|结合历史)\s*){{0,8}}"
    rf"{_LABEL}\s*(?=(?:的|最近|这段时间|这个人|过去|以前|{_LONG}|从前|近来|这[一两半]年|"
    r"现在[和跟与]以前|以前[和跟与]现在|有(?:什么|哪些|何)){0,4}"
    r"(?:活跃|状态|变化|变换|时间线|时间轴|近况|经历|变迁|转变|各阶段|画像|从.+到|不同))"
)
_NAMED_SOCIAL = re.compile(
    rf"^(?:关于|请问|说说|聊聊|群里的)?{_LABEL}(?=的?(?:偏好|口味|喜欢|爱好|习惯|"
    r"(?:长期)?兴趣|擅长|经常|画像|印象|讨厌|跟谁|和谁|搭档|互动|口头禅|常用语|转述|"
    r"言论|风格|语录|(?:的[\w]{1,4})(?:风格|言论|用语|语录|梗)))"
)
_PERSON = re.compile(
    r"画像|人设|为人|(?:什么|怎)样的?人|这个人|喜欢什么|爱好|偏好|兴趣|经历|近况|人物|性格|印象|"
    r"特长|口味|职业|做什么工作|是干什么的|如何评价|怎么评价|评价一下|吐槽一下|是谁|状态(?:如何|变[化换])|"
    r"(?i:\broast\b|everything you know about|what do you know about|personalit(?:y|ies))"
)
_PERSON_NAME = re.compile(
    rf"^(?:(?:请你?|帮我?|给我|一下|{_ANALYZE}|做一?个|看看|画个|评价|描述|聊聊|了解|说说|说一下|关于|群里的?|"
    r"讲讲|回顾|详细|如何|怎么|你对|你觉得|你眼中的|你认识|你记得|你了解|你知道|介绍|给|为|那|"
    r"(?:根据|结合|从)(?:历史|过往|之前|以往|群聊|聊天|记录|你对){1,4}[，,]?)\s*){0,9}+"
    rf"{_LABEL}\s*(?=(?:的|这个人|有(?:没有)?(?:什么|哪些)|是个?|最近|{_LONG}|"
    r"平时|以前|之前|过去|曾经|最|都|个人|人物|做个|做一个|做一下){0,4}"
    r"(?:画像|性格|人设|(?:什么|怎)样的?人|喜欢|爱好|偏好|喜好|兴趣|经历|近况|印象|特长|口味|职业|"
    r"做什么工作|干什么的|[做干][过了]什么|状态|时间线|是谁|了解[，,]))"
)
_DIRECT_PERSON = re.compile(
    r"^(?:请你?|帮我|给我|再|你觉得|能不能|如何|怎么){0,4}(?:评价|吐槽|锐评|介绍|分析|总结|描述|聊聊|说说|讲讲)"
    rf"(?:一下|下)?\s*{_LABEL}(?:这个人|这位群友)?[？?。.！!]*$|"
    rf"^{_LABEL}(?:这个人|最近|这人)(?:怎么样|如何|过得怎么?样|在忙什么)[？?。.！!]*$|"
    rf"^那{_LABEL}呢[？?。.！!]*$"
)
_FOLLOW_PERSON = re.compile(
    r"^(?:那|再|然后|还有|继续|详细|具体|后来|之前|现在|以前|所以|展开|说说)*"
    r"(?:他|她|这人|这个人|这位|此人|那位|对方)(?:呢|的|有|是|说|还|在|喜欢|平时|以前|最近|现在|怎么|做|会|当|[？?，, ]|$)|"
    r"^(?:再说说|再往前|还有吗|展开说说|继续|详细点|具体点|后来呢|然后呢|再详细点)[？?！!。.]*$"
)
_UNSPECIFIED = {
    "这人",
    "这个人",
    "这位",
    "那位",
    "本人",
    "此人",
    "他",
    "她",
    "对方",
    "这个群友",
    "这位群友",
}
_GENERAL = {
    "谁",
    "你",
    "大家",
    "群里",
    "群友",
    "群内",
    "本群",
    "全群",
    "他们",
    "我们",
    "人们",
    "最近",
    "今天",
    "有人",
    "有什么",
    "那",
}
_SELF = re.compile(
    r"我(?:的|是|在|曾|平时|当时|之前|以前|上次|最近|都|还|说|提|聊|昨天|前天|上周|喜欢)|(?:对|关于|说说|聊聊|觉得|眼中(?:的)?)我"
)
MENTION = re.compile(r"(?<![a-zA-Z0-9._+-])@[^\s，。！？、,!?@]+")
_STOP = frozenset(
    "谢谢 你好 收到 好的 哈哈 问题 事情 东西 情况 一份 一个 这里 一些 一点 如何 需要 "
    "the you and what this that was for are how".split()
)


def terms(text: str, *, literal: bool = False) -> tuple[str, ...]:
    text = unicodedata.normalize("NFKC", text).casefold()
    text = MENTION.sub(" ", text)
    words = _WORDS.findall(text if literal else _GLUE.sub(" ", text))
    keys = {}
    for word in words:
        if not literal and word in _STOP:
            continue
        if word.isascii() or len(word) <= 6:
            keys[word] = None
        if not word.isascii():
            for i in range(len(word) - 1):
                pair = word[i : i + 2]
                if pair[0] != pair[1] and pair not in _STOP:
                    keys[pair] = None
    return tuple(keys)[:16]


@dataclass(frozen=True, repr=False)
class Query:
    peer: Peer
    before: int
    mentioned: tuple[str, ...]
    reference: str
    ignored: frozenset[str]
    text: str
    budget: int
    previous: str = ""
    seen: str = ""
    manual: bool = False
    operation: str = "recall"
    state_chars: int = 0
    profile_owners: frozenset[str] = frozenset()
    # Internal QQ identity, never an argument accepted from the model.
    bound: str | None = None
    after_person: bool = False
    community: bool = False
    semantic: bool = False


@dataclass(frozen=True, repr=False)
class Plan:
    keys: tuple[str, ...]
    source: str
    sender: str
    start: int
    end: int
    wide: bool
    floor: int
    phrase: str = ""
    personal: bool = False


class UnknownAuthor(ValueError):
    """The requested author cannot be safely identified in this chat."""


GRAINS = {"day": "日", "week": "周", "month": "月"}


def grain_for(q: Query) -> str:
    if q.manual:
        return q.operation if q.operation in GRAINS else ""
    if (
        not q.state_chars
        or q.mentioned
        or q.reference
        or q.bound
        or not re.search(r"总结|回顾|小结|群里聊|群里都聊|聊了(?:什么|啥)|[日周月]报", q.text)
    ):
        return ""
    if not re.search(r"本群|群里|群内|全群|我们|大家|^[日周月]报", q.text):
        return ""
    for grain, pattern in (
        ("month", "本月|[这上]个?月|月报"),
        ("week", "[上本这](周|星期)|周报"),
        ("day", "今天|昨天|前天|日报"),
    ):
        if re.search(pattern, q.text):
            return grain
    return ""


def wants_periods(q: Query) -> bool:
    if not q.peer.group:
        return False
    if q.manual:
        return q.operation == "timeline"
    return bool(_CHANGE.search(q.text) or overview(q))


def overview(q: Query) -> bool:
    """A broad portrait needs dates even if no search term or month was supplied."""
    if q.manual:
        return q.operation == "timeline"
    # QQ may keep or remove the rendered @label. This replacement only
    # recognizes intent. The actual author must still resolve independently.
    intent = "".join(MENTION.sub("成员", q.text).split())
    return bool(
        q.peer.group
        and not (_TODAY.search(q.text) or _PERIOD.search(q.text))
        and (
            _OVERVIEW.search(q.text)
            or (
                _DIRECT_PERSON.fullmatch(intent)
                or (q.mentioned or q.reference)
                and re.fullmatch(
                    r"(?:请|帮我)?(?:介绍|评价|分析|总结|描述|聊聊|说说|讲讲|锐评)(?:一下|下)?[？！。!?]*",
                    intent,
                )
            )
            and not re.search(r"近况|喜欢|兴趣|偏好|最近|现在|平时|这周|本月|本周", q.text)
            and re.search(r"介绍|评价|分析|总结|描述|聊聊|说说|讲讲|锐评|这个人", q.text)
        )
    )


def _period(text: str, stamp: int, *, beijing: bool = False) -> tuple[str, int, int]:
    """Interpret a single unambiguous past period using the archive's local clock."""
    periods = _PERIOD.findall(text) + _TODAY.findall(text)
    if len(periods) != 1:
        return text, 0, 2**62
    which = periods[0]
    today = datetime.fromtimestamp(stamp, BEIJING if beijing else None).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    day = timedelta(days=1)
    if which in {"今天", "今日"}:
        start, end = today, today + day
    elif which.endswith("月"):
        end = today.replace(day=1)
        start = (end - day).replace(day=1)
    elif which in ("上周", "上星期"):
        end = today - today.weekday() * day
        start = end - 7 * day
    else:
        start = today - (1 if which == "昨天" else 2) * day
        end = start + day
    return text.replace(which, " "), int(start.timestamp()), int(end.timestamp())


def _manual(text: str, *, beijing: bool = False) -> tuple[str, str, int, int]:
    source, start, end = "", 0, 2**62
    words = []
    for item in shlex.split(text):
        key, sep, value = item.partition("=")
        if not sep:
            words.append(item)
        elif key in ("from", "name"):
            if (
                source
                or not value
                or (key == "from" and value not in {"me", "mentioned", "quoted", "bot"})
                or (key == "name" and len(value) > 40)
            ):
                raise ValueError
            source = item
        elif key == "after":
            start = timestamp(value, BEIJING if beijing else None)
        elif key == "before":
            end = timestamp(value, BEIJING if beijing else None)
        else:
            raise ValueError
    if start >= end:
        raise ValueError
    return " ".join(words), source, start, end


def author(db: sqlite3.Connection, q: Query, source: str, text: str) -> str | None:
    """Never use a nickname to combine different accounts or resolve a different room."""
    if source == "from=me":
        return q.peer.user
    if source == "from=bot":
        return "bot"
    if source == "from=mentioned":
        return q.mentioned[0] if len(q.mentioned) == 1 and q.peer.group else None
    scope = (q.peer.bot, room(q.peer), q.before)
    if source == "from=quoted":
        if not q.reference:
            return None
        rows = db.execute(
            "SELECT h.sender,h.peer,m.kind,m.hidden FROM qq_history_refs r JOIN qq_history h USING(n) "
            "LEFT JOIN qq_history_meta m USING(n) WHERE r.idx=? AND h.bot=? AND h.room=? "
            "AND h.n<? LIMIT 2",
            (digest(q.reference), *scope),
        ).fetchall()
        if len(rows) != 1:
            return None
        uid, key, kind, hidden = rows[0]
        if hidden or kind not in ("message", "ambient", "reply") or not valid(uid):
            return None
        if kind == "reply":
            return "bot" if uid == "bot" else None
        return uid if key == Peer(q.peer.bot, uid, q.peer.group).key else None
    if not q.peer.group:
        return None
    # Bind a typed name only if an exact room-local alias has one author.
    explicit = source.removeprefix("name=")
    clause = "lower(h.label)=lower(?)" if explicit else "instr(lower(?),lower(h.label))>0"
    authors = set()
    if q.profile_owners:
        from kasumi.management.materials import aliases

        for name in (
            [explicit]
            if explicit
            else [m[0][1:].partition("的")[0] for m in MENTION.finditer(text)]
        ):
            authors.update(aliases(db, q.peer, name, q.before, q.profile_owners, q.ignored))
        if len(authors) > 1:
            return None
    # Live names take precedence over discarded aliases in old QQ exports.
    # Never pool accounts using a nickname. More than one match remains ambiguous.
    for kinds in ("('message','ambient')", "('import')"):
        for uid, label in db.execute(
            "SELECT DISTINCT h.sender,h.label FROM qq_history h JOIN qq_history_meta m USING(n) "
            f"WHERE h.bot=? AND h.room=? AND h.n<? AND m.kind IN {kinds} "
            "AND m.hidden=0 AND h.peer=h.bot||':'||substr(h.room,3)||':'||h.sender "
            "AND h.label<>h.sender AND h.label<>'' AND " + clause,
            (*scope, explicit or text),
        ):
            if explicit or re.search(
                r"@" + re.escape(label) + r"(?=$|[\s，。！？、,!?的])", text, re.I
            ):
                authors.add(uid)
                if len(authors) > 1:
                    return None
        if authors:
            break
    return next(iter(authors), "")


def following(text: str) -> bool:
    """Only explicit short continuations may reuse a committed member ID."""
    return len(text) <= 48 and bool(_FOLLOW_PERSON.search(text.strip()))


def fallback_subject(q: Query) -> str | None:
    """Conservative fallback if the archive is disabled or temporarily unavailable."""
    if not q.peer.group or q.manual:
        return None
    if q.bound is not None:
        return ""
    try:
        source, required = _reference(q, q.text)
    except UnknownAuthor:
        return ""
    if required and source == "from=me":
        return q.peer.user
    return "" if required or source.startswith("name=") else None


def _reference(q: Query, text: str) -> tuple[str, bool]:
    """Select the current question's target before considering older conversational cues."""
    text = re.sub(
        r"^(?:只|仅)(?:看|查|限|按)(?:本群|此群|这里|这个群)(?:的?记录)?[，,，。:：\s]+", "", text
    )
    if q.mentioned:
        return "from=mentioned", True
    if q.peer.group and MENTION.search(text):
        return "alias", True
    if q.peer.group:
        if re.match(
            r"^(?:来|帮我)?看(?:看|一下)?我(?:自己)?的?(?:画像|近况|兴趣|经历|偏好|状态)", text
        ):
            return "from=me", True
        if re.match(r"^(?:本群|群[里内]|群友|大家)(?:有)?谁", text):
            return "", False
        if not q.reference and re.match(
            r"^(?:请|总结|说说|回顾|聊聊|看看|一下|我们|咱们){0,4}(?:本群|群[里内]|群友|大家|我们|咱们)"
            r"(?:的|有过?|什么|哪些|最近|曾经|以前|过去|都|一起|这段时间|参与过){0,5}"
            r"(?:共同经历|大事记|群活动|集体活动|一起经历|共同参与|惯用语|群内用语|常用的梗)",
            text,
        ):
            return "", False
        if re.fullmatch(r"(?:那|换成|再说说|再聊聊)?我(?:自己)?呢[？?。!！]*", text):
            return "from=me", True
        if re.match(
            r"^(?:那)?(?:他|她|这人|这位|这个人|此人|对方)(?:呢|最近|喜欢|以前|之前|做过|怎么样)",
            text,
        ):
            if q.reference:
                return "from=quoted", True
            raise UnknownAuthor
        if re.search(r"^我(?:平时|之前|以前)?(?:跟谁|和谁|与谁)", text):
            return "from=me", False
        name = _PERSON_NAME.search(text) or _NAMED_CHANGE.search(text) or _NAMED_SOCIAL.search(text)
        if name or (name := _DIRECT_PERSON.search(text)):
            label = name[name.lastindex]
            if label in _UNSPECIFIED:
                if q.reference:
                    return "from=quoted", True
                raise UnknownAuthor
            if label in _GENERAL:
                return "", False
            if label in ("我", "我自己", "自己"):
                # A new preference can be an answer in an ongoing discussion.
                return "from=me", not any(statements(text))
            return "name=" + label, bool(
                q.after_person or _PERSON.search(text) or name.re in (_NAMED_SOCIAL, _PERSON_NAME)
            )
        if wants_periods(q) and not q.reference and not _SELF.search(text):
            words = re.findall(r"[A-Za-z][A-Za-z0-9_-]{1,31}", text)
            if len(words) == 1:
                return "name=" + words[0], bool(_PERSON.search(text))
    if _SELF.search(text):
        return "from=me", bool(q.peer.group and _PERSON.search(text))
    if q.reference:
        return "from=quoted", bool(q.peer.group and _PERSON.search(text))
    if q.peer.group and (name := _NAMED.search(text)):
        return "name=" + name[1], bool(_PERSON.search(text))
    return "", False


def plan(db: sqlite3.Connection, q: Query) -> Plan | None:
    text = q.text
    required = False
    start, end = 0, 2**62
    if q.manual:
        text, source, start, end = _manual(text, beijing=bool(grain_for(q)))
    elif q.bound is not None:
        source = ""
    else:
        source, required = _reference(q, text)
        # The preceding question can give a topic cue. Neither a pasted quote
        # nor an old @ mention can select the subject of the present question.
        if not source and len(text) <= 24 and _FOLLOW.search(text) and q.previous:
            prior = q.previous.partition("[引用的聊天内容]")[0][:160]
            if not (q.peer.group and (MENTION.search(prior) or _PERSON.search(prior))):
                text += " " + prior
    if not q.manual and (_PERIOD.search(text) or (source or q.bound) and _TODAY.search(text)):
        anchor = db.execute(
            "SELECT stamp FROM qq_history WHERE bot=? AND room=? AND n=?",
            (q.peer.bot, room(q.peer), q.before),
        ).fetchone()
        text, start, end = _period(
            text,
            anchor[0] if anchor else int(time.time()),
            beijing=bool(grain_for(q) or _TODAY.search(text)),
        )
    sender = ""
    if source:
        sender = author(db, q, "" if source == "alias" else source, text)
        if sender == "" and source.startswith("name=") and not q.manual and wants_periods(q):
            words = re.findall(r"[A-Za-z][A-Za-z0-9_-]{1,31}", text)
            if len(words) == 1 and source != "name=" + words[0]:
                source = "name=" + words[0]
                sender = author(db, q, source, text)
        if sender == "" and source.startswith("name=") and not q.manual and not required:
            source = ""
        elif not valid(sender) or sender in q.ignored or (required and sender == "bot"):
            if source == "from=quoted" and not q.manual and not required:
                return None
            raise UnknownAuthor
    if q.bound is not None:
        if (
            not valid(q.bound)
            or q.bound in q.ignored
            or q.bound == "bot"
            or not q.peer.group
            or (sender and sender != q.bound)
        ):
            raise UnknownAuthor
        sender = q.bound
        source = source or ("from=me" if sender == q.peer.user else "bound")
    personal = bool(
        q.peer.group
        and sender
        and sender != "bot"
        and (q.manual or q.bound is not None or required or source.startswith("name="))
    )
    keys = terms(text, literal=q.manual)
    historical = bool(start or _HISTORY.search(text) or (sender and wants_periods(q)))
    wide = q.manual or bool(sender) or historical
    if not keys and q.manual and text:
        keys = (text.casefold()[:100],)
    if not keys and not (
        q.manual
        or historical
        or q.mentioned
        or personal
        or source == "alias"
        or (source == "from=me" and len(text) > 5)
    ):
        return None
    # A person can anchor retrieval even when there is no lexical overlap.
    # Otherwise use a higher threshold for incidental matches in ordinary talk.
    broad = (
        not q.manual
        and sender not in ("", "bot")
        and (
            historical
            or personal
            or source in {"alias", "from=mentioned"}
            or (
                source == "from=me" and re.search("对我|关于我|觉得我|说说我|聊聊我|眼中的我", text)
            )
            or not keys
        )
    )
    floor = 0 if broad or not keys else 3 if not wide and len(keys) > 1 else 1
    return Plan(keys, source, sender, start, end, wide, floor, text, personal)
