"""Durable private batches. Only a worker holding the current lease can publish a result."""

import secrets
import sqlite3
import time
from dataclasses import dataclass

from kasumi.core.conversation import Peer

LEASE = 90
LABELS = {
    "queued": "等待中",
    "running": "运行中",
    "done": "已完成",
    "failed": "失败",
    "cancelled": "已取消",
}


@dataclass(frozen=True)
class Task:
    gid: str
    part: int
    token: str
    peer: Peer
    sid: str
    model: str
    prompt: str


class Queue:
    def __init__(self, db: sqlite3.Connection):
        self.db = db
        db.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS job_groups(
                gid TEXT PRIMARY KEY,peer TEXT NOT NULL,sid TEXT NOT NULL,
                msg TEXT NOT NULL,model TEXT NOT NULL,created INTEGER NOT NULL,
                due INTEGER NOT NULL,finished INTEGER,
                FOREIGN KEY(sid) REFERENCES sessions(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS job_owner ON job_groups(peer,finished,due);
            CREATE TABLE IF NOT EXISTS job_parts(
                gid TEXT NOT NULL REFERENCES job_groups(gid) ON DELETE CASCADE,
                part INTEGER NOT NULL,prompt TEXT NOT NULL,state TEXT NOT NULL,
                answer TEXT NOT NULL DEFAULT '',token TEXT,lease INTEGER,
                attempts INTEGER NOT NULL DEFAULT 0,phase TEXT NOT NULL DEFAULT '',
                PRIMARY KEY(gid,part)
            );
        """)

    def _capacity(self, peer: Peer, max_pending: int):
        count = self.db.execute(
            "SELECT COUNT(*) FROM job_groups WHERE peer=? AND finished IS NULL", (peer.key,)
        ).fetchone()[0]
        if count >= max_pending:
            raise ValueError("后台任务组已满，请等已有任务完成或取消后再试。")

    def submit(
        self,
        peer: Peer,
        sid: str,
        msg: str,
        model: str,
        parts: list[str],
        *,
        max_pending: int,
        due: int = 0,
    ) -> str:
        if peer.group or not 1 <= len(parts) <= 4 or not all(x.strip() for x in parts):
            raise ValueError("每组需要 1 至 4 个非空任务，用 || 分隔。")
        now = int(time.time())
        gid = secrets.token_hex(6)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._capacity(peer, max_pending)
            created = self.db.execute(
                "INSERT INTO job_groups(gid,peer,sid,msg,model,created,due) "
                "SELECT ?,peer,id,?,?,?,? FROM sessions WHERE peer=? AND id=?",
                (gid, msg, model, now, max(now, due), peer.key, sid),
            )
            if not created.rowcount:
                raise ValueError("未找到该会话。")
            self.db.executemany(
                "INSERT INTO job_parts(gid,part,prompt,state) VALUES(?,?,?,'queued')",
                [(gid, n, p.strip()) for n, p in enumerate(parts, 1)],
            )
        return gid

    def _finish_group(self, gid: str, now: int) -> None:
        self.db.execute(
            "UPDATE job_groups SET finished=? WHERE gid=? AND finished IS NULL "
            "AND NOT EXISTS(SELECT 1 FROM job_parts WHERE gid=? AND state IN ('queued','running'))",
            (now, gid, gid),
        )

    def claim(self, peer: Peer) -> Task | None:
        now = int(time.time())
        with self.db:
            # A write transaction avoids two processes observing the same queued part.
            self.db.execute("BEGIN IMMEDIATE")
            while True:
                item = self.db.execute(
                    "SELECT gid,part,sid,model,prompt,attempts FROM job_groups JOIN job_parts USING(gid) "
                    "WHERE peer=? AND finished IS NULL AND due<=? AND "
                    "(state='queued' OR (state='running' AND lease<=?)) "
                    "ORDER BY due,created,job_groups.rowid,part LIMIT 1",
                    (peer.key, now, now),
                ).fetchone()
                if not item:
                    return None
                gid, part, sid, model, prompt, attempts = item
                if attempts >= 2:
                    self.db.execute(
                        "UPDATE job_parts SET state='failed',answer='任务中途退出，请手动重试。',"
                        "token=NULL,lease=NULL,phase='' WHERE gid=? AND part=?",
                        (gid, part),
                    )
                    self._finish_group(gid, now)
                    continue
                token = secrets.token_hex(16)
                self.db.execute(
                    "UPDATE job_parts SET state='running',token=?,lease=?,attempts=attempts+1,"
                    "phase='准备生成' WHERE gid=? AND part=?",
                    (token, now + LEASE, gid, part),
                )
                return Task(gid, part, token, peer, sid, model, prompt)

    def extend(self, task: Task, phase: str = "生成回答") -> bool:
        now = int(time.time())
        with self.db:
            return bool(
                self.db.execute(
                    "UPDATE job_parts SET lease=?,phase=? WHERE gid=? AND part=? AND token=? AND lease>?",
                    (now + LEASE, phase[:60], task.gid, task.part, task.token, now),
                ).rowcount
            )

    def finish(self, task: Task, answer: str, failed: bool) -> bool:
        now = int(time.time())
        with self.db:
            if not self.db.execute(
                "UPDATE job_parts SET state=?,answer=?,token=NULL,lease=NULL,phase='' "
                "WHERE gid=? AND part=? AND token=? AND lease>?",
                (
                    "failed" if failed else "done",
                    answer[:32000],
                    task.gid,
                    task.part,
                    task.token,
                    now,
                ),
            ).rowcount:
                return False
            self._finish_group(task.gid, now)
            return True

    def release(self, task: Task) -> None:
        with self.db:
            self.db.execute(
                "UPDATE job_parts SET state='queued',attempts=attempts-1,token=NULL,"
                "lease=NULL,phase='' WHERE gid=? AND part=? AND token=?",
                (task.gid, task.part, task.token),
            )

    def cancel(self, peer: Peer, gid: str) -> bool:
        with self.db:
            if not self.db.execute(
                "UPDATE job_groups SET finished=? WHERE peer=? AND gid=? AND finished IS NULL",
                (int(time.time()), peer.key, gid),
            ).rowcount:
                return False
            self.db.execute(
                "UPDATE job_parts SET state='cancelled',token=NULL,lease=NULL,phase='' "
                "WHERE gid=? AND state IN ('running','queued')",
                (gid,),
            )
            return True

    def retry(self, peer: Peer, gid: str, *, max_pending: int, msg: str = "") -> bool:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._capacity(peer, max_pending)
            if not self.db.execute(
                "UPDATE job_parts SET state='queued',attempts=0,answer='' "
                "WHERE gid=? AND state='failed' AND EXISTS(SELECT 1 FROM job_groups "
                "WHERE gid=? AND peer=? AND finished IS NOT NULL)",
                (gid, gid, peer.key),
            ).rowcount:
                return False
            now = int(time.time())
            self.db.execute(
                "UPDATE job_groups SET finished=NULL,created=?,due=?,msg=? WHERE gid=?",
                (now, now, msg, gid),
            )
            return True

    def purge(self, *, days: int) -> None:
        with self.db:
            self.db.execute(
                "DELETE FROM job_groups WHERE finished<?", (int(time.time()) - days * 86400,)
            )

    def listing(self, peer: Peer) -> str:
        rows = self.db.execute(
            "SELECT gid,finished,due,COUNT(*),SUM(state='done'),SUM(state='failed'),"
            "SUM(state='cancelled'),SUM(state='running') FROM job_groups JOIN job_parts USING(gid) "
            "WHERE peer=? GROUP BY gid ORDER BY finished IS NULL DESC,created DESC,job_groups.rowid DESC LIMIT 12",
            (peer.key,),
        ).fetchall()
        lines = []
        for gid, finished, due, total, done, failed, cancelled, running in rows:
            if cancelled:
                status = "已取消"
            elif finished:
                status = f"{failed} 项失败" if failed else "已完成"
            elif due > time.time():
                status = "定时 " + time.strftime("%m-%d %H:%M", time.localtime(due))
            else:
                status = "运行中" if running else "等待中"
            lines.append(f"{gid} · {status} · 成功 {done}/{total}")
        return "\n".join(lines)

    def parts(self, peer: Peer, gid: str) -> list[tuple[int, str, str, str, str]]:
        return self.db.execute(
            "SELECT part,prompt,state,answer,phase FROM job_groups JOIN job_parts USING(gid) "
            "WHERE peer=? AND gid=? ORDER BY part",
            (peer.key, gid),
        ).fetchall()

    def detail(self, peer: Peer, gid: str) -> str:
        rows = self.parts(peer, gid)
        if not rows:
            return "没有找到该后台任务。"
        lines = [f"任务组 {gid}"]
        for part, prompt, state, answer, phase in rows:
            title = " ".join(prompt.split())[:80]
            lines.append(f"{part}. {LABELS[state]} {phase} · {title}")
            if answer:
                lines.append(answer)
        return "\n".join(lines)
