"""Public task references and local, submitter-only inspection of a group handoff."""

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from kasumi.core.budget import BEIJING
from kasumi.core.conversation import Peer
from kasumi.management.records import short
from kasumi.runtime.pricing import USD

if TYPE_CHECKING:
    from kasumi.management.materials import Packet

COMMAND = re.compile(
    r"(status|forget)\s+(?:[#＃]\s*)?([0-9]{8}-[a-f0-9]{8}|[0-9]{1,18})(?:\s+page=([1-9][0-9]{0,2}))?",
    re.I,
)
STATUS = {
    "queued": "已提交，待整理",
    "running": "已交给整理模型，结果尚未确认",
    "done": "已整理 · 转述待核实",
    "empty": "没有提取到可靠的补充，未写入画像",
    "failed": "整理未完成，未写入画像",
}
_FOCUS = {"general": "综合", "style": "表达和用语", "interests": "兴趣和话题"}


def code(stamp: int, mid: bytes) -> str:
    """mid is the SHA-256 of the submission's QQ message ID, never of its text."""
    return f"{datetime.fromtimestamp(stamp, BEIJING):%Y%m%d}-{mid[:4].hex()}"


def query_hint(reference: str) -> str:
    return f"群里先点选 @Kasumi，私聊可查详情。\n/a profile status {reference}"


@dataclass(frozen=True, repr=False)
class Task:
    n: int
    room: str
    owner: str
    target: str
    state: str
    stamp: int
    mid: bytes
    original: int | None
    fingerprint: bytes

    @property
    def code(self) -> str:
        return code(self.stamp, self.mid)


def find(db: sqlite3.Connection, peer: Peer, ref: str) -> Task | None:
    """Filter by actual account and room before resolving even the old row numbers."""
    args = [peer.bot]
    if peer.group:
        scope = "p.room=? AND (p.owner=? OR p.target=?)"
        args.extend(("g:" + peer.group, peer.user, peer.user))
    else:
        scope = "p.owner=?"
        args.append(peer.user)
    if "-" in ref:
        day, sha = ref.split("-")
        try:
            start = int(datetime.strptime(day, "%Y%m%d").replace(tzinfo=BEIJING).timestamp())
        except (ValueError, OSError, OverflowError):
            return None
        # Start at the indexed message digest rather than scanning a whole
        # day's archive. The CROSS JOINs keep SQLite's lookup order stable.
        prefix = bytes.fromhex(sha)
        key = "r.mid BETWEEN ? AND ? AND h.stamp>=? AND h.stamp<?"
        args.extend((prefix, prefix.ljust(32, b"\xff"), start, start + 86400))
    else:
        key = "r.n=?"
        args.append(int(ref))
    rows = db.execute(
        f"""SELECT p.n,p.room,p.owner,p.target,p.status,h.stamp,r.mid,p.original,p.fingerprint
            FROM qq_history_refs r CROSS JOIN profile_materials p USING(n) CROSS JOIN qq_history h USING(n)
            WHERE p.bot=? AND h.bot=p.bot AND h.room=p.room AND h.sender=p.owner
            AND {scope} AND {key} LIMIT 2""",
        args,
    ).fetchall()
    if len(rows) > 1:
        raise ValueError("编号对应多份材料，请回到原群核对或使用旧数字编号。未做任何更改。")
    return Task(*rows[0]) if rows else None


def _time(stamp: int) -> str:
    return f"{datetime.fromtimestamp(stamp, BEIJING):%Y-%m-%d %H:%M:%S}"


def _label(name: str | None, uid: str) -> str:
    return f"{short(name, 48)}（{uid}）" if name and name != uid else uid


def _page(code: str, lines: list[str], page: int) -> str:
    """Fit a QQ command response without dropping any of the numbered evidence."""
    pages = [""]
    for line in lines:
        if len(pages[-1]) + len(line) + 1 > 1750:
            pages.append("")
        pages[-1] += line + "\n"
    if page > len(pages):
        return f"这份材料共 {len(pages)} 页。"
    heading = f"画像补充 {code}"
    if len(pages) > 1:
        heading += f" · 第 {page}/{len(pages)} 页"
    result = heading + "\n" + pages[page - 1].rstrip()
    if page < len(pages):
        result += f"\n下一页 /a profile status {code} page={page + 1}"
    return result


def details(db: sqlite3.Connection, task: Task, packet: "Packet", page: int) -> str:
    """Render only the revalidated observer input. Never read the raw quote as a fallback."""
    peer = packet.peer
    group = peer.group
    assert group
    focus, summary, evidence, sender = db.execute(
        """SELECT p.focus,p.summary,p.evidence,h.label FROM profile_materials p
           JOIN qq_history h USING(n) WHERE p.n=?""",
        (task.n,),
    ).fetchone()
    name = db.execute(
        "SELECT label FROM qq_names WHERE bot=? AND kind='group' AND oid=?",
        (peer.bot, group),
    ).fetchone()
    target = Peer(peer.bot, task.target, group)
    label = db.execute(
        """SELECT h.label FROM qq_history h JOIN qq_history_meta m USING(n)
           WHERE h.bot=? AND h.room=? AND h.peer=? AND h.sender=? AND h.n<? AND h.label<>h.sender
           AND m.hidden=0 AND m.kind IN ('ambient','message','import') ORDER BY h.n DESC LIMIT 1""",
        (peer.bot, task.room, target.key, target.user, task.n),
    ).fetchone()
    lines = [
        STATUS[task.state],
        f"提交时间　{_time(task.stamp)}（北京时间）",
        f"来源群　{_label(name and name[0], group)}",
        f"提交人　{_label(sender, task.owner)}",
        f"目标成员　{_label(label and label[0], task.target)}",
    ]
    aliases = db.execute("SELECT alias FROM profile_aliases WHERE n=? ORDER BY alias", (task.n,))
    if names := "、".join(alias for (alias,) in aliases):
        lines.append("已确认别名　" + names)
    if task.original:
        author, uid, stamp = db.execute(
            "SELECT label,sender,stamp FROM qq_history WHERE n=?", (task.original,)
        ).fetchone()
        lines.append(
            f"引用来源　原群归档 #{task.original} · {_label(author, uid)} · {_time(stamp)}"
        )
    else:
        lines.append("引用来源　随消息附带的引用或转发")
    lines.append("整理方向　" + _FOCUS[focus])
    charge = db.execute(
        """SELECT s.stamp,s.amount FROM memory_extra e JOIN memory_spend s ON e.charge=s.id
           WHERE e.bot=? AND s.bot=e.bot AND e.purpose=? AND e.batch='single'""",
        (peer.bot, f"profile-material-{task.n}"),
    ).fetchone()
    if charge:
        stamp, amount = charge
        kind = "预留" if task.state in ("running", "failed") else "估算"
        cost = f"{amount / USD:.9f}".rstrip("0").rstrip(".")
        lines.append(f"整理记账　{_time(stamp)} · {kind} ${cost}（仅后台整理）")
    else:
        lines.append("整理记账　暂无记录")
    if summary:
        lines.append("整理摘要　" + summary)
    support = set(json.loads(evidence or "[]"))
    size = sum(map(len, packet.lines))
    lines.append(f"整理材料共 {len(packet.lines)} 行、{size} 字符，★ 标出 {len(support)} 行依据")
    for i, text in enumerate(packet.lines, 1):
        lines.append(f"{'★ ' if i in support else ''}{i}. {text}")
    return _page(task.code, lines, page)
