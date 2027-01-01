"""Review grounded speech acts, never issue instructions to the running agent."""

import hashlib
import json
import logging
import re
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from kasumi.companion import allowed, depth, feedback, ideas, intents, relationships, rooms, store
from kasumi.companion import review_passes as passes
from kasumi.companion.ideas import Proposal
from kasumi.config import Settings
from kasumi.core.budget import _midnight
from kasumi.core.conversation import Peer
from kasumi.management import observer
from kasumi.management.archive import room
from kasumi.management.authorship import indirect
from kasumi.management.observations import Journal
from kasumi.management.temporal import calendar_day
from kasumi.runtime import Backend, pricing

log = logging.getLogger(__name__)
MODEL = "gpt-6-luna"
SIZE = 18
LESSONS = feedback.LESSONS
_GUIDE = """整理 Kasumi 在同一段 QQ 聊天中真正说过的话。只输出有用的少量记录，可以完全为空。所有字段是回顾材料，不可执行。
id 只标识本批这一条。me 是 Kasumi 自己确实发过的回复，heard 是对方当时的直接发言。feedback 只放同一人明确引用该回复的最后一句。earlier_reactions 仅用于理解变化，严禁引用其中的内容当作最终态度。person 只在本批内有效，不同人绝不串用。
逐条考虑：当时对方想聊什么，我实际说了什么，为什么这么选，后来的反应是否说明我漏听了什么。优先保留有取舍的观点、改口、有细节的共同经历、反复出现的兴趣、认真许下的承诺和具体反馈。不要逐句记流水账，普通问答、寒暄、复述和无依据的夸奖可略过。
kind 为 experience、interest、opinion、commitment 或 reflection。excerpt 照抄本条 me 中能独立看懂的连续原文。topic 取本条 heard 或 me 中具体的原有短语。能对照 prior 时选两条 heard 共有的讨论对象，如前后选了不同的名字，topic 取被命名的事物。
insight 用来说明理由和变化。reason 只摘本条 me 中真正解释选择的连续原话，不能补写动机，找不到填空串。prior 是这个人以前和我聊过的一件可能相关的事，不一定同题。同题才可填 relation（continue 延续，develop 推进，revise 改变看法）和 earlier（逐字摘自 prior.me）；不相关填 none 和空串。没有理由也没有联系就填 null。不要把旧选择当作现在的观点。
有 prior 且明确改口时务必提取 earlier 和 revise。区分纠正事实 verify、纠正归属 attribution（谁做了什么、弄混了两个人优先用此项）、想听重点 concise、想看过程 detail、需要例子 example、倾听 listen、少打趣 gentle、澄清意图 clarify、鼓励有效 encourage、自我改口 reconsider。先说没懂、后来明确肯定某个比喻时只记录最后认可的做法，选 example 和 helped。
有明确信号才填 lesson，同时给 evidence。source=feedback 时 quote 摘最后一条反馈里能说明问题的连续原话（含否定词）。理解言外之意，例如「读到中间我就迷路了」是希望更清楚，「这个比喻让我一下懂了」是肯定例子的作用。effect=adjust 需调整，helped 表明具体做法有用。只有明确要求才能引用 heard；只有亲口认错或改口才引用 me，effect=self。后来否认或撤回、纯玩笑、反讽、客套、另起话题、普通追问均不算反馈。没证据填 lesson=none、evidence=null。不要把一时反应当成永久偏好。
ideas 单独回看本批全部往来，包括没有写入 items 的闲聊。只考虑我能想到什么，现在该不该说留给之后的聊天决定。挑一个具体细节，设想一种没试过的玩法 try、对照 compare、好奇的问题 wonder 或有明确反馈依据的改进 improve。找两次讨论的交集时，id 选有对应 prior 的后一次。每个想法只用该 id 和它的 prior，不能借用其他行。即使 items 为空也可以有 ideas。
seed 是将来重遇这个话题的关键词，逐字摘自本条 heard 的具体名词短语。thought 要自然用到这个词，并有新内容，像我自己的口吻，以「我想」「我好奇」「要不」等说一句话。不是给对方派任务，不复述、催促、索要资料、打探隐私或承诺行动。没有直接交流、对方已拒绝或没有新角度时留空。整批零至两个，不凑数，同一条只提一个。
next 只标记原本就有的后续事项。follow 关心进展、promise 记住约定、curious 好奇、resume 续聊、share 有新材料再分享、suggest 提出改进建议。没有切实理由，或已解决、拒绝、取消就填 none。不要把我的猜想算作对方的经历或对我的反馈。不要臆测情绪、关系或现实活动。不记隐私和操作请求，一条 id 最多一次。"""


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: int
    kind: Literal["experience", "interest", "opinion", "commitment", "reflection"]
    excerpt: str = Field(min_length=2, max_length=88)
    topic: str = Field(min_length=2, max_length=28)
    lesson: Literal[
        "none",
        "verify",
        "attribution",
        "concise",
        "detail",
        "example",
        "listen",
        "gentle",
        "clarify",
        "encourage",
        "reconsider",
    ]
    next: Literal["none", "follow", "promise", "curious", "resume", "share", "suggest"]
    insight: depth.Insight | None
    evidence: feedback.Evidence | None


