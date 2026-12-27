"""A QQ author can approve one immutable request. No model can approve a change."""

import hashlib
import logging
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from kasumi.config import ConfigError, Settings, load
from kasumi.core.commands import DENIED, DENIED_NOTICE, direct_text, parse_incoming
from kasumi.core.conversation import Channel, Message, Peer
from kasumi.notice import Ticket
from kasumi.release import Failure
from kasumi.tools.repository import SENSITIVE

if TYPE_CHECKING:
    from kasumi.service import Restart

log = logging.getLogger(__name__)
HELP = (
    "发送「改代码：具体需求」或 /a code request 需求。\n"
    "主人直接提出就开始，其他人的需求须在 24 小时内获批。\n"
    "查看改码 编号 · 改码列表 · 批准改码 编号 · 拒绝改码 编号"
)
STATES = {
    "pending": "待审批",
    "rejected": "已拒绝",
    "approved": "已授权",
    "running": "正在处理",
    "failed": "未完成",
    "live": "已上线",
    "expired": "已过期",
    "interrupted": "处理已中断，请核实本地版本",
}
ID = re.compile(r"#?([a-f0-9]{10})", re.I)


def authorized(peer: Peer, settings: Settings) -> bool:
    return bool(
        settings.service.self_edit
        and peer.bot != "terminal"
        and peer.bot == settings.qq.app_id
        and peer.user in settings.access.owners
        and peer.allowed(settings.access)
    )


@dataclass(frozen=True, repr=False)
class Approval:
    task: str
    direct: bool


