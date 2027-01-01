# Kasumi 的消息流程

```mermaid
flowchart LR
  WS[QQ WebSocket] --> A[事件解码]
  A -->|聊天| E[准入与去重]
  A -->|关系与入群事件| M[QQ 管理]
  T[本地终端] --> E
  E --> C[命令或消息合并]
  E -->|可选长期记录| H[收发归档与个人画像]
  H <--> S[(SQLite)]
  H -->|已授权的用户文字| O[后台记忆整理]
  O -->|独立预算及结构化输出| R
  O -->|来源和版本| S
  S -->|当前聊天的近况| K
  E -->|可选群缓存| G[增量上下文]
  C -->|主人私聊管理| M
  C --> J[前台会话与分支]
  C --> W[独立后台任务]
  G --> J
  M <--> S
  J <--> S
  W <--> S
  P[人格与分层记忆] --> K[AgentHarness]
  H -->|本人的精简画像| K
  J --> K
  W --> K
  K --> R[OpenAI SDK]
  R <--> L[工具调用循环]
  L <-->|按聊天授权| F[只读工具]
  K -->|完成的答复| J
  K -->|独立任务结果| W
  J --> B[回复额度与气泡]
  W -->|空闲时汇报| B
  B --> Q[QQ OpenAPI]
  Q -->|有回执的气泡| H
  M --> Q
  B --> T
```

## 接收与权限

- [网关](../src/kasumi/channels/gateway.py)获取 WSS 地址并处理 Hello、Identify、心跳和重连。默认订阅 `GROUP_AND_C2C_EVENT`，只有显式启用入群审核的应用才另订阅 `GROUP_MEMBER_EVENT`。断线时优先以原会话和序号 Resume，登录态失效后重新 Identify。进程重启重新登录。
- [消息解码](../src/kasumi/channels/elements.py)读取事件正文、成员、引用、分享卡片和附件，只提取允许的消息索引。聊天命令只从本条正文解析。平台参考转写、引用、文档及模型输出不能执行管理命令。
- [群文件](../src/kasumi/core/group_files.py)按当前事件的附件或同群原消息编号读取。群名单独立于通用附件设置。直接 @ 才能触发，下载前后和模型调用时复查权限。文档顺序提取并共享本轮文字上限，摘录仅进入本轮资料，停用联网、工具和画图。
- `GROUP_AT_MESSAGE_CREATE` 已经表明收件人。`GROUP_MESSAGE_CREATE` 先检查外层 `mentions` 是否有 `is_you = true` 的单独提及。两种直接 @ 都走相同的群准入、去重和限流流程，只有未直接 @ 的全量消息才检查 `full_groups`。没有正文、附件、卡片或引用时，解码器为纯 @ 设置独立标志。消息合并后仍为纯 @ 才本地应答，不打断推理。
- [调度器](../src/kasumi/core/engine.py)按 AppID、群或私聊和成员隔离状态。先判断准入，再按消息 ID 和可用的消息索引去重。普通调度去重记录保留约一天。启用长期记录后，还会匹配归档中同一人消息 ID 与索引的摘要。模型、下载、QQ 发送和管理请求均不在 WebSocket 读循环里等待。
- [群上下文](../src/kasumi/core/groups.py)仅在 `group_context` 列出的群中保存有时限的公开发言。处理普通发言还需 `full_groups` 和平台授权。全量群仅允许单独的个人额度查询免 @，仍做准入、去重和频率检查。可识别的引用回复能唤起机器人，连续引用会降温。群缓存和私聊引用缓存都只在内存中。
- [低频接话](../src/kasumi/core/chime.py)只接收已显式开启的群内实时普通文字。每个群分别缓存下次可判断时间。停顿后按 AppID 和群标识在 SQLite 事务中复核本群次数和冷却时间，再预占一次判断。Luna 在单次无工具请求中返回是否接话及短句。发起调用、得到结果和 QQ 发包前均检查消息是否仍有效。只对原事件回复，不开启个人会话。独立表 `chime_checks` 存判断时间、结果、费用估算和去重摘要，不存聊天正文。
- [伙伴记忆](companion.md)从实际送达的回复建立来源索引。`companion_turns` 和 `companion_findings` 通过外键关联原文，撤回和隐藏时清理。反思用 `memory_spend`。重要接话与[隔离的公开查证](../src/kasumi/companion/public.py)用 `companion_spend`。指定主人主动联系在 `companion_outreach` 按 AppID 和北京时间日期占位，投递前还要通过 QQ 的实时授权检查。
- [管理端](../src/kasumi/management/__init__.py)只在 QQ 入口创建，默认关闭。管理权限限定在主人私聊。群管理、主动发送、审核、历史归档分别检查允许范围。模型没有审批、撤回、重启或主动发送权限。
- [重启请求](../src/kasumi/core/commands.py)只检查当前发送者的完整正文，群内要求直接 @，引用原文不参与匹配。引擎核对主人名单，再复核磁盘上的配置。这个操作单独授权，群内的 `Peer.owner()` 始终为假。
- [改码审批](../src/kasumi/editing/review.py)独立于聊天模型。主人直接提出或按编号批准后，发布进程一次性领取与审批消息绑定的需求。[源码快照](../src/kasumi/editing/workspace.py)只提供搜索和按行阅读。[发布检查](../src/kasumi/editing/deploy.py)验证候选代码、运行本地测试并复用发布锁和健康检查。
- [重启与升级](../src/kasumi/upgrade.py)等待 QQ 确认第一条回复，再由独立控制进程核对发布来源、上游快进和源码指纹。`up` 管理的网关在新版本构建期间继续服务。单独的 `run` 在收尾后用原参数重新执行。群内[固定回执](../src/kasumi/notice.py)按实例一次性领取，使用原消息 ID 和下一个回复序号。
- [终端面板](../src/kasumi/dashboard.py)读取活动实例的健康记录、[数字计数](../src/kasumi/metrics.py)和发布锁的状态。面板锁由前台进程独占，网关和升级控制器只持有标识。替换进程后仍检查同一标识，面板退出会停止所属实例。`up --detach` 关闭这一关联。

