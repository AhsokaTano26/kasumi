# Kasumi

Kasumi（香澄）是一个使用 **QQ 官方机器人 WebSocket** 和 **OpenAI API** 的聊天机器人。私聊直接发送消息，群里 @机器人。程序主动连接 QQ 网关，无需开放入站端口。

Kasumi 参考 [Madoka](https://github.com/majmadoka/madoka)，用 Python 3.12+ 独立实现。聊天渠道使用 QQ OpenAPI v2，推理由 OpenAI 官方 Python SDK 完成。运行环境无需 OneBot、Kovi、Antigravity 或本地模型。

查看[Kasumi Harness 与 Madoka 主线对照](docs/madoka-current.md)、[四阶段进度和 54 项功能现状](docs/implementation.md)、[12 项补齐与 QQ 接口范围](docs/qq-coverage.md)、[最初的源码对照](docs/madoka-comparison.md)、[消息处理流程](docs/architecture.md)或[部署与回滚](docs/operations.md)。

## 快速启动

准备 [uv](https://docs.astral.sh/uv/)、[QQ 开放平台](https://q.qq.com/) 的 AppID 和 AppSecret，以及 [OpenAI API 密钥](https://platform.openai.com/api-keys)。QQ 应用需要开通 WebSocket 接入及单聊、群聊 @ 事件权限。

```bash
uv sync --locked
uv run kasumi init
cp -n .env.example .env
chmod 600 .env
```

打开启动目录的 `.env`，填写下面三个值。已有文件可直接编辑，不要把密钥提交到 Git。

```dotenv
QQ_BOT_ID=
QQ_BOT_SECRET=
OPENAI_API_KEY=
```

```bash
uv run kasumi --check
uv run kasumi run
```

`--check` 离线检查配置和必要变量，实际登录后日志会显示“QQ WebSocket 已就绪”。在 QQ 中发送 `/a help` 检查收发，再发普通消息检查模型。停止服务用 Ctrl+C。请只启动一个连接同一 AppID 的实例。

**注意调用费用**　示例配置允许所有能联系机器人的用户私聊、在群里 @机器人。公开运行前建议用 `/a id` 查到自己的 OpenID，在 `~/.kasumi/kasumi.toml` 限制用户和群。每位发送者默认每分钟最多 20 条消息。前台推理默认并发 4，独立后台任务默认并发 2。可选的追问分类另有并发限制。

### 在终端启动和管理 Kasumi

在 macOS 或 Linux 的 Kasumi 源码目录执行。若有独立的 `kasumi run` 正在运行，先在原终端按 Ctrl+C 并等它退出。用旧版 `up` 启动的后台实例可以直接更新。

```bash
uv run --locked kasumi up
```

`up` 默认在当前终端显示字符画和实时状态。面板列出 QQ 连接与心跳确认、当前和上一版本、任务数、消息收发、模型耗时、Token 用量、搜索次数和进程内存峰值。计数从当前实例启动时算起。主人从 QQ 重启或升级时，面板会显示进度并继续跟踪新实例。

<details>
<summary>预览终端面板（模拟数据）</summary>

```text
   _  __    _    ____  _   _ __  __ ___      .       +
  | |/ /   / \  / ___|| | | |  \/  |_ _|         /\_/\
  | ' /   / _ \ \___ \| | | | |\/| || |     *   ( o.o )
  | . \  / ___ \ ___) | |_| | |  | || |          > ^ <
  |_|\_\/_/   \_\____/ \___/|_|  |_|___|     +        .

  QQ WebSocket  在线                                            运行 01:06:12
  ───────────────────────────────────────────────────────────────────────────
  版本   20261215-013105-01234567               上版 20261215-010000-11111111
  心跳   QQ 确认 21 秒前                                      状态更新 1 秒前
  任务   前台 2    后台 1                                    进程峰值 129 MiB
  消息   收到 287    发出 89                                         本次运行
  模型   调用 82    失败 1                                  最近耗时 3,208 ms
  Token  123,400                                    输入 118,600   输出 4,800
  搜索   7 次
  ───────────────────────────────────────────────────────────────────────────
  Ctrl+C  停止 Kasumi 并退出                                         10:46:40
```

</details>

**在面板按 Ctrl+C 即可收尾并停止服务。** 关闭终端也会触发停服。需要退出终端后继续运行时，启动时加 `--detach`。服务不会注册开机启动项。完整日志始终写入私有日志文件。

启动或更新时，`up` 沿用当前目录的 `.env` 和配置，在独立环境构建当前源码，等待旧版空闲，备份已有数据库，再原子切换版本链接。QQ 会短暂重连。同一新实例连续就绪 6 秒并更新本地健康记录后才确认成功。升级失败会恢复原版本和先前的运行状态。

| 操作 | 命令 |
| --- | --- |
| 后台启动或更新 | `uv run --locked kasumi up --detach` |
| 在另一个终端查看版本、QQ 状态和日志路径 | `uv run --locked kasumi status` |
| 跟看日志，使用默认私有目录 | `tail -F ~/.kasumi/background/kasumi.log` |
| 切回上一版 | `uv run --locked kasumi rollback` |
| 在另一个终端停止服务 | `uv run --locked kasumi down` |

主人可以直接在 QQ 里[请求重启](#用-qq-重启)，由 Kasumi 检查本机源码和当前分支的 Git 上游。详情见[启动与回滚](docs/operations.md#后台启动与回滚)。

### 在终端看日志

`uv run kasumi run` 默认按 `INFO` 输出到标准错误。每条 QQ 消息都有一个进程内临时编号，方便在并发对话中跟踪接收、过滤、合并、模型调用和 QQ 回执。重启后重新编号。示例中的数值均为模拟数据。

```text
收到消息 #12 GROUP_MESSAGE_CREATE 群聊 直接 @
引用解析 #12 节点=1 原文=5000 整理后=5020 截断=False
模型输入 #12 前台 历史=2 图片=1 PDF=0 本地工具=0 允许联网=False 本轮文本=5041 其中引用=5020 背景=180
#12 生成完成 model=mini 模型耗时=1480ms 轮次=1 用量返回=1/1 input_tokens=5310 output_tokens=38 total_tokens=5348 cached_tokens=0 reasoning_tokens=10 web_search_calls=0
发送成功 #12 群聊 Markdown seq=1
收到消息 #13 GROUP_MESSAGE_CREATE · 已过滤 未直接 @ 且群未列入 full_groups
仅归档 #14 普通发言，本群未列入 full_groups
不回复 #15 普通发言已加入本群上下文
群上下文 #16 近期发言=3 引用=0
```

消息编号只代表接收顺序，相邻编号可能来自不同群。`仅归档` 表示已记录该消息，未将其放入近期对话缓存。`已加入本群上下文` 表示后续回答可以参考。每次准备回答时，`群上下文` 显示本轮选取的近期发言和回溯引用条数，`模型输入` 中的 `历史` 是个人会话记录数。

在 `kasumi.toml` 的 `[service]` 下设置 `log_level = "INFO"`。环境变量或 `.env` 的 `KASUMI_LOG_LEVEL` 覆盖文件配置，命令行 `uv run kasumi run --log-level DEBUG` 只覆盖这次启动。`uv run kasumi --check` 会显示生效等级、整轮超时、流式设置、重试次数和进度提醒间隔。可选等级从详细到精简依次为 `DEBUG`、`INFO`、`WARNING`、`ERROR`、`CRITICAL`。调试级别增加附件计数、断流续读和流式分片进度，不打开第三方 SDK 的请求日志。日志不记录消息正文、QQ 标识、密钥、原始事件或模型输出。

模型耗时包括请求、等待重试和续读，扣除本地工具执行和流式回发时间。多轮工具调用的用量按服务返回值累加。缓存和推理 Token 属于输入和输出的细分项，不重复计入总量。若某轮缺少某个计数，该项显示 `-`，不估算费用。纯 @ 和本地命令没有模型用量。群消息过滤前提是网关收到了事件，发送成功表示 QQ 接口已返回消息回执。

**排查慢回复**　先按消息编号查找 `WARNING` 级别的生成摘要。下面是两种常见情况，省略了末尾的用量字段。

```text
发送进度提示 #40 seq=1 已用=30s
#40 生成超时 model=mini 原因=整轮超时 阶段=等待模型响应 网络阶段=等待响应头 整轮耗时=60001ms 整轮上限=60s 重试=0 续读=0
发送模型错误提示 #40 seq=2
#41 生成失败 model=mini 原因=服务端错误 HTTP=503 错误码=server_error 阶段=等待模型响应 网络阶段=读取响应体 整轮耗时=860ms 整轮上限=60s 重试=0 续读=0
```

`整轮超时` 表示本地生成计时器到期，包含工具执行、重试等待和流式回发。流式空闲超时会单独显示当时的空闲上限。连接、读写和连接池超时按实际异常分类。`网络阶段` 是传输层最后报告的操作，无法判断远端当时在排队、推理还是搜索。收到 HTTP 错误时只显示状态码和已知的错误码。没有拿到模型响应时，`web_search_calls=-` 表示搜索次数未知。进度和错误提示走普通文本，按 `seq` 对照 QQ 回执即可区分提示和正式回复。

### 只试 OpenAI

仅需 `OPENAI_API_KEY`。终端使用独立的本地会话，加载主人私聊人格，不连接 QQ。

```bash
uv run kasumi chat "你是谁？"
uv run kasumi chat
```

交互模式输入 `/exit` 退出。输入 `/a new` 可换一个新话题。没有密钥也可以用 `uv run pytest -q` 跑本机模拟测试。

## 使用方式

私聊直接说话，群聊需 @机器人。连续输入的短消息会自动合并。命令也可以用 `/k` 代替 `/a`。

| 命令 | 行为 |
| --- | --- |
| `/a` 或 `/a help` | 列出帮助 |
| `/a id` | 私聊显示本人的 OpenID 和身份，群内仅显示本人的 OpenID 和群 OpenID |
| `/a ls` | 按更新时间列出最近 12 个会话，显示固定编号、模型、轮数和标题，星号标出主会话 |
| `/a #2`、`/a 2`、`/a <会话ID>` | 依次按固定编号、当前列表位置或会话 ID 切换。ID 可用至少 8 位的唯一前缀 |
| `/a new [问题]` | 开新会话，可直接提问 |
| `/a status [页码]` | 查看运行阶段、问题摘要、耗时、模型、排队数和本人待办的后台任务组数 |
| `/a jobs [页码]`、`/a bg` | 查看会话任务、最近 6 次结束记录和本人最近 12 个独立任务组 |
| `/a bg 问题` | 在主人私聊或本地终端发起独立任务，可并行处理多项 |
| `/a after 2h 问题` | 延时执行一次，支持 s、m、h、d，最长 30 天 |
| `/a job 任务组ID [页码]` | 查看子任务进度和结果，每页 800 字符 |
| `/a job 任务组ID cancel`、`/a job 任务组ID retry` | 取消未完成的子任务，或只重试已结束任务组的失败项 |
| `/a stop [问题]` | 取消本聊天中的会话任务和队列，可立刻改问另一个问题 |
| `/a stop current` | 只中断主线本轮，保留队列、旁支和独立后台任务。已经在发送的回答会发完 |
| `/a fork 问题` | 复制已完成的上下文并附上主线进度快照，回复摘要会同步给主线 |
| `/a takeover 问题` | 新分支接管主线，旧任务继续，结束后同步摘要 |
| `/a queue 问题` | 明确排在当前会话后面 |
| `/a last` | 重新显示当前会话最后一条保留的回答，可用于取回旧分支结果 |
| `/a model`、`/a model switch 名称` | 查看或切换当前会话的模型。新会话继承模型，切回旧会话恢复其选择 |
| `/a model remote [页码]` | 主人私聊和终端可查询[服务端模型列表](https://developers.openai.com/api/reference/resources/models/methods/list)，不会放宽本地模型白名单 |
| `/a bubbles [smart 或 short 或 plain 或 reset]` | 查看或切换当前聊天的分段方式，reset 恢复配置默认值 |
| `/a remember 内容` | 私聊保存一条跨会话笔记，最多 320 字符、100 条 |
| `/a memory [关键词]` | 列出或搜索笔记。用 `/a memory page 2` 翻页 |
| `/a forget 编号` | 删除自己的笔记。`/a forget all confirm` 清空全部私聊笔记 |
| `/a profile` | 查看本人在当前聊天的画像和自述来源。群内回复公开可见 |
| `/a profile forget #编号` | 移除本人画像中来自该条消息的自述，保留历史 |
| `/a profile clear confirm` | 单独清除本人的当前画像，后续发言重新积累 |
| `/a clear confirm` | 清除本人在当前聊天的会话、归档、画像、摘要、任务记录、私聊笔记和模型选择，保留手写的 Markdown 文件 |

`new` 和切换会话会停止当前聊天未完成的会话任务。想保留旧主线，请用 `takeover`。命令、历史和任务按 **AppID × 群或私聊 × 发送者** 分开，群成员无法操作另一位成员的会话。群内输出对群成员可见。

长任务默认每 30 秒提示一次当前阶段。`[chat].progress_seconds = 0` 可关闭。可选的 `[qq].typing_seconds` 在私聊开始时显示输入状态，默认关闭，最长 60 秒。两种提示共用被动回复额度，合计最多两次，并为最终回答至少保留一次。进度提示不写入聊天历史。任务记录仅保存会话标识、主线或分支类型、结果状态与耗时。

`/a fork 进展如何` 可参考主任务的问题、阶段、耗时和排队数。`/a status` 和分支快照显示最近 6 次阶段变化，时间从本轮开始计算。只记录阶段名称，不记录工具参数、返回正文或未完成的答案。`[openai].side_model` 可指定旁支模型。`[chat].notify_takeover` 默认关闭，打开后旧任务完成时还会向原消息回复结果。默认静默时，可通过 `/a jobs` 查看旧会话 ID，在任务完成后切换回去用 `/a last` 查看全文。

同步摘要只发给同一聊天的对应主线，最多保留 5 条、有效期 30 分钟。主线成功使用后清除，`history_turns` 或 `history_chars` 设为 0 时不保存同步摘要。`/a stop 新问题` 会把被中断任务的进度带给新一轮。

### 忙碌时的追问

连续消息按最后一条的内容决定等待时间。默认纯媒体等 1800 毫秒，补发说明后改等 900 毫秒。群里的文字和纯媒体每次等待分别受 `group_text_debounce_ms` 和 `group_media_debounce_ms` 限制，默认上限为 1200 和 2500 毫秒。整批仍受 `max_debounce_ms` 和群上限约束。当前群聊和单聊事件没有对方实时打字、录音或停止输入的通知。

普通追问按顺序排队。相邻的等待消息在 `[chat].queue_merge_ms` 内可合并，默认 1500 毫秒，设为 0 可禁用。显式 `/a queue` 始终独立。引用不同消息或超过文字、引用和附件限额时分开处理。合并保留原引用，回答发给最后一条消息。

启用 `[openai].router_model` 后，分类请求只发送同一人的两条消息摘要、引用摘录、场景、阶段和耗时。分类有独立的并发名额，默认超时 `router_timeout_seconds = 5`。超时、分类失败或自动分支满额时转回排队。如果前一轮已经完成，立即取消分类并继续处理追问。

分类开启后，本轮开始的前 35 秒内，明确以“补充”“改成”等开头的文字可直接合并重发，可能产生额外推理费用。已发进度、已开始工具调用、出现流式正文或含附件时跳过快速合并。`[chat].fast_followup_seconds = 0` 可关闭这条规则。

分类默认使用主服务。若另有分类服务，请同时设置 `OPENAI_ROUTER_BASE_URL` 和 `OPENAI_ROUTER_API_KEY`。可单独指定 `OPENAI_ROUTER_MODEL` 和 `OPENAI_ROUTER_PROTOCOL`。请确认该服务可以接收上述聊天摘录。

### 独立后台任务

在主人私聊或终端发送 `/a bg 设计一次排练的流程 || 列出场地检查清单`，会收到 12 位任务组 ID。每组支持 1 至 4 项文字任务，按 `||` 分隔。每项都单独调用模型，在执行时读取原会话的历史、摘要和当时可见的笔记，留给主线的一次性消息仍由主线领取。可用 `/a job 任务组ID` 查看结果。`new`、切换和 `stop` 不影响这些任务。`/a clear confirm` 会连同任务及结果一起清除。

`[background]` 默认允许每位主人保留 6 组待办，后台并发数为 2，与前台分开。任务原文和结果保存在本地 SQLite，独立于会话历史开关，完成后默认保留 7 天。设 `enabled = false` 可停用。进程重启后仅领取当前仍获授权的任务。异常退出的任务在 90 秒租约失效后可再执行一次，可能增加模型费用。执行中的取消无法撤回模型服务已经收到的请求。

### 自动唤醒

任务组结束并且前台空闲后，Kasumi 把各项结果的限长摘录交回原会话。开启对话历史时，摘录保留至下一次成功回答，最长 24 小时。汇总本身不额外调用模型。延时任务和外部任务会等待前台空闲才开始。

任务确认使用第 1 个回复序号，完成报告使用第 2 个。为 [QQ 私聊的被动回复窗口](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_users_user_openid_messages.post.html) 预留传输时间，登记 3500 秒后或没有原消息时默认只保存结果。若已获主动消息权限，可显式开启 `[background].active_notifications`。`notify = false` 可关闭所有任务完成通知。不确定是否送达时不自动重发，`/a job 任务组ID` 可查看通知状态和结果。

外部脚本可在同一私有目录下执行 `uv run kasumi wake --user 主人OpenID --after 10m "检查刚才方案的遗漏"`。省略 `--after` 即可立即入队，省略 `--user` 会写入本地终端的队列。这个命令只写 SQLite，不连接服务。请让对应的 `run` 或交互式 `chat` 进程保持运行，重启也会恢复到期任务。启动命令中的文字可能进入 shell 历史，请勿传入密钥。

### 按聊天授权的工具

工具默认没有可用目标。以下片段可追加到私有配置，`music` 是模型看到的仓库别名。

```toml
[tools.repositories.music]
path = "/srv/public/music"
name = "公开乐谱"
description = "已发布的编曲与曲目说明"
owner = true
users = []
groups = ["允许查询该仓库的群OpenID"]
group_name_keywords = []
allow_all_guests = false
auto_pull_secs = 0
```

主人私聊和终端受 `owner` 控制，普通私聊由 `users` 授权，群由 `groups` 授权。主人在群中也按群权限访问。`name` 和 `description` 会随已授权别名发给模型。两个可选范围独立生效，默认都关闭。

- `group_name_keywords = ["Live", "排练"]` 允许同时包含全部关键词的群访问。仅在已开启 `[management].profile_groups` 的纳管群中，按最近 60 秒内从 QQ 接口查到的群名匹配，忽略大小写。群名可更改，私有仓库建议只按固定 OpenID 授权。
- `allow_all_guests = true` 向通过 `[access]` 准入的所有访客私聊和群开放该仓库。仅用于公开内容。

仓库需为管理员信任的本地 Git 工作区，容器内要挂载包含 `.git` 的目录。可让机器人按深度列目录、按文件名查找、按起始行和行数读取、在指定目录按文字或有限正则检索、按路径查看提交和跟踪文件状态。默认显示最近 10 条提交。正文只取 `HEAD` 中不超过 512 KB 的普通文件，单次检索最多 1500 份、8 MB。读取时跳过隐藏路径、软链接和常见敏感文件。**请只授权可向该范围内所有人和模型提供的仓库**，文件名和内容过滤无法保证识别所有敏感资料。使用单独的公开副本可避免意外暴露内部提交信息。

`auto_pull_secs = 0` 时只读本地版本。若要按间隔更新，给**可信、可写、独立克隆的公开副本**设置正数，例如 `300`。下次获准的查询才触发检查。同步只取当前分支配置的上游，支持无凭据的 HTTPS 或本地绝对路径，禁用 Git 钩子和交互。取回前后都检查工作区，只有分支未变、无改动、无未跟踪文件且能快进时才更新。同步失败、分支分叉或锁被占用时使用本地提交。`.git/kasumi-sync` 保存互斥锁和上次尝试状态，重启后仍遵守间隔。普通开发工作区、只读挂载和 Git 工作树建议保留默认值。

前台和独立后台任务均可使用 [OpenAI 函数调用](https://developers.openai.com/api/docs/guides/function-calling)。`[tools]` 默认每次回答最多 4 轮、6 次本地工具调用，每次最多返回 4000 字符，单次工具超时 10 秒，整轮仍受模型超时限制。多轮调用会产生额外模型用量。工具返回值不单独写入历史，回答可能引用这些内容。模型不能指定远端、分支、命令或提交修改。

网页和哔哩哔哩工具使用同样的 `owner`、`users` 和 `groups` 授权方式。示例只向主人和本地终端开放。

```toml
[tools.pages]
hosts = ["docs.example.org"]

[tools.bilibili]
executable = "/usr/local/bin/bili"
audio_ids = []
```

网页阅读仅提供用户本轮正文中明确给出的 HTTPS 地址。域名必须完全匹配，不接受用户信息、查询串或片段，不跟随跳转。每轮最多提供 4 个链接，只下载公开地址返回的有限文本内容，每页最多 1 MB，不执行脚本。

哔哩哔哩工具需要自行安装与 [Madoka 所用命令](https://github.com/majmadoka/madoka/blob/53396f5f51548194d1556d1c2d426571da8b8057/scripts/core/biliscope) 兼容的 `bili`。支持公开视频信息、字幕、评论、站内摘要、相关视频、搜索、用户与投稿、热门及排行。仅允许固定子命令，视频号、UID 或搜索词必须出自本次提问。没有账号登录或写入站点操作。外部程序会在临时目录中运行，请使用可信的可执行文件。临时目录和精简环境变量不能替代操作系统隔离。

如果拥有下载及转写权限，可将具体 BV 号加入 `audio_ids`，并设置 `[openai].transcription_model`。仅当 `owner = true` 且主人私聊或终端在本轮提及已登记的 BV 号和“转写”等关键词时，才提供音频工具。每轮最多一次，先核对视频号和时长，超过 20 分钟或时长未知时跳过下载。下载后检查文件类型和大小，最多向转写服务提交 24 MB。文件在临时目录处理，聊天只返回文字。该功能会额外产生转写费用。耗时较长时可调整 `[tools].timeout_seconds` 和 `[openai].timeout_seconds`。

### 长期归档与个人画像

在启动目录的 `kasumi.toml` 中设置以下选项，运行 `uv run kasumi --check` 核对，重启后生效。模板默认关闭归档和画像。启用前请告知相关聊天对象画像的使用范围，并限制数据库和备份的读取权限。

```toml
[history]
record_all = true
profiles = true
share_profiles = true # 开启画像时默认生效，设为 false 可按群和私聊分开
```

**收录范围**　保存此 AppID 实际收到、通过 `[access]` 的私聊、群 @ 和全量推送里的普通发言。保留合并前的各条正文、引用摘要、附件清单、发言者和时间，也记录超长、限流、未回复的来信。发送端按 QQ 回执逐个保存实际发出的气泡，流式回复在最后一片确认后合为一条。未推送的旧消息无法补录，打开本地选项也不能改变 QQ 平台的接收模式。

**留存与检索**　长期记录不按天数、条数或 900 字截断。链接替换为标记，附件原件、临时地址、原始帧和密钥配置不入库。无法解析的附件保留占位。管理、笔记等操作保留命令类别，跳过参数和结果正文，清除确认不重新建档。命令记录不参加搜索。私聊可用 `/a history 关键词`，长记录用 `/a history show 123 page=2`。群成员检索、模型检索和共享群上下文仍需分别授权。关闭归档会停止新增长期记录，如需移除旧记录，请先执行清除命令。长期数据会增加磁盘和备份占用。

**个人画像**　`profiles` 依赖 `record_all`。开启后，Kasumi 默认会在不同群和私聊中认出同一个人。比如你在私聊说「叫我小夏」，换到群里 @ 她，她也可以叫你小夏。你在群里说「以后叫我阿秋」，下次私聊会优先用阿秋。无需发送查询命令，也无需开放群历史检索。已有画像从下次启动起自动参与。

**如何认人**　只在[同一个机器人 AppID](https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/api-call-guide.html#唯一身份机制) 内匹配相同的发言者 OpenID。如果不同聊天中的 OpenID 不同，只有[单聊](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/c2c_message_create.html)或[群聊](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/group_at_message_create.html)发言事件提供一致的 `author.union_openid` 时才关联。保存的是带 AppID 的摘要。标识冲突时只用当前聊天的画像，不按昵称、头像、群名片、自称或被引用的人猜测身份。

**回答时共享的内容**　开启 `[memory].enabled` 后，前后台回答都可获得熟悉提示和最多 240 字的称呼、回答风格、兴趣及常聊话题。私聊偏好可能体现在公开群回复中。设 `[history].share_profiles = false` 可关闭跨聊天共享。聊天原文、私聊笔记、群名片、群角色、历史查询和工具权限仍按原范围处理。未 @ 的普通发言仅因归档不会触发下载、联网或模型调用。

**查看和纠正**　发言统计和自述来源按原聊天保留。只从发言者本人的正文识别自述，引用、转发、模型回复和操作命令不作为自述。规则可能误判。在原聊天中用 `/a profile` 查看来源，`/a profile forget #编号` 移除该条自述，`/a profile clear confirm` 清除该处的画像。该来源将退出共享，其他聊天仍保留各自记录。删除画像不会修改历史或已进入会话窗口的内容。群内查询只展示本群资料。

### QQ 管理

`[management]` 默认关闭。设 `enabled = true` 并配置 `groups` 后，可在主人私聊中发送 `/a qq` 查看帮助。此处的 `groups` 是单独的管理名单，空列表表示不管理任何群。管理命令不交给模型。

当前消息的昵称、群名片和群内角色可以作为聊天背景提供给模型，不影响权限。需要自动补全时，在 `[management]` 开启 `profile_private = true` 或在 `profile_groups` 列出已纳管的群。前者仅在缺少私聊昵称时查询[好友资料](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_users_user_openid_info.get.html)，后者可查询[群名](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_info.get.html)和缺少的[成员昵称](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_members_member_openid.get.html)。接口需要相应权限。资料按群和私聊隔离，仅在内存中缓存，24 小时后按需刷新，查询失败时最多沿用到 48 小时。普通旁听消息不触发额外查询。

| 接在 `/a qq` 后的命令 | 功能 |
| --- | --- |
| `contacts`、`groups` 后接关键词和 `page=页码`，`events [页码]` | 在本地收到或查过的用户、群资料中按名称或 OpenID 检索。纯数字关键词写成 `q=123`。关系事件含添加、移除和推送开关变化 |
| `user 用户ID`、`group 群ID`、`bot 群ID` | 向 QQ 查询用户、群资料和机器人在群内的角色及接收设置 |
| `members 群ID [页码] [段号]`、`member 群ID 成员ID` | 按游标分页查询群成员，单段最多 6 人。查询具体成员可查看角色和入群时间 |
| `members 群ID 关键词 [page=页码]` | 按昵称、已见群名片、角色或成员 OpenID 搜索。每次最多新增 5 个平台页，按提示重复查询可继续。成员页在内存中复用 120 秒 |
| `requests [页码]`、`resolve 请求ID` | 列出、办结访客登记的请求 |
| `send user 用户ID 正文`、`send group 群ID 正文` | 只向 `send_users` 或 `send_groups` 明确列出的目标主动发文字，需平台授权。群还必须在管理名单中 |
| `send-image group 群ID 乐队/合照.png`、`send-image user 用户ID 乐队/合照.png` | 发送单张图片，要求发送者和目标同时获准使用该目录。上传失败不会再发文字 |
| `send group 群ID reply=last 明天见` | 引用该目标最近一条已观察的非命令来信。可将 `last` 换为 QQ 消息 ID 或引用索引，文字和图片均可用。仅匹配内存中同一聊天一小时内可引用的消息，最多 2048 个查找键 |
| `sent`、`recall 消息ID` | 列出或撤回本应用两分钟内有本地发送记录的机器人消息。不会撤回其他成员的消息 |

主动发送前同时检查本地拒收记录和平台的 [好友推送开关](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_users_user_openid_info.get.html) 或 [群推送开关](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_bot_state.get.html)。无法确认允许时不发送。按 [单聊](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_users_user_openid_messages.post.html) 和 [群聊](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_messages.post.html) 分别限制每分钟 30 条，单聊另限每秒 5 条。同一目标每分钟最多 20 条、滚动 24 小时最多 1000 条。按发送尝试计数，跨重启保留目标和时间。平台可能另有限制。[原生表情表态](https://bot.q.qq.com/wiki/develop/api-v2/server-inter/message/trans/emoji.html)只适用于频道，群聊和私聊不调用该接口。

`member_query_groups` 可列出允许群成员用 `/a members [关键词]` 查本群名单的纳管群。不会显示完整成员 OpenID。此功能依赖 QQ [群成员列表](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_members.get.html)权限。只有再加入 `member_tool_groups` 的群才会向模型开放只读的 `qq_members` 查询，命中的昵称和角色会交给模型。两项默认都关闭。管理启用后，通讯录中的私聊昵称、手动查询的群名与人数按 `keep_days` 保留，不存头像或跨应用标识。

`owner_alerts` 仅可填入 `[access].owners` 中的用户。默认为空。配置后会尝试主动通知关系变化和访客请求，发送前检查推送开关。`first_contact = true` 可单独开启首次私聊提示，默认只显示 OpenID。`preview_chars` 可加入最多 60 字私聊预览，启用前请告知聊天对象。命令内容不进入预览。

如有固定的自动问候文本，可填入 `[management].auto_greetings`，默认空列表。另可设 `system_greetings = true` 识别常见的系统问候，例如“我通过了你的朋友验证请求，现在我们可以开始聊天了”。“我是来自群……”的固定介绍还需匹配群场景。[添加好友事件](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/friend_add.html)后的 120 秒内，只检查访客第一条私聊是否完整匹配。命令、引用、附件和主人消息照常处理。窗口重启后保留，按时间排除迟到的旧消息。仅记录来源类别，不读取分享回调参数作为验证附言。

`requests = true` 允许访客在已准入的私聊或纳管群发送 `/a request 内容`，把文字和当前聊天标识提交给主人。最长 240 字，24 小时内最多 3 条，相同文字去重。事件和请求默认保留 30 天，关系状态会保留用于判断拒收。QQ 管理接口还受 [官方平台权限和频控](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_members.get.html) 约束。

#### 可选的本地历史搜索

主人还可在私聊使用 `/a qq profile 群ID 成员ID` 查看已纳管群内成员的本群画像。此命令要求 QQ 管理和个人画像均已开启，不能跨群或读取对方私聊画像。

归档和对话记忆分别配置。`[management]` 下的 `archive_private`、`archive_groups`、`member_history_groups` 均默认关闭或为空。启用前请告知相应聊天对象。`archive_private = true` 允许各自检索本人的私聊。`archive_groups` 指定纳管群，主人可在私聊用 `/a qq history 群ID 关键词` 检索。只有列入 `member_history_groups` 的群才允许成员在群中检索本群记录，结果所有群成员可见。未开启全量长期归档时，收录未 @ 的普通发言还需平台开通全量接收权限并配置 `[qq].full_groups`。归档不依赖 `group_context`。

要让模型通过 `qq_history` 查询当前聊天，还需配置 `history_tool_groups`（已开放群内检索的群）或 `history_tool_private = true`（已开启私聊归档）。查询结果会发给模型。两项默认关闭，工具不能切换聊天、清除记录或重新下载附件。

| 命令 | 功能 |
| --- | --- |
| `/a history status` | 查看归档数量、保留天数和检索方式 |
| `/a history 排练 from=用户OpenID after=2026-12-01 before=2027-01-01 page=2` | 按关键词、发言人和本地日期检索，含起始时间，不含截止时间。也可写 `after=2026-12-01T18:00+08:00`。机器人发言用 `from=bot`，昵称片段用 `name=小香` |
| `/a history recent order=asc limit=5` | 按事件时间正序查看，默认倒序，每页 1 至 10 条。用 `before=#42` 或 `after=#42` 从当前聊天的一条记录向前或向后查，不含该条记录 |
| `/a history regex 第[一二]场 context=1` | 有限正则检索，限 100 字，禁用花括号、扩展分组和反向引用。正则和普通检索都可用 `context=0` 至 `5` 取前后文。每页连同上下文最多 11 条，相邻命中去重 |
| `/a history show 编号`、`/a history around 编号` | 查看该条记录和能匹配的引用，或查看前后各两条。可用 `id=消息ID` 或 `idx=引用索引` 替代编号，也可引用原消息后直接发送 `/a history show` |
| `/a history files 文件名`、`/a read 编号 问题` | 单独检索附件清单，在临时链接仍有效时提问。可用 `/a read name=排练.txt 概括` 精确匹配不含空格的唯一文件名 |
| `/a read quoted file=2 概括` | 引用原消息并读取第 2 份附件。也可用本地编号、`id=` 或 `idx=` 代替 `quoted`。附件序号见 `history show` |
| `/a history clear confirm` | 清除当前聊天中自己的归档和相应回答。主人可用 `/a qq history 群ID clear confirm` 清除整群归档 |

未开启 `[history].record_all` 时，仅归档实际收到的非命令正文、内嵌消息摘要、支持识别的附件清单和成功发出的模型回答。正文截取前 900 字并替换链接，每个范围默认最多 5000 条，按 `keep_days` 清理。两种模式均用摘要匹配 [QQ 消息 ID 和引用索引](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/group_message_create.html)，旧记录仍可用本地编号。有 SQLite FTS5 trigram 时使用全文索引，短词或不支持时使用字面匹配。清除历史会一并清除相应范围内的画像。

附件清单每条最多 12 个可识别项目。长期归档还会保留未解析附件的名称或占位，不给它们分配重读序号。只有允许当前聊天查询时才缓存可读附件链接，最多 256 条、10 分钟，重启即失效。`/a read` 将按当前聊天的媒体权限读取并调用模型，下载前复核记录仍有效。转发中的文档需要指定附件，重读每轮最多 3 个文件，图片遵守 `max_images`。不支持的格式、过期的链接或跨聊天的请求不会下载。

#### 入群申请

需机器人在目标群担任管理员，且应用具备 [入群申请事件](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/group_join_request.html) 和 [审批接口](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_approval_join_request_member_openid.post.html) 权限。在已有 `[management]` 段配置 `enabled = true`，将同一群 OpenID 放入 `groups` 和 `review_groups`，重启后才会额外订阅 `GROUP_MEMBER_EVENT`。未配置规则时全部留给人工处理。

1. `/a qq pending 群ID [页码]` 列出本地待办和 12 位申请编号。`/a qq sync 群ID` 从 QQ [分页补查](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_join_request_list.get.html)。默认每 300 秒补查一次，`sync_seconds = 0` 可关闭定时补查。
2. `/a qq review 申请编号` 查看申请人、邀请人、验证内容和平台提示。`/a qq hold 申请编号` 停止自动处理。
3. `/a qq approve 申请编号` 或 `/a qq decline 申请编号 [理由]` 复核并提交决定。审批超时会转为“待确认”，请先核实平台结果。若确认仍需操作，先用 `hold` 转为人工再处理。

可选的 `[[management.join_rules]]` 见配置模板。按顺序使用首条匹配规则，只判断申请人的验证文字或问答中的回答。`match` 可选 `all`、`any`、`exact`，依次表示包含全部关键词、包含任一关键词或整条回答等于某个关键词。`action` 可选 `hold`、`approve`、`decline`。规则也适用于补查到的存量申请，配置前请检查现有待办。`delay_seconds` 默认为 60，后台每 10 秒检查到期项。执行前再次核对平台列表、申请人、申请 ID 和规则。机器人账号、风险提示、答案不全或规则发生变化的申请留待人工处理。审批状态在本地持久化，已结申请按 `keep_days` 清理，未决申请保留至办结。验证内容不会交给模型。

### 香澄和主人

默认语气参考[《BanG Dream!》的户山香澄](https://bang-dream.com/artist/poppinparty/toyama-kasumi/)。她会跟着朋友分享喜悦，也会在对方疲惫时安静陪伴。内置的[角色说明](src/kasumi/templates/KASUMI.md)与默认的私聊、公开人格配合使用。如果自定义了私有目录内的 `SOUL.md` 或 `SOUL_LIGHT.md`，对应场景以你写的人格为准。

私聊发送 `/a id`，把返回的用户 OpenID 填到当前生效配置的 `[access]` 段，如 `owners = ["你的用户OpenID"]`，重启后再私聊 `/a id` 确认身份。主人名单默认是空的。只填写你确认的账号，不会根据首位联系人、昵称、群职务或聊天里的自称认主。

在主人私聊中，香澄知道对方是主人。群里发言者的 OpenID 与配置匹配，或共享画像能通过 QQ 关联到主人的私聊身份时，她也能认出对方，仍使用公开人格和群权限。给模型的身份提示不含主人名单，且要求在群里保密。主人笔记、主人专属工具和管理权限仍限于主人私聊或本地终端各自支持的范围。

### 智能气泡

日常私聊以一两句、60 字以内为目标，群聊约 40 字以内，`short` 模式约 24 字以内。这些是给模型的建议，写代码、创作和详细讲解可以展开。`smart` 会把能放进一条消息的短碎片（合计不超过 100 字）收成私聊最多两条、群聊一条，保留图片和表情的顺序。

默认 `smart` 在较长的回答里按句意拆分，`short` 偏好一条一句，`plain` 只遵循显式分段和长度限制。用户选择按 AppID、群和发送者保存。`[chat].bubble_style` 设置默认模式，`short_bubble_users` 可列出默认使用短句的 OpenID，`bubble_delay_ms` 控制多条消息之间的基础等待时间，0 表示立即发送。

断句尽量保留括号和网址，超过单条长度的网址会用提示替代。回复额度不足时会合并段落，优先保留文字，超出剩余额度的部分给出截断提示。

### QQ 原生 Markdown

默认开启 `[qq].markdown = true`。[单聊](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_users_user_openid_messages.post.html)和[群聊](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_messages.post.html)的聊天回复使用 QQ 的[自定义 Markdown](https://bot.q.qq.com/wiki/develop/api-v2/server-inter/message/type/markdown.html)，发送 `msg_type = 2` 和 `markdown.content`，不需要填写模板 ID。闲聊保持自然，讲解时才按需使用加粗、标题、列表、引用和普通 HTTP(S) 链接。可在当前生效的配置中把 `markdown` 设为 `false` 恢复纯文本。

文字示例块会转为引用，行内代码用「」标出，普通方括号和比较符号按字面显示。正文和程序代码混排时尽量只将源码段作为纯文本发送，保留缩进和运算符。若剩余气泡数容不下分段，会合并为纯文本。模型输出不会直接生成 QQ 提及、客户端操作或外链图片。表情和本地图片仍走原有上传流程。命令提示、管理结果、进度和主动推送保留纯文字，`/a last` 按当前设置重新排版上次的回答。

平台明确拒绝 Markdown 格式或权限时，只给对应气泡补发一次纯文本，沿用原消息 ID、序号和引用。若仅私聊流式接口不可用，首片未发送时仍可改用常规 Markdown。遇到内容审核、限流、超时或送达情况不明时不自动补发。终端会标注纯文本原因和已识别的 Markdown 拒绝码，不打印正文。

### 群聊上下文和引用

默认只响应直接 @ 香澄的群消息，不同成员独立持有会话。QQ 设为[仅接收群 @](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/group_at_message_create.html)或[接收所有群消息](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/group_message_create.html)时都能使用，`full_groups` 可留空。全量模式下，Kasumi 根据本条消息的 `mentions[].is_you` 识别直接 @。@全体成员、手打机器人名字或引用里出现的 @ 都不算直接 @。

如果只 @ 了香澄，等消息合并窗口结束就会在本地应一声，不调用模型。窗口内又收到同一成员的问题时，只回答问题。没有收到事件、触发限流或只有无法读取的附件时不会自动问候。

若需要跨成员接话，在现有 `[chat]` 段填写 `group_context = { "群OpenID" = 12 }`。Kasumi 会在内存中为该群保留近期公开发言和回复，默认有效期 30 分钟，下一轮最多补入 12 条、2000 字符。模型请求成功后才推进读取位置。不会共享私聊笔记、命令参数、附件地址或模型指令。启用前应告知群成员，相关发言会随问题传给模型。

若要把未 @ 的普通群消息也纳入上下文，需在 QQ 开通全量接收，并在 `[qq]` 设置 `full_groups = ["群OpenID"]`。仅当该群也启用上下文时，普通发言才进入缓存。长期归档可独立收录这些发言。普通发言不调用模型。回复缓存中可识别的机器人消息时可唤起，`[chat].reply_to_bot = false` 可关闭此行为。群命令仍需 @。

`uv run kasumi --check` 和启动日志会显示已配置群上下文的群数，以及其中也列入 `full_groups` 的群数。该数字反映本机配置，实际接收范围以 QQ 推送为准。缓存只保留启动后收到的消息，不从长期归档补载。网页搜索的 `web_search_groups` 独立配置。

`[qq].quote_replies = true` 会在首个气泡引用当前消息。模型可选择引用原文、本条或不显示引用。原文优先取事件自带内容，也可按 QQ 的消息索引在同一群的共享缓存或同一私聊近期消息中回溯最多三层。私聊回查需要开启对话历史，索引缓存在内存，时限沿用 `group_context_seconds`。转发、分享卡片和语音转写当作背景资料处理。

**长引用与转发**　QQ 随事件提供正文时，Kasumi 按原顺序展开 `msg_elements`，同一索引只读一次。引用、并行消息和聊天记录的正文完整送入本轮请求，附加说明和连续消息合并时也保留末尾。可对照同一编号的 `引用解析` 和 `模型输入`。前者显示 QQ 提供的文字及整理后的字符数，后者显示本轮文本、其中的引用和额外背景的字符数。节点标签、表情和附件标记会改变长度。`截断=False` 只说明本地解析未裁剪，无法确认 QQ 是否推送了全部内容。

实际输入额度由所选模型校验。人格、历史、工具及媒体也占用上下文，字符数不能直接换算成 Token。超出窗口时会提示上下文过长，建议分段转发或用 `/a new` 减少历史。大型转发可能增加等待时间和费用。直接发来的普通正文仍受 `[chat].input_chars` 限制，默认 8000 字符。历史留存、群聊近期发言、文档摘录和回复气泡各有独立上限。

QQ 只给索引时，在同一聊天的近期缓存中查找原文。显式引用可取长正文，普通群聊背景每条仍只取 400 字符。用于回溯的长文本在内存中共用 16 MiB 额度，按时间淘汰，不跨群或私聊。只剩摘要时，日志显示 `引用回溯 … 仅摘要=True`。重启后内存缓存清空，需要重新发送包含原文的消息。

单条 WebSocket 事件最多 8 MiB，嵌套最多深入 16 层，含根节点共 4096 个节点。超过结构限制会记录警告并标明材料不完整。ARK 卡片只提取标题、描述、标签、来源、名片昵称、位置等可见字段，跳转地址去除查询参数和片段，不自动打开链接、下载卡片预览或执行卡片内的命令。

按 `mentions` 解析成员、机器人和全体成员，提及只在外层判断是否唤起。文字里实际出现 `<emoji:编号>` 时，按 QQ [系统表情表](https://bot.q.qq.com/wiki/develop/api-v2/openapi/emoji/model.html)标注含义，未知编号保留，Unicode 表情原样传递。QQ [内嵌格式](https://bot.q.qq.com/wiki/develop/api-v2/server-inter/channel/message/format.html)文档属于频道，群聊和单聊未保证下发此标记或超级表情详情。机器人复述群发标签时只发送普通文字。

群内同一成员短时间内重复发送相同文字时，默认允许 3 次，随后暂停回应这种重复内容 15 秒，连续重发时延长到 60 秒。可用 `[chat].group_repeat_limit = 0` 关闭。群内连续消息合并额外受 `group_max_debounce_ms` 限制，默认 3 秒。

已开启全量接收的群中，若同一人一分钟内连续引用机器人且没有 @，从第 3 次起提示模型简短收尾并取消可见引用。第 5 次起暂停这种自动唤起。其他成员插话、改为回复群友或直接 @ 后重新计数。

## 配置和私人数据

`uv run kasumi init` 只补齐缺少的模板。默认目录为 `~/.kasumi`，可用 `KASUMI_HOME` 修改。配置查找顺序为 `--config 路径`、`KASUMI_CONFIG`、启动目录的 `kasumi.toml`、私有目录的 `kasumi.toml`，全部缺省时使用内置默认值。进程变量优先于启动目录的 `.env`，二者覆盖对应的 TOML 选项。修改配置后重启，修改人格、记忆和表情后下一轮生效。

| 文件 | 用途 |
| --- | --- |
| [kasumi.toml 模板](src/kasumi/templates/kasumi.toml) | 模型、权限、合并延迟、并发、图片和 PDF 设置 |
| [SOUL.md](src/kasumi/templates/SOUL.md) | 主人私聊和本地终端人格 |
| [SOUL_LIGHT.md](src/kasumi/templates/SOUL_LIGHT.md) | 普通私聊和全部群聊人格 |
| `memory/<AppID>/<用户OpenID>.md` | 只在对应账号的私聊中读取，最多 4000 字符。终端使用 `memory/terminal/local.md` |
| `memory/<AppID>/<用户OpenID>/*.md` | 按问题检索这位用户的个人资料，仅对应私聊可用 |
| `memory/owner/*.md` | 仅主人私聊和终端可检索的资料 |
| `memory/shared/*.md` | **所有获准私聊和群都可检索**，只放可公开的资料 |
| `stickers/smile.png` | 可公开发送的 PNG、JPEG、WebP 或 GIF 表情，每个不超过 4 MB。模型可用 `[sticker:smile]` 发送 |
| `state/kasumi.sqlite3` | 本地会话、模型选择、去重记录、已启用的历史和画像。可用 `KASUMI_STATE_DIR` 指定目录 |

表情库可离线管理，不需要 QQ 或 OpenAI 凭证。也可以直接将图片放入 `stickers/`，用不重复的文件名作为 ID。`manifest.json` 记录描述和启用状态。每轮按文件名加载最多 64 个可用 ID，模型只能选择库内表情。GIF 保留原文件上传，实际动效取决于 QQ 客户端。上传失败会改发文字。

```sh
uv run kasumi stickers add wave ./wave.gif --description "开心地挥手打招呼"
uv run kasumi stickers add concert ./concert.png --max-side 640
uv run kasumi stickers describe wave "打招呼或告别"
uv run kasumi stickers disable wave
uv run kasumi stickers enable wave
uv run kasumi stickers list
uv run kasumi stickers check
uv run kasumi stickers sync
```

`--max-side` 仅用于静态图，会校正方向、按比例缩小并以 WebP 加入表情库，保留输入文件。`sync` 校验图片和 ID 后生成 `stickers/catalogue.md`，方便人工浏览。`uv run kasumi stickers remove wave` 会移除标注，并将图片移到 `stickers/.removed/`，命令会打印保留路径。需要恢复时可以用 `add` 再次导入。

### 从指定目录发送图片

默认没有开放目录。每个目录和下级目录里的图片都可能发给获准的聊天，只指定专门的分享目录。容器中需将其只读挂载到对应路径。

```toml
[image_folders.club]
path = "/srv/kasumi/photos"
owner = true
users = []
groups = []
```

在获准的 QQ 聊天里用 `/a image` 查看目录别名，`/a image club/春天/海报.png` 直接发图，不调用模型。模型回复也可以包含 `[image:club/春天/海报.png]`，共享气泡条数上限。只将别名提供给模型，回复历史中的图片标记替换为 `[图片]`。兼容目录内绝对路径，建议使用别名，避免在聊天中暴露本机路径。用户和群独立授权，群内所有能使用机器人的成员均可使用该群获准的目录。

只读取普通 PNG、JPEG、WebP、GIF 文件，最多 20 MB、2400 万像素。拒绝越界、隐藏文件、符号链接和硬链接。在本地校正方向、移除元数据并转成不超过 4.9 MB 的 PNG 或 JPEG，再通过 QQ [单聊上传](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_users_user_openid_files.post.html)或[群聊上传](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_files.post.html)发送。此处动画只取首帧，动图可使用表情库。

### 聊天准入

主人管理权限限于私聊。主人还可在已准入的群内直接 @ Kasumi 请求重启。QQ 官方的 OpenID 是字符串，和个人 QQ 号码不同。示例中关闭群聊，只允许主人和指定好友私聊。请直接修改已有的 `[access]` 段。

```toml
[access]
owners = ["你的私聊OpenID"]
allowed_users = ["好友的私聊OpenID"]
allowed_groups = []
ignored_users = []
private = true
groups = false
```

`allowed_users` 只限制私聊。`allowed_groups` 只限制群，群内按成员分开对话。空白名单表示不限，`ignored_users` 优先。主人在群内使用公开人格。

### 用 QQ 重启

主人私聊发「请重启一下」，或在群里点选 @Kasumi 后发「香橙，重启一下吧」。引用消息时也可以在自己写的正文里提出重启。Kasumi 在本地匹配整句请求，只认当前发言人的 OpenID 和 `[access].owners`。未 @ 的群消息、被引用的原文、合并转发、附件、模型输出和画像关联都不能授权重启。群里的其他权限保持原样。

重启前会复核配置、主人和聊天准入，收到 QQ 对第一条提示的发送回执后才开始处理。检查或发送失败时继续运行。若要更换 AppID 或数据目录，请从终端停服后再启动。

- `up` 和 `up --detach` 会检查本地源码和当前 Git 分支的上游。工作区干净且可以快进时自动更新分支。若有本地改动、分支分叉或远端不可用，会保留本地版本。运行代码、模板、`pyproject.toml` 或 `uv.lock` 变化时自动构建、检查并原子升级，包含本机未提交的源码。源码不变时复用现有版本，保留上一版本用于回滚。请只在信任的源码和上游分支上使用这个功能。
- 独立的 `run` 沿用当前 Python 环境和启动参数重新加载配置，不执行 Git 同步或独立构建。

私聊或群聊的重启请求通过检查后，Kasumi 会先回复这句话。

> ⭐ 让星光在琴弦上歇一会儿吧。香橙去重启一下，帮我记住这一拍哦♪

如果从群内发起，重启成功后 Kasumi 会在原群接上刚才那一拍。

> ⭐ 星光落回琴弦，香橙重新上线啦！我们从刚才那一拍接着唱吧♪

这条提示使用原消息的第二次回复，不由模型生成。失败或回滚时会单独说明。私聊重启、普通断线重连和终端手动启动都不会发送群通知。

### 长期记忆

`/a remember 演出日期是六月十日` 会创建一条私聊笔记。换会话和重启后仍可使用，笔记与聊天历史分开存储。`/a forget` 仅删除指定笔记，已写入其他历史的文字仍按历史策略保留。私聊笔记命令不会调用模型。

每轮在本地按关键词和中文相邻字检索相关段落，优先匹配问题，剩余空间可放最近保存的个人偏好。每个资料目录最多读 32 份 Markdown，每份前 16000 字符。默认最多选 8 条、合计 2000 字符。超过对话窗口的旧问答会压缩成原会话内的简短摘录，默认另留 1200 字符。摘录会丢失细节，重要约定可显式记入笔记。

用 `[memory]` 的 `recall_chars` 和 `summary_chars` 调整两个预算，设为 0 分别关闭。`enabled = false` 关闭记忆读取、添加和自动摘要。`history_turns = 0` 不保留新问答和自动摘要，仍能使用显式保存的笔记。相关片段会随当前请求发送给模型。所有本地记录均为明文。

### 推理和回答长度

聊天里建议的字数和 API 的输出上限分开控制。`[openai].max_output_tokens` 默认是 1200。对[推理模型](https://developers.openai.com/api/docs/guides/reasoning)，推理 token 和可见正文共用这份预算，可能在写出第一句前就用完。不要为了缩短闲聊而压低这个上限。

使用 [GPT-6.3 Astra](https://developers.openai.com/api/docs/models/gpt-6.3-astra) 聊天时，可在当前生效的 `kasumi.toml` 内调整已有的 `[openai]` 段。下面的配置给生成留出更多空间，降低这个模型的推理强度。上限提高后，长回答可能消耗更多 token。

```toml
[openai]
max_output_tokens = 4096
reasoning_effort_by_model = { "gpt-6.3-astra" = "low" }
```

推理强度按模型名精确匹配，默认不传。Responses 使用 `reasoning.effort`，Chat Completions 使用 `reasoning_effort`，请只填写所用服务和模型支持的值。独立追问分类仍使用自己的 128 token 上限。`uv run kasumi --check` 可以离线查看默认回答模型的有效配置，修改后重启生效。

如果回答提前结束，可用 `/a jobs` 查看最近一轮的原因。只有明确的长度限制才提示“输出上限”。上下文过长时可用 `/a new` 另开会话，内容过滤、服务取消和其他失败会分别提示。未完成的回答不写入对话历史，也不会因耗尽输出 token 而自动重新请求模型。

本机日志中的 `limit` 是单次请求的上限，`output_tokens` 是已使用的输出 token 总数，`reasoning_tokens` 是其中用于推理的部分。服务没有提供的计数显示为 `-`。这条诊断日志只含固定原因和计数，不包含问题、回答或原始错误正文。

### OpenAI 与附件

- `[openai].stream = true` 启用[流式读取](https://developers.openai.com/api/docs/guides/streaming-responses)。默认只向聊天发送完整回答和阶段提示。`stream_idle_seconds` 默认 30 秒，可用 `stream_tool_idle_seconds` 单独设置托管网页检索和工具参数生成期间的空闲上限。`timeout_seconds` 默认 60 秒，覆盖整个模型请求、续读和工具轮次。
- 对等待较久的模型，可按准确名称设置 `stream_idle_by_model = { "gpt-5.4" = 50 }`。第一次、第二次续读分别允许初始空闲时长的 2 倍、4 倍。显式设置的工具空闲上限保持不变。整轮超时始终优先。
- 打开 `[qq].stream_private = true` 后，支持[流式单聊](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_users_user_openid_stream_messages.post.html)的应用可以在模型回答完成前显示首个气泡，`content_type` 随 `[qq].markdown` 选择 `markdown` 或 `text`。短答、群聊、含媒体的输入、自动引用、带工具或联网搜索的请求仍走普通回复。首次发送前遇到可能改变显示结果的控制标记会等待完整正文。首片明确拒绝 Markdown，或流式接口返回没有业务错误码的 HTTP 403、404 时，退回一次普通文本回复。已有分片送达或送达情况不明时不重发，取消或断流时会尝试结束该条消息。未完成的内容不写入对话历史，后续气泡沿用普通发送额度。
- `retry_transient` 默认 0，可设 1 或 2，仅在连接建立失败、早期 HTTP 5xx 或明确的临时限流时重试当前请求。已收到流式内容、额度耗尽或已执行的工具不会触发整轮重跑。
- `resume_attempts` 默认 0。若模型和服务支持 [Responses 后台模式](https://developers.openai.com/api/docs/guides/background)，可在 `protocol = "responses"` 且 `stream = true` 时设为 1 或 2。断流后只按本轮响应 ID 和事件序号续读，收到取消指令或达到总超时时尝试停止后台响应。进程退出后不保留续读位置。Chat Completions 不支持此选项。

- 默认用 [Responses API](https://developers.openai.com/api/docs/quickstart) 和 [gpt-5.4-mini](https://developers.openai.com/api/docs/models/gpt-5.4-mini)。可通过 `OPENAI_MODEL`、`OPENAI_BASE_URL`、`OPENAI_PROTOCOL` 覆盖，根地址通常以 `/v1` 结尾。仅支持 Chat Completions 的服务改用 `chat_completions`。不会自动跨接口重试。
- `[openai].models` 是允许切换的附加模型列表。默认关掉自动意图分类，忙碌时按顺序排队。设置 `router_model` 会对忙碌时的跟进消息额外请求一次分类。

### 按需联网

使用支持 [OpenAI 网页搜索](https://developers.openai.com/api/docs/guides/tools-web-search) 的 Responses 模型。在现有 `[openai]` 段按需设置以下选项。

```toml
web_search = true
web_search_groups = ["GROUP_OPENID"] # 替换为实际群 OpenID
web_search_terminal = false
```

总开关默认关闭。打开后主人私聊可以搜索，`web_search_groups` 中各群获准聊天的成员也能使用。群列表默认为空。终端开关默认开启，受总开关约束。以上示例只允许主人私聊和指定群搜索，保留原有的群准入和 @ 要求。请填写群 OpenID，新增群需另外列入。共享个人画像不会改变联网范围。

可直接问「帮我查一下今天的官方公告，附上来源」。模型按需决定是否检索，闲聊和改写无需强制搜索。搜索可能产生额外费用，避免发送需要保密的查询。QQ Markdown 支持显示行内来源链接，纯文本保留来源网址。`web_search_calls` 是本轮模型返回的网页工具调用条数，不等同于计费次数。日志不输出搜索词、结果或来源地址。

### 图片和附件

- 默认接收 QQ 图片，使用配置中允许的 HTTPS 主机下载 PNG、JPEG、WebP，每轮最多 3 张、单张最多 4 MB。可设 `[qq].images = false`。引用与嵌套转发里的文字只作为聊天上下文。
- 图片下载每次最多 12 秒。连接或读取超时、连接中断以及 HTTP 408、500、502、503、504 时，仅对失败的图片再试一次。超出大小限制、未知格式、权限拒绝和重定向直接停止。日志按消息编号和图片序号显示原因、尝试次数和耗时，不打印临时地址。看到「图片下载恢复」后，可在同一编号的「模型输入」核对实际附图数量。
- 引用图片时，Kasumi 读取 QQ 随事件提供的图片附件，也能识别引用或转发节点里单独成行的「[附件1] 类型:图片 … URL:…」记录。后一种只接受 QQ 多媒体下载地址，普通文字里的链接不会触发看图。读取时沿用图片主机、大小和张数限制，临时地址不会写入模型对话历史。日志中的「读取图片」会显示收到和成功读取的张数。只有引用编号、没有可用地址或链接过期时，请将原图直接发给机器人。
- 同时列入 `full_groups` 和 `group_context` 的群可在重试时使用同群原图地址。Kasumi 只在内存中暂存最近直接发来的图片地址，最多 256 条，有效期取 10 分钟和群上下文有效期的较短者。普通发言不会触发预下载。当前引用必须带有 QQ 结构化图片附件，且 32 位十六进制文件名、扩展名和文件大小都匹配。重试后再次核对权限、文件大小和内容摘要，校验通过才交给模型。没有匹配时重试当前链接。该机制不会开放历史查询，也不会把临时地址写入数据库。
- `[qq]` 里的 `pdf`、`documents`、`motion` 独立控制 PDF、其他文档和动图视频。三者默认 `"off"`，`"owner"` 只允许主人私聊，`"all"` 允许全部获准聊天。先检查权限，再从 `image_hosts` 中的 HTTPS 主机下载，不跟随重定向。
- 语音优先使用 [QQ 事件里的转写参考文字](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/c2c_message_create.html)。缺少参考文字时，可设置 `[qq].voice = "owner"` 和 `[openai].transcription_model = "gpt-transcribe"`，或用 `OPENAI_TRANSCRIPTION_MODEL` 指定模型。`voice` 同样支持 `"off"`（默认）和 `"all"`。每轮只处理一条直接发送的 WAV，限 120 秒，`max_voice_bytes` 默认 4 MB。[OpenAI 转写](https://developers.openai.com/api/docs/guides/speech-to-text)会额外上传音频并计费，转写文本只作为本轮资料，和文档共用字符预算。启用前请告知用户。语音内容不能触发管理命令。
- 每条消息读取首份直接附带的 PDF，默认最多 4 MB。`pdf_mode = "model"` 使用 [OpenAI 文件输入](https://developers.openai.com/api/docs/guides/file-inputs)，发送原件，页数多时可能消耗较多输入额度。`pdf_mode = "text"` 仅发送本地提取的前 40 页文字，不做 OCR。加密或没有可读文字的文档会提示读取失败。
- 其他文档支持 DOC、DOCX、PPTX、XLSX、ODT、ODS、ODP、EPUB、HTML、RTF、TXT、Markdown 和 CSV，默认每份最多 8 MB。每轮的本地文本摘录共用 `document_chars`，默认 6000 字符。只提取可读文字，不执行宏或表格公式。
- GIF 最多抽取 6 帧，MP4 最多抽取 9 帧，按时间顺序拼成一张带编号的图片。视频默认最多 20 MB、10 分钟，不解析音轨。拼图占用 `max_images` 名额。每条消息最多处理 3 份这类媒体和其他文档，另计第一份 PDF。
- 本地解析使用有超时的独立子进程和临时目录。Linux 另限解析进程的地址空间。子进程不提供完整的系统隔离，建议保持最小权限并及时更新解码器。Docker 镜像包含 MP4 所需的 FFmpeg 与 FFprobe 和旧 DOC 所需的 antiword，本机运行时需自行安装相应工具。原件、附件链接和提取正文不会作为输入写入历史，模型回答可能引用其中的内容。
- 每次推理会将当前内容、适用的人格、私聊记忆及有限历史发给配置的服务。两种协议均设置 `store=false`。**启用 `resume_attempts` 后，后台模式仍会在服务端临时保存请求和响应**，请先核对[服务数据保留规则](https://developers.openai.com/api/docs/guides/your-data)。附件通过内联数据传输，不向模型传递临时下载地址，不在本地持久化原始附件。
- SQLite 按会话保存最近 16 轮且总计不超过 18000 个字符的问答，明文存储。将 `history_turns` 设为 0 可不再保留新问答正文。请保护私有目录及备份。模型不具备本机终端、任意文件读写或代用户主动发送 QQ 消息的权限。

## Docker Compose

详细步骤见[运行、离线镜像自测与 macOS 版本切换](docs/operations.md)。本机也可使用 `scripts/release.py` 独立构建、检查、激活和回滚用户服务。

准备好启动目录的 `.env` 后执行下列命令。服务以非 root 用户运行，不映射端口，私有目录保存在 `kasumi-data` 命名卷中。

```bash
docker compose build
docker compose run --rm kasumi init
docker compose run --rm kasumi --check
docker compose up -d
docker compose logs -f kasumi
docker compose exec kasumi kasumi health
```

`kasumi health` 检查本机连接状态和后台服务心跳，更新间隔约 5 秒，超过 35 秒或 WebSocket 未就绪会返回非零。它不验证 OpenAI 额度。`kasumi health --idle` 在有运行中任务时返回 3。macOS 和 Linux 还会验证同一状态目录与 AppID 的网关锁。`kasumi health --stopped` 可检查网关是否已完全退出。

收到 SIGTERM 后停止接收消息并等待收尾，默认 `[service].shutdown_seconds = 60`，Compose 预留 90 秒。超过宽限期后前台任务会停止，独立任务归还队列。

`uv run kasumi backup ./backups/kasumi-20261214.sqlite3` 使用 SQLite 在线备份，检查完整性，拒绝覆盖已有文件。备份可能包含聊天、私聊笔记、管理记录和未结束任务，请妥善保护。手写的人格、记忆、表情库和私有配置需另行备份。恢复时请先停服，并核对快照中的未完成任务和待审申请。

如果需要在宿主机编辑配置，可先把[配置模板](src/kasumi/templates/kasumi.toml)复制成项目根目录的 `kasumi.toml`，然后在本地 `compose.override.yaml` 中追加只读挂载。

```yaml
services:
  kasumi:
    volumes:
      - ./kasumi.toml:/app/kasumi.toml:ro
```

## 开发与验证

```bash
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run pytest -q
uv build --no-sources
```

测试使用临时私有目录和本机模拟服务器，不需要 QQ/OpenAI 凭证。详见 [架构和验证说明](docs/architecture.md)。本项目使用 [MIT 许可证](LICENSE)。

## 致谢

感谢 [@majmadoka](https://github.com/majmadoka) 和 [Madoka](https://github.com/majmadoka/madoka) 的所有贡献者将项目开源。Kasumi 借鉴了 Madoka 对渠道、会话和模型的分层设计，也从它的 `/a` 命令、连续消息合并、分支交接、后台唤醒、表情管理和运维脚本中获得了灵感。[源码对照](docs/madoka-comparison.md)保留了对应的上游实现链接。