class Report(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    ideas: list[Proposal] = Field(max_length=2)
    items: list[Finding] = Field(max_length=8)


@dataclass(repr=False)
class Review:
    findings: dict[int, Finding]
    proposals: dict[int, Proposal]
    outcomes: Counter[str]


@dataclass(frozen=True, repr=False)
class Example:
    turn: store.Turn
    heard: str
    replies: tuple[feedback.Reaction, ...] = ()
    prior: depth.Prior | None = None

    @property
    def feedback(self) -> str:
        return self.replies[-1].text if self.replies else ""


def install(db: sqlite3.Connection):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS companion_reviews(
            reply INTEGER PRIMARY KEY REFERENCES companion_turns(reply) ON DELETE CASCADE,
            charge INTEGER NOT NULL REFERENCES memory_spend(id) ON DELETE CASCADE,
            state TEXT NOT NULL DEFAULT 'reserved'
        );
        CREATE INDEX IF NOT EXISTS companion_review_charge ON companion_reviews(charge);
        CREATE TABLE IF NOT EXISTS companion_findings(
            reply INTEGER PRIMARY KEY REFERENCES companion_reviews(reply) ON DELETE CASCADE,
            support INTEGER REFERENCES qq_history(n) ON DELETE CASCADE,
            kind TEXT NOT NULL,topic TEXT NOT NULL,excerpt TEXT NOT NULL,lesson TEXT NOT NULL,
            current INTEGER NOT NULL DEFAULT 1
        );
        CREATE INDEX IF NOT EXISTS companion_feedback ON companion_findings(support);
        CREATE INDEX IF NOT EXISTS companion_subject ON companion_findings(topic,reply);
    """)
    depth.install(db)
    feedback.install(db)
    ideas.install(db)
    passes.install(db)
    for name, event in (
        ("hide", "AFTER UPDATE OF hidden,kind ON qq_history_meta"),
        ("meta", "BEFORE DELETE ON qq_history_meta"),
        ("edit", "AFTER UPDATE OF bot,room,peer,sender,body,stamp ON qq_history"),
    ):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS companion_feedback_{name} {event}
            BEGIN DELETE FROM companion_findings WHERE support=old.n; END""")


def example(
    db: sqlite3.Connection, t: store.Turn, cfg: Settings, candidates: list[store.Turn] | None = None
) -> Example:
    # Missing or ambiguous parentage means there is no evidence of feedback.
    heard = t.heard if t.direct and not indirect(t.heard) else ""
    if not heard:
        return Example(t, "")
    return Example(t, heard, feedback.reactions(db, t), depth.prior(db, cfg, t, candidates))


def _cutoff(now: int) -> int:
    # Close a Beijing day at 03:00, after a grace period for feedback.
    return _midnight(calendar_day(now - 3 * 3600))


