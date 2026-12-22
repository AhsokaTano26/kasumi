"""Local QQ text exports. These are data, never replayed gateway events."""

import argparse
import gzip
import hashlib
import json
import os
import re
import sqlite3
import time
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import closing
from dataclasses import astuple, dataclass, field
from datetime import datetime, timedelta, timezone
from itertools import batched
from pathlib import Path

from kasumi.config import Settings, load
from kasumi.core.attachments import attachment_labels
from kasumi.core.commands import parse
from kasumi.core.conversation import Message, Peer
from kasumi.management.archive import _LINK
from kasumi.management.portraits import Portrait, Portraits

_HEADER = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (.*?)(?:\(([^()\s]+)\)|<([^<>\s]+)>)$")
_MEDIA = re.compile(r"\[(?:图片|视频|语音|动画表情|文件|附件|表情|聊天记录)\]")
_PERSONAL = re.compile(
    r"[\w.+-]{1,64}@[\w.-]{1,255}\.\w{1,32}|(?<!\d)\d{7,18}[xX]?(?!\d)|"
    r"(?i:sk-[\w-]{15,}|(?:Bearer|Bot)\s+[A-Za-z0-9._-]{20,})"
)
QQ_TIME = timezone(timedelta(hours=8))


@dataclass(frozen=True, repr=False, slots=True)
class Line:
    stamp: int
    author: str
    label: str
    body: str
    media: bool
    kind: str


def _clean(s: str) -> str:
    s = _LINK.sub("[链接]", attachment_labels(s.replace("\0", "")))
    return _PERSONAL.sub("[已隐去]", s).strip()


def _line(stamp: int, account: str, display: str, lines: list[str]) -> Line:
    # Never transfer or use an exported QQ number/email as a bot OpenID.
    author = hashlib.sha256(("qq-txt\0" + account).encode()).hexdigest()
    label = _clean(display)[:40]
    body = _clean("\n".join(lines)) or "[空消息]"
    kind = "import"
    if display == "系统消息":
        kind = "system"
    elif command := parse(body):
        body, kind = f"[命令 /a {command.name}]", "command"
    return Line(stamp, author, label, body, bool(_MEDIA.search(body)), kind)


def parse_export(source: Path, *, zone: timezone = QQ_TIME) -> Iterator[Line]:
    """One standard UTF-8 QQ export. Blank lines and empty display names are valid."""
    stamp = 0
    display = account = ""
    body: list[str] = []
    with source.open(encoding="utf-8-sig") as stream:
        preamble = []
        for line in stream:
            line = line.removesuffix("\n")
            if m := _HEADER.fullmatch(line):
                if stamp:
                    yield _line(stamp, account, display, body)
                elif sum(s.startswith(("消息对象:", "消息对象：")) for s in preamble) != 1:
                    raise ValueError("需要一个 QQ 群的标准文本导出")
                when = int(datetime.fromisoformat(m[1]).replace(tzinfo=zone).timestamp())
                if when < stamp:
                    raise ValueError("记录未按时间排列或包含嵌套的导出文件")
                stamp, display, account = when, m[2], m[3] or m[4]
                body = []
            elif stamp:
                if (
                    line.startswith(("消息对象:", "消息对象："))
                    and body
                    and body[-1].startswith("====")
                ):
                    raise ValueError("请一次只导入一个群")
                body.append(line)
            elif len(preamble) < 64:
                preamble.append(line)
            else:
                raise ValueError("未识别到 QQ 导出文件头")
    if not stamp:
        raise ValueError("未找到 QQ 消息")
    yield _line(stamp, account, display, body)


def prepare(source: Path, dest: Path) -> int:
    """Produce a private transport file without raw account keys or signed links."""
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as out:
            count = 0
            for item in parse_export(source):
                out.write((json.dumps(astuple(item), ensure_ascii=False) + "\n").encode())
                count += 1
            return count


def records(path: Path) -> Iterator[Line]:
    with gzip.open(path, "rt", encoding="utf-8") as source:
        for encoded in source:
            item = Line(*json.loads(encoded))
            if (
                not re.fullmatch(r"[a-f0-9]{64}", item.author)
                or item.kind not in {"import", "command", "system"}
                or type(item.stamp) is not int
                or type(item.media) is not bool
                or not isinstance(item.body, str)
                or not isinstance(item.label, str)
            ):
                raise ValueError("无效的 QQ 导出记录")
            yield item


