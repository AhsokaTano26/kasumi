"""Only synthetic messages belong in these tests."""

import gzip
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from kasumi.config import QQ, HistoryOptions, Settings
from kasumi.core.conversation import Message, Peer
from kasumi.management.archive import Archive
from kasumi.management.evidence import read as observer_rows
from kasumi.management.observations import Journal
from kasumi.management.qq_export import (
    QQ_TIME,
    apply_export,
    backup,
    examine,
    parse_export,
    prepare,
    records,
    undo_export,
)
from kasumi.management.recall import read
from kasumi.management.recall_query import Query

START = datetime(2025, 6, 1, 8, tzinfo=QQ_TIME)
MEMBER = Peer("123", "qq_member", "band")
VISITOR = Peer("123", "qq_visitor", "band")


def write(path, items):
    with path.open("w", encoding="utf-8-sig", newline="\r\n") as out:
        out.write(
            "消息记录（此消息记录为文本格式，不支持重新导入）\n\n消息对象:夏日音乐会\n====\n\n"
        )
        for stamp, label, body in items:
            out.write(f"{stamp:%Y-%m-%d %H:%M:%S} {label}\n{body}\n\n")


def test_export_utf8_multiline_addresses_missing_names_and_commands(tmp_path):
    path, dest = tmp_path / "chat.txt", tmp_path / "prepared.gz"
    write(
        path,
        [
            (START, "夏天(123456789)", "第一段\n第二段\n\n第三段"),
            (START, "(123456789)", "[图片]"),
            (START, "小林<member@example.org>", "/a remember 不该导入"),
            (START, "系统消息(10000)", ""),
            (START, "林(999)", "https://example.org?rkey=secret 123456789 user@example.org"),
        ],
    )
    assert prepare(path, dest) == 5
    rows = list(records(dest))
    assert rows[0].stamp == int(START.timestamp())
    assert rows[0].body == "第一段\n第二段\n\n第三段"
    assert rows[0].author == rows[1].author and rows[1].media
    assert rows[2].kind == "command" and rows[3].kind == "system"
    body = gzip.decompress(dest.read_bytes()).decode()
    for raw in ("123456789", "example.org", "rkey", "不该导入"):
        assert raw not in body
    assert dest.stat().st_mode & 0o077 == 0
    with pytest.raises(FileExistsError):
        prepare(path, dest)
    path.write_text("这是一条普通消息")
    with pytest.raises(ValueError):
        list(parse_export(path))


