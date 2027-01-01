"""A record of observable exchanges and explicit boundaries, never a closeness score."""

import re
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass

from kasumi.companion import rooms, store
from kasumi.config import Settings
from kasumi.core.conversation import Peer
from kasumi.management.archive import room
from kasumi.management.authorship import indirect, outer_text
from kasumi.management.temporal import calendar_day

# Restrictive requests take precedence within a single message. Positive statements
# change conversational style only. No entry here grants a tool or sending permission.
_CHOICES = {
    "tease": ("轻松时可以互相打趣，仍以当下语气为准", "避免调侃、开玩笑或挖苦"),
    "advice": ("聊困扰时可以直接给建议", "人家想被听见，先听，不主动讲道理"),
    "follow": ("可在相关话题下自然跟进", "不要主动追问或催进度"),
    "contact": ("已解除个人静默要求", "不要主动联系或接话"),
    "topic": ("可以继续聊新的内容", "对方要求结束话题，旧事不要重提"),
}
_RULES = {
    "tease": (
        r"(?:可以|随便|欢迎|尽管)(?:跟我|和我|拿我)?(?:开玩笑|吐槽我|调侃我|玩梗)",
        r"(?:别|不要|不许|不可以|避免|不喜欢|别老).{0,12}(?:开玩笑|吐槽|调侃|玩梗|阴阳|取笑)",
    ),
    "advice": (
        r"(?:请|可以|希望你)(?:直接|多)?(?:给我建议|帮我出主意)",
        r"(?:别|不需要|不要|不用).{0,8}(?:建议|讲道理|分析)|(?:你|就)?听我(?:说完|吐槽)就好",
    ),
    "follow": (
        r"(?:下次|以后|可以|记得).{0,6}(?:问问我|提醒我|问我进度)",
        r"(?:不(?:想|要|用|许)|别).{0,7}(?:追问|催|问我|再问|提醒)",
    ),
    "contact": (
        r"^(?:现在|以后)?可以(?:继续|再)?主动(?:联系我|找我|发消息)[。！!]*$",
        r"(?:不(?:再|要|用|许)|别).{0,8}(?:打扰|主动找|主动联系|主动发|发私信|发消息|插话|联系我)|停止(?:主动)?(?:联系|私聊|推送)",
    ),
    "topic": (
        r"^(?:我们|咱们)?(?:可以|想)?(?:再|继续)聊",
        r"(?:别|不(?:愿|想|要|用|许)).{0,6}(?:再提|重提|聊这个|再聊|再说|再讨论|再讲)|(?:换个话题|到此为止|打住|这事算了|别提了)",
    ),
}


def install(db: sqlite3.Connection):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS companion_choices(
            peer TEXT NOT NULL, category TEXT NOT NULL, n INTEGER NOT NULL REFERENCES qq_history(n) ON DELETE CASCADE,
            declined INTEGER NOT NULL, PRIMARY KEY(peer,category)
        );
        CREATE INDEX IF NOT EXISTS companion_choices_by_n ON companion_choices(n);
    """)
    for name, event in (
        ("hide", "AFTER UPDATE OF hidden,kind ON qq_history_meta"),
        ("meta", "BEFORE DELETE ON qq_history_meta"),
        ("edit", "AFTER UPDATE OF bot,room,peer,sender,body,stamp ON qq_history"),
    ):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS companion_choices_{name} {event}
            BEGIN DELETE FROM companion_choices WHERE n=old.n; END""")


def choices(text: str) -> dict[str, bool]:
    """Only a direct statement, not a quote or guesses about a third party."""
    line = store.clean(outer_text(text).replace("私聊", "联系"))
    # "开玩笑" in an account of someone else's statement is indirect evidence.
    # Here it is itself the subject of a request about the bot's tone.
    if (
        not line
        or indirect(re.sub("开玩笑|玩梗", "打趣", line))
        or re.search(r"他说|她说|转述|假如|举例|如果|例如|[「『“\"]", line)
    ):
        return {}
    result = {}
    for category, (yes, no) in _RULES.items():
        if re.search(no, line):
            result[category] = True
        elif re.search(yes, line) and not re.search(r"不可以|[?？]|[吗么嘛呢][。！!]*$", line):
            result[category] = False
    return result


def note(db: sqlite3.Connection, peer: Peer, n: int, text: str):
    values = choices(text)
    if not values:
        return
    row = db.execute("SELECT substr(body,1,512) FROM qq_history WHERE n=?", (n,)).fetchone()
    if not row or values != choices(row[0]):
        return
    db.executemany(
        """INSERT INTO companion_choices(peer,category,n,declined)
        SELECT h.peer,?,h.n,? FROM qq_history h JOIN qq_history_meta m USING(n)
        WHERE h.n=? AND h.bot=? AND h.room=? AND h.peer=? AND h.sender=?
        AND m.hidden=0 AND m.kind='message' AND h.media=0
        ON CONFLICT(peer,category) DO UPDATE SET n=excluded.n,declined=excluded.declined
        WHERE excluded.n>companion_choices.n""",
        [
            (kind, flag, n, peer.bot, room(peer), peer.key, peer.user)
            for kind, flag in values.items()
        ],
    )


