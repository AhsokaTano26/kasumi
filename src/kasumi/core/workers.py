"""Finite background model work, separate from foreground sessions and their cancellation."""

import asyncio
import logging
import time

from kasumi.config import Settings
from kasumi.core.background import LEASE, Queue, Task
from kasumi.core.bubbles import clean_reply
from kasumi.core.conversation import Channel, Message, Peer, persona
from kasumi.core.sessions import Store
from kasumi.runtime import Backend, ModelError, Request

log = logging.getLogger(__name__)


class Workers:
    def __init__(self, cfg: Settings, store: Store, model: Backend, channel: Channel):
        self.cfg = cfg
        self.opts = cfg.background
        self.store = store
        self.queue: Queue = store.background
        self.model = model
        self.channel = channel
        self.tasks: dict[Task, asyncio.Task] = {}
        self.poller: asyncio.Task | None = None
        self.bot = ""
        self.closing = False
        self.cleanup_at = 0.0

    def start(self, bot: str):
        if self.poller is not None or not self.opts.enabled:
            return
        self.bot = bot
        self.pump()
        self.poller = asyncio.create_task(self._poll())

    def allowed(self, peer: Peer) -> bool:
        return (
            self.opts.enabled
            and peer.allowed(self.cfg.access)
            and peer.owner(self.cfg.access)
            and (not self.bot or self.bot == peer.bot)
        )

    def peers(self) -> list[Peer]:
        users = ["local"] if self.bot == "terminal" else self.cfg.access.owners
        return [p for u in users if self.allowed(p := Peer(self.bot, u))]

    def command(self, msg: Message, sid: str, model: str, name: str, arg: str) -> tuple[str, bool]:
        peer = msg.peer
        if not self.allowed(peer):
            return "后台任务仅对启用该功能的主人私聊和本地终端开放。", False
        if msg.has_media:
            return "后台任务目前只接收文字。", False
        try:
            if name == "bg":
                parts = arg.split("||")
                gid = self.queue.submit(
                    peer, sid, msg.id, model, parts, max_pending=self.opts.max_pending
                )
                return (
                    f"已登记任务组 {gid}，共 {len(parts)} 项。\n/a job {gid} 查看进度和结果。",
                    True,
                )
            gid, _, op = arg.partition(" ")
            op = op.strip()
            if op == "cancel":
                if self.queue.cancel(peer, gid):
                    self.stop(peer, gid)
                    return "已取消该任务组中尚未结束的任务。", False
                return "没有可取消的任务。", False
            if op == "retry":
                if self.queue.retry(peer, gid, max_pending=self.opts.max_pending, msg=msg.id):
                    return f"正在重试 {gid} 中失败的任务。", True
                return "没有可重试的任务，请等任务组结束后再试。", False
            if not gid or (op and not (op.isdecimal() and len(op) < 5)):
                return "用法 /a job 任务组ID [页码|cancel|retry]", False
            page = int(op or "1")
            body = self.queue.detail(peer, gid)
            pages = (len(body) + 799) // 800
            if not 1 <= page <= pages:
                return f"页码范围为 1 至 {pages}。", False
            content = body[(page - 1) * 800 : page * 800]
            if pages > 1:
                content += f"\n第 {page}/{pages} 页。/a job {gid} 页码"
            return content, False
        except ValueError as exc:
            return str(exc), False

    async def acknowledge(self, msg: Message, reply: str):
        # Sequence 1 is permanently reserved for the acknowledgement.
        try:
            await self.channel.send(msg, [reply])
        finally:
            if not self.bot:
                self.bot = msg.peer.bot
            self.pump()

    def pump(self):
        if self.closing or not self.opts.enabled or not self.bot:
            return
        if time.monotonic() >= self.cleanup_at:
            self.queue.purge(days=self.opts.keep_days)
            self.cleanup_at = time.monotonic() + 3600
        peers = self.peers()
        while len(self.tasks) < self.opts.concurrency:
            for peer in peers:
                if item := self.queue.claim(peer):
                    self.tasks[item] = asyncio.create_task(self._run(item))
                    self.tasks[item].add_done_callback(self._complete)
                    break
            else:
                break

    async def _poll(self):
        while True:
            await asyncio.sleep(self.opts.poll_seconds)
            try:
                self.pump()
            except Exception as error:
                log.error("轮询后台任务失败 %s", type(error).__name__)

    def _complete(self, task: asyncio.Task):
        for item, worker in list(self.tasks.items()):
            if task is worker:
                del self.tasks[item]
                if task.cancelled():
                    self.queue.release(item)
                elif (error := task.exception()) is not None:
                    log.error("后台任务异常 %s", type(error).__name__)
                break
        self.pump()

    async def _heartbeat(self, item: Task, worker: asyncio.Task):
        while True:
            await asyncio.sleep(LEASE // 3)
            if not self.queue.extend(item):
                worker.cancel()
                return

    async def _run(self, item: Task):
        worker = asyncio.current_task()
        heartbeat = asyncio.create_task(self._heartbeat(item, worker))
        try:
            if not self.allowed(item.peer) or item.model not in self.cfg.openai.available_models:
                raise ModelError("权限或模型配置已变更。")
            context = await asyncio.to_thread(
                persona,
                self.cfg.home,
                item.peer,
                self.cfg.access,
                include_memory=self.cfg.memory.enabled,
            )
            request = Request(
                item.model,
                context.instructions
                + "\n仅完成当前独立子任务。给出可供稍后领取的纯文本结果，不使用聊天控制标记。",
                self.store.history(item.peer.key, item.sid),
                item.prompt,
                web_search=self.cfg.openai.web_search,
            )
            self.queue.extend(item)
            result = clean_reply(await self.model.generate(request))
            if not result:
                raise ModelError("模型没有返回可用的结果。")
        except ModelError as error:
            self.queue.finish(item, str(error), True)
        except Exception as error:
            log.error("后台生成失败 %s", type(error).__name__)
            self.queue.finish(item, "后台处理失败，请稍后重试。", True)
        else:
            self.queue.finish(item, result, False)
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)

    def stop(self, peer: Peer, gid: str = ""):
        for item, task in self.tasks.items():
            if item.peer == peer and (not gid or gid == item.gid):
                task.cancel()

    async def wait(self):
        while self.tasks:
            await asyncio.gather(*tuple(self.tasks.values()), return_exceptions=True)

    async def close(self):
        self.closing = True
        if self.poller:
            self.poller.cancel()
            await asyncio.gather(self.poller, return_exceptions=True)
        for task in self.tasks.values():
            task.cancel()
        await self.wait()
