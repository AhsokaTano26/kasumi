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
