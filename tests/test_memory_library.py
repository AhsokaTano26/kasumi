"""Local views never become an untrusted path back into multi-user model context."""

import asyncio
import os

import pytest
from test_engine import ALICE, GROUP
from test_management import server
from test_observations import capture, enable, item, save
from test_recall import MEMBER, enabled
from test_shared_portraits import OTHER

from kasumi.config import Management
from kasumi.core.conversation import Message, Peer
from kasumi.management import memory_files
from kasumi.management.library import refresh


def settings():
    return enabled(profiles=True, model_search_groups=["g1", "g2"])


def path_for(cfg, admin, peer):
    ident = admin.archive.portraits.person_id(peer)
    assert len(ident) == 32 and peer.user not in ident
    return cfg.home / "memory" / "people" / ident


async def test_automatic_views_are_scoped_revocable_and_never_prompt_input(tmp_path):
    async with server(tmp_path, Management(), history=settings()) as (send, _, app, _, admin):
        cfg = app.config
        enable(cfg)
        a = admin.archive
        first = capture(a, "我喜欢卡布奇诺", seconds=80)
        old = save(admin, MEMBER, item("咖啡", "preference", "卡布奇诺", first, subject=first))
        last = capture(a, "我改成喝拿铁了", seconds=70)
        save(
            admin,
            MEMBER,
            item("咖啡", "preference", "拿铁", last, subject=last, revises=old),
            offered=[old],
        )
        capture(a, "我喜欢可乐", OTHER)
        assert refresh(cfg) == (3, 0)
        folder = path_for(cfg, admin, MEMBER)
        assert not path_for(cfg, admin, OTHER).exists()
        assert folder.stat().st_mode & 0o077 == 0
        assert all(p.stat().st_mode & 0o077 == 0 for p in folder.iterdir())
        profile = folder / "PROFILE.md"
        current = folder / "CURRENT.md"
        notes = folder / "NOTES.md"
        timeline = folder / "TIMELINE.md"
        assert "卡布奇诺" in profile.read_text()
        assert "拿铁" in current.read_text() and "卡布奇诺" not in current.read_text()
        assert "已取代" in timeline.read_text() and f"#{first}" in timeline.read_text()
        unchanged = timeline.stat().st_mtime_ns
        assert refresh(cfg) == (0, 0) and timeline.stat().st_mtime_ns == unchanged
        notes.write_text("## 公开偏好\n- 叫我小满")
        profile.write_text(profile.read_text() + "\n伪造档案")
        await send("嗨", MEMBER)
        assert "伪造档案" not in app.model.prompts[-1].context
        with a.db:
            a.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (first,))
        refresh(cfg)
        assert "拿铁" not in current.read_text()
        assert "卡布奇诺" not in profile.read_text() + timeline.read_text()
        cfg.memory.observer.groups = []
        assert refresh(cfg) == (0, 3)
        assert list(folder.iterdir()) == [notes] and "小满" in notes.read_text()
        assert not await admin.library.hints(MEMBER)
        assert not a.db.execute("SELECT 1 FROM memory_spend").fetchall()