@dataclass(frozen=True)
class Boundaries:
    entries: dict[str, tuple[int, bool]]

    def blocks(self, *categories: str) -> bool:
        return any(self.entries.get(k, (0, False))[1] for k in categories)

    @property
    def cutoff(self) -> int:
        return self.entries.get("topic", (0, False))[0]

    def guidance(self) -> str:
        return "。".join(_CHOICES[k][flag] for k, (_, flag) in sorted(self.entries.items()))


def boundaries(db: sqlite3.Connection, peer: Peer, before: int = store.END) -> Boundaries:
    rows = db.execute(
        """SELECT c.category,c.n,c.declined FROM companion_choices c
        CROSS JOIN qq_history h ON h.n=c.n CROSS JOIN qq_history_meta m ON m.n=c.n
        WHERE c.peer=? AND h.peer=c.peer AND h.bot=? AND h.room=? AND h.sender=?
        AND c.n<? AND m.hidden=0 AND m.kind='message'""",
        (peer.key, peer.bot, room(peer), peer.user, before),
    )
    return Boundaries({kind: (n, bool(flag)) for kind, n, flag in rows if kind in _CHOICES})


def shared(turns: list[store.Turn], query: str, *, proactive: bool) -> list[str]:
    from kasumi.companion.context import keys

    topic = keys(query)
    pairs = [
        t for t in turns if t.cause and t.direct and not indirect(t.heard) and not choices(t.heard)
    ]
    direct = not proactive and re.search(r"咱俩|我们上次|一起聊|还记得|你和我|我跟你", query)
    if not pairs:
        return []
    options = [(len(topic & keys(t.heard + " " + t.said)), t.reply, t) for t in pairs]
    score, _, best = max(options)
    if not score and not direct:
        return []
    days = {calendar_day(t.stamp) for n, _, t in options if n and keys(t.heard) & topic}
    recurrent = "对方曾在多天提到相关话题。" if len(days) >= 2 else ""
    return [f"{recurrent}{calendar_day(best.stamp)} 这位发言者当时对你说「{best.heard[:68]}」"]


def pages(db: sqlite3.Connection, cfg: Settings) -> dict[str, dict[str, str]]:
    from kasumi.companion import ideas as thoughts
    from kasumi.companion.intents import LABELS
    from kasumi.management.library import _plain

    docs = {}
    for target in sorted(rooms(cfg)):
        by_user = defaultdict(list)
        for t in store.read(
            db, cfg, target, "t.cause IS NOT NULL ORDER BY t.reply DESC LIMIT 1200", ()
        ):
            if t.direct:
                by_user[t.peer].append(t)
        for peer, pairs in by_user.items():
            scope = store.room_id(peer.bot, target)[:8]
            entries = boundaries(db, peer)
            summary = [
                f"- #{n} {_CHOICES[key][flag]}" for key, (n, flag) in entries.entries.items()
            ]
            exchanges = [
                f"- {calendar_day(t.stamp)} · 对方 #{t.cause} {_plain(t.heard[:88])} · 我 #{t.reply} {_plain(t.said[:88])}"
                for t in pairs[:60]
                if t.reply > entries.cutoff
            ]
            ideas = [
                f"- #{n} · {calendar_day(due)} 至 {calendar_day(end - 1)} · {LABELS[kind]} · {_plain(topic)}"
                for n, due, end, kind, topic in db.execute(
                    "SELECT n,due,expires,kind,topic FROM companion_intents WHERE peer=? AND state='pending' AND expires>? AND n>? ORDER BY due LIMIT 12",
                    (peer.key, int(time.time()), entries.cutoff),
                )
                if not entries.blocks("follow", "topic", "contact") and kind in LABELS
            ]
            drafts = [
                f"- #{idea.reply} · {thoughts.LABELS[idea.kind]} · {_plain(idea.thought)}"
                for idea in thoughts.pending(
                    db, cfg, peer, store.END, int(time.time()), listing=True
                )
            ]
            notes = "# 以后想接着聊的事\n\n" + "\n".join(ideas) + "\n"
            if drafts:
                notes += "\n## 还没说出口的设想\n\n" + "\n".join(drafts) + "\n"
            docs[store.room_id(peer.bot, peer.key)] = {
                "INTENTIONS.md": notes,
                "TOGETHER.md": f"# 同一聊天的往来 · {scope}\n\n" + "\n".join(exchanges) + "\n",
                "BOUNDARIES.md": "# 对方明确表达的相处偏好\n\n" + "\n".join(summary) + "\n",
            }
    return docs