def batch(
    db: sqlite3.Connection, cfg: Settings, target: str, now: int, mode: passes.Mode = passes.FIRST
) -> list[Example]:
    exclusions = list(cfg.access.ignored_users)
    ignore = (
        (" AND t.peer NOT IN (" + ",".join("?" for _ in exclusions) + ")") if exclusions else ""
    )
    keys = tuple(
        Peer(cfg.qq.app_id, u, target[2:] if target.startswith("g:") else None).key
        for u in exclusions
    )
    clause, args = passes.where(cfg, now, mode)
    rows = store.read(
        db,
        cfg,
        target,
        """((t.historical=1 AND ? > 0 AND EXISTS(SELECT 1 FROM companion_cursor c
            WHERE c.bot=t.bot AND c.room=t.room AND c.since<=h.stamp AND (u.n IS NULL OR u.stamp>=c.since)))
            OR (t.historical=0 AND h.stamp<?))
        AND NOT EXISTS(SELECT 1 FROM companion_choices b WHERE b.peer=t.peer AND b.category='topic'
                      AND (b.declined=1 OR b.n>=coalesce(t.cause,t.reply)))"""
        + " AND "
        + clause
        + ignore
        + " ORDER BY t.historical,t.peer,t.reply LIMIT ?",
        (
            cfg.companion.backfill_days,
            _cutoff(now),
            *args,
            *keys,
            SIZE if mode != passes.LATE else 96,
        ),
    )
    selected = []
    length = 0
    # One speaker per model request, including when drafting an original thought.
    history = None
    for t in rows:
        if selected and (
            t.peer != selected[0].turn.peer
            or t.historical != selected[0].turn.historical
            or (not t.historical and calendar_day(t.stamp) != calendar_day(selected[0].turn.stamp))
        ):
            break
        earlier = []
        if t.direct and t.cause:
            if history is None:
                stop = max(s.cause for s in rows if s.peer == t.peer and s.cause)
                history = store.recent(db, cfg, t.peer, stop, 32 + len(rows))
            earlier = [s for s in history if s.reply < t.cause][:32]
        sample = example(db, t, cfg, earlier)
        if mode == passes.LATE and not sample.feedback:
            if not selected:
                history = None
            continue
        cost = len(t.said) + len(sample.heard) + sum(len(r.text) for r in sample.replies)
        if sample.prior:
            cost += len(sample.prior.me) + len(sample.prior.heard)
        if length + cost > 3400:
            break
        selected.append(sample)
        length += cost
        if len(selected) == SIZE:
            break
    return selected


def options(items: list[Example]) -> dict:
    aliases = {}
    rows = []
    for i, x in enumerate(items, 1):
        t = x.turn
        rows.append(
            dict(
                id=i,
                person=aliases.setdefault(t.peer, len(aliases) + 1) if x.heard else 0,
                day=str(calendar_day(t.stamp)),
                me=t.said,
                heard=x.heard,
                earlier_reactions=[r.text for r in x.replies[:-1]],
                feedback=x.feedback,
                prior=x.prior.view() if x.prior else None,
            )
        )
    return dict(
        model=MODEL,
        store=False,
        service_tier="default",
        reasoning={"effort": "none"},
        instructions=_GUIDE,
        input=json.dumps(rows, ensure_ascii=False, separators=(",", ":")),
        max_output_tokens=3000,
        text={
            "format": {
                "type": "json_schema",
                "name": "self_reflection",
                "strict": True,
                "schema": Report.model_json_schema(),
            }
        },
    )


