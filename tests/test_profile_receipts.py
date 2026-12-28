"""A receipt identifies a submitted group task, never the authority to inspect it."""

import hashlib
import re
from datetime import UTC, datetime

import pytest
from test_engine import ALICE, BOB, GROUP
from test_full_history import ambient
from test_management import event, server
from test_observations import enable
from test_observer_worker import backend
from test_profile_handoff import reply, report, request
from test_recall import MEMBER, enabled, record

from kasumi.config import Management
from kasumi.core.conversation import Peer
from kasumi.management.materials import enqueue, read_packet
from kasumi.management.profile_tasks import process_one

MID = "m-submission-one"
STAMP = int(datetime(2025, 12, 31, 16, tzinfo=UTC).timestamp())
CODE = "20260101-" + hashlib.sha256(MID.encode()).hexdigest()[:8]
STATUS = f"/a profile status {CODE}"
LIST = "/a profile status"
SUMMARY = "材料里提到练习指弹"


def submit(admin, *, mid=MID, stamp=STAMP, quote="今晚弹琴吗\n再练一首指弹", **kwargs):
    msg = request(id=mid, sent_at=stamp, quote=quote, **kwargs)
    n = admin.archive.capture(msg)
    packet = read_packet(admin.journal, msg.peer, n, MEMBER.user)
    return n, enqueue(admin.journal, packet, "style")


async def test_date_sha_receipt_survives_repost_restart_and_old_number(tmp_path):
    history = enabled(profiles=True)
    async with server(tmp_path, Management(), history=history) as (send, _, app, _, admin):
        enable(app.config)
        record(admin.archive, "下午好", 2)
        n, received = submit(admin)
        assert STATUS in received and "@Kasumi" in received and f"#{n}" not in received
        assert "待整理" in await send(STATUS, GROUP)
        assert CODE in await send(f"/a profile status #{n}", GROUP)
        assert CODE in admin.archive.portraits.command(MEMBER, "")
        _, duplicate = submit(admin, mid="new-id", stamp=STAMP + 86400)
        assert STATUS in duplicate and "不会重复" in duplicate
        assert "待整理" in await send(STATUS) and not app.model.prompts
    async with server(tmp_path, Management(), history=history) as (send, _, app, _, admin):
        enable(app.config)
        assert CODE in await send(f"/k profile status   ＃{CODE.upper()}", GROUP)
        assert "找不到" in await send(STATUS.replace("20260101", "20251231"), GROUP)
        assert "已撤销" in await send(f"/a profile forget #{CODE}", GROUP)
        assert "找不到" in await send(f"/a profile status #{n}", GROUP)
        assert "找不到" in await send(STATUS)
        assert not app.model.prompts


