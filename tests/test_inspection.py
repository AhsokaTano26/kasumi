import base64
import hashlib
import json
import os
import time
from importlib.metadata import PackagePath
from types import SimpleNamespace

import pytest
from test_edit_workspace import PROTECTED, TARGET, checkout

from kasumi.config import OpenAI, Settings, Tools
from kasumi.tools import Toolbox, inspection, telemetry


def log_file(home):
    file = home / "background" / "kasumi.log"
    file.parent.mkdir()
    file.touch(mode=0o600)
    return file


def entries(*bodies):
    return "".join("2026-12-13 12:34:56,001 INFO kasumi." + body + "\n" for body in bodies)


def test_download_evidence_is_typed_separates_recovery_and_omits_identifiers(tmp_path):
    path = log_file(tmp_path)
    path.write_text(
        "2026-12-13 12:34:55,001 WARNING kasumi.channels.qq 图片下载失败 #17 序号=1 尝试=1 耗时=1070ms 原因=超过大小上限 上限=4000000B\n"
        + entries(
            "channels.qq 图片下载重试 #2 序号=1 尝试=1 耗时=124ms 原因=读取超时",
            "channels.qq 图片下载恢复 #2 序号=1 尝试=2 来源=同群原图",
            "channels.qq 图片下载失败 #3 序号=1 尝试=1 耗时=60ms 原因=HTTP=403",
            "channels.qq 图片下载失败 #4 序号=1 尝试=1 耗时=1ms 原因=超过大小上限 上限=123B https://private.example/abc",
            "channels.qq 图片下载失败 #5+#6 序号=2 尝试=1 耗时=7ms 原因=超过大小上限 上限=10000000B 已读=10027008B 声明=11200000B",
            "channels.qq QQ 附件读取失败 原因=private",
            "runtime.usage #7 生成超时 model=private 模型耗时=10000ms",
            "runtime.usage #8 生成失败 model=private HTTP=429 错误码=private 模型耗时=73ms",
            "runtime.usage #9 生成失败 model=private HTTP=429 错误码=rate_limit_exceeded",
            "runtime.usage #10 生成失败 model=private HTTP=429 错误码=insufficient_quota",
        )
    )
    started = int(time.mktime((2026, 12, 13, 12, 34, 56, 0, 0, -1)))
    recent = telemetry.Recent()
    reports = telemetry.summaries(tmp_path, started, recent)
    assert reports["before"] == {"image_failed": 1, "image_failed_size": 1}
    row = reports["current"]
    assert row["image_retry_timeout"] == row["image_recovered"] == 1
    assert row["image_failed"] == 3 and row["attachment_error"] == 1
    assert row["image_failed_size"] == row["image_failed_unknown"] == 1
    latest, untrusted, denied, previous = recent.images
    assert latest == dict(
        current=1,
        event="image_failed",
        kind="size",
        limit_bytes=10_000_000,
        read_bytes=10_027_008,
        declared_bytes=11_200_000,
        elapsed_ms=7,
        attempt=1,
    )
    assert untrusted["kind"] == "unknown" and "limit_bytes" not in untrusted
    assert denied["http_status"] == 403 and denied["kind"] == "http"
    assert not previous["current"] and "read_bytes" not in previous
    assert recent.errors[0]["kind"] == "quota" and recent.errors[1]["kind"] == "rate"
    assert recent.errors[2] == dict(current=1, event="model_failed", http_status=429, elapsed_ms=73)
    assert recent.errors[3]["event"] == "model_timeout"
    assert all(v not in str(recent) for v in ("private", "https", "#", "12:34", "QQ"))


def test_only_six_terminal_downloads_and_twelve_recent_events_are_kept(tmp_path):
    log_file(tmp_path).write_text(
        entries(
            *(
                f"channels.qq 图片下载失败 #{i} 序号=1 尝试=2 耗时={i}ms 原因=下载超时"
                for i in range(15)
            ),
            "channels.qq 图片下载恢复 #17 序号=1 尝试=2 来源=当前附件",
        )
    )
    recent = telemetry.Recent()
    current = telemetry.summaries(tmp_path, 1, recent)["current"]
    assert current["image_failed_timeout"] == 15 and current["image_recovered"] == 1
    assert len(recent.errors) == 12 and recent.errors[0]["event"] == "image_recovered"
    assert [e["elapsed_ms"] for e in recent.images] == [14, 13, 12, 11, 10, 9]


