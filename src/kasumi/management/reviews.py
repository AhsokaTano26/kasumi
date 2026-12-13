"""Manual by default. Match explicit verification answers, recheck before a single POST."""

import asyncio
import hashlib
import logging
import sqlite3
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from kasumi.channels.qq import QQClient, QQError
from kasumi.config import JoinRule, Management
from kasumi.management.records import Records, short, valid

log = logging.getLogger(__name__)
ACTIVE = ("待人工", "待执行", "待确认")


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Candidate:
    group: str
    member: str
    request: str
    name: str
    inviter: str
    answers: tuple[str, ...]
    warning: str
    approved: bool

    @property
    def ref(self):
        return digest(self.group + "\0" + self.request)[:12]

    @classmethod
    def parse(cls, group: str, data: dict):
        member = data.get("member_openid")
        rid = data.get("join_request_id")
        if (
            not valid(member)
            or not isinstance(rid, str)
            or not rid.strip()
            or len(rid) > 4096
            or data.get("group_openid", group) != group
        ):
            return None
        fields = data.get("verify_info")
        answers = []
        if isinstance(fields, dict):
            method = fields.get("method")
            if method == "verify_message":
                answers = [fields.get("verify_message")]
            elif method == "admin_review_qa" and isinstance(fields.get("review_qa_list"), list):
                answers = [
                    q.get("answer") if isinstance(q, dict) else None
                    for q in fields["review_qa_list"]
                ]
        warning = short(data.get("risk_tips"), 200)
        if data.get("risk_tips") and not warning:
            warning = "平台风险提示"
        if data.get("bot", False) is not False:
            warning = warning or "机器人账号"
        if (
            not answers
            or len(answers) > 20
            or not all(isinstance(v, str) and v.strip() and len(v) <= 512 for v in answers)
        ):
            answers = []
            warning = warning or "需人工核对验证信息"
        invited = data.get("invited_by")
        return cls(
            group,
            member,
            rid,
            short(data.get("username"), 40),
            invited if valid(invited) else "",
            tuple(short(v, 512) for v in answers),
            warning,
            "auto_approved" in data and data["auto_approved"] is not None,
        )

    def match(self, rules: list[JoinRule]) -> JoinRule | None:
        if self.warning or self.approved or not self.answers:
            return None
        values = [v.casefold() for v in self.answers]
        for rule in rules:
            if rule.group != self.group:
                continue
            terms = [k.casefold() for k in rule.keywords]
            hits = [any(k in answer for answer in values) for k in terms]
            if (
                rule.match == "exact"
                and any(k in values for k in terms)
                or rule.match == "any"
                and any(hits)
                or rule.match == "all"
                and all(hits)
            ):
                return rule
        return None