async def test_ambiguous_short_sha_never_reads_or_deletes_the_wrong_task(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        send,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        first, _ = submit(admin)
        second, _ = submit(admin, mid="different", quote="另一首歌曲")
        db = admin.journal.db
        # Simulate two distinct digests with a matching prefix on the same day.
        with db:
            prefix = bytes.fromhex(CODE.split("-")[1])
            db.execute("UPDATE qq_history_refs SET mid=? WHERE n=?", (prefix + bytes(28), second))
        for peer in (GROUP, ALICE):
            assert "多份" in await send(STATUS, peer)
            listing = await send(LIST, peer)
            assert listing.count(CODE) == 2
            assert f"旧号 #{first}" in listing and f"旧号 #{second}" in listing
        assert "多份" in await send(f"/a profile forget {CODE}", GROUP)
        assert db.execute("SELECT count(*) FROM profile_materials").fetchone() == (2,)
        assert "另一首歌曲" not in await send(f"/a profile status {first}", ALICE)
        assert "已撤销" in await send(f"/a profile forget #{first}", GROUP)
        assert "另一首歌曲" in await send(STATUS, ALICE)
        assert "找不到" in await send("/a profile status 20260229-00000000", ALICE)
        assert "YYYYMMDD-SHA" in await send("/a profile status bad-id", ALICE)
        assert CODE in await send(LIST, ALICE)


async def test_status_lists_only_own_submissions_in_current_scope(tmp_path):
    history = enabled(profiles=True, model_search_groups=["g1", "g2"])
    async with server(tmp_path, Management(), history=history) as (send, _, app, _, admin):
        enable(app.config)
        assert "暂无" in await send(LIST)
        assert "不能使用" in await send(LIST, BOB)
        app.config.access.owners.extend([BOB.user, MEMBER.user])
        app.config.memory.observer.groups.append("g2")
        admin.records.remember_name("group", "g1", "音乐社")
        record(admin.archive, "下午好", 2)
        first, _ = submit(admin)
        _, second = submit(admin, mid="next", peer=Peer("123", "alice", "g2"), stamp=STAMP - 1)
        _, other = submit(admin, mid="other", peer=Peer("123", "bob", "g1"), quote="别人的材料")
        db = admin.journal.db
        with db:
            db.execute(
                "UPDATE profile_materials SET status='done',summary='转述摘要' WHERE n=?", (first,)
            )
        second_code, other_code = re.findall(r"[0-9]{8}-[a-f0-9]{8}", second + other)
        private = await send(LIST)
        assert private.index(CODE) < private.index(second_code) and "共 2 项" in private
        assert "00:00 · 群 音乐社 · 成员 小夏" in private
        assert "已整理 1" in private and "待整理 1" in private
        assert not any(term in private for term in (other_code, "转述摘要", "指弹", "别人的材料"))
        group = await send("/k profile STATUS", GROUP)
        assert CODE in group and "共 1 项" in group and "已整理" in group
        assert not any(
            term in group
            for term in (
                second_code,
                other_code,
                "音乐社",
                "小夏",
                MEMBER.user,
                "转述摘要",
                "指弹",
                "待整理",
            )
        )
        assert other_code in await send(LIST, BOB)
        assert "暂无" in await send(LIST, Peer("123", MEMBER.user))
        assert "暂无" in await send(LIST, MEMBER)
        app.config.memory.observer.groups.remove("g2")
        reduced = await send(LIST)
        assert second_code not in reduced and "共 1 项" in reduced and "待整理" not in reduced
        assert "已撤销" in await send(f"/a profile forget {CODE}", GROUP)
        assert "暂无" in await send(LIST)
        assert not app.model.prompts
        assert not db.execute("SELECT 1 FROM memory_spend").fetchone()


async def test_status_list_uses_only_visible_task_metadata(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        _,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        origin = record(admin.archive, "归档材料", 2, index="original")
        submit(admin, quote="")
        second, _ = submit(admin, mid="other", quote="另一份材料", ref="")
        db = admin.journal.db
        command = admin.archive.portraits.command
        with db:
            db.execute("INSERT INTO memory_fallback VALUES(?)", (origin,))
        assert "共 1 项" in command(ALICE, "status")
        assert CODE not in command(GROUP, "status")
        with db:
            db.execute("INSERT INTO memory_fallback VALUES(?)", (second,))
        assert "暂无" in command(ALICE, "status")
        with db:
            db.execute("DELETE FROM memory_fallback WHERE n=?", (origin,))
        # Inspect a list without opening the quote, the summary or the caller's profile.
        statements = []
        db.set_trace_callback(statements.append)
        try:
            text = command(ALICE, "status")
        finally:
            db.set_trace_callback(None)
        assert CODE in text and "共 1 项" in text
        assert not re.search(r"\b(body|summary|evidence)\b", "\n".join(statements), re.I)
        assert not app.model.prompts


async def test_status_lists_every_state_and_every_page_without_changing_numeric_lookup(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        send,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        codes = []
        for i in range(23):
            n, text = submit(admin, mid=f"task-{i}", quote=f"练习第{i}段")
            codes.append(re.search(r"[0-9]{8}-[a-f0-9]{8}", text)[0])
            state = ("queued", "running", "done", "empty", "failed")[i % 5]
            with admin.journal.db as db:
                db.execute("UPDATE profile_materials SET status=? WHERE n=?", (state, n))
        for peer in (ALICE, GROUP):
            pages = [await send(LIST, peer)]
            while follow := re.search(r"/a profile status page=\d+", pages[-1]):
                assert len(pages) < 3
                pages.append(await send(follow[0], peer))
            assert len(pages) == 3 and all("共 23 项" in p and len(p) <= 1900 for p in pages)
            assert re.findall(r"[0-9]{8}-[a-f0-9]{8}", "\n".join(pages)) == codes[::-1]
            assert all("待整理 5 · 等待结果 5 · 已整理 5 · 未提取 4 · 失败 4" in p for p in pages)
            assert "共 3 页" in await send(LIST + " page=4", peer)
            assert "页码" in await send(LIST + " page=0", peer)
            assert codes[1] in await send(LIST + " 2", peer)
        assert not app.model.prompts


@pytest.mark.parametrize("listing", [False, True])
async def test_gateway_only_private_submitter_gets_details_and_group_needs_mention(
    tmp_path, listing
):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        _,
        calls,
        app,
        gw,
        admin,
    ):
        enable(app.config)
        app.config.qq.full_groups = ["g1"]
        n, _ = submit(admin, quote="练琴啦")
        command = LIST if listing else STATUS
        gw._dispatch(ambient(command, mid="silent"))
        gw._dispatch(
            ambient(command, mid="asked", mentions=[{"is_you": True, "member_openid": "bot"}])
        )
        gw._dispatch(
            event(
                "C2C_MESSAGE_CREATE",
                id="dm",
                author={"user_openid": "alice"},
                content=LIST if listing else f"/a profile status #{n}",
            )
        )
        await app.drain()
        assert not reply(calls, "silent")
        assert CODE in reply(calls, "asked") and "练琴啦" not in reply(calls, "asked")
        private = reply(calls, "dm")
        assert CODE in private
        assert ("练琴啦" in private) == (not listing)
        assert ("共 1 项" in private) == listing
        assert len(calls) == 2 and not app.model.prompts


async def test_private_inspection_returns_verified_lines_cost_and_source_only_to_submitter(
    tmp_path,
):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        send,
        calls,
        app,
        _,
        admin,
    ):
        enable(app.config)
        admin.records.remember_name("group", "g1", "音乐社")
        record(admin.archive, "下午好", 2)
        origin = record(
            admin.archive, "今晚弹琴吗\n再练一首指弹", 3, sender="小夏", index="original"
        )
        n, _ = submit(admin, quote="", sender="提交名片")
        j = admin.journal

        async def endpoint(req):
            return report(SUMMARY, [2])

        async with backend(endpoint) as rt:
            assert await process_one(j, rt, only=n)
        legacy = await send(f"/a profile status #{n}")
        assert legacy == await send(STATUS)
        assert "已整理" in legacy and "转述待核实" in legacy
        assert "2026-01-01 00:00:00" in legacy and "表达" in legacy
        for text in (
            CODE,
            "音乐社",
            "g1",
            "小夏",
            MEMBER.user,
            "提交名片",
            SUMMARY,
            "今晚弹琴吗",
            "★ 2. 再练一首指弹",
            "$0.00008",
            f"#{origin}",
        ):
            assert text in legacy, text
        assert "★ 1." not in legacy
        group = await send(STATUS, GROUP)
        assert "已整理" in group and CODE in group
        assert not any(
            t in group for t in ("音乐社", "小夏", MEMBER.user, SUMMARY, "指弹", "提交名片", "$")
        )
        assert "不能使用" in await send(STATUS, BOB)
        app.config.access.owners.extend([BOB.user, MEMBER.user])
        for peer in (BOB, Peer("123", MEMBER.user), Peer("123", ALICE.user, "g2")):
            for ref in (CODE, f"#{n}"):
                assert "找不到" in await send(f"/a profile status {ref}", peer)
        assert "原群" in await send(f"/a profile forget {CODE}")
        assert SUMMARY in await send(STATUS)
        assert not app.model.prompts
        assert j.db.execute("SELECT count(*) FROM memory_spend").fetchone() == (1,)
        assert not j.db.execute(
            "SELECT 1 FROM qq_history WHERE room LIKE 'u:%' AND body LIKE ?", (f"%{SUMMARY}%",)
        ).fetchone()
        assert all(body["msg_type"] == 0 for _, _, body in calls)
        j.db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (origin,))
        assert "找不到" in await send(STATUS)
        assert "暂无" in await send(LIST)