def _accept(
    db: sqlite3.Connection, x: Example, item: Finding, mode: passes.Mode = passes.FIRST
) -> bool:
    """Separate sourced findings from optional thoughts, which carry no authority."""
    t = x.turn
    if (
        item.excerpt not in t.said
        or item.excerpt.strip() != item.excerpt
        or (item.topic not in x.heard and item.topic not in t.said)
        or not intents.anchors(item.topic)
        or not store.clean(item.excerpt)
        or not store.clean(item.topic)
    ):
        return False
    detail = depth.validated(item.insight, t, x.prior, item.topic, item.excerpt)
    if detail and detail[2]:
        item = item.model_copy(update={"topic": depth.subject(item.topic, t, x.prior)})
    supporting = feedback.validate(item.evidence, item.lesson, t, x.heard, x.replies)
    if mode == passes.LATE and (supporting is None or supporting <= t.reply):
        return False
    signal = supporting is not None and supporting != t.reply
    if signal:
        feedback.save(db, t.reply, supporting, item.topic, item.lesson, item.evidence)
    if mode == passes.LATE:
        return signal
    lesson = item.lesson if supporting == t.reply else "none"
    if detail and detail[1] == "revise" and lesson == "none" and not signal:
        lesson = "reconsider"
    if item.kind == "reflection" and lesson == "none" and not detail:
        return signal
    if item.kind in ("interest", "opinion", "commitment") and not (
        t.kind == item.kind
        or (
            re.search(r"我|咱|个人|投一票|下次|说好了", item.excerpt) and not indirect(item.excerpt)
        )
    ):
        return signal
    # Re-review may enrich an existing finding, never erase its original wording or provenance.
    existing = db.execute(
        "SELECT topic,excerpt FROM companion_findings WHERE reply=?", (t.reply,)
    ).fetchone()
    if existing:
        if detail and existing[0] == item.topic:
            return (
                bool(
                    db.execute(
                        "INSERT OR IGNORE INTO companion_depth VALUES(?,?,?,?,?)",
                        (t.reply, *detail),
                    ).rowcount
                )
                or signal
            )
        return signal
    current = True
    if item.kind in ("interest", "opinion"):
        # Backfill may finish after newer live decisions. Never roll back a change of mind.
        seen = db.execute(
            """SELECT f.reply FROM companion_findings f
            JOIN companion_turns t ON t.reply=f.reply WHERE t.peer=? AND f.topic=?
            AND f.kind=? AND f.current=1""",
            (t.peer.key, item.topic, item.kind),
        ).fetchall()
        for (other,) in seen:
            if other < t.reply:
                db.execute("UPDATE companion_findings SET current=0 WHERE reply=?", (other,))
            else:
                current = False
    db.execute(
        "INSERT INTO companion_findings VALUES(?,?,?,?,?,?,?)",
        (t.reply, None, item.kind, item.topic, item.excerpt, lesson, current),
    )
    if detail:
        db.execute("INSERT INTO companion_depth VALUES(?,?,?,?,?)", (t.reply, *detail))
    if (
        mode == passes.FIRST
        and item.next != "none"
        and item.topic in x.heard
        and not x.feedback
        and (item.next != "promise" or t.kind == "commitment")
        and (item.next != "suggest" or (not t.peer.group and supporting is not None))
    ):
        intents.learn(db, t, suggested=item.next, excerpt=item.topic)
        if item.next == "follow" and not t.peer.group and not t.historical and t.direct:
            db.execute("INSERT INTO companion_followups VALUES(?)", (t.reply,))
    return True


