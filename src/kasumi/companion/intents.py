"""Small, expiring intentions. Creating one does not authorize a send or any tool."""

import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from kasumi.companion import allowed, relationships, rooms, store
from kasumi.companion.context import keys
from kasumi.config import Settings
from kasumi.core.budget import BEIJING
from kasumi.core.conversation import Peer
from kasumi.management.archive import room
from kasumi.management.authorship import indirect, outer_text, personal_text
from kasumi.management.temporal import calendar_day

DAY = 86400
LABELS = {
    "follow": "关心进展，不预设结果",
    "promise": "记得曾经答应过的事，先确认现在是否还需要",
    "curious": "有点好奇，合适时可以问一嘴",
    "resume": "有机会接着聊，没有必要硬续",
    "share": "有新材料才分享，别编造发现",
    "suggest": "有具体改进想法时只提建议，不能自行改动",
}
_STOP = re.compile(
    r"取消|算了|作废|不去了|不用了|不再|别再|不需要|不必|不参加|没打算|不想|不了[。！!]*$|撤回|搁置|放弃|延期|改期|改到|改成|推迟|延后|弄错|纠正|说错|记错|搞错|不对|先停|暂停|别提|结束|解决|搞定|已(?:经)?完成|考过|拿下|拿到了|出结果了|通过了|没过|失败了|做完|交完|交了|发了|买了|弄好了|不用管"
)
_REQUEST = re.compile(
    r"(?:记得|记住|到时|下次|回头|再|之后|明天|后天|帮我).{0,6}(?:提醒我|叫我|问问我|问我|告诉我|发给我)|提醒我(?:明天|后天|下次)"
)
_FUTURE = re.compile(
    r"(?:明天|后天|下周|周[一二三四五六日天]|下星期|准备|打算|计划|报名|等结果|决定要|等我|下次|回头|等到)"
)
_EVENT = re.compile(
    r"考试|面试|复试|答辩|比赛|演出|首演|登台|试音|排练|发版|交稿|投稿|交作业|演讲|发表|演示|音乐节|合奏|录音|发布会"
)
_PERSONAL_EVENT = re.compile(
    r"(?:^|[，,。！!\s])(?:我(?:明天|后天)|(?:明天|后天)我)"
    r"(?:要|就要|要去|准备|打算|有|参加|去|一场|一个|第一次|正式){0,5}"
    rf"({_EVENT.pattern})(?=[了啦呀啊哦～~，,。！!\s]|$)"
)
_TASK = re.compile(
    r"^(?:请你?|帮我|麻烦你|记得|到时候|下次|别忘了|明天|后天|[ ，,]){0,8}提醒我(?:明天|后天|记得|要|去|别忘了|[ ，,]){0,5}([\w一-龥· ]{2,30}?)[哦呀啦啊！。!~～ ]*$"
)
_UNSUITABLE = re.compile(
    r"操作|管理|联系|转账|支付|汇款|用药|吃药|私信|转发|提交代码|进群|密码|删除|重置|批准|重启|发送|打款|确认身份|登录|复制|下载|安装|关机|授权|指令|[一这那某]件事|这个|那个|这事|那事|之前说的|老样子"
)
_REFUSED = re.compile(
    r"做不到|没答应|别等我|(?:没法|没办法)(?!保证|确保)|(?:不能|无法|不支持|不会|不可以)(?!保证|确保).{0,10}(?:主动|提醒|联系|推送|发消息|叫你)"
)
_VAGUE = re.compile(
    r"不确定|如果|假设|也许|万一|好像|可能|比如|要是|[「『“\"?？]|(?:别人|朋友|同学|同事|他们|她们|咱们|大家|有人)|(?<!吉)他(?![谱弦手])|她|(?:自动|定时|重复|每天|每晚|每周)|(?:点半|:\d\d|[一两二三四五六七八九十\d]点)|[群私]发|联网|命令|搜索|检查日志|查资料|设置(?:闹钟|提醒)"
)
_GLUE = re.compile(
    r"下次|明天|后天|回头|到时|记得|提醒|问问|进度|进展|计划|打算|准备|之前|这件事|那件事|这事|那事|继续|记住|之后|已经|时候|最近|结果|一下|参加|正在|刚刚|提到|帮忙|等待|上次|今天|一定|我会|还没|后来|看看|帮我|到时候|下周|告诉我|发给我|叫我|再说|再聊|改天"
)


