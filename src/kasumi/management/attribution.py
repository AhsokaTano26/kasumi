"""Bounded, room-local checks before treating an utterance as personal evidence."""

import re
import sqlite3
import unicodedata

from kasumi.management.authorship import contextual, outer_text

END = 2**63 - 1
_CLAIM = re.compile(
    r"我|喜欢|讨厌|不爱|偏好|爱好|想吃|叫[我他她]|习惯|在学|最爱|更爱|擅长|平时|每次|一直|最近|其实|爱吃"
)
_CORRECTION = re.compile(
    r"^(?:我|刚才|刚刚|上面|刚|那句|这句|前面|那条|那句话|说的|说|是|在|只|就|那|这|个|纯属|"
    r"其实|只是|随口|单纯|开个|开|了一?个?|[，,。\s]){0,12}"
    r"(?:复读|玩梗|接梗|玩笑|反话|反讽|开个?玩笑|骗你的|别当真|口嗨|开涮|模仿|台词|不是我说的)"
)
_KINDS = {"message", "ambient", "reply", "import", "import_bot"}


def _plain(text: str) -> str:
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", outer_text(text)).casefold())


def _parent(db, bot, room, n, ignored):
    # A hidden original still makes a reused index ambiguous. Do not fall back
    # to the sender, the file name or the nearest message in the room.
    rows = db.execute(
        """SELECT h.n,h.sender,substr(h.body,1,1024),m.hidden,m.kind
        FROM qq_history_refs child JOIN qq_history_refs p ON p.idx=child.parent
        JOIN qq_history h ON p.n=h.n LEFT JOIN qq_history_meta m ON m.n=h.n
        WHERE child.n=? AND h.bot=? AND h.room=? AND h.n<child.n LIMIT 2""",
        (n, bot, room),
    ).fetchall()
    if len(rows) != 1:
        return None
    number, uid, text, hidden, kind = rows[0]
    if not hidden and kind in _KINDS and uid not in ignored:
        return number, uid, text
    return None


def check(
    db: sqlite3.Connection,
    bot: str,
    room: str,
    n: int,
    user: str,
    stamp: int,
    raw: str,
    before: int = END,
    ignored: frozenset[str] = frozenset(),
    *,
    thorough: bool = False,
) -> str:
    """Return a fixed reason, never a neighbour's words, ID, or attribution."""
    text = outer_text(raw)
    reason = "玩笑或指代依赖语境" if contextual(text) else ""
    if not room.startswith("g:") or not text or n >= before:
        return reason
    if not thorough and not _CLAIM.search(text):
        return reason
    phrase = _plain(text)

    def repeats(speaker, body):
        if speaker == user or len(phrase) < 4:
            return False
        original = _plain(body)
        if phrase == original:
            return True
        if phrase not in original:
            return False
        return len(phrase) >= 8 or any(
            phrase == _plain(part)
            for part in re.split(r"[。！？!?\n，,：:“”「」]", outer_text(body))
        )

    # A quote can point to an earlier day or a different observer batch.
    # Every hop must be independently verified and strictly earlier.
    cursor = n
    for _ in range(3):
        parent = _parent(db, bot, room, cursor, ignored)
        if not parent:
            break
        cursor, speaker, content = parent
        if repeats(speaker, content):
            return "疑似复读引用链中的话"

    # Search the actual discussion, including other speakers. Row numbers
    # alone do not give chronological order after importing old QQ messages.
    prior = db.execute(
        """SELECT h.sender,substr(h.body,1,1024),m.kind FROM qq_history h
        JOIN qq_history_meta m USING(n) WHERE h.bot=? AND h.room=? AND h.n<?
        AND h.stamp>=? AND (h.stamp,h.n)<(?,?) AND m.hidden=0
        ORDER BY h.stamp DESC,h.n DESC LIMIT 32""",
        (bot, room, before, stamp - 120, stamp, n),
    )
    for speaker, content, kind in prior:
        if kind in _KINDS and speaker not in ignored and repeats(speaker, content):
            return "疑似复读前文"

    # Someone else's reaction is never a retraction. An unthreaded correction
    # can apply only to this speaker's immediately preceding remark.
    following = db.execute(
        """SELECT h.n,h.sender,substr(h.body,1,160),r.parent,m.kind
        FROM qq_history h JOIN qq_history_meta m USING(n) LEFT JOIN qq_history_refs r USING(n)
        WHERE h.bot=? AND h.room=? AND h.n<? AND (h.stamp,h.n)>(?,?)
        AND h.stamp<=? AND m.hidden=0 ORDER BY h.stamp,h.n LIMIT 16""",
        (bot, room, before, stamp, n, stamp + 120),
    )
    direct = True
    for number, speaker, content, reply, kind in following:
        if speaker != user or kind not in _KINDS:
            continue
        if _CORRECTION.search(outer_text(content)):
            parent = _parent(db, bot, room, number, ignored) if reply else None
            if (direct and not reply) or (parent and parent[0] == n):
                return "本人随后说明在开玩笑或复读"
        direct = False
    return reason