def test_timeout_details_keep_only_typed_fields_and_match_images_by_turn(tmp_path):
    log_file(tmp_path).write_text(
        entries(
            "core.harness 模型输入 #5 前台 图片=2 允许联网=True",
            "core.harness 模型输入 #6 前台 图片=1 允许联网=True",
            "runtime.usage #5 生成完成 model=private",
            "runtime.usage #6 生成超时 model=private 原因=整轮超时 阶段=等待模型响应 网络阶段=等待响应头 整轮耗时=60002ms 整轮上限=60s 重试=0 续读=0 模型耗时=59996ms 轮次=1 web_search_calls=-",
            "runtime.usage #5 生成超时 model=private 原因=private 阶段=private 网络阶段=private 整轮上限=999s 重试=90000 https://private.example",
            "runtime.usage #7 生成超时 原因=流式空闲超时 空闲上限=0.5s 阶段=接收流式响应 网络阶段=读取响应体 整轮上限=90s",
            *["channels.qq QQ 附件读取失败"] * 14,
        )
    )
    recent = telemetry.Recent()
    row = telemetry.summaries(tmp_path, 1, recent)["current"]
    assert row["timeouts"] == 3
    idle, unknown, deadline = recent.timeouts
    assert idle["kind"] == "idle" and idle["idle_ms"] == 500 and idle["limit_ms"] == 90000
    assert idle["network"] == "body" and idle["phase"] == "stream"
    assert unknown == {"event": "model_timeout", "current": 1}
    assert deadline == dict(
        current=1,
        event="model_timeout",
        kind="deadline",
        elapsed_ms=59996,
        wall_ms=60002,
        phase="waiting",
        network="headers",
        limit_ms=60000,
        images=1,
        retries=0,
        resumes=0,
    )
    assert all(v not in str(recent) for v in ("private", "#6", "https", "12:34"))


def test_telemetry_reads_totals_and_constant_categories_without_ids_free_text_or_duplicate_rounds(
    tmp_path,
):
    path = log_file(tmp_path)
    path.write_text(
        "2026-12-13 12:34:55,001 INFO kasumi.runtime.usage #5 生成完成 model=old input_tokens=20 cached_tokens=5\n"
        + entries(
            "runtime.usage #42 生成完成 model=private 模型耗时=809ms 输入=10 input_tokens=900 cached_tokens=400 cache_write_tokens=70",
            "runtime.usage #43 生成完成 model=private input_tokens=100 cached_tokens=0 cache_write_tokens=0",
            "runtime.usage #44 生成完成 model=private input_tokens=200 cached_tokens=-",
            "runtime.usage #45 生成完成 model=private input_tokens=0 cached_tokens=200",
            "runtime.usage #46 生成超时 model=private 原因=private 模型耗时=1234ms",
            "runtime.usage #47 排查完成 model=private input_tokens=999999 cached_tokens=2345",
            "runtime.usage #48 生成失败 model=private input_tokens=100 cached_tokens=0",
            "runtime.cache 缓存对照 #42 首差=历史追加 共同历史消息=12 input_tokens=900 cached_tokens=400 diagnostic=cache_miss reason=input_changed cache_missed_tokens=32 comparison_reusable_tokens=432",
            "runtime.cache 缓存对照 #43 首差=private diagnostic=private reason=private",
            "runtime.cache 缓存对照 #44 首差=历史答 共同历史消息=1",
            "runtime.cache 缓存对照 #45 首差=模型或工具",
            "core.harness 模型输入 #42 前台 历史=16 图片=1 prompt=private",
            "core.engine 读取图片 #42 收到=2 成功=1 上限=3",
            "core.engine 已过滤 #42 private",
            "channels.qq QQ 附件读取失败 原因=private",
            "channels.qq 改发纯文本 #42 seq=1 private",
            "channels.qq 发送未确认 #42 private",
            "channels.gateway 将在 1.5 秒后重连 QQ",
            "other_logger 收到消息 #42 private",
            "runtime.usage #49 生成完成 model=private input_tokens=999999999999999999999 cached_tokens=3",
        )
        + "raw private data\n"
    )
    started = int(time.mktime((2026, 12, 13, 12, 34, 56, 0, 0, -1)))
    reports = telemetry.summaries(tmp_path, started)
    assert reports["before"]["cache_input"] == 20
    row = reports["current"]
    assert row["cache_records"] == 2 and row["cache_input"] == 1000 and row["cached"] == 400
    assert row["cache_written"] == 70 and row["zero_hits"] == 1
    assert row["max_ms"] == 1234 and row["max_history"] == 16
    assert row["images_received"] == 2 and row["max_shared_messages"] == 12
    assert row["cache_missed_tokens"] == 32 and row["comparison_reusable_tokens"] == 432
    for key in (
        "filtered",
        "markdown_fallback",
        "attachment_error",
        "unconfirmed",
        "reconnect",
        "timeouts",
        "failed",
        "appended",
        "history_changed",
        "tools_changed",
        "cache_miss",
        "server_input_changed",
        "images_loaded",
        "images_to_model",
    ):
        assert row[key] == 1
    assert "received" not in row
    assert all(type(v) is int for v in row.values())
    assert "private" not in json.dumps(reports) and "#42" not in json.dumps(reports)


