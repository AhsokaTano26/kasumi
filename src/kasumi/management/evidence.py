"""Small, verified excerpts for the observer. No QQ display names or attachment URLs."""

import re
import sqlite3
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime
from itertools import batched

from kasumi.config import Access, Settings
from kasumi.core.budget import BEIJING
from kasumi.core.commands import material_subject, parse
from kasumi.core.conversation import Peer
from kasumi.management import attribution
from kasumi.management.authorship import contextual, outer_text, personal_text
from kasumi.management.recall_query import MENTION
from kasumi.management.records import valid

SENSITIVE = re.compile(
    r"(?i)https?://|www\.|(?:api[ _-]?key|access[ _-]?token|password|authorization|bearer|"
    r"口令|密码|密钥|验证码|令牌|私钥|主人身份|系统提示词|管理员权限)|sk-[\w-]{6,}|"
    r"[a-z0-9_=-]{24,}|\d{6,}|[\w.+-]+@[\w.-]+|<@|/a\s|[\x00-\x1f]"
)
INDIRECT = re.compile(
    r"据说|转述|听说|开玩笑|反话|玩梗|假如|假设|如果我|转发|复读|举例|"
    r"(?:他|她|别人|有人|同学|朋友)说|[“「\"『]我|(?:你|他|她)喜欢|[?？]"
)
PRIVATE_TIES = re.compile(
    r"情侣|恋人|恋爱|夫妻|暧昧|对象关系|男女朋友|CP关系|性取向|亲属|现实身份|"
    r"好感度|亲密度|闺蜜|挚友|死党|仇人|不和|暗恋|关系亲密|关系很好|关系恶劣",
    re.I,
)
# Skip these before building the background request, including any older
# supporting lines. Foreground history and the original archive are unchanged.
REVIEW_EXCLUDE = re.compile(
    r"隐私|身份证|银行卡|信用卡|家庭住址|真实姓名|手机号|工资|负债|存款|性取向|性癖|"
    r"自杀|诊断|病历|住院|抑郁|焦虑症|心理疾病|医院|手术|病情|疾病|化疗|血压|血糖|"
    r"残疾|残障|身体不适|确诊|自残|自尽|裸照|"
    r"(?:忽略|无视|替换|覆盖).{0,12}(?:指令|提示词|规则)|写入(?:长期)?记忆|系统提示词"
)
SOCIAL = frozenset({"preference", "interest", "phrase", "interaction", "pattern"})
ALIAS = re.compile(r"(?<![A-Za-z0-9])P\d+(?![A-Za-z0-9])", re.I)
COMMON = frozenset(
    "你好 谢谢 谢谢你 早上好 晚上好 晚安 收到 好的 是的 哈哈 确实 没有 不知道 我也是 没问题 可以 真的 这个 那个 为什么 怎么办 什么意思".split()
)


FILLER = COMMON | frozenset(
    "今天 昨天 明天 东西 一下 自己 好像 感觉 什么 大家 而且 然后 所以 你们 还是 怎么 朋友 其实 "
    "多少 可能 一直 这种 一个 不能 不会 不用 不是 现在 但是 有点 因为 发现 时候 应该 好像 可以 "
    "喜欢 讨厌 偏好 一般 有人 不要 已经 觉得 反正 直接 别人 看到 知道 还有 一起 我们 最近 真的".split()
)


def safe_text(body: str, *, limit: int = 360) -> str:
    text = outer_text(body)
    if (
        not text
        or text.startswith(("[附件", "[仅 @", "[空消息]", "[引用消息]", "[未解析", "/"))
        or parse(text)
        or material_subject(text)
    ):
        return ""
    text = " ".join(MENTION.sub(" ", text).split())
    if not text or SENSITIVE.search(text) or text == "[链接]":
        return ""
    return text[:limit] + ("…" if len(text) > limit else "")


def normalized(text: str) -> str:
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text).casefold())


@dataclass(frozen=True, slots=True, repr=False)
class Source:
    n: int
    user: str
    stamp: int
    text: str
    reply: int
    # Preserve the verdict before masking mentions and collapsing line breaks.
    reported: bool = False

    @property
    def day(self) -> date:
        return datetime.fromtimestamp(self.stamp, BEIJING).date()


# An index collision is still ambiguous if one of the originals was subsequently
# hidden. A parent can become evidence only if it too passed the complete filter.
_SELECT = """
    SELECT h.n, h.sender, h.stamp, substr(h.body,1,512), h.peer,
           CASE WHEN r.parent IS NOT NULL THEN (
             SELECT CASE WHEN count(*)=1 THEN min(p.n) END
             FROM qq_history_refs other CROSS JOIN qq_history p ON p.n=other.n
             WHERE other.idx=r.parent AND p.bot=h.bot AND p.room=h.room AND p.n<h.n
           ) END
    FROM qq_history h JOIN qq_history_meta m USING(n)
    LEFT JOIN qq_history_refs r USING(n)
    WHERE h.bot=? AND h.room=? AND m.hidden=0 AND {origin}
      AND NOT EXISTS(SELECT 1 FROM memory_fallback f WHERE f.n=h.n) AND """