async def test_long_receipts_have_complete_pages_and_no_raw_untrusted_content(tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        send,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        lines = [f"片段{i}。" + "吉他" * 126 for i in range(20)]
        _, _ = submit(admin, quote="密码 secret-value\n" + "\n".join(lines))
        pages = [await send(STATUS)]
        while follow := re.search(r"/a profile status \S+ page=[0-9]+", pages[-1]):
            assert len(pages) < 10
            pages.append(await send(follow[0]))
        assert len(pages) > 1 and all(len(page) <= 1900 for page in pages)
        all_text = "\n".join(pages)
        assert "secret-value" not in all_text
        assert all(all_text.count(line) == 1 for line in lines)
        assert "页" in await send(STATUS + " page=99")
        assert "片段" not in await send(STATUS + " page=2", GROUP)
        assert "已撤销" not in await send(f"/a profile forget {CODE} page=2", GROUP)
        assert "待整理" in await send(STATUS, GROUP)
        app.config.memory.observer.groups.clear()
        assert "找不到" in await send(STATUS + " page=2")


@pytest.mark.parametrize("failed", [False, True])
async def test_receipt_tracks_pending_hold_and_failure_or_empty_without_a_retry(tmp_path, failed):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        send,
        _,
        app,
        _,
        admin,
    ):
        enable(app.config)
        n, _ = submit(admin)
        assert "暂无记录" in await send(STATUS)
        observed = []

        async def endpoint(req):
            observed.append(await send(STATUS))
            if failed:
                raise TimeoutError
            return report("", [])

        async with backend(endpoint) as rt:
            assert await process_one(admin.journal, rt, only=n)
            assert not await process_one(admin.journal, rt, only=n)
        [running] = observed
        assert "结果尚未确认" in running and "预留" in running
        done = await send(STATUS)
        assert "未写入画像" in done and "整理摘要" not in done
        assert ("预留" if failed else "估算") in done
        assert not app.model.prompts
        assert admin.journal.db.execute("SELECT count(*) FROM memory_spend").fetchone() == (1,)