## 共享预算与个人额度

[额度分配](../src/kasumi/core/budget.py)按 AppID 保存到期日、设置时间、余额和去重活跃人数。更新和请求预留都使用 SQLite 的 `BEGIN IMMEDIATE` 事务。只回看仍可能结算的 6 分钟内的请求，登记其中已结算的金额作为起点，确保较早的占用在结算后也只扣一次。个人窗口逐笔过期。共享账本保留有效分配需要的记录，即使分配期超过常规 32 天清理窗口也不会提前释放已用金额。见[自动分配测试](../tests/test_quota_plan.py)。

## 会话与追问

[会话存储](../src/kasumi/core/sessions.py)在成功回答后提交问答、摘要和读取位置。会话固定编号、模型、气泡偏好和任务记录保存在 SQLite。等待合并的消息、前台任务与队列在内存中，突然退出可能丢失未完成的回复。开启会话历史后，可通过 `/a ls` 与 `/a last` 找回已完成的回答。

[本轮状态](../src/kasumi/core/turns.py)使用单调时钟。`/a status` 展示最近 6 个公开阶段和当前队列，`/a jobs` 另列最近 6 次结束记录及获准查看的独立任务组。阶段不含模型的中间正文或工具结果。`/a stop current` 只停止尚未进入发送阶段的主线本轮，`/a stop` 停止该聊天的全部会话任务。被取消的旧任务即使迟到返回，也不能替代新任务发送或提交。

普通消息先合并再排队。启用 `router_model` 后，只有主问题正在处理、尚未发送且没有积压时才分类。明确的快速补充可在产生有效进度前合并重发。分类使用独立信号量和超时，可以使用不同的服务地址与密钥。请求仅含有限的两条消息摘要、引用、阶段、耗时和聊天场景，不传媒体链接、历史或笔记。

| 分类动作 | 行为 |
| --- | --- |
| `queue` | 排队，开始处理时读取最新历史。显式 `/a queue` 始终独立 |
| `steer` | 无有效进度、无已发提示且合并预算允许时，取消旧请求并合并新条件 |
| `interrupt` | 带上进度快照，中断旧请求后处理新问题 |
| `fork_side` | 创建可切回的旁支，并行回答，保持原主线 |
| `fork_takeover` | 新分支接管，旧主线后台继续，默认静默保存 |

