# Kasumi Harness 与 Madoka 主线对照

2026-12-14 复核 [Madoka `40be367`](https://github.com/majmadoka/madoka/tree/40be367b19676f126fedb6b0e005311fc0fcf360) 和 Kasumi `1824b98`。上游相对[上次 QQ 核对用的 `824421c`](https://github.com/majmadoka/madoka/compare/824421c6ddeaf4add2796a3d48601aad771991e5...40be367b19676f126fedb6b0e005311fc0fcf360) 前进 6 个提交，涉及 30 个文件。主要新增文件是 HTML 渲染链路和跨平台媒体抽帧脚本，另有音频、流式传输和发布脚本改动。Telegram 和 Claude 在上次基线里已有实现。

2026-12-15 增补发布流程。对照 Madoka 的[独立构建和切换](https://github.com/majmadoka/madoka/blob/6fc4f1a3ac2ec3c63c71121ae55279612b8fb528/scripts/core/reincarnate.sh#L135-L152)以及[连接稳定期检查](https://github.com/majmadoka/madoka/blob/6fc4f1a3ac2ec3c63c71121ae55279612b8fb528/scripts/core/reincarnate-worker.sh#L693-L780)，Kasumi 新增 [`kasumi up`](operations.md#后台启动与回滚)。它在当前终端显示状态面板，可加 `--detach` 在后台运行。发布时切换独立 Python 环境，依据 QQ 官方 WebSocket 的就绪记录和本地实例锁判断健康。主人从 QQ 重启时允许快进当前分支，再按源码变化决定是否重新构建，不会向远端推送。

## Harness 怎么工作

Madoka 没有单独名为 `Harness` 的模块。[渠道适配器](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/src/channel/mod.rs#L16-L93)负责平台事件，[核心层](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/src/core/state.rs#L108-L132)维护会话，[AgentRuntime](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/src/runtime/mod.rs#L22-L151)约定请求、答复、流式事件、取消和模型列表。启动时选择 [Antigravity CLI / ACP](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/src/runtime/agy.rs#L519-L577)、[OpenAI](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/src/runtime/llm_http.rs#L703-L827) 或 [Claude](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/src/runtime/llm_http.rs#L969-L1050)。原生 OpenAI 路径用 Chat Completions 发送历史和本轮图片，不能把 ACP 的外部执行能力都算给这个 HTTP 后端。

Kasumi 在同一进程里实现这层职责。运行时不启动额外的 QQ 连接或外部智能体进程。

| 入口 | 责任 | 验证 |
| --- | --- | --- |
| [Engine](../src/kasumi/core/engine.py) 与 [Workers](../src/kasumi/core/workers.py) | 前台调度、分支、附件、延时任务、租约与交付。共用一个 Harness | [前后台用例](../tests/test_harness.py) |
| [AgentHarness.ask](../src/kasumi/core/harness.py) | 复核 AppID、发送者、主人身份和模型。自动汇总同一人的画像，按当前聊天加载人格、历史、笔记和工具，传递进度和流式回调。后台不消耗前台交接，不获得群查询工具 | [来源与纠正](../tests/test_portraits.py)、[身份关联](../tests/test_shared_portraits.py) |
| [Backend](../src/kasumi/runtime/__init__.py) 和 [Calls.run](../src/kasumi/runtime/calls.py) | Responses 和 Chat Completions 共享工具轮数、数量、重复 ID 校验。具体协议负责序列化、续接和流式读取 | [工具](../tests/test_tools.py)、[流式输出](../tests/test_streams.py) |
| [QQ 发送](../src/kasumi/channels/qq.py) 与 [历史](../src/kasumi/management/archive.py) | 消息归档按收件和实际发出的气泡记录。模型会话只在当前任务成功交付或明确静默保存后提交 | [收发与重放](../tests/test_full_history.py)、[Markdown](../tests/test_qq_markdown.py) |

本地复查可运行 `uv run --locked pytest -q tests/test_harness.py tests/test_harness_flow.py tests/test_full_history.py tests/test_portraits.py tests/test_shared_portraits.py tests/test_qq_markdown.py`。[整条链路回放](../tests/test_harness_flow.py)从 QQ 启动入口进入，使用临时 SQLite、真实 SDK、合成事件和模拟 HTTP，覆盖两群多人普通发言、引用图片 @、同一人共享画像、聊天原文隔离、Markdown 回执和重启去重。它不能验证正式账号的推送范围和客户端显示。

## 原表以外，还差哪些能力

下表按工作流归类，同一项可能与旧表重叠。它不能与 54 项直接相加。

| 方向 | Madoka 的实现 | Kasumi 当前范围和建议 |
| --- | --- | --- |
| HTML 转图片 | [htmlscope](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/scripts/core/htmlscope#L1-L32) 和 [离线渲染](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/docker/html-sandbox/render.py)将本轮 HTML/CSS/SVG 渲染为 PNG | 目前能读 HTML 正文、发本地图片和表情。还不能把长表、公式、图示生成卡片。最值得优先做，能改善 QQ Markdown 不好表达的内容 |
| 音频及文件隔离 | [音频校验](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/docker/doc-sandbox/extract.py#L537-L827)处理 MP3、WAV、FLAC、OGG、M4A、AAC 等，[群文件读取](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/scripts/channels/qq/qqscope#L917-L1044)有每轮限额 | [附件](../src/kasumi/core/attachments.py)已支持常用文档、GIF 和 MP4 抽帧，[语音](../src/kasumi/channels/qq.py)主要接收受限 WAV。缺少多音频格式、独立断网容器校验和平台群文件目录 |
| 并发群聊降温 | [GroupLoopGuard](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/src/core/loop_guard.rs#L100-L173)按群和成员跟踪连续来回、回复间隔和旁人插话 | [群上下文](../src/kasumi/core/groups.py)已有重复限流和连续引用上限，尚未综合对话往返速度、第三人打断、短期冷却判断。可优先用本地回放调参 |
| 运行后端与路由 | [多后端选择](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/src/runtime/mod.rs#L22-L60)和[路由器](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/src/runtime/router.rs#L366-L391)可分别选 OpenAI、Claude 和外部 CLI | 已能注入替代 Backend，有两种 OpenAI 协议和独立分类端点。没有原生 Anthropic Messages、ACP 进程、外部工作区续接及运行期工具环境。只用 OpenAI 时无需增加这些依赖 |
| 第二聊天渠道 | [Telegram](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/src/channel/telegram/mod.rs#L1109-L1220)可与 QQ 同时运行，支持[持久准入审批](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/src/channel/telegram/access.rs#L1-L64)、[逐气泡草稿编辑](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/src/channel/telegram/mod.rs#L1823-L2009)及[跨端审批](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/scripts/channels/telegram/tg_access.py) | 当前为 QQ 官方 WebSocket 或终端。QQ 私聊可流式交付首个气泡，群聊分段发送。缺少 Telegram、双通道并行、动态白名单审批及跨端命令 |
| 记忆检索与任务延续 | [人格缓存](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/src/core/persona.rs#L115-L161)与[压缩检查点](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/src/core/persona.rs#L217-L238)，主人私聊可调用[外部记忆检索脚本](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/src/channel/qq/mod.rs#L2327-L2358) | 已有个人画像、可检索本地归档、按问题检索的笔记、会话摘录和分支交接。没有按外部 Agent 轨迹增量扫描、自动检索全部旧对话或跨渠道共享个人档案 |
| 后台和部署 | [后台执行器](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/scripts/core/madoka-bg#L136-L258)支持独立进程，[发布脚本](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/scripts/core/reincarnate.sh#L41-L118)识别多种服务管理方式 | 现有 SQLite 任务组、租约恢复、macOS launchd 切换回滚及 Docker 部署。没有跨平台外部作业执行器、同等 systemd 发布器或升级后自动提交推送 |

Madoka 提供[人物记忆示例](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/examples/memory/people.example.md)，[代码](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/src/core/persona.rs#L115-L161)读取 Markdown 记忆，主人私聊的外部检索脚本需另行提供。当前公开源码不能证明它会自动为每位 QQ 发言者建档。Kasumi 的[本地画像](../src/kasumi/management/portraits.py)从本人明确表述和互动统计生成，不能据此判断真实身份。

## 原 54 项逐组复核

[原表](implementation.md)现有 **37 项已实现、6 项部分实现、8 项保留差异、3 项接口受限**。编号沿用原表。以下以已接入的 QQ 群聊和单聊能力为准，单独列出[上游 OneBot 工具](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/scripts/channels/qq/qq.py)与[官方事件订阅](https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/interface-framework/event-emit.html)的差别，避免把频道接口或本地归档当作群消息补拉权限。

| 原编号 | 剩余差异 |
| --- | --- |
| 7、27 | 无用户打字或录音状态驱动的合并，无法还原事件没有附带的超级表情和贴纸语义。参见[上游输入状态](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/src/channel/qq/mod.rs#L4225-L4272) |
| 38、39、40、41 | 能查本地联系人、已授权成员和实际收到的历史。仍缺[群精华和历史同步](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/scripts/channels/qq/qq.py#L1537-L1653)、任意旧消息和转发的远程展开、[群文件目录](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/scripts/channels/qq/qq.py#L2677-L2709)、群消息原生表态。主动发送已有受限实现 |
| 6、31、35 | 对方[撤回联动](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/src/channel/qq/mod.rs#L558-L615)、[主动提及或戳一戳](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/src/channel/qq/mod.rs#L3029-L3106)、[好友申请与机器人入群邀请审批](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/src/channel/qq/mod.rs#L3683-L3720)尚无等价流程。撤回自己的消息、审核成员入群是不同操作 |
| 2、5、11、21 | [上游按角色和群分会话](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/src/core/state.rs#L108-L132)，[空白 new 延后创建](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/src/channel/qq/mod.rs#L5120-L5133)。Kasumi 按人隔离群内会话，只有私聊主人和本地终端可管理，新建立即分配 ID，切换时停止当前会话任务，每轮按权限重载人格 |
| 42 | 依照 [QQ 命令权限](usage.md#命令速查)，访客只能用命令查本人额度。`/a request` 限主人使用。启用改码后，访客仍可用自然语言提交改码需求，等待主人审批。 |
| 48、52、53 | Kasumi 仅开放经授权的函数。没有[外部访客执行工作区](https://github.com/majmadoka/madoka/blob/40be367b19676f126fedb6b0e005311fc0fcf360/src/runtime/agy.rs#L1215-L1307)、相应目录回收或修改宿主机网络的恢复脚本。这些差异建议保留 |

## 选择下一步

在保持 QQ 官方 WebSocket 和 OpenAI 的前提下，建议先补长表与图示的离线卡片渲染，再补多格式音频和群内循环降温。跨渠道和换模型后端可以按实际需求独立增加。启用全量推送和本地归档只能从实际送达的事件开始积累记录。