def normalized(text: str) -> str:
    text = text.partition("\n[引用]\n")[0].partition(" [附件 ")[0]
    text = _MEDIA.sub("", _clean(text)).replace("[空消息]", "")
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def eligible(cfg: Settings, group: str) -> bool:
    return bool(
        cfg.qq.app_id
        and cfg.history.record_all
        and cfg.history.profiles
        and group in cfg.qq.full_groups
        and group in cfg.history.model_search_groups
        and cfg.access.groups
        and (not cfg.access.allowed_groups or group in cfg.access.allowed_groups)
    )


@dataclass(repr=False)
class Match:
    target: str
    start: int
    links: dict[str, str]
    evidence: dict[str, int]
    counts: Counter
    digest: str
    duplicates: set[int] = field(default_factory=set)


def _overlap(db: sqlite3.Connection, cfg: Settings, match: Match, pending: dict[int, Line]):
    """Consume a live event at most once, preferring exact seconds and exact bodies."""
    if not pending:
        return
    target = match.target
    live = defaultdict(list)
    for n, stamp, user, label, body, media in db.execute(
        "SELECT h.n,h.stamp,h.sender,h.label,h.body,h.media FROM qq_history h "
        "JOIN qq_history_meta m USING(n) WHERE h.bot=? AND h.room=? AND h.stamp<=? "
        "AND m.kind IN ('message','ambient','reply','command') ORDER BY h.stamp,h.n",
        (cfg.qq.app_id, "g:" + target, max(row.stamp for row in pending.values()) + 2),
    ):
        live[stamp].append((n, user, _clean(label), normalized(body), media))
    # A short message alone is poor evidence. Multiple independent matches, with
    # an exact display name AND second AND text, can corroborate a sparse author.
    corroboration = defaultdict(set)
    candidates = defaultdict(set)
    reverse = defaultdict(set)
    for line in pending.values():
        if not line.label or line.kind != "import":
            continue
        text = normalized(line.body)
        for _, user, label, body, _ in live[line.stamp]:
            if line.label == label and text and text == body and "[" not in text:
                candidates[line.author].add(user)
                reverse[user].add(line.author)
                corroboration[line.author, user].add((line.stamp, text))
    reserved = set(match.links.values())
    for (author, user), pairs in corroboration.items():
        if (
            author not in match.links
            and user not in reserved
            and user != "bot"
            and len(candidates[author]) == len(reverse[user]) == 1
            and len({t for t, _ in pairs}) >= 3
            and len({w for _, w in pairs}) >= 2
        ):
            match.links[author] = user
            match.evidence[author] = len(pairs)
    used = set()
    nearby = (-1, 1, -2, 2)
    for exact, offsets in ((True, (0,)), (True, nearby), (False, (0,)), (False, nearby)):
        for pos, line in pending.items():
            if pos in match.duplicates or line.kind == "system":
                continue
            sender = match.links.get(line.author)
            text = normalized(line.body)
            matches = []
            for offset in offsets:
                if offset and not sender:
                    continue
                for n, user, label, body, media in live[line.stamp + offset]:
                    if n in used or (
                        user != sender if sender else label != line.label or not label
                    ):
                        continue
                    if exact:
                        if (text and text == body) or (
                            not text and not body and (not offset or media)
                        ):
                            matches.append(n)
                    else:
                        # QQ may discard an @, the exported client may show a bare
                        # photo/empty placeholder, and their timestamps can drift.
                        contained = bool(text and body and (body in text or text in body))
                        if (
                            (line.media and (media or (not text and not body)))
                            or (
                                "@" in line.body
                                and (contained or (not offset and ("@" in body or not body)))
                            )
                            or (
                                not offset
                                and sender
                                and (
                                    sender == "bot"
                                    or line.body == "[空消息]"
                                    or (contained and min(len(text), len(body)) >= 4)
                                )
                            )
                        ):
                            matches.append(n)
            if matches:
                used.add(matches[0])
                match.duplicates.add(pos)


