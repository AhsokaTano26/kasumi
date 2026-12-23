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


@dataclass
class Month:
    count: int = 0
    mentions: int = 0
    days: set[int] = field(default_factory=set)
    topics: dict[str, set[int]] = field(default_factory=lambda: defaultdict(set))
    examples: dict[str, tuple[int, int, int, str]] = field(default_factory=dict, repr=False)
    highlights: list[tuple[int, int, str]] = field(default_factory=list, repr=False)

    def add(self, n: int, day: int, raw: str, highlighted: bool):
        self.count += 1
        self.days.add(day)
        text = outer_text(raw)
        if "@" in text:
            self.mentions += 1
        if len(text) < 4 or text.startswith(("[", "/")) or not personal_text(text):
            return
        topics = {m.lastgroup for m in _TOPIC.finditer(text)}
        for topic in topics:
            self.topics[topic].add(day)
        explicit = any(key.startswith("interest:") for key, _ in statements(text))
        if (
            not highlighted
            and not explicit
            and not (6 <= len(text) <= 100 and "我" in text and _REPORT.search(text))
        ):
            return
        if _EXCLUDE.search(text) or INDIRECT.search(text) or PRIVATE_TIES.search(text):
            return
        clean = safe_text(text)
        if highlighted and clean:
            self.highlights.append((day, n, clean))
            return
        if not clean or (not explicit and len(clean) < 6):
            return
        score = (6 if topics else 0) + (5 if _SHIFT.search(clean) else 0)
        score += 2 * int(clean.startswith("我")) + 2 * int(12 <= len(clean) <= 48)
        if explicit:
            score = max(score, 8)
        sample = (score, day, n, clean)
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
    rows = db.execute(
        "SELECT h.n,h.stamp,substr(h.body,1,160) FROM qq_history h JOIN qq_history_meta m USING(n) "
        "WHERE h.bot=? AND h.peer=? AND h.room=? AND h.sender=? AND h.n<? "
        "AND h.stamp>=? AND h.stamp<? AND m.hidden=0 AND m.kind IN ('ambient','message','import')",
        (author.bot, author.key, room(author), sender, q.before, request.start, request.end),
    )
    months = defaultdict(Month)
    dates = {}
    first = last = None
    for n, stamp, body in rows:
        day = (stamp + 8 * 3600) // 86400
        if day not in dates:
            dates[day] = (_EPOCH + timedelta(days=day)).isoformat()[:7]
        months[dates[day]].add(n, day, body, n in highlights)
        first = day if first is None else min(first, day)
        last = day if last is None else max(last, day)
    if len(months) < 2:
        return ""
    start, end = (_EPOCH + timedelta(days=x) for x in (first, last))
    header = (
        f"[本群所指成员的时间线，{start} 至 {end} 北京时间。每月记录数含媒体、发言天数、含 @ 的发言数、多日提及话题。"
        "按时间比较当时的自述和可见行为，日期是发言时间，区分回忆、计划与结果。记录可能不全，不由频率推断情绪、健康或关系。]"
    )
    keys = sorted(months)
    size = min(len(keys), max(2, (budget - len(header)) // 49))
    if size < len(keys):
        keys = [keys[round(i * (len(keys) - 1) / (size - 1))] for i in range(size)]
        header += "（抽样月份）"
    lines = [months[key].summary(key) for key in keys]
    left = budget - len(header) - sum(len(line) + 1 for line in lines)
    # Prefer reviewed evidence across months before optional automatic samples.
    for rank in (0, 1):
        for i, key in enumerate(keys):
            marks = months[key].highlights
            if len(marks) <= rank:
                continue
            day, n, text = sorted(marks)[rank]
            extra = f" · {(_EPOCH + timedelta(days=day)).day}日#{n} {text}"
            if len(extra) <= left:
                lines[i] += extra
                left -= len(extra)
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
        mark = f" · {(_EPOCH + timedelta(days=day)).day}日#{n} "
        room_left = allowance - len(mark)
        if room_left < 10:
            continue
        extra = mark + (text[: room_left - 1] + "…" if len(text) > room_left else text)
        lines[i] += extra
        left -= len(extra)
        last_topic = topic
    return "\n".join([header, *lines])[:budget]