@pytest.fixture
def exported(tmp_path):
    cfg = Settings(
        home=tmp_path,
        qq=QQ(app_id="123", full_groups=["band", "other"]),
        history=HistoryOptions(
            record_all=True, profiles=True, model_search_groups=["band", "other"]
        ),
    )
    tmp_path.joinpath("state").mkdir()
    with closing(sqlite3.connect(cfg.database)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        archive = Archive(cfg.management, db, "123", history=cfg.history, access=cfg.access)
        source, dest = tmp_path / "chat.txt", tmp_path / "prepared.gz"
        entries = [
            (START, "早期名片(100)", "我喜欢吉他"),
            (START, "早期名片(100)", "[图片]"),
            (START, "早期名片(100)", "[图片]"),
            (START, "夏天(200)", "我喜欢跳舞"),
            (START, "夏天(333)", "我喜欢游泳"),
            (START, "系统消息(10000)", "夏天加入群聊"),
        ]
        when = START + timedelta(days=90)
        for i in range(15):
            current = when + timedelta(seconds=i)
            body = f"这次练习的是第{i}号曲子"
            person = MEMBER if i < 12 else VISITOR
            label = "夏天" if i < 12 else "冬天"
            entries.append((current, label + ("(100)" if i < 12 else "(200)"), body))
            archive.capture(
                Message(
                    person,
                    str(i),
                    body,
                    ambient=True,
                    sender=label,
                    sent_at=int(current.timestamp()),
                    union_key=b"x",
                )
            )
        write(source, entries)
        prepare(source, dest)
        yield cfg, db, archive, dest


def test_binding_uses_content_and_time_not_nicknames_and_rejects_wrong_scope(exported):
    cfg, db, archive, path = exported
    match = examine(db, cfg, path)
    people = list(records(path))
    assert match.target == "band" and len(match.duplicates) == 15
    assert match.links[people[0].author] == MEMBER.user
    assert match.links[people[3].author] == VISITOR.user
    assert people[4].author not in match.links
    with pytest.raises(ValueError):
        apply_export(db, cfg, path, match, "other")
    cfg.history.model_search_groups = []
    with pytest.raises(ValueError):
        apply_export(db, cfg, path, match, "band")
    with pytest.raises(ValueError):
        examine(db, cfg, path)
    cfg.history.model_search_groups = ["band"]
    path.write_bytes(b"changed")
    with pytest.raises(ValueError):
        apply_export(db, cfg, path, match, "band")
    assert db.execute("SELECT count(*) FROM qq_history").fetchone() == (15,)


def test_reversible_no_replay_keeps_original_links_and_new_messages(exported):
    cfg, db, archive, path = exported
    match = examine(db, cfg, path)
    batch = apply_export(db, cfg, path, match, "band")
    assert apply_export(db, cfg, path, examine(db, cfg, path), "band") == batch
    assert db.execute("SELECT count(*) FROM qq_history").fetchone() == (21,)
    assert db.execute("SELECT count(*) FROM qq_history WHERE body='[图片]'").fetchone() == (2,)
    assert db.execute("SELECT count(*) FROM qq_portraits").fetchone() == (3,)
    body, key = db.execute(
        "SELECT body,union_key FROM qq_portraits WHERE peer=?", (MEMBER.key,)
    ).fetchone()
    assert json.loads(body)["messages"] == 15 and json.loads(body)["display"] == "夏天"
    assert key == b"x" and "喜欢吉他" in body and "跳舞" not in body and "游泳" not in body
    assert "喜欢跳舞" in archive.portraits.context(VISITOR)
    archive.capture(Message(MEMBER, "new", "我喜欢钢琴", ambient=True, sender="新名片"))
    assert undo_export(db, cfg, batch) == 6
    assert db.execute("SELECT count(*) FROM qq_history").fetchone() == (16,)
    assert db.execute("SELECT count(*) FROM qq_import_rows").fetchone() == (0,)
    restored = archive.portraits._get(MEMBER)
    assert restored.display == "新名片" and restored.messages == 13
    assert "喜欢钢琴" in restored.summary() and "吉他" not in restored.summary()
    assert not list(db.execute("PRAGMA foreign_key_check"))
    assert db.execute("SELECT count(*) FROM qq_history WHERE body='我喜欢钢琴'").fetchone() == (1,)


def test_ambiguous_same_second_and_cleared_members(exported):
    cfg, db, archive, path = exported
    archive.capture(
        Message(
            replace(MEMBER, user="second"),
            "copy",
            "这次练习的是第0号曲子",
            ambient=True,
            sender="夏天",
            sent_at=int((START + timedelta(days=90)).timestamp()),
        )
    )
    match = examine(db, cfg, path)
    assert match.counts["band"] == 14
    apply_export(db, cfg, path, match, "band")
    archive.clear(MEMBER)
    apply_export(db, cfg, path, match, "band")
    assert db.execute("SELECT count(*) FROM qq_history WHERE peer=?", (MEMBER.key,)).fetchone() == (
        0,
    )
    assert archive.portraits._get(MEMBER) is None
    assert db.execute("SELECT count(*) FROM qq_import_rows").fetchone() == (3,)


def query(text, **kwargs):
    return Query(VISITOR, 1_000_000, (), "", frozenset(), text, 1800, **kwargs)


def test_imported_text_is_searchable_without_paid_backfill(exported):
    cfg, db, archive, path = exported
    Journal(cfg, archive)
    match = examine(db, cfg, path)
    apply_export(db, cfg, path, match, "band", highlights=frozenset({1, 4, 5, 6}))
    before = db.execute("SELECT max(n) FROM qq_history").fetchone()[0] + 1
    assert db.execute("SELECT count(*) FROM qq_import_highlights").fetchone() == (2,)
    old = read(cfg.database, query("name=夏天 吉他", manual=True))
    assert "喜欢吉他" in old.text
    assert "喜欢跳舞" not in old.text and "游泳" not in old.text
    assert "喜欢吉他" in archive.search(VISITOR, "吉他", read_only=True, before=before)
    assert "命中 1 人" in read(cfg.database, query("吉他", manual=True, operation="stats")).text
    assert len(list(observer_rows(db, cfg, "g:band", "h.n>? ORDER BY h.n", (0,)))) == 15
    assert not list(observer_rows(db, cfg, "g:band", "h.n>? ORDER BY h.n", (15,)))
    for text in ("分析一下夏天的状态变换", "夏天最近的状态怎么样", "看看 夏天 的画像"):
        evidence = read(cfg.database, query(text)).text
        assert "本群所指成员的时间线" in evidence and "喜欢吉他" in evidence
        assert "2025-06 3条/1天" in evidence and "2025-08 12条/1天" in evidence
        assert "喜欢跳舞" not in evidence and "游泳" not in evidence
        assert "加入群聊" not in evidence
    report = query("name=夏天", manual=True, operation="timeline")
    assert "喜欢吉他" in read(cfg.database, report).text
    other = replace(report, peer=replace(VISITOR, group="other"))
    assert "喜欢吉他" not in read(cfg.database, other).text
    assert (
        "喜欢吉他" not in read(cfg.database, replace(report, ignored=frozenset({MEMBER.user}))).text
    )
    assert "喜欢吉他" not in read(cfg.database, replace(query("夏天的经历"), before=16)).text
    with db:
        db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=16")
    assert "喜欢吉他" not in read(cfg.database, report).text
    archive.clear(MEMBER, whole=True)
    assert db.execute("SELECT count(*) FROM qq_import_highlights").fetchone() == (0,)


def test_time_series_real_mentions_bounded_and_authorized(exported):
    cfg, db, archive, path = exported
    anchor = START + timedelta(days=115)
    for i in range(15):
        stamp = int((anchor + timedelta(days=31 * i)).timestamp())
        archive.capture(
            Message(
                MEMBER,
                f"timeline{i}",
                f"我现在在乐队里练习吉他 {i}",
                sender="Lyra",
                ambient=True,
                sent_at=stamp,
            )
        )
    archive.capture(
        Message(
            MEMBER,
            "indirect",
            "我已经不在乐队了吗？\n[引用]\n我在海边等你",
            sender="Lyra",
            ambient=True,
        )
    )
    for text in (
        "请分析一下 Lyra 的状态变化",
        "Lyra现在和以前有什么变化",
        "结合历史分析一下lyra的变化",
        "Lyra的时间线",
    ):
        q = replace(query(text), budget=600)
        result = read(cfg.database, q)
        assert "本群所指成员的时间线" in result.text and len(result.text) <= 600
        assert "我现在在乐队" in result.text and "我在海边等你" not in result.text
        assert "不在乐队了吗" not in result.text
    q = replace(query("看看 @同名群友 的状态变化"), mentioned=(MEMBER.user,))
    assert "乐队" in read(cfg.database, q).text
    unrelated = replace(q, peer=replace(VISITOR, group="elsewhere"))
    assert "乐队" not in read(cfg.database, unrelated).text
    assert "乐队" not in read(cfg.database, replace(q, peer=Peer("123", "guest"))).text


def test_verified_backup_preserves_existing_file(exported, tmp_path):
    cfg, db, _, path = exported
    copy = tmp_path / "backups" / "before.sqlite3"
    backup(db, copy)
    assert copy.stat().st_mode & 0o077 == 0
    apply_export(db, cfg, path, examine(db, cfg, path), "band")
    with pytest.raises(FileExistsError):
        backup(db, copy)
    with closing(sqlite3.connect(copy)) as other:
        assert other.execute("SELECT count(*) FROM qq_history").fetchone() == (15,)
        assert other.execute("PRAGMA quick_check").fetchone() == ("ok",)


def test_retry_after_interruption_and_deduplication_across_exports(exported, tmp_path):
    cfg, db, _, path = exported
    first = examine(db, cfg, path)
    db.executescript("""
        CREATE TRIGGER stop_in_test BEFORE INSERT ON qq_history
        WHEN new.body='我喜欢跳舞' BEGIN SELECT RAISE(ABORT, 'interrupted'); END;
    """)
    with pytest.raises(sqlite3.IntegrityError):
        apply_export(db, cfg, path, first, "band")
    db.execute("DROP TRIGGER stop_in_test")
    assert db.execute("SELECT count(*) FROM qq_history").fetchone() == (15,)
    apply_export(db, cfg, path, first, "band")
    another = tmp_path / "extended.gz"
    with gzip.open(another, "wb") as out:
        out.write(gzip.decompress(path.read_bytes()))
        out.write(
            (
                json.dumps(
                    [
                        int(START.timestamp()) + 10**7,
                        next(records(path)).author,
                        "夏天",
                        "我在学钢琴",
                        False,
                        "import",
                    ]
                )
                + "\n"
            ).encode()
        )
    second = examine(db, cfg, another)
    apply_export(db, cfg, another, second, "band")
    assert db.execute("SELECT count(*) FROM qq_history").fetchone() == (22,)
    assert db.execute("SELECT count(*) FROM qq_history WHERE body='[图片]'").fetchone() == (2,)
