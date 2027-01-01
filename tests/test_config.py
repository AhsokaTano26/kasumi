from pathlib import Path

import pytest

from kasumi import config


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    # load(env={}) still consults the working directory's .env and TOML files.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))


def test_gif_can_follow_images_without_opening_mp4_or_changing_legacy_motion(tmp_path):
    from kasumi.cli import qq_features

    assert "GIF 关 · MP4 关" in qq_features(config.load(env={}))
    (tmp_path / "kasumi.toml").write_text('[qq]\nmotion="owner"\n')
    assert "GIF 主人私聊 · MP4 主人私聊" in qq_features(config.load(env={}))
    (tmp_path / "kasumi.toml").write_text('[qq]\nmotion="off"\ngif_as_image=true\n')
    assert "GIF 开 · MP4 关" in qq_features(config.load(env={}))
    cfg = config.load(env={"KASUMI_GIF_AS_IMAGE": "false"})
    assert "GIF 关 · MP4 关" in qq_features(cfg)
    with pytest.raises(config.ConfigError, match="KASUMI_GIF_AS_IMAGE"):
        config.load(env={"KASUMI_GIF_AS_IMAGE": "unknown"})


def test_proactive_chat_requires_each_group_to_opt_in(tmp_path):
    from kasumi.cli import qq_features

    assert config.load(env={}).chat.proactive_groups == []
    (tmp_path / "kasumi.toml").write_text(
        '[qq]\nfull_groups=["one", "two"]\n[chat]\ngroup_context={one=8, two=8}\n'
        'proactive_groups=["one"]\n'
    )
    cfg = config.load(env={})
    assert cfg.chat.proactive_groups == ["one"]
    assert "低频接话 1 个群" in qq_features(cfg)
    assert "每群每天最多判断 48 次，间隔至少 15 分钟" in qq_features(cfg)
    both = config.load(env={"KASUMI_PROACTIVE_GROUPS": "one,two"})
    assert "低频接话 2 个群" in qq_features(both)
    assert "每群每天最多判断 48 次，间隔至少 15 分钟" in qq_features(both)
    opts = {"KASUMI_PROACTIVE_GROUPS": "two, third"}
    cfg = config.load(env=opts)
    assert cfg.chat.proactive_groups == ["two", "third"]
    assert "低频接话 1 个群" in qq_features(cfg)
    cfg.access.allowed_groups = ["one"]
    assert "低频接话 0 个群" in qq_features(cfg)
    with pytest.raises(config.ConfigError, match="chat.proactive_groups"):
        config.load(env={"KASUMI_PROACTIVE_GROUPS": "../bad"})


def test_dns_defaults_to_system_and_accepts_dotenv_before_upgrade(tmp_path):
    assert config.load(env={}).service.dns_server is None
    (tmp_path / "kasumi.toml").write_text('[service]\ndns_server="2001:db8::1"')
    assert config.load(env={}).service.dns_server == "2001:db8::1"
    (tmp_path / ".env").write_text("KASUMI_DNS_SERVER=192.0.2.1\n")
    assert config.load(env={}).service.dns_server == "192.0.2.1"
    assert config.load(env={"KASUMI_DNS_SERVER": "192.0.2.2"}).service.dns_server == "192.0.2.2"


@pytest.mark.parametrize("server", ["bad-secret.test", "0.0.0.0", "::", "224.0.0.1", "1.1.1.1:53"])
def test_dns_rejects_invalid_destinations_without_echoing_input(server):
    with pytest.raises(config.ConfigError, match="service.dns_server") as caught:
        config.load(env={"KASUMI_DNS_SERVER": server})
    assert server not in str(caught.value)


def test_image_understanding_honors_an_explicit_global_deadline(tmp_path):
    cfg = config.load(env={}).openai
    assert cfg.timeout_seconds == 60 and cfg.vision_timeout == 120
    path = tmp_path / "kasumi.toml"
    path.write_text("[openai]\ntimeout_seconds=45")
    assert config.load(env={}).openai.vision_timeout == 45
    path.write_text("[openai]\ntimeout_seconds=60\nvision_timeout_seconds=100")
    assert config.load(env={}).openai.vision_timeout == 100
    path.write_text("[openai]\nvision_timeout_seconds=301")
    with pytest.raises(config.ConfigError):
        config.load(env={})


