"""Offline, read-only review of the same evidence the bot can use at runtime.

Run from the Kasumi working directory. Never start a model client, repeat
paid work, change source records or write a second transcript into the report.
"""

import argparse
import json
import sqlite3
import tempfile
import time
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from kasumi.companion import depth, feedback, ideas, rooms, store
from kasumi.config import Settings, load
from kasumi.core.budget import BEIJING
from kasumi.core.conversation import Peer
from kasumi.management import attribution, chronicle, memory_files, narrative, observations
from kasumi.management.authorship import TENTATIVE, indirect, outer_text, personal_text
from kasumi.management.evidence import safe_text
from kasumi.management.portraits import Portraits
from kasumi.management.records import valid


def _scope(cfg: Settings) -> tuple:
    return (
        cfg.qq.app_id,
        tuple(chronicle.targets(cfg)),
        tuple(sorted(rooms(cfg))),
        tuple(sorted(cfg.access.ignored_users)),
        tuple(sorted(cfg.access.owners)),
    )


@dataclass(repr=False)
class Review:
    scope: tuple
    counts: Counter[str] = field(default_factory=Counter)
    reasons: Counter[str] = field(default_factory=Counter)
    changes: list[tuple[str, str, tuple[int, ...]]] = field(default_factory=list)
    timestamp: int = field(default_factory=lambda: int(time.time()))
    through: int = 0

    def document(self) -> str:
        stamp = datetime.fromtimestamp(self.timestamp, BEIJING).strftime("%Y-%m-%d %H:%M:%S")
        c = self.counts
        lines = [
            "# 本地记忆复核",
            "",
            f"北京时间 {stamp}，共 {c['rooms']} 个获准聊天，快照到 #{self.through}。",
            "这里只记核对结果和本机编号。原话、费用、人工备注都不改动。",
            "",
            f"- 可见记录 {c['messages']} 条，其中导入 {c['imports']} 条。",
            f"- 分聊天画像 {c['portraits']} 份，自述 {c['facts']} 条，其中 {c['excluded_facts']} 条不再作为依据。",
            f"- 整理记录 {c['notes']} 条，关联原话 {c['sources']} 次，保留 {c['retained_notes']} 条，"
            f"排除 {c['excluded_notes']} 条，保留的记录中有 {c['rewritten']} 条改用具体说法。",
            f"- 人工补充 {c['materials']} 条，始终按转述处理。",
            f"- Kasumi 的往来 {c['turns']} 次，复盘 {c['reviews']} 次，反思 {c['findings']} 条，"
            f"前后对照 {c['depth']} 条，反馈 {c['feedback']} 条，想法 {c['ideas']} 条。",
            f"- 本地索引 {c['signals']} 条，分期统计 {c['digests']} 项。",
            "",
            "## 原话为什么不能单独证明个人偏好",
            "",
            "以下也包括从未写进画像的普通发言。提问、转述、复读和玩笑仍是当时对话的一部分。",
            "",
            *(f"- {reason} {count} 条" for reason, count in self.reasons.most_common()),
            "",
            "## 有变化或需要回看的记录",
            "",
        ]
        for category, reason, refs in self.changes:
            labels = " ".join(f"#{n}" for n in refs)
            lines.append(f"- {category} · {reason} · {labels}")
        return "\n".join(lines) + "\n"