def test_tool_switch_and_search_cache_counts_use_complete_generations_only(tmp_path):
    log_file(tmp_path).write_text(
        entries(
            "runtime.usage #1 生成完成 model=a input_tokens=1000 cached_tokens=500 web_search_calls=2 工具切换=1",
            "runtime.usage #2 生成完成 model=a input_tokens=500 cached_tokens=0 web_search_calls=0 工具切换=1",
            "runtime.usage #3 生成完成 model=a input_tokens=300 cached_tokens=200 web_search_calls=1 工具切换=0",
            "runtime.usage #4 生成完成 model=a input_tokens=900 cached_tokens=- web_search_calls=1 工具切换=1",
            "runtime.usage #5 生成超时 model=a input_tokens=100 cached_tokens=5 web_search_calls=1 工具切换=1",
        )
    )
    row = telemetry.summaries(tmp_path, 1)["current"]
    assert (row["search_records"], row["search_input"], row["search_cached"]) == (2, 1300, 700)
    assert (
        row["changed_tools_records"],
        row["changed_tools_input"],
        row["changed_tools_cached"],
    ) == (2, 1500, 500)


def test_cache_phase_counts_exclude_missing_inconsistent_failed_and_legacy_rows(tmp_path):
    log_file(tmp_path).write_text(
        entries(
            "runtime.usage #1 生成完成 model=a 轮次=3 input_tokens=1000 cached_tokens=600 首轮输入=400 首轮读取=150 cache_write_tokens=200 ttl_12h_tokens=50 显式缓存=1 续轮断点=2",
            "runtime.usage #2 生成完成 model=a 轮次=1 input_tokens=100 cached_tokens=0 首轮输入=100 首轮读取=0 显式缓存=0 续轮断点=0",
            "runtime.usage #3 生成完成 model=a 轮次=2 input_tokens=200 cached_tokens=100 首轮输入=190 首轮读取=0",
            "runtime.usage #4 生成完成 model=a 轮次=2 input_tokens=300 cached_tokens=5 首轮输入=200 首轮读取=-",
            "runtime.usage #5 生成超时 model=a 轮次=1 input_tokens=10 cached_tokens=5 首轮输入=10 首轮读取=5",
            "runtime.usage #6 生成完成 model=a 轮次=1 input_tokens=100 cached_tokens=50",
            "runtime.cache 缓存对照 #1 首差=首次 cached_tokens=150 前缀时长=12h 背景断点=1",
            "runtime.cache 缓存对照 #2 首差=首次 cached_tokens=0 前缀时长=30m 背景断点=0",
            "runtime.openai 端点拒绝附加工具，恢复在请求开头声明本轮工具",
            "runtime.openai 端点拒绝第二组附加工具，合并到历史之后",
            "runtime.openai 端点拒绝工具说明断点，恢复当轮指令",
            "runtime.openai 端点拒绝长时缓存，恢复短时前缀",
            "runtime.openai 端点拒绝未知字段 secret",
        )
    )
    row = telemetry.summaries(tmp_path, 1)["current"]
    assert (row["cache_records"], row["cache_input"], row["cached"]) == (5, 1700, 755)
    assert (row["initial_records"], row["initial_input"], row["initial_cached"]) == (2, 500, 150)
    assert (row["continuation_records"], row["continuation_input"], row["continuation_cached"]) == (
        2,
        600,
        450,
    )
    assert row["initial_zero"] == row["first_zero"] == 1
    assert row["long_writes"] == 50
    assert row["explicit_records"] == row["regular_records"] == 1
    assert row["tool_breakpoints"] == 2
    assert row["long_prefix"] == row["context_marked"] == 1
    assert row["additional_tools_rejected"] == row["long_prefix_rejected"] == 1
    assert row["split_additions_rejected"] == 1
    assert row["tool_rule_rejected"] == 1
    assert "secret" not in json.dumps(row)