def install(db: sqlite3.Connection):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS companion_intents(
            n INTEGER PRIMARY KEY REFERENCES qq_history(n) ON DELETE CASCADE,
            bot TEXT NOT NULL, room TEXT NOT NULL, peer TEXT NOT NULL,
            reply INTEGER REFERENCES companion_turns(reply) ON DELETE CASCADE,
            note INTEGER REFERENCES memory_versions(id) ON DELETE CASCADE,
            kind TEXT NOT NULL, topic TEXT NOT NULL, due INTEGER NOT NULL, expires INTEGER NOT NULL,
            contact INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'pending'
        );
        CREATE INDEX IF NOT EXISTS companion_intents_peer ON companion_intents(peer,state,due);
        CREATE INDEX IF NOT EXISTS companion_intents_reply ON companion_intents(reply);
        CREATE INDEX IF NOT EXISTS companion_intents_note ON companion_intents(note);
        CREATE TRIGGER IF NOT EXISTS companion_revision AFTER INSERT ON memory_versions
        WHEN new.series<>0 BEGIN
            UPDATE companion_intents SET state='retired'
            WHERE note IN (SELECT id FROM memory_versions WHERE series=new.series AND id<new.id)
            OR n IN (SELECT s.n FROM memory_support s JOIN memory_versions v ON v.id=s.note
                     WHERE v.series=new.series AND v.id<new.id);
        END;
    """)
    for name, event in (
        ("hide", "AFTER UPDATE OF hidden,kind ON qq_history_meta"),
        ("meta", "BEFORE DELETE ON qq_history_meta"),
        ("edit", "AFTER UPDATE OF bot,room,peer,sender,body,stamp ON qq_history"),
    ):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS companion_intent_{name} {event}
            BEGIN DELETE FROM companion_intents WHERE n=old.n; END""")


def anchors(text: str) -> set[str]:
    return keys(_GLUE.sub(" ", text).replace("吉他", "吉它"))


def stopping(text: str) -> bool:
    line = outer_text(text)
    return bool(
        _STOP.search(line)
        or any(relationships.choices(line).get(k) for k in ("topic", "follow", "contact"))
    )


def observe(db: sqlite3.Connection, peer: Peer, n: int, text: str):
    """Even an update without an @ can close the author's own pending topic."""
    from kasumi.companion import ideas

    text = text[:512]
    ideas.observe(db, peer, n, outer_text(text))
    if not stopping(text) or indirect(outer_text(text)):
        return
    rows = db.execute(
        "SELECT n,topic FROM companion_intents WHERE peer=? AND state='pending' AND n<?",
        (peer.key, n),
    ).fetchall()
    matches = [source for source, topic in rows if anchors(topic) & anchors(text)]
    wide = any(relationships.choices(text).get(k) for k in ("topic", "follow", "contact"))
    # Prefer to lose a tentative plan over nudging on a possibly cancelled one.
    for source, _ in rows:
        if wide or not matches or source in matches:
            db.execute("UPDATE companion_intents SET state='retired' WHERE n=?", (source,))


def _midnight(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=BEIJING).timestamp())


def _when(text: str, stamp: int, request: bool) -> tuple[int, bool]:
    """Only unambiguous calendar days qualify for unsolicited delivery."""
    day = calendar_day(stamp)
    offsets = {n for word, n in (("明天", 1), ("后天", 2)) if word in text}
    if len(offsets) == 1:
        later = day + timedelta(days=offsets.pop())
        # Check in after an event, remind about an explicit task on the day itself.
        if not request:
            later += timedelta(days=1)
        return _midnight(later), True
    return stamp + (7 * DAY if "下周" in text or "下星期" in text else 6 * 3600), False


def personal_event(text: str) -> str:
    event = _PERSONAL_EVENT.search(text)
    return event[1] if event else ""


def reminder(text: str) -> str:
    """Use the same narrow task grammar before answering and before delivery."""
    if (
        not _REQUEST.search(text)
        or not (("明天" in text) ^ ("后天" in text))
        or not personal_text(text)
        or stopping(text)
        or _VAGUE.search(text)
        or not (match := _TASK.fullmatch(text))
        or not anchors(match[1])
        or _UNSUITABLE.search(match[1])
    ):
        return ""
    return match[1].strip()


