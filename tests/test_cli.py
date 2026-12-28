import os
import subprocess
import sys

from kasumi.config import QQ, Settings
from kasumi.service import image_worker_env


def cli(path, *args, env=None, stdin=""):
    environment = {
        k: v for k, v in os.environ.items() if not k.startswith(("OPENAI_", "KASUMI_", "QQ_"))
    }
    return subprocess.run(
        [sys.executable, "-m", "kasumi", *args],
        cwd=path,
        text=True,
        capture_output=True,
        timeout=10,
        input=stdin,
        env={**environment, "KASUMI_HOME": str(path / "state"), **(env or {})},
    )


def test_init_and_offline_check_do_not_open_a_gateway_or_print_credentials(tmp_path):
    result = cli(tmp_path, "init")
    assert result.returncode == 0 and (tmp_path / "state" / "kasumi.toml").is_file()
    bad = cli(tmp_path, "--check")
    assert bad.returncode == 2 and "QQ_BOT_SECRET" in bad.stderr and "OPENAI_API_KEY" in bad.stderr
    good = cli(
        tmp_path,
        "--check",
        env={"QQ_BOT_ID": "42", "QQ_BOT_SECRET": "not-shown", "OPENAI_API_KEY": "secret-value"},
    )
    assert good.returncode == 0
    assert "WebSocket" in good.stdout and "responses" in good.stdout
    assert (
        "not-shown" not in good.stdout + good.stderr
        and "secret-value" not in good.stdout + good.stderr
    )
    assert not (tmp_path / "state" / "state" / "kasumi.sqlite3").exists()


def test_cli_default_data_stays_local_even_without_init(tmp_path):
    env = {"HOME": str(tmp_path), "KASUMI_HOME": "", "OPENAI_API_KEY": "offline-only"}
    project = tmp_path / "my bot"
    project.mkdir()
    home = project / ".kasumi"
    db = home / "state/kasumi.sqlite3"
    check = cli(project, "--check", "chat", env=env)
    assert check.returncode == 0 and "./.kasumi/state/kasumi.sqlite3" in check.stdout
    assert str(tmp_path) not in check.stdout
    assert not home.exists()
    chat = cli(project, "chat", "/a model", env=env)
    assert chat.returncode == 0 and db.is_file()
    if os.name == "posix":
        assert home.stat().st_mode & 0o077 == 0 and db.stat().st_mode & 0o077 == 0
    assert not (tmp_path / ".kasumi").exists()
    assert (home / ".gitignore").read_text().strip() == "*"
    original = db.read_bytes()
    assert cli(project, "init", env=env).returncode == 0
    assert (home / "kasumi.toml").is_file() and (home / "memory").is_dir()
    assert db.read_bytes() == original


def test_qq_and_terminal_have_separate_credential_requirements(tmp_path):
    no_qq = cli(tmp_path, env={"OPENAI_API_KEY": "local-key"})
    assert no_qq.returncode == 2 and "QQ_BOT_ID" in no_qq.stderr
    prompt = cli(
        tmp_path, "chat", "/a model", env={"OPENAI_API_KEY": "local-key", "OPENAI_MODEL": "small"}
    )
    assert prompt.returncode == 0 and "small" in prompt.stdout
    assert "local-key" not in prompt.stdout + prompt.stderr
    session = cli(
        tmp_path, "chat", env={"OPENAI_API_KEY": "local-key"}, stdin="/a help\n/a status\n/exit\n"
    )
    assert session.returncode == 0 and "/a new" in session.stdout and "空闲" in session.stdout


def test_offline_check_shows_effective_observer_scope_without_ids(tmp_path):
    (tmp_path / "kasumi.toml").write_text(
        '[history]\nrecord_all=true\nmodel_search_groups=["active-room","another-room"]\nmodel_search_private=true\n'
        '[access]\nowners=["actual-owner"]\n'
        '[memory.observer]\ngroups=["active-room","unused-room"]\nowner_private=true\nbudget_usd=1.0\nreset_day=11\n'
    )
    env = {"QQ_BOT_ID": "123", "QQ_BOT_SECRET": "not-real", "OPENAI_API_KEY": "not-real"}
    result = cli(tmp_path, "--check", env=env)
    assert result.returncode == 0
    assert "后台记忆整理 gpt-6-luna" in result.stdout and "每月 $1" in result.stdout
    assert "整理范围 1 个群" in result.stdout and "主人私聊开" in result.stdout
    assert not any(word in result.stdout for word in ("active-room", "unused-room", "actual-owner"))
    assert not (tmp_path / ".kasumi" / "state" / "kasumi.sqlite3").exists()
    env["OPENAI_BASE_URL"] = "https://api.example.org/v1"
    assert "后台记忆整理 关" in cli(tmp_path, "--check", env=env).stdout


def test_offline_check_displays_custom_dns_without_contacting_it(tmp_path):
    env = {"OPENAI_API_KEY": "test-only", "KASUMI_DNS_SERVER": "192.0.2.1"}
    result = cli(tmp_path, "--check", "chat", env=env)
    assert result.returncode == 0 and "Kasumi DNS · 192.0.2.1" in result.stdout


