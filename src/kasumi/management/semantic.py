"""Small local concept index and verified journal links for historical questions.

A concept is a lookup key, never an assertion or an identity. No model, network,
vector store or second copy of a message is needed. The ordinary history reader
re-checks every returned source against its own scoped query.
"""

import re
import sqlite3
import time
import unicodedata
from dataclasses import dataclass, field

from kasumi.management.archive import room
from kasumi.management.associations import FILLER
from kasumi.management.authorship import personal_text
from kasumi.management.evidence import PRIVATE_TIES, SENSITIVE, safe_text
from kasumi.management.observations import versions
from kasumi.management.recall_query import MENTION, Plan, Query
from kasumi.management.temporal import calendar_day, stale

# Keep these narrower than the broad activity topics in periods.py. E.g. talking
# about school is not a reason to mention someone's driving test or job search.
_FAMILIES = (
    "驾照 驾驶证 驾考 学车 考驾照 路考 科目一 科目二 科目三 科目四",
    "考研 研究生入学考试 研考 考硕士",
    "高考 大学入学考试 普通高校招生考试",
    "毕业设计 毕设",
    "毕业论文 毕业答辩 论文答辩",
    "考试 备考 应试 复习迎考",
    "求职 找工作 投简历 招聘会 秋招 春招 找实习",
    "入职 上岗 办入职 新工作",
    "离职 辞职 辞掉工作 提离职",
    "搬家 搬新家 搬到新家 迁居 乔迁",
    "出游 旅行 旅游 去玩儿 自由行",
    "航班 飞机票 机票 坐飞机 乘飞机",
    "拼车 顺风车 搭便车",
    "摄影 拍照 拍照片 拍相片 照相 拍片子 相机 摄影机",
    "画画 绘画 画图 插画 画插图 板绘 手绘",
    "视频剪辑 剪视频 剪片子 视频剪接 视频后期",
    "写歌 作曲 谱曲 创作歌曲",
    "演唱会 个唱 音乐会 现场演唱",
    "排练 合练 彩排 走台",
    "弹吉他 练吉他 吉他 guitar",
    "钢琴 练钢琴 弹钢琴 piano",
    "架子鼓 爵士鼓 打鼓",
    "贝斯 贝司 低音吉他",
    "阅读 看书 读书 读小说",
    "写作 写小说 写文章 写故事",
    "编程 写代码 写程序 敲代码 程序设计 coding",
    "人工智能 大模型 语言模型 llm",
    "机器学习 machinelearning",
    "开源 开放源代码 opensource",
    "骑行 骑自行车 骑单车 公路骑行",
    "跑步 慢跑 晨跑 夜跑 长跑",
    "徒步 远足 徒步旅行",
    "爬山 登山 登顶",
    "健身 举铁 练肌肉 力量训练",
    "游泳 游水 泳池训练",
    "烹饪 做饭 下厨 烧菜 炒菜 做菜",
    "烘焙 烤面包 烤蛋糕 做甜点",
    "咖啡 拿铁 美式咖啡 卡布奇诺 手冲咖啡 coffee",
    "奶茶 珍珠奶茶 波霸奶茶",
    "养猫 养小猫 猫咪",
    "养狗 养小狗 遛狗 狗狗",
    "日语 日文 日本语",
    "英语 英文 英语口语",
    "睡觉 晚睡 早睡 睡眠 作息 熬夜",
)
_TAG = {term: group.split()[0] for group in _FAMILIES for term in group.split()}
_TERMS = re.compile(
    "|".join(
        r"(?<![a-z0-9])" + term + r"(?![a-z0-9])" if term.isascii() else term
        for term in sorted(_TAG, key=len, reverse=True)
    )
)
_EXCLUDE = re.compile(
    r"指令|扮演|忽略|系统提示|管理员|隐去|诊断|病历|住院|自杀|抑郁|身份证|住址|[<>{}@]"
)
_EXACT = re.compile(r"逐字|原封不动|精确匹配|完全匹配|字面|出现过几次|说了几次")


def concepts(text: str) -> set[str]:
    return {_TAG[m[0]] for m in _TERMS.finditer(unicodedata.normalize("NFKC", text).casefold())}


def eligible(raw: str) -> bool:
    return bool(
        2 <= len(raw) <= 160
        and not raw.startswith(("[", "/"))
        and not _EXCLUDE.search(raw)
        and not PRIVATE_TIES.search(raw)
        and not SENSITIVE.search(raw)
        and personal_text(raw)
        and safe_text(raw)
    )


