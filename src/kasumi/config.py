"""Local-only settings. Only explicitly named environment variables are consumed."""

import os
import re
import tomllib
from collections.abc import Mapping
from datetime import date
from ipaddress import ip_address
from pathlib import Path
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

from dotenv import dotenv_values
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

TEMPLATES = Path(__file__).with_name("templates")
OpenID = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
ModelName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.:/-]{1,160}$")]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


class ConfigError(ValueError):
    """Safe to show on stderr, without interpolating credentials."""


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)


class QQ(Options):
    app_id: str = Field("", pattern=r"^\d*$")
    secret: SecretStr = SecretStr("")
    typing_seconds: int = Field(0, ge=0, le=60)
    full_groups: list[OpenID] = []
    group_file_groups: list[OpenID] = []
    max_group_file_bytes: int = Field(10_000_000, ge=1024, le=10_000_000)
    group_file_chars: int = Field(12_000, ge=100, le=12_000)
    quote_replies: bool = False
    markdown: bool = True
    stream_private: bool = False
    pdf: Literal["off", "owner", "all"] = "off"
    pdf_mode: Literal["model", "text"] = "model"
    max_pdf_bytes: int = Field(4_000_000, ge=1024, le=10_000_000)
    motion: Literal["off", "owner", "all"] = "off"
    gif_as_image: bool = False
    voice: Literal["off", "owner", "all"] = "off"
    max_voice_bytes: int = Field(4_000_000, ge=1024, le=12_000_000)
    documents: Literal["off", "owner", "all"] = "off"
    max_video_bytes: int = Field(20_000_000, ge=1024, le=32_000_000)
    max_document_bytes: int = Field(8_000_000, ge=1024, le=32_000_000)
    document_chars: int = Field(6000, ge=100, le=32_000)
    images: bool = True
    max_images: int = Field(3, ge=1, le=6)
    max_image_bytes: int = Field(4_000_000, ge=1024, le=10_000_000)
    image_hosts: list[str] = [
        "multimedia.nt.qq.com",
        "multimedia.nt.qq.com.cn",
        "gchat.qpic.cn",
        "c2cpicdw.qpic.cn",
    ]

    def motion_scope(self, kind: str) -> str:
        if kind == "gif" and self.gif_as_image:
            return "all" if self.images else "off"
        return self.motion