@pytest.mark.parametrize("change", ["owner", "room", "member", "source", "changed", "disabled"])
async def test_private_details_recheck_access_and_source(change, tmp_path):
    async with server(tmp_path, Management(), history=enabled(profiles=True)) as (
        send,
        _,
        app,
        _,
        admin,
    ):
        cfg = app.config
        enable(cfg)
        other = Peer("123", "another", "g1")
        record(admin.archive, "隐去这句练琴记录", 3, peer=other, index="original")
        n, _ = submit(admin, quote="")
        assert "隐去这句" in await send(STATUS)
        assert CODE in await send(LIST)
        if change == "owner":
            cfg.access.owners.clear()
        elif change == "room":
            cfg.memory.observer.groups.clear()
        elif change == "member":
            cfg.access.ignored_users.append(MEMBER.user)
        elif change == "source":
            cfg.access.ignored_users.append(other.user)
        elif change == "changed":
            admin.journal.db.execute("UPDATE qq_history SET body=body||'新内容' WHERE n=?", (n,))
        else:
            cfg.history.profiles = False
        if change != "changed":
            assert CODE not in await send(LIST)
        for ref in (CODE, f"#{n}"):
            text = await send(f"/a profile status {ref}", ALICE)
            assert all(
                secret not in text for secret in ("隐去这句", "新内容", MEMBER.user, "another")
            )
        assert not app.model.prompts
