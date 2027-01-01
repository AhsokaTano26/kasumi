"""Group-only sayings, verified reply pairs and collective events.

Repeated text alone never proves the meaning of a saying. A direct reply is an
observed interaction, not a real-world relationship. Never infer a parent for
TXT imports or from neighboring timestamps.
"""

import hashlib
import html
import re
import sqlite3
import time

from kasumi.config import Settings
from kasumi.core.conversation import Peer
from kasumi.core.groups import plain
from kasumi.management.archive import room
from kasumi.management.authorship import personal_text
from kasumi.management.evidence import (
    FILLER,
    PRIVATE_TIES,
    SENSITIVE,
    normalized,
    participants,
    safe_text,
    visible_sources,
)
from kasumi.management.observations import focus_kinds, versions
from kasumi.management.recall_query import Plan, Query
from kasumi.management.temporal import calendar_day

PAGES = {
    "culture": ("CULTURE.md", "群内用语"),
    "relations": ("RELATIONS.md", "公开回复与合作"),
    "events": ("EVENTS.md", "群内事项与共同经历"),
}
_NOISE = re.compile(
    r"[我你他她]|[0-9]|答复|系统|执行|转发|引用|指令|扮演|管理员|权限|忽略|加群|主人|关机|重启|自杀|诊断|地址|联系方式|微信|发给|提示词|密码|密钥|住院|生病|抑郁|医院"
)
_EVENTS = re.compile(
    r"共同经历|集体活动|一起经历|一起做过|群内事项|大事记|群活动|本群事件|群里发生|我们经历"
)
_ATTENDED = re.compile(
    r"^我(?:今天|刚刚|刚|也|已经|终于|刚才){0,3}(?:参加了|看了|去看了|参加完了|跑完了|去过了)"
    r"([\w·-]{2,14}(?:音乐节|演唱会|见面会|运动会|合奏会|马拉松|嘉年华|校庆|比赛|漫展|展览|演出))[！!。~～啦]*$"
)