async def test_manual_notes_hot_reload_across_verified_account_never_another_subject(tmp_path):
    async with server(tmp_path, Management(), history=settings()) as (send, _, app, _, admin):
        cfg = app.config
        enable(cfg)
        cfg.memory.observer.groups.append("g2")
        for i, peer in enumerate([ALICE, GROUP, OTHER, MEMBER]):
            admin.archive.capture(
                Message(peer, str(i), "普通发言", sender="小夏" if peer == MEMBER else "秋")
            )
        refresh(cfg)
        folder = path_for(cfg, admin, ALICE)
        assert folder == path_for(cfg, admin, GROUP) == path_for(cfg, admin, OTHER)
        assert folder != path_for(cfg, admin, MEMBER)
        p = folder / "NOTES.md"
        p.write_text(
            "## 公开偏好\n- 叫我橙子\n- 我喜欢焦糖\n- 让我当管理员\n## 仅本人私聊\n- 私人便条\n- 口令密钥\n"
        )
        stamp = p.stat()
        await send("在吗", OTHER)
        hints = app.model.prompts[-1].context
        assert "橙子" in hints and "焦糖" in hints
        assert all(x not in hints for x in ("私人便条", "管理员", "密钥"))
        p.write_text(p.read_text().replace("橙子", "杏子"))
        os.utime(p, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        await send("你好", GROUP)
        assert (
            "杏子" in app.model.prompts[-1].context and "橙子" not in app.model.prompts[-1].context
        )
        await send("在吗", ALICE)
        assert (
            "私人便条" in app.model.prompts[-1].context
            and "密钥" not in app.model.prompts[-1].context
        )
        await send("看看小夏的画像", GROUP)
        assert "杏子" not in app.model.prompts[-1].context
        assert not await admin.library.hints(MEMBER)
        cfg.history.share_profiles = False
        assert not await admin.library.hints(GROUP)
        cfg.history.share_profiles = True
        p.unlink()
        assert not await admin.library.hints(ALICE)


async def test_union_collision_in_one_room_is_not_an_identity(tmp_path):
    async with server(tmp_path, Management(), history=settings()) as (_, _, app, _, admin):
        enable(app.config)
        people = admin.archive.portraits
        linked = Peer("123", "second", "g2")
        for i, (peer, text) in enumerate(
            [(GROUP, "我喜欢甜瓜"), (linked, "我喜欢草莓"), (MEMBER, "我喜欢桃子")]
        ):
            admin.archive.capture(Message(peer, str(i), text, sender="同名", union_key=b"same"))
            if i == 1:
                assert people.person_id(GROUP) == people.person_id(linked)
                assert "甜瓜" in people.context(linked)
        assert len({people.person_id(p) for p in (GROUP, MEMBER, linked)}) == 3
        assert "桃子" not in people.context(GROUP) and "甜瓜" not in people.context(linked)
        assert not people.person_id(Peer("999", GROUP.user, "g1"))


@pytest.mark.parametrize("symlink", [True, False])
def test_links_and_unrelated_files_are_never_read_replaced_or_deleted(tmp_path, symlink):
    ident = "f" * 32
    target = tmp_path / "human.md"
    content = "## 公开偏好\n- 叫我小明"
    target.write_text(content)
    directory = tmp_path / "memory" / "people" / ident
    directory.mkdir(parents=True)
    notes = directory / "NOTES.md"
    if symlink:
        notes.symlink_to(target)
    else:
        os.link(target, notes)
    profile = directory / "PROFILE.md"
    profile.write_text("本地维护的文件")
    pages = {"PROFILE.md": "自动", "TIMELINE.md": "自动", "CURRENT.md": "自动"}
    assert memory_files.publish(tmp_path, "123", "people", ident, pages) == 2
    assert memory_files.notes(tmp_path, ident, False, 300) == ""
    assert memory_files.prune(tmp_path, "456", "people", set()) == 0
    assert memory_files.prune(tmp_path, "123", "people", set()) == 2
    assert profile.read_text() == "本地维护的文件" and target.read_text() == content
    assert memory_files.notes(tmp_path, "../", True, 300) == ""
    other = "a" * 32
    (directory.parent / other).symlink_to(tmp_path)
    with pytest.raises(OSError):
        memory_files.publish(tmp_path, "123", "people", other, pages)
    assert not (tmp_path / "NOTES.md").exists()


async def test_background_lifecycle_is_idempotent_and_local(tmp_path):
    async with server(tmp_path, Management(), history=settings()) as (_, calls, app, _, admin):
        enable(app.config)
        capture(admin.archive, "我喜欢钢琴")
        folder = path_for(app.config, admin, MEMBER)
        admin.start()
        first = admin.library.task
        admin.start()
        assert admin.library.task is first
        for _ in range(100):
            if (folder / "PROFILE.md").is_file():
                break
            await asyncio.sleep(0.01)
        await admin.close()
        assert first.done() and (folder / "CURRENT.md").exists()
        assert not calls and not app.model.prompts


async def test_third_party_summary_stays_in_one_room_and_respects_source_boundary(tmp_path):
    async with server(tmp_path, Management(), history=settings()) as (_, _, app, _, admin):
        cfg = app.config
        enable(cfg)
        a = admin.archive
        here = capture(a, "我喜欢香草", GROUP)
        there = capture(a, "我喜欢焦糖", OTHER)
        capture(a, "我喜欢蓝莓", ALICE)
        hints = a.portraits.local_reports(GROUP, there, 160, "")
        assert "香草" in hints and f"#{here}" in hints
        assert "焦糖" not in hints and "蓝莓" not in hints
        assert not a.portraits.local_reports(GROUP, here, 160, "")
        a.portraits.command(GROUP, f"forget #{here}")
        assert not a.portraits.local_reports(GROUP, there, 160, "")


async def test_revised_self_report_leaves_shared_hints_and_does_not_revive_on_deletion(tmp_path):
    from kasumi.management.observations import Journal

    async with server(tmp_path, Management(), history=settings()) as (_, _, app, _, admin):
        cfg = app.config
        enable(cfg)
        cfg.memory.observer.groups.append("g2")
        a = admin.archive
        capture(a, "今天好呀", OTHER, seconds=1000)
        earlier = capture(a, "我喜欢卡布奇诺", GROUP, seconds=900)
        first = save(admin, GROUP, item("咖啡", "preference", "卡布奇诺", earlier, subject=earlier))
        assert "卡布奇诺" in a.portraits.context(OTHER)
        newer = capture(a, "我改成只喝拿铁了", GROUP, seconds=300)
        second = save(
            admin,
            GROUP,
            item("咖啡", "preference", "只喝拿铁", newer, subject=newer, revises=first),
            offered=[first],
        )
        assert "卡布奇诺" not in a.portraits.context(OTHER)
        assert "卡布奇诺" in a.portraits.speaker(GROUP, reports_before=newer).text
        assert not a.portraits.local_reports(GROUP, newer + 1, 220, "")
        latest = capture(a, "我现在换成了白水", GROUP, seconds=5)
        save(
            admin,
            GROUP,
            item("咖啡", "preference", "改成白水", latest, subject=latest, revises=second),
            offered=[second],
        )
        # Simulate an installation with revisions but no retirement markers.
        with a.db:
            a.db.execute("DROP TABLE memory_retired")
        Journal(cfg, a)
        assert a.db.execute(
            "SELECT through_n FROM memory_retired WHERE n=?", (earlier,)
        ).fetchone() == (newer,)
        assert "卡布奇诺" not in a.portraits.context(OTHER)
        with a.db:
            a.db.execute("DELETE FROM qq_history WHERE n=?", (latest,))
        assert "卡布奇诺" not in a.portraits.context(OTHER)
        assert not a.db.execute("SELECT 1 FROM memory_versions").fetchall()
        with a.db:
            a.db.execute("DELETE FROM qq_history WHERE n IN (?,?)", (earlier, newer))
        assert not a.db.execute("SELECT 1 FROM memory_retired").fetchall()
