import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest
from test_engine import ALICE, GROUP
from test_runtime import response
from test_streams import chunk

from kasumi.channels.qq import QQClient
from kasumi.config import QQ, Access, Chat, Management, OpenAI, Settings
from kasumi.core.conversation import Message
from kasumi.core.engine import Engine
from kasumi.core.sessions import Store
from kasumi.management import Console
from kasumi.runtime.openai import Runtime

LEAD = (
    "开始合奏前，大家先用相同的节拍数四拍，听清鼓手给出的速度，然后在下一小节的第一拍一起进入。" * 2
)
TAIL = "最后由主唱发出结束提示。"


@asynccontextmanager
async def live(tmp_path, protocol="responses", *, reply=None, stream=True, markdown=False):
    cfg = Settings(
        home=tmp_path,
        qq=QQ(app_id="123", secret="dummy", stream_private=stream, markdown=markdown),
        openai=OpenAI(api_key="dummy", protocol=protocol, stream=True),
        chat=Chat(debounce_ms=0, bubble_delay_ms=0, progress_seconds=0, bubble_style="plain"),
        access=Access(owners=["alice"]),
        management=Management(enabled=True, archive_private=True),
    )
    requests = []
    sent = asyncio.Event()
    paused = asyncio.Event()
    proceed = asyncio.Event()
    control = {"lead": LEAD, "tail": TAIL, "stop": False}

    class Provider(httpx.AsyncByteStream):
        async def __aiter__(self):
            def wire(item):
                return f"data: {json.dumps(item)}\n\n".encode()

            def delta(value, i):
                if protocol != "responses":
                    return chunk(value)
                return {
                    "type": "response.output_text.delta",
                    "delta": value,
                    "item_id": "msg_1",
                    "output_index": 0,
                    "content_index": 0,
                    "sequence_number": i,
                }

            if protocol == "responses":
                yield wire(
                    {
                        "type": "response.created",
                        "response": {**response(""), "status": "in_progress"},
                        "sequence_number": 0,
                    }
                )
            yield wire(delta(control["lead"], 1))
            paused.set()
            await proceed.wait()
            if control["stop"]:
                return
            if control.get("limit"):
                yield wire(
                    {
                        "type": "response.incomplete",
                        "response": {
                            **response("不可用的草稿"),
                            "status": "incomplete",
                            "incomplete_details": {"reason": "max_output_tokens"},
                        },
                        "sequence_number": 2,
                    }
                )
                return
            yield wire(delta(control["tail"], 2))
            if protocol == "responses":
                yield wire(
                    {
                        "type": "response.completed",
                        "response": response(
                            control.get("final", control["lead"] + control["tail"])
                        ),
                        "sequence_number": 3,
                    }
                )
            else:
                yield wire(chunk(reason="stop"))
            yield b"data: [DONE]\n\n"

    async def provider(req):
        return httpx.Response(200, stream=Provider(), headers={"content-type": "text/event-stream"})

    async def qq(req):
        if req.url.path.endswith("/getAppAccessToken"):
            return httpx.Response(200, json={"access_token": "dummy", "expires_in": 3600})
        data = json.loads(req.content)
        requests.append((req.url.path, data))
        if req.url.path.endswith("/stream_messages"):
            sent.set()
            if reply:
                return await reply(req, data)
            return httpx.Response(
                200, json={"id": f"live-{data['index']}", "ext_info": {"ref_idx": "own"}}
            )
        return httpx.Response(200, json={"id": "normal"})

    store = Store(cfg.database, 16, 8000)
    async with (
        QQClient(cfg.qq, transport=httpx.MockTransport(qq)) as api,
        Runtime(cfg.openai, transport=httpx.MockTransport(provider)) as model,
    ):
        admin = Console(cfg, store, api)
        app = Engine(cfg, store, model, api, admin)
        try:
            async with asyncio.timeout(4):
                yield app, requests, sent, paused, proceed, control
        finally:
            proceed.set()
            await app.close()
            store.close()


def history(app):
    return app.store.history(ALICE.key, app.store.active(ALICE.key))