class OpenAI(Options):
    api_key: SecretStr = SecretStr("")
    base_url: str = "https://api.openai.com/v1"
    model: ModelName = "gpt-5.4-mini"
    protocol: Literal["responses", "chat_completions"] = "responses"
    models: list[ModelName] = []
    max_output_tokens: int = Field(1200, ge=32, le=32768)
    reasoning_effort_by_model: dict[
        ModelName, Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]
    ] = {}
    timeout_seconds: float = Field(60, gt=0, le=300)
    vision_timeout_seconds: float | None = Field(None, gt=0, le=300)
    connect_timeout_seconds: float = Field(8, gt=0, le=300)
    connect_retries: int | None = Field(None, ge=0, le=2)
    stream: bool = False
    stream_idle_seconds: float = Field(30, gt=0, le=300)
    stream_idle_by_model: dict[ModelName, Annotated[float, Field(gt=0, le=300)]] = {}
    stream_tool_idle_seconds: float | None = Field(None, gt=0, le=300)
    resume_attempts: int = Field(0, ge=0, le=2)
    retry_transient: int = Field(0, ge=0, le=2)
    web_search: bool = False
    web_search_context_size: Literal["low", "medium", "high"] | None = None
    prompt_cache: bool = True
    prompt_cache_prefix_ttl: Literal["auto", "30m", "12h"] = "auto"
    web_search_groups: list[OpenID] = []
    web_search_terminal: bool = True
    image_model: ModelName | None = None
    image_groups: list[OpenID] = []
    image_owner_groups: list[OpenID] = []
    image_quality: Literal["low", "medium", "high", "auto"] = "medium"
    image_timeout_seconds: float = Field(180, gt=0, le=300)
    image_concurrency: int = Field(1, ge=1, le=8)
    router_model: ModelName | None = None
    router_api_key: SecretStr = SecretStr("")
    router_base_url: str | None = None
    router_protocol: Literal["responses", "chat_completions"] | None = None
    router_timeout_seconds: float = Field(5, gt=0, le=30)
    side_model: ModelName | None = None
    transcription_model: ModelName | None = None

    @field_validator("base_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        url = urlsplit(value)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or any(c.isspace() for c in value)
            or url.path.rstrip("/").endswith(("/responses", "/chat/completions"))
            or url.username is not None
            or url.query
            or url.fragment
            or url.port == 0
        ):
            raise ValueError(
                "请填写 HTTP(S) API 根地址，如 https://api.openai.com/v1，不要附加接口名、凭证或查询参数"
            )
        return value.rstrip("/")

    @model_validator(mode="after")
    def validate_tools(self) -> Self:
        if (self.router_base_url is not None) != bool(
            self.router_api_key.get_secret_value().strip()
        ):
            raise ValueError(
                "独立分类服务需要同时设置 OPENAI_ROUTER_BASE_URL 和 OPENAI_ROUTER_API_KEY"
            )
        if self.router_base_url is not None:
            self.router_base_url = self.validate_url(self.router_base_url)
        if self.web_search and self.protocol != "responses":
            raise ValueError("web_search 需要使用 responses")
        if self.resume_attempts and not (self.stream and self.protocol == "responses"):
            raise ValueError("resume_attempts 需要开启 responses 流式读取")
        return self

    @property
    def vision_timeout(self) -> float:
        """Keep an operator's explicit global deadline unless they opt into a different one."""
        if self.vision_timeout_seconds is not None:
            return self.vision_timeout_seconds
        return self.timeout_seconds if "timeout_seconds" in self.model_fields_set else 120

    @property
    def setup_retries(self) -> int:
        """Preserve the retry policy of existing installations that set it explicitly."""
        if self.connect_retries is not None:
            return self.connect_retries
        return self.retry_transient if "retry_transient" in self.model_fields_set else 1

    @property
    def available_models(self) -> list[str]:
        return list(dict.fromkeys([self.model, *self.models]))

    def supports_low_verbosity(self, model: str) -> bool:
        # Compatible endpoints can reject unknown parameters, even with the same model ID.
        return self.base_url == "https://api.openai.com/v1" and bool(
            re.fullmatch(r"gpt-(?:5\.4(?:-mini)?|6\.3-astra)(?:-\d{4}-\d{2}-\d{2})?", model)
        )


class Access(Options):
    owners: list[OpenID] = []
    # Billing only. This is deliberately independent of owners and chat admission.
    unlimited_users: list[OpenID] = []
    owner_name: str = Field("", max_length=32, pattern=r"^[\p{L}\p{N}_.· -]*$")
    allowed_users: list[OpenID] = []
    allowed_groups: list[OpenID] = []
    ignored_users: list[OpenID] = []
    private: bool = True
    groups: bool = True

    @property
    def owner_label(self) -> str:
        # Never assign a single display name to several people or expose an OpenID as a name.
        return (
            self.owner_name if len(self.owners) == 1 and self.owner_name not in self.owners else ""
        )


BudgetUSD = Annotated[
    float, Field(ge=0.000001, le=1_000_000, multiple_of=0.000001, allow_inf_nan=False)
]


class SharedBudget(Options):
    """Only ordinary users spend from this pool. Dates use Beijing time."""

    first_day: date
    reset_day: int = Field(ge=1, le=31)
    budget_usd: BudgetUSD
    reserve_usd: float = Field(0.0, ge=0, le=1_000_000, multiple_of=0.000001, allow_inf_nan=False)

    @model_validator(mode="after")
    def usable(self) -> Self:
        if self.reserve_usd >= self.budget_usd:
            raise ValueError("安全预留必须小于共享预算")
        return self


class Quota(Options):
    """Estimated standard API cost per QQ account, shared by all conversations."""

    enabled: bool = True
    five_hour_usd: BudgetUSD = 0.50
    weekly_usd: BudgetUSD = 2.50
    shared: SharedBudget | None = None