def test_connection_defaults_and_explicit_retry_policy(tmp_path):
    path = tmp_path / "kasumi.toml"
    defaults = config.load(env={}).openai
    assert defaults.connect_timeout_seconds == 8 and defaults.setup_retries == 1
    assert defaults.retry_transient == 0
    config.initialize(tmp_path)
    assert config.load(env={}).openai.setup_retries == 1
    for count in (0, 1, 2):
        path.write_text(f"[openai]\nretry_transient={count}")
        assert config.load(env={}).openai.setup_retries == count
    path.write_text("[openai]\nretry_transient=2\nconnect_retries=0\nconnect_timeout_seconds=4")
    opts = config.load(env={}).openai
    assert (
        opts.setup_retries == 0 and opts.retry_transient == 2 and opts.connect_timeout_seconds == 4
    )
    for setting in (
        "connect_timeout_seconds=0",
        "connect_timeout_seconds=301",
        "connect_retries=3",
    ):
        path.write_text(f"[openai]\n{setting}")
        with pytest.raises(config.ConfigError):
            config.load(env={})


def test_model_history_can_be_enabled_without_enabling_management(tmp_path):
    path = tmp_path / "kasumi.toml"
    path.write_text('[history]\nmodel_search_groups=["room"]')
    with pytest.raises(config.ConfigError, match="record_all"):
        config.load(env={})
    path.write_text('[history]\nrecord_all=true\nmodel_search_groups=["room"]')
    cfg = config.load(env={})
    assert cfg.history.model_search_groups == ["room"]
    assert not cfg.history.model_search_private and not cfg.management.enabled
    env = {"KASUMI_HISTORY_SEARCH_PRIVATE": "true", "KASUMI_HISTORY_SEARCH_GROUPS": "a, b"}
    cfg = config.load(env=env)
    assert cfg.history.model_search_private and cfg.history.model_search_groups == ["a", "b"]
    assert not cfg.management.enabled and not cfg.management.groups
    for key, invalid in (("PRIVATE", "wrong"), ("GROUPS", "a,*")):
        with pytest.raises(config.ConfigError):
            config.load(env=env | {"KASUMI_HISTORY_SEARCH_" + key: invalid})


def test_default_home_follows_each_launch_directory_not_user_or_config(tmp_path, monkeypatch):
    legacy = tmp_path / ".kasumi"
    legacy.mkdir()
    (legacy / "kasumi.toml").write_text('[openai]\nmodel="legacy"\n')
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    monkeypatch.chdir(first)
    cfg = config.load(env={})
    assert cfg.home == config.Settings().home == first / ".kasumi"
    assert cfg.database == first / ".kasumi/state/kasumi.sqlite3"
    assert cfg.openai.model != "legacy" and not cfg.home.exists()
    config.initialize(cfg.home)
    (cfg.home / "kasumi.toml").write_text('[openai]\nmodel="local"\n')
    assert config.load(env={}).openai.model == "local"
    monkeypatch.chdir(second)
    other = config.load(cfg.home / "kasumi.toml", env={})
    assert other.openai.model == "local"
    assert other.home == config.Settings().home == second / ".kasumi"
    assert cfg.database == first / ".kasumi/state/kasumi.sqlite3"
    assert not other.home.exists()


