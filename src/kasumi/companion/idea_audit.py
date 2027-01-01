"""Short-lived, owner-only receipts for discarded thoughts. Never a prompt source."""

import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from kasumi.companion import allowed, rooms, store
from kasumi.config import Settings
from kasumi.core.budget import BEIJING
from kasumi.core.conversation import Peer
from kasumi.management.archive import room
from kasumi.management.evidence import PRIVATE_TIES, REVIEW_EXCLUDE, SENSITIVE

if TYPE_CHECKING:
    from kasumi.companion.reflection import Example

_AGE = 30 * 86400
_SIZE = 4
_REASONS = {
    "format": "提议字段或长度不符合要求",
    "source_index": "批内编号无对应回复",
    "source_direct": "没有可核实的本人直接发言",
    "source_topic": "话题词不在对应原话中",
    "source_spark": "灵感摘录与原话不符",
    "source_connection": "缺少可核实的灵感或具体话题",
    "source_related_index": "关联编号无效，须指向批内较早的一次交流",
    "source_related_excerpt": "关联摘录与原话不符",
    "source_related": "另一处来源不属于可用的同一人直接交流",
    "source_unlinked": "引用了未关联的另一段讨论",
    "closed_request": "原话是拒绝或相处偏好",
    "closed_later": "后来明确结束了话题",
    "closed_quote": "引用原回复时明确拒绝或撤回",
    "closed_prior": "关联讨论已结束或撤回",
    "closed_preference": "当前相处偏好不允许重提",
    "feedback_required": "改进建议缺少已核实的反馈",
    "feedback_unverified": "改进建议没有对应最新反馈",
    "feedback_only": "该批只补读反馈",
    "duplicate": "批内编号重复或提议过多",
    "duplicate_copy": "照搬了已有原话",
    "duplicate_reply": "同一回复已处理或已有想法",
    "duplicate_text": "想法正文重复",
    "duplicate_topic": "该话题已有想法或已处理",
    "content_protected": "含敏感内容、控制字符或不可用的原文格式",
    "content_unsafe": "含操作要求、承诺或未经核实的断言",
    "content_generic": "只是泛泛接话或内容太短",
    "content_indirect": "混入了转述或引用",
    "content_end": "正文含结束或取消的表述",
    "content_voice": "没有表达自己的好奇或设想",
}


@dataclass(frozen=True, repr=False)
class Rejected:
    reason: str
    thought: str
    index: int
    related: tuple[int, ...] = ()


def install(db: sqlite3.Connection):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS companion_idea_audit(
            id INTEGER PRIMARY KEY, charge INTEGER NOT NULL REFERENCES memory_extra(charge) ON DELETE CASCADE,
            anchor INTEGER NOT NULL REFERENCES companion_turns(reply) ON DELETE CASCADE,
            reply INTEGER REFERENCES companion_turns(reply) ON DELETE CASCADE,
            related INTEGER REFERENCES companion_turns(reply) ON DELETE CASCADE,
            reason TEXT NOT NULL, thought TEXT NOT NULL, stamp INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS companion_audit_time ON companion_idea_audit(stamp);
        CREATE TABLE IF NOT EXISTS companion_audit_refs(
            audit INTEGER NOT NULL REFERENCES companion_idea_audit(id) ON DELETE CASCADE,
            n INTEGER NOT NULL REFERENCES qq_history(n) ON DELETE CASCADE,
            PRIMARY KEY(audit,n)
        );
        CREATE INDEX IF NOT EXISTS companion_audit_by_ref ON companion_audit_refs(n);
    """)
    for name, event in (
        ("hide", "AFTER UPDATE OF hidden,kind ON qq_history_meta"),
        ("meta", "BEFORE DELETE ON qq_history_meta"),
        ("delete", "BEFORE DELETE ON qq_history"),
        ("edit", "AFTER UPDATE OF bot,room,peer,sender,body,stamp,media ON qq_history"),
        ("refs", "AFTER UPDATE OF mid,idx,parent ON qq_history_refs"),
        ("detach", "BEFORE DELETE ON qq_history_refs"),
    ):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS companion_audit_{name} {event}
            BEGIN DELETE FROM companion_idea_audit WHERE id IN (
                SELECT audit FROM companion_audit_refs WHERE n=old.n); END""")


def prune(db: sqlite3.Connection, now: int):
    db.execute("DELETE FROM companion_idea_audit WHERE stamp<=?", (now - _AGE,))