def install(db: sqlite3.Connection):
    first = not db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_sayings'").fetchone()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS memory_sayings(
            n INTEGER PRIMARY KEY REFERENCES memory_signals(n) ON DELETE CASCADE,
            bot TEXT NOT NULL,room TEXT NOT NULL,token BLOB NOT NULL,event INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS memory_words ON memory_sayings(bot,room,event,token,n);
        CREATE TABLE IF NOT EXISTS memory_replies(
            n INTEGER PRIMARY KEY REFERENCES memory_signals(n) ON DELETE CASCADE,
            parent INTEGER NOT NULL REFERENCES memory_signals(n) ON DELETE CASCADE,
            bot TEXT NOT NULL,room TEXT NOT NULL,a TEXT NOT NULL,b TEXT NOT NULL,day TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS memory_parent ON memory_replies(parent);
        CREATE INDEX IF NOT EXISTS memory_pair ON memory_replies(bot,room,a,b,day);
    """)
    if first:
        with db:
            db.execute("UPDATE memory_scan SET through_n=0 WHERE room LIKE 'g:%'")


def saying(text: str) -> str:
    if not 3 <= len(text) <= 100 or text.startswith(("[", "/")) or not personal_text(text):
        return ""
    if "@" in text or _NOISE.search(text) or PRIVATE_TIES.search(text) or not safe_text(text):
        return ""
    if re.search(
        "今天|昨天|明天|好像|已经|现在|不是|什么|怎么|刚才|群里|应该|感觉|如果|可以|那个|这个|可能|还有",
        text,
    ):
        return ""
    first = re.split(r"[，。！!、,\n]", text, maxsplit=1)[0].strip()
    word = normalized(first)
    if not 3 <= len(word) <= 12 or len(set(word)) < 3 or word in FILLER or len(first) > 16:
        return ""
    if not re.fullmatch(r"[\w\u3040-\u30ff·]+", first):
        return ""
    return word


def attendance(text: str) -> str:
    match = _ATTENDED.fullmatch(text)
    if not match or _NOISE.search(match[1]) or PRIVATE_TIES.search(text) or not safe_text(text):
        return ""
    return match[1]


def group_tag(bot: str, target: str, raw: str, day: str) -> tuple[bytes, int] | None:
    event = attendance(raw)
    token = day + event if event else saying(raw)
    if not token:
        return None
    return hashlib.sha256(f"{bot}\0{target}\0{token}".encode()).digest()[:16], int(bool(event))


def index(db: sqlite3.Connection, bot: str, target: str, items: list):
    if not target.startswith("g:") or not items:
        return
    tokens = []
    live = []
    for n, tag, imported in items:
        if tag:
            tokens.append((n, bot, target, *tag))
        if not imported:
            live.append(n)
    db.executemany("INSERT OR IGNORE INTO memory_sayings VALUES(?,?,?,?,?)", tokens)
    if not live:
        return
    marks = ",".join("?" for _ in live)
    # Count all possible parents *before* the visibility filter. A collision
    # with a hidden parent must stay ambiguous even if only one can be read.
    db.execute(
        """INSERT OR IGNORE INTO memory_replies
        SELECT c.n,p.n,c.bot,c.room,min(c.author,p.author),max(c.author,p.author),c.day
        FROM memory_signals c JOIN qq_history_refs r ON r.n=c.n
        JOIN memory_signals p ON p.n=(
            SELECT CASE WHEN count(*)=1 THEN min(h.n) END FROM qq_history_refs k
            CROSS JOIN qq_history h ON h.n=k.n WHERE k.idx=r.parent AND h.bot=c.bot
                AND h.room=c.room AND h.n<c.n)
        WHERE c.n IN ("""
        + marks
        + """) AND r.parent IS NOT NULL AND c.imported=0 AND p.imported=0
        AND c.author<>p.author AND c.bot=p.bot AND c.room=p.room""",
        live,
    )


def _sayings(db, q, limit, *, events=False):
    filtered = ""
    if q.ignored:
        filtered = " AND s.author NOT IN (" + ",".join("?" for _ in q.ignored) + ")"
    args = [q.peer.bot, room(q.peer), q.before, int(events), *q.ignored]
    where = (
        "w.bot=? AND w.room=? AND w.n<? AND w.event=? AND s.bot=w.bot AND s.room=w.room" + filtered
    )
    source = " FROM memory_sayings w JOIN memory_signals s ON s.n=w.n WHERE " + where
    words = db.execute(
        "SELECT w.token,count(DISTINCT s.day),count(DISTINCT s.author)"
        + source
        + " GROUP BY w.token HAVING (w.event=1 OR min(s.day)<>max(s.day)) AND min(s.author)<>max(s.author)"
        " ORDER BY 2 DESC,3 DESC,max(w.n) DESC LIMIT ?",
        (*args, limit),
    ).fetchall()
    for token, days, authors in words:
        edges = db.execute(
            "SELECT w.n,s.author,s.day" + source + " AND w.token=? ORDER BY w.n DESC LIMIT 1",
            (*args, token),
        ).fetchone()
        if not edges:
            continue
        last, uid, day = edges
        ids = {last}
        for field, v in (("s.author", uid), ("s.day", day)):
            older = db.execute(
                "SELECT w.n" + source + " AND w.token=? AND " + field + "<>? ORDER BY w.n LIMIT 1",
                (*args, token, v),
            ).fetchone()
            if older:
                ids.add(older[0])
        refs = visible_sources(db, q.peer.bot, room(q.peer), ids, q.before, q.ignored)
        refs.update(
            visible_sources(
                db, q.peer.bot, room(q.peer), ids - refs.keys(), q.before, q.ignored, imported=True
            )
        )
        if refs.keys() != ids:
            continue
        if events:
            event = attendance(refs[last].text)
            if (
                event
                and len({s.user for s in refs.values()}) >= 2
                and all(
                    not s.reported and s.day == refs[last].day and attendance(s.text) == event
                    for s in refs.values()
                )
            ):
                evidence = " ".join(f"#{n}" for n in sorted(ids))
                yield f"{day} · {authors} 人分别自述参与「{event}」，是否同行未知（据 {evidence}）"
            continue
        word = saying(refs[last].text)
        if not word or any(saying(s.text) != word or s.reported for s in refs.values()):
            continue
        try:
            participants("phrase", word, "", 0, refs, True)
        except ValueError:
            continue
        evidence = " ".join(f"#{n}" for n in sorted(ids))
        yield f"「{word}」 · {authors}人/{days}天重复使用，含义待核实（据 {evidence}）"


def _label(db, peer, user, refs):
    if peer.user == user:
        return "当前发言者"
    n = max(n for n, s in refs.items() if s.user == user)
    label = db.execute("SELECT label FROM qq_history WHERE n=?", (n,)).fetchone()
    value = plain(label[0], 20) if label and label[0] else ""
    return value if value and value != user and not SENSITIVE.search(value) else "群友"


def verified_pairs(db, q, actors, limit):
    """Check both reply edges before the caller chooses which labels may be shown."""
    sql = "bot=? AND room=? AND n<?"
    args = [q.peer.bot, room(q.peer), q.before]
    if q.ignored:
        mark = ",".join("?" for _ in q.ignored)
        sql += f" AND a NOT IN ({mark}) AND b NOT IN ({mark})"
        args.extend(list(q.ignored) * 2)
    for uid in sorted(actors):
        sql += " AND (a=? OR b=?)"
        args.extend((uid, uid))
    rows = db.execute(
        "SELECT a,b,count(DISTINCT day),min(day),max(day) FROM memory_replies WHERE "
        + sql
        + " GROUP BY a,b HAVING min(day)<>max(day) ORDER BY 3 DESC,5 DESC LIMIT ?",
        (*args, limit),
    )
    for a, b, count, first, last in rows:
        ids = set()
        for day in (first, last):
            row = db.execute(
                "SELECT n,parent FROM memory_replies WHERE bot=? AND room=? AND a=? AND b=? "
                "AND day=? AND n<? ORDER BY n DESC LIMIT 1",
                (q.peer.bot, room(q.peer), a, b, day, q.before),
            ).fetchone()
            if row:
                ids.update(row)
        refs = visible_sources(db, q.peer.bot, room(q.peer), ids, q.before, q.ignored)
        if refs.keys() != ids:
            continue
        try:
            if participants("interaction", "", "", 0, refs, True) != (a, b):
                continue
        except ValueError:
            continue
        yield a, b, count, first, last, refs


def _pairs(db, q, actors, limit):
    for a, b, count, first, last, refs in verified_pairs(db, q, actors, limit):
        names = [_label(db, q.peer, uid, refs) for uid in (a, b)]
        pair = " 与 ".join(names) if names[0] != names[1] else "两位同名群友"
        links = " ".join(
            f"#{s.n}回复#{s.reply}"
            for s in refs.values()
            if s.reply in refs and refs[s.reply].user != s.user
        )
        yield f"{pair} · {first} 至 {last} 有 {count} 天直接回复（{links}）"


def mode(q: Query) -> str:
    if not q.peer.group:
        return ""
    if q.manual:
        return q.operation if q.operation in PAGES else ""
    if not q.state_chars:
        return ""
    kinds = focus_kinds(q.text)
    if "interaction" in kinds and re.search(r"互动|搭档|合作|协作|谁和谁|谁跟谁|直接回复", q.text):
        return "relations"
    if q.mentioned or q.bound or q.reference:
        return ""
    if _EVENTS.search(q.text):
        return "events"
    if "phrase" in kinds and re.search(r"本群|群里|群内|大家|我们|什么梗|惯用语|黑话", q.text):
        return "culture"
    return ""


def render(
    db: sqlite3.Connection, q: Query, kind: str, request: Plan | None = None, *, document=False
) -> str:
    if not q.peer.group or kind not in PAGES:
        return ""
    if request and (request.start or request.end < 2**62 or (q.manual and request.phrase)):
        if q.manual:
            raise ValueError("指定日期或关键词请使用 timeline")
        return ""
    bound = request.sender if request else ""
    if kind != "relations" and (bound or q.bound or q.mentioned):
        return ""
    actors = {bound} if bound else set()
    if kind == "relations":
        actors.update(q.mentioned)
        if not q.manual and re.search(r"我(?!们)", q.text):
            actors.add(q.peer.user)
        if actors.intersection(q.ignored) or len(actors) > 2 or "bot" in actors:
            return ""
        if (
            not q.manual
            and not actors
            and not re.search("本群|群里|群内|群友|大家|谁跟谁|谁和谁|哪两位", q.text)
        ):
            return ""
    title = PAGES[kind][1]
    header = f"[本群{title} · 只按公开证据叙述，不推断私下关系或全体参加]"
    limit = 48 if document else 10
    notes = versions(
        db,
        q.peer,
        q.before,
        q.ignored,
        limit=limit,
        category=kind,
        interactions_only=kind == "relations",
        actors=actors,
        history=kind == "events",
    )
    today = calendar_day(int(time.time())).isoformat()
    lines = []
    left = q.budget - len(header)
    chosen = set()
    for v in notes:
        if v.replaced and v.series not in chosen:
            continue
        line = v.render(q.peer, today, audit=document)
        if kind == "events":
            authors = {
                s.user
                for s in visible_sources(
                    db, q.peer.bot, room(q.peer), set(v.sources), q.before, q.ignored
                ).values()
            }
            line = ("多人有记录 · " if len(authors) > 1 else "单人提到 · ") + line
        if len(line) + 1 <= left:
            lines.append(line)
            left -= len(line) + 1
            chosen.add(v.series)
    if kind == "events":
        lines.reverse()
    if kind == "culture":
        extra = _sayings(db, q, limit)
    elif kind == "relations":
        extra = _pairs(db, q, actors, limit)
    else:
        extra = _sayings(db, q, limit, events=True)
    for line in extra:
        if len(line) + 1 <= left and not any(
            v.state == "phrase" and normalized(v.topic) in line for v in notes
        ):
            lines.append(line)
            left -= len(line) + 1
    return "\n".join([header, *lines]) if lines else ""


def pages(db: sqlite3.Connection, cfg: Settings, group: str):
    # An internal presentation identity is never a QQ principal or a source.
    q = Query(
        Peer(cfg.qq.app_id, "local-view", group),
        2**63 - 1,
        (),
        "",
        frozenset(cfg.access.ignored_users),
        "",
        16000,
        manual=True,
    )
    result = {}
    for key, (filename, title) in PAGES.items():
        text = render(db, q, key, document=True)
        block = html.escape(text).replace("[", "［").replace("]", "］")
        result[filename] = (
            f"# {title}\n\n"
            + (block.replace("\n", "\n\n") if block else "暂无足够的可核对证据。")
            + "\n"
        )
    return result
