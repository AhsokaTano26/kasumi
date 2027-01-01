"""The private directory is a derived view and never an authority or a model input."""

import os
import re

import pytest
from test_engine import GROUP
from test_management import server
from test_memory_library import path_for, settings
from test_observations import enable
from test_profile_handoff import request
from test_recall import MEMBER, record

from kasumi.config import Management
from kasumi.core.conversation import Peer
from kasumi.management.library import refresh
from kasumi.management.materials import enqueue, read_packet


async def test_people_index_joins_verified_ids_and_updates_only_when_directory_changes(tmp_path):
    async with server(tmp_path, Management(), history=settings()) as (_, _, app, _, admin):
        cfg = app.config
        enable(cfg)
        cfg.memory.observer.groups.append("g2")
        a = admin.archive
        other = Peer("123", "linked-id", "g2")
        homonym = Peer("123", "distinct-id", "g2")
        group = {"peer": MEMBER, "union_key": b"same"}
        record(a, "以前的名片", 1, sender="小吉他", **group)
        record(a, "叫我阿弦", 3, sender="小吉他", **group)
        record(a, "换名片了", 4, sender="弦乐手", **group)
        record(a, "这周练琴", 7, peer=other, sender="小夏", union_key=b"same")
        record(a, "另一位成员", 8, peer=homonym, sender="小夏")
        record(a, "禁止展示", 9, peer=Peer("123", "outsider", "g3"), sender="无授权")
        record(a, "没有绑定", 2, peer=Peer("123", "export_unknown", "g2"), sender="旧成员")
        folder = path_for(cfg, admin, MEMBER)
        index = folder.parent / "INDEX.md"
        refresh(cfg)
        assert index.stat().st_mode & 0o077 == 0
        text = index.read_text()
        assert "昵称" in text and "常用别名" in text and "OpenID" in text
        row = next(row for row in text.splitlines() if MEMBER.user in row)
        assert row.startswith("| 小夏 |") and all(s in row for s in ("小吉他", "弦乐手", "阿弦"))
        assert f"`{other.user}`" in row and homonym.user not in row
        assert f"]({folder.name}/PROFILE.md)" in row
        assert text.count("](") == 3 and "未绑定" in text and "export_unknown" not in text
        assert all((index.parent / link).is_file() for link in re.findall(r"\]\(([^)]+)\)", text))
        assert all(x not in text for x in ("无授权", "outsider", "这周练琴", "另一位成员"))
        modified = index.stat().st_mtime_ns
        record(a, "普通聊天", 9, peer=other, sender="小夏")
        refresh(cfg)
        assert index.stat().st_mtime_ns == modified
        record(a, "新名片", 10, peer=other, sender="夏天")
        refresh(cfg)
        assert "| 夏天 |" in index.read_text()
        cfg.memory.observer.groups.remove("g2")
        refresh(cfg)
        assert "| 弦乐手 |" in index.read_text()
        assert all(s not in index.read_text() for s in ("夏天", other.user, homonym.user))
        a.clear(MEMBER)
        refresh(cfg)
        assert not index.exists()


async def test_confirmed_alias_is_revocable_and_index_is_never_prompt_context(tmp_path):
    async with server(tmp_path, Management(), history=settings()) as (send, _, app, _, admin):
        enable(app.config)
        a = admin.archive
        record(a, "我在练琴", 2, sender="吉他手-小夏")
        n = a.capture(request())
        names = ("xx", "小夏")
        packet = read_packet(admin.journal, GROUP, n, MEMBER.user, confirmed=names)
        enqueue(admin.journal, packet, "style", confirmed=names)
        refresh(app.config)
        index = path_for(app.config, admin, MEMBER).parent / "INDEX.md"
        row = next(row for row in index.read_text().splitlines() if MEMBER.user in row)
        assert "xx" in row and "今晚弹琴" not in row
        index.write_text(index.read_text() + "本机目录不参与回答")
        await send("晚上好", MEMBER)
        p = app.model.prompts[-1]
        assert "本机目录" not in str(p) and MEMBER.user not in p.context
        with a.db:
            a.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (n,))
        refresh(app.config)
        assert "xx" not in index.read_text()


@pytest.mark.parametrize("mode", ["symlink", "hardlink", "manual", "different_app"])
async def test_index_never_replaces_or_removes_unrelated_files(tmp_path, mode):
    async with server(tmp_path, Management(), history=settings()) as (_, _, app, _, admin):
        enable(app.config)
        record(admin.archive, "一句话", 3, sender="恶意|[链接](x)<q>")
        index = path_for(app.config, admin, MEMBER).parent / "INDEX.md"
        index.parent.mkdir(parents=True, exist_ok=True)
        other = tmp_path / "leave-alone"
        other.write_text("手写文件")
        if mode == "symlink":
            index.symlink_to(other)
        elif mode == "hardlink":
            os.link(other, index)
        elif mode == "manual":
            index.write_text("手写文件")
        else:
            refresh(app.config)
            text = index.read_text()
            assert "恶意|[链接]" not in text and "<q>" not in text
            app.config.qq.app_id = "456"
        original = index.read_text()
        refresh(app.config)
        app.config.history.profiles = False
        refresh(app.config)
        assert index.read_text() == original and other.read_text() == "手写文件"