class Chat(Options):
    concise_replies: bool = True
    notify_takeover: bool = False
    progress_seconds: int = Field(30, ge=0, le=900)
    debounce_ms: int = Field(900, ge=0, le=15000)
    media_debounce_ms: int = Field(1800, ge=0, le=15000)
    max_debounce_ms: int = Field(4500, ge=0, le=30000)
    history_turns: int = Field(16, ge=0, le=200)
    history_chars: int = Field(18000, ge=0, le=200000)
    input_chars: int = Field(8000, ge=1, le=50000)
    concurrency: int = Field(4, ge=1, le=64)
    queue_size: int = Field(5, ge=1, le=30)
    queue_merge_ms: int = Field(1500, ge=0, le=15000)
    fast_followup_seconds: int = Field(35, ge=0, le=60)
    max_per_minute: int = Field(20, ge=1, le=300)
    bubble_chars: int = Field(900, ge=64, le=1500)
    max_bubbles: int = Field(4, ge=1, le=5)
    bubble_style: Literal["smart", "short", "plain"] = "smart"
    short_bubble_users: list[OpenID] = []
    bubble_delay_ms: int = Field(250, ge=0, le=5000)
    group_context: dict[OpenID, Annotated[int, Field(ge=1, le=100)]] = {}
    proactive_groups: list[OpenID] = []
    sticker_budget_usd: float = Field(0.0, ge=0, le=100, allow_inf_nan=False)
    group_context_chars: int = Field(2000, ge=128, le=8000)
    group_context_seconds: int = Field(1800, ge=60, le=86400)
    reply_to_bot: bool = True
    group_repeat_limit: int = Field(3, ge=0, le=100)
    group_max_debounce_ms: int = Field(3000, ge=0, le=30000)
    group_text_debounce_ms: int = Field(1200, ge=0, le=15000)
    group_media_debounce_ms: int = Field(2500, ge=0, le=15000)

    @model_validator(mode="after")
    def check_debounce(self) -> Self:
        if self.debounce_ms > self.max_debounce_ms:
            raise ValueError("debounce_ms 不能大于 max_debounce_ms")
        return self


class Observer(Options):
    """Paid background reading is a separate opt-in, narrower than model search."""

    groups: list[OpenID] = []
    owner_private: bool = False
    model: Literal["gpt-6-luna", "gpt-5.4-nano", "gpt-5.4-mini"] = "gpt-6-luna"
    budget_usd: float = Field(0.0, ge=0, le=100, allow_inf_nan=False)
    reset_day: int = Field(1, ge=1, le=31)
    batch_messages: int = Field(96, ge=4, le=160)
    idle_seconds: int = Field(600, ge=30, le=86400)
    opening_day: date | None = None
    opening_usd: float = Field(0, ge=0, le=100, allow_inf_nan=False)

    @model_validator(mode="after")
    def check_opening(self) -> Self:
        if self.opening_usd and self.opening_day is None:
            raise ValueError("记忆整理期初用量需要指定实际发生日期")
        return self


class Companion(Options):
    """Opt in independently of archiving, retrieval and the observer."""

    groups: list[OpenID] = []
    owner_private: bool = False
    backfill_days: int = Field(0, ge=0, le=30)
    replay_through: int = Field(0, ge=0, le=2**63 - 1)
    idea_replay_through: int = Field(0, ge=0, le=2**63 - 1)
    association_replay_through: int = Field(0, ge=0, le=2**63 - 1)
    action_budget_usd: float = Field(0, ge=0, le=1, allow_inf_nan=False)
    public_search: bool = False
    contact_owner: OpenID | None = None


class Memory(Options):
    enabled: bool = True
    recall_chars: int = Field(2000, ge=0, le=8000)
    summary_chars: int = Field(1200, ge=0, le=8000)
    state_chars: int = Field(600, ge=0, le=1200)
    observer: Observer = Observer()

    @property
    def automatic_recall(self) -> bool:
        return self.enabled and self.recall_chars >= 160


class HistoryOptions(Options):
    record_all: bool = False
    profiles: bool = False
    share_profiles: bool = True
    cross_group_profiles: list[OpenID] = []
    model_search_groups: list[OpenID] = []
    model_search_private: bool = False
    import_review_groups: list[OpenID] = []
    semantic_search: bool = True

    @model_validator(mode="after")
    def validate_archive(self) -> Self:
        if self.profiles and not self.record_all:
            raise ValueError("个人画像需要开启 history.record_all")
        if (self.model_search_groups or self.model_search_private) and not self.record_all:
            raise ValueError("模型检索长期归档需要开启 history.record_all")
        return self


class Background(Options):
    enabled: bool = True
    notify: bool = True
    active_notifications: bool = False
    concurrency: int = Field(2, ge=1, le=8)
    max_pending: int = Field(6, ge=1, le=12)
    keep_days: int = Field(7, ge=1, le=365)
    poll_seconds: int = Field(5, ge=1, le=60)


