"""Bounded, parameterized local searches. The caller always supplies the room."""

import re
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, tzinfo
from typing import ClassVar

import regex

from kasumi.core.patterns import pattern
from kasumi.management.records import valid


def positive(value: str) -> int:
    if not value.isdecimal() or len(value) > 15 or int(value) < 1:
        raise ValueError("无效的记录编号或页码。")
    return int(value)


def radius(value: str) -> int:
    if value not in "012345" or len(value) != 1:
        raise ValueError("前后文条数须在 0 至 5 之间。")
    return int(value)


def timestamp(value: str, zone: tzinfo | None = None) -> int:
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:T.+)?", value):
            raise ValueError
        moment = datetime.fromisoformat(value)
        if zone and not moment.tzinfo:
            moment = moment.replace(tzinfo=zone)
        return int(moment.timestamp())
    except (ValueError, OverflowError, OSError):
        raise ValueError("日期格式为 YYYY-MM-DD 或带 T 的日期时间。") from None


@dataclass
class Query:
    # Older archives only stored a trailing marker in the body.
    filename_sql: ClassVar[str] = (
        "coalesce((SELECT files FROM qq_history_refs r WHERE r.n=qq_history.n),"
        "CASE WHEN instr(body,'[附件 ')>0 THEN substr(body,instr(body,'[附件 ')+4) ELSE '' END)"
    )
    where: str
    args: list
    ascending: bool = False
    context: int = 0
    limit: int = 5
    page: int = 1
    term: str = ""
    match: regex.Pattern | None = None
    source: str = ""

    @classmethod
    def parse(
        cls,
        arg: str,
        *,
        fts: bool,
        scope: tuple[str, str, int],
        requester: str = "",
        resolve_author: bool = False,
    ) -> "Query":
        op, _, rest = arg.partition(" ")
        result = cls("", [])
        if op in {"files", "recent", "regex"}:
            arg = rest
        if op == "files":
            result.where += "AND media=1 "
        words = []
        for word in arg.split():
            name, sep, value = word.partition("=")
            if resolve_author and sep and name in {"from", "name"}:
                if (
                    result.source
                    or not value
                    or len(value) > 40
                    or (name == "from" and value not in {"me", "bot"})
                ):
                    raise ValueError("请指定唯一完整昵称、from=me 或 from=bot。")
                result.source = word
                continue
            if sep and name == "from":
                if requester:
                    if value not in {"me", "bot"}:
                        raise ValueError("请用昵称、from=me 或 from=bot 查询。")
                    if value == "me":
                        value = requester
                if not valid(value):
                    raise ValueError("发言人需要填写 OpenID 或 bot。")
                result.where += "AND sender=? "
                result.args.append(value)
            elif sep and name == "name":
                if not 1 <= len(value) <= 40:
                    raise ValueError("昵称限 1 至 40 字。")
                if requester:
                    result.where += "AND label<>sender "
                result.where += "AND instr(lower(label),lower(?))>0 "
                result.args.append(value)
            elif sep and name in ("after", "before") and value.startswith("#"):
                # A missing, expired or out-of-scope boundary resolves to NULL.
                operator = ">" if name == "after" else "<"
                result.where += f"AND (stamp,n){operator}(SELECT stamp,n FROM qq_history WHERE bot=? AND room=? AND stamp>=? AND n=?) "
                result.args.extend((*scope, positive(value[1:])))
            elif sep and name in ("after", "before"):
                result.where += "AND stamp>=? " if name == "after" else "AND stamp<? "
                result.args.append(timestamp(value))
            elif sep and name == "page":
                result.page = positive(value)
                if result.page > 100000:
                    raise ValueError("页码过大。")
            elif sep and name == "limit":
                result.limit = positive(value)
                if result.limit > 10:
                    raise ValueError("每页最多 10 条。")
            elif sep and name == "order":
                if value not in {"asc", "desc"}:
                    raise ValueError("排序方式须为 asc 或 desc。")
                result.ascending = value == "asc"
            elif sep and name == "context":
                result.context = radius(value)
            else:
                words.append(word)
        query = " ".join(words)
        result.term = query
        if op == "regex":
            result.match = pattern(query)
        elif len(query) > 100 or "\0" in query:
            raise ValueError("关键词限 100 字。")
        elif op == "files" and query:
            result.where += "AND instr(lower(" + cls.filename_sql + "),lower(?))>0 "
            result.args.append(query)
        elif fts and len(query) >= 3:
            result.where += "AND n IN (SELECT rowid FROM qq_fts WHERE qq_fts MATCH ?) "
            result.args.append('"' + query.replace('"', '""') + '"')
        elif query:
            result.where += "AND instr(lower(body),lower(?))>0 "
            result.args.append(query)
        # Allow a full context window per hit, keeping a single QQ reply bounded.
        result.limit = min(result.limit, 11 // (2 * result.context + 1))
        result.where += "ORDER BY stamp,n " if result.ascending else "ORDER BY stamp DESC,n DESC "
        if not result.match:
            result.where += "LIMIT ? OFFSET ?"
            result.args.extend([result.limit, (result.page - 1) * result.limit])
        return result

    def rows(self, rows: Iterable[tuple]) -> list[tuple]:
        def snippet(row: tuple, start: int) -> tuple:
            if start <= 16:
                return row
            return (*row[:3], "…" + row[3][start - 16 :])

        if self.match is None:
            return [snippet(row, row[3].lower().find(self.term.lower())) for row in rows]
        remaining = (self.page - 1) * self.limit
        found = []
        until = time.monotonic() + 0.05
        try:
            for row in rows:
                if time.monotonic() >= until:
                    raise TimeoutError
                if match := self.match.search(row[3], timeout=0.005):
                    if remaining:
                        remaining -= 1
                    else:
                        found.append(snippet(row, match.start()))
                        if len(found) == self.limit:
                            break
        except TimeoutError:
            raise ValueError("正则检索超时，请缩小日期范围或简化表达式。") from None
        return found
