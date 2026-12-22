"""Local query interpretation for automatic recall and the model's read-only history tool."""

import re
import shlex
import sqlite3
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta

from kasumi.core.conversation import Peer
from kasumi.management.archive import room
from kasumi.management.history_assets import digest
from kasumi.management.history_query import timestamp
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
_PERIOD = re.compile(r"(昨天|前天|上周|上星期|上个?月)(?!之前|以后|以来|起)")
_NAMED = re.compile(r"^(?:关于|请问)?([\w·-]{2,24}?)\s*(?=" + _HISTORY.pattern + r")")
_CHANGE = re.compile(
    r"时间线|时间轴|变迁|转变|变[化换]|阶段|前后对比|活跃|近况|状态|经历|画像|演变"
)
_NAMED_CHANGE = re.compile(
    r"^(?:(?:请你?|帮我|能否|能不能|可以|给我|一下|分析|回顾|介绍|总结|梳理|说说|看看|聊聊|关于|群里|对比|你觉得|结合历史)\s*){0,8}"
    r"([\w·-]{1,24}?)\s*(?=(?:的|最近|这段时间|这个人|过去|以前|一直以来|从前|近来|这[一两半]年|"
    r"现在[和跟与]以前|以前[和跟与]现在|有(?:什么|哪些|何)){0,4}"
    r"(?:活跃|状态|变化|变换|时间线|时间轴|近况|经历|变迁|转变|各阶段|画像|从.+到))"
)
_NAMED_SOCIAL = re.compile(
    r"^(?:关于|请问|说说|聊聊|群里的)?([\w·-]{2,24}?)(?=的?(?:偏好|口味|喜欢|爱好|习惯|"
    r"(?:长期)?兴趣|擅长|经常|画像|印象|讨厌|跟谁|和谁|搭档|互动|口头禅|常用语|转述|"
    r"言论|风格|语录|(?:的[\w]{1,4})(?:风格|言论|用语|语录|梗)))"
)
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


class UnknownAuthor(ValueError):
    """The requested author cannot be safely identified in this chat."""


def wants_periods(q: Query) -> bool:
    if not q.peer.group:
        return False
    if q.manual:
        return q.operation == "timeline"
    return bool(_CHANGE.search(q.text))


def _period(text: str, stamp: int) -> tuple[str, int, int]:
    """Interpret a single unambiguous past period using the archive's local clock."""
    periods = _PERIOD.findall(text)
    if len(periods) != 1:
        return text, 0, 2**62
    which = periods[0]
    today = datetime.fromtimestamp(stamp).replace(hour=0, minute=0, second=0, microsecond=0)
    day = timedelta(days=1)
    if which.endswith("月"):
        end = today.replace(day=1)
        start = (end - day).replace(day=1)
    elif which in ("上周", "上星期"):
        end = today - today.weekday() * day
        start = end - 7 * day
    else:
        start = today - (1 if which == "昨天" else 2) * day
        end = start + day
    return text.replace(which, " "), int(start.timestamp()), int(end.timestamp())


def _manual(text: str) -> tuple[str, str, int, int]:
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
            start = timestamp(value)
        elif key == "before":
            end = timestamp(value)
        else:
            raise ValueError
    if start >= end:
        raise ValueError
    return " ".join(words), source, start, end


def _author(db: sqlite3.Connection, q: Query, source: str, text: str) -> str | None:
    """Never use a nickname to combine different accounts or resolve a different room."""
    if source == "from=me":
        return q.peer.user
    if source == "from=bot":
        return "bot"
    if source == "from=mentioned":
        return q.mentioned[0] if len(q.mentioned) == 1 and q.peer.group else None
    scope = (q.peer.bot, room(q.peer), q.before)
    if source == "from=quoted":
        rows = db.execute(
            "SELECT DISTINCT h.sender FROM qq_history_refs r JOIN qq_history h USING(n) "
            "JOIN qq_history_meta m USING(n) WHERE r.idx=? AND h.bot=? AND h.room=? "
            "AND h.n<? AND m.kind IN ('message','ambient','reply') LIMIT 2",
            (digest(q.reference), *scope),
        ).fetchall()
        return rows[0][0] if len(rows) == 1 else None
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


def plan(db: sqlite3.Connection, q: Query) -> Plan | None:
    text = q.text
    source = ""
    start, end = 0, 2**62
    if q.manual:
        text, source, start, end = _manual(text)
    else:
        if len(text) <= 24 and _FOLLOW.search(text) and q.previous:
            text += " " + q.previous.partition("[引用的聊天内容]")[0][:160]
        if q.mentioned:
            source = "from=mentioned"
        elif q.peer.group and MENTION.search(text):
            source = "alias"
        elif q.peer.group and wants_periods(q) and (name := _NAMED_CHANGE.search(text)):
            source = "from=me" if name[1] == "我" else "name=" + name[1]
        elif (
            q.peer.group
            and wants_periods(q)
            and len(words := re.findall(r"[A-Za-z][A-Za-z0-9_-]{1,31}", text)) == 1
            and not q.reference
            and not _SELF.search(text)
        ):
            source = "name=" + words[0]
        elif _SELF.search(text):
            source = "from=me"
        elif q.reference:
            source = "from=quoted"
        elif q.peer.group and (name := _NAMED_SOCIAL.search(text) or _NAMED.search(text)):
            source = "name=" + name[1]
        if _PERIOD.search(text):
            anchor = db.execute(
                "SELECT stamp FROM qq_history WHERE bot=? AND room=? AND n=?",
                (q.peer.bot, room(q.peer), q.before),
            ).fetchone()
            text, start, end = _period(text, anchor[0] if anchor else int(time.time()))
    sender = ""
    if source:
        sender = _author(db, q, "" if source == "alias" else source, text)
        if sender == "" and source.startswith("name=") and not q.manual and wants_periods(q):
            words = re.findall(r"[A-Za-z][A-Za-z0-9_-]{1,31}", text)
            if len(words) == 1 and source != "name=" + words[0]:
                source = "name=" + words[0]
                sender = _author(db, q, source, text)
        if sender == "" and source.startswith("name=") and not q.manual:
            source = ""
        elif not valid(sender) or sender in q.ignored:
            if source == "from=quoted" and not q.manual:
                return None
            raise UnknownAuthor
    keys = terms(text, literal=q.manual)
    historical = bool(start or _HISTORY.search(text) or (sender and wants_periods(q)))
    wide = q.manual or bool(sender) or historical
    if not keys and q.manual and text:
        keys = (text.casefold()[:100],)
    if not keys and not (
        q.manual
        or historical
        or q.mentioned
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
            or source in {"alias", "from=mentioned"}
            or (
                source == "from=me" and re.search("对我|关于我|觉得我|说说我|聊聊我|眼中的我", text)
            )
            or not keys
        )
    )
    floor = 0 if broad or not keys else 3 if not wide and len(keys) > 1 else 1
    return Plan(keys, source, sender, start, end, wide, floor, text)
