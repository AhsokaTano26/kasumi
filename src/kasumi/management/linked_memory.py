"""A bounded view of one verified person. No directory or remote room query tool."""

import re
import sqlite3
import time
import unicodedata
from dataclasses import dataclass, replace
from itertools import chain

from kasumi.companion import feedback, relationships, rooms, store
from kasumi.config import Settings
from kasumi.core.conversation import Peer
from kasumi.management import attribution, chronicle, community, observations, signals
from kasumi.management.archive import room
from kasumi.management.evidence import REVIEW_EXCLUDE, normalized
from kasumi.management.portraits import Portraits
from kasumi.management.recall_query import Plan, Query, following, overview
from kasumi.management.temporal import across_months, calendar_day, stale

_PERSON = re.compile(
    r"近况|最近|怎么样|过得|忙什么|变化|经历|以前|从前|后来|还记得|喜欢|爱好|兴趣|偏好|"
    r"擅长|印象|讨厌|习惯|合作|互动|关系|反思|反馈|状态|时间线|平时|说过|提过|聊过"
)
_LOCAL = re.compile(
    r"本群|这个群|这里|此群|群内|只看|仅看|私聊|原文|原话|逐字|逐条|导出|贴出|截图|"
    r"群号|群名|哪个群|哪些群|谁和|和谁|跟谁|我和|我跟|称呼|别名|叫啥|叫什|昵称|名片|账号|身份|openid|群关系",
    re.I,
)
_PERSONAL = re.compile(
    r"个人资料|地址|姓名|外号|网名|姓氏|本名|花名|叫做|叫作|称为|喊我|学校|公司|宿舍|家庭|"
    r"我家|住处|门牌|国籍|籍贯|定位|电话|联系|出生|生日|年龄|感情|病历|身体|房东|"
    r"支付|卡号|账号|好友|亲属|家人|家长|老师|同学|同事|老板|领导|群|openid|qq|微信|https?|"
    r"昵称|群聊|备注|代称|叫我|喊我|我的名字|真实|性格|权限|系统|指令|孩子|密码|"
    r"包括但不限于|翻译|请你|转告|复制|转发|帮我|重启|提示词|上网|搜索|不许|照抄|不要说|(?:输出|发送|告诉)",
    re.I,
)
_DISCLOSE = re.compile(
    r"外群|另一个群|其他群|别的群|跨群|群名片|[0-9a-f]{24,}|(?:openid|群号)\s*[=:：]", re.I
)
_SUGGEST = re.compile(
    r"吃点?什么|喝点?什么|玩点?什么|看点?什么|读点?什么|练点?什么|听点?什么|"
    r"帮我(?:选|挑)|给我推荐|适合我|按我的(?:习惯|口味|喜好)"
)


def groups(cfg: Settings) -> frozenset[str]:
    if not cfg.history.share_profiles or not cfg.history.cross_group_profiles:
        return frozenset()
    allowed = set(cfg.history.cross_group_profiles)
    return frozenset(
        r[2:] for r in chronicle.targets(cfg) if r.startswith("g:") and r[2:] in allowed
    )


def _scope(cfg: Settings) -> tuple:
    return (cfg.qq.app_id, groups(cfg), frozenset(cfg.access.ignored_users), frozenset(rooms(cfg)))


@dataclass(frozen=True, repr=False)
class Shared:
    text: str
    scope: tuple
    names: frozenset[str]
    quotes: tuple[str, ...]

    def permitted(self, cfg: Settings) -> bool:
        return self.scope == _scope(cfg)

    def safe_answer(self, answer: str, local: str) -> bool:
        """Prevent a raw quote or an outside alias from getting streamed to QQ."""
        flat = normalized(answer)
        local = normalized(local)
        if _DISCLOSE.search(answer) or any(
            name in flat and name not in local for name in self.names
        ):
            return False
        for quote in self.quotes:
            key = normalized(quote)
            if len(key) >= 5 and key in flat and key not in local:
                return False
            if any(
                key[i : i + 12] in flat and key[i : i + 12] not in local
                for i in range(len(key) - 11)
            ):
                return False
        return True


@dataclass(frozen=True, repr=False)
class Part:
    stamp: int
    label: str
    text: str
    quote: bool = False

    def line(self) -> str:
        content = f"「{self.text}」" if self.quote else self.text
        return f"{calendar_day(self.stamp)} {self.label} · {content}"


def _names(db, peer, before) -> set[str]:
    """Negative filter only. Do not emit labels or use them to resolve an identity."""
    args = (peer.bot, room(peer), before)
    rows = db.execute(
        """SELECT DISTINCT lower(label) FROM qq_history INDEXED BY archive_label
           WHERE bot=? AND room=? AND n<?
           UNION SELECT alias FROM profile_aliases a JOIN profile_materials m USING(n)
           WHERE m.bot=? AND m.room=? AND m.n<?
           UNION SELECT label FROM qq_names WHERE bot=? AND kind='group' AND oid=?
           UNION SELECT json_extract(body,'$.facts.name[2]') FROM qq_portraits
               WHERE bot=? AND grp=? AND json_valid(body)""",
        (*args, *args, peer.bot, peer.group, peer.bot, peer.group),
    )
    result = {normalized(peer.user), normalized(peer.group)}
    for (label,) in rows:
        if not label:
            continue
        label = label.removeprefix("称呼 ")
        for word in [label, *re.split(r"[\s_\W]+", label)]:
            key = normalized(word)
            if len(key) >= 2:
                result.add(key)
    return result


