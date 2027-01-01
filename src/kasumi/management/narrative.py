"""Render reviewed facts as recollections. Never store prose in place of evidence."""

import re
import sqlite3
from datetime import date
from difflib import SequenceMatcher

from kasumi.management.authorship import TENTATIVE
from kasumi.management.evidence import REVIEW_EXCLUDE, Source, safe_text

# Only for model-authored summaries. Never splice words out of someone's quotation.
ANALYSIS = re.compile(
    r"尚(?:不足|无法|不能)|不足以|不排除|可见(?:其|他|她|会|此人|这位|，)|(?:由此|据此|这)?可(?:以)?推(?:断|测)|"
    r"倾向于|(?:这|反复提及).{0,3}(?:反映|表明|说明)(?:出|其|了)|体现出|呈现出|"
    r"多日兴趣线索|跨日(?:线索|证据)|观察推测|推测其|疑似偏好|尚待核实|有待(?:核实|确认)|"
    r"不能据此|仅能说明|证据不足|无法(?:判断|确定|确认|推断)|不宜(?:断言|推断)|"
    r"可能(?:是|有|对|喜欢|倾向)|似乎(?:对|偏|喜欢)|(?:稳定|长期)(?:口味)?偏好[，。；、]?(?:尚|待|不明)|"
    r"(?:表明|意味着|反映|显示|说明)(?:其|此人|他|她|出)|(?:尚不|尚未)(?:清楚|明确|足以|确定)|"
    r"(?:仍需|尚需|有待)(?:更多)?(?:观察|确认|核实|证据)|据此(?:判断|认定)|从中可见|缺乏(?:足够)?证据"
)
_CLEAR = re.compile(
    r"喜欢|爱好|最爱|偏爱|爱吃|爱喝|热爱|不爱|不太爱|特别爱|很爱|特爱|讨厌|厌恶|最烦|受不了|"
    r"偏好|习惯|平时|一般都|总是|每次|一直|经常|从不|从来|向来|日常|长期|固定|"
    r"不喝|不吃|不碰|不玩|只喝|只吃|只用|不想|不愿|不太能|不再|改成|改喝|改吃|以后|"
    r"叫我|喊我|别叫|称呼|希望|回复|回答|我选|我更|我只|我想要|我都|我用|我会选|我倾向"
)
_NEGATIVE = re.compile(
    r"(?:不|没)(?:是|太|再|怎么|那么|很|有|特别|算|大|能)*(?:喜欢|爱|偏好|喝|吃|碰|玩)|讨厌|反感|厌恶"
)
_POSITIVE = re.compile(r"喜欢|最爱|偏爱|偏好|喜爱|钟爱|热爱|爱好")
_AMBIGUOUS = re.compile(
    r"不(?:是|算|太|怎么|那么|很|再|会|至于)*(?:不喜欢|不爱|讨厌|厌恶|反感)|"
    r"没(?:有)?不(?:喜欢|爱)|[（(][\s)）。，…~～]*$"
)


def _weak_preference(detail: str, sources: dict[int, Source]) -> bool:
    text = " ".join(s.text for s in sources.values())
    if not _CLEAR.search(text):
        return True
    if re.search(r"凑单|帮.{1,6}(?:带|买)|替.{1,6}(?:带|买)|只.{0,6}一次|仅限这次|就这一次", text):
        return True
    return bool(
        (_POSITIVE.search(detail) or _NEGATIVE.search(detail))
        and bool(_NEGATIVE.search(text)) != bool(_NEGATIVE.search(detail))
    )


def when(day: date, previous: date | None = None) -> str:
    year = f"{day.year} 年 " if not previous or day.year != previous.year else ""
    month = f"{day.month} 月 " if year or day.month != previous.month else ""
    return f"{year}{month}{day.day} 日"


