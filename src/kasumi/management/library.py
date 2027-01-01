"""Local human-readable views of verified evidence. Never a source of model authority."""

import asyncio
import html
import logging
import re
import sqlite3
import time
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from itertools import islice

from kasumi.config import Settings
from kasumi.core.conversation import Peer
from kasumi.management import chronicle, community, memory_files
from kasumi.management.archive import room
from kasumi.management.evidence import SENSITIVE
from kasumi.management.narrative import when
from kasumi.management.observations import Version, permitted, versions
from kasumi.management.portraits import Portraits
from kasumi.management.temporal import across_months, calendar_day, stale

log = logging.getLogger(__name__)
_END = 2**63 - 1


def _plain(text: str) -> str:
    text = " ".join(text.split())
    # None of these pages should load remote images or contain clickable user markup.
    if SENSITIVE.search(text):
        return "已省略"
    return html.escape(re.sub(r"[!\[\]()\x60*_\\|#]", " ", text))


@dataclass
class Person:
    months: list[str] = field(default_factory=list)
    facts: list[str] = field(default_factory=list)
    current: list[str] = field(default_factory=list)
    timeline: list[tuple[int, int, str]] = field(default_factory=list)
    accounts: set[str] = field(default_factory=set)
    names: list[tuple[int, int, str]] = field(default_factory=list)
    aliases: set[str] = field(default_factory=set)
    frequency: Counter[str] = field(default_factory=Counter)

    def index_row(self, ident: str) -> str:
        names = [name for _, _, name in sorted(self.names, reverse=True)]
        nickname = names[0] if names else "未署名"
        frequent = [name for name, count in self.frequency.most_common() if count >= 2]
        seen = {nickname.casefold()}
        aliases = []
        for name in [*sorted(self.aliases), *names, *frequent]:
            if name and name.casefold() not in seen:
                aliases.append(name)
                seen.add(name.casefold())
        ids = "、".join(f"`{uid}`" for uid in sorted(self.accounts)) or "未绑定"
        return (
            f"| {nickname} | {'、'.join(aliases[:12]) or '—'} | {ids} | "
            f"[人物档案]({ident}/PROFILE.md) |"
        )

    def pages(self):
        records = across_months(sorted(self.timeline, reverse=True), lambda row: row[0])
        return {
            "PROFILE.md": "# 自己说过的事\n\n" + "\n".join(self.facts) + "\n",
            "CURRENT.md": "# 最近在聊什么\n\n"
            + ("\n".join(self.current) or "最近还没聊到什么新鲜事。")
            + "\n",
            "TIMELINE.md": "# 一路聊过的事\n\n"
            + (
                "\n".join(line for _, _, line in sorted(islice(records, 120)))
                or "还没有记下来的片段。"
            )
            + "\n"
            + (
                "\n<details><summary>按月查看发言统计</summary>\n\n"
                + "\n".join(self.months)
                + "\n\n</details>\n"
                if self.months
                else ""
            ),
        }


def _entry(v: Version, today: str, label: str) -> str:
    day = when(calendar_day(v.stamp))
    # Dates mark the conversation, not necessarily the event being recalled.
    body = (
        v.scene
        or day
        + {
            "proposed": "提议过，",
            "open": "还惦记着，",
            "disputed": "还没谈拢，",
            "cancelled": "说取消了，",
            "resolved": "说这事有了结果，",
            "decided": "定了下来，",
        }.get(v.state, "聊到，")
        + v.wording
    )
    if v.replaced:
        body = body.rstrip("。") + "。后来这件事还有下文"
    elif not v.occasion and v.until and v.until < today:
        body = body.rstrip("。") + f"。当时说的是到 {v.until} 为止"
    if not body.endswith(("。", "？", "！", "?", "!")):
        body += "。"
    # No free-form text in HTML comments. Only trusted source metadata lives here.
    meta = [label, v.state, *(f"#{n}" for n in v.sources)]
    if v.recorded_at:
        meta.append(f"整理于 {calendar_day(v.recorded_at)}")
    if v.historical:
        meta.append("导入旧记录")
    if v.replaced:
        meta.append("已取代")
    return f"- {_plain(body)} <!-- {' '.join(meta)} -->"


