import argparse
import asyncio
import logging
import os
import signal
import sqlite3
import subprocess
import sys
import time
import uuid
from contextlib import closing, nullcontext
from functools import partial
from pathlib import Path
from typing import get_args

from kasumi import notice
from kasumi.config import ConfigError, LogLevel, Settings, initialize, load, prepare_home
from kasumi.core import stickers
from kasumi.core.background import deadline
from kasumi.core.conversation import Peer
from kasumi.core.engine import Engine
from kasumi.core.sessions import Store, install_quota
from kasumi.service import LAUNCH_ENV, Health, Restart, active_id, backup, image_worker_env, serve

RESTART = 75


def display_path(path: Path) -> str:
    cwd = Path.cwd()
    return f"./{path.relative_to(cwd)}" if path.is_relative_to(cwd) else str(path)


def qq_features(settings: Settings) -> str:
    from kasumi import companion
    from kasumi.core.chime import CHECK_INTERVAL, DAILY_CHECKS, MODEL, active_groups
    from kasumi.management.chronicle import targets
    from kasumi.management.linked_memory import groups as sharing
    from kasumi.management.observer import features

    def flag(enabled: bool) -> str:
        return "开" if enabled else "关"

    history = settings.history
    groups = settings.chat.group_context.keys()
    ambient = groups & set(settings.qq.full_groups)
    chime = f"低频接话 {len(active_groups(settings))} 个群"
    if settings.chat.proactive_groups:
        chime += (
            f"（{MODEL}，每群每天最多判断 {DAILY_CHECKS} 次，间隔至少 {CHECK_INTERVAL // 60} 分钟）"
        )
    search_groups = set(history.model_search_groups)
    search_private = history.model_search_private
    if settings.management.enabled:
        search_groups.update(settings.management.history_tool_groups)
        search_private |= settings.management.history_tool_private
    opts = settings.openai
    scope = {"off": "关", "owner": "主人私聊", "all": "开"}
    images = (
        f"看图 每轮 {settings.qq.max_images} 张 · 单张上限 {settings.qq.max_image_bytes:,} 字节"
        if settings.qq.images
        else "看图 关"
    )
    owner_groups = set(opts.image_owner_groups)
    drawing = (
        f"按需画图 {opts.image_model} · 主人私聊 · 仅主人群 {len(owner_groups)} 个"
        f" · 全员群授权 {len(set(opts.image_groups) - owner_groups)} 个"
        f" · 质量 {opts.image_quality} · 并发 {opts.image_concurrency} · 超时 {opts.image_timeout_seconds:g}s"
        if opts.image_model
        else "按需画图 关"
    )
    return (
        f"QQ Markdown {flag(settings.qq.markdown)} · 全量长期归档 {flag(history.record_all)}"
        f" · 个人画像 {flag(history.profiles)}"
        f" · 跨聊天共享画像 {flag(history.profiles and history.share_profiles)}"
        f" · 同人跨群回顾 {len(sharing(settings))} 个群"
        f" · 模型读取画像 {flag(history.profiles and settings.memory.enabled)}"
        f" · 模型历史检索 私聊{flag(search_private)} · 群授权 {len(search_groups)} 个"
        f" · 本地近义检索 {flag(history.semantic_search and bool(targets(settings)))}"
        f" · {features(settings)}"
        f" · {companion.features(settings)}"
        f" · 群上下文 {len(groups)} 个 · 纳入普通发言 {len(ambient)} 个"
        f" · {chime}"
        f" · 表情收藏 标注预算每月 ${settings.chat.sticker_budget_usd:g} · 标注主模型 {settings.openai.model}"
        f" · 群文件阅读 直接 @ 授权 {len(set(settings.qq.group_file_groups))} 个群"
        f"（本地提取，单份 {settings.qq.max_group_file_bytes:,} 字节，每轮 {settings.qq.group_file_chars:,} 字）"
        f" · 主人授权改码 {flag(settings.service.self_edit and bool(settings.access.owners))}"
        f" · 升级后自动清理 {flag(settings.service.auto_cleanup)}"
        f" · 只读排查 {flag(settings.service.diagnostics and bool(settings.access.owners))}"
        f" · {images}"
        f" · GIF {scope[settings.qq.motion_scope('gif')]} · MP4 {scope[settings.qq.motion]}"
        f" · {drawing}"
    )


