# Kasumi 的消息流程

```mermaid
flowchart LR
  WS[QQ WebSocket] -->|单聊和群 @| A[QQ 事件解析]
  A --> E[权限和去重]
  T[本地终端] --> E
  E --> C[命令或合并等待]
  C --> J[会话任务队列]
  J <--> S[(SQLite)]
  P[人格和个人记忆] --> J
  J --> R[OpenAI SDK]
  R --> B[分段和表情]
  B -->|原消息 ID 与序号| Q[QQ OpenAPI]
  B --> T
```

## 职责划分

- `channels/gateway.py` 先向 QQ 获取 WSS 地址，完成 Hello、Identify、心跳确认和重连。只订阅 `GROUP_AND_C2C_EVENT`。连接恢复优先使用上次的 session 和序列号，登录态失效后重新 Identify。进程重启重新登录。
- `channels/qq.py` 处理 QQ 凭证、私聊与群 @ 事件、图片和 PDF 下载、表情上传及消息回发。事件中的 `d.id` 用于被动回复。多段消息从 `msg_seq = 1` 开始递增，单聊最多 4 条、群聊最多 5 条。只在明确的凭证失效时刷新并重试一次。
- `core/engine.py` 负责权限、幂等、节流、消息合并、命令和并发。网关只提交事件，不等待模型或 QQ 回发。每个会话只有一个写入任务，分支使用已经完成的历史快照。
- `core/sessions.py` 在每次成功回答后事务写入。对话和模型切换在重启后保留。任务、等待合并的消息和排队内容只存在于进程内。收到的消息 ID 保存约一天，用于避免 QQ 补发造成重复调用。突然退出可能丢失尚未完成的回复。
- `core/conversation.py` 选择当前聊天可用的人格和表情。`core/memory.py` 处理个人笔记、按问题召回和本地摘录。`core/bubbles.py` 处理分段与静默标记。群聊不会装入个人记忆。
- `channels/elements.py` 读取内嵌引用、卡片、附件和群成员信息。`core/groups.py` 只为配置了 `group_context` 的群保留有时限的发言。读取位置按会话分开。普通群消息需要额外启用 `full_groups`，不会直接执行命令。
- `runtime/openai.py` 负责两套 API 参数、输出文本、引用链接及错误映射。上下文使用本地问答重新构建，不依赖服务端会话 ID。新模型后端可以实现 `runtime.Backend`，新渠道可以实现 `core.conversation.Channel`。

## 跟进消息

每轮任务用单调时钟计时。`/a status` 从进程内读取当前阶段、耗时、队列和问题摘要。`/a jobs` 另查 SQLite 的 `turn_log`，只保存当前聊天最近 6 次任务结果。`/a clear confirm` 同步清除记录。私聊的[输入状态通知](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_users_user_openid_messages.post.html)和耗时提示先分配 `msg_seq` 再发送，超时也不会重复使用同一序号。完成或取消任务时清理计时器。

默认将合并后的消息排到当前会话末尾。显式命令始终优先。启用 `router_model` 后，只有当主任务忙碌且队列为空时，才把当前问题和跟进问题分别截取前 1000 个字符交给分类模型。分类超时、无效结果或旧任务已完成时退回排队。

| 分类 | 行为 |
| --- | --- |
| `queue` | 等待上一轮结束并读取最新历史 |
| `steer` | 合并当前请求与新增条件，取消旧请求后重新生成 |
| `interrupt` | 取消旧请求，只回答新问题 |
| `fork_side` | 开独立分支，旧任务继续回答 |
| `fork_takeover` | 新分支成为主会话，旧主线静默保存结果 |

停止任务会撤销本地任务和队列。返回结果前会再次检查任务是否仍属于该会话。已经送到平台的消息无法靠取消本地任务收回，已发出的模型请求也可能产生费用。

分支从父会话复制已完成的历史，正在进行的任务只传递阶段和简短问题快照。`handoffs` 表按聊天和目标会话暂存旁支、旧主线的结果摘要。主线读取时记下最大记录序号，成功保存回答时只清除已读部分。接管会转移尚未读取的记录和正在执行的分支目标。上下文以独立的用户消息传给两种模型接口，不写入系统指令或原始问答。

## 验证清单

1. `uv run kasumi --check` 检查配置文件、模型设置和必要变量是否存在。它不会验证凭证有效性。
2. `uv run pytest -q` 运行协议、会话、权限和端到端用例。`tests/test_end_to_end.py` 在 `127.0.0.1` 使用临时端口模拟 WebSocket 和 HTTP 服务，经过实际 SDK、SQLite 和 QQ 请求编码。测试不登录真实平台。
3. 准备真实凭证后，用 `uv run kasumi chat "只回答 OK"` 单独验证当前 API 地址和模型权限。
4. 运行 `uv run kasumi run`，检查就绪日志。QQ 私聊 `/a id`，群聊 @机器人发送 `/a help`。私聊和群聊分别发起问答，检查上下文和模型切换。命令可用但普通对话失败时，先检查模型权限、额度及所选接口。
5. 若持续重连，请检查 QQ 应用是否具备 WebSocket 和对应事件权限、AppID 与 AppSecret 是否配对、运行环境能否访问 QQ 网关。默认响应 `C2C_MESSAGE_CREATE` 与 `GROUP_AT_MESSAGE_CREATE`，可为指定群启用 `GROUP_MESSAGE_CREATE`。

## 参考资料

[Madoka 架构](https://github.com/majmadoka/madoka/blob/main/docs/ARCHITECTURE.md) 提供了三层划分和并发会话的参考。Kasumi 只实现了直接 API 聊天所需的能力，没有接入 ACP、本机命令执行、自动入群审核或自更新脚本。

QQ 接入遵循[访问凭证](https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/access-token.html)、[API 调用指南](https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/api-call-guide.html)、[事件订阅与通知](https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/interface-framework/event-emit.html)和[消息收发概述](https://bot.q.qq.com/wiki/develop/api-v2/server-inter/message/overview.html)。

OpenAI 接入参考[官方快速开始](https://developers.openai.com/api/docs/quickstart)、[图片输入](https://developers.openai.com/api/docs/guides/images-vision)、[文件输入](https://developers.openai.com/api/docs/guides/file-inputs)和[联网搜索](https://developers.openai.com/api/docs/guides/tools-web-search)。