def test_deferred_background_uses_only_measured_first_rounds_without_joining_by_id(tmp_path):
    log_file(tmp_path).write_text(
        entries(
            "runtime.cache 缓存对照 #1 资料后置=1 历史规则=前缀 cached_tokens=9999",
            "runtime.cache 缓存对照 #2 历史规则=当轮",
            "runtime.cache 缓存对照 #3 历史规则=省略",
            "runtime.cache 缓存对照 #4 历史规则=secret",
            "runtime.usage #1 生成完成 model=a 轮次=2 input_tokens=2000 cached_tokens=1100 首轮输入=800 首轮读取=200 显式缓存=1 资料后置=1 首轮写入=500 cache_write_tokens=700",
            "runtime.usage #1 生成完成 model=a 轮次=1 input_tokens=200 cached_tokens=50 首轮输入=200 首轮读取=50 显式缓存=1 资料后置=1 首轮写入=0 cache_write_tokens=0",
            "runtime.usage #2 生成完成 model=a 轮次=1 input_tokens=100 cached_tokens=50 首轮输入=100 首轮读取=50 显式缓存=1 资料后置=1 首轮写入=-",
            "runtime.usage #3 生成完成 model=a 轮次=1 input_tokens=100 cached_tokens=10 首轮输入=100 首轮读取=10 显式缓存=1 资料后置=1 首轮写入=80 cache_write_tokens=5",
            "runtime.usage #4 生成失败 model=a 轮次=1 input_tokens=100 cached_tokens=0 首轮输入=100 首轮读取=0 显式缓存=1 资料后置=1",
            "runtime.usage #5 生成完成 model=a 轮次=1 input_tokens=100 cached_tokens=0 首轮输入=100 首轮读取=0 显式缓存=0 资料后置=1",
            "runtime.usage #6 生成完成 model=a 轮次=1 input_tokens=100 cached_tokens=10 首轮输入=100 首轮读取=80 显式缓存=1 资料后置=1",
        )
    )
    row = telemetry.summaries(tmp_path, 1)["current"]
    assert (row["deferred_records"], row["deferred_input"], row["deferred_cached"]) == (
        4,
        1200,
        310,
    )
    assert row["deferred_write_records"] == 2 and row["deferred_written"] == 500
    assert row["initial_records"] == 5 and row["continuation_records"] == 1
    assert (row["cache_records"], row["cache_input"], row["cached"]) == (6, 2600, 1220)
    assert row["rules_live"] == row["rules_prefix"] == row["rules_omitted"] == 1
    assert "secret" not in json.dumps(row)


@pytest.mark.parametrize("case", ["symlink", "hardlink", "parent", "public", "fifo", "missing"])
def test_telemetry_denies_untrusted_files(tmp_path, case):
    path = log_file(tmp_path)
    path.write_text(entries("channels.qq 发送成功 #42"))
    real = tmp_path / "other"
    if case == "parent":
        path.parent.rename(real)
        path.parent.symlink_to(real)
    elif case == "public":
        path.chmod(0o644)
    else:
        path.rename(real)
        if case == "symlink":
            path.symlink_to(real)
        elif case == "hardlink":
            os.link(real, path)
        elif case == "fifo":
            os.mkfifo(path)
    assert not any(telemetry.summaries(tmp_path, 0).values())


