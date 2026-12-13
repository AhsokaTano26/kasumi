"""Private notes, scoped Markdown retrieval and local extractive conversation summaries."""

import asyncio
import re
import sqlite3
import unicodedata
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING

from kasumi.config import Settings
from kasumi.core.conversation import Peer

if TYPE_CHECKING:
    from kasumi.core.sessions import Store


async def context_for(
    settings: Settings, store: "Store", peer: Peer, sid: str, question: str
) -> str:
    """Share retrieval policy across foreground and durable jobs, never their pending handoffs."""
    opts = settings.memory
    if not opts.enabled:
        return ""
    summary = (
        store.memory.summary(peer.key, sid, opts.summary_chars) if store.retains_history else ""
    )
    entries = (
        []
        if peer.group or not opts.recall_chars
        else [body for _, body in store.memory.entries(peer.key)]
    )
    recalled = await asyncio.to_thread(
        recall,
        settings.home / "memory",
        peer,
        peer.owner(settings.access),
        question,
        entries,
        opts.recall_chars,
    )
    return "\n".join(filter(None, [recalled, f"[旧对话摘录]\n{summary}" if summary else ""]))


def _terms(text: str) -> set[str]:
    text = unicodedata.normalize("NFKC", text).casefold()
    words = re.findall(r"[a-z0-9_]+|[\u3400-\u9fff\u3040-\u30ff]+", text)
    result = set()
    for word in words:
        if word.isascii() or len(word) <= 2:
            result.add(word)
        else:
            result.update(word[i : i + 2] for i in range(len(word) - 1))
    return result


def _markdown(folder: Path):
    if folder.is_symlink() or not folder.is_dir():
        return
    try:
        files = sorted(islice(folder.glob("*.md"), 32))
    except OSError:
        return
    for path in files:
        try:
            if path.is_symlink() or not path.is_file() or path.name.startswith("."):
                continue
            with path.open(encoding="utf-8") as f:
                raw = f.read(16000)
        except (OSError, UnicodeError):
            continue
        for part in re.split(r"\n\s*\n", raw):
            if body := part.strip():
                for start in range(0, len(body), 480):
                    yield body[start : start + 480]


def recall(root: Path, peer: Peer, owner: bool, query: str, notes: list[str], limit: int) -> str:
    """Only search explicitly visible sources. Never index a private tree globally."""
    if not limit:
        return ""
    terms = _terms(query[:1000])
    # A saved preference is useful even for a short greeting. More specific
    # matches sort first. Markdown paragraphs always require a query match.
    ranked = [(len(_terms(note) & terms) + 0.5, note) for note in notes]
    if terms and not root.is_symlink():
        paths = [root / "shared"]
        if not peer.group:
            if owner:
                paths.append(root / "owner")
            if not (root / peer.bot).is_symlink():
                paths.append(root / peer.bot / peer.user)
        for path in paths:
            for snippet in _markdown(path):
                if score := len(_terms(snippet) & terms):
                    ranked.append((score, snippet))
    ranked.sort(key=lambda pair: pair[0], reverse=True)
    selected = list(dict.fromkeys(body for _, body in ranked))[:8]
    return ("[相关笔记]\n" + "\n".join(selected)[:limit]) if selected else ""


def _excerpt(value: str, length: int) -> str:
    if length <= 0:
        return ""
    text = " ".join(value.replace("[[split]]", " ").replace("[[noreply]]", "").split())
    return text if len(text) <= length else text[: length - 1] + "…"