def _text(raw: str) -> str:
    value = unicodedata.normalize("NFKC", raw)
    if (
        not raw.strip()
        or len(raw) > 120
        or any(unicodedata.category(c).startswith("C") for c in value)
        or any(r.search(value) for r in (SENSITIVE, PRIVATE_TIES, REVIEW_EXCLUDE))
        or re.search(r"[@<>]|(?:电话|手机|邮箱|微信|住址|地址|QQ号|私信|联系我)", value, re.I)
    ):
        return ""
    return raw


def save(
    db: sqlite3.Connection,
    charge: int,
    now: int,
    examples: list["Example"],
    rejects: list[Rejected],
):
    for rejected in rejects:
        if rejected.reason not in _REASONS:
            continue
        indices = range(1, len(examples) + 1)
        primary = examples[rejected.index - 1].turn if rejected.index in indices else None
        related = [k for k in rejected.related if k in indices and k != rejected.index]
        # A malformed ID is not evidence. Tie its visibility and deletion to
        # the entire one-person batch without attributing it to a specific turn.
        refs = set()
        for k in set([rejected.index, *related]) if primary else indices:
            x = examples[k - 1]
            refs.update((x.turn.reply, x.turn.cause))
            refs.update(r.n for r in x.replies)
            if x.prior:
                refs.add(x.prior.reply)
                refs.add(
                    db.execute(
                        "SELECT cause FROM companion_turns WHERE reply=?", (x.prior.reply,)
                    ).fetchone()[0]
                )
        reply = primary.reply if primary else None
        other = examples[related[0] - 1].turn.reply if related else None
        row = db.execute(
            """INSERT INTO companion_idea_audit(charge,anchor,reply,related,reason,thought,stamp)
                         VALUES(?,?,?,?,?,?,?)""",
            (
                charge,
                reply or examples[0].turn.reply,
                reply,
                other,
                rejected.reason,
                _text(rejected.thought),
                now,
            ),
        )
        db.executemany(
            "INSERT INTO companion_audit_refs VALUES(?,?)", ((row.lastrowid, n) for n in refs if n)
        )


def page(db: sqlite3.Connection, cfg: Settings, peer: Peer, arg: str, now: int) -> str:
    if (
        peer.group
        or peer.bot != cfg.qq.app_id
        or peer.user not in cfg.access.owners
        or not peer.allowed(cfg.access)
    ):
        return "仅主人本人私聊可查看。"
    if arg and not re.fullmatch("[1-9][0-9]{0,4}", arg):
        return "用法 /a memory companion audit [页码]"
    number = int(arg or "1")
    start = (number - 1) * _SIZE
    scopes = rooms(cfg)
    entries = []
    for stamp, charge, reply, cause, related, reason, thought, scope, key, old in db.execute(
        """SELECT a.stamp,a.charge,a.reply,t.cause,a.related,a.reason,a.thought,t.room,t.peer,t.historical
        FROM companion_idea_audit a JOIN companion_turns t ON t.reply=a.anchor
        JOIN memory_extra e ON e.charge=a.charge
        WHERE e.bot=? AND t.bot=e.bot AND a.stamp>? ORDER BY a.id DESC""",
        (peer.bot, now - _AGE),
    ):
        if scope not in scopes or (old and not cfg.companion.backfill_days):
            continue
        if scope != room(peer) and not scope.startswith("g:"):
            continue
        actor = Peer(
            peer.bot, key.rsplit(":", 1)[-1], scope[2:] if scope.startswith("g:") else None
        )
        if actor.key != key or not allowed(cfg, actor):
            continue
        date = datetime.fromtimestamp(stamp, BEIJING).strftime("%m-%d %H:%M")
        label = f"群 {store.room_id(peer.bot, scope)[:6]}" if actor.group else "本私聊"
        source = f"回复 #{reply}" if reply else "来源未核实"
        if reply and cause:
            source += f" · 原消息 #{cause}"
        if related:
            source += f" · 关联 #{related}"
        explanation = _REASONS.get(reason, "未通过检查")
        entries.append(
            f"{date} · {label} · 批次 {charge}\n{source}\n{explanation}\n「{thought or '正文已隐藏'}」"
        )
    if not entries:
        return "近 30 天没有可查看的想法过滤记录。"
    pages = (len(entries) + _SIZE - 1) // _SIZE
    if number > pages:
        return f"共 {pages} 页。用法 /a memory companion audit [页码]"
    body = "\n\n".join(entries[start : start + _SIZE])
    more = f"\n\n下一页 /a memory companion audit {number + 1}" if number < pages else ""
    return f"近 30 天过滤的想法 · {len(entries)} 条 · 第 {number}/{pages} 页\n\n{body}{more}"