def model_limits(settings: Settings) -> str:
    from kasumi.core.budget import Period
    from kasumi.core.quota import inspect_plan
    from kasumi.runtime.cache import supported, uses_routing_key

    opts = settings.openai
    quota = settings.quota
    budget = (
        f"跨群和私聊共享 · 5 小时 ${quota.five_hour_usd:g} · 7 天 ${quota.weekly_usd:g} · 主人不限"
        if quota.enabled
        else "关"
    )
    if (plan := inspect_plan(settings)) and plan.active is not None:
        budget = "跨群和私聊共享 · 主人不限 · " + plan.describe()
    elif quota.enabled and quota.shared:
        budget += " · " + Period.at(quota.shared, int(time.time())).summary()
    if unlimited := set(settings.access.unlimited_users).difference(settings.access.owners):
        budget += f" · 免额度成员 {len(unlimited)} 人"
    cache = "常规输入，历史对齐" if opts.prompt_cache else "关"
    if supported(opts, opts.model):
        cache = f"开（固定前缀 {opts.prompt_cache_prefix_ttl}）"
    elif uses_routing_key(opts, opts.model):
        cache += "，固定路由键"
    concise = "关"
    if settings.chat.concise_replies:
        concise = (
            "开（verbosity=low）" if opts.supports_low_verbosity(opts.model) else "开（提示词）"
        )
    stream = "关"
    if opts.stream:
        idle = opts.stream_idle_by_model.get(opts.model, opts.stream_idle_seconds)
        stream = f"开 · 默认模型空闲超时 {min(idle, opts.timeout_seconds):g}s"
    return (
        f"模型请求 · 整轮超时 {opts.timeout_seconds:g}s · 看图超时 {opts.vision_timeout:g}s · 流式 {stream}"
        f" · 建连上限 {opts.connect_timeout_seconds:g}s · 建连重试 {opts.setup_retries} 次"
        f" · 临时重试 {opts.retry_transient} 次 · 进度提醒间隔 {settings.chat.progress_seconds}s"
        f" · 默认模型缓存优化 {cache} · 聊天短答 {concise}"
        f" · 本地工具最多 {settings.tools.max_rounds} 轮、{settings.tools.max_calls} 次"
        f" · 个人额度 {budget}"
    )


def check_restart(settings: Settings, config: Path | None, peer: Peer) -> bool:
    """Read the current configuration again in case access or the target changed."""
    try:
        current = load(config)
        if (
            peer.bot != current.qq.app_id
            or peer.user not in current.access.owners
            or not peer.allowed(current.access)
            or current.home.resolve() != settings.home.resolve()
            or current.database.resolve() != settings.database.resolve()
        ):
            return False
        if launch := os.environ.get(LAUNCH_ENV):
            root = settings.home / "background"
            if (
                active_id(root / "worker.lock") != launch
                or active_id(root / "release.lock") is not None
            ):
                return False
        command = [sys.executable, "-m", "kasumi", "--check"]
        if config:
            command.extend(("--config", str(config)))
        return (
            subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            ).returncode
            == 0
        )
    except (ConfigError, OSError, subprocess.SubprocessError):
        return False


