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
        assert "多份" in await send(f"/a profile forget {CODE}", GROUP)
        assert db.execute("SELECT count(*) FROM profile_materials").fetchone() == (2,)
        assert "另一首歌曲" not in await send(f"/a profile status {first}", ALICE)
        assert "已撤销" in await send(f"/a profile forget #{first}", GROUP)
        assert "另一首歌曲" in await send(STATUS, ALICE)
        assert "找不到" in await send("/a profile status 20260229-00000000", ALICE)
        assert "YYYYMMDD-SHA" in await send("/a profile status", ALICE)


async def test_gateway_only_private_submitter_gets_details_and_group_needs_mention(tmp_path):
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
        gw._dispatch(ambient(STATUS, mid="silent"))
        gw._dispatch(
            ambient(STATUS, mid="asked", mentions=[{"is_you": True, "member_openid": "bot"}])
        )
        gw._dispatch(
            event(
                "C2C_MESSAGE_CREATE",
                id="dm",
                author={"user_openid": "alice"},
                content=f"/a profile status #{n}",
            )
        )
        await app.drain()
        assert not reply(calls, "silent")
        assert CODE in reply(calls, "asked") and "练琴啦" not in reply(calls, "asked")
        assert CODE in reply(calls, "dm") and "练琴啦" in reply(calls, "dm")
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
        for ref in (CODE, f"#{n}"):
            text = await send(f"/a profile status {ref}", ALICE)
            assert all(
                secret not in text for secret in ("隐去这句", "新内容", MEMBER.user, "another")
            )
        assert not app.model.prompts