def test_offline_check_reports_long_term_recording_and_context_separately(tmp_path):
    (tmp_path / "kasumi.toml").write_text(
        "[history]\nrecord_all=true\nprofiles=true\n[memory]\nenabled=false\n"
    )
    env = {"QQ_BOT_ID": "123", "QQ_BOT_SECRET": "secret-id", "OPENAI_API_KEY": "private-key"}
    result = cli(tmp_path, "--check", env=env)
    assert result.returncode == 0 and "长期归档" in result.stdout and "个人画像 开" in result.stdout
    assert "跨聊天共享画像 开" in result.stdout
    assert "模型历史检索 私聊关 · 群授权 0 个" in result.stdout
    assert "模型读取画像 关" in result.stdout and "Markdown 开" in result.stdout
    assert "secret-id" not in result.stdout and "private-key" not in result.stdout
    assert not (tmp_path / "state" / "state" / "kasumi.sqlite3").exists()
    assert "长期归档" not in cli(tmp_path, "--check", "chat", env=env).stdout
    (tmp_path / "kasumi.toml").write_text(
        "[history]\nrecord_all=true\nprofiles=true\nshare_profiles=false\n"
        'model_search_groups=["private-1"]\nmodel_search_private=true\n'
        '[qq]\nfull_groups=["private-1","private-2"]\n'
        '[chat.group_context]\n"private-1"=12\n"private-3"=12\n'
    )
    result = cli(tmp_path, "--check", env=env)
    assert "跨聊天共享画像 关" in result.stdout and "模型读取画像 开" in result.stdout
    assert "群上下文 2 个 · 纳入普通发言 1 个" in result.stdout
    assert "模型历史检索 私聊开 · 群授权 1 个" in result.stdout
    assert "private-" not in result.stdout


def test_bad_config_exits_cleanly_without_traceback(tmp_path):
    (tmp_path / "bad.toml").write_text("[chat]\nqueue_size=0")
    result = cli(tmp_path, "--config", "bad.toml", "--check")
    assert result.returncode == 2 and "queue_size" in result.stderr
    assert "Traceback" not in result.stderr


def test_check_reports_drawing_scope_without_group_ids(tmp_path):
    env = {
        "QQ_BOT_ID": "42",
        "QQ_BOT_SECRET": "secret",
        "OPENAI_API_KEY": "secret",
        "OPENAI_IMAGE_MODEL": "image-example",
        "OPENAI_IMAGE_GROUPS": "private1,private2,private1",
        "OPENAI_IMAGE_OWNER_GROUPS": "private2,private3,private3",
    }
    result = cli(tmp_path, "--check", env=env)
    assert result.returncode == 0 and "按需画图 image-example" in result.stdout
    assert "仅主人群 2 个 · 全员群授权 1 个" in result.stdout and "180s" in result.stdout
    assert "private" not in result.stdout and "secret" not in result.stdout
    assert "按需画图" not in cli(tmp_path, "--check", "chat", env=env).stdout


def test_large_images_have_process_local_limits_and_no_offline_relaunch(tmp_path, monkeypatch):
    monkeypatch.delenv("MallocLargeCache", raising=False)
    cfg = Settings(home=tmp_path, qq=QQ(max_image_bytes=10_000_000))
    monkeypatch.setattr(sys, "platform", "linux")
    assert not image_worker_env(cfg)
    monkeypatch.setattr(sys, "platform", "darwin")
    assert image_worker_env(cfg) == {"MallocLargeCache": "0"}
    assert "MallocLargeCache" not in os.environ
    assert not image_worker_env(Settings(home=tmp_path))
    cfg.qq.images = False
    assert not image_worker_env(cfg)
    cfg.qq.images = True
    for value in ("0", "1"):
        monkeypatch.setenv("MallocLargeCache", value)
        assert not image_worker_env(cfg)
    monkeypatch.delenv("MallocLargeCache")
    (tmp_path / "kasumi.toml").write_text("[qq]\nmax_image_bytes=10000000\nmax_images=3\n")
    env = {"QQ_BOT_ID": "42", "QQ_BOT_SECRET": "test", "OPENAI_API_KEY": "test"}
    check = cli(tmp_path, "--check", env=env)
    assert check.returncode == 0 and "看图 每轮 3 张 · 单张上限 10,000,000 字节" in check.stdout
    assert not (tmp_path / "state").exists()


def test_offline_check_shows_effective_token_budget_and_reasoning_only_for_selected_model(tmp_path):
    (tmp_path / "kasumi.toml").write_text(
        '[openai]\nmax_output_tokens=4096\nreasoning_effort_by_model={"gpt-6.3-astra"="low"}\n'
        "[tools]\nmax_rounds=12\nmax_calls=24\n"
    )
    for model, effort in [("gpt-6.3-astra", "low"), ("custom", "默认")]:
        result = cli(
            tmp_path,
            "--check",
            "chat",
            env={"OPENAI_MODEL": model, "OPENAI_API_KEY": "secret-for-test"},
        )
        assert result.returncode == 0 and "4096" in result.stdout
        assert f"推理强度 {effort}" in result.stdout
        assert "本地工具最多 12 轮、24 次" in result.stdout
        assert "secret-for-test" not in result.stdout + result.stderr


def test_check_shows_prompt_only_and_api_short_replies_separately(tmp_path):
    env = {"OPENAI_API_KEY": "offline-only", "OPENAI_MODEL": "gpt-5.4-mini"}
    assert "聊天短答 开（verbosity=low）" in cli(tmp_path, "--check", "chat", env=env).stdout
    custom = {**env, "OPENAI_BASE_URL": "https://provider.test/v1"}
    assert "聊天短答 开（提示词）" in cli(tmp_path, "--check", "chat", env=custom).stdout
    (tmp_path / "kasumi.toml").write_text("[chat]\nconcise_replies=false\n")
    check = cli(tmp_path, "--check", "chat", env=env)
    assert check.returncode == 0 and "聊天短答 关" in check.stdout
    assert "verbosity=low" not in check.stdout and not (tmp_path / "state").exists()