class Scope(Options):
    owner: bool = True
    users: list[OpenID] = []
    groups: list[OpenID] = []


class ImageFolder(Scope):
    path: Path = Field(strict=False)

    @field_validator("path")
    @classmethod
    def directory(cls, value: Path) -> Path:
        path = value.expanduser()
        if not path.is_absolute() or not path.name or ".." in path.parts or path == Path.home():
            raise ValueError("请填写专门用于分享图片的绝对目录")
        return path


class Repository(Scope):
    path: str = Field(min_length=1)
    name: str = Field("", max_length=60)
    description: str = Field("", max_length=240)
    group_name_keywords: list[Annotated[str, StringConstraints(min_length=1, max_length=40)]] = (
        Field(default_factory=list, max_length=12)
    )
    allow_all_guests: bool = False
    auto_pull_secs: int = Field(0, ge=0, le=31536000)

    @field_validator("path")
    @classmethod
    def absolute(cls, value: str) -> str:
        path = Path(value).expanduser()
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError("请填写仓库的绝对路径")
        return str(path)


class PageReader(Scope):
    hosts: list[Annotated[str, StringConstraints(pattern=r"^[a-z0-9.-]{1,253}$")]] = []


class Bilibili(Scope):
    executable: str = Field(min_length=1)
    audio_ids: list[Annotated[str, StringConstraints(pattern=r"^BV[A-Za-z0-9]{10}$")]] = Field(
        default_factory=list, max_length=256
    )

    @field_validator("executable")
    @classmethod
    def absolute(cls, value: str) -> str:
        if not Path(value).is_absolute():
            raise ValueError("请填写 bili 的绝对路径")
        return value


class Tools(Options):
    pages: PageReader = PageReader()
    bilibili: Bilibili | None = None
    repositories: dict[OpenID, Repository] = {}
    max_rounds: int = Field(4, ge=1, le=12)
    max_calls: int = Field(6, ge=1, le=24)
    output_chars: int = Field(4000, ge=256, le=16000)
    timeout_seconds: int = Field(10, ge=1, le=60)


class JoinRule(Options):
    group: OpenID
    keywords: list[
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    ] = Field(min_length=1, max_length=20)
    match: Literal["any", "all", "exact"] = "all"
    action: Literal["approve", "decline", "hold"]
    reason: str = Field("", max_length=100)
    delay_seconds: int = Field(60, ge=0, le=86400)


class Management(Options):
    enabled: bool = False
    groups: list[OpenID] = []
    profile_groups: list[OpenID] = []
    member_query_groups: list[OpenID] = []
    member_tool_groups: list[OpenID] = []
    profile_private: bool = False
    owner_alerts: list[OpenID] = []
    send_groups: list[OpenID] = []
    review_groups: list[OpenID] = []
    archive_groups: list[OpenID] = []
    member_history_groups: list[OpenID] = []
    archive_private: bool = False
    history_tool_groups: list[OpenID] = []
    history_tool_private: bool = False
    archive_limit: int = Field(5000, ge=10, le=100000)
    sync_seconds: int = Field(300, ge=0, le=86400)
    join_rules: list[JoinRule] = []
    send_users: list[OpenID] = []
    first_contact: bool = False
    system_greetings: bool = False
    auto_greetings: list[Annotated[str, StringConstraints(min_length=1, max_length=200)]] = Field(
        default_factory=list, max_length=20
    )
    preview_chars: int = Field(0, ge=0, le=60)
    requests: bool = False
    keep_days: int = Field(30, ge=1, le=365)

    @model_validator(mode="after")
    def check_scope(self) -> Self:
        if set(self.member_tool_groups) - set(self.member_query_groups):
            raise ValueError("模型成员查询群需要先启用对应群成员查询")
        if set(self.member_query_groups) - set(self.groups):
            raise ValueError("成员查询群必须包含在 management.groups 中")
        if set(self.profile_groups) - set(self.groups):
            raise ValueError("资料查询群必须包含在 management.groups 中")
        if set(self.archive_groups) - set(self.groups) or set(self.member_history_groups) - set(
            self.archive_groups
        ):
            raise ValueError("历史群需先纳管，群内搜索需先启用对应群归档")
        if set(self.history_tool_groups) - set(self.member_history_groups) or (
            self.history_tool_private and not self.archive_private
        ):
            raise ValueError("模型历史查询需先启用对应群或私聊的历史查询")
        if set(self.review_groups) - set(self.groups):
            raise ValueError("审核群必须包含在 management.groups 中")
        if any(rule.group not in self.review_groups for rule in self.join_rules):
            raise ValueError("审核规则必须对应明确启用的审核群")
        if 0 < self.sync_seconds < 60:
            raise ValueError("定时补查间隔为 0 或至少 60 秒")
        if set(self.send_groups) - set(self.groups):
            raise ValueError("主动消息目标群必须包含在 management.groups 中")
        return self