def examine(db: sqlite3.Connection, cfg: Settings, path: Path) -> Match:
    """Match unique, nontrivial texts at the same second, never nicknames alone."""
    groups = [g for g in set(cfg.qq.full_groups) if eligible(cfg, g)]
    lookup = defaultdict(list)
    starts = {}
    for group in groups:
        rows = db.execute(
            "SELECT h.stamp,h.sender,h.body FROM qq_history h JOIN qq_history_meta m USING(n) "
            "WHERE h.bot=? AND h.room=? AND m.kind IN ('message','ambient','reply')",
            (cfg.qq.app_id, "g:" + group),
        )
        for stamp, sender, body in rows:
            starts[group] = min(starts.get(group, stamp), stamp)
            lookup[stamp, normalized(body)].append((group, sender))
    if not lookup:
        raise ValueError("没有可核对的群记录")
    earliest = min(starts.values())
    unique = defaultdict(set)
    overlap = {}
    for pos, line in enumerate(records(path), 1):
        if line.stamp < earliest - 2:
            continue
        overlap[pos] = line
        if line.kind != "import":
            continue
        body = normalized(line.body)
        if len(body) >= 4 and "[" not in body and len(lookup.get((line.stamp, body), ())) == 1:
            unique[line.stamp, body].add(line.author)
    support = defaultdict(set)
    counts = Counter()
    for key, authors in unique.items():
        if len(authors) == 1:
            ((group, sender),) = lookup[key]
            counts[group] += 1
            support[group, next(iter(authors)), sender].add(key)
    if not counts:
        raise ValueError("没有匹配的群，停止补录")
    group, best = counts.most_common(1)[0]
    if best < 10 or best < 5 * (sum(counts.values()) - best):
        raise ValueError("重叠记录不足以唯一确定群")
    forward, reverse, evidence = defaultdict(set), defaultdict(set), {}
    for (target, author, sender), anchors in support.items():
        if target != group:
            continue
        forward[author].add(sender)
        reverse[sender].add(author)
        texts = {text for _, text in anchors}
        if (
            len(texts) >= 2
            and len({stamp for stamp, _ in anchors}) >= 2
            and sum(map(len, texts)) >= 12
        ):
            evidence[author] = len(anchors)
    links = {}
    for author, senders in forward.items():
        if author in evidence and len(senders) == 1:
            sender = next(iter(senders))
            if len(reverse[sender]) == 1:
                links[author] = sender
    result = Match(group, starts[group], links, evidence, counts, checksum(path))
    _overlap(
        db, cfg, result, {i: row for i, row in overlap.items() if row.stamp >= result.start - 2}
    )
    return result


