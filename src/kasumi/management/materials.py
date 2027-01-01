"""Owner-nominated group material. Never mix this with a member's self-reports."""

import hashlib
import re
import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING

from kasumi.core.commands import material_subject, material_target
from kasumi.core.conversation import Message, Peer
from kasumi.management import profile_receipts as receipts
from kasumi.management.archive import room
from kasumi.management.evidence import SENSITIVE, safe_text
from kasumi.management.history_assets import message_digest
from kasumi.management.records import valid

if TYPE_CHECKING:
    from kasumi.management.observations import Journal

FOCI = ("general", "style", "interests")
HEADER = re.compile(r"^\[第 \d+ 层 · 节点 \d+ · [^·\n]+ · [^\]\n]{0,48}\]\s*")
MARKS = re.compile(
    r"\[(?:未附正文|空消息|未解析的消息|转发消息|聊天记录|图片|文件|链接|视频|语音|引用消息)\]"
)


def install(db: sqlite3.Connection):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS profile_materials(
            n INTEGER PRIMARY KEY REFERENCES qq_history(n) ON DELETE CASCADE,
            original INTEGER REFERENCES qq_history(n) ON DELETE CASCADE,
            bot TEXT NOT NULL, room TEXT NOT NULL, owner TEXT NOT NULL, target TEXT NOT NULL,
            fingerprint BLOB NOT NULL, focus TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
            summary TEXT NOT NULL DEFAULT '', evidence TEXT NOT NULL DEFAULT '',
            UNIQUE(bot,room,target,fingerprint)
        );
        CREATE INDEX IF NOT EXISTS material_queue ON profile_materials(bot,status,n);
        CREATE TABLE IF NOT EXISTS profile_aliases(
            n INTEGER REFERENCES profile_materials(n) ON DELETE CASCADE,
            alias TEXT NOT NULL COLLATE NOCASE, PRIMARY KEY(n,alias)
        );
        CREATE TRIGGER IF NOT EXISTS forget_material AFTER UPDATE OF hidden ON qq_history_meta
        WHEN new.hidden=1 BEGIN
            DELETE FROM profile_materials WHERE n=old.n OR original=old.n;
        END;
    """)


def _visible(j: "Journal", peer: Peer, target: str) -> bool:
    from kasumi.management.observations import permitted

    cfg = j.cfg
    return bool(
        peer.group
        and permitted(cfg, peer)
        and peer.user in cfg.access.owners
        and cfg.history.profiles
        and (
            not target or (valid(target) and Peer(peer.bot, target, peer.group).allowed(cfg.access))
        )
    )


def authorized(j: "Journal", peer: Peer, target: str = "") -> bool:
    from kasumi.management.observer import _rooms

    return _visible(j, peer, target) and room(peer) in _rooms(j.cfg)


def aliases(db, peer: Peer, name: str, before: int, owners: frozenset[str], ignored) -> set[str]:
    """Only explicitly confirmed, room-local bindings. An alias confers no privileges."""
    if not owners or not peer.group:
        return set()
    return {
        uid
        for uid, owner, source in db.execute(
            """SELECT p.target,p.owner,o.sender FROM profile_aliases a JOIN profile_materials p USING(n)
               LEFT JOIN qq_history o ON o.n=p.original
               WHERE p.bot=? AND p.room=? AND p.n<? AND a.alias=?""",
            (peer.bot, room(peer), before, name),
        )
        if owner in owners and source not in ignored and uid not in ignored
    }


def _resolve(j: "Journal", msg: Message) -> str:
    peer = msg.peer
    name = msg.profile_target
    if msg.mentioned_users:
        if len(msg.mentioned_users) == 1 and name.startswith("@"):
            return msg.mentioned_users[0]
        raise ValueError("请只 @ 一位需要补充画像的群友。")
    if name == "我":
        return peer.user
    name = name.removeprefix("@")
    owners = frozenset(j.cfg.access.owners).difference(j.cfg.access.ignored_users)
    people = aliases(j.db, peer, name, msg.history_before, owners, j.cfg.access.ignored_users)
    people.update(
        uid
        for (uid,) in j.db.execute(
            """SELECT DISTINCT h.sender FROM qq_history h JOIN qq_history_meta m USING(n)
           WHERE h.bot=? AND h.room=? AND h.n<? AND h.sender<>h.label
           AND m.kind IN ('ambient','message') AND m.hidden=0 AND lower(h.label)=lower(?) LIMIT 2""",
            (peer.bot, room(peer), msg.history_before, name),
        )
    )
    if len(people) != 1:
        raise ValueError("我没法唯一确认是哪位群友，请引用原消息并直接 @ 那个人。")
    return people.pop()


@dataclass(frozen=True, repr=False)
class Packet:
    peer: Peer
    n: int
    original: int | None
    target: str
    lines: tuple[str, ...]
    code: str

    @property
    def fingerprint(self):
        return hashlib.sha256("\n".join(self.lines).encode()).digest()


def _excerpt(text: str) -> str:
    """For a single numbered quote collection, omit the compiler's intro and verdict."""
    lists = []
    for section in re.split(r"\r?\n[ \t]*\r?\n", text.strip()):
        lines = section.splitlines()
        if len(lines) >= 3 and all(re.match(r'^\s*\d{1,3}\D.*[“「『"]', line) for line in lines):
            lists.append(section)
    return lists[0] if len(lists) == 1 else text