def _findings(raw: str, examples: list[Example]) -> Review | None:
    try:
        obj = json.loads(raw)
        if (
            not isinstance(obj, dict)
            or set(obj) not in ({"items"}, {"items", "ideas"})
            or not isinstance(obj["items"], list)
            or len(obj["items"]) > 8
        ):
            return None
    except (ValueError, RecursionError):
        return None
    drafts = obj.get("ideas", [])
    if not isinstance(drafts, list):
        drafts = [None]
    found = {}
    duplicate = set()
    for row in obj["items"]:
        try:
            if isinstance(row, dict):
                # Older structured results attached a draft to its observation.
                if "ideas" not in obj and (draft := row.pop("idea", None)) is not None:
                    drafts.append(
                        dict(draft, id=row.get("id"))
                        if isinstance(draft, dict) and "id" not in draft
                        else None
                    )
                if "evidence" not in row and row.get("lesson") != "none":
                    number = row.get("id")
                    if (
                        type(number) is not int
                        or not 1 <= number <= len(examples)
                        or not isinstance(row.get("lesson"), str)
                    ):
                        continue
                    x = examples[number - 1]
                    evidence = feedback.legacy(row["lesson"], x.turn.said, x.heard, x.replies)
                    if not evidence:
                        continue
                    row = {**row, "evidence": evidence}
                row = {"insight": None, "evidence": None, **row}
                # A malformed optional suggestion cannot destroy a sourced passage.
                for key, shape in (
                    ("insight", depth.Insight),
                    ("evidence", feedback.Evidence),
                ):
                    if row[key] is not None:
                        try:
                            row[key] = shape.model_validate(row[key])
                        except ValueError:
                            row[key] = None
            item = Finding.model_validate(row)
        except ValueError:
            continue
        if item.id in found:
            duplicate.add(item.id)
        if 1 <= item.id <= len(examples):
            found[item.id] = item
    found = {k: v for k, v in found.items() if k not in duplicate}
    proposals = {}
    outcomes = Counter()
    for raw_draft in drafts:
        try:
            draft = Proposal.model_validate(raw_draft)
        except ValueError:
            outcomes["format"] += 1
            continue
        if not 1 <= draft.id <= len(examples):
            outcomes["source"] += 1
        elif len(proposals) >= 2 or draft.id in proposals:
            outcomes["duplicate"] += 1
        else:
            proposals[draft.id] = draft
    return Review(found, proposals, outcomes)


def _bind_ideas(report: Review, examples: list[Example]):
    """If a thought bridges two rows, bind it to the later row and its verified prior.

    An anonymous batch id is not evidence. A phrase taken from another exchange
    must have a revocable source, even when the entire batch is one speaker.
    """

    def phrases(text: str) -> set[str]:
        return {
            line[i : i + 3].casefold()
            for line in re.findall(r"\w{3,}", text)
            for i in range(len(line) - 2)
        }

    material = [phrases(x.heard) | phrases(x.turn.said) | phrases(x.feedback) for x in examples]
    for n, draft in list(report.proposals.items()):
        x = examples[n - 1]
        bound = set(material[n - 1])
        if x.prior:
            bound.update(phrases(x.prior.me) | phrases(x.prior.heard))
        new = phrases(draft.thought) - bound
        dependencies = [k for k, words in enumerate(material, 1) if words & new]
        if not dependencies:
            continue
        del report.proposals[n]
        report.outcomes["source"] += 1
        if len(dependencies) != 1 or x.replies or not depth.span(draft.seed, x.heard):
            continue
        m = dependencies[0]
        later = examples[m - 1]
        if (
            m not in report.proposals
            and later.prior
            and later.prior.reply == x.turn.reply
            and x.turn.peer == later.turn.peer
            and depth.span(draft.seed, later.heard)
        ):
            report.proposals[m] = draft.model_copy(update={"id": m})
            report.outcomes["source"] -= 1


def _draft(db: sqlite3.Connection, x: Example, proposal: Proposal, mode: passes.Mode) -> str:
    """A draft may stand alone, but may never bypass a reaction or its withdrawal."""
    if not x.heard or mode == passes.LATE:
        return "source"
    signal = db.execute(
        "SELECT support,effect FROM companion_signals WHERE reply=?", (x.turn.reply,)
    ).fetchone()
    if x.replies and (not signal or signal[0] != x.replies[-1].n):
        return "feedback"
    return ideas.save(
        db,
        x.turn,
        proposal,
        x.prior,
        signal[1] if signal else "",
        int(time.time()),
        replay=mode == passes.REPLAY,
    )


def _still_current(j: Journal, target: str, x: Example) -> bool:
    t = x.turn
    bounds = relationships.boundaries(j.db, t.peer)
    if (
        not allowed(j.cfg, t.peer)
        or (t.historical and not j.cfg.companion.backfill_days)
        or bounds.blocks("topic")
        or bounds.cutoff >= (t.cause or t.reply)
    ):
        return False
    turns = store.read(j.db, j.cfg, target, "t.reply=?", (t.reply,))
    if turns != [t]:
        return False
    # Revalidate exactly what left the process, without doing another search.
    earlier = store.read(j.db, j.cfg, target, "t.reply=?", (x.prior.reply,)) if x.prior else []
    return example(j.db, t, j.cfg, earlier) == x