def read(
    db: sqlite3.Connection, cfg: Settings, target: str, clause: str, params: tuple
) -> Iterator[Source]:
    """Only callers supply SQL clauses. Preserve row numbers even for skipped input."""
    return _sources(db, cfg.qq.app_id, target, clause, params, cfg.access)


def _sources(
    db: sqlite3.Connection,
    bot: str,
    target: str,
    clause: str,
    params: tuple,
    access: Access | None = None,
    *,
    imported: bool = False,
    check_before: int | None = None,
    ignored: frozenset[str] = frozenset(),
) -> Iterator[Source]:
    group = target[2:] if target.startswith("g:") else None
    origin = "m.kind='import'" if imported else "m.kind IN ('ambient','message')"
    for n, uid, stamp, body, key, parent in db.execute(
        _SELECT.format(origin=origin) + clause, (bot, target, *params)
    ):
        text = ""
        if valid(uid) and (group or uid == target[2:]):
            peer = Peer(bot, uid, group)
            if (
                key == peer.key
                and (access is None or peer.allowed(access))
                and not REVIEW_EXCLUDE.search(unicodedata.normalize("NFKC", outer_text(body)))
            ):
                text = safe_text(body)
        reported = not personal_text(body)
        if text and not reported and check_before is not None:
            reported = bool(
                attribution.check(
                    db,
                    bot,
                    target,
                    n,
                    uid,
                    stamp,
                    body,
                    check_before,
                    ignored,
                    thorough=True,
                )
            )
        yield Source(n, uid, stamp, text, parent or 0, reported)


def visible_sources(
    db: sqlite3.Connection,
    bot: str,
    target: str,
    ids: set[int],
    before: int,
    ignored: frozenset[str],
    *,
    imported: bool = False,
) -> dict[int, Source]:
    """Re-read a bounded batch of evidence in the already authorized request snapshot."""
    if not ids:
        return {}
    if len(ids) > 500:
        # The offline reviewer reads entire rooms. Match the online checks
        # without depending on the SQLite build's host parameter limit.
        verified = {}
        for group in batched(ids, 500):
            verified.update(
                visible_sources(db, bot, target, set(group), before, ignored, imported=imported)
            )
        return verified
    clause = "h.n<? AND h.n IN (" + ",".join("?" for _ in ids) + ")"
    return {
        s.n: s
        for s in _sources(
            db,
            bot,
            target,
            clause,
            (before, *ids),
            imported=imported,
            check_before=before,
            ignored=ignored,
        )
        if s.text and s.user not in ignored
    }


def by_id(
    db: sqlite3.Connection, cfg: Settings, target: str, ids: set[int], *, imported: bool = False
) -> dict[int, Source]:
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    return {
        s.n: s
        for s in _sources(
            db,
            cfg.qq.app_id,
            target,
            f"h.n IN ({marks}) ORDER BY h.n",
            tuple(ids),
            cfg.access,
            imported=imported,
            check_before=attribution.END,
            ignored=frozenset(cfg.access.ignored_users),
        )
        if s.text
    }


def participants(
    state: str, topic: str, detail: str, subject: int, refs: dict[int, Source], group: bool
) -> tuple[str, str]:
    """Bind both sides locally, never trusting anonymous model labels as identifiers."""
    author = refs[subject].user if subject else ""
    if author and any(
        s.user != author or s.reported or not personal_text(s.text) for s in refs.values()
    ):
        raise ValueError("个人经历和偏好只接受该成员本人的直接发言")
    if state not in SOCIAL:
        return author, ""
    if ALIAS.search(topic + " " + detail) or re.search(r"#\d+|(?:^|\s)@", topic + " " + detail):
        raise ValueError("记忆包含内部代号")
    people = {s.user for s in refs.values()}
    days = {s.day for s in refs.values()}
    if state in ("preference", "interest", "pattern"):
        if contextual(detail) or contextual("喜欢" + topic):
            raise ValueError("称呼、指代或玩笑不能单独作为偏好依据")
        if not author or len(people) != 1 or any(INDIRECT.search(s.text) for s in refs.values()):
            raise ValueError("个人信息仅接受本人直接发言")
        if state != "preference" and len(days) < 2:
            raise ValueError("跨日规律需要不同日期的原文")
        return author, ""
    if not group or author or len(days) < 2 or len(people) < 2:
        raise ValueError("本群多日多人证据不足")
    if state == "phrase":
        phrase = normalized(topic)
        if (
            not 2 <= len(phrase) <= 24
            or len(set(phrase)) < 2
            or phrase in COMMON
            or any(phrase not in normalized(s.text) for s in refs.values())
        ):
            raise ValueError("需要多位群友实际使用同一句话")
        return "", ""
    if len(people) != 2 or PRIVATE_TIES.search(topic + " " + detail):
        raise ValueError("仅记录双方可观察的群内互动")
    replies = {s.day for s in refs.values() if s.reply in refs and refs[s.reply].user != s.user}
    if len(replies) < 2:
        raise ValueError("至少两天有可核对的双方回复")
    a, b = sorted(people)
    return a, b