def _evidence(db, cfg, target, review):
    bot, _, _, ignored, _ = review.scope
    ignored = frozenset(ignored)
    group = target[2:] if target.startswith("g:") else None
    c = review.counts
    # Retain verdicts only for rows backing an actual memory. The raw text
    # and the rest of the archive are processed in a streaming pass.
    support = {
        n
        for (n,) in db.execute(
            """SELECT s.n FROM memory_support s JOIN memory_versions v ON v.id=s.note
        WHERE v.bot=? AND v.room=?""",
            (bot, target),
        )
    }
    flags = {}
    tentative = set()
    directory = Portraits(db, cfg.history, cfg.access, bot, reader=True)
    profiles = []
    for uid, body in db.execute(
        "SELECT uid,body FROM qq_portraits WHERE bot=? AND grp=?", (bot, group or "")
    ):
        if not group and target[2:] != uid:
            continue
        peer = Peer(bot, uid, group)
        if not directory.enabled(peer):
            continue
        facts = json.loads(body).get("facts", {})
        profiles.append((peer, facts))
        support.update(n for _, n, _ in facts.values())
    for n, user, key, stamp, raw, kind, author in db.execute(
        """SELECT h.n,h.sender,h.peer,h.stamp,h.body,m.kind,s.author
        FROM qq_history h JOIN qq_history_meta m USING(n)
        LEFT JOIN memory_signals s ON s.n=h.n AND s.bot=h.bot AND s.room=h.room
        WHERE h.bot=? AND h.room=? AND m.hidden=0 ORDER BY h.n""",
        (bot, target),
    ):
        if user in ignored or key.rsplit(":", 1)[-1] in ignored:
            continue
        review.through = max(review.through, n)
        c["messages"] += 1
        c["imports"] += int(kind in ("import", "import_bot"))
        c["import_users"] += int(kind == "import")
        if author is not None:
            c["signals"] += 1
            if author != user:
                review.changes.append(("索引待复查", "发言者不符", (n,)))
        if kind not in ("ambient", "message", "import"):
            c["nonpersonal"] += 1
            continue
        text = outer_text(raw)
        if (
            not valid(user)
            or Peer(bot, user, group).key != key
            or (not group and user != target[2:])
        ):
            reason = "发言者不明确"
        elif not safe_text(raw):
            reason = "无可用正文或内容不适用"
        else:
            reason = attribution.check(
                db, bot, target, n, user, stamp, raw, ignored=ignored, thorough=True
            )
            if not reason and not personal_text(text):
                reason = "引用或转述" if indirect(text) else "提问或语气不明"
        if reason:
            review.reasons[reason] += 1
            if n in support:
                flags[n] = reason
        else:
            c["eligible"] += 1
            if n in support and TENTATIVE.search(text):
                tentative.add(n)
    for peer, facts in profiles:
        c["portraits"] += 1
        person = directory._get(peer)
        directory._verify(peer, person)
        for k, (_, n, _) in facts.items():
            c["facts"] += 1
            if k not in person.facts:
                c["excluded_facts"] += 1
                why = "原话仍有保留，不当作确定的自述" if n in tentative else "原文或归属无法核实"
                review.changes.append(("自述排除", flags.get(n, why), (n,)))
    return flags


def _notes(db, cfg, target, review, flags):
    bot, _, _, ignored, owners = review.scope
    c = review.counts
    peer = Peer(bot, "review", target[2:]) if target.startswith("g:") else Peer(bot, target[2:])
    rows = db.execute(
        """SELECT v.id,group_concat(s.n) FROM memory_versions v
        LEFT JOIN memory_support s ON s.note=v.id WHERE v.bot=? AND v.room=? GROUP BY v.id""",
        (bot, target),
    ).fetchall()
    exclusions = {}
    kept = (
        {
            v.id: v
            for v in observations.versions(
                db,
                peer,
                attribution.END,
                frozenset(ignored),
                history=True,
                limit=len(rows),
                exclusions=exclusions,
            )
        }
        if rows
        else {}
    )
    for key, ids in rows:
        refs = tuple(sorted(map(int, ids.split(",")))) if ids else ()
        c["notes"] += 1
        c["sources"] += len(refs)
        if key not in kept:
            c["excluded_notes"] += 1
            reason = next(
                (flags[n] for n in refs if n in flags),
                exclusions.get(key, "来源为空或不在可用范围内"),
            )
            review.changes.append((f"整理 {key} 排除", reason, refs))
        else:
            c["retained_notes"] += 1
            v = kept[key]
            if v.scene or v.wording != v.detail:
                c["rewritten"] += 1
                reason = (
                    "保留具体经过，去掉推断"
                    if v.occasion or narrative.ANALYSIS.search(v.detail)
                    else "按发言日期回看"
                )
                review.changes.append((f"整理 {key} 改写", reason, refs))
    for n, owner, uid, sender, hidden, original, other, removed in db.execute(
        """SELECT p.n,p.owner,p.target,h.sender,m.hidden,p.original,o.sender,x.hidden
        FROM profile_materials p LEFT JOIN qq_history h ON h.n=p.n AND h.bot=p.bot AND h.room=p.room
        LEFT JOIN qq_history_meta m ON m.n=p.n
        LEFT JOIN qq_history o ON o.n=p.original AND o.bot=p.bot AND o.room=p.room
        LEFT JOIN qq_history_meta x ON x.n=p.original WHERE p.bot=? AND p.room=?""",
        (bot, target),
    ):
        c["materials"] += 1
        if (
            owner not in owners
            or owner != sender
            or hidden != 0
            or {uid, owner, other}.intersection(ignored)
            or (original and (removed != 0 or not other))
        ):
            review.changes.append(("转述待复查", "授权或来源失效", (n,)))
    for uid, body in db.execute(
        "SELECT author,data FROM memory_digests WHERE bot=? AND room=?", (bot, target)
    ):
        if uid in ignored:
            continue
        c["digests"] += 1
        for rank in json.loads(body)[3].values():
            n = rank[-1]
            if not db.execute(
                """SELECT 1 FROM memory_signals s JOIN qq_history h USING(n)
                JOIN qq_history_meta m USING(n) WHERE s.n=? AND s.bot=? AND s.room=? AND s.author=?
                AND h.bot=s.bot AND h.room=s.room AND h.sender=s.author AND m.hidden=0""",
                (n, bot, target, uid),
            ).fetchone():
                review.changes.append(("分期统计待复查", "抽样来源不符", (n,)))