def _index_names(db: sqlite3.Connection, cfg: Settings, peer: Peer, card: Person) -> None:
    if not peer.user.startswith("export_"):
        card.accounts.add(peer.user)
    # An old import can have newer row numbers than the live card. Rank by
    # the time of the utterance, and never use hidden rows or command labels.
    latest = True
    for raw, count, stamp, number in db.execute(
        """SELECT h.label,count(*),max(h.stamp),max(h.n)
        FROM qq_history h JOIN qq_history_meta m USING(n)
        WHERE h.bot=? AND h.peer=? AND h.room=? AND h.sender=?
        AND h.label<>h.sender AND h.label<>'' AND m.hidden=0
        AND m.kind IN ('message','ambient','import')
        GROUP BY h.label ORDER BY max(h.stamp) DESC,max(h.n) DESC""",
        (peer.bot, peer.key, room(peer), peer.user),
    ):
        name = _plain(raw[:40]).strip()
        if name and name != "已省略":
            if latest:
                card.names.append((stamp, number, name))
                latest = False
            card.frequency[name] += count
    if peer.group:
        owners = set(cfg.access.owners) - set(cfg.access.ignored_users)
        for alias, owner, author in db.execute(
            """SELECT a.alias,p.owner,o.sender FROM profile_aliases a
            JOIN profile_materials p USING(n) LEFT JOIN qq_history o ON o.n=p.original
            WHERE p.bot=? AND p.room=? AND p.target=?""",
            (peer.bot, room(peer), peer.user),
        ):
            if owner in owners and author not in cfg.access.ignored_users:
                card.aliases.add(_plain(alias[:40]).strip())


def _index(cards: dict[str, Person]) -> str:
    if not cards:
        return ""
    rows = sorted((card.index_row(ident) for ident, card in cards.items()), key=str.casefold)
    return (
        f"# 人物索引\n\n共 {len(cards)} 份档案。仅供本机查阅，含 QQ OpenID，请勿转发。\n\n"
        "| 昵称 | 常用别名 | OpenID | 人物档案 |\n| --- | --- | --- | --- |\n"
        + "\n".join(rows)
        + "\n"
    )


def people(db: sqlite3.Connection, cfg: Settings) -> dict[str, Person]:
    """Only materialize visible sources from currently authorized conversations."""
    result = defaultdict(Person)
    if not (cfg.memory.enabled and cfg.history.record_all and cfg.history.profiles):
        return result
    bot = cfg.qq.app_id
    directory = Portraits(db, cfg.history, cfg.access, bot, reader=True)
    today = calendar_day(int(time.time())).isoformat()
    ignored = frozenset(cfg.access.ignored_users)
    for uid, group in db.execute(
        "SELECT uid,grp FROM qq_portraits WHERE bot=? ORDER BY grp,uid", (bot,)
    ).fetchall():
        peer = Peer(bot, uid, group or None)
        if not permitted(cfg, peer) or not (ident := directory.person_id(peer)):
            continue
        row = db.execute(
            """SELECT h.label,h.stamp,h.n FROM qq_history h JOIN qq_history_meta m USING(n)
            WHERE h.bot=? AND h.peer=? AND h.room=? AND h.sender=? AND m.hidden=0
            AND m.kind IN ('message','ambient','import') ORDER BY h.n DESC LIMIT 1""",
            (bot, peer.key, room(peer), uid),
        ).fetchone()
        if not row:
            continue
        profile = directory._get(peer)
        if profile is None:
            continue
        directory._verify(peer, profile)
        name = _plain(row[0][:40]) if row[0] and row[0] != uid else "未署名"
        label = "群 " + memory_files.group_id(bot, group)[:8] if group else "私聊"
        card = result[ident]
        if months := chronicle.monthly(db, peer):
            card.months.extend([f"\n## {label} · 分月统计（仅已整理部分）\n", *months])
        card.facts.append(f"\n## {name} <!-- {label} -->\n")
        for stamp, n, detail in sorted(profile.facts.values()):
            card.facts.append(
                f"- {when(calendar_day(stamp))}提过，{_plain(detail)}。 <!-- #{n} -->"
            )
        if not profile.facts:
            card.facts.append("暂无可核实的称呼或偏好。")
        _index_names(db, cfg, peer, card)
        if "name" in profile.facts:
            directory._current(peer, profile, None)
            if name_fact := profile.facts.get("name"):
                card.aliases.add(_plain(name_fact[2].removeprefix("称呼 ")).strip())
        items = versions(
            db, peer, _END, ignored, actors={uid}, personal=True, history=True, limit=80, span=True
        )
        for v in items:
            if v.author != uid or v.other:
                continue
            card.timeline.append((v.stamp, v.id, _entry(v, today, label)))
        # Historical samples have their own limit. A long timeline should
        # never remove an active preference from the current-state view.
        for v in versions(
            db,
            peer,
            _END,
            ignored,
            actors={uid},
            personal=True,
            prefer=("preference", "interest", "pattern"),
        ):
            if (
                v.author == uid
                and not v.other
                and not stale(v.state, v.stamp, v.until, today)
                and v.state
                in (
                    "open",
                    "proposed",
                    "decided",
                    "disputed",
                    "event",
                    "preference",
                    "interest",
                    "pattern",
                )
            ):
                card.current.append(_entry(v, today, label))
    return result