def _lines(text: str, labels: set[str]) -> tuple[str, ...]:
    if len(text) > 32_000 or "[部分内容已截断" in text:
        raise ValueError("引用过长或已截断，请把材料分段提交。")
    masks = [x for x in sorted(labels, key=lambda x: (-len(x), x)) if len(x) >= 2]
    values = []
    for raw in _excerpt(text).splitlines():
        line = HEADER.sub("", raw.strip()).partition(" [附件 ")[0].partition("[语音转写]")[0]
        if line.startswith(("[分享卡片]", "[节点 ", "[附件", "[第 ")):
            continue
        line = MARKS.sub("", line).strip()
        if len(line) > 5600:
            raise ValueError("引用超过单次整理范围，请把材料分段提交。")
        for label in masks:
            line = re.sub(re.escape(label), "当事人", line, flags=re.I)
        if not line or SENSITIVE.search(line):
            continue
        if clean := safe_text(line, limit=5600):
            values.extend(clean[i : i + 360] for i in range(0, len(clean), 360))
    if not values:
        raise ValueError("这次没有读到可整理的引用文字，请引用有正文的消息再试。")
    if len(values) > 96 or sum(map(len, values)) > 5600:
        raise ValueError("引用超过单次整理范围，请把材料分段提交。")
    return tuple(values)


