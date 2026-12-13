import asyncio
import json
import re

import httpx
import pytest
from pydantic import ValidationError
from test_engine import BOB, GROUP
from test_management import event, options, server

from kasumi.channels.gateway import GROUP_AND_C2C_EVENT, GROUP_MEMBER_EVENT
from kasumi.config import JoinRule


def candidate(name="bob", answer="音乐社", **kwargs):
    return {
        "join_request_id": "opaque-request-" + name,
        "member_openid": name,
        "username": "用户 " + name,
        "apply_source": "self_apply",
        "verify_info": {"method": "verify_message", "verify_message": answer},
        **kwargs,
    }


def frame(person, group="g1"):
    return event("GROUP_JOIN_REQUEST", group_openid=group, **person)


def reviews(**kwargs):
    return options(review_groups=["g1"], sync_seconds=0, **kwargs)


def rule(action="approve", delay=0, **kwargs):
    return JoinRule(group="g1", keywords=["音乐社"], action=action, delay_seconds=delay, **kwargs)


def identifier(text):
    return re.search(r"\b[a-f0-9]{12}\b", text)[0]


class ReviewAPI:
    def __init__(self, *people):
        self.people = list(people)
        self.decisions = []
        self.uncertain = False

    async def __call__(self, req):
        assert req.url.path.startswith("/v2/groups/g1/")
        if req.method == "GET":
            assert req.url.params["limit"] == "50"
            if req.url.params.get("cursor") == "next":
                return httpx.Response(200, json={"list": self.people, "next_cursor": ""})
            return httpx.Response(200, json={"list": [], "next_cursor": "next"})
        self.decisions.append((req.url.path, json.loads(req.content)))
        if self.uncertain:
            raise httpx.ReadTimeout("failed")
        return httpx.Response(200, json={})


async def test_administrator_intent_manual_only_and_concurrent_owner_decisions(tmp_path):
    user = candidate()
    endpoint = ReviewAPI(user)
    async with server(tmp_path, reviews(), endpoint) as (send, calls, app, gateway, admin):
        assert gateway._login("token")["d"]["intents"] == GROUP_AND_C2C_EVENT | GROUP_MEMBER_EVENT
        gateway._dispatch(frame(user))
        gateway._dispatch(frame(user))
        gateway._dispatch(frame(candidate("ignored"), "g2"))
        await admin.reviews.tick()
        assert not endpoint.decisions
        pending = await send("/a qq pending g1")
        ref = identifier(pending)
        assert (
            pending.count("用户 bob") == 1 and "ignored" not in pending and "opaque" not in pending
        )
        assert "音乐社" in await send("/a qq review " + ref)
        for peer in [BOB, GROUP]:
            await send("/a qq approve " + ref, peer)
        assert not endpoint.decisions
        await asyncio.gather(send("/a qq approve " + ref), send("/a qq approve " + ref))
        assert endpoint.decisions == [
            (
                "/v2/groups/g1/approval_join_request/bob",
                {"op": "approve", "join_request_id": user["join_request_id"]},
            )
        ]
        assert "已通过" in await send("/a qq review " + ref)
        assert "bob" not in await send("/a qq pending g1")


async def test_delayed_review_is_durable_rechecks_and_supports_manual_hold(tmp_path):
    a, b = candidate("a"), candidate("b")
    endpoint = ReviewAPI(a, b)
    cfg = reviews(join_rules=[rule(delay=120)])
    async with server(tmp_path, cfg, endpoint) as (send, calls, app, gateway, admin):
        gateway._dispatch(frame(a))
        ref = identifier(await send("/a qq pending g1"))
        gateway._dispatch(frame(b))
        assert "人工" in await send("/a qq hold " + ref)
        await admin.reviews.tick()
        assert not endpoint.decisions
        app.store.db.execute("UPDATE qq_joins SET due=0")
        app.store.db.commit()
    async with server(tmp_path, cfg, endpoint) as (send, calls, app, gateway, admin):
        await admin.reviews.tick()
        await admin.reviews.tick()
        assert len(endpoint.decisions) == 1 and endpoint.decisions[0][0].endswith("/b")
        assert "人工" in await send("/a qq review " + ref)


async def test_remote_resync_holds_risk_unknown_and_ignores_auto_approved(tmp_path):
    qa = candidate(
        "qa",
        verify_info={
            "method": "admin_review_qa",
            "review_qa_list": [{"question": "社团", "answer": "音乐社"}],
        },
    )
    endpoint = ReviewAPI(
        candidate("risk", risk_tips="请谨慎"),
        candidate("bot", bot=True),
        candidate("unknown", verify_info={"method": "other", "verify_message": "音乐社"}),
        qa,
    )
    cfg = reviews(join_rules=[rule("decline", reason="资料不符")])
    async with server(tmp_path, cfg, endpoint) as (send, calls, app, gateway, admin):
        gateway._dispatch(frame(candidate("done", auto_approved={"strategy_id": "123"})))
        assert "4" in await send("/a qq sync g1")
        await admin.reviews.tick()
        assert endpoint.decisions == [
            (
                "/v2/groups/g1/approval_join_request/qa",
                {
                    "op": "decline",
                    "reject_reason": "资料不符",
                    "join_request_id": "opaque-request-qa",
                },
            )
        ]
        assert "请谨慎" in await send("/a qq pending g1")
        assert all("done" not in str(v) for v in endpoint.decisions)