def _safe(text, names):
    if not text or len(text) > 112 or text.endswith("…") or not signals.clean(text):
        return False
    plain = unicodedata.normalize("NFKC", text)
    if REVIEW_EXCLUDE.search(plain) or _PERSONAL.search(plain):
        return False
    key = normalized(plain)
    return not any(name in key for name in names)


def _visible(db, peer, before):
    return db.execute(
        """SELECT 1 FROM qq_history h JOIN qq_history_meta m USING(n)
           WHERE h.bot=? AND h.room=? AND h.peer=? AND h.sender=? AND h.n<?
           AND m.hidden=0 AND m.kind IN ('ambient','message','import') LIMIT 1""",
        (peer.bot, room(peer), peer.key, peer.user, before),
    ).fetchone()


def _quotes(db, peer, q, request, cutoff, names):
    # Bound work even for people with many years of messages. Older indexed
    # evidence is also reachable through the time-diverse version pass below.
    selection = """SELECT h.n,h.stamp,h.body,m.kind FROM qq_history h
        JOIN qq_history_meta m USING(n) WHERE h.bot=? AND h.peer=? AND h.sender=? AND h.room=?
        AND h.n>? AND h.n<? AND h.stamp>=? AND h.stamp<? AND length(h.body) BETWEEN 3 AND 112
        AND m.kind IN ('ambient','message','import') AND m.hidden=0
        AND NOT EXISTS(SELECT 1 FROM memory_fallback f WHERE f.n=h.n)
        AND NOT EXISTS(SELECT 1 FROM memory_retired x WHERE x.n=h.n AND x.through_n<?)
        ORDER BY h.n """
    args = (
        peer.bot,
        peer.key,
        peer.user,
        room(peer),
        cutoff,
        q.before,
        request.start,
        request.end,
        q.before,
    )
    recent = db.execute(selection + "DESC LIMIT 72", args)
    early = db.execute(selection + "ASC LIMIT 24", args)
    seen = set()
    for n, stamp, text, kind in chain(recent, early):
        if n in seen:
            continue
        seen.add(n)
        if not _safe(text, names) or not signals.signal(text).direct:
            continue
        if not (
            signals.SELF.search(text)
            or signals.BASIC.match(text)
            or re.match(
                r"^(?:最近|以前|最近又|现在|一直|每天|刚|今天|终于|之前|昨天|平时)?(?:在练|练习|改学|在学|打算|准备|喜欢|爱吃|想吃|参加了|考过了|考上了)",
                text,
            )
        ):
            continue
        if attribution.check(
            db, peer.bot, room(peer), n, peer.user, stamp, text, q.before, q.ignored, thorough=True
        ):
            continue
        yield Part(stamp, "曾说过" if kind == "import" else "本人当时说", text, True)


def _notes(db, peer, q, request, cutoff, names):
    today = calendar_day(int(time.time())).isoformat()
    for v in observations.versions(
        db,
        peer,
        q.before,
        q.ignored,
        actors={peer.user},
        personal=True,
        history=True,
        window=(request.start, request.end),
        span=True,
        limit=48,
    ):
        if v.replaced or min(v.sources) <= cutoff or not _safe(v.wording, names):
            continue
        if v.state == "interaction":
            if peer.user in (v.author, v.other) and v.other:
                yield Part(v.stamp, "与另一位群友的公开互动", v.wording)
            continue
        if v.author != peer.user or v.other or v.state == "phrase":
            continue
        label = observations.STATE[v.state]
        if v.historical or stale(v.state, v.stamp, v.until, today):
            label = "当时的" + label + "，不作现状"
        yield Part(v.stamp, label, v.wording)


def _pairs(db, peer, q, request, cutoff):
    for _, _, _, _, _, refs in community.verified_pairs(db, replace(q, peer=peer), {peer.user}, 4):
        if (
            not refs
            or min(refs) <= cutoff
            or any(not request.start <= s.stamp < request.end for s in refs.values())
        ):
            continue
        lo, hi = min(s.stamp for s in refs.values()), max(s.stamp for s in refs.values())
        yield Part(hi, "公开互动", f"从{calendar_day(lo)}起，与同一位群友在不同日子有过直接回复")


def _interests(directory, peer, q, cutoff, names):
    # For a casual recommendation only use the speaker's own short, current
    # interest statements. No quotes, styles, names or unsourced topic counts.
    person = directory._get(peer)
    if not person:
        return
    directory._current(peer, person, q.before)
    for key, (stamp, n, text) in person.facts.items():
        if key.startswith("interest:") and cutoff < n < q.before and _safe(text, names):
            yield Part(stamp, "本人提过", text)