async def test_limit_after_a_visible_prefix_closes_the_same_bubble_without_replaying(tmp_path):
    async with live(tmp_path, markdown=True) as (app, requests, sent, paused, proceed, control):
        control["limit"] = True
        app.submit(Message(ALICE, "q", "排练"))
        await sent.wait()
        proceed.set()
        await app.drain()
        assert not history(app) and len(requests) == 2
        assert all(path.endswith("/stream_messages") for path, _ in requests)
        final = requests[1][1]
        assert final["input_state"] == 10 and final["stream_msg_id"] == "live-0"
        assert "输出上限" in final["content_raw"] and "不可用的草稿" not in str(requests)


async def test_markdown_stream_keeps_one_format_and_neutralizes_late_qq_actions(tmp_path):
    async with live(tmp_path, markdown=True) as (app, requests, sent, paused, proceed, control):
        control["tail"] = "**结束！** <qqbot-at-everyone /> [按钮](mqqapi://test)"
        app.submit(Message(ALICE, "q", "排练"))
        await paused.wait()
        assert sent.is_set()
        proceed.set()
        await app.drain()
        assert [b["content_type"] for _, b in requests] == ["markdown", "markdown"]
        body = "".join(b["content_raw"] for _, b in requests)
        assert body.startswith(LEAD) and "结束！" in body
        assert "<qqbot-" not in body and "](mqqapi:" not in body


async def test_first_markdown_stream_permission_rejection_falls_back_to_one_plain_reply(tmp_path):
    async def reject(req, data):
        return httpx.Response(400, json={"code": 50056})

    async with live(tmp_path, markdown=True, reply=reject) as (
        app,
        requests,
        sent,
        paused,
        proceed,
        control,
    ):
        proceed.set()
        app.submit(Message(ALICE, "q", "排练"))
        await app.drain()
        assert len(requests) == 2 and requests[0][1]["content_type"] == "markdown"
        assert requests[1][1]["msg_type"] == 0 and requests[1][1]["content"] == LEAD + TAIL
        assert len(history(app)) == 1


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
async def test_private_sends_a_real_prefix_before_model_completion_and_commits_only_once(
    tmp_path, protocol
):
    async with live(tmp_path, protocol) as (app, requests, sent, paused, proceed, control):
        app.submit(Message(ALICE, "question", "怎么开始"))
        await paused.wait()
        assert sent.is_set()
        assert len(requests) == 1 and requests[0][0] == "/v2/users/alice/stream_messages"
        first = requests[0][1]
        assert first["index"] == 0 and "stream_msg_id" not in first and first["input_state"] == 1
        assert first["content_raw"] and LEAD.startswith(first["content_raw"])
        assert not history(app)
        proceed.set()
        await app.drain()
        bodies = [data for _, data in requests]
        assert all(b["input_mode"] == "append" and b["content_type"] == "text" for b in bodies)
        assert all(b["msg_id"] == "question" and b["msg_seq"] == 1 for b in bodies)
        assert [b["index"] for b in bodies] == list(range(len(bodies)))
        assert all(b["stream_msg_id"] == f"live-{i}" for i, b in enumerate(bodies[1:]))
        assert bodies[-1]["input_state"] == 10
        assert "".join(b["content_raw"] for b in bodies) == LEAD + TAIL
        assert history(app) == [("怎么开始", LEAD + TAIL)]
        assert "答" not in app.admin.archive.search(ALICE, "show id=question")
        assert "开始合奏" in app.admin.archive.search(ALICE, "show idx=own")
        assert "开始合奏" not in app.admin.archive.search(ALICE, "show id=live-0")


@pytest.mark.parametrize(
    "case", ["group", "disabled", "tools", "quoted", "short", "reasoning", "split-control"]
)
async def test_ineligible_responses_and_unstable_markup_stay_on_standard_api(tmp_path, case):
    async with live(tmp_path, stream=case != "disabled") as (
        app,
        requests,
        sent,
        paused,
        proceed,
        control,
    ):
        if case == "tools":
            app.admin.opts.history_tool_private = True
        if case == "quoted":
            app.config.qq.quote_replies = True
        if case == "short":
            control.update(lead="好", tail="的")
        if case == "reasoning":
            control.update(lead="<thi", tail="nk>不要展示" + LEAD + "</think>你好")
        if case == "split-control":
            control.update(lead="[[no", tail="reply]]")
        peer = GROUP if case == "group" else ALICE
        app.submit(Message(peer, "q", "提问", index="idx"))
        await paused.wait()
        assert not sent.is_set()
        proceed.set()
        await app.drain()
        assert not sent.is_set() and all(path.endswith("/messages") for path, _ in requests)
        assert "不要展示" not in str(requests) and not any("noreply" in str(r) for r in requests)
        if case == "split-control":
            assert not requests
        else:
            assert len(requests) == 1
        if case == "quoted":
            assert requests[0][1]["message_reference"] == {"message_id": "idx"}