class Reviews:
    def __init__(
        self, opts: Management, records: Records, api: QQClient, alert: Callable[[str], None]
    ):
        self.opts = opts
        self.records = records
        self.db: sqlite3.Connection = records.db
        self.bot = records.bot
        self.api = api
        self.alert = alert
        self.lock = asyncio.Lock()
        self.stopping = asyncio.Event()
        self.next_sync: dict[str, float] = {}
        self.queries: deque[float] = deque()
        self.decisions: deque[float] = deque()
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS qq_joins(
                bot TEXT,ref TEXT,room TEXT,member TEXT,rid TEXT,username TEXT,inviter TEXT,
                answers TEXT,warning TEXT,status TEXT,rule TEXT,due INTEGER,created INTEGER,
                PRIMARY KEY(bot,ref),UNIQUE(bot,room,rid)
            );
            CREATE INDEX IF NOT EXISTS join_due ON qq_joins(bot,room,status,due);
        """)

    @property
    def enabled(self):
        return self.opts.enabled and bool(self.opts.review_groups)

    def event(self, kind: str, data: dict):
        group = data.get("group_openid")
        if not self.enabled or group not in self.opts.review_groups:
            return
        if kind == "GROUP_JOIN_REQUEST":
            if candidate := Candidate.parse(group, data):
                self.record(candidate)
        elif kind in {"GROUP_MEMBER_ADD", "GROUP_MEMBER_REMOVE"} and valid(
            member := data.get("member_openid")
        ):
            state = "已入群" if kind == "GROUP_MEMBER_ADD" else "已离群"
            with self.db:
                self.db.execute(
                    "UPDATE qq_joins SET status=? WHERE bot=? AND room=? AND member=? "
                    "AND status IN ('待人工','待执行','待确认')",
                    (state, self.bot, group, member),
                )
            self.records.event(
                f"{kind}:{group}:{member}:{data.get('timestamp')}", f"{state} · {group} · {member}"
            )
        elif kind == "GROUP_DEL_ROBOT":
            with self.db:
                self.db.execute(
                    "UPDATE qq_joins SET status='待人工' WHERE bot=? AND room=? AND status='待执行'",
                    (self.bot, group),
                )

    def record(self, c: Candidate):
        rule = c.match(self.opts.join_rules)
        fingerprint = digest(rule.model_dump_json()) if rule and rule.action != "hold" else ""
        state = "平台已通过" if c.approved else "待执行" if fingerprint else "待人工"
        now = int(time.time())
        answers = " / ".join(c.answers)[:900]
        with self.db:
            inserted = self.db.execute(
                "INSERT OR IGNORE INTO qq_joins VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    self.bot,
                    c.ref,
                    c.group,
                    c.member,
                    c.request,
                    c.name,
                    c.inviter,
                    answers,
                    c.warning,
                    state,
                    fingerprint,
                    now + (rule.delay_seconds if rule else 0),
                    now,
                ),
            ).rowcount
            if not inserted:
                # Duplicate events can make an automatic decision less permissive, never more.
                self.db.execute(
                    "UPDATE qq_joins SET warning=?,answers=?,status=CASE "
                    "WHEN ? THEN '平台已通过' WHEN status='待执行' AND (rule<>? OR answers<>? OR ?<>'') "
                    "THEN '待人工' ELSE status END WHERE bot=? AND ref=? AND room=? AND member=? AND rid=? "
                    "AND status IN ('待执行','待人工','待确认')",
                    (
                        c.warning,
                        answers,
                        c.approved,
                        fingerprint,
                        answers,
                        c.warning,
                        self.bot,
                        c.ref,
                        c.group,
                        c.member,
                        c.request,
                    ),
                )
        if inserted and not c.approved:
            self.alert(
                f"入群申请 {c.ref} · {c.group} · {c.name or c.member} · {state}\n/a qq review {c.ref}"
            )
        return bool(inserted)

    def lookup(self, ref: str):
        row = self.db.execute(
            "SELECT room,member,rid,status,rule,due FROM qq_joins WHERE bot=? AND ref=?",
            (self.bot, ref),
        ).fetchone()
        return row if row and row[0] in self.opts.review_groups else None

    def purge(self):
        # Preserve unresolved requests and ambiguous sends so that neither can
        # be re-imported as a fresh automatic decision after housekeeping.
        with self.db:
            self.db.execute(
                "DELETE FROM qq_joins WHERE bot=? AND created<? "
                "AND status NOT IN ('待执行','待人工','待确认')",
                (self.bot, int(time.time()) - 86400 * self.opts.keep_days),
            )

    def detail(self, ref: str) -> str:
        if not (row := self.lookup(ref)):
            return "未找到可管理的申请。"
        group, member, _, status, _, due = row
        name, inviter, answers, warning = self.db.execute(
            "SELECT username,inviter,answers,warning FROM qq_joins WHERE bot=? AND ref=?",
            (self.bot, ref),
        ).fetchone()
        when = time.strftime("%m-%d %H:%M:%S", time.localtime(due)) if status == "待执行" else ""
        return (
            f"申请 {ref} · {status} {when}\n群 {group} · {name} {member}\n邀请人 {inviter or '无'}\n"
            f"提示 {warning or '无'}\n验证内容（申请人提供）\n{answers[:640]}"
        )

    def pending(self, group: str, page: int) -> str:
        rows = self.db.execute(
            "SELECT ref,username,member,status,warning FROM qq_joins "
            "WHERE bot=? AND room=? AND status IN ('待执行','待人工','待确认') ORDER BY rowid DESC LIMIT 5 OFFSET ?",
            (self.bot, group, (page - 1) * 5),
        ).fetchall()
        return (
            "\n".join(
                f"{ref} · {state} · {name or member} {warning[:60]}"
                for ref, name, member, state, warning in rows
            )
            or "暂无待审申请。"
        )

    @staticmethod
    def budget(times: deque[float], limit: int) -> bool:
        now = time.monotonic()
        while times and times[0] <= now - 60:
            times.popleft()
        if len(times) >= limit:
            return False
        times.append(now)
        return True

    async def sync(self, group: str) -> tuple[dict[str, Candidate], bool]:
        if group not in self.opts.review_groups:
            raise ValueError("没有该群审核权限。")
        current = {}
        previous = self.db.execute(
            "SELECT ref,status FROM qq_joins WHERE bot=? AND room=? AND created<? "
            "AND status IN ('待人工','待确认')",
            (self.bot, group, int(time.time()) - 60),
        ).fetchall()
        cursor = ""
        visited = set()
        complete = False
        for _ in range(10):
            if not self.budget(self.queries, 30) or cursor in visited:
                break
            visited.add(cursor)
            data = await self.api.pending(group, cursor)
            rows = data.get("list")
            if not isinstance(rows, list) or len(rows) > 50:
                raise QQError("无效的申请列表")
            for row in rows:
                if not isinstance(row, dict) or not (c := Candidate.parse(group, row)):
                    raise QQError("无效的申请")
                self.record(c)
                current[c.ref] = c
            cursor = data.get("next_cursor", "")
            if not isinstance(cursor, str) or len(cursor) > 4096:
                raise QQError("无效的申请游标")
            if not cursor:
                complete = True
                break
        if complete:
            for ref, state in previous:
                if ref not in current:
                    self._change(ref, state, "已不在待审列表")
        return current, complete

    def _change(self, ref, old, new) -> bool:
        with self.db:
            return bool(
                self.db.execute(
                    "UPDATE qq_joins SET status=? WHERE bot=? AND ref=? AND status=?",
                    (new, self.bot, ref, old),
                ).rowcount
            )

    async def decide(
        self,
        ref: str,
        current: dict[str, Candidate],
        complete: bool,
        action: str = "",
        reason: str = "",
    ) -> str:
        row = self.lookup(ref)
        if not row or row[3] not in ACTIVE:
            return "申请已处理或不存在。"
        group, member, rid, state, fp, due = row
        candidate = current.get(ref)
        if not candidate:
            if complete:
                self._change(ref, state, "已不在待审列表")
            return "未在本次官方列表中核实该申请，未提交。"
        if (
            candidate.request != rid
            or candidate.member != member
            or candidate.group != group
            or candidate.approved
        ):
            return "申请信息有变，未提交。"
        if not action:
            if state != "待执行" or due > time.time():
                return "待人工确认或尚未到期。"
            rule = candidate.match(self.opts.join_rules)
            if not rule or rule.action == "hold" or fp != digest(rule.model_dump_json()):
                self._change(ref, state, "待人工")
                return "规则或风控信息已变，待人工确认。"
            action, reason = rule.action, rule.reason
        if not self.budget(self.decisions, 60):
            return "达到平台审批频率限制，请稍后再试。"
        if state == "待确认" or not self._change(ref, state, "待确认"):
            return "审批结果待确认，请先核实平台记录。"
        # Reserve before POST, including across process restarts. Ambiguous sends never replay.
        try:
            await self.api.review(group, member, rid, action, reason)
        except (QQError, httpx.HTTPError, TimeoutError):
            self.alert(f"入群审批 {ref} 结果待确认，请核实平台记录。")
            return "审批结果待确认，请核实平台记录。"
        outcome = "已通过" if action == "approve" else "已拒绝"
        self._change(ref, "待确认", outcome)
        self.records.event(f"review:{ref}", f"入群申请 {ref} · {group} · {outcome}")
        return f"申请 {ref} {outcome}。"

    async def command(self, key: str, ref: str, more: str, page: int = 1) -> str:
        if not self.enabled:
            return "未开启入群审核。"
        if key in {"pending", "sync"} and ref not in self.opts.review_groups:
            return "没有该群审核权限。"
        if key == "pending":
            return self.pending(ref, page)
        if key == "review":
            return self.detail(ref)
        async with self.lock:
            if key == "sync":
                current, complete = await self.sync(ref)
                return f"补查 {len(current)} 条申请。" + ("" if complete else "列表未读完。")
            row = self.lookup(ref)
            if not row or row[3] not in ACTIVE:
                return "未找到可管理的申请。"
            if key == "hold":
                self._change(ref, row[3], "待人工")
                return "已转交人工处理，停止自动审批。"
            if (key == "approve" and more) or len(more) > 100:
                return "通过时仅填写编号，拒绝理由限 100 字。"
            current, complete = await self.sync(row[0])
            return await self.decide(ref, current, complete, key, more)

    async def tick(self):
        if not self.enabled:
            return
        async with self.lock:
            now = int(time.time())
            for group in dict.fromkeys(self.opts.review_groups):
                if self.stopping.is_set():
                    return
                due = self.db.execute(
                    "SELECT ref FROM qq_joins WHERE bot=? AND room=? AND status='待执行' "
                    "AND due<=? ORDER BY due LIMIT 50",
                    (self.bot, group, now),
                ).fetchall()
                if not due and (not self.opts.sync_seconds or self.next_sync.get(group, 0) > now):
                    continue
                self.next_sync[group] = now + self.opts.sync_seconds
                try:
                    current, complete = await self.sync(group)
                    for (ref,) in due:
                        if self.stopping.is_set():
                            return
                        await self.decide(ref, current, complete)
                except (QQError, httpx.HTTPError, TimeoutError) as error:
                    log.warning("入群申请复核失败 %s", type(error).__name__)

    async def run(self):
        while not self.stopping.is_set():
            await self.tick()
            try:
                async with asyncio.timeout(10):
                    await self.stopping.wait()
            except TimeoutError:
                pass
