"""Read provider events without publishing partial model output to a chat."""

import asyncio

import httpx
import openai

from kasumi.config import OpenAI
from kasumi.runtime import ModelError, Request


class Exchange:
    def __init__(self, cfg: OpenAI, request: Request, *, route: bool = False):
        self.streaming = cfg.stream and not route
        self.retries = 0 if route else cfg.retry_transient
        self.idle = cfg.stream_idle_seconds
        self.progress = request.progress
        self.stage = ""

    def show(self, value: str):
        if self.progress and self.stage != value:
            self.progress(value)
            self.stage = value

    async def run(self, resource, **options):
        self.started = False
        for attempt in range(self.retries + 1):
            try:
                if not self.streaming:
                    return await resource.create(**options)
                async with asyncio.timeout(self.idle) as budget:
                    if "messages" in options:
                        return await self._chat(resource, options, budget)
                    return await self._response(resource, options, budget)
            except (openai.APIConnectionError, openai.InternalServerError) as error:
                # Only retry failures establishing a connection or an explicit 5xx
                # before any stream content. Never repeat an entire tool exchange.
                if isinstance(error, openai.APIConnectionError) and not isinstance(
                    error.__cause__, (httpx.ConnectError, httpx.ConnectTimeout)
                ):
                    raise
                if self.started or attempt >= self.retries:
                    raise
                self.show("等待模型服务恢复")
                await asyncio.sleep(0.4 * 2**attempt)

    def _reset(self, budget):
        self.started = True
        budget.reschedule(asyncio.get_running_loop().time() + self.idle)

    async def _response(self, resource, options, budget):
        stream = await resource.create(**options, stream=True)
        async with stream:
            async for event in stream:
                self._reset(budget)
                if event.type == "response.completed":
                    return event.response
                if event.type in ("error", "response.failed", "response.incomplete"):
                    raise ModelError("模型未能完整回答，请简化问题或调整输出上限。")
                if event.type == "response.output_text.delta":
                    self.show("撰写回答")
                elif event.type.startswith("response.web_search_call."):
                    self.show("检索网页")
                elif event.type == "response.function_call_arguments.delta":
                    self.show("准备工具参数")
                elif event.type == "response.in_progress":
                    self.show("生成回答")
        raise ModelError("模型输出中断，未保存不完整的回答。")

    async def _chat(self, resource, options, budget):
        final = False
        async with resource.stream(**options) as stream:
            async for event in stream:
                self._reset(budget)
                if event.type == "content.delta":
                    self.show("撰写回答")
                elif event.type == "tool_calls.function.arguments.delta":
                    self.show("准备工具参数")
                elif event.type == "chunk":
                    for choice in event.chunk.choices:
                        if choice.index == 0 and choice.finish_reason:
                            final = True
            if not final:
                raise ModelError("模型输出中断，未保存不完整的回答。")
            return await stream.get_final_completion()