def reply_topics(
    db: sqlite3.Connection,
    bot: str,
    target: str,
    detail: str,
    sources: dict[int, Source],
    ignored: frozenset[str],
) -> dict[int, str]:
    """A short response can refer to a topic. Never copy its parent's claim or speaker."""
    topics = {}
    for s in sources.values():
        if not (
            0 < s.reply < s.n
            and len(s.text) <= 14
            and re.search(r"(?:想|好想|馋|好奇|也要|真想|也去|也在|还想|也看|也玩|也会)", s.text)
        ):
            continue
        # s.reply was uniquely resolved inside this snapshot. Embedded quote
        # text and neighbouring speakers are never a substitute for that edge.
        row = db.execute(
            """SELECT h.sender,h.body FROM qq_history h JOIN qq_history_meta m USING(n)
            WHERE h.bot=? AND h.room=? AND h.n=? AND m.hidden=0
            AND m.kind IN ('message','ambient','import') AND length(h.body)<=360
            AND NOT EXISTS(SELECT 1 FROM memory_fallback f WHERE f.n=h.n)""",
            (bot, target, s.reply),
        ).fetchone()
        if not row or row[0] in ignored or not (parent := safe_text(row[1])):
            continue
        if REVIEW_EXCLUDE.search(parent) or re.search(r"[@＠#称呼姓名]|叫我|住址|群号", parent):
            continue
        match = SequenceMatcher(None, parent, detail, autojunk=False).find_longest_match()
        word = parent[match.a : match.a + match.size]
        word = re.sub(
            r"^(?:(?:一起|今天|明天|今晚|准备|可以|要|想|去|吃|买|练|看|玩|聊|到|关于))+", "", word
        )
        word = word.rstrip("啊呀啦了吧吗呢的，。！？")
        if (
            re.fullmatch(r"[\u3400-\u9fffA-Za-z]{2,10}", word)
            and not re.search(r"[我你他她它这那]|准备|打算|已经|今晚|同学|群友|好想|大家", word)
            and word not in s.text
        ):
            topics[s.n] = word
    return topics


def moments(sources: dict[int, Source], topics: dict[int, str]) -> str:
    """Pick two complete, dated moments from a single speaker's verified material."""
    days = {}
    # One utterance can take more space without losing the end of the
    # sentence. Leave room for the date and quotation in the 128-char brief.
    limit = 108 if len(sources) == 1 else 86
    for s in sorted(sources.values(), key=lambda s: (s.stamp, s.n)):
        # safe_text truncates at 360 characters. A short "真想吃…" really
        # ends in an ellipsis and must not lose its place in the story.
        if 0 < len(s.text) <= limit:
            if s.day not in days or len(s.text) > len(days[s.day].text):
                days[s.day] = s
    if not days:
        return ""
    first, last = next(iter(days)), next(reversed(days))

    def describe(s: Source, previous: date | None = None) -> str:
        scene = f"聊到{topics[s.n]}时回了句" if s.n in topics else "又说" if previous else "说"
        return f"{when(s.day, previous)}{scene}「{s.text}」"

    line = describe(days[first])
    if last != first:
        line += "，" + describe(days[last], first)
    return line


def recount(
    state: str, detail: str, own: bool, sources: dict[int, Source], topics: dict[int, str]
) -> tuple[str, str]:
    """Keep the original detail for audit. Only return words suitable for the reader."""
    # A tentative plan or an ambiguous double negative can be remembered
    # without inheriting a confident title, status or preference from a note.
    if own and (
        TENTATIVE.search(detail)
        or re.search(r"推断|推测|可推知", detail)
        or any(TENTATIVE.search(s.text) for s in sources.values())
        or (
            state in ("preference", "interest", "pattern")
            and any(_AMBIGUOUS.search(s.text) for s in sources.values())
        )
    ):
        return "", moments(sources, topics)
    reasoning = ANALYSIS.search(detail)
    prose = detail
    if reasoning:
        # Drop the whole speculative clause, including the words that lead into
        # it. Cutting at a hedge can reverse a negation or leave a false claim.
        clauses = re.split(r"[。；;，,]", detail[: reasoning.start()])
        prose = "，".join(clauses[:-1]).strip(" 、，。…")
    weak = state == "preference" and _weak_preference(detail, sources)
    scene = (
        moments(sources, topics)
        if own and (reasoning or weak or state in ("interest", "pattern"))
        else ""
    )
    if weak or (scene and (reasoning or any(s.reply for s in sources.values()))):
        # A prior summary may still name a hidden reply target.
        prose = ""
    return prose, scene