def test_custom_home_and_state_dir_override_defaults_independently(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    (project / ".env").write_text("KASUMI_HOME=./private\nKASUMI_STATE_DIR=./db\n")
    cfg = config.load(env={})
    assert cfg.home == project / "private"
    assert cfg.database == project / "db/kasumi.sqlite3"
    custom = config.load(env={"KASUMI_HOME": "~/.kasumi", "KASUMI_STATE_DIR": ""})
    assert custom.home == tmp_path / ".kasumi"
    assert custom.database == tmp_path / ".kasumi/state/kasumi.sqlite3"
    assert not (project / ".kasumi").exists()


def test_only_local_env_is_read_and_process_values_win(tmp_path):
    home = tmp_path / "persona"
    home.mkdir()
    (tmp_path / ".env").write_text("QQ_BOT_ID=1234\nQQ_BOT_SECRET=qq-local\nOPENAI_API_KEY=local\n")
    (home / "kasumi.toml").write_text('[openai]\nmodel="home"\n')
    (tmp_path / "kasumi.toml").write_text('[openai]\nmodel="project"\n')
    cfg = config.load(env={"KASUMI_HOME": str(home), "OPENAI_API_KEY": "env-key"})
    assert cfg.openai.model == "project"
    assert cfg.qq.app_id == "1234"
    assert cfg.qq.secret.get_secret_value() == "qq-local"
    assert cfg.openai.api_key.get_secret_value() == "env-key"
    assert "env-key" not in repr(cfg) and "qq-local" not in repr(cfg)
    assert cfg.home == home
    assert not cfg.missing()
    alt = config.load(home / "kasumi.toml", env={"OPENAI_MODEL": "override"})
    assert alt.openai.model == "override"
    assert config.load(home / "kasumi.toml", env={}).openai.model == "home"


def test_release_checks_watch_the_same_files_as_load(tmp_path, monkeypatch):
    for key in ("KASUMI_CONFIG", "KASUMI_HOME", "KASUMI_QUOTA_FILE", "KASUMI_OBSERVER_FILE"):
        monkeypatch.delenv(key, raising=False)
    env = Path(".env")
    assert config.config_files(None) == (env,)
    config.initialize(tmp_path / ".kasumi")
    assert config.config_files(None) == (env, tmp_path / ".kasumi/kasumi.toml")
    project = Path("kasumi.toml")
    project.touch()
    assert config.config_files(None) == (env, project)
    env.write_text(
        "KASUMI_CONFIG=custom.toml\nKASUMI_QUOTA_FILE=~/budget.toml\n"
        "KASUMI_OBSERVER_FILE=memory.toml\n"
    )
    extras = (tmp_path / "budget.toml", Path("memory.toml"))
    assert config.config_files(None) == (env, Path("custom.toml"), *extras)
    monkeypatch.setenv("KASUMI_CONFIG", "process.toml")
    assert config.config_files(None) == (env, Path("process.toml"), *extras)
    assert config.config_files(Path("~/override.toml")) == (
        env,
        tmp_path / "override.toml",
        *extras,
    )


def test_init_creates_private_templates_without_overwriting(tmp_path):
    home = tmp_path / "kasumi"
    config.initialize(home)
    soul = home / "SOUL.md"
    assert "Kasumi" in soul.read_text()
    soul.write_text("custom")
    config.initialize(home)
    assert soul.read_text() == "custom"
    assert (home / "SOUL_LIGHT.md").is_file()
    assert (home / "memory").is_dir() and (home / "stickers").is_dir()
    assert home.stat().st_mode & 0o077 == 0
    settings = config.load(home / "kasumi.toml", env={"KASUMI_HOME": str(home)})
    assert set(settings.missing()) == {"QQ_BOT_ID", "QQ_BOT_SECRET", "OPENAI_API_KEY"}
    assert settings.missing(terminal=True) == ["OPENAI_API_KEY"]


@pytest.mark.parametrize(
    "toml",
    [
        "[chat]\ndebounce_ms=2000\nmax_debounce_ms=100",
        "[chat]\nhistory_turns=-1",
        '[chat]\nconcise_replies="false"',
        '[openai]\nmodel="   "',
        '[openai]\nbase_url="file:///tmp/api"',
        '[openai]\nprotocol="other"',
        '[openai]\nreasoning_effort_by_model={"mini"="invalid"}',
        '[access]\nallowed_group=["x"]',
        '[access]\nowners=["../foo"]',
        '[access]\nallowed_users="*"',
        "[qq]\nuse_websocket=false",
        "not valid toml",
    ],
)
def test_reject_invalid_configuration(tmp_path, toml):
    path = tmp_path / "conf.toml"
    path.write_text(toml)
    with pytest.raises(config.ConfigError):
        config.load(path, env={})


def test_explicit_missing_file_and_blank_credentials_fail_closed(tmp_path):
    with pytest.raises(config.ConfigError):
        config.load(Path("typo.toml"), env={})
    cfg = config.load(env={"KASUMI_HOME": str(tmp_path), "OPENAI_API_KEY": "  ", "QQ_BOT_ID": "1"})
    assert set(cfg.missing()) == {"QQ_BOT_SECRET", "OPENAI_API_KEY"}


def test_env_rejects_legacy_webhook_setting_and_does_not_log_invalid_secret():
    with pytest.raises(config.ConfigError, match="QQ_USE_WEBSOCKET"):
        config.load(env={"QQ_USE_WEBSOCKET": "false"})
    with pytest.raises(config.ConfigError) as exc:
        config.load(env={"OPENAI_BASE_URL": "https://test:key@invalid", "QQ_BOT_SECRET": "abc123"})
    assert "abc123" not in str(exc.value)
    assert "test:key" not in str(exc.value)


def test_images_have_their_own_opt_in_and_env_override(tmp_path):
    assert config.load(env={}).openai.image_model is None
    (tmp_path / "kasumi.toml").write_text(
        '[openai]\nweb_search_groups=["search"]\nimage_groups=["toml"]\n'
        'image_model="test-1"\nimage_quality="low"\nimage_timeout_seconds=45\n'
    )
    (tmp_path / ".env").write_text("OPENAI_IMAGE_MODEL=test-2\nOPENAI_IMAGE_GROUPS=g1, g2\n")
    prefs = config.load(env={}).openai
    assert prefs.image_model == "test-2" and prefs.image_groups == ["g1", "g2"]
    assert prefs.web_search_groups == ["search"] and not prefs.web_search
    assert prefs.image_quality == "low" and prefs.image_timeout_seconds == 45
    assert config.load(env={"OPENAI_IMAGE_GROUPS": "g3"}).openai.image_groups == ["g3"]
    for value in ["*", "g1,", "../me", "https://not-a-group"]:
        with pytest.raises(config.ConfigError):
            config.load(env={"OPENAI_IMAGE_GROUPS": value})
        with pytest.raises(config.ConfigError):
            config.load(env={"OPENAI_IMAGE_OWNER_GROUPS": value})


def test_owner_image_groups_can_be_configured_without_granting_member_access(tmp_path):
    (tmp_path / "kasumi.toml").write_text('[openai]\nimage_owner_groups=["room"]\n')
    assert config.load(env={}).openai.image_owner_groups == ["room"]
    opts = config.load(env={"OPENAI_IMAGE_OWNER_GROUPS": "a, b"}).openai
    assert opts.image_owner_groups == ["a", "b"]
    assert opts.image_groups == [] and opts.web_search_groups == []


def test_reject_a_mistyped_api_url_before_startup():
    for url in [
        "https://a b.com/v1",
        "https://api.example.org/v1/responses",
        "https://provider.test/v1/chat/completions",
    ]:
        with pytest.raises(config.ConfigError):
            config.load(env={"OPENAI_BASE_URL": url})


def test_separate_router_requires_both_api_settings_and_hides_keys():
    url = "https://routing.test/v1"
    for env in (
        {"OPENAI_ROUTER_API_KEY": "router-key"},
        {"OPENAI_ROUTER_BASE_URL": url},
        {"OPENAI_ROUTER_BASE_URL": url + "/responses", "OPENAI_ROUTER_API_KEY": "router-key"},
    ):
        with pytest.raises(config.ConfigError) as exc:
            config.load(env=env)
        assert "router-key" not in str(exc.value)
    cfg = config.load(
        env={
            "OPENAI_ROUTER_BASE_URL": url,
            "OPENAI_ROUTER_API_KEY": "router-key",
            "OPENAI_ROUTER_MODEL": "classifier",
        }
    )
    assert cfg.openai.router_base_url == url and cfg.openai.router_model == "classifier"
    assert "router-key" not in repr(cfg)