@pytest.mark.parametrize("stop", ["disconnect", "current", "stop"])
async def test_interrupted_visible_reply_closes_remote_stream_and_is_not_saved(tmp_path, stop):
    async with live(tmp_path) as (app, requests, sent, paused, proceed, control):
        app.submit(Message(ALICE, "q", "排练"))
        await paused.wait()
        assert sent.is_set()
        if stop == "disconnect":
            control["stop"] = True
            proceed.set()
        else:
            app.submit(
                Message(ALICE, "cancel", "/a stop current" if stop == "current" else "/a stop")
            )
        await app.drain()
        parts = [data for _, data in requests if data["msg_id"] == "q"]
        assert len(parts) == 2 and parts[-1]["input_state"] == 10
        assert ("中断" if stop == "disconnect" else "停止") in parts[-1]["content_raw"]
        assert not history(app)
        assert "开始合奏" not in app.admin.archive.search(ALICE, "开始合奏")


@pytest.mark.parametrize("code", [403, 404])
async def test_disabled_stream_endpoint_still_allows_regular_markdown(tmp_path, code):
    async def reject(req, data):
        return httpx.Response(code, json={"error": "unavailable"})

    async with live(tmp_path, markdown=True, reply=reject) as (
        app,
        requests,
        sent,
        paused,
        proceed,
        control,
    ):
        control["tail"] = "\n\n**结尾**"
        proceed.set()
        app.submit(Message(ALICE, "q", "排练"))
        await app.drain()
        assert len(requests) == 2 and requests[0][0].endswith("/stream_messages")
        assert requests[1][1]["msg_type"] == 2
        assert requests[1][1]["markdown"]["content"] == LEAD.rstrip() + "\n\n**结尾**"


@pytest.mark.parametrize("code", [403, 404, 500])
async def test_only_an_explicit_first_piece_refusal_can_fall_back(tmp_path, code):
    async def reject(req, data):
        return httpx.Response(code, json={"error": "hidden"})

    async with live(tmp_path, reply=reject) as (app, requests, sent, paused, proceed, control):
        proceed.set()
        app.submit(Message(ALICE, "q", "排练"))
        await app.drain()
        assert sent.is_set()
        if code == 500:
            assert len(requests) == 1 and not history(app)
        else:
            assert len(requests) == 2 and requests[1][1]["content"] == LEAD + TAIL
            assert len(history(app)) == 1


async def test_failed_final_piece_does_not_resend_or_commit(tmp_path):
    async def fail(req, data):
        if data["index"]:
            raise httpx.ReadError("uncertain")
        return httpx.Response(200, json={"id": "first"})

    async with live(tmp_path, reply=fail) as (app, requests, sent, paused, proceed, control):
        proceed.set()
        app.submit(Message(ALICE, "q", "排练"))
        await app.drain()
        assert [data["index"] for _, data in requests] == [0, 1]
        assert not history(app) and app.failed_turns == 1


async def test_typing_and_a_small_remaining_budget_do_not_duplicate_or_lose_text(tmp_path):
    async def ack(req, data):
        return httpx.Response(200, json={"id": "live", "remain_msg_len": 5})

    async with live(tmp_path, reply=ack) as (app, requests, sent, paused, proceed, control):
        app.config.qq.typing_seconds = 5
        proceed.set()
        app.submit(Message(ALICE, "q", "排练"))
        await app.drain()
        bodies = [data for _, data in requests]
        assert [b["msg_seq"] for b in bodies] == [1, 2, 2, 3]
        assert bodies[0]["msg_type"] == 6
        assert len(bodies[2]["content_raw"]) == 5
        assert (
            bodies[1]["content_raw"] + bodies[2]["content_raw"] + bodies[3]["content"]
            == LEAD + TAIL
        )


