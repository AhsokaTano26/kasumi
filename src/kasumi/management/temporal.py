"""Time semantics for verified versions and conservative, unlinked speech samples."""

import re
from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Iterator
from datetime import date, datetime

from kasumi.core.budget import BEIJING
from kasumi.management.authorship import personal_text
from kasumi.management.evidence import PRIVATE_TIES, safe_text

# Dates on the evidence are dates of speech, not inferred dates of the event.
# A verb is used to *select* a complete excerpt. It never links two events.
_CHANGE = re.compile(
    r"取消|作废|撤回|撤销|不再|不去了|不去啦|不参加|不打算|不想学了|不喜欢|不吃了|"
    r"放弃|改为|改成|改到|换成|改期|推迟|延期|改口|更正|纠正|说错|搞错|记错|"
    r"恢复|中止|暂停|停了|退出|结束了|解决了|完成了|通过了|考过了|没过|失败了|搞定了|"
    r"辞职|离职|入职|毕业|转行|不做了|暂时不|先不|原计划.{0,24}(?:变|改)"
)
_PLAN = re.compile(r"准备|计划|打算|决定|约好|定在|安排|报名|将要|想要|等结果|正在|开始")
_UNSAFE = re.compile(
    r"代发|[\"“”「」『』]|原话|指令|重启|扮演|忽略|隐去|\[链接\]|\[图片\]|[<>{}@]|"
    r"病历|自杀|诊断|住院|药|抑郁|身份证|家庭住址|如果|要是|当年|我记得|当时|那时候|以前|那段时间|"
    r"会不会|好像|也许|可能|别取消|没有取消|不要取消|未取消|不用取消|并非|并没有|(?:你|(?<!吉)他|她)们?"
)
_STALE_DAYS = {"proposed": 14, "open": 30, "decided": 30, "disputed": 30, "event": 7}
HISTORY = re.compile(
    r"画像|经历|前后|经过|历程|变化|变迁|变换|改口|更正|时间线|时间轴|演变|阶段|从.+到|以前.{0,8}现在"
)


def calendar_day(stamp: int) -> date:
    return datetime.fromtimestamp(stamp, BEIJING).date()


def spread(size: int) -> Iterator[int]:
    """Visit both ends, then bisect gaps. The prefix works even for a tiny text budget."""
    if size:
        yield size - 1
    if size > 1:
        yield 0
    gaps = deque([(0, size - 1)])
    while gaps:
        low, high = gaps.popleft()
        if high - low > 1:
            mid = (low + high) // 2
            yield mid
            gaps.extend(((mid, high), (low, mid)))


def across_months[T](items: Iterable[T], stamp: Callable[[T], int]) -> Iterator[T]:
    """Take one ranked item per active Beijing month before drawing seconds."""
    buckets = defaultdict(deque)
    for item in items:
        day = calendar_day(stamp(item))
        buckets[day.year, day.month].append(item)
    keys = sorted(buckets)
    pending = deque(buckets[keys[i]] for i in spread(len(keys)))
    while pending:
        bucket = pending.popleft()
        yield bucket.popleft()
        if bucket:
            pending.append(bucket)


def stale(state: str, stamp: int, until: str, today: str) -> bool:
    """Unknown outcome is not a cancellation. Explicit deadlines override the heuristic."""
    if until:
        return until < today
    return (
        state in _STALE_DAYS
        and (date.fromisoformat(today) - calendar_day(stamp)).days > _STALE_DAYS[state]
    )


def turning_point(text: str) -> str:
    if not 3 <= len(text) <= 128 or text.startswith(("[", "/")):
        return ""
    if _CHANGE.search(text):
        kind = "变动"
    elif "我" in text and _PLAN.search(text):
        kind = "计划或进展"
    else:
        return ""
    if _UNSAFE.search(text) or PRIVATE_TIES.search(text) or not personal_text(text):
        return ""
    return kind if safe_text(text) else ""