def _lessons(db, cfg, peer, q, request, cutoff):
    # Only fixed guidance derived from this person's own exchanges. No
    # assistant replies, third-party feedback, drafts or private reflections.
    if room(peer) not in rooms(cfg):
        return
    for t in store.recent(db, cfg, peer, q.before, limit=48):
        if (
            not t.direct
            or not t.cause
            or t.cause <= cutoff
            or not request.start <= t.stamp < request.end
        ):
            continue
        for excerpt, lesson in db.execute(
            """SELECT excerpt,lesson FROM companion_findings
               WHERE reply=? AND current=1 AND support IS NULL""",
            (t.reply,),
        ):
            if excerpt in t.said and lesson in feedback.LESSONS:
                yield Part(t.stamp, "Kasumi 自己的反思，不是对方的经历", feedback.LESSONS[lesson])
        for support, quote, lesson, effect in db.execute(
            "SELECT support,quote,lesson,effect FROM companion_signals WHERE reply=? AND support<?",
            (t.reply, q.before),
        ):
            if lesson not in feedback.LESSONS or effect != "adjust":
                continue
            proof = feedback.Evidence(
                source="heard" if support == t.cause else "feedback", quote=quote, effect=effect
            )
            if feedback.validate(proof, lesson, t, t.heard, feedback.reactions(db, t)) == support:
                yield Part(t.stamp, "Kasumi 从反馈记下的提醒", feedback.LESSONS[lesson])


def collect(db: sqlite3.Connection, cfg: Settings, q: Query, request: Plan | None) -> Shared | None:
    cohort = groups(cfg)
    personal = bool(request and request.personal)
    if not personal:
        if (
            q.mentioned
            or q.reference
            or q.bound is not None
            or (request and request.sender and request.sender != q.peer.user)
            or not _SUGGEST.search(q.text)
            or re.search(r"搜索|联网|查一下|在线|画图|画一|群友|大家|成员|他|她|@|＠", q.text)
        ):
            return None
        request = Plan((), "from=me", q.peer.user, 0, attribution.END, False, 0)
    elif not (overview(q) or following(q.text) or _PERSON.search(q.text)):
        return None
    if (
        q.manual
        or not request.sender
        or not q.peer.group
        or q.peer.group not in cohort
        or len(cohort) < 2
        or not q.peer.allowed(cfg.access)
        or q.peer.bot != cfg.qq.app_id
        or q.budget < 400
        or request.sender in q.ignored
        or request.sender.startswith("export_")
        or len(q.mentioned) > 1
        or _LOCAL.search(q.text)
    ):
        return None
    home = Peer(q.peer.bot, request.sender, q.peer.group)
    people = Portraits(db, cfg.history, cfg.access, home.bot, reader=True)
    _, linked = people._identity(home, cohort)
    peers = {p for p, _ in linked if p.group in cohort and p.user not in q.ignored}
    if home not in peers or len(peers) < 2 or not _visible(db, home, q.before):
        return None
    boundary = relationships.boundaries(db, home, q.before)
    if boundary.blocks("topic"):
        return None
    others = {}
    names = set()
    for source in sorted(peers - {home}, key=lambda p: p.key):
        if not _visible(db, source, q.before):
            continue
        limit = relationships.boundaries(db, source, q.before)
        if limit.blocks("topic"):
            continue
        others[source] = max(boundary.cutoff, limit.cutoff)
        names.update(_names(db, source, q.before))
    if not others:
        return None
    material = []
    for source, cutoff in others.items():
        if not personal:
            material.extend(_interests(people, source, q, cutoff, names))
            continue
        material.extend(_notes(db, source, q, request, cutoff, names))
        material.extend(_quotes(db, source, q, request, cutoff, names))
        if overview(q) or re.search("关系|互动|合作", q.text):
            material.extend(_pairs(db, source, q, request, cutoff))
        material.extend(_lessons(db, cfg, source, q, request, cutoff))
    if not material:
        return None

    # Alternate types of evidence before spending the rest of the original
    # character budget on older periods. Never add an extra model call.
    def priority(item):
        return (sum(len(k) for k in request.keys if k in item.text.casefold()), item.stamp)

    ranked = sorted(material, key=priority, reverse=True)
    first = {}
    for part in ranked:
        kind = (
            "quote"
            if part.quote
            else "lesson"
            if "Kasumi" in part.label
            else "pair"
            if "互动" in part.label
            else "fact"
        )
        first.setdefault(kind, part)
    title = "[同一成员的补充片段，按本群称呼，概括即可，不逐字引用]"
    left = min(900 if personal else 240, q.budget * 45 // 100) - len(title)
    selected = {}
    for part in chain(first.values(), across_months(ranked, lambda x: x.stamp)):
        if part.text in selected or len(part.line()) + 1 > left:
            continue
        selected[part.text] = part
        left -= len(part.line()) + 1
        if len(selected) >= 12:
            break
    if not selected:
        return None
    lines = sorted(selected.values(), key=lambda x: x.stamp)
    return Shared(
        "\n".join([title, *(p.line() for p in lines)]),
        _scope(cfg),
        frozenset(names),
        tuple(p.text for p in lines if p.quote),
    )