def refresh(cfg: Settings) -> tuple[int, int]:
    """A separate short read-only snapshot. Files are never opened by a QQ command."""
    from kasumi.companion import context, relationships

    with closing(
        sqlite3.connect(cfg.database.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)
    ) as db:
        db.execute("PRAGMA query_only=ON")
        # A large import can cover hundreds of people. Release the read lock
        # between statements on installations using SQLite's rollback journal.
        cards = people(db, cfg)
        experiences = context.pages(db, cfg)
        together = relationships.pages(db, cfg)
        groups = {
            memory_files.group_id(cfg.qq.app_id, r[2:]): community.pages(db, cfg, r[2:])
            for r in chronicle.targets(cfg)
            if r.startswith("g:")
            and db.execute(
                "SELECT 1 FROM memory_signals WHERE bot=? AND room=? LIMIT 1", (cfg.qq.app_id, r)
            ).fetchone()
        }
    written = 0
    removed = 0
    for section, documents in (
        ("people", {k: v.pages() for k, v in cards.items()}),
        ("groups", groups),
        ("self", experiences),
        ("relationships", together),
    ):
        for ident, pages in documents.items():
            try:
                written += memory_files.publish(cfg.home, cfg.qq.app_id, section, ident, pages)
            except (OSError, ValueError) as exc:
                if section == "people":
                    cards.pop(ident, None)
                log.warning("记忆档案目录不可写 类型=%s", type(exc).__name__)
        removed += memory_files.prune(cfg.home, cfg.qq.app_id, section, set(documents))
    try:
        new, gone = memory_files.people_index(cfg.home, cfg.qq.app_id, _index(cards))
        written += new
        removed += gone
    except (OSError, ValueError) as exc:
        log.warning("人物索引不可写 类型=%s", type(exc).__name__)
    return written, removed


class Library:
    """Only one background writer. Finish a started snapshot before shutdown."""

    def __init__(self, cfg: Settings, portraits: Portraits):
        self.cfg, self.portraits = cfg, portraits
        self.stop = asyncio.Event()
        self.task: asyncio.Task | None = None

    async def hints(self, peer: Peer) -> str:
        cfg = self.cfg
        if not cfg.memory.enabled or not permitted(cfg, peer):
            return ""
        ident = self.portraits.person_id(peer)
        if not ident:
            return ""
        local_names = bool(peer.group and cfg.history.cross_group_profiles)
        result = await asyncio.to_thread(
            memory_files.notes,
            cfg.home,
            ident,
            not peer.group,
            cfg.memory.recall_chars,
            local_names,
        )
        if not permitted(cfg, peer) or self.portraits.person_id(peer) != ident:
            return ""
        return result

    def start(self):
        if not self.task:
            self.task = asyncio.create_task(self._run(), name="kasumi-local-memory")

    async def _run(self):
        offset = examined = old = periods = 0
        due = 0.0
        while not self.stop.is_set():
            delay = 60.0
            try:
                cfg = self.cfg.model_copy(deep=True)
                progress = await asyncio.to_thread(chronicle.step, cfg, offset)
                working = bool(progress.examined or progress.periods)
                if working:
                    examined += progress.examined
                    periods += progress.periods
                    old += progress.old
                    offset += 1
                    delay = 0.06
                if time.monotonic() >= due or ((examined or periods) and not working):
                    count, removed = await asyncio.to_thread(refresh, cfg)
                    due = time.monotonic() + 60
                    if count or removed or examined or periods:
                        log.info(
                            "本地记忆档案 扫描=%d 含导入=%d 汇总时段=%d 更新=%d 撤销=%d",
                            examined,
                            old,
                            periods,
                            count,
                            removed,
                        )
                    examined = old = periods = 0
            except sqlite3.OperationalError as exc:
                delay = 2.0
                log.debug("本地记忆档案稍后重试 类型=%s", type(exc).__name__)
            except Exception as exc:
                delay = 60.0
                log.warning("本地记忆档案刷新失败 类型=%s", type(exc).__name__)
            try:
                await asyncio.wait_for(self.stop.wait(), delay)
            except TimeoutError:
                pass

    async def close(self):
        self.stop.set()
        if self.task:
            await self.task
            self.task = None