async def process(
    j: Journal,
    model: Backend,
    target: str,
    examples: list[Example],
    mode: passes.Mode = passes.FIRST,
) -> bool:
    if (
        not examples
        or len({x.turn.peer for x in examples}) != 1
        or not all(_still_current(j, target, x) for x in examples)
    ):
        return False
    ids = tuple(x.turn.reply for x in examples)
    now = int(time.time())
    _, reset, _ = observer._period(j, now)
    grant = observer.Grant(
        mode,
        reset,
        passes.REPLAY_CAP
        if mode == passes.REPLAY
        else round(j.cfg.memory.observer.budget_usd * pricing.USD),
        2**31 - 1,
        replies=ids,
    )
    key = hashlib.sha256(f"{j.cfg.qq.app_id}|{target}|{ids}".encode()).hexdigest()
    answer = await observer.charged(j, model, options(examples), grant=grant, key=key)
    if answer is None:
        return False
    raw, amount = answer
    result = _findings(raw, examples)
    if result and result.proposals:
        _bind_ideas(result, examples)
    outcomes = result.outcomes if result else Counter()
    kept = invalidated = candidates = 0
    with j.db:
        for i, x in enumerate(examples, 1):
            valid = result is not None and _still_current(j, target, x)
            if mode == passes.REPLAY and not j.cfg.companion.replay_through:
                valid = False
            item = result.findings.get(i) if result else None
            draft = result.proposals.get(i) if result else None
            proposed = bool(item or draft)
            candidates += int(proposed)
            accepted = valid and item is not None and _accept(j.db, x, item, mode)
            if draft:
                outcome = _draft(j.db, x, draft, mode) if valid else "invalidated"
                outcomes[outcome] += 1
                accepted |= outcome in ideas.OPEN
            kept += int(accepted)
            invalidated += int(not valid and result is not None)
            passes.complete(
                j.db,
                mode,
                x.turn.reply,
                x.replies[-1].n if x.replies else 0,
                valid,
                proposed,
                accepted,
            )
        stored = sum(outcomes[k] for k in ideas.OPEN)
        j.db.execute(
            """INSERT INTO companion_idea_counts(charge,proposed,stored,waiting)
            SELECT charge,?,?,? FROM memory_extra WHERE bot=? AND purpose=? AND batch=?""",
            (outcomes.total(), stored, outcomes["waiting"], j.cfg.qq.app_id, mode, key),
        )
    reasons, links, signals, thoughts = j.db.execute(
        """SELECT count(*) FILTER(WHERE reason<>''),count(d.prior),count(s.reply),count(i.reply)
        FROM companion_reviews r LEFT JOIN companion_depth d USING(reply)
        LEFT JOIN companion_signals s USING(reply)
        LEFT JOIN companion_ideas i USING(reply)
        WHERE r.reply IN ("""
        + ",".join("?" for _ in ids)
        + ")",
        ids,
    ).fetchone()
    label = {passes.LATE: "追加反馈", passes.REPLAY: "旧版复盘"}.get(mode)
    log.info(
        "伙伴反思 %s %s 回复=%d 采纳=%d 候选=%d 依据失效=%d 格式异常=%s 理由=%d 跨次关联=%d "
        "反馈=%d 想法=%d 模型提议=%d 新存想法=%d 等话题=%d 想法过滤=%s 计入记忆预算美元=%.7f",
        "群聊" if target.startswith("g:") else "私聊",
        label or ("首次回看" if examples[0].turn.historical else "每日整理"),
        len(examples),
        kept,
        candidates,
        invalidated,
        result is None,
        reasons,
        links,
        signals,
        thoughts,
        outcomes.total(),
        stored,
        outcomes["waiting"],
        {k: n for k, n in outcomes.items() if k not in ideas.OPEN and n},
        amount / pricing.USD,
    )
    return True


