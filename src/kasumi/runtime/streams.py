"""Stream one provider exchange at a time. Never replay completed tool calls."""

import asyncio
import gc
import logging
import re
import time
from dataclasses import dataclass

import httpx
import openai

from kasumi.config import OpenAI
from kasumi.runtime import ModelError, Request
from kasumi.runtime.diagnostics import failure_detail
from kasumi.runtime.termination import response_stopped
from kasumi.runtime.usage import ModelLog, response_field

log = logging.getLogger(__name__)
INTERRUPTED = "模型输出中断，未保存不完整的回答。"


@dataclass
class Cursor:
    """Only a stored event from this particular create can advance the cursor."""

    id: str = ""
    sequence: int = -1
    finished: bool = False

    def observe(self, event) -> bool:
        if event.type == "keepalive":
            return False
        response = getattr(event, "response", None)
        if response is not None:
            response_id = response_field(response, "id")
            if (
                not isinstance(response_id, str)
                or not re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", response_id)
                or (self.id and self.id != response_id)
            ):
                raise ModelError("流式响应标识不一致，已停止接收。")
            self.id = response_id
        sequence = getattr(event, "sequence_number", None)
        if type(sequence) is not int or sequence < 0:
            raise ModelError("缺少有效的流式响应序号。")
        if sequence <= self.sequence:
            return False
        self.sequence = sequence
        return True

    async def cancel(self, resource):
        if self.id and not self.finished:
            try:
                async with asyncio.timeout(2):
                    await resource.cancel(self.id)
            except (openai.OpenAIError, httpx.HTTPError, TimeoutError, ValueError):
                # Preserve the original timeout, failure or local cancellation.
                pass


