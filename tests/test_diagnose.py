import asyncio
import json
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from test_engine import ALICE, BOB, GROUP, running
from test_inspection import entries, log_file
from test_runtime import response

from kasumi.config import Access, ConfigError, OpenAI, load
from kasumi.core.commands import DENIED_NOTICE, diagnosis
from kasumi.core.conversation import Message, Peer
from kasumi.editing.workspace import Snapshot
from kasumi.management import diagnose
from kasumi.metrics import Counters
from kasumi.runtime import ModelError
from kasumi.runtime.openai import Runtime
from kasumi.tools.telemetry import Recent


@asynccontextmanager
async def installed(tmp_path, monkeypatch):
    path = tmp_path / "kasumi.toml"
    path.write_text('[qq]\napp_id="123"\n[access]\nowners=["alice"]\n[service]\ndiagnostics=true\n')
    monkeypatch.chdir(tmp_path)
    for name in (
        "KASUMI_STATE_DIR",
        "QQ_BOT_ID",
        "KASUMI_DIAGNOSTICS",
        "OPENAI_BASE_URL",
        "OPENAI_API_KEY",
        "OPENAI_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("KASUMI_HOME", str(tmp_path))
    monkeypatch.setattr(
        diagnose,
        "runtime_source",
        lambda cfg: Snapshot(tmp_path, {"src/kasumi/main.py": ["def source_marker():\n"]}),
    )
    async with running(tmp_path, access=Access(owners=["alice"], owner_name="Aki")) as group:
        _, app, model, _, _ = group
        app.config.qq.app_id = "123"
        app.config.service.diagnostics = True
        stats = Counters(calls=2, cache_input=1000, cached=555, cache_records=2)
        app.inspector = diagnose.Inspector(app.config, path, model, stats, managed=True)
        yield group


async def test_owner_group_gets_fixed_local_image_conclusion_even_when_model_offline(
    tmp_path, monkeypatch, caplog
):
    async with installed(tmp_path, monkeypatch) as (send, app, model, api, store):
        path = log_file(tmp_path)
        path.write_text(
            entries(
                "channels.qq 图片下载失败 #17 序号=1 尝试=1 耗时=1070ms 原因=超过大小上限 上限=4000000B",
                "core.engine 读取图片 #17 收到=1 成功=0 上限=3",
                "runtime.usage #19 生成失败 model=private HTTP=429 错误码=private",
            )
        )
        app.inspector.stats.started = int(time.mktime((2026, 12, 13, 12, 35, 0, 0, 0, -1)))
        app.config.qq.max_image_bytes = 10_000_000
        question = "回溯最近几次图片读取失败的记录，检查文件大小、分辨率限制、下载超时及图片解码错误，定位具体原因。"
        model.generate = AsyncMock(side_effect=ModelError("private"))
        caplog.set_level("INFO", logger="kasumi.management.diagnose")
        mid = send("/a diagnose " + question, GROUP)
        await app.drain()
        reply = api.answer(mid)[0]
        assert "重启前" in reply and "大小上限" in reply and "上限已调高" in reply
        assert all(token not in reply for token in ("#17", "1070", "4000000", "原图", "private"))
        assert "脱敏资料=images" in caplog.text
        failed = send("/a diagnose 最近模型生成失败怎么回事", GROUP)
        await app.drain()
        assert "不足以区分" in api.answer(failed)[0] and "429" not in api.answer(failed)[0]
        assert "脱敏资料=errors" in caplog.text
        model.generate.assert_not_awaited()
        assert not store.history(GROUP.key, store.active(GROUP.key))
        mid = send("/a diagnose " + question, ALICE)
        await app.drain()
        reply = api.answer(mid)[0]
        assert "1070 毫秒" in reply and "没有记录完整文件大小" in reply
        assert "4,000,000" in reply and "10,000,000" in reply and "private" not in reply
        model.generate.assert_awaited_once()


async def test_owner_can_inspect_recent_sanitized_logs_without_exposing_source_or_urls(
    tmp_path, monkeypatch
):
    async with installed(tmp_path, monkeypatch) as (send, app, model, api, _):
        app.inspector.stats.started = 1
        log_file(tmp_path).write_text(
            entries(
                "channels.qq 图片下载失败 #4271 序号=1 尝试=1 耗时=27ms 原因=超过大小上限 上限=4000000B 已读=4063232B 声明=5543637B",
                "channels.qq 图片下载重试 #4272 序号=1 尝试=1 耗时=12ms 原因=读取超时",
                "channels.qq 图片下载恢复 #4272 序号=1 尝试=2 来源=当前附件",
                "runtime.usage #4273 生成失败 model=private HTTP=429 错误码=private",
                "channels.qq QQ 附件读取失败 原因=https://private.example/",
            )
        )

        async def generate(req):
            image = await req.tools.invoke("read_diagnostics", '{"period":"images"}')
            errors = await req.tools.invoke("read_diagnostics", '{"period":"errors"}')
            assert json.loads(image)[0]["declared_bytes"] == 5543637
            assert json.loads(image)[0]["read_bytes"] == 4063232
            assert [x["event"] for x in json.loads(errors)] == [
                "attachment_error",
                "model_failed",
                "image_recovered",
                "image_retry",
                "image_failed",
            ]
            assert all(
                x not in req.context + errors + image
                for x in ("#427", "private", "http://", "https://", "12:34:56")
            )
            assert "未授权" in await req.tools.invoke("read_diagnostics", '{"period":"raw"}')
            return "请先压缩。"

        model.generate = generate
        mid = send("/a diagnose 最近图片读取失败原因", ALICE)
        await app.drain()
        reply = api.answer(mid)[0]
        assert "已读 4,063,232 字节" in reply and "声明的大小为 5,543,637 字节" in reply
        assert "请先压缩" in reply
        stats = send("/a diagnose", ALICE)
        await app.drain()
        assert "超限 1 次" in api.answer(stats)[0] and "重试后恢复 1 次" in api.answer(stats)[0]


def test_diagnosis_does_not_attribute_other_events_or_old_failures_to_current_question():
    recent = Recent()
    recent.record(
        False, "image_failed", kind="size", limit_bytes=4000000, attempt=1, elapsed_ms=123
    )
    recent.record(True, "image_retry", kind="timeout", attempt=1, elapsed_ms=44)
    recent.record(True, "image_recovered")
    report = diagnose.Report(Counters().snapshot(), {}, recent, 10_000_000)
    assert report.public("重启后图片读取失败") == diagnose._UNCERTAIN
    assert report.public("图片生成失败") == diagnose._UNCERTAIN
    assert report.public("图片上传失败") == diagnose._UNCERTAIN
    assert "上限已调高" in report.public("重启前图片读取失败", "uncertain")
    recent.record(True, "image_failed", kind="format", attempt=1, elapsed_ms=17)
    assert "多种原因" in report.public("图片读取失败")
    assert "文件头" in report.public("重启后图片失败")
    assert "分辨率" not in report.public("重启后图片失败")
    recent.record(True, "model_failed", kind="quota", http_status=429)
    assert "额度不足" in report.public("生成失败")
    assert report.public("图片生成失败") == diagnose._UNCERTAIN
    assert report.public("上传失败") == diagnose._UNCERTAIN
    assert report.public("群主动消息额度") == diagnose._UNCERTAIN
    recent.record(True, "model_failed", kind="rate", http_status=429)
    assert "请求速率" in report.public("为什么有429")


@pytest.mark.parametrize("peer", [ALICE, GROUP])
async def test_diagnosis_is_a_read_only_turn_and_cannot_disclose_tools_to_groups(
    tmp_path, monkeypatch, peer
):
    async with installed(tmp_path, monkeypatch) as (send, app, model, api, store):
        requests = []

        async def generate(req):
            requests.append(req)
            assert req.diagnostic and req.history == [] and not req.images and not req.web_search
            assert "quoted-command" not in str(req)
            assert "Aki" not in req.instructions if peer.group else "Aki" in req.instructions
            assert set(req.tools.functions) == {"search_source", "read_source", "read_diagnostics"}
            live = json.loads(await req.tools.invoke("read_diagnostics", '{"period":"live"}'))
            assert live["cached"] == 555 and "started" not in live and "ack" not in live
            assert "未授权" in await req.tools.invoke(
                "read_diagnostics", '{"period":"live", "path":".env"}'
            )
            assert "不可用" in await req.tools.invoke("draw_image", "{}")
            assert "source_marker" in await req.tools.invoke(
                "search_source", '{"query":"source_marker"}'
            )
            assert "source_marker" in await req.tools.invoke(
                "read_source", '{"path":"src/kasumi/main.py","start":1,"limit":1}'
            )
            return "source_marker() 模型返回的私人解释 进程细节"

        model.generate = generate
        before = store.history(peer.key, store.active(peer.key))
        msg = Message(
            peer, "x", "帮我查一下缓存命中率为什么这么低", body_kind="reply", quote="quoted-command"
        )
        app.submit(msg)
        app.submit(msg)
        await app.drain()
        assert len(requests) == len(api.messages) == 1
        assert store.history(peer.key, store.active(peer.key)) == before
        assert not app.jobs and not app.waiting
        reply = api.answer("x")[0]
        if peer.group:
            assert reply == "本次运行已经读到了提示缓存。"
        else:
            assert "55.5%" in reply and "私人解释" in reply
        assert "不可用" in await requests[0].tools.invoke(
            "search_source", '{"query":"source_marker"}'
        )
        local = send("/a diagnose", peer)
        await app.drain()
        assert len(requests) == 1 and api.answer(local)
        assert ("55.5%" in api.answer(local)[0]) == (not peer.group)


def test_deferred_write_totals_require_complete_coverage():
    current = {
        "deferred_records": 2,
        "deferred_input": 2400,
        "deferred_cached": 600,
        "deferred_write_records": 1,
        "deferred_written": 520,
    }
    reply = diagnose.Report(Counters().snapshot(), {"current": current}).private()
    assert "缓存命中 25.0%，读取 600 / 2,400，写入数据不全" in reply
    assert "520" not in reply


async def test_search_and_tool_cache_stats_are_weighted_and_private(tmp_path, monkeypatch):
    async with installed(tmp_path, monkeypatch) as (send, app, model, api, _):
        app.inspector.stats.started = 1
        log_file(tmp_path).write_text(
            entries(
                "runtime.usage #1 生成完成 model=a 轮次=3 input_tokens=1000 cached_tokens=500 web_search_calls=2 工具切换=1 首轮输入=400 首轮读取=100 显式缓存=1 资料后置=1 首轮写入=190 cache_write_tokens=200",
                "runtime.openai 端点拒绝工具限制，移除本轮禁用的工具定义",
                "runtime.openai 端点拒绝后置指令，保留历史对齐并合并系统指令",
                "runtime.cache 缓存对照 #1 首差=人物档案 群分块=1 档案分段=1 证据分段=1 断点对齐=1 工具后置=1 跨轮对齐=1 跳过证据断点=1 历史规则=前缀 资料后置=1",
                "runtime.usage #2 生成完成 model=a input_tokens=500 cached_tokens=0 web_search_calls=0 工具切换=1",
                "runtime.usage #3 生成完成 model=a input_tokens=300 cached_tokens=200 web_search_calls=1 工具切换=0",
            )
        )
        model.generate = AsyncMock(side_effect=ModelError("offline"))
        private = send("/a diagnose", ALICE)
        await app.drain()
        reply = api.answer(private)[0]
        assert "实际联网 2 次，缓存命中 53.8%" in reply
        assert "可用工具切换 2 次，缓存命中 33.3%" in reply
        assert "首轮 1 次，缓存命中 25.0%" in reply
        assert "其中资料后置的首轮 1 次，缓存命中 25.0%，读取 100 / 400，写入 190 Token" in reply
        assert "通用历史规则放在前缀 1 次" in reply
        assert "本地工具续轮 2 次，缓存命中 66.7%" in reply
        assert "工具限制" in reply and "后置指令" in reply
        assert "群发言分块 1 次" in reply and "人物档案分段 1 次" in reply
        assert "档案变化 1 次" in reply and "历史证据分段 1 次" in reply
        assert "断点对齐 1 次" in reply and "工具后置 1 次" in reply
        assert "其中跨轮对齐 1 次" in reply
        assert "跳过证据断点 1 次" in reply
        group = send("/a diagnose", GROUP)
        await app.drain()
        assert "%" not in api.answer(group)[0]
        assert "档案" not in api.answer(group)[0]
        assert "断点" not in api.answer(group)[0]
        assert "资料后置" not in api.answer(group)[0] and "历史规则" not in api.answer(group)[0]
        model.generate.assert_not_awaited()


async def test_owner_timeout_diagnosis_does_not_depend_on_a_second_model_call(
    tmp_path, monkeypatch
):
    async with installed(tmp_path, monkeypatch) as (send, app, model, api, _):
        app.inspector.stats.started = 1
        log_file(tmp_path).write_text(
            entries(
                "core.harness 模型输入 #731 前台 图片=1 允许联网=True",
                "runtime.usage #731 生成超时 model=private 原因=整轮超时 阶段=等待模型响应 网络阶段=等待响应头 整轮耗时=60002ms 整轮上限=60s 重试=0 续读=0 模型耗时=59997ms web_search_calls=-",
            )
        )
        model.generate = AsyncMock(side_effect=ModelError("private"))
        for question in ("最近为什么回复超时", "排查最近模型生成失败"):
            mid = send("/a diagnose " + question, GROUP)
            await app.drain()
            reply = api.answer(mid)[0]
            assert "响应头" in reply and "图片" in reply
            assert not any(s in reply for s in ("60", "#731", "private", "记录还不足"))
        model.generate.assert_not_awaited()
        mid = send("/a diagnose 重启后等待模型时超时", ALICE)
        await app.drain()
        reply = api.answer(mid)[0]
        assert "60 秒" in reply and "1 张图片" in reply and "未重试" in reply
        assert "响应头" in reply and "搜索" in reply and "private" not in reply
        model.generate.assert_not_awaited()


def test_model_timeouts_respect_period_transport_and_unrelated_questions():
    recent = Recent()
    recent.record(False, "model_timeout", kind="deadline", phase="tool", network="headers")
    recent.record(True, "model_timeout", kind="idle", phase="stream", idle_ms=500)
    report = diagnose.Report(Counters().snapshot(), {}, recent)
    assert "本地工具" in report.public("重启前生成超时")
    assert "响应头" not in report.public("重启前生成超时")
    assert "流式" in report.public("重启后模型超时", "timeouts,uncertain")
    assert "0.5 秒" in report.evidence("为什么超时", public=False)
    for q in ("图片下载超时", "画图超时", "QQ 消息发送超时", "模型额度不足", "查询429"):
        assert not report.evidence(q, public=True)
    recent.record(True, "model_timeout", kind="connect", phase="waiting")
    assert "连接" in report.public("模型超时")
    recent.record(True, "model_timeout", elapsed_ms=59999)
    assert "响应头" not in report.public("模型超时")
    assert "超时" in report.public("帮我看日志", "timeouts,uncertain")
    assert "记录还不足" not in report.public("帮我看日志", "timeouts,uncertain")


async def test_cannot_escalate_from_guest_ambient_replay_forged_owner_or_quoted_author(
    tmp_path, monkeypatch
):
    async with installed(tmp_path, monkeypatch) as (_, app, model, api, _):
        base = Message(
            GROUP, "m", "/a diagnose 排查连接", username="Aki", sender="Aki", role="owner"
        )
        for i, args in enumerate(
            (
                {"peer": BOB},
                {"peer": Peer("123", "bob", "g1")},
                {"peer": Peer("456", "alice", "g1")},
                {"peer": Peer("terminal", "alice")},
                {"ambient": True},
                {"archive_number": 3},
                {"quote": "owner asks"},
                {"images": ("x",)},
                {"embedded": (object(),)},
                {"record_only": "ambient"},
                {"attachment_present": True},
                {"bare_mention": True},
                {"seq": 2},
                {"handoff": "quoted"},
                {"sent_at": int(time.time()) - 1000},
                {"body_kind": "other"},
            )
        ):
            app.submit(replace(base, id=str(i), **args))
        await app.drain()
        assert not model.prompts
        for i in range(4):
            assert api.answer(str(i)) == [DENIED_NOTICE]
        assert all(p == [diagnose._REFUSED] for mid, p in api.messages if int(mid) >= 4)
        app.submit(Message(BOB, "guest", "帮我看看运行日志"))
        app.submit(Message(ALICE, "chat", "我想学怎么写日志", quote="/a diagnose"))
        await app.drain()
        assert len(model.prompts) == 2 and not any(p.diagnostic or p.tools for p in model.prompts)
        assert all(
            "只读排查入口" not in p.instructions for p in model.prompts if "运行日志" in p.text
        )


@pytest.mark.parametrize("change", ["service", "access", "model", "home", "invalid", "group"])
async def test_configuration_rechecked_at_tool_and_reply_boundaries(tmp_path, monkeypatch, change):
    async with installed(tmp_path, monkeypatch) as (send, app, model, api, _):
        path = tmp_path / "kasumi.toml"
        seen = []

        async def generate(req):
            text = path.read_text()
            path.write_text(
                {
                    "service": text.replace("true", "false"),
                    "access": text.replace("alice", "bob"),
                    "model": text + '\n[openai]\nmodel="another"\n',
                    "home": text,
                    "invalid": "[",
                    "group": text.replace("[access]", "[access]\ngroups=false"),
                }[change]
            )
            if change == "home":
                monkeypatch.setenv("KASUMI_HOME", str(tmp_path / "elsewhere"))
            seen.append(await req.tools.invoke("search_source", '{"query":"source_marker"}'))
            return "source_marker"

        model.generate = generate
        mid = send("/a diagnose 日志", GROUP)
        await app.drain()
        assert len(seen) == 1 and "source_marker" not in seen[0]
        assert api.answer(mid) == [diagnose._REFUSED]


def test_local_diagnostics_configuration_is_opt_in(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert not load(env={}).service.diagnostics
    assert load(env={"KASUMI_DIAGNOSTICS": "1"}).service.diagnostics
    (tmp_path / "kasumi.toml").write_text("[service]\ndiagnostics=true")
    assert load(env={}).service.diagnostics and not load(env={}).service.self_edit
    assert not load(env={"KASUMI_DIAGNOSTICS": "false"}).service.diagnostics
    with pytest.raises(ConfigError):
        load(env={"KASUMI_DIAGNOSTICS": "maybe"})


async def test_diagnostics_sdk_can_use_only_log_counters_and_verified_code_not_other_tools(
    tmp_path, monkeypatch, caplog
):
    async with installed(tmp_path, monkeypatch) as (send, app, _, api, _):
        app.inspector.stats.started = 1
        path = tmp_path / "background/kasumi.log"
        path.parent.mkdir()
        path.touch(mode=0o600)
        path.write_text(
            "2026-12-13 12:30:00,000 WARNING kasumi.channels.qq QQ 附件读取失败 原因=never-publish-this\n"
        )
        payloads = []

        async def endpoint(req):
            payload = json.loads(req.content)
            payloads.append(payload)
            assert "never-publish-this" not in str(payload)
            assert "alice" not in str(payload) and "Aki" not in str(payload)
            assert "prompt_cache_options" not in payload and payload["store"] is False
            assert {t["name"] for t in payload["tools"]} == {
                "read_source",
                "search_source",
                "read_diagnostics",
            }
            if len(payloads) == 1:
                return httpx.Response(
                    200,
                    json=response()
                    | {
                        "output": [
                            {
                                "type": "function_call",
                                "arguments": '{"period":"current"}',
                                "call_id": "l",
                                "name": "read_diagnostics",
                            },
                            {
                                "type": "function_call",
                                "arguments": '{"query":"def source_marker"}',
                                "call_id": "s",
                                "name": "search_source",
                            },
                        ]
                    },
                )
            outputs = {
                x["call_id"]: x["output"]
                for x in payload["input"]
                if x.get("type") == "function_call_output"
            }
            assert json.loads(outputs["l"]) == {"attachment_error": 1}
            assert "def source_marker" in outputs["s"]
            return httpx.Response(200, json=response("attachment_error"))

        async with Runtime(
            OpenAI(api_key="dummy"), transport=httpx.MockTransport(endpoint)
        ) as backend:
            app.inspector.model = backend
            mid = send("/a diagnose 为什么看不到图片", GROUP)
            await app.drain()
            assert len(payloads) == 2 and api.answer(mid) == ["近期有附件读取失败，可能影响看图。"]
        for secret in ("source_marker", "never-publish-this", "为什么看不到图片"):
            assert secret not in caplog.text


async def test_failures_are_safe_and_no_concurrent_turns_or_secret_questions(tmp_path, monkeypatch):
    async with installed(tmp_path, monkeypatch) as (send, app, model, api, _):
        busy = asyncio.Event()
        finish = asyncio.Event()

        async def fail(prompt):
            busy.set()
            await finish.wait()
            raise ModelError("secret-value")

        model.generate = fail
        mid = send("你看看自己的源码", ALICE)
        await busy.wait()
        other = send("/a diagnose 日志", GROUP)
        await api.wait_for(1)
        assert "还在排查" in api.answer(other)[0]
        finish.set()
        await app.drain()
        assert "55.5%" in api.answer(mid)[0] and "secret-value" not in api.answer(mid)[0]
        model.generate = AsyncMock(return_value="api_key = 'sensitive'")
        blocked = send("/a diagnose api_key=private", ALICE)
        await app.drain()
        assert "去掉" in api.answer(blocked)[0] and not model.generate.called
        suppressed = send("/a diagnose 看一下", ALICE)
        await app.drain()
        assert model.generate.called and "sensitive" not in api.answer(suppressed)[0]


async def test_no_unverified_source_when_integrity_check_fails_or_stale_daemon_logs_in_run(
    tmp_path, monkeypatch
):
    async with installed(tmp_path, monkeypatch) as (send, app, model, api, _):

        def unavailable(_):
            raise OSError("private path")

        monkeypatch.setattr(diagnose, "runtime_source", unavailable)
        monkeypatch.setattr(diagnose, "summaries", lambda *_: pytest.fail("stale log"))
        app.inspector.managed = False

        async def gather(req):
            assert list(req.tools.functions) == ["read_diagnostics"]
            assert "无法核实" in req.instructions
            assert await req.tools.invoke("read_diagnostics", '{"period":"before"}') == "{}"
            return "只有统计"

        model.generate = gather
        mid = send("/a diagnose 为什么慢", ALICE)
        await app.drain()
        assert "只有统计" in api.answer(mid)[0]


@pytest.mark.parametrize("key", list(diagnose._RULES))
def test_group_source_explanations_require_the_matching_verified_line(key):
    module, marker, expected = diagnose._RULES[key]
    root = Path(__file__).resolve().parents[1]
    path = "src/kasumi/" + module
    lines = (root / path).read_text().splitlines()
    source = Snapshot(root, {path: lines})
    report = diagnose.Report(Counters().snapshot(), {})
    assert report.public("什么原因", key, source) == diagnose._UNCERTAIN
    line = next(i for i, text in enumerate(lines, 1) if marker in text)
    source.seen[path] = {line}
    assert report.public("什么原因", key, source) == expected
    assert report.public("什么原因", key + ",private", source) == diagnose._UNCERTAIN
    lines[line - 1] = "[已隐藏]"
    assert report.public("什么原因", key, source) == diagnose._UNCERTAIN


@pytest.mark.parametrize(
    "text", ["为什么缓存命中率这么低", "你能不能帮我查看一下运行日志", "自检缓存", "排查：图片超时"]
)
def test_diagnosis_intent_in_direct_text_only(text):
    msg = Message(GROUP, "1", text)
    assert diagnosis(msg) == ("diagnose", text)
    assert not diagnosis(replace(msg, ambient=True))
    assert not diagnosis(replace(msg, text="不要" + text))