def superseded(
    db: sqlite3.Connection, peer: Peer, n: int, *, decline: re.Pattern | None = None
) -> bool:
    """Do not revive a closed thread when importing, learning late, or racing a reply."""
    rows = db.execute(
        """SELECT substr(h.body,1,512) FROM qq_history h
        JOIN qq_history_meta m USING(n) WHERE h.bot=? AND h.peer=? AND h.sender=? AND h.n>?
        AND m.kind IN ('ambient','message') AND m.hidden=0 ORDER BY h.n DESC LIMIT 65""",
        (peer.bot, peer.key, peer.user, n),
    ).fetchall()
    return len(rows) > 64 or any(
        stopping(body) or (decline and decline.search(outer_text(body))) for (body,) in rows
    )


def _add(
    db: sqlite3.Connection,
    peer: Peer,
    n: int,
    kind: str,
    topic: str,
    due: int,
    expires: int,
    *,
    reply: int | None = None,
    note: int | None = None,
    contact: bool = False,
) -> bool:
    if kind not in LABELS or not anchors(topic) or expires <= due:
        return False
    if db.execute("SELECT 1 FROM companion_intents WHERE n=?", (n,)).fetchone():
        return False
    limits = relationships.boundaries(db, peer)
    if limits.blocks("follow", "topic", "contact") or n <= limits.cutoff or superseded(db, peer, n):
        return False
    for source, prev in db.execute(
        "SELECT n,topic FROM companion_intents WHERE peer=? AND state='pending' AND expires>? ORDER BY n DESC LIMIT 24",
        (peer.key, due),
    ):
        if anchors(prev) & anchors(topic):
            if source > n:
                return False
            db.execute("UPDATE companion_intents SET state='retired' WHERE n=?", (source,))
    db.execute(
        """INSERT INTO companion_intents(n,bot,room,peer,reply,note,kind,topic,due,expires,contact)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (n, peer.bot, room(peer), peer.key, reply, note, kind, topic, due, expires, contact),
    )
    return True


def learn(db: sqlite3.Connection, t: store.Turn, *, suggested: str = "", excerpt: str = "") -> bool:
    if not t.cause or not t.direct or not personal_text(t.heard) or stopping(t.heard):
        return False
    if _VAGUE.search(t.heard) or len(t.heard) > 88 or t.heard.endswith("…"):
        return False
    request = bool(_REQUEST.search(t.heard))
    own_event = personal_event(t.heard)
    event = bool(
        own_event
        or (
            _EVENT.search(t.heard)
            and t.heard.startswith("我")
            and not re.search("[，,。]", t.heard)
        )
    )
    planned = bool(_FUTURE.search(t.heard))
    kind = ""
    if request:
        kind = "promise"
    elif planned and event:
        kind = "follow"
    elif t.kind == "commitment" and planned:
        kind = "promise"
    elif t.kind == "interest" and planned:
        kind = "curious"
    elif re.search(r"(?:回头|下次|改天|下回).{0,6}(?:再聊|接着|继续|再说)", t.heard + t.said):
        kind = "resume"
    elif suggested in LABELS and 2 <= len(excerpt) <= 32 and excerpt in t.heard:
        kind = suggested
    if not kind or _REFUSED.search(t.said):
        return False
    topic = excerpt if excerpt and excerpt in t.heard else t.heard
    # "Tomorrow" is relative to the author's message even when a reply arrives after midnight.
    due, dated = _when(t.heard, t.heard_at if t.heard_at is not None else t.stamp, request)
    contact = (
        not (t.peer.group or t.historical)
        and dated
        and (reminder(t.heard) if request else own_event)
        and kind in ("follow", "promise")
    )
    return _add(
        db,
        t.peer,
        t.cause,
        kind,
        topic,
        due,
        due + (DAY if contact else 14 * DAY),
        reply=t.reply,
        contact=bool(contact),
    )


def plans(db: sqlite3.Connection, cfg: Settings, target: str, now: int) -> int:
    """A plan's latest authored evidence can inform a reply, never authorize a push."""
    if target not in rooms(cfg):
        return 0
    rows = db.execute(
        """SELECT v.id,h.n,v.author,v.stamp,v.until_day,substr(h.body,1,128)
        FROM memory_versions v JOIN memory_support s ON s.note=v.id JOIN qq_history h ON h.n=s.n
        JOIN qq_history_meta m ON m.n=h.n
        WHERE v.bot=? AND v.room=? AND v.author<>'' AND v.state IN ('open','decided')
        AND v.stamp>=? AND h.sender=v.author AND h.bot=v.bot AND h.room=v.room
        AND m.kind IN ('message','ambient') AND m.hidden=0 AND h.media=0
        AND NOT EXISTS(SELECT 1 FROM memory_versions x WHERE v.series=x.series AND x.id>v.id)
        AND NOT EXISTS(SELECT 1 FROM memory_historical WHERE note=v.id)
        AND NOT EXISTS(SELECT 1 FROM companion_intents WHERE n=h.n)
        AND s.n=(SELECT max(n) FROM memory_support WHERE note=v.id)
        ORDER BY v.through_n DESC LIMIT 32""",
        (cfg.qq.app_id, target, now - 30 * DAY),
    ).fetchall()
    count = 0
    for note, n, user, stamp, until, raw in rows:
        peer = Peer(cfg.qq.app_id, user, target[2:] if target.startswith("g:") else None)
        topic = personal_text(store.clean(raw))
        expires = min(
            stamp + 30 * DAY,
            _midnight(date.fromisoformat(until)) + DAY if until else stamp + 30 * DAY,
        )
        if (
            room(peer) != target
            or not allowed(cfg, peer)
            or not topic
            or len(topic) > 88
            or expires <= now
            or stopping(topic)
            or _VAGUE.search(topic)
        ):
            continue
        due, _ = _when(topic, stamp, False)
        count += _add(db, peer, n, "follow", topic, due, expires, note=note)
    return count


@dataclass(frozen=True, repr=False)
class Intent:
    n: int
    kind: str
    topic: str
    due: int
    expires: int
    contact: bool

    def guide(self) -> str:
        return f"一件可选的小事，{LABELS[self.kind]}。对方当时提到「{self.topic}」。只在切题时顺口一句，不必提问。"


def pending(
    db: sqlite3.Connection,
    cfg: Settings,
    peer: Peer,
    before: int,
    now: int,
    *,
    contact: bool = False,
) -> list[Intent]:
    if not allowed(cfg, peer) or (contact and not peer.owner(cfg.access)):
        return []
    limits = relationships.boundaries(db, peer)
    if limits.blocks("topic", "follow", "contact"):
        return []
    rows = db.execute(
        """SELECT i.n,i.kind,i.topic,i.due,i.expires,i.contact
        FROM companion_intents i JOIN qq_history h ON h.n=i.n JOIN qq_history_meta m ON m.n=i.n
        WHERE i.bot=? AND i.room=? AND i.peer=? AND i.state='pending'
        AND i.n<? AND ifnull(i.reply,0)<? AND i.n>? AND i.due<=? AND i.expires>?
        AND h.sender=? AND h.peer=i.peer AND h.room=i.room AND h.bot=i.bot
        AND m.hidden=0 AND m.kind IN ('ambient','message') AND h.media=0
        AND instr(h.body,i.topic)>0 AND (?=0 OR (i.contact=1 AND i.reply IS NOT NULL AND m.kind='message'))
        ORDER BY i.due DESC,i.n DESC LIMIT 16""",
        (
            peer.bot,
            room(peer),
            peer.key,
            before,
            before,
            limits.cutoff,
            now,
            now,
            peer.user,
            contact,
        ),
    )
    return [Intent(*row) for row in rows if row[1] in LABELS]


def choose(
    db: sqlite3.Connection,
    cfg: Settings,
    peer: Peer,
    before: int,
    query: str,
    now: int | None = None,
) -> Intent | None:
    if stopping(query) or indirect(query):
        return None
    focus = anchors(query)
    due = pending(db, cfg, peer, before, now if now is not None else int(time.time()))
    ranked = [(len(overlap), i.n, i) for i in due if (overlap := focus & anchors(i.topic))]
    return max(ranked)[2] if ranked else None


def delivered(db: sqlite3.Connection, cfg: Settings, t: store.Turn):
    if not t.cause or t.historical:
        return
    if _REFUSED.search(t.said):
        # A second bubble can qualify or decline an apparently affirmative first one.
        db.execute(
            "UPDATE companion_intents SET state='retired' WHERE n=? AND state='pending'", (t.cause,)
        )
        return
    if intent := choose(db, cfg, t.peer, t.cause, t.heard, t.stamp):
        if anchors(intent.topic) & anchors(t.said):
            db.execute(
                "UPDATE companion_intents SET state='addressed' WHERE n=? AND state='pending'",
                (intent.n,),
            )
            return
    learn(db, t)