async def test_one_bubble_and_short_remaining_budget_are_respected(tmp_path):
    async def ack(req, data):
        return httpx.Response(200, json={"id": "live", "remain_msg_len": 3})

    async with live(tmp_path, reply=ack) as (app, requests, sent, paused, proceed, control):
        app.config.chat.max_bubbles = 1
        proceed.set()
        app.submit(Message(ALICE, "q", "排练"))
        await app.drain()
        assert len(requests) == 2 and requests[1][1]["input_state"] == 10
        assert (
            requests[1][1]["content_raw"].endswith("…") and len(requests[1][1]["content_raw"]) <= 3
        )
        assert history(app)[-1][1] == LEAD + TAIL


async def test_final_answer_changing_visible_prefix_is_not_saved_or_replayed(tmp_path):
    async with live(tmp_path) as (app, requests, sent, paused, proceed, control):
        control["final"] = "不同答案"
        proceed.set()
        app.submit(Message(ALICE, "q", "排练"))
        await app.drain()
        assert not history(app)
        assert requests[-1][1]["input_state"] == 10
        assert "中断" in requests[-1][1]["content_raw"] and "不同答案" not in str(requests)


async def test_inflight_control_text_is_not_visible_and_bubble_sequences_continue(tmp_path):
    async with live(tmp_path) as (app, requests, sent, paused, proceed, control):
        control.update(tail="<analysis>不要显示</analysis>[[split]]" + TAIL)
        proceed.set()
        app.submit(Message(ALICE, "q", "排练"))
        await app.drain()
        assert not any(value in str(requests) for value in ("不要显示", "analysis", "[[split]]"))
        assert requests[-1][1]["msg_seq"] == 2 and requests[-1][1]["content"] == TAIL
        assert "".join(b["content_raw"] for p, b in requests[:-1]) == LEAD


async def test_takeover_closes_the_visible_stream_and_old_main_finishes_silently(tmp_path):
    async with live(tmp_path) as (app, requests, sent, paused, proceed, control):
        app.submit(Message(ALICE, "old", "慢速答复"))
        await paused.wait()
        assert sent.is_set()
        sid = app.store.active(ALICE.key)
        app.submit(Message(ALICE, "new", "/a takeover 新问题"))
        proceed.set()
        await app.drain()
        old = [body for _, body in requests if body["msg_id"] == "old"]
        assert old[-1]["input_state"] == 10 and "后台" in old[-1]["content_raw"]
        assert TAIL not in str(old)
        assert app.store.history(ALICE.key, sid) == [("慢速答复", LEAD + TAIL)]
        assert history(app)[-1][0] == "新问题"


async def test_live_packet_rate_is_shared_between_chats_and_stays_bounded():
    from time import monotonic

    cfg = QQ(app_id="123", secret="dummy", stream_private=True)

    async def endpoint(req):
        if req.url.path.endswith("getAppAccessToken"):
            return httpx.Response(200, json={"access_token": "test", "expires_in": 3600})
        return httpx.Response(200, json={"id": "sent"})

    async with QQClient(cfg, transport=httpx.MockTransport(endpoint)) as api:
        start = monotonic()
        from kasumi.core.conversation import Peer

        await asyncio.gather(
            *(
                api.open_stream(Message(Peer("123", f"user{i}"), str(i), "")).write(
                    "好", final=True
                )
                for i in range(51)
            )
        )
        assert monotonic() - start >= 0.98


@pytest.mark.parametrize("index", [0, 1])
async def test_stream_rejection_does_not_replay_moderated_or_started_content(tmp_path, index):
    async def reject(req, data):
        if data["index"] == index:
            return httpx.Response(403, json={"code": 50056 if index else 40034006})
        return httpx.Response(200, json={"id": "visible"})

    async with live(tmp_path, markdown=True, reply=reject) as (
        app,
        requests,
        sent,
        paused,
        proceed,
        control,
    ):
        proceed.set()
        app.submit(Message(ALICE, "q", "排练"))
        await app.drain()
        assert len(requests) == index + 1 and not history(app)
        assert all(path.endswith("/stream_messages") for path, _ in requests)