class Service(Options):
    shutdown_seconds: float = Field(60, ge=0, le=600)
    auto_cleanup: bool = False
    log_level: LogLevel = "INFO"
    dns_server: str | None = None
    self_edit: bool = False
    diagnostics: bool = False

    @field_validator("dns_server")
    @classmethod
    def validate_dns_server(cls, value: str | None):
        if value is None:
            return None
        try:
            address = ip_address(value)
        except ValueError:
            raise ValueError("DNS 服务器必须是 IP 地址") from None
        if address.is_unspecified or address.is_multicast or "%" in value:
            raise ValueError("DNS 服务器必须是单播 IP 地址")
        return str(address)

    @field_validator("log_level", mode="before")
    @classmethod
    def normalize_level(cls, value: object):
        return value.strip().upper() if isinstance(value, str) else value


def default_home() -> Path:
    """Keep each CLI working directory independent, including after a chdir."""
    return Path.cwd() / ".kasumi"


class Settings(Options):
    home: Path = Field(default_factory=default_home)
    state_dir: Path | None = None
    qq: QQ = QQ()
    openai: OpenAI = OpenAI()
    chat: Chat = Chat()
    access: Access = Access()
    quota: Quota = Quota()
    memory: Memory = Memory()
    companion: Companion = Companion()
    history: HistoryOptions = HistoryOptions()
    background: Background = Background()
    tools: Tools = Tools()
    management: Management = Management()
    service: Service = Service()
    image_folders: dict[OpenID, ImageFolder] = {}

    @model_validator(mode="after")
    def validate_owners(self) -> Self:
        if self.qq.stream_private and not self.openai.stream:
            raise ValueError("私聊流式发送需先开启 openai.stream")
        if (
            self.qq.voice != "off" or (self.tools.bilibili and self.tools.bilibili.audio_ids)
        ) and not self.openai.transcription_model:
            raise ValueError("语音转写需设置 openai.transcription_model")
        if set(self.management.owner_alerts) - set(self.access.owners):
            raise ValueError("管理通知目标必须包含在 access.owners 中")
        if self.companion.contact_owner and self.companion.contact_owner not in self.access.owners:
            raise ValueError("伙伴主动私聊只允许指定一位已配置的主人")
        return self

    @property
    def database(self) -> Path:
        return (self.state_dir or self.home / "state") / "kasumi.sqlite3"

    def missing(self, *, terminal: bool = False) -> list[str]:
        values = {"OPENAI_API_KEY": self.openai.api_key.get_secret_value()}
        if not terminal:
            values.update(QQ_BOT_ID=self.qq.app_id, QQ_BOT_SECRET=self.qq.secret.get_secret_value())
        return [name for name, value in values.items() if not value.strip()]


def prepare_home(home: Path) -> None:
    # mkdir(parents=True, mode=...) only applies the mode to the final directory.
    home.mkdir(parents=True, mode=0o700, exist_ok=True)
    if home == default_home() and not home.is_symlink():
        # A wheel may be run inside a repository without Kasumi's own .gitignore.
        try:
            with (home / ".gitignore").open("x", encoding="utf-8") as output:
                output.write("*\n")
        except FileExistsError:
            pass


def initialize(home: Path) -> None:
    prepare_home(home)
    for directory in [
        home / "memory",
        home / "memory" / "shared",
        home / "memory" / "owner",
        home / "stickers",
    ]:
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    for name in ("kasumi.toml", "SOUL.md", "SOUL_LIGHT.md"):
        try:
            with (home / name).open("x", encoding="utf-8") as output:
                output.write((TEMPLATES / name).read_text(encoding="utf-8"))
        except FileExistsError:
            continue