def checksum(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _schema(db: sqlite3.Connection):
    if db.in_transaction:
        raise ValueError("导入需要独立数据库连接")
    db.executescript("""
        PRAGMA foreign_keys=ON;
        CREATE TABLE IF NOT EXISTS qq_import_batches(
            batch TEXT PRIMARY KEY,bot TEXT NOT NULL,room TEXT NOT NULL,
            through INTEGER NOT NULL DEFAULT 0,finished INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS qq_import_rows(
            n INTEGER PRIMARY KEY REFERENCES qq_history(n) ON DELETE CASCADE,
            batch TEXT NOT NULL REFERENCES qq_import_batches(batch) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS by_import_batch ON qq_import_rows(batch);
        CREATE TABLE IF NOT EXISTS qq_import_highlights(
            n INTEGER PRIMARY KEY REFERENCES qq_import_rows(n) ON DELETE CASCADE
        );
    """)


def _entries(path: Path, cfg: Settings, match: Match):
    """Preserve multiplicity even for two identical messages sent in the same second."""
    last = 0
    repeats = Counter()
    prefix = f"qq-export:{cfg.qq.app_id}:{match.target}:"
    for pos, line in enumerate(records(path), 1):
        if line.stamp != last:
            repeats.clear()
            last = line.stamp
        key = hashlib.sha256((prefix + line.author).encode()).digest()
        fingerprint = hashlib.blake2s(f"{line.stamp}\0{line.body}".encode(), key=key).digest()
        repeats[fingerprint] += 1
        mid = b"txt\0" + fingerprint + repeats[fingerprint].to_bytes(4)
        uid = match.links.get(line.author, "export_" + key.hex()[:32])
        yield pos, line, Peer(cfg.qq.app_id, uid, match.target), mid


def apply_export(
    db: sqlite3.Connection,
    cfg: Settings,
    path: Path,
    match: Match,
    group: str,
    *,
    highlights: frozenset[int] = frozenset(),
) -> str:
    """Append in short, resumable transactions. Never advance the live observer cursor."""
    if group != match.target or not eligible(cfg, group) or checksum(path) != match.digest:
        raise ValueError("导入文件或目标群已改变")
    _schema(db)
    bot, target = cfg.qq.app_id, "g:" + group
    batch = hashlib.sha256(f"{bot}:{target}:{match.digest}".encode()).hexdigest()
    with db:
        db.execute(
            "INSERT OR IGNORE INTO qq_import_batches(batch,bot,room) VALUES(?,?,?)",
            (batch, bot, target),
        )
    through, finished = db.execute(
        "SELECT through,finished FROM qq_import_batches WHERE batch=?", (batch,)
    ).fetchone()
    if finished:
        return batch
    profiles = Portraits(db, cfg.history, cfg.access, bot)
    for chunk in batched(_entries(path, cfg, match), 250):
        if chunk[-1][0] <= through:
            continue
        changed: dict[Peer, Portrait] = {}
        with db:
            db.execute("BEGIN IMMEDIATE")
            for pos, line, peer, mid in chunk:
                if pos <= through or pos in match.duplicates or not peer.allowed(cfg.access):
                    continue
                if db.execute(
                    "SELECT 1 FROM qq_history_refs WHERE mid=? LIMIT 1", (mid,)
                ).fetchone():
                    continue
                kind = "import_bot" if peer.user == "bot" else line.kind
                cur = db.execute(
                    "INSERT INTO qq_history(bot,room,peer,sender,label,body,media,stamp) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        bot,
                        target,
                        peer.key,
                        peer.user,
                        line.label,
                        line.body,
                        line.media,
                        line.stamp,
                    ),
                )
                n = cur.lastrowid
                db.execute("INSERT INTO qq_history_refs(n,mid,files) VALUES(?,?,'')", (n, mid))
                db.execute("INSERT INTO qq_history_meta(n,kind) VALUES(?,?)", (n, kind))
                db.execute("INSERT INTO qq_import_rows(n,batch) VALUES(?,?)", (n, batch))
                if kind == "import":
                    if pos in highlights and line.author in match.links:
                        # A bookmark never supplies text, a person or a verdict.
                        db.execute("INSERT INTO qq_import_highlights(n) VALUES(?)", (n,))
                    if peer not in changed:
                        changed[peer] = profiles._get(peer) or Portrait(line.stamp, line.stamp)
                    msg = Message(
                        peer,
                        "",
                        line.body,
                        ambient=True,
                        sender=line.label,
                        attachment_present=line.media,
                    )
                    changed[peer].update(msg, n, line.stamp)
            for peer, person in changed.items():
                profiles._save(peer, person)
            db.execute(
                "UPDATE qq_import_batches SET through=? WHERE batch=?", (chunk[-1][0], batch)
            )
        # Let foreground QQ jobs acquire the writer between chunks.
        time.sleep(0.005)
    with db:
        db.execute("UPDATE qq_import_batches SET finished=1 WHERE batch=?", (batch,))
    return batch


