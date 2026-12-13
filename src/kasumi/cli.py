import argparse
import asyncio
import logging
import signal
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from kasumi.config import ConfigError, Settings, initialize, load
from kasumi.core import stickers
from kasumi.core.engine import Engine
from kasumi.core.sessions import Store


async def run(settings: Settings, *, terminal: bool, prompt: str | None) -> int:
    from kasumi.channels.gateway import Gateway
    from kasumi.channels.qq import QQClient
    from kasumi.channels.terminal import Terminal
    from kasumi.runtime.openai import Runtime

    opts = settings.chat
    with closing(Store(settings.database, opts.history_turns, opts.history_chars)) as store:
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
                    engine = Engine(settings, store, model, api)
                    loop = asyncio.get_running_loop()
                    task = asyncio.current_task()
                    if task and sys.platform != "win32":
                        loop.add_signal_handler(signal.SIGTERM, task.cancel)
                    try:
                        engine.start(settings.qq.app_id)
                        await Gateway(api, engine.submit).run()
                    finally:
                        await engine.close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="kasumi", description="Kasumi · QQ 官方机器人和 OpenAI")
    parser.add_argument("--config", type=Path, help="指定本地 TOML 配置文件")
    parser.add_argument("--check", action="store_true", help="离线检查配置和凭证是否齐全")
    actions = parser.add_subparsers(dest="action")
    stickers.commands(actions)
    actions.add_parser("init", help="初始化私有目录，保留已有文件")
    actions.add_parser("run", help="连接 QQ WebSocket（默认）")
    chat = actions.add_parser("chat", help="仅在终端对话，不连接 QQ")
    chat.add_argument("prompt", nargs="?", help="单次提问，留空进入交互模式")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for name in ("httpx", "httpcore", "openai", "websockets"):
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        settings = load(args.config)
        if args.action == "stickers":
            stickers.manage(settings.home / "stickers", args)
            return 0
        if args.action == "init":
            initialize(settings.home)
            print(f"已初始化 {settings.home}，保留已有配置和人格文件。")
            return 0
        terminal = args.action == "chat"
        if missing := settings.missing(terminal=terminal):
            raise ConfigError("缺少环境变量 " + "、".join(missing) + "。请参考 .env.example。")
        if args.check:
            channel = "终端" if terminal else "QQ WebSocket"
            print(
                f"配置检查通过 · {channel} · {settings.openai.protocol} · {settings.openai.model}"
            )
            print("仅离线校验，未连接 QQ 或 OpenAI。")
            return 0
        return asyncio.run(run(settings, terminal=terminal, prompt=getattr(args, "prompt", None)))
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