async def run(
    settings: Settings,
    *,
    terminal: bool,
    prompt: str | None,
    config: Path | None = None,
    restart_key: str = "",
) -> int:
    from kasumi.channels.gateway import Gateway
    from kasumi.channels.qq import QQClient
    from kasumi.channels.terminal import Terminal
    from kasumi.management import Console
    from kasumi.runtime.openai import Runtime
    from kasumi.runtime.resolver import worker_dns

    opts = settings.chat
    # Do not let an accidental second gateway initialise or migrate the live store.
    health = None if terminal else Health(settings)
    with (
        health.exclusive() if health else nullcontext(),
        worker_dns(settings.service.dns_server),
        closing(Store(settings.database, opts.history_turns, opts.history_chars)) as store,
    ):
        async with Runtime(settings.openai) as model:
            if terminal:
                channel = Terminal()
                opts.debounce_ms = 0
                engine = Engine(settings, store, model, channel)
                try:
                    engine.start("terminal")
                    await channel.run(engine, prompt)
                    if prompt is not None:
                        await engine.workers.wait()
                    return int(prompt is not None and engine.failed_turns > 0)
                finally:
                    await engine.close()
            else:
                async with QQClient(settings.qq) as api:
                    logging.getLogger(__name__).info(qq_features(settings))
                    logging.getLogger(__name__).info(model_limits(settings))
                    console = Console(settings, store, api)
                    engine = Engine(settings, store, model, api, console)
                    if settings.service.diagnostics and settings.access.owners:
                        from kasumi.management.diagnose import Inspector

                        engine.inspector = Inspector(
                            settings, config, model, health.stats, managed=bool(health.launch)
                        )
                    if settings.service.self_edit and settings.access.owners:
                        from kasumi.editing.review import Review

                        engine.edits = Review(settings, store.db, config)
                    loop = asyncio.get_running_loop()
                    task = asyncio.current_task()
                    if task:
                        handoff = None
                        if health.launch:
                            from kasumi.upgrade import spawn

                            handoff = partial(spawn, config, health.instance)
                        engine.restart = Restart(
                            partial(check_restart, settings, config), task.cancel, handoff
                        )
                    if task and sys.platform != "win32":
                        loop.add_signal_handler(signal.SIGTERM, task.cancel)
                    try:
                        await serve(
                            engine,
                            Gateway(
                                api,
                                engine.submit,
                                on_event=console.event,
                                members=console.members,
                                record_all=settings.history.record_all,
                            ),
                            health=health,
                        )
                    except asyncio.CancelledError:
                        if not (task and task.cancelling() == 1 and engine.restart.requested):
                            raise
                        if restart_key and engine.restart.ticket:
                            try:
                                notice.publish(
                                    settings, restart_key, engine.restart.ticket, "ready"
                                )
                            except OSError:
                                logging.getLogger(__name__).warning("无法保存重启回执")
                        return RESTART
                    finally:
                        if task and sys.platform != "win32":
                            loop.remove_signal_handler(signal.SIGTERM)
    return 0


def enqueue_wake(settings: Settings, user: str, after: str, prompt: str) -> str:
    try:
        peer = Peer(settings.qq.app_id, user) if user else Peer("terminal", "local")
        due = deadline(after) if after else 0
        if not (
            settings.background.enabled
            and peer.owner(settings.access)
            and peer.allowed(settings.access)
        ):
            raise ConfigError("未开启后台任务或该用户未获授权。")
        if len(prompt) > settings.chat.input_chars:
            raise ConfigError("任务文字过长。")
        prepare_home(settings.home)
        with closing(
            Store(settings.database, settings.chat.history_turns, settings.chat.history_chars)
        ) as store:
            model = store.model(peer.key)
            if model not in settings.openai.available_models:
                model = settings.openai.model
            return store.background.submit(
                peer,
                store.active(peer.key),
                "",
                model,
                prompt.split("||"),
                max_pending=settings.background.max_pending,
                due=due,
            )
    except ValueError as exc:
        raise ConfigError(str(exc)) from None


def quota_command(settings: Settings, args: argparse.Namespace) -> str:
    from kasumi.core import budget
    from kasumi.core.quota import Quotas, inspect_plan

    if not settings.qq.app_id:
        raise ConfigError("查看或设置普通用户预算需要 QQ_BOT_ID。")
    if not settings.quota.enabled:
        raise ConfigError("当前未启用额度限制。")
    if args.operation != "set":
        if plan := inspect_plan(settings):
            return plan.describe()
        return model_limits(settings)
    try:
        now = int(time.time())
        proposal = budget.parse_plan(args.deadline, args.remaining, now)
        if args.check:
            plan = inspect_plan(settings, proposal=proposal, now=now)
            assert plan is not None
            return "额度预览，未写入。\n" + plan.describe()
        prepare_home(settings.home)
        path = settings.database
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not path.exists():
            path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=3)) as db:
            install_quota(db)
            return Quotas(settings, db).set_plan(args.deadline, args.remaining)
    except ValueError as exc:
        raise ConfigError(str(exc)) from None


