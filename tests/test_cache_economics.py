"""Cold-session writes, observable chat savings, and coverage boundaries."""

import json
import logging
from contextlib import closing
from dataclasses import replace

import httpx
import pytest
from test_adaptive_cache import history_tools, marks, success
from test_cache_background import conversation, dialogue
from test_dashboard import SAMPLE, frame
from test_prompt_cache import MODEL, sample

from kasumi import metrics
from kasumi.config import OpenAI
from kasumi.core import sessions
from kasumi.runtime import pricing
from kasumi.runtime.openai import Runtime
from kasumi.runtime.usage import ModelLog, token_counts


def unmark(payload):
    for item in payload["input"]:
        if isinstance(item.get("content"), list):
            for part in item["content"]:
                part.pop("prompt_cache_breakpoint", None)
    return payload["input"], payload["instructions"]


async def test_trim_cold_personal_only_and_resume_for_same_scope(caplog):
    caplog.set_level(logging.INFO, logger="kasumi.runtime.cache")
    room = "本群固定背景。" * 110
    req = dialogue(0, "个人资料。" * 135, (room,), "本轮证据。" * 150, idle_seconds=3600)
    cold, warm, isolated = await conversation([req, req, replace(req, cache_scope=b"other")])
    assert [i for i, _ in marks(cold)] == [0, 1]
    assert cold["input"][1]["content"][0]["text"] == room
    assert len(marks(warm)) > len(marks(cold))
    assert marks(isolated) == marks(cold)
    assert "idle_seconds" not in cold and "private-scope" not in json.dumps(cold)
    assert unmark(cold) == unmark(warm) == unmark(isolated)
    assert caplog.text.count("跳过个人写入=1") == 2
    assert "个人资料" not in caplog.text


@pytest.mark.parametrize("idle,trim", [(None, False), (3599, False), (3600, True)])
async def test_cold_single_reader_avoids_first_personal_write(idle, trim):
    req = dialogue(
        0, "私人档案。" * 200, ("近期发言。" * 140,), room_single_reader=True, idle_seconds=idle
    )
    (payload,) = await conversation([req])
    assert (len(marks(payload)) == 1) is trim


async def test_cold_chat_still_reuses_tool_result_and_keeps_complete_answer_cost():
    calls, sent = [], []

    async def endpoint(request):
        sent.append(json.loads(request.content))
        return (
            success("a", written=1800)
            if len(sent) == 1
            else success(read=1600, written=800, long=100)
        )

    stats = metrics.Counters()
    async with Runtime(OpenAI(api_key="k"), transport=httpx.MockTransport(endpoint)) as runtime:
        with metrics.track(stats):
            await runtime.generate(sample(15, idle_seconds=999999, tools=history_tools(calls)))
    assert calls == ["a"]
    assert len(sent) == 2
    assert len(marks(sent[1])) > len(marks(sent[0]))
    assert stats.cache_records == stats.priced_records == 1
    assert stats.read_credit == 1600 * 7600
    assert stats.write_premium == 2500 * 2000 + 100 * 12000
    assert stats.chat_cost == 6000 * 8000 + 6 * 40000 - stats.read_credit + stats.write_premium


def test_idle_seconds_are_per_peer_and_session_and_ignore_legacy_stamps(tmp_path, monkeypatch):
    clock = [1_850_000_000_000_000_000]
    monkeypatch.setattr(sessions.time, "time_ns", lambda: clock[0])
    with closing(sessions.Store(tmp_path / "db", 3, 100)) as db:
        sid = db.active("p")
        assert db.timed_window("p", sid) == (0, [], None)
        db.save("p", sid, "a", "b")
        clock[0] += 3600 * 10**9
        db.start("p")
        assert db.timed_window("p", sid) == (0, [("a", "b")], 3600)
        assert db.timed_window("other", sid) == (0, [], None)
        db.db.execute("UPDATE session_meta SET updated=555 WHERE id=?", (sid,))
        assert db.timed_window("p", sid)[2] is None


def test_missing_or_inconsistent_pricing_does_not_invent_savings():
    row = token_counts(success(read=500, written=2000).json()["usage"])
    assert pricing.cache_value("unknown", [row], 0) is None
    for changes in (
        {"ttl_30m_tokens": 0},
        {"cached_tokens": 1001},
        {"ttl_12h_tokens": -7, "ttl_30m_tokens": 2007},
    ):
        assert pricing.cache_value(MODEL, [row, row | changes], 0) is None
    no_writes = dict(
        input_tokens=400000, output_tokens=40, cached_tokens=300000, cache_write_tokens=0
    )
    cost = pricing.cache_value(MODEL + "-2026-11-01", [row, no_writes], 2)
    assert cost.credit == 7600 * (500 + 2 * 300000)
    assert cost.premium == 2000 * 2000
    assert cost.total == pricing.cost(MODEL, row, 2) + pricing.cost(MODEL, no_writes)


def test_cost_stats_keep_background_and_incomplete_calls_out_of_net(caplog):
    caplog.set_level(logging.INFO, logger="kasumi.runtime.usage")
    stats = metrics.Counters()
    complete = success(read=0, written=2000, long=1000).json()
    missing = success().json()
    missing["usage"]["input_tokens_details"].pop("cache_write_tokens_details")
    with metrics.track(stats):
        for kind, payload in (("生成", complete), ("生成", missing), ("表情标注", complete)):
            with ModelLog(kind, MODEL) as log, log.measure():
                log.observe(payload)
    assert stats.cache_records == 2 and stats.priced_records == 1
    assert stats.chat_cost == 3000 * 8000 + 3 * 40000 + 14_000_000
    assert caplog.text.count("缓存净省美元=-0.014000000") == 1
    data = SAMPLE | {"stats": stats.snapshot()}
    panel = frame(data=data)
    assert "缓存净增 $0.0140" in panel and "写入溢价 $0.0140" in panel
    assert "对话约 $0.0381 (1/2)" in panel
    assert metrics.cache_cost_label({"priced_records": 3, "cache_records": 5}) == ""
    assert "Ctrl+C" in frame(width=31, height=11, data=data)