def read_packet(
    j: "Journal",
    peer: Peer,
    n: int,
    target: str,
    *,
    msg: Message | None = None,
    confirmed: tuple[str, ...] = (),
) -> Packet:
    """Fetch either the embedded quote or one uniquely linked visible original."""
    if not target or not authorized(j, peer, target):
        raise ValueError("当前聊天不能提交这份群内画像材料。")
    row = j.db.execute(
        """SELECT h.body,r.mid,r.parent,h.stamp FROM qq_history h JOIN qq_history_meta m USING(n)
           JOIN qq_history_refs r USING(n) WHERE h.n=? AND h.bot=? AND h.room=? AND h.peer=?
           AND h.sender=? AND m.kind='message' AND m.hidden=0
           AND NOT EXISTS(SELECT 1 FROM memory_fallback f WHERE f.n=h.n)""",
        (n, peer.bot, room(peer), peer.key, peer.user),
    ).fetchone()
    if not row:
        raise ValueError("找不到本群有效的提交记录。")
    body, mid, parent, stamp = row
    outer, _, quote = body.partition("\n[引用]\n")
    subject = material_subject(outer).removeprefix("@")
    if not mid or not subject:
        raise ValueError("请直接说明要把引用加入谁的画像。")
    if msg and (not mid or mid != message_digest(msg.id) or msg.text.strip() != outer.strip()):
        raise ValueError("请单独引用一条原消息提交。")
    original = None
    if parent:
        parents = j.db.execute(
            """SELECT h.n,h.sender,h.body,m.kind,m.hidden,f.n FROM qq_history_refs r
            JOIN qq_history h USING(n) JOIN qq_history_meta m USING(n)
            LEFT JOIN memory_fallback f USING(n)
            WHERE h.bot=? AND h.room=? AND r.idx=? AND h.n<? LIMIT 2""",
            (peer.bot, room(peer), parent, n),
        ).fetchall()
        if len(parents) > 1:
            raise ValueError("引用来源不唯一，请重新发送。")
        if parents:
            original, sender, raw, kind, hidden, blocked = parents[0]
            if (
                hidden
                or blocked
                or kind not in ("ambient", "message", "reply")
                or sender in j.cfg.access.ignored_users
            ):
                raise ValueError("引用来源已不可用于整理。")
            if not quote or not MARKS.sub("", HEADER.sub("", quote)).strip():
                quote = raw.partition("\n[引用]\n")[0]
    labels = {subject, *confirmed}
    labels.update(
        label
        for (label,) in j.db.execute(
            """SELECT DISTINCT label FROM qq_history WHERE bot=? AND room=? AND sender=?
           AND n<? AND label<>sender ORDER BY n DESC LIMIT 12""",
            (peer.bot, room(peer), target, n),
        )
    )
    labels.update(
        alias
        for alias, owner in j.db.execute(
            """SELECT a.alias,p.owner FROM profile_aliases a JOIN profile_materials p USING(n)
               WHERE p.bot=? AND p.room=? AND p.target=? AND p.n<=?""",
            (peer.bot, room(peer), target, n),
        )
        if owner in j.cfg.access.owners and owner not in j.cfg.access.ignored_users
    )
    return Packet(peer, n, original, target, _lines(quote, labels), receipts.code(stamp, mid))


def prepare(j: "Journal", msg: Message) -> Packet:
    if (
        not msg.profile_target
        or material_target(msg) != msg.profile_target
        or not authorized(j, msg.peer)
        or not msg.history_before
    ):
        raise ValueError("当前聊天没有提交画像补充的权限。")
    return read_packet(j, msg.peer, msg.history_before, _resolve(j, msg), msg=msg)


def prior_receipt(j: "Journal", p: Packet) -> str:
    prior = j.db.execute(
        """SELECT h.stamp,r.mid,p.status,p.owner FROM profile_materials p
           JOIN qq_history h USING(n) JOIN qq_history_refs r USING(n)
           WHERE p.bot=? AND p.room=? AND p.target=? AND p.fingerprint=?""",
        (p.peer.bot, room(p.peer), p.target, p.fingerprint),
    ).fetchone()
    if not prior:
        return ""
    stamp, mid, state, owner = prior
    if owner != p.peer.user:
        return "这份材料已由其他人登记，不会重复提交。"
    hint = receipts.query_hint(receipts.code(stamp, mid))
    return f"这份材料已登记 · {receipts.STATUS[state]}，不会重复提交。\n{hint}"