def main() -> int:
    parser = argparse.ArgumentParser(prog="kasumi", description="Kasumi · QQ 官方机器人和 OpenAI")
    parser.add_argument("--config", type=Path, help="指定本地 TOML 配置文件")
    parser.add_argument("--check", action="store_true", help="离线检查配置和凭证是否齐全")
    actions = parser.add_subparsers(dest="action")
    stickers.commands(actions)
    quota = actions.add_parser("quota", help="查看本机额度，按到期日及剩余美元自动分配")
    changes = quota.add_subparsers(dest="operation")
    changes.add_parser("status", help="查看有效额度及共享余量")
    assign = changes.add_parser("set", help="填写普通用户到期日和当前剩余美元，立即更新")
    assign.add_argument("deadline", metavar="YYYY-MM-DD", help="到期日，北京时间零点")
    assign.add_argument(
        "remaining", metavar="USD", help="普通用户可用美元，不含主人、免额度成员和后台整理"
    )
    save = actions.add_parser("backup", help="在线备份本机 SQLite 数据库，不覆盖旧备份")
    save.add_argument("destination", type=Path)
    preview = actions.add_parser("cleanup", help="只读预览后台版本、自动备份和日志保留计划")
    preview.add_argument("--dry-run", action="store_true", help="仅预览（默认行为）")
    health = actions.add_parser("health", help="读取本机 QQ 连接健康状态")
    probe = health.add_mutually_exclusive_group()
    probe.add_argument("--idle", action="store_true", help="任务仍在运行时返回 3")
    probe.add_argument(
        "--stopped", action="store_true", help="确认本机 QQ 服务已退出，运行中返回 3"
    )
    wake = actions.add_parser("wake", help="向本地队列写入任务，默认绑定终端会话")
    wake.add_argument("--user", default="", help="目标主人私聊的用户 OpenID")
    wake.add_argument("--after", default="", help="延时，例如 15m 或 2h")
    wake.add_argument("prompt")
    actions.add_parser("init", help="初始化私有目录，保留已有文件")
    serve_qq = actions.add_parser("run", help="连接 QQ WebSocket（默认）")
    background = {
        "up": "原子启动或更新，在当前终端显示运行面板，按 Ctrl+C 收尾并停止",
        "down": "收尾并停止由 up 启动的服务",
        "status": "查看当前版本、日志位置和 QQ 健康状态",
        "rollback": "切回上一版本并检查 QQ 连接，使用 --check 只离线核对两个版本的配置",
    }
    log_options = [parser, serve_qq]
    for name, description in background.items():
        action = actions.add_parser(name, help=description, description=description)
        if name == "status":
            action.set_defaults(timeout=120)
        else:
            action.add_argument(
                "--timeout", type=int, default=120, help="单阶段等待秒数（默认 120）"
            )
        if name in ("up", "rollback"):
            log_options.append(action)
        if name == "rollback":
            action.add_argument(
                "--check",
                action="store_true",
                default=argparse.SUPPRESS,
                help="只离线验证当前版本和上一版本能否加载配置",
            )
        if name == "up":
            action.add_argument(
                "--detach", "-d", action="store_true", help="在后台运行，关闭终端后继续在线"
            )
    chat = actions.add_parser("chat", help="仅在终端对话，不连接 QQ")
    chat.add_argument("prompt", nargs="?", help="单次提问，留空进入交互模式")
    for command in (*log_options, chat):
        command.add_argument(
            "--log-level",
            type=str.upper,
            choices=get_args(LogLevel),
            default=argparse.SUPPRESS,
            help="临时覆盖 Kasumi 日志等级（默认 INFO）",
        )
    args = parser.parse_args()
    if args.action in background and not 5 <= args.timeout <= 1800:
        parser.error("超时应在 5 至 1800 秒之间。")

    try:
        settings = load(args.config)
        level = getattr(args, "log_level", settings.service.log_level)
        # DEBUG is local to Kasumi. Wire logs can contain prompts, tokens and OpenIDs.
        external = max(logging.WARNING, logging.getLevelName(level))
        logging.basicConfig(level=external, format="%(asctime)s %(levelname)s %(name)s %(message)s")
        logging.getLogger("kasumi").setLevel(level)
        for name in ("httpx", "httpcore", "openai", "websockets"):
            logging.getLogger(name).setLevel(external)
        if args.action == "quota":
            print(quota_command(settings, args))
            return 0
        if args.action == "cleanup":
            if os.name != "posix":
                raise ConfigError("后台版本管理需要 macOS 或 Linux。")
            from kasumi.release import Failure
            from kasumi.retention import inventory

            print("成功升级后自动清理", "开" if settings.service.auto_cleanup else "关")
            try:
                print(inventory(settings).describe())
            except Failure as error:
                raise ConfigError(str(error)) from None
            return 0
        if args.action == "backup":
            try:
                backup(settings, args.destination)
            except FileExistsError:
                raise ConfigError("备份目标已经存在，请指定新文件。") from None
            except FileNotFoundError:
                raise ConfigError("当前配置没有可备份的本地数据库。") from None
            print(f"备份已完成并通过 SQLite 完整性检查 · {args.destination}")
            return 0
        if args.action == "health":
            health = Health(settings)
            if args.stopped:
                if not settings.qq.app_id:
                    raise ConfigError("检查服务是否已退出需要 QQ_BOT_ID。")
                if health.active_instance() is not None:
                    print("QQ 服务运行中或正在收尾。")
                    return 3
                print("本地 QQ 服务锁已释放。")
                return 0
            status, info = health.check(args.idle)
            print(info)
            return status
        if args.action == "wake":
            gid = enqueue_wake(settings, args.user, args.after, args.prompt)
            print(f"已登记任务组 {gid}，由对应的 Kasumi 进程领取。")
            return 0
        if args.action == "stickers":
            if args.operation not in {"list", "check"}:
                prepare_home(settings.home)
            stickers.manage(settings.home / "stickers", args)
            return 0
        if args.action == "init":
            initialize(settings.home)
            print(f"已初始化 {settings.home}，保留已有配置和人格文件。")
            return 0
        terminal = args.action == "chat"
        if args.check or args.action not in {"status", "down"}:
            if missing := settings.missing(terminal=terminal):
                raise ConfigError("缺少环境变量 " + "、".join(missing) + "。请参考 .env.example。")
        if args.check:
            if args.action == "rollback":
                if os.name != "posix":
                    raise ConfigError("后台版本管理需要 macOS 或 Linux。")
                from kasumi.daemon import execute

                if code := execute(settings, args):
                    return code
            channel = "终端" if terminal else "QQ WebSocket"
            opts = settings.openai
            effort = opts.reasoning_effort_by_model.get(opts.model, "默认")
            print(
                f"配置检查通过 · {channel} · {opts.protocol} · {opts.model}"
                f" · 输出上限 {opts.max_output_tokens} token · 推理强度 {effort}"
                f" · 日志等级 {level}"
            )
            print(
                f"数据目录 {display_path(settings.home)} · 数据库 {display_path(settings.database)}"
            )
            if opts.web_search:
                local = "开" if opts.web_search_terminal else "关"
                print(
                    f"按需联网 · 主人私聊 · 群授权 {len(set(opts.web_search_groups))} 个 · 终端 {local}"
                )
            if settings.service.dns_server:
                print(f"Kasumi DNS · {settings.service.dns_server} · 不回退系统解析")
            print(model_limits(settings))
            if not terminal:
                print(qq_features(settings))
            print("仅离线校验，未连接 QQ 或 OpenAI。")
            return 0
        if args.action in (None, "run") and (extra := image_worker_env(settings)):
            # Direct run or first upgrade from an older daemon. macOS reads this
            # at process start. Re-enter once, before opening the DB or QQ.
            os.execve(
                sys.executable,
                [sys.executable, "-m", "kasumi", *sys.argv[1:]],
                {**os.environ, **extra},
            )
        if args.action != "status":
            prepare_home(settings.home)
        if args.action in background:
            if os.name != "posix":
                raise ConfigError("后台版本管理需要 macOS 或 Linux。")
            from kasumi.daemon import execute

            return execute(settings, args)
        restart_key = uuid.uuid4().hex
        result = asyncio.run(
            run(
                settings,
                terminal=terminal,
                prompt=getattr(args, "prompt", None),
                config=args.config,
                restart_key=restart_key,
            )
        )
        if result == RESTART:
            # All HTTP clients, the database and the old gateway lock are closed.
            # Only replay the local process arguments. No QQ text is executable.
            os.environ[notice.RESUME_ENV] = restart_key
            try:
                os.execv(sys.executable, [sys.executable, "-m", "kasumi", *sys.argv[1:]])
            finally:
                os.environ.pop(notice.RESUME_ENV, None)
                notice.path_for(settings, restart_key).unlink(missing_ok=True)
        return result
    except ConfigError as exc:
        print(f"Kasumi: {exc}", file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error) as exc:
        print(
            f"Kasumi 启动失败（{type(exc).__name__}），请检查配置和本地目录权限。", file=sys.stderr
        )
        return 1
    except (asyncio.CancelledError, KeyboardInterrupt):
        return 0