class Book:
    def __init__(self, db: sqlite3.Connection, bot: str):
        self.db, self.bot = db, bot
        db.executescript("""
            CREATE TABLE IF NOT EXISTS code_requests(
                id TEXT PRIMARY KEY, bot TEXT NOT NULL, author TEXT NOT NULL, room TEXT NOT NULL,
                mid TEXT NOT NULL, task TEXT NOT NULL, created INTEGER NOT NULL,
                state TEXT NOT NULL, reviewer TEXT, review_room TEXT, review_mid TEXT,
                reviewed INTEGER, result TEXT NOT NULL DEFAULT '',
                UNIQUE(bot, author, room, mid), UNIQUE(bot, reviewer, review_room, review_mid)
            );
            CREATE INDEX IF NOT EXISTS code_pending ON code_requests(bot,state,created);
            CREATE TABLE IF NOT EXISTS code_files(
                bot TEXT NOT NULL, path TEXT NOT NULL, digest TEXT NOT NULL,
                PRIMARY KEY(bot,path)
            );
        """)

    def clean(self, now: int):
        with self.db:
            self.db.execute(
                "UPDATE code_requests SET state='expired' WHERE bot=? AND state='pending' AND created<=?",
                (self.bot, now - 86400),
            )
            self.db.execute(
                "UPDATE code_requests SET state='interrupted' WHERE bot=? "
                "AND ((state='approved' AND reviewed<?) OR (state='running' AND reviewed<?))",
                (self.bot, now - 90, now - 900),
            )
            self.db.execute(
                "DELETE FROM code_requests WHERE bot=? AND created<?", (self.bot, now - 30 * 86400)
            )

    def add(self, msg: Message, task: str, *, owner: bool) -> str:
        ref = secrets.token_hex(5)
        now = int(time.time())
        if not owner:
            total, mine = self.db.execute(
                "SELECT COUNT(*),COUNT(CASE WHEN author=? THEN 1 END) FROM code_requests "
                "WHERE bot=? AND state='pending'",
                (msg.peer.user, self.bot),
            ).fetchone()
            if total >= 40 or mine >= 3:
                raise ValueError("待审批的需求较多，请等已有需求处理后再提交。")
        with self.db:
            row = self.db.execute(
                "INSERT OR IGNORE INTO code_requests(id,bot,author,room,mid,task,created,state)"
                " VALUES(?,?,?,?,?,?,?,'pending')",
                (ref, self.bot, msg.peer.user, msg.peer.group or "", msg.id, task, now),
            )
            if not row.rowcount:
                raise ValueError("已收到过这条消息。")
        return ref

    def pending(self, peer: Peer, page: int) -> str:
        room = peer.group or ""
        rows = self.db.execute(
            "SELECT id,task FROM code_requests WHERE bot=? AND state='pending' "
            "AND (?='' OR room=?) ORDER BY created,id LIMIT 6 OFFSET ?",
            (self.bot, room, room, (page - 1) * 5),
        ).fetchall()
        if not rows:
            return "这一页没有待审批的改码需求。"
        lines = [f"#{k} · {body[:64]}{'…' if len(body) > 64 else ''}" for k, body in rows[:5]]
        if len(rows) > 5:
            lines.append(f"下一页 /a code list {page + 1}")
        return "\n".join(lines)

    def show(self, peer: Peer, ref: str, owner: bool) -> str:
        row = self.db.execute(
            "SELECT author,room,task,state,result FROM code_requests WHERE id=? AND bot=?",
            (ref, self.bot),
        ).fetchone()
        if (
            not row
            or (peer.group and row[1] != peer.group)
            or (not owner and (peer.user, peer.group or "") != row[:2])
        ):
            return "找不到可以查看的需求。"
        _, _, task, state, result = row
        return f"改码 #{ref} · {STATES[state]}\n{task}" + (f"\n{result}" if result else "")

    def decide(self, msg: Message, ref: str, approve: bool, settings: Settings) -> bool:
        if not authorized(msg.peer, settings) or msg.peer.bot != self.bot:
            return False
        now, room = int(time.time()), msg.peer.group or ""
        with self.db:
            return bool(
                self.db.execute(
                    "UPDATE OR IGNORE code_requests SET state=?,reviewer=?,review_room=?,review_mid=?,reviewed=? "
                    "WHERE bot=? AND id=? AND state='pending' AND created>? AND (?='' OR room=?)",
                    (
                        "approved" if approve else "rejected",
                        msg.peer.user,
                        room,
                        msg.id,
                        now,
                        self.bot,
                        ref,
                        now - 86400,
                        room,
                        room,
                    ),
                ).rowcount
            )

    def claim(self, ticket: Ticket, settings: Settings) -> Approval:
        """The release process has to consume a real decision for this exact sender and message."""
        if (
            not ticket.change
            or not authorized(ticket.peer, settings)
            or ticket.peer.bot != self.bot
        ):
            raise Failure("改码未授权。")
        now = int(time.time())
        with self.db:
            row = self.db.execute(
                "UPDATE code_requests SET state='running' WHERE bot=? AND id=? AND state='approved' "
                "AND reviewer=? AND review_room=? AND review_mid=? AND reviewed BETWEEN ? AND ? "
                "AND (review_room='' OR room=review_room) "
                "RETURNING task, author=reviewer AND room=review_room AND mid=review_mid",
                (
                    self.bot,
                    ticket.change,
                    ticket.peer.user,
                    ticket.peer.group or "",
                    ticket.mid,
                    now - 90,
                    now,
                ),
            ).fetchone()
            if not row:
                raise Failure("改码授权无效、过期或已使用。")
        return Approval(row[0], bool(row[1]))

    def finish(self, ref: str, result: str, *, files: dict[str, bytes] | None = None):
        with self.db:
            if files:
                self.db.executemany(
                    "INSERT OR REPLACE INTO code_files VALUES(?,?,?)",
                    (
                        (self.bot, name, hashlib.sha256(data).hexdigest())
                        for name, data in files.items()
                    ),
                )
            self.db.execute(
                "UPDATE code_requests SET state=?, result=? WHERE id=? AND bot=? AND state IN ('approved','running')",
                ("live" if files else "failed", result, ref, self.bot),
            )

    def managed(self) -> dict[str, str]:
        return dict(self.db.execute("SELECT path,digest FROM code_files WHERE bot=?", (self.bot,)))