class Exchange:
    def __init__(self, cfg: OpenAI, request: Request, *, route: bool = False):
        self.route = route
        self.limit = cfg.max_output_tokens
        self.large_images = sum(map(len, request.images)) >= 4_000_000
        kind = "分类" if route else "排查" if request.diagnostic else "生成"
        self.metrics = ModelLog(kind, request.model, request.log_id)
        self.streaming = cfg.stream and not route
        self.retries = 0 if route else cfg.retry_transient
        self.setup_retries = 0 if route else cfg.setup_retries
        self.resumes = 0 if route else cfg.resume_attempts
        self.idle = cfg.stream_idle_by_model.get(request.model, cfg.stream_idle_seconds)
        self.total = cfg.vision_timeout if request.images else cfg.timeout_seconds
        if route:
            self.total = cfg.router_timeout_seconds
        self.timeout = httpx.Timeout(
            self.total, connect=min(cfg.connect_timeout_seconds, self.total)
        )
        self.tool_idle = cfg.stream_tool_idle_seconds
        self.attempt = 0
        self.progress = request.progress
        self.on_text = (
            request.on_text if not (route or request.tools or request.web_search) else None
        )
        self.drafts: set[str] = set()
        self.text_id = None
        self.stage = ""

    def show(self, value: str):
        if self.progress and self.stage != value:
            self.progress(value)
            self.stage = value

    async def run(self, resource, **options):
        with self.metrics.measure(options):
            self.limit = options.get("max_output_tokens") or options.get(
                "max_completion_tokens", self.limit
            )
            try:
                result = await self._run(resource, options)
            except openai.LengthFinishReasonError as error:
                self.metrics.observe(error.completion)
                raise
            self.metrics.observe(result)
            return result

    async def _run(self, resource, options):
        self.started = False
        # TCP and TLS each get a short timeout. The outer deadline still
        # covers every attempt, model response and tool invocation together.
        options["timeout"] = self.timeout
        for attempt in range(max(self.retries, self.setup_retries) + 1):
            if self.large_images:
                # A previous SDK exchange may retain a full serialized request in
                # a response cycle. Reclaim young cycles before building another.
                gc.collect(0)
            self.metrics.phase = "等待模型响应"
            self.metrics.network = ""
            self.metrics.request_sent = False
            if attempt:
                self.metrics.retries += 1
                self.show("生成回答")
            try:
                if not self.streaming:
                    return await resource.create(**options)
                if "messages" in options:
                    async with self.metrics.budget(self.idle, idle=True) as budget:
                        return await self._chat(resource, options, budget)
                return await self._responses(resource, options)
            except (
                openai.APIConnectionError,
                openai.InternalServerError,
                openai.RateLimitError,
            ) as error:
                if self.started:
                    raise
                if isinstance(error, openai.APIConnectionError):
                    if (
                        attempt >= self.setup_retries
                        or self.metrics.request_sent
                        or not isinstance(
                            error.__cause__, (httpx.ConnectError, httpx.ConnectTimeout)
                        )
                    ):
                        raise
                elif attempt >= self.retries:
                    raise
                delay = 0.4 * 2**attempt
                if isinstance(error, openai.RateLimitError):
                    if error.code != "rate_limit_exceeded":
                        raise
                    seconds = error.response.headers.get("retry-after", "")
                    if seconds:
                        if (
                            not re.fullmatch(r"\d{1,2}(?:\.\d{1,3})?", seconds)
                            or float(seconds) > 10
                        ):
                            raise
                        delay = max(delay, float(seconds))
                deadline = self.metrics.deadline.when() if self.metrics.deadline else None
                if deadline is not None and asyncio.get_running_loop().time() + delay >= deadline:
                    raise
                log.info(
                    "模型重试 %s %s 网络阶段=%s 计划第%d次 等待=%.1fs",
                    self.metrics.log_id,
                    failure_detail(error),
                    self.metrics.network or "未知",
                    attempt + 1,
                    delay,
                )
                self.show("等待模型服务恢复")
                self.metrics.phase = "等待重试"
                self.metrics.network = ""
                await asyncio.sleep(delay)

    def idle_budget(self, attempt: int, *, tool: bool = False) -> float:
        wait = self.tool_idle if tool and self.tool_idle else self.idle * (2**attempt)
        return min(wait, self.total)

    def _reset(self, budget, *, tool: bool = False):
        self.started = True
        self.metrics.phase = "接收流式响应"
        self.metrics.idle_seconds = self.idle_budget(self.attempt, tool=tool)
        budget.reschedule(asyncio.get_running_loop().time() + self.metrics.idle_seconds)

    async def _text(self, budget, delta):
        self.show("撰写回答")
        if self.on_text and isinstance(delta, str) and delta:
            # Local delivery has its own timeout. It is not model idleness.
            budget.reschedule(None)
            self.metrics.phase = "发送流式回复"
            started = time.monotonic()
            try:
                await self.on_text(delta)
            finally:
                self.metrics.elapsed -= time.monotonic() - started
            self._reset(budget)

    async def _responses(self, resource, options):
        cursor = Cursor() if self.resumes else None
        try:
            for attempt in range(self.resumes + 1):
                self.attempt = attempt
                try:
                    async with self.metrics.budget(self.idle_budget(attempt), idle=True) as budget:
                        if attempt:
                            self.metrics.phase = "恢复模型输出"
                            self.metrics.network = ""
                            self.metrics.resumes += 1
                            stream = await resource.retrieve(
                                cursor.id,
                                stream=True,
                                starting_after=cursor.sequence,
                                timeout=self.timeout,
                            )
                        else:
                            stream = await resource.create(
                                **options, stream=True, **({"background": True} if cursor else {})
                            )
                        result = await self._response(
                            stream, budget, cursor, options["max_output_tokens"]
                        )
                        if result is not None:
                            return result
                except (
                    TimeoutError,
                    httpx.TransportError,
                    openai.APIConnectionError,
                    openai.InternalServerError,
                ):
                    if not cursor or not cursor.id or attempt == self.resumes:
                        raise
                if not cursor or not cursor.id or attempt == self.resumes:
                    raise ModelError(INTERRUPTED)
                self.show("恢复模型输出")
                log.debug("模型断流续读 %s 次数=%d", self.metrics.log_id, attempt + 1)
        finally:
            if cursor:
                # A cleanup request must not replace the last stage of the failed generation.
                network = self.metrics.network
                try:
                    await cursor.cancel(resource)
                finally:
                    self.metrics.network = network

    async def _response(self, stream, budget, cursor, limit: int):
        async with stream:
            async for event in stream:
                if event.type == "keepalive" or (cursor and not cursor.observe(event)):
                    continue
                kind = event.type
                search = kind.startswith("response.web_search_call.")
                arguments = kind == "response.function_call_arguments.delta"
                self._reset(budget, tool=arguments or (search and not kind.endswith(".completed")))
                if kind == "response.completed":
                    if cursor:
                        cursor.finished = True
                    return event.response
                if kind in (
                    "error",
                    "response.failed",
                    "response.incomplete",
                    "response.cancelled",
                ):
                    if cursor:
                        cursor.finished = True
                    status = "failed" if kind == "error" else kind.removeprefix("response.")
                    response = getattr(event, "response", None)
                    self.metrics.observe(response)
                    raise response_stopped(response, limit, status=status)
                if kind == "response.output_item.added":
                    if (
                        event.item.type != "message"
                        or getattr(event.item, "phase", None) == "commentary"
                    ):
                        self.drafts.add(event.item.id)
                elif kind == "response.output_text.delta" and event.item_id not in self.drafts:
                    if self.text_id is None:
                        self.text_id = event.item_id
                    if event.item_id == self.text_id and event.content_index == 0:
                        await self._text(budget, event.delta)
                elif search:
                    self.show("检索网页")
                elif arguments:
                    self.show("准备工具参数")
                elif kind == "response.in_progress":
                    self.show("生成回答")

    async def _chat(self, resource, options, budget):
        final = False
        async with resource.stream(**options, stream_options={"include_usage": True}) as stream:
            async for event in stream:
                self._reset(budget, tool=event.type == "tool_calls.function.arguments.delta")
                if event.type == "content.delta":
                    await self._text(budget, event.delta)
                elif event.type == "tool_calls.function.arguments.delta":
                    self.show("准备工具参数")
                elif event.type == "chunk":
                    for choice in event.chunk.choices:
                        if choice.index == 0 and choice.finish_reason:
                            final = True
            if not final:
                raise ModelError(INTERRUPTED)
            return await stream.get_final_completion()
