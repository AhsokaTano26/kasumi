"""Construct a fresh, permission-filtered tool registry for each model turn."""

import asyncio
import json
import logging
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from kasumi.config import Scope, Settings, Tools
from kasumi.core.conversation import Peer
from kasumi.core.drawing import Drawing, drawing_definition
from kasumi.tools import bilibili, repository, web

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Function:
    description: str
    schema: dict
    stage: str
    handler: Callable[[dict], Awaitable[str | Drawing]]
    # Availability or arguments depend on this message rather than chat access alone.
    turn_only: bool = False


def lookup_parameters() -> dict:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["query"],
        "properties": {"query": {"type": "string"}},
    }


def lookup(description: str, stage: str, reader: Callable[[str], Awaitable[str]]) -> Function:
    """The adapter binds the chat. A model may only supply a short query."""

    async def handle(args: dict) -> str:
        if set(args) != {"query"} or not isinstance(args["query"], str) or len(args["query"]) > 200:
            raise ValueError
        return await reader(args["query"].strip())

    return Function(
        description,
        lookup_parameters(),
        stage,
        handle,
    )


class Toolbox:
    def __init__(self, config: Tools):
        self.config = config
        self.functions: dict[str, Function] = {}

    @classmethod
    def build(
        cls,
        cfg: Settings,
        peer: Peer,
        question: str,
        *,
        transcribe: Callable[[bytes, str], Awaitable[str]] | None = None,
        lookups: dict[str, Function] | None = None,
        group_name: Callable[[Peer], str] | None = None,
        allow_drawing: bool = False,
    ) -> "Toolbox | None":
        if not peer.allowed(cfg.access):
            return None
        box = cls(cfg.tools)
        if lookups:
            box.functions.update(lookups)
        if allow_drawing and peer.can_draw(cfg):

            async def draw(args: dict) -> Drawing:
                if not peer.can_draw(cfg):
                    raise ValueError
                return Drawing.model_validate(args)

            spec = drawing_definition()
            box.functions["draw_image"] = Function(
                spec["description"],
                spec["parameters"],
                "准备绘图",
                draw,
            )

        def allowed(scope: Scope) -> bool:
            return peer.permitted(scope, cfg.access)

        def permitted(key, repo):
            if cfg.tools.repositories.get(key) is not repo or not peer.allowed(cfg.access):
                return False
            if allowed(repo) or (repo.allow_all_guests and not peer.owner(cfg.access)):
                return True
            if peer.group and repo.group_name_keywords and group_name:
                name = group_name(peer).casefold()
                return bool(name) and all(k.casefold() in name for k in repo.group_name_keywords)
            return False

        repos = {key: repo for key, repo in cfg.tools.repositories.items() if permitted(key, repo)}
        if repos:
            schema = repository.Query.model_json_schema()
            schema["properties"]["repo"]["enum"] = list(repos)
            schema["required"] = list(schema["properties"])
            for option in schema["properties"].values():
                option.pop("default", None)
            labels = "、".join(
                " ".join(filter(None, [alias, repo.name, repo.description]))
                for alias, repo in repos.items()
            )

            async def query(args):
                parsed = repository.Query.model_validate(args)
                if parsed.repo not in repos or not permitted(parsed.repo, repos[parsed.repo]):
                    raise ValueError
                cancelled = threading.Event()
                try:
                    result = await asyncio.to_thread(
                        repository.run,
                        repos[parsed.repo],
                        parsed,
                        cfg.tools.output_chars,
                        cancelled=cancelled,
                    )
                finally:
                    cancelled.set()
                if not permitted(parsed.repo, repos[parsed.repo]):
                    raise ValueError
                return result

            box.functions["repository"] = Function(
                "只读查询 Git 的 HEAD。tree 列文件，find 按文件名，read 读行，search 查文本，regex 有限正则，"
                "log 查提交，status 查版本与变更。path 为相对路径，query 为搜索词，未用填空字符串。"
                "start 从 1 起，limit 条数和 depth 目录深度填 0 使用默认。仅限这些仓库 "
                + labels[:800],
                schema,
                "查询代码仓库",
                query,
            )
        pages = cfg.tools.pages
        if allowed(pages) and (urls := web.extract(question, pages.hosts)):
            web_schema = web.Query.model_json_schema()
            web_schema["properties"]["url"]["enum"] = urls

            async def read_page(args):
                url = web.Query.model_validate(args).url
                if url not in urls:
                    raise ValueError
                return await web.read(url)

            box.functions["read_page"] = Function(
                "读取当前提问中明确提供的公开 HTTPS 网页，返回标题、页面类型和可见正文。",
                web_schema,
                "读取指定网页",
                read_page,
                turn_only=True,
            )
        bili = cfg.tools.bilibili
        if bili and allowed(bili):

            async def read_bili(args):
                return await bilibili.run(
                    bili.executable, bilibili.Query.model_validate(args), question
                )

            box.functions["bilibili"] = Function(
                "查询哔哩哔哩公开内容。视频操作的 target 填原问题中的 BV 或 av 号，"
                "用户操作填数字 UID，search 填原问题中的搜索词，hot 和 rank 填空字符串。",
                bilibili.Query.model_json_schema(),
                "查询哔哩哔哩",
                read_bili,
            )
            if (
                bili.owner
                and peer.owner(cfg.access)
                and cfg.openai.transcription_model
                and transcribe
                and (targets := bilibili.audio_targets(bili.audio_ids, question))
            ):
                used = False
                schema = bilibili.Audio.model_json_schema()
                schema["properties"]["target"]["enum"] = targets

                async def audio(args):
                    nonlocal used
                    target = bilibili.Audio.model_validate(args).target
                    if target not in targets or used:
                        raise ValueError
                    used = True
                    blob, extension = await bilibili.audio(bili.executable, target)
                    return await transcribe(blob, extension)

                box.functions["bilibili_audio"] = Function(
                    "仅当用户明确要求转写指定视频时使用，每轮最多一次。返回音频转写文本。",
                    schema,
                    "转写视频音频",
                    audio,
                    turn_only=True,
                )
        return box if box.functions else None

    def definitions(self) -> list[dict]:
        return [
            {
                "type": "function",
                "name": name,
                "description": f.description,
                "strict": True,
                "parameters": f.schema,
            }
            for name, f in self.functions.items()
        ]

    async def invoke(self, name: str, raw: str) -> str | Drawing:
        if not isinstance(raw, str) or len(raw) > 8192 or name not in self.functions:
            return "请求的工具不可用。"
        try:
            args = json.loads(raw)
            if not isinstance(args, dict):
                raise ValueError
            async with asyncio.timeout(self.config.timeout_seconds):
                body = await self.functions[name].handler(args)
        except (ValueError, KeyError, TypeError, RecursionError):
            return "参数无效、目标未授权或没有可读取的资料。"
        except Exception as exc:
            log.warning("工具调用失败 %s", type(exc).__name__)
            return "工具暂时不可用，请勿虚构查询结果。"
        if isinstance(body, Drawing):
            return body
        limit = self.config.output_chars
        return body if len(body) <= limit else body[: limit - 8] + "\n[结果截断]"