def _reflections(db, cfg, target, report):
    c = report.counts
    turns = {t.reply: t for t in store.read(db, cfg, target, "1", ())}
    for row in db.execute(
        """SELECT t.reply,r.state,f.excerpt,f.lesson,f.support,
        d.reason,d.prior,d.earlier,s.support,s.quote,s.effect,s.lesson,
        i.peer,i.thought,i.prior,i.seed FROM companion_turns t
        LEFT JOIN companion_reviews r USING(reply)
        LEFT JOIN companion_findings f USING(reply)
        LEFT JOIN companion_depth d USING(reply)
        LEFT JOIN companion_signals s USING(reply)
        LEFT JOIN companion_ideas i USING(reply)
        WHERE t.bot=? AND t.room=?""",
        (cfg.qq.app_id, target),
    ):
        (
            n,
            state,
            excerpt,
            lesson,
            support,
            reason,
            prior,
            earlier,
            signal,
            quote,
            effect,
            key,
            peer,
            thought,
            base,
            seed,
        ) = row
        c["turns"] += 1
        c["reviews"] += int(state is not None)
        c["findings"] += int(excerpt is not None)
        c["depth"] += int(reason is not None)
        c["feedback"] += int(signal is not None)
        c["ideas"] += int(thought is not None)
        t = turns.get(n)
        if not t:
            report.changes.append(("往来待复查", "来源已不可用", (n,)))
            continue
        if excerpt and (
            excerpt not in t.said
            or lesson not in {"none", *feedback.LESSONS}
            or (support and support not in {t.cause, t.reply, signal})
        ):
            report.changes.append(("反思待复查", "摘录或来源不符", (n,)))
        if (reason and not depth.span(reason, t.said)) or (
            prior
            and (
                prior not in turns
                or prior >= n
                or t.peer != turns[prior].peer
                or not depth.span(earlier, turns[prior].said)
            )
        ):
            report.changes.append(("前后对照待复查", "前文或理由不符", (n,)))
        if signal:
            proof = feedback.Evidence(
                source="heard" if signal == t.cause else "feedback", quote=quote, effect=effect
            )
            if feedback.validate(proof, key, t, t.heard, feedback.reactions(db, t)) != signal:
                report.changes.append(("反馈待复查", "最近的直接反馈已变化", (n, signal)))
        if thought and (
            peer != t.peer.key
            or not ideas.safe(thought)
            or not seed
            or (base and (base not in turns or t.peer != turns[base].peer or base >= n))
        ):
            report.changes.append(("想法待复查", "依据、范围或内容不符", (n,)))


def review(db: sqlite3.Connection, cfg: Settings) -> Review:
    report = Review(_scope(cfg))
    for target in report.scope[1]:
        report.counts["rooms"] += 1
        flags = _evidence(db, cfg, target, report)
        _notes(db, cfg, target, report, flags)
        if target in report.scope[2]:
            _reflections(db, cfg, target, report)
    return report


def scan(cfg: Settings) -> Review:
    if not chronicle.targets(cfg):
        return Review(_scope(cfg))
    # The live bot may use SQLite's rollback journal. Hold its read lock for
    # only one backup step at a time, not the whole history/attribution scan.
    with tempfile.TemporaryDirectory(dir=cfg.home, prefix=".review-") as folder:
        path = Path(folder) / "snapshot.sqlite"
        path.touch(mode=0o600)
        with closing(sqlite3.connect(path)) as snapshot:
            with closing(
                sqlite3.connect(cfg.database.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
            ) as src:
                src.execute("PRAGMA query_only=ON")
                src.backup(snapshot, pages=256, sleep=0.02)
            snapshot.execute("PRAGMA query_only=ON")
            if snapshot.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise ValueError("归档快照未通过检查")
            return review(snapshot, cfg)


def publish(cfg: Settings, report: Review) -> Path:
    if not report.counts["rooms"] or report.scope != _scope(cfg):
        raise ValueError("未授权或复核期间权限已变更")
    name = "REVIEW.md"
    marker = memory_files._marker(cfg.qq.app_id)
    body = report.document()
    limit = 16 * 1024 * 1024
    with memory_files._folder(cfg.home, "people", create=True) as fd:
        if not memory_files._publish(fd, name, marker, body, limit=limit):
            if memory_files._read(fd, name, limit) != marker + body.encode():
                raise ValueError("保留已有手写文档")
    return cfg.home / "memory" / "people" / name


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="在本机只读核对已授权的聊天、画像、整理记录和反思")
    parser.add_argument("--report", action="store_true", help="另存仅含编号及处理原因的 REVIEW.md")
    args = parser.parse_args()
    result = scan(load())
    print(result.document().split("## 有变化")[0].strip())
    if args.report:
        print(publish(load(), result))