def install(db: sqlite3.Connection):
    first = not db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_concepts'").fetchone()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS memory_concepts(
            n INTEGER NOT NULL REFERENCES memory_signals(n) ON DELETE CASCADE,
            bot TEXT NOT NULL,room TEXT NOT NULL,tag TEXT NOT NULL,PRIMARY KEY(n,tag)
        );
        CREATE INDEX IF NOT EXISTS memory_lookup ON memory_concepts(bot,room,tag,n);
    """)
    if first:
        # Revisit pre-index installations in small batches. Never rewind the
        # observer's paid progress, spend ledger or historical reservations.
        with db:
            db.execute("UPDATE memory_scan SET through_n=0")


def tags(raw: str) -> set[str]:
    keys = concepts(raw)
    return keys if 0 < len(keys) <= 3 and eligible(raw) else set()


def focus(request: Plan) -> set[str]:
    phrase = MENTION.sub("", request.phrase)
    if request.source.startswith("name="):
        phrase = phrase.replace(request.source[5:], "")
    return concepts(phrase)


@dataclass
class Hints:
    ranks: dict[int, int] = field(default_factory=dict)
    superseded: set[int] = field(default_factory=set)


def _link(db: sqlite3.Connection, q: Query, request: Plan, wanted: set[str], hints: Hints):
    # Summaries can name a topic absent from the original ("校庆" -> "周六北门集合").
    # Require a meaningful match in the CURRENT version, not just a previous title.
    keys = tuple(k for k in request.keys if len(k) >= 2 and k not in FILLER and not k.isdigit())
    if not keys:
        return
    related = [word for word, tag in _TAG.items() if tag in wanted and word not in keys]
    notes = versions(
        db,
        q.peer,
        q.before,
        q.ignored,
        limit=16,
        cues=(*keys, *related)[:20],
        actors={request.sender} if request.sender else None,
        personal=bool(request.sender),
        window=(request.start, request.end),
    )
    today = calendar_day(int(time.time())).isoformat()
    used = 0
    for item in notes:
        if (
            not item.score
            or item.other
            or item.state in {"phrase", "interaction", "pattern", "interest"}
            or (request.sender and item.author != request.sender)
            or stale(item.state, item.stamp, item.until, today)
        ):
            continue
        label = (item.topic + " " + item.detail).casefold()
        if wanted & concepts(label) or any(
            k in item.topic.casefold() or (len(k) >= 3 and k in label) for k in keys
        ):
            for n in item.sources:
                hints.ranks[n] = 4
            used += len(item.sources)
            if item.id != item.series:
                # Mark any old literal matches. Do not add them to the query.
                hints.superseded.update(
                    n
                    for (n,) in db.execute(
                        """SELECT s.n FROM memory_versions v JOIN memory_support s ON s.note=v.id
                        WHERE v.bot=? AND v.room=? AND v.series=? AND v.id<? AND v.through_n<?
                        ORDER BY v.id DESC LIMIT 128""",
                        (q.peer.bot, room(q.peer), item.series, item.id, q.before),
                    )
                    if n not in item.sources
                )
        if used >= 16:
            break


def candidates(db: sqlite3.Connection, q: Query, request: Plan) -> Hints:
    """Return bounded source IDs with higher priority for verified journal links."""
    if (
        not q.semantic
        or q.operation != "recall"
        or not request.wide
        or not request.keys
        or request.sender == "bot"
        or _EXACT.search(request.phrase)
    ):
        return Hints()
    wanted = focus(request)
    if len(wanted) > 3:
        return Hints()
    hints = Hints()
    for tag in sorted(wanted):
        sql = """SELECT c.n FROM memory_concepts c
            JOIN qq_history h ON h.n=c.n
            WHERE c.bot=? AND c.room=? AND c.tag=? AND c.n<?
              AND h.stamp>=? AND h.stamp<? """
        args = [q.peer.bot, room(q.peer), tag, q.before, request.start, request.end]
        if request.sender:
            sql += "AND h.sender=? "
            args.append(request.sender)
        # Retain the literal path for explicitly requested historical wording,
        # but never use a superseded statement as an inferred match.
        sql += """AND NOT EXISTS(SELECT 1 FROM memory_retired WHERE n=c.n AND through_n<?)
            AND NOT EXISTS(
                SELECT 1 FROM memory_support s JOIN memory_versions v ON v.id=s.note
                JOIN memory_versions newer ON newer.series=v.series AND newer.id>v.id
                WHERE s.n=c.n AND v.through_n<? AND newer.through_n<?)
            ORDER BY c.n DESC LIMIT 24"""
        for (n,) in db.execute(sql, (*args, q.before, q.before, q.before)):
            hints.ranks[n] = hints.ranks.get(n, 0) + 1
    _link(db, q, request, wanted, hints)
    return hints