def enqueue(j: "Journal", packet: Packet, focus: str, *, confirmed: tuple[str, ...] = ()) -> str:
    """Idempotent for both SDK tool replay and reposts of the same material."""
    p = packet
    with j.db:
        j.db.execute("BEGIN IMMEDIATE")
        if focus not in FOCI or p != read_packet(j, p.peer, p.n, p.target, confirmed=confirmed):
            raise ValueError("材料或授权已变化，未提交。")
        result = j.db.execute(
            """INSERT INTO profile_materials(n,original,bot,room,owner,target,fingerprint,focus)
               VALUES(?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
            (
                p.n,
                p.original,
                p.peer.bot,
                room(p.peer),
                p.peer.user,
                p.target,
                p.fingerprint,
                focus,
            ),
        )
        if not result.rowcount:
            if prior := prior_receipt(j, p):
                return prior
            raise ValueError("该消息已处理。")
        j.db.executemany("INSERT INTO profile_aliases VALUES(?,?)", [(p.n, a) for a in confirmed])
    j.wake.set()
    return f"已提交给整理模型啦♪ 本群画像补充会标为转述待核实。\n{receipts.query_hint(p.code)}"


def _task_command(j: "Journal", peer: Peer, arg: str) -> str:
    missing = "找不到可查看的画像补充。"
    arg = arg.strip()
    can_inspect = peer.command_owner(j.cfg.qq.app_id, j.cfg.access) and peer.allowed(j.cfg.access)
    if listing := receipts.LIST.fullmatch(arg):
        if not can_inspect:
            return missing
        if peer.group:
            rooms = {room(peer)} if _visible(j, peer, "") else set()
        else:
            from kasumi.management.observer import _rooms

            rooms = {
                key
                for key in _rooms(j.cfg)
                if key.startswith("g:") and _visible(j, Peer(peer.bot, peer.user, key[2:]), "")
            }
        return receipts.submissions(
            j.db, peer, int(listing[1] or 1), rooms=rooms, ignored=set(j.cfg.access.ignored_users)
        )
    match = receipts.COMMAND.fullmatch(arg)
    if not match:
        if re.match(r"status\s+page=", arg, re.I):
            return "页码请用正整数，例如 /a profile status page=2。"
        if arg.lower().split(maxsplit=1)[:1] == ["status"]:
            return (
                "用 /a profile status 列出你提交的任务，/a profile status YYYYMMDD-SHA 查单项。"
                "也支持旧数字编号。群里请先点选 @Kasumi。"
            )
        return ""
    action, ref, page = match.groups()
    forget = action.lower() == "forget"
    if forget and page:
        return "撤销请只填一个编号，不要附加页码。"
    if not peer.group and forget:
        # A numeric source may belong to the caller's private self-reports.
        return "撤销群内补充请回到原群点选 @Kasumi。" if "-" in ref else ""
    if not can_inspect:
        # Internal removal of a speaker's own numeric source still belongs to
        # Portraits. Only the command parser admits slash commands from QQ.
        return "" if forget and ref.isdecimal() else missing
    try:
        item = receipts.find(j.db, peer, ref)
    except ValueError as exc:
        return str(exc)
    if not item:
        if forget:
            return "找不到可撤销的画像补充。" if "-" in ref else ""
        return missing
    if forget:
        with j.db:
            j.db.execute("DELETE FROM profile_materials WHERE n=?", (item.n,))
        if j.archive:
            j.archive.revision += 1
        return f"已撤销本群画像补充 {item.code}，原始聊天记录仍在。"
    origin = Peer(peer.bot, item.owner, item.room.removeprefix("g:"))
    if not _visible(j, origin, item.target):
        return missing
    if peer.group:
        return f"本群画像补充 {item.code} · {receipts.STATUS[item.state]}"
    # Private inspection requires the exact submitting account and the original
    # room's current access. Never expand aliases or trust a linked portrait.
    try:
        packet = read_packet(j, origin, item.n, item.target)
    except ValueError:
        return missing
    if packet.original != item.original or packet.fingerprint != item.fingerprint:
        return missing
    return receipts.details(j.db, item, packet, int(page or 1))


def profile(j: "Journal", peer: Peer, arg: str) -> str:
    """Expose pending and reported material only to the submitter or subject."""
    if arg and arg != "clear confirm":
        return _task_command(j, peer, arg)
    if not peer.group:
        return ""
    scope = (peer.bot, room(peer))
    if arg == "clear confirm":
        j.db.execute(
            "DELETE FROM profile_materials WHERE bot=? AND room=? AND (owner=? OR target=?)",
            (*scope, peer.user, peer.user),
        )
        return ""
    result = []
    for stamp, mid, owner, state, summary, source in j.db.execute(
        """SELECT h.stamp,r.mid,p.owner,p.status,p.summary,o.sender FROM profile_materials p
           JOIN qq_history h USING(n) JOIN qq_history_refs r USING(n)
           LEFT JOIN qq_history o ON o.n=p.original WHERE p.bot=? AND p.room=?
           AND p.target=? ORDER BY p.n DESC LIMIT 5""",
        (*scope, peer.user),
    ):
        if source not in j.cfg.access.ignored_users and _visible(
            j, Peer(peer.bot, owner, peer.group), peer.user
        ):
            line = f"本群补充 {receipts.code(stamp, mid)} · {receipts.STATUS[state]}"
            result.append(line + (" · " + summary if summary else ""))
    return "\n".join(result)