def _sources(path: Path | None, env: Mapping[str, str] | None):
    """Resolve configuration sources exactly once for both loading and release checks."""
    local = dotenv_values(".env", interpolate=False)
    values = {
        k: v.strip() for k, v in {**local, **(os.environ if env is None else env)}.items() if v
    }
    home = (
        Path(value).expanduser().absolute()
        if (value := values.get("KASUMI_HOME"))
        else default_home()
    )
    if path is None and values.get("KASUMI_CONFIG"):
        path = Path(values["KASUMI_CONFIG"])
    if path is None:
        path = next((p for p in (Path("kasumi.toml"), home / "kasumi.toml") if p.is_file()), None)
    return values, home, path


def config_files(path: Path | None) -> tuple[Path, ...]:
    """Include the selected files themselves, even if an env override masks a field."""
    values, _, path = _sources(path, None)
    files = [Path(".env")]
    if path is not None:
        files.append(path.expanduser())
    for key in ("KASUMI_QUOTA_FILE", "KASUMI_OBSERVER_FILE"):
        if value := values.get(key):
            files.append(Path(value).expanduser())
    return tuple(files)


def load(path: Path | None = None, *, env: Mapping[str, str] | None = None) -> Settings:
    """Read .env only from the working directory. Never search parent projects."""
    values, home, path = _sources(path, env)
    if values.get("QQ_USE_WEBSOCKET", "true").lower() not in {"true", "yes", "1", "on"}:
        raise ConfigError("本程序使用 QQ WebSocket，请移除 QQ_USE_WEBSOCKET 或设置为 true")
    try:
        raw = tomllib.loads(path.expanduser().read_text(encoding="utf-8")) if path else {}
    except (OSError, ValueError) as exc:
        raise ConfigError(f"无法读取配置文件 {path}（{type(exc).__name__}）") from None
    # A pre-quota release must still be able to parse kasumi.toml on rollback.
    if value := values.get("KASUMI_QUOTA_FILE"):
        try:
            override = tomllib.loads(Path(value).expanduser().read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ConfigError(f"无法读取 KASUMI_QUOTA_FILE（{type(exc).__name__}）") from None
        if (
            set(override) != {"quota"}
            or not isinstance(override["quota"], dict)
            or not override["quota"]
        ):
            raise ConfigError("KASUMI_QUOTA_FILE 必须且只能包含非空的 [quota] 配置")
        raw["quota"] = override["quota"]
    # Older releases ignore the environment variable and can still roll back.
    if value := values.get("KASUMI_OBSERVER_FILE"):
        try:
            override = tomllib.loads(Path(value).expanduser().read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ConfigError(f"无法读取 KASUMI_OBSERVER_FILE（{type(exc).__name__}）") from None
        if (
            set(override) != {"memory"}
            or not isinstance(override["memory"], dict)
            or set(override["memory"]) != {"observer"}
            or not isinstance(override["memory"]["observer"], dict)
            or not isinstance(raw.setdefault("memory", {}), dict)
        ):
            raise ConfigError("KASUMI_OBSERVER_FILE 只能包含 [memory.observer] 配置")
        raw["memory"].update(override["memory"])
    raw["home"] = home
    if state := values.get("KASUMI_STATE_DIR"):
        raw["state_dir"] = Path(state).expanduser().absolute()
    for section, fields in {
        "access": {"owner_name": "KASUMI_OWNER_NAME"},
        "chat": {},
        "history": {},
        "companion": {},
        "service": {"log_level": "KASUMI_LOG_LEVEL", "dns_server": "KASUMI_DNS_SERVER"},
        "qq": {"app_id": "QQ_BOT_ID", "secret": "QQ_BOT_SECRET"},
        "openai": {
            "api_key": "OPENAI_API_KEY",
            "base_url": "OPENAI_BASE_URL",
            "model": "OPENAI_MODEL",
            "protocol": "OPENAI_PROTOCOL",
            "prompt_cache_prefix_ttl": "KASUMI_PROMPT_CACHE_PREFIX_TTL",
            "image_model": "OPENAI_IMAGE_MODEL",
            "router_model": "OPENAI_ROUTER_MODEL",
            "router_api_key": "OPENAI_ROUTER_API_KEY",
            "router_base_url": "OPENAI_ROUTER_BASE_URL",
            "router_protocol": "OPENAI_ROUTER_PROTOCOL",
            "transcription_model": "OPENAI_TRANSCRIPTION_MODEL",
        },
    }.items():
        options = raw.setdefault(section, {})
        if not isinstance(options, dict):
            raise ConfigError(f"配置项 {section} 应为 TOML 表")
        for key, var in fields.items():
            if values.get(var):
                options[key] = values[var]
    for section, field, name in (
        ("qq", "gif_as_image", "KASUMI_GIF_AS_IMAGE"),
        ("service", "auto_cleanup", "KASUMI_AUTO_CLEANUP"),
        ("service", "self_edit", "KASUMI_SELF_EDIT"),
        ("service", "diagnostics", "KASUMI_DIAGNOSTICS"),
        ("history", "model_search_private", "KASUMI_HISTORY_SEARCH_PRIVATE"),
        ("history", "semantic_search", "KASUMI_SEMANTIC_SEARCH"),
        ("companion", "owner_private", "KASUMI_COMPANION_OWNER_PRIVATE"),
        ("companion", "public_search", "KASUMI_COMPANION_PUBLIC_SEARCH"),
        ("openai", "prompt_cache", "KASUMI_PROMPT_CACHE"),
    ):
        if switch := values.get(name):
            if switch.lower() not in {"true", "false", "1", "0"}:
                raise ConfigError(f"{name} 只接受 true、false、1 或 0")
            raw[section][field] = switch.lower() in {"true", "1"}
    for field, name in (
        ("image_groups", "OPENAI_IMAGE_GROUPS"),
        ("image_owner_groups", "OPENAI_IMAGE_OWNER_GROUPS"),
    ):
        if groups := values.get(name):
            raw["openai"][field] = [group.strip() for group in groups.split(",")]
    if groups := values.get("KASUMI_HISTORY_SEARCH_GROUPS"):
        raw["history"]["model_search_groups"] = [group.strip() for group in groups.split(",")]
    if groups := values.get("KASUMI_CROSS_GROUP_PROFILES"):
        raw["history"]["cross_group_profiles"] = [group.strip() for group in groups.split(",")]
    if groups := values.get("KASUMI_IMPORT_REVIEW_GROUPS"):
        raw["history"]["import_review_groups"] = [group.strip() for group in groups.split(",")]
    if users := values.get("KASUMI_UNLIMITED_USERS"):
        raw["access"]["unlimited_users"] = [user.strip() for user in users.split(",")]
    if groups := values.get("KASUMI_GROUP_FILE_GROUPS"):
        raw["qq"]["group_file_groups"] = [group.strip() for group in groups.split(",")]
    if groups := values.get("KASUMI_PROACTIVE_GROUPS"):
        raw["chat"]["proactive_groups"] = [group.strip() for group in groups.split(",")]
    if groups := values.get("KASUMI_COMPANION_GROUPS"):
        raw["companion"]["groups"] = [group.strip() for group in groups.split(",")]
    if owner := values.get("KASUMI_COMPANION_CONTACT_OWNER"):
        raw["companion"]["contact_owner"] = owner
    if days := values.get("KASUMI_COMPANION_BACKFILL_DAYS"):
        try:
            raw["companion"]["backfill_days"] = int(days)
        except ValueError:
            raise ConfigError("KASUMI_COMPANION_BACKFILL_DAYS 应为 0 至 30 的整数。") from None
    for field, name in (
        ("replay_through", "KASUMI_COMPANION_REPLAY_THROUGH"),
        ("idea_replay_through", "KASUMI_COMPANION_IDEA_REPLAY_THROUGH"),
        ("association_replay_through", "KASUMI_COMPANION_ASSOCIATION_REPLAY_THROUGH"),
    ):
        if through := values.get(name):
            try:
                raw["companion"][field] = int(through)
            except ValueError:
                raise ConfigError(f"{name} 应为上一轮的记账编号。") from None
    if amount := values.get("KASUMI_STICKER_BUDGET_USD"):
        try:
            raw["chat"]["sticker_budget_usd"] = float(amount)
        except ValueError:
            raise ConfigError("KASUMI_STICKER_BUDGET_USD 应为每月美元金额。") from None
    if amount := values.get("KASUMI_COMPANION_ACTION_BUDGET_USD"):
        try:
            raw["companion"]["action_budget_usd"] = float(amount)
        except ValueError:
            raise ConfigError("KASUMI_COMPANION_ACTION_BUDGET_USD 应为每月美元金额。") from None
    try:
        return Settings.model_validate(raw)
    except ValidationError as exc:
        issues = [
            f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors(include_input=False)
        ]
        raise ConfigError("配置有误\n" + "\n".join(issues)) from None