def test_telemetry_bounded_tail_drops_partial_first_line(tmp_path, monkeypatch):
    path = log_file(tmp_path)
    retained = entries("channels.qq 发送成功 #42", "channels.qq 发送成功 #43")
    path.write_text(entries("channels.qq 发送成功 #41") + retained)
    monkeypatch.setattr(telemetry, "_LIMIT", len(retained.encode()) + 2)
    assert telemetry.summaries(tmp_path, 0)["current"] == {"sent": 2}


async def test_editable_source_only_clean_tracked_modules_with_no_model_selected_files(
    tmp_path, monkeypatch
):
    root = checkout(tmp_path, traps=True)
    (root / TARGET).write_text("test = 'private draft'\n")
    monkeypatch.setattr(inspection, "__file__", str(root / "src/kasumi/tools/inspection.py"))
    snap = inspection.runtime_source(Settings())
    assert PROTECTED in snap.files and TARGET not in snap.files
    assert not any(k.endswith(("links.py", "local.py", "secret.py")) for k in snap.files)
    tools = Toolbox(Tools())
    snap.add_readers(tools)
    for name in ("../.env", "kasumi.toml", "src/kasumi/core/links.py", TARGET, "/etc/hosts"):
        output = await tools.invoke(
            "read_source", json.dumps({"path": name, "start": 1, "limit": 3})
        )
        assert "未授权" in output


async def test_installed_sources_must_match_running_wheel_manifest_and_mask_secrets(
    tmp_path, monkeypatch
):
    package = tmp_path / "kasumi"
    package.mkdir()
    valid = b"def legitimate():\n    return 1\n"
    items = []

    class Item(PackagePath):
        def locate(self):
            return tmp_path / self

    for name in ("engine.py", "modified.py", "kasumi.toml", "secret.py", "../.env"):
        data = valid + b"api_key = 'abc'\nexample = 'account-credential'\n# /Users/example/a\n"
        data += b"-----BEGIN PRIVATE KEY-----\nkey-body\n-----END PRIVATE KEY-----\n"
        item = Item("kasumi/" + name)
        item.hash = SimpleNamespace(
            mode="sha256",
            value=base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("="),
        )
        item.locate().write_bytes(data if name != "modified.py" else b"later local draft")
        items.append(item)
    monkeypatch.setattr(inspection.metadata, "distribution", lambda _: SimpleNamespace(files=items))
    monkeypatch.setattr(inspection, "__file__", str(package / "tools/inspection.py"))
    snap = inspection.runtime_source(Settings(openai=OpenAI(api_key="account-credential")))
    assert list(snap.files) == ["src/kasumi/engine.py"]
    tools = Toolbox(Tools())
    snap.add_readers(tools)
    output = await tools.invoke(
        "read_source", '{"path":"src/kasumi/engine.py","start":1,"limit":10}'
    )
    assert "legitimate" in output and output.count("已隐藏") == 6
    for secret in ("abc", "account-credential", "/Users/example", "key-body"):
        assert secret not in output
        assert "没有命中" in await tools.invoke("search_source", json.dumps({"query": secret}))


def test_room_cache_comparisons_report_counts_without_chat_text(tmp_path):
    log_file(tmp_path).write_text(
        entries(
            "runtime.cache 缓存对照 #1 首差=首次 群分块=2",
            "runtime.cache 缓存对照 #2 首差=群摘录 群分块=3 断点对齐=1 工具后置=0 跨轮对齐=1",
            "runtime.cache 缓存对照 #3 首差=群摘录 群分块=0 断点对齐=0 工具后置=1 跨轮对齐=1",
            "runtime.cache 缓存对照 #4 首差=other 群分块=private 断点对齐=private 工具后置=55",
        )
    )
    row = telemetry.summaries(tmp_path, 1)["current"]
    assert row["room_changed"] == 2 and row["room_records"] == 2
    assert row["aligned_records"] == row["late_tools_records"] == 1
    assert row["resumed_records"] == 1
    assert "private" not in str(row)