class Review:
    def __init__(self, settings: Settings, db: sqlite3.Connection, config: Path | None):
        self.settings, self.config = settings, config
        self.book = Book(db, settings.qq.app_id)

    async def handle(self, message: Message, channel: Channel, restart: "Restart | None"):
        try:
            reply = await self._handle(message, channel, restart)
        except (ConfigError, OSError, sqlite3.Error):
            log.warning("改码权限或记录检查失败 %s", message.log_id)
            reply = "改码检查未通过，请核对本地配置和状态。"
        if reply:
            await channel.send(replace(message, markdown=False), [reply])

    async def _handle(self, msg: Message, channel: Channel, restart: "Restart | None") -> str:
        peer = msg.peer
        now = int(time.time())
        if (
            not direct_text(msg)
            or not msg.text.strip().isprintable()
            or msg.seq != 1
            or peer.bot == "terminal"
            or msg.sent_at is not None
            and not -30 <= now - msg.sent_at <= 240
        ):
            return "请直接发送一条新的文字指令。"
        current = load(self.config)
        for cfg in (self.settings, current):
            if (
                not cfg.service.self_edit
                or not cfg.access.owners
                or peer.bot != cfg.qq.app_id
                or not peer.allowed(cfg.access)
                or cfg.home.resolve() != self.settings.home.resolve()
                or cfg.database.resolve() != self.settings.database.resolve()
            ):
                return "当前没有开启改码。"
        owner = authorized(peer, self.settings) and authorized(peer, current)
        cmd = parse_incoming(msg, owner=owner)
        if cmd == DENIED:
            return DENIED_NOTICE
        if not cmd or cmd.name != "code":
            return ""
        self.book.clean(now)
        parts = cmd.argument.split(maxsplit=1)
        if not parts or parts[0].lower() == "help":
            return HELP
        action = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        if action == "list":
            if not owner:
                return "待审批列表仅供授权人查看。"
            if arg and not re.fullmatch(r"[1-9][0-9]?", arg):
                return HELP
            return self.book.pending(peer, int(arg or 1))
        if action in {"show", "approve", "reject"}:
            match = ID.fullmatch(arg)
            if not match:
                return "请给出完整的 10 位改码编号。"
            ref = match[1].lower()
            if action == "show":
                return self.book.show(peer, ref, owner)
            if not owner:
                return "只有主人可以审批改码。"
            if action == "reject":
                if self.book.decide(msg, ref, False, current):
                    return f"已拒绝改码 #{ref}。"
                return "找不到可审批的需求，可能已经处理或过期。"
        elif action != "request":
            return HELP
        if not restart or not restart.handoff:
            return "需要从源码目录用 kasumi up 启动才能自动改码。"
        if owner and (
            restart.pending or restart.requested or (restart.job and restart.job.poll() is None)
        ):
            return "正在发布，请稍后再试。"
        if action == "request":
            if not arg or len(arg) > 600 or not arg.isprintable():
                return "请用一行文字写清改动需求，最多 600 字。"
            if SENSITIVE.search(arg):
                return "需求中可能含有凭证，请去掉后重新提交。"
            try:
                ref = self.book.add(msg, arg, owner=owner)
            except ValueError as exc:
                return str(exc)
            if not owner:
                return f"改码 #{ref} 已登记，等待主人在 24 小时内发「批准改码 {ref}」。可发「查看改码 {ref}」查进度。"
        if not self.book.decide(msg, ref, True, current):
            return "找不到可审批的需求，可能已经处理或过期。"
        log.info("改码 #%s 已获授权 %s", ref, msg.log_id)
        sent = False
        try:
            sent = await restart.request(channel, msg, change=ref)
        finally:
            if not sent:
                self.book.finish(ref, "发布前检查或消息确认失败。")
        return ""