class Notebook:
    def __init__(self, db: sqlite3.Connection):
        self.db = db
        db.executescript("""
            CREATE TABLE IF NOT EXISTS memories(
                id INTEGER PRIMARY KEY AUTOINCREMENT,peer TEXT NOT NULL,body TEXT NOT NULL,
                UNIQUE(peer,body)
            );
            CREATE TABLE IF NOT EXISTS summaries(
                peer TEXT NOT NULL, sid TEXT NOT NULL,body TEXT NOT NULL,
                PRIMARY KEY(peer,sid)
            );
        """)

    def entries(self, key: str) -> list[tuple[int, str]]:
        return self.db.execute(
            "SELECT id,body FROM memories WHERE peer=? ORDER BY id DESC LIMIT 100", (key,)
        ).fetchall()

    def command(self, key: str, name: str, arg: str) -> str:
        arg = " ".join(arg.split())
        if name == "remember":
            if not 1 <= len(arg) <= 320:
                return "用法 /a remember 要保存的内容（1 到 320 字符）"
            entries = self.entries(key)
            for ident, body in entries:
                if body == arg:
                    return f"这条笔记已经保存为 #{ident}。"
            if len(entries) >= 100:
                return "已有 100 条笔记，请先用 /a forget 编号 删除不再需要的笔记。"
            with self.db:
                result = self.db.execute("INSERT INTO memories(peer,body) VALUES(?,?)", (key, arg))
            return f"已保存笔记 #{result.lastrowid}。"
        if name == "forget":
            with self.db:
                if arg == "all confirm":
                    self.db.execute("DELETE FROM memories WHERE peer=?", (key,))
                    return "已清空私聊笔记。"
                if not re.fullmatch(r"#?[0-9]{1,18}", arg):
                    return "用法 /a forget 编号，清空用 /a forget all confirm"
                result = self.db.execute(
                    "DELETE FROM memories WHERE peer=? AND id=?", (key, int(arg.lstrip("#")))
                )
            return "笔记已删除。" if result.rowcount else "没有这条笔记。"
        page = 1
        if match := re.fullmatch(r"page ([0-9]{1,3})(?: (.*))?", arg):
            page = int(match[1])
            arg = match[2] or ""
        entries = [(i, s) for i, s in self.entries(key) if arg.casefold() in s.casefold()]
        if not entries:
            return "没有匹配的笔记。用 /a remember 内容 添加。"
        pages = (len(entries) + 7) // 8
        if not 1 <= page <= pages:
            return f"请指定 1 到 {pages} 之间的页码。"
        lines = [f"#{i} {_excerpt(s, 90)}" for i, s in entries[8 * (page - 1) : 8 * page]]
        return (
            f"共 {len(entries)} 条笔记，第 {page}/{pages} 页。用 /a memory page 页码 [关键词] 翻页。\n"
            + "\n".join(lines)
        )

    def summary(self, key: str, sid: str, limit: int) -> str:
        if not limit:
            return ""
        row = self.db.execute(
            "SELECT body FROM summaries WHERE peer=? AND sid=?", (key, sid)
        ).fetchone()
        return row[0][-limit:] if row else ""

    def compact(self, key: str, sid: str, removed: list[tuple[str, str]], limit: int) -> None:
        # Called inside Store.save's transaction. Never summarize the full new
        # answer twice, and never send a second request just to compress history.
        if not limit:
            self.db.execute("DELETE FROM summaries WHERE peer=? AND sid=?", (key, sid))
        elif removed:
            lines = self.summary(key, sid, limit).splitlines()
            for question, answer in removed:
                lines.append(
                    f"问「{_excerpt(question, min(100, limit // 3))}」 答「{_excerpt(answer, min(150, limit // 2))}」"
                )
            while len(lines) > 1 and len("\n".join(lines)) > limit:
                lines.pop(0)
            self.db.execute(
                "INSERT OR REPLACE INTO summaries VALUES (?,?,?)",
                (key, sid, "\n".join(lines)[:limit]),
            )

    def copy(self, key: str, source: str, target: str) -> None:
        self.db.execute(
            "INSERT INTO summaries SELECT peer,?,body FROM summaries WHERE peer=? AND sid=?",
            (target, key, source),
        )

    def clear(self, key: str) -> None:
        self.db.execute("DELETE FROM memories WHERE peer=?", (key,))
        self.db.execute("DELETE FROM summaries WHERE peer=?", (key,))