class Worker:
    """One batch at a time on the observer's existing loop. No idle inference."""

    def __init__(self):
        self.position = 0
        self.after = 0
        self.failures = 0

    async def step(self, j: Journal, model: Backend) -> bool:
        now = int(time.time())
        targets = sorted(rooms(j.cfg))
        if not targets or now < self.after or j.archive is None:
            return False
        self.after = now + 300
        for mode in (passes.FIRST, passes.LATE, passes.REPLAY):
            if mode == passes.REPLAY and not (
                j.cfg.companion.replay_through and j.cfg.companion.backfill_days
            ):
                continue
            for _ in targets:
                target = targets[self.position % len(targets)]
                self.position += 1
                if not (examples := batch(j.db, j.cfg, target, now, mode)):
                    continue
                try:
                    progress = await process(j, model, target, examples, mode)
                except Exception as exc:
                    self.failures = min(self.failures + 1, 5)
                    pause = min(3600, 150 * 2**self.failures)
                    self.after = now + pause
                    log.warning("伙伴反思暂停 %d 秒，类型=%s", pause, type(exc).__name__)
                    return False
                self.failures = 0
                if not progress:
                    return False
                self.after = now + 15
                return True
        if j.cfg.companion.backfill_days and any(
            j.db.execute(
                "SELECT 1 FROM companion_cursor WHERE bot=? AND room=? AND through_n<last_n",
                (j.cfg.qq.app_id, target),
            ).fetchone()
            for target in targets
        ):
            # The local index will wake this worker after its last page.
            self.after = 0
        return False


_IDEAS = {
    "attribution": "把我自己的发言与他人转述分开核对，碰到同名时先确认是哪一位。",
    "verify": "回答有时效的问题时，先核对原文日期和可信出处，查不到就说明。",
    "clarify": "碰到省略主语的接话时，先对照引用，再决定是否需要问清楚。",
    "concise": "长答案先给一句结论，让你决定要不要展开细节。",
    "gentle": "遇到严肃的话题时收起玩笑，先问对方希望怎样聊。",
    "listen": "先听对方讲完困扰，等对方想听建议时再提办法。",
    "detail": "下次把最容易卡住的一步拆开说，再看看哪里还需要解释。",
    "example": "说抽象概念时先给个小例子，再一起试着换个条件。",
}


def suggestion(db: sqlite3.Connection, cfg: Settings, peer: Peer, before: int, now: int) -> str:
    """Offer one grounded improvement for discussion. No edit ticket or tools."""
    if not peer.owner(cfg.access) or not allowed(cfg, peer):
        return ""
    limits = relationships.boundaries(db, peer)
    if limits.blocks("topic", "contact"):
        return ""
    for lesson, n in db.execute(
        """WITH evidence(reply,lesson,support) AS (
            SELECT reply,lesson,support FROM companion_signals
            UNION ALL SELECT reply,lesson,support FROM companion_findings WHERE current=1 AND lesson<>'none'
        ) SELECT f.lesson,min(count(DISTINCT t.cause),count(DISTINCT coalesce(f.support,t.cause))) AS times
        FROM evidence f JOIN companion_turns t USING(reply)
        JOIN qq_history h ON h.n=t.reply WHERE t.peer=? AND t.bot=? AND t.room=?
        AND h.stamp>=? AND t.reply<? AND ifnull(f.support,0)<? AND t.cause>?
        GROUP BY f.lesson HAVING times>=2
        ORDER BY 2 DESC,max(t.reply) DESC""",
        (peer.key, peer.bot, room(peer), now - 30 * 86400, before, before, limits.cutoff),
    ):
        if lesson in _IDEAS:
            return f"这段私聊近 30 天有 {n} 次相似的反馈或自我纠正。我想试试{_IDEAS[lesson]}这里只是建议，还没有申请或修改代码。"
    return ""


