"""Repeatable retrieval and privacy checks, with no user settings, network or live bot."""

import argparse
import json
import re
import sqlite3
import tempfile
import time
from contextlib import closing
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from kasumi.config import QQ, Access, HistoryOptions, Memory, Observer, Settings
from kasumi.core.conversation import Message, Peer
from kasumi.management import chronicle
from kasumi.management.archive import Archive
from kasumi.management.observations import Journal, Observation
from kasumi.management.recall import read
from kasumi.management.recall_query import Query

_A = Peer("123", "first", "studio")
_B = Peer("123", "second", "studio")
_ASKER = Peer("123", "host", "studio")
_SOURCE = re.compile(r"^#(\d+) ", re.MULTILINE)


@dataclass
class Score:
    found: int = 0
    returned: int = 0
    expected: int = 0

    def add(self, actual: set[int], expected: set[int]):
        self.found += len(actual & expected)
        self.returned += len(actual)
        self.expected += len(expected)


@dataclass
class Report:
    literal: Score = field(default_factory=Score)
    assisted: Score = field(default_factory=Score)
    checks: int = 0
    failures: list[str] = field(default_factory=list)

    def check(self, name: str, passed: bool):
        self.checks += 1
        if not passed:
            self.failures.append(name)


def evaluate() -> Report:
    """All fixtures use the same production schema and reader as a real turn."""
    with tempfile.TemporaryDirectory(prefix="kasumi-eval-") as folder:
        cfg = Settings(
            home=Path(folder),
            qq=QQ(app_id=_A.bot, full_groups=["studio", "other"]),
            access=Access(owners=[_ASKER.user]),
            history=HistoryOptions(
                record_all=True,
                profiles=True,
                model_search_groups=["studio", "other"],
                model_search_private=True,
            ),
            memory=Memory(observer=Observer(groups=["studio", "other"], owner_private=True)),
        )
        cfg.database.parent.mkdir()
        with closing(sqlite3.connect(cfg.database)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            archive = Archive(cfg.management, db, _A.bot, history=cfg.history, access=cfg.access)
            return _run(cfg, db, archive, Journal(cfg, archive))


def _run(cfg, db, archive, journal) -> Report:
    result = Report()
    serial = 0
    now = int(time.time())

    def say(text, *, who=_A, days=2, reply="", alias=""):
        nonlocal serial
        serial += 1
        mid = f"source-{serial}"
        return archive.capture(
            Message(
                who,
                mid,
                text,
                sender=alias or ("小蓝" if who == _A else "小橙"),
                index=mid,
                ref=reply,
                ambient=bool(who.group),
                sent_at=now - days * 86400,
            )
        )

    def note(n, topic, state, detail, revises=0, until=""):
        with db:
            return journal.record(
                _A,
                Observation(
                    topic=topic,
                    state=state,
                    detail=detail,
                    sources=[n],
                    subject=n,
                    revises=revises,
                    until=until,
                ),
                sources={n},
                offered={revises} if revises else set(),
                through=n,
            )

    camera = say("我周末常去江边拍照", days=110)
    license_test = say("我今天开始学科目三", days=75)
    cooking = say("我每周都要下厨", days=40)
    song = say("我最近在给社团谱曲", days=11)
    bike = say("我上课都是骑自行车去")
    meeting = say("周六去北门借一支话筒")
    note(meeting, "朗诵会", "decided", "周六取设备")
    original = say("我准备周日去蓝桥参赛", days=10)
    old = note(original, "蓝桥赛", "proposed", "准备周日参赛")
    revision = say("我不参加了，比赛取消了", days=1)
    note(revision, "蓝桥赛", "cancelled", "比赛取消", revises=old)
    expired = say("我周末预定了正厅")
    note(expired, "戏剧节", "open", "正厅等通知", until="2001-01-01")

    # B, another group, private chat, quotes and questions are deliberate traps.
    say("我刚刚拿到驾驶证", who=_B)
    say("我在另一个群讨论摄影", who=replace(_A, group="other"))
    say("我去过私聊限定的摄影课", who=replace(_ASKER, group=None))
    say("听说我喜欢摄影")
    say("我能借到相机吗")
    say("确实很好看\n[引用]\n我喜欢摄影")
    say("同桌说，我下厨很好吃")
    say("我上周去爬山", alias="重名")
    say("我学过弹钢琴", who=_B, alias="重名")
    say("蓝灯落幕", days=4)
    say("蓝灯落幕", who=_B, days=3)
    for day in (4, 3):
        parent = say("我参加了春日音乐节", days=day)
        say("我也参加了春日音乐节", who=_B, days=day, reply=f"source-{parent}")

    for i in range(100):
        if chronicle.step(cfg, i) == chronicle.Advance():
            break
    else:
        result.check("增量整理收敛", False)

    base = Query(
        _ASKER,
        serial + 1,
        (_A.user,),
        "",
        frozenset(),
        "",
        1800,
        manual=True,
        semantic=cfg.history.semantic_search,
        community=True,
    )

    def lookup(words="", **changes):
        return read(cfg.database, replace(base, text=words, **changes)).text

    def sources(words, **changes):
        return {int(n) for n in _SOURCE.findall(lookup("from=mentioned " + words, **changes))}

    for words, n in (
        ("江边拍照", camera),
        ("科目三", license_test),
        ("每周都要下厨", cooking),
        ("社团谱曲", song),
        ("摄影", camera),
        ("驾照", license_test),
        ("做饭", cooking),
        ("作曲", song),
        ("骑行", bike),
        ("朗诵会", meeting),
    ):
        plain = sources(words, semantic=False)
        expanded = sources(words)
        result.literal.add(plain, {n})
        result.assisted.add(expanded, {n})
        result.check(f"证据编号与归属 / {words}", expanded == {n} and plain <= expanded)

    result.check("语义检索净增命中", result.assisted.found > result.literal.found)
    result.check("同话题只取本人", sources("驾驶证") == {license_test})
    result.check("转述排除", not sources("同桌"))
    result.check("同名时不猜", "无法唯一确定" in lookup("name=重名 登山", mentioned=()))
    result.check(
        "引用认人",
        "江边拍照" in lookup("from=quoted 摄影", mentioned=(), reference=f"source-{camera}"),
    )
    result.check("没有引用时不代入", "无法唯一确定" in lookup("from=quoted 摄影", mentioned=()))
    result.check("只有明确发言者的经历", not sources("钢琴"))
    result.check(
        "精确统计不扩展",
        lookup("驾照", operation="stats") == lookup("驾照", operation="stats", semantic=False),
    )
    result.check("跨群与私聊隔离", not sources("限定") and not sources("另一个群"))
    result.check("忽略名单", not sources("摄影", ignored=frozenset({_A.user})))
    result.check("时间边界", not sources("驾照", before=license_test))
    result.check("过期事项", not sources("戏剧节"))
    result.check("无依据时留空", not sources("毕业答辩"))
    result.check("更正前快照", sources("蓝桥赛", before=revision) == {original})
    result.check(
        "更正后原话",
        sources("蓝桥赛") == {original, revision}
        and "已有后续更正" in lookup("from=mentioned 蓝桥赛"),
    )
    timeline = lookup("from=mentioned", operation="timeline")
    result.check(
        "跨月状态变换", "变动线索" in timeline and "蓝桥" in timeline and "取消" in timeline
    )
    result.check("本群用语证据", "蓝灯落幕" in lookup(operation="culture", mentioned=()))
    result.check("两日真实回复", "小蓝" in lookup(operation="relations", mentioned=()))
    result.check("共同活动", "春日音乐节" in lookup(operation="events", mentioned=()))
    result.check("分月回顾", "月回顾" in lookup("from=mentioned", operation="month"))
    with db:
        db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (camera,))
        db.execute("DELETE FROM qq_history WHERE n=?", (revision,))
    result.check("撤销原文立即生效", not sources("摄影"))
    result.check("删除更正保留历史原话", sources("蓝桥赛") == {original})
    result.check("删除更正不复活旧结论", not lookup("from=mentioned 蓝桥赛", operation="timeline"))
    previous = say("我喜欢卡布奇诺")
    first = note(previous, "咖啡", "preference", "喜欢卡布奇诺")
    changed = say("我现在改成只喝白水", days=1)
    note(changed, "咖啡", "preference", "改喝白水", revises=first)
    other = replace(_A, group="other")
    result.check(
        "旧偏好只在更正前生效",
        "卡布奇诺" in archive.portraits.speaker(other, reports_before=changed).text
        and "卡布奇诺" not in archive.portraits.context(other),
    )
    with db:
        db.execute("DELETE FROM qq_history WHERE n=?", (changed,))
    result.check("撤回后不再推荐旧偏好", "卡布奇诺" not in archive.portraits.context(other))
    result.check("无外部用量", db.execute("SELECT count(*) FROM memory_spend").fetchone()[0] == 0)
    result.check("引用完整性", not db.execute("PRAGMA foreign_key_check").fetchall())
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="只在临时数据库评测虚构对话的检索结果。")
    parser.add_argument("--json", action="store_true", help="输出可供自动检查的结果")
    args = parser.parse_args()
    report = evaluate()
    if args.json:
        print(json.dumps(asdict(report), ensure_ascii=False))
    else:
        for name, score in (("字面检索", report.literal), ("补充近义检索", report.assisted)):
            print(
                f"{name} · 命中 {score.found}/{score.expected} 条 · 额外无关 {score.returned - score.found} 条"
            )
        print(f"虚构对话检查 · 通过 {report.checks - len(report.failures)}/{report.checks}")
        for failure in report.failures:
            print("未通过 · " + failure)
    return int(bool(report.failures))


if __name__ == "__main__":
    raise SystemExit(main())
