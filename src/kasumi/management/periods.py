"""On-demand time series from one speaker's visible records in one QQ group."""

import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta

from kasumi.core.conversation import Peer
from kasumi.management.archive import room
from kasumi.management.authorship import outer_text, personal_text
from kasumi.management.evidence import INDIRECT, PRIVATE_TIES, safe_text
from kasumi.management.portraits import TOPICS, statements
from kasumi.management.recall_query import Plan, Query
from kasumi.management.temporal import turning_point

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
_REPORT = re.compile(
    r"我(?:现在|最近|这|在|是|开始|不再|准备|已经|想|喜欢|感觉|终于|打算|目前|明天|今天|刚|要|学|忙|从|有点|每天|还是|也在|还在|兼职|工作|接了|去|继续)"
)
_SHIFT = re.compile(
    r"终于|开始|改成|现在|最近|已经|不再|转到|恢复|结束|又要|第[一二三]次|毕业|决定|放弃|完成|刚刚"
)
_EXCLUDE = re.compile(
    r"我说你|代发|[\"“”]|原话|指令|重启|扮演|忽略|系统提示|密码|银行卡|隐去|\[链接\]|\[图片\]|[<>{}]|"
    r"病历|自杀|诊断|住院|药|抑郁|身份证|家庭住址|如果|要是|当年|我记得|我还记得|当时|那时候|以前|那段时间"
)
_EPOCH = date(1970, 1, 1)


@dataclass(frozen=True, slots=True)
class Signal:
    addressed: int
    topics: str = ""
    point: str = ""
    score: int = 0
    eligible: bool = False


def signal(raw: str) -> Signal:
    """Only non-text metadata is cached. Re-evaluate any passage used as evidence."""
    text = outer_text(raw)
    addressed = int("@" in text)
    if len(text) < 3 or text.startswith(("[", "/")) or not personal_text(text):
        return Signal(addressed)
    topics = ",".join(sorted({m.lastgroup for m in _TOPIC.finditer(text)}))
    if _EXCLUDE.search(text) or INDIRECT.search(text) or PRIVATE_TIES.search(text):
        return Signal(addressed)
    point = turning_point(text)
    explicit = any(key.startswith("interest:") for key, _ in statements(text))
    sample = explicit or (6 <= len(text) <= 100 and "我" in text and _REPORT.search(text))
    if not (sample or point) or not (clean := safe_text(text)):
        return Signal(addressed, topics)
    score = 0
    if sample and (explicit or len(clean) >= 6):
        score = (6 if topics else 0) + (5 if _SHIFT.search(clean) else 0)
        score += 2 * int(clean.startswith("我")) + 2 * int(12 <= len(clean) <= 48)
        if explicit:
            score = max(score, 8)
    eligible = (
        "我" in text
        and len(raw) <= 128
        and not any(x in raw for x in ("@", "[", "]", "隐去"))
        and (bool(point) or explicit or score >= 10)
    )
    return Signal(addressed, topics, point, score, eligible)


@dataclass
class Month:
    count: int = 0
    mentions: int = 0
    days: set[int] = field(default_factory=set)
    topics: dict[str, set[int]] = field(default_factory=lambda: defaultdict(set))
    examples: dict[str, tuple[int, int, int, str]] = field(default_factory=dict, repr=False)
    highlights: list[tuple[int, int, str]] = field(default_factory=list, repr=False)
    turns: dict[str, list[tuple[int, int, str]]] = field(
        default_factory=lambda: defaultdict(list), repr=False
    )

    def add(self, n: int, day: int, raw: str, highlighted: bool, cached: Signal | None = None):
        self.count += 1
        self.days.add(day)
        info = cached or signal(raw)
        self.mentions += info.addressed
        topics = info.topics.split(",") if info.topics else ()
        for topic in topics:
            self.topics[topic].add(day)
        if not (highlighted or info.point or info.score):
            return
        text = outer_text(raw)
        if not personal_text(text) or _EXCLUDE.search(text) or PRIVATE_TIES.search(text):
            return
        if not (clean := safe_text(text)):
            return
        if info.point:
            points = self.turns[info.point]
            points.append((day, n, clean))
            if len(points) > 5:
                points.sort()
                del points[1]
        if highlighted:
            self.highlights.append((day, n, clean))
        elif info.score:
            sample = (info.score, day, n, clean)
            key = min(topics, default="近况")
            if key not in self.examples or sample > self.examples[key]:
                self.examples[key] = sample

    def summary(self, name: str) -> str:
        common = sorted(((-len(days), k) for k, days in self.topics.items() if len(days) >= 2))
        labels = "、".join(k for _, k in common[:2])
        return f"{name} {self.count}条/{len(self.days)}天/@{self.mentions}" + (
            " " + labels if labels else ""
        )


def highlight_ids(db: sqlite3.Connection, q: Query, request: Plan) -> set[int]:
    """Only index references. The caller must still apply the ordinary history visibility query."""
    sender = request.sender
    if not q.peer.group or sender in ("", "bot") or sender in q.ignored:
        return set()
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='qq_import_highlights'").fetchone():
        return set()
    author = Peer(q.peer.bot, sender, q.peer.group)
    return {
        n
        for (n,) in db.execute(
            "SELECT i.n FROM qq_import_highlights i CROSS JOIN qq_history h ON h.n=i.n "
            "WHERE h.peer=? AND i.n<? AND h.stamp>=? AND h.stamp<? ORDER BY i.n LIMIT 128",
            (author.key, q.before, request.start, request.end),
        )
    }