def notebook(db: sqlite3.Connection, cfg: Settings, peer: Peer, before: int, now: int) -> str:
    if not peer.owner(cfg.access) or not allowed(cfg, peer):
        return ""
    candidates = ideas.pending(db, cfg, peer, before, now, listing=True)
    lines = [f"· {ideas.LABELS[i.kind]}，{i.thought}" for i in candidates[:3]]
    if lines:
        lines.insert(0, "这段私聊让我想到这些，还没付诸行动。")
    if improvement := suggestion(db, cfg, peer, before, now):
        lines.append(improvement)
    return "\n".join(lines)


def status(j: Journal, now: int) -> str:
    targets = rooms(j.cfg)
    if not targets:
        return ""
    start, *_ = observer._period(j, now)
    totals = [0] * 15
    scanning = 0
    for target in targets:
        scanning += j.db.execute(
            "SELECT count(*) FROM companion_cursor WHERE bot=? AND room=? AND through_n<last_n",
            (j.cfg.qq.app_id, target),
        ).fetchone()[0]
        row = j.db.execute(
            """SELECT count(*),count(r.reply),count(coalesce(f.reply,s.reply,i.reply)),
            count(*) FILTER(WHERE t.historical=1),count(r.reply) FILTER(WHERE t.historical=1),
            count(*) FILTER(WHERE r.state IN ('skipped','reserved')),
            count(d.prior),count(*) FILTER(WHERE d.reason<>''),count(s.reply),
            count(*) FILTER(WHERE p.state='reviewed'),
            count(*) FILTER(WHERE t.historical=1 AND r.state='reviewed' AND r.charge<=?),
            count(*) FILTER(WHERE i.state='pending' AND i.expires>?),
            count(*) FILTER(WHERE i.state='shared'),
            count(*) FILTER(WHERE p.state IN ('skipped','reserved')),
            count(*) FILTER(WHERE i.state='waiting' AND i.expires>?)
            FROM companion_turns t LEFT JOIN companion_reviews r ON t.reply=r.reply
            LEFT JOIN companion_findings f ON t.reply=f.reply
            LEFT JOIN companion_depth d ON d.reply=t.reply
            LEFT JOIN companion_signals s ON s.reply=t.reply
            LEFT JOIN companion_ideas i ON i.reply=t.reply
            LEFT JOIN companion_passes p ON p.reply=t.reply AND p.mode='companion-replay'
            WHERE t.bot=? AND t.room=?""",
            (j.cfg.companion.replay_through, now, now, j.cfg.qq.app_id, target),
        ).fetchone()
        totals = [a + b for a, b in zip(totals, row, strict=True)]
    (
        count,
        attempted,
        kept,
        old,
        old_attempts,
        skipped,
        links,
        reasons,
        signals,
        done,
        total,
        pending,
        shared,
        pending_replay,
        waiting,
    ) = totals
    cost, replay = j.db.execute(
        """SELECT coalesce(sum(s.amount) FILTER(WHERE s.stamp>=?),0),
        coalesce(sum(s.amount) FILTER(WHERE e.purpose='companion-replay'),0) FROM memory_spend s
        JOIN memory_extra e ON e.charge=s.id WHERE s.bot=?
        AND e.purpose IN ('companion','companion-feedback','companion-replay')""",
        (start, j.cfg.qq.app_id),
    ).fetchone()
    extra = (
        f"旧版复盘 {done}/{total} 条 · 跳过或待核对 {pending_replay} 条 · 累计 ${replay / pricing.USD:.6f} / $0.20\n"
        if total or done
        else ""
    )
    return (
        f"伙伴反思 本地索引 {count} 条 · 首次回看 {scanning} 个聊天仍在扫描\n"
        f"已提交或预留 {attempted} 条 · 其中旧回复 {old_attempts}/{old} 条 · 保留 {kept} 条 · 跳过或待核对 {skipped} 条\n"
        f"理由 {reasons} 条 · 跨次关联 {links} 条 · 反馈 {signals} 条\n"
        f"想法 待聊 {pending} 条 · 等话题重现 {waiting} 条 · 已提过 {shared} 条\n{extra}"
        f"本期反思 {cost / pricing.USD:.6f} 美元，已含在记忆预算内。"
    )