async def test_no_blind_retry_after_timeout_or_request_disappears(tmp_path):
    user = candidate("lost")
    endpoint = ReviewAPI(user)
    endpoint.uncertain = True
    cfg = reviews(join_rules=[rule()])
    async with server(tmp_path, cfg, endpoint) as (send, calls, app, gateway, admin):
        gateway._dispatch(frame(user))
        gateway._dispatch(frame(candidate("gone")))
        await admin.reviews.tick()
        gateway._dispatch(frame(user))
        await admin.reviews.tick()
        assert len(endpoint.decisions) == 1
        assert "待确认" in await send("/a qq pending g1")
        assert "gone" not in await send("/a qq pending g1")
    async with server(tmp_path, cfg, endpoint) as (send, calls, app, gateway, admin):
        await admin.reviews.tick()
        assert len(endpoint.decisions) == 1


async def test_member_added_rule_change_and_platform_risk_prevent_automatic_decision(tmp_path):
    endpoint = ReviewAPI(candidate("one"), candidate("two", risk_tips="风险"), candidate("three"))
    cfg = reviews(join_rules=[rule()])
    async with server(tmp_path, cfg, endpoint) as (send, calls, app, gateway, admin):
        for name in ["one", "two", "three"]:
            gateway._dispatch(frame(candidate(name)))
        gateway._dispatch(event("GROUP_MEMBER_ADD", group_openid="g1", member_openid="one"))
        cfg.join_rules = [rule("decline")]
        await admin.reviews.tick()
        assert not endpoint.decisions
        assert "one" not in await send("/a qq pending g1")


def test_no_auto_moderation_from_empty_rule_or_unmanaged_group():
    with pytest.raises(ValidationError):
        JoinRule(group="g1", keywords=[" "], action="approve")
    with pytest.raises(ValidationError):
        options(review_groups=["other"])
    with pytest.raises(ValidationError):
        options(join_rules=[rule()])


async def test_first_matching_rule_only_and_risk_on_fresh_lookup(tmp_path):
    endpoint = ReviewAPI(
        candidate("a", risk_tips="谨慎操作"), candidate("b", "音乐社欢迎"), candidate("c", "音乐社")
    )
    cfg = reviews(join_rules=[rule("hold", match="exact"), rule()])
    async with server(tmp_path, cfg, endpoint) as (send, calls, app, gateway, admin):
        gateway._dispatch(frame(candidate("a", "音乐社欢迎")))
        gateway._dispatch(frame(candidate("b", "音乐社欢迎")))
        gateway._dispatch(frame(candidate("c")))
        await admin.reviews.tick()
        assert [p for p, _ in endpoint.decisions] == ["/v2/groups/g1/approval_join_request/b"]
        assert "谨慎操作" in await send("/a qq pending g1")


async def test_stale_unresolved_items_removed_only_after_complete_scan(tmp_path):
    endpoint = ReviewAPI()
    async with server(tmp_path, reviews(), endpoint) as (send, calls, app, gateway, admin):
        gateway._dispatch(frame(candidate()))
        app.store.db.execute("UPDATE qq_joins SET created=0")
        app.store.db.commit()
        admin.reviews.purge()
        assert "bob" in await send("/a qq pending g1")
        await send("/a qq sync g1")
        assert "bob" not in await send("/a qq pending g1")


@pytest.mark.parametrize("expired", [False, True])
async def test_shutdown_waits_for_current_approval_and_never_replays_ambiguous_post(
    tmp_path, expired
):
    from test_service import FakeGateway

    from kasumi.service import Health, serve

    one, two = candidate("one"), candidate("two")
    endpoint = ReviewAPI(one, two)
    sent, release = asyncio.Event(), asyncio.Event()

    async def pause_post(request):
        result = await endpoint(request)
        if request.method == "POST":
            sent.set()
            await release.wait()
        return result

    cfg = reviews(join_rules=[rule()])
    async with server(tmp_path, cfg, pause_post) as (send, calls, app, gateway, admin):
        app.config.service.shutdown_seconds = 0.04 if expired else 2
        gateway._dispatch(frame(one))
        gateway._dispatch(frame(two))
        task = asyncio.create_task(serve(app, FakeGateway()))
        try:
            await sent.wait()
            task.cancel()
            if not expired:
                await admin.reviews.stopping.wait()
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert len(endpoint.decisions) == 1
            assert json.loads(Health(app.config).path.read_text())["status"] == "stopped"
        finally:
            release.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    async with server(tmp_path, cfg, endpoint) as (send, calls, app, gateway, admin):
        statuses = {row[0] for row in app.store.db.execute("SELECT status FROM qq_joins")}
        assert statuses == {"待执行", "待确认" if expired else "已通过"}
        gateway._dispatch(frame(one))
        gateway._dispatch(frame(two))
        await admin.reviews.tick()
        await admin.reviews.tick()
        assert len(endpoint.decisions) == 2
        assert len({path for path, _ in endpoint.decisions}) == 2
        assert ("待确认" in await send("/a qq pending g1")) == expired


async def test_idle_health_counts_both_pending_owner_alert_and_review(tmp_path, monkeypatch):
    from test_service import FakeGateway

    from kasumi.service import Health

    async with server(tmp_path, reviews(owner_alerts=["alice"])) as (_, _, app, _, admin):
        queued = asyncio.Event()

        async def pause_alert(*args):
            queued.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(admin.api, "push", pause_alert)
        admin.alert("one")
        await queued.wait()
        health = Health(app.config)
        gw = FakeGateway()
        gw.ready = True
        loop, recorded = asyncio.get_running_loop(), asyncio.Event()
        original = health.write

        def report(*args, **kwargs):
            original(*args, **kwargs)
            loop.call_soon_threadsafe(recorded.set)

        monkeypatch.setattr(health, "write", report)
        with health.exclusive():
            async with admin.reviews.lock:
                task = asyncio.create_task(health.watch(app, gw))
                try:
                    await recorded.wait()
                    assert health.check(idle=True)[0] == 3
                    assert json.loads(health.path.read_text())["background"] == 2
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