分类超时、失败或并发分支满额时回到原会话排队。若主问题先结束，取消分类并接上追问。队列达到配置上限后会提示用户。

分支复制父会话已完成的历史，带上主线阶段时间线、排队数和问题摘要。`handoffs` 表按聊天和目标会话暂存结果摘要，主线只在成功提交时确认本轮实际读取的记录。执行期间新增的摘要仍留给下一轮。接管会转移未读摘要和执行中的分支目标。

## 只读排查和缓存

[Inspector](../src/kasumi/management/diagnose.py) 在消息合并与引用展开前识别直接请求。它独立构造一次无历史的工具调用，使用[固定字段汇总](../src/kasumi/tools/telemetry.py)与[已校验的运行源码](../src/kasumi/tools/inspection.py)。源码查找和按行阅读与改码共用有界读取逻辑。排查不会进入改码审批或发布流程。群答由本地模板渲染，源码类结论需要核对本轮实际读取的行。

前台会话的[提示缓存](../src/kasumi/runtime/cache.py)在 Responses 序列化时应用，不改变持久化历史。固定指令、对齐后的主历史、较早的历史片段、临时背景和本轮问题依次进入输入。时间、身份和权限提示每轮单独提供。对照按聊天和会话隔离，只保留短期标识和带密钥的内容摘要。日志里的缓存对照记录首轮请求，各次生成汇总包含模型的全部工具轮次。详见[缓存命中率](operations.md#缓存命中率)。

## Agent Harness

[AgentTurn](../src/kasumi/core/harness.py) 以一轮推理为单位，包含消息、会话、已选模型、已准备的附件和回调。`Engine` 准备引用和附件、读取群上下文和分支交接，`Workers` 认领后台任务。两者共用 `AgentHarness.ask`。执行前复核聊天准入、模型和后台权限，读取人格、记忆及精简画像，构建可用工具。进度回调只接收公开阶段。任务失去租约或身份变化时中止，结果交回前再次核对权限。

模型接口为 [Backend](../src/kasumi/runtime/__init__.py)。`Calls.run` 负责等待模型返回最终文本或发起下一轮工具调用，工具执行前校验整批 ID。两种 OpenAI 协议各自维护所需的续接内容。Harness 返回生成时的输入、回答与人格，交付、取消、写会话和队列状态由调用者管理。这样后台任务不会写入前台轮次，也不会消费待交接内容。见[本地回放和上游对照](madoka-current.md)。

授权的 QQ 前台消息可以使用 `draw_image`。这个工具只返回一份经过校验的[绘图指令](../src/kasumi/core/drawing.py)，必须单独调用。Harness 在文字生成结束后复核权限、参考图序号和并发名额，再调用一次[图像接口](../src/kasumi/runtime/images.py)。结果直接交给 QQ 上传，不进入下一轮工具调用。详见[配置与示例](configuration.md#按需画图和改图)和[模拟回放测试](../tests/test_drawing.py)。

## 长期记录与画像

[群内补充](../src/kasumi/management/materials.py)将原群的提交消息、可定位的原文、当事人及材料指纹绑定。前台核对发送者、引用和目标，主模型从固定选项中选择[整理方向](../src/kasumi/management/profile_tasks.py)，回执由本机生成。队列落盘后唤醒后台，不回退常规扫描位置。领取与独立额度预留共用一个事务。等待模型时释放数据库，写入时复核证据、权限和状态。摘要及支持行号独立保存，只有针对当事人的本群查询会带上转述提示。清除来源或撤销补充会移除相应绑定。[模拟回放测试](../tests/test_profile_handoff.py)覆盖重复投递、预算耗尽、重启、等待期间撤回和群间隔离。

[整理任务](../src/kasumi/management/observer.py)按聊天轮流取一批旧记录或新发言。它从本地编号和 QQ 引用中选出有依据的关联，给模型临时说话人代号，按聊天分别调用。它不使用前台指令、聊天工具或 QQ 发送通道。预留独立用量后再调用模型，等待期间不持有数据库事务。关闭程序时取消未完成的整理。

[跨批筛选](../src/kasumi/management/associations.py)在只读连接上分页查看最近 12,000 条可处理历史。更早的记录按活跃发言者抽样，有 SQLite FTS5 三字索引时还会查找相关旧话题。偏好更正尽量与原话同行，多人用语兼顾早期解释，相同两人的回复按跨日共同话题优先。候选只提示模型查看哪些原文。写入前[重新核实](../src/kasumi/management/evidence.py)实际发言者、日期、所在聊天和原始引用关系。正常整理每条结论至少引用一条本批新发言。

[定向补提取](../src/kasumi/management/review.py)供单次授权的维护使用。它只选择指定截止编号和各聊天已扫描位置以内的原话，跳过仅留原文的记录，不更改处理进度，不覆盖原有结论。每次请求在同一事务中检查专项限额与当月总额，并保存批次凭据。中断或超时不会重新放开已使用的额度。启动、定时整理和 QQ 命令均不会触发补提取。

[版本记录](../src/kasumi/management/observations.py)只接受本批可见的原文编号和实际提供给模型的旧版本。保存来源、变化记录与处理位置使用同一笔事务。新结论保留旧版以供回看。清除或隐藏证据会删除依赖该证据的整条版本链，避免撤销更正后旧决定自动复活。前台以本轮第一条消息的归档编号为界，防止排队期间读到后来的结论。

1. `history.record_all` 独立于 `management.enabled`。未列在 `qq.full_groups` 中的普通群发言只进入长期记录，随后返回。聊天准入和忽略名单仍优先。默认未开启时沿用原有可选的限量归档。
2. 收件在合并、问候过滤、频率限制和模型调用之前写入。`qq_history` 保存脱敏正文，`qq_history_refs` 保存 ID 摘要和附件说明，`qq_history_meta` 标明长期收录的类型。命令和操作回执不参加聊天搜索。发件取 QQ 确认的实际气泡内容，包括降级后的文本，流式发送只在最后一片确认后登记。
3. [画像](../src/kasumi/management/portraits.py)与来信在同一 SQLite 事务更新。以 `Peer.key` 保存每个来源的称呼、回答风格、至多 8 条兴趣和固定类别的话题计数。旧库启动时从已有键补齐发送者索引，无需重读历史。清除当前人或全群的归档只移除相应来源，不会在其他聊天留下画像副本。
4. `history.share_profiles` 默认为真。构建回答时按 AppID 和发言者 OpenID 找到允许使用的来源。不同 OpenID 可通过发言者的 `union_openid` 摘要关联，只有双方关联一致且来源仍准入时才共享。关联冲突时退回当前聊天。按消息时间和记录编号选择最新自述，跨来源仍限制为 8 条兴趣并合计话题。模型只接收熟悉提示和限长摘要。群内资料查询、管理查询、会话和笔记不走此合并逻辑。设 `memory.enabled = false` 停止向模型提供画像，收录由 `history` 单独控制。见[身份共享和撤销测试](../tests/test_shared_portraits.py)。

## 推理和发送

1. [人格](../src/kasumi/core/conversation.py)按身份和场景加载。群里可通过发送者 OpenID 或与主人私聊的已验证关联认出主人，仍使用公开人格。主人权限由 `Peer.owner` 按原始私聊身份单独判断。[记忆检索](../src/kasumi/core/memory.py)在可见目录和私聊笔记中取限长片段。旧问答使用本地摘录。前后台共用检索策略，独立任务不会消费留给主线的消息。
2. [QQ 适配器](../src/kasumi/channels/qq.py)从允许的 HTTPS 地址限量下载。[提取进程](../src/kasumi/core/attachments.py)在临时目录处理动图、视频和文档。转写 WAV 需单独开启。附件摘录和分支背景以独立的用户内容提交，回答可能引用这些资料。
   引用和转发节点可能把图片写成带临时地址的附件行。解码时从完整正文提取附件行并替换为图片标记，保留其余文字。结构化附件优先，按地址去重。模型只收到成功读取的图片数据。读取旧会话时只保留这些附件行的标记，不重新下载历史图片。
3. [模型适配器](../src/kasumi/runtime/openai.py)使用 Responses 或 Chat Completions 并设置 `store=false`。会话依赖本地记录。[流式读取](../src/kasumi/runtime/streams.py)可按阶段调整空闲上限。早期连接失败、5xx 和明确的临时限流可有限重试。可选的 Responses 后台模式在服务端临时保留响应，断流只续读本次创建的响应和游标。已执行的工具不重放。
4. [私聊流式输出](../src/kasumi/core/live.py)默认关闭。只逐步交付首个气泡可确定的正文，后续分片沿用被动序号并串联上一次 QQ 回执。流中断、用户停止、接管静默和回执不明分别处理。只有完整回答会进入会话。
5. [工具注册](../src/kasumi/tools/__init__.py)按本轮身份、配置和问题构建可见函数。[工具循环](../src/kasumi/runtime/calls.py)限制次数、轮次和重复调用 ID。外部内容仅作参考。仓库只读本地 Git 提交，可选的[快进同步](../src/kasumi/tools/repo_sync.py)按专用副本加锁。网页与音频只处理已授权的目标。
6. [气泡](../src/kasumi/core/bubbles.py)按个人偏好、文字长度与剩余条数分段。[私聊](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_users_user_openid_messages.post.html)最多使用 4 个序号，[群聊](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_messages.post.html)最多 5 个。输入状态和定时提示先预留序号再发送，超时也不会重复使用，最后至少留下一个序号。明确的凭证失效才会刷新并重试一次。
7. 只有聊天回复使用 [QQ Markdown](../src/kasumi/channels/markdown.py)。普通发送走 `markdown.content`，流式接口使用 `content_type = "markdown"`。Markdown 被明确拒绝时使用同一被动序号改发一次普通文字，已开始的流不会重放。主动发送、管理命令和进度通知不使用 Markdown。

## 持久任务和运维

- [任务组](../src/kasumi/core/background.py)与[执行器](../src/kasumi/core/workers.py)按原会话登记任务。SQLite 写事务和租约控制领取，旧租约不能覆盖结果。即时组可与前台并行，定时与外部唤醒等待空闲。通知前先持久标记，网络结果不明时不自动重发。
- [入群审核](../src/kasumi/management/reviews.py)在本地持久化待办，执行前复核申请身份、风险和规则。超时后转人工核实。[归档](../src/kasumi/management/archive.py)与问答历史独立配置，限量记录按范围和保留时间清理，长期记录保留到主动清除。临时附件地址不持久化。
- [服务](../src/kasumi/service.py)维护本机健康记录、优雅停服和 SQLite 在线备份。macOS 版本切换和容器自测见[运行与升级](operations.md)。配置、数据库、日志和备份都应限制读取权限。

## 验证清单

1. `uv run kasumi --check` 离线检查配置和必要变量，无法确认账号权限。
2. `uv run --locked pytest -q` 包含[本机端到端测试](../tests/test_end_to_end.py)。在 `127.0.0.1` 模拟 QQ 网关和模型端点，使用真实 SDK 和数据库，验证重连、重复消息、后台交接及聊天隔离。
3. 准备可用凭证后，用 `uv run kasumi chat "只回答 OK"` 验证 API 地址、模型与额度。
4. 在测试 AppID 上启动 `uv run kasumi run`，检查 `kasumi health`。用普通账号验证 `/a quota` 可查且 `/k help` 被拒绝，再用已配置的主人账号检查私聊 `/a id` 和群 @ 的 `/a help`。按需单独验证可选权限，避免在正式群内试运行自动审批规则。

## 参考资料

[Madoka 架构](https://github.com/majmadoka/madoka/blob/53396f5f51548194d1556d1c2d426571da8b8057/docs/ARCHITECTURE.md)提供了分层与并发设计的参考。逐项差异见[四阶段实现进度](implementation.md)。

QQ 接入参考[访问凭证](https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/access-token.html)、[API 调用指南](https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/api-call-guide.html)、[事件订阅与通知](https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/interface-framework/event-emit.html)和[消息收发概述](https://bot.q.qq.com/wiki/develop/api-v2/server-inter/message/overview.html)。

OpenAI 接入参考[官方快速开始](https://developers.openai.com/api/docs/quickstart)、[图片输入](https://developers.openai.com/api/docs/guides/images-vision)、[文件输入](https://developers.openai.com/api/docs/guides/file-inputs)、[音频转写](https://developers.openai.com/api/docs/guides/speech-to-text)、[函数调用](https://developers.openai.com/api/docs/guides/function-calling)和[联网搜索](https://developers.openai.com/api/docs/guides/tools-web-search)。