def render(db: sqlite3.Connection, q: Query, request: Plan, budget: int) -> str:
    """No persisted inference. A deletion, a hidden source or a date bound takes effect immediately."""
    sender = request.sender
    if budget < 260 or not q.peer.group or sender in ("", "bot") or sender in q.ignored:
        return ""
    author = Peer(q.peer.bot, sender, q.peer.group)
    highlights = highlight_ids(db, q, request)
    indexed = db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_signals'").fetchone()
    flags = ",s.addressed,s.topics,s.point,s.score" if indexed else ""
    link = (
        "LEFT JOIN memory_signals s ON s.n=h.n AND s.bot=h.bot AND s.room=h.room AND s.author=h.sender "
        if indexed
        else ""
    )
    rows = db.execute(
        f"SELECT h.n,h.stamp,substr(h.body,1,160){flags} FROM qq_history h JOIN qq_history_meta m USING(n) "
        + link
        + "WHERE h.bot=? AND h.peer=? AND h.room=? AND h.sender=? AND h.n<? "
        "AND h.stamp>=? AND h.stamp<? AND m.hidden=0 AND m.kind IN ('ambient','message','import')",
        (author.bot, author.key, room(author), sender, q.before, request.start, request.end),
    )
    months = defaultdict(Month)
    dates = {}
    first = last = None
    for n, stamp, body, *info in rows:
        day = (stamp + 8 * 3600) // 86400
        if day not in dates:
            dates[day] = (_EPOCH + timedelta(days=day)).isoformat()[:7]
        months[dates[day]].add(
            n, day, body, n in highlights, Signal(*info) if info and info[0] is not None else None
        )
        first = day if first is None else min(first, day)
        last = day if last is None else max(last, day)
    if not months or (len(months) < 2 and not any(m.turns.get("变动") for m in months.values())):
        return ""
    start, end = (_EPOCH + timedelta(days=x) for x in (first, last))
    header = (
        f"[本群所指成员的时间线，{start} 至 {end} 北京时间。每月记录数含媒体、发言天数、含 @ 的发言数、多日提及话题。"
        "按发言日比较当时的自述和可见行为。计划不代表结果，短句可能另有所指，勿凭顺序合并事项。记录可能不全，不由频率推断情绪、健康或关系。]"
    )
    keys = sorted(months)
    changes = [key for key in keys if months[key].turns.get("变动")]
    reserve = min(120, budget // 4) if changes else 0
    if len(keys) >= 3 and budget >= 450:
        peak = max(keys, key=lambda k: len(months[k].days))
        header += f" 活跃天数最多的月份为{peak}，首尾月可能不完整。"
    size = min(len(keys), max(2, (budget - len(header) - reserve) // 49))
    if size < len(keys):
        spread = [keys[round(i * (len(keys) - 1) / (size - 1))] for i in range(size)]
        priority = [keys[0], keys[-1], *changes[-max(1, size // 3) :], *spread]
        keys = sorted(list(dict.fromkeys(priority))[:size])
        header += "（抽样月份）"
    lines = [months[key].summary(key) for key in keys]
    left = budget - len(header) - sum(len(line) + 1 for line in lines)
    samples = defaultdict(dict)

    def keep(i, point, tag="", *, cap=None):
        nonlocal left
        day, n, text = point
        if (day, n) in samples[i]:
            return
        mark = f" · {(_EPOCH + timedelta(days=day)).day}日#{n} {tag}"
        available = min(left, cap if cap is not None else left) - len(mark)
        # Never truncate a denial or correction into a positive statement.
        if len(text) > available:
            if tag or available < 10 or cap is None:
                return
            text = text[: available - 1] + "…"
        samples[i][day, n] = mark + text
        left -= len(mark) + len(text)

    # Spend the first slots on the latest changes, including very short ones.
    for i in reversed(range(len(keys))):
        if points := months[keys[i]].turns.get("变动"):
            keep(i, max(points), "〔变动线索〕")
        if sum(map(len, samples.values())) >= 3:
            break
    for rank in (0, 1):
        for i, key in enumerate(keys):
            marks = months[key].highlights
            if len(marks) <= rank:
                continue
            keep(i, sorted(marks)[rank])
    for i, key in enumerate(keys):
        if changes and (points := months[key].turns.get("计划或进展")):
            keep(i, min(points), "〔当时〕")
        if points := months[key].turns.get("变动"):
            keep(i, min(points), "〔变动线索〕")
    last_topic = ""
    for i, key in enumerate(keys):
        month = months[key]
        slots = len(keys) - i
        allowance = min(96, left // slots)
        if month.highlights or not month.examples or allowance < 23:
            continue
        topic = max(
            month.examples,
            key=lambda k: (month.examples[k][0] + 2 * (k != last_topic), month.examples[k][1]),
        )
        _, day, n, text = month.examples[topic]
        if month.examples[topic][0] < 8:
            continue
        keep(i, (day, n, text), cap=allowance)
        last_topic = topic
    for i, entries in samples.items():
        lines[i] += "".join(entries[k] for k in sorted(entries))
    return "\n".join([header, *lines])[:budget]