def undo_export(db: sqlite3.Connection, cfg: Settings, batch: str) -> int:
    """Remove only this import. Preserve later messages, identity links and profile clears."""
    _schema(db)
    bot = cfg.qq.app_id
    profiles = Portraits(db, cfg.history, cfg.access, bot)
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT room FROM qq_import_batches WHERE bot=? AND batch=?", (bot, batch)
        ).fetchone()
        if not row:
            raise ValueError("找不到本机器人的导入批次")
        target = row[0]
        authors = db.execute(
            "SELECT DISTINCT sender FROM qq_import_rows JOIN qq_history USING(n) JOIN qq_history_meta USING(n) "
            "WHERE batch=? AND bot=? AND room=? AND kind='import'",
            (batch, bot, target),
        ).fetchall()
        removed = db.execute(
            "DELETE FROM qq_history WHERE bot=? AND room=? AND n IN "
            "(SELECT n FROM qq_import_rows WHERE batch=?)",
            (bot, target, batch),
        ).rowcount
        for (uid,) in authors:
            peer = Peer(bot, uid, target[2:])
            if profiles._get(peer) is None:
                continue
            person = None
            for n, label, text, media, stamp, kind in db.execute(
                "SELECT n,label,body,media,stamp,kind FROM qq_history JOIN qq_history_meta USING(n) "
                "WHERE bot=? AND peer=? AND sender=? AND hidden=0 AND kind IN ('import','ambient','message') "
                "ORDER BY stamp,n",
                (bot, peer.key, uid),
            ):
                person = person or Portrait(stamp, stamp)
                msg = Message(
                    peer,
                    "",
                    text.partition("\n[引用]\n")[0].partition(" [附件 ")[0],
                    sender=label,
                    attachment_present=bool(media),
                    ambient=kind != "message",
                )
                person.update(msg, n, stamp)
            if person:
                profiles._save(peer, person)
            else:
                db.execute("DELETE FROM qq_portraits WHERE peer=?", (peer.key,))
        db.execute("DELETE FROM qq_import_batches WHERE batch=? AND bot=?", (batch, bot))
    return removed


def backup(db: sqlite3.Connection, dest: Path) -> None:
    """Use SQLite's online backup API so foreground event delivery can continue."""
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.close(os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    with closing(sqlite3.connect(dest)) as copy:
        db.backup(copy, pages=256)
        if copy.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("归档备份校验失败")


def main():
    parser = argparse.ArgumentParser(
        description="从单个 QQ 群的标准 TXT 导出补齐历史和画像，仅限部署端使用。"
    )
    subs = parser.add_subparsers(dest="action", required=True)
    prepare_cmd = subs.add_parser("prepare", help="本地移除账号字段和临时链接，生成私有传输文件")
    prepare_cmd.add_argument("source", type=Path)
    prepare_cmd.add_argument("dest", type=Path)
    subs.add_parser("inspect", help="只读核对群、身份与重叠数量").add_argument("file", type=Path)
    apply_cmd = subs.add_parser("apply", help="先备份，再写入指定群")
    apply_cmd.add_argument("file", type=Path)
    apply_cmd.add_argument("--group", required=True, help="必须与重叠发言匹配的目标群 OpenID")
    undo_cmd = subs.add_parser("undo", help="撤销指定导入批次并重算相关画像")
    undo_cmd.add_argument("batch")
    args = parser.parse_args()
    if args.action == "prepare":
        print(f"已准备 {prepare(args.source, args.dest)} 条，传输文件仍含聊天内容，请妥善保管。")
        return
    cfg = load()
    mode = "ro" if args.action == "inspect" else "rw"
    with closing(
        sqlite3.connect(f"{cfg.database.resolve().as_uri()}?mode={mode}", uri=True, timeout=10)
    ) as db:
        if args.action != "undo":
            match = examine(db, cfg, args.file)
            print(
                f"匹配 full_groups 中第 {cfg.qq.full_groups.index(match.target) + 1} 个群 · "
                f"同秒正文匹配 {match.counts[match.target]} · 关联账号 {len(match.links)} · 已有 {len(match.duplicates)}"
            )
            if args.action == "inspect":
                return
            if args.group != match.target:
                raise ValueError("指定群与重叠记录不符")
        dest = cfg.home / "backups" / f"qq-history-{time.time_ns()}.sqlite3"
        backup(db, dest)
        print(f"已校验备份 {dest}")
        if args.action == "undo":
            print(f"已撤销 {undo_export(db, cfg, args.batch)} 条")
        else:
            batch = apply_export(db, cfg, args.file, match, args.group)
            added = db.execute(
                "SELECT count(*) FROM qq_import_rows WHERE batch=?", (batch,)
            ).fetchone()[0]
            print(f"批次 {batch} · 已补录 {added} 条")


if __name__ == "__main__":
    main()
