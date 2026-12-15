# 运行与升级

[返回首页](../README.md) · [终端面板](#后台启动与回滚) · [QQ 重启](#主人从-qq-重启) · [授权改码](#主人授权改码) · [日志与排障](#日志与排障) · [备份](#健康检查与备份) · [Docker](#docker-compose) · [launchd](#macos-用户服务)

同一 AppID、同一份状态库只运行一个 QQ 网关。离线检查不会连接 QQ 或 OpenAI，健康检查则需要已运行的服务。日志不应公开。私有目录和备份可能含有聊天、笔记和入群验证资料。

macOS 和 Linux 通过文件锁阻止同一状态目录内相同 AppID 的第二个进程。健康记录带有本次启动的随机标识，异常退出后旧记录立即失效。`kasumi health --stopped` 在锁已释放时返回 0，启动、运行或收尾期间返回 3。锁文件本身可以长期存在，请勿在运行中删除。使用不同状态目录或独立容器卷时，仍需手动避免重复启动。

## 后台启动与回滚

在 macOS 或 Linux 上，从准备好 `.env` 的源码目录执行。先停止独立的 `run` 或相同 AppID 的其他部署。若旧数据在 `~/.kasumi/`，请先[沿用旧目录或迁移数据](configuration.md#从旧版迁移)。启动、查看状态、回滚和停服都应在同一工作目录执行。

```bash
uv run --locked kasumi --check
uv run --locked kasumi up
```

`up` 会在当前终端显示字符画和实时面板。按 **Ctrl+C** 等待任务收尾、释放 QQ 网关锁并退出。关闭终端或终止面板时，工作进程会检测面板锁，重启和升级后的实例也遵守同一个退出信号。在另一个终端可以查看状态和详细日志。

```bash
uv run --locked kasumi status
tail -F .kasumi/background/kasumi.log
```

- 需要让服务在终端关闭后继续运行时，用 `uv run --locked kasumi up --detach` 或 `up -d`。该命令会等到启动检查结束并返回。两种模式都不会注册开机启动项或在崩溃后循环拉起。需要随登录启动可使用下文的 macOS 用户服务。
- 前台面板一次只允许一个。已有面板时，可以从 QQ 请求重启或从另一终端执行 `rollback`、`down`。切换前后台模式时先停止原面板。输出重定向时仍然跟随前台进程，仅打印纯文本状态变化。设置 `NO_COLOR=1` 可关闭配色。
- `QQ 确认` 表示最近一次收到的 WebSocket 心跳确认，`状态更新` 表示最近写入本地健康记录的时间。消息统计来自网关解码和 QQ 发送回执。模型用量合计只包含已获取的用量，进程峰值是当前 QQ 工作进程的历史最高常驻内存。计数随工作进程重启清零。面板不读取聊天正文或输出账号标识。
- 终端执行 `up` 按工作区当前源码和 `uv.lock` 构建独立环境，包含本地未提交的源码改动。该命令本身不拉取 Git 更新。更换过 `KASUMI_HOME` 时请使用 `status` 显示的日志路径。指定 TOML 时在子命令前加 `--config 路径`，后续管理命令沿用同一工作目录和配置。
- `uv run --locked kasumi up --timeout 180` 调整等待旧版空闲和等待新版就绪的时限，单位为秒，默认 120。构建、离线配置检查、日志权限、空闲检查或备份失败时保留旧进程。
- [发布流程](../src/kasumi/release.py)和[后台进程控制](../src/kasumi/daemon.py)默认使用 `./.kasumi/background/`，指定 `KASUMI_HOME` 时使用该目录下的 `background/`。同一时间只能执行一次发布。启动前用 SQLite 在线备份现有数据库到数据目录下的 `backups/`，等待旧进程收尾和服务锁释放，再原子替换 `current` 链接。切换期间 QQ 会短暂断线，无法保证平台补发其间的消息。
- 启动成功需要本次工作进程持有运行锁，且同一个 QQ 实例连续就绪 6 秒并更新健康记录。提前退出、超时、稳定期断线或健康记录停止更新时，先清理失败的候选进程，再恢复原链接。升级前在线的旧版会重新启动并验证，原本已停服的实例保持停止。自动恢复成功仍返回非零，表示本次升级没有成功。首次启动没有可回滚版本，失败时取消链接并保留日志。
- `uv run --locked kasumi rollback` 切回 `previous` 并检查连接。`uv run --locked kasumi down` 等待后台进程收尾退出，保留版本和状态。控制命令通过本地锁和本次启动标识识别进程。请勿手动删除运行中的锁文件。
- 发布只切换程序。配置、密钥和数据库都沿用当前值。若新旧版本都无法登录，请先核查这些配置和日志。旧环境保存在 `background/releases/`，旧版本和数据库快照不会自动删除。请按需检查磁盘空间，保留当前、上一版本和需要的备份。

### 主人从 QQ 重启

要设置主人，请先在私聊用 `/a id` 查询自己的 OpenID，按[身份设置](configuration.md#香澄和主人)修改配置。若要更换 AppID 或状态目录，请先在原配置下停止服务。

私聊发「请重启一下」，群里直接 @ 后发「重启一下吧」。引用回复只检查发送者自己写的正文。只认当条消息发送者在 `[access].owners` 中的 OpenID。命令处理不调用模型，其他群管理权限保持不变。正在发布、配置不通过、权限已撤销或 QQ 未确认发送回执时会保留当前进程。

`up` 和 `up --detach` 使用相同的[重启流程](../src/kasumi/upgrade.py)。

1. Kasumi 在独立进程中核对运行锁、实例、配置和权限，读取该版本构建时记录的本地源码目录。旧实例在检查和构建期间继续处理消息。
2. [源码检查](../src/kasumi/source.py)仅获取当前 Git 分支已配置的上游分支。工作区干净且可快进时执行 `merge --ff-only`，不提交、推送、暂存或覆盖本地修改。未跟踪的 `.idea/` 不阻止检查。远端不可用、没有上游、本地领先、工作区有改动或分支分叉时使用本地源码。正在执行合并、变基等 Git 操作时会放弃本次升级。
3. 比较 `src/kasumi` 中的代码和模板、`pyproject.toml`、`uv.lock` 与已安装版本的内容指纹。相同则复用该版本重新登录，保留 `previous`。内容变化则执行独立构建、备份、原子切换和健康检查。仅更改 `.env` 或聊天配置时无需重建。独立 `run`、Compose 和 launchd 的 `run` 使用原 Python 环境重启，不执行 Git 检查。
4. 从群内发起时，通过原消息回复一次固定的[上线提示](../README.md#用-qq-重启)。正常重启和成功升级使用同一文案。失败或回滚成功会单独说明。临时回执只交给指定实例，发送前再次核对身份和群权限。超过 270 秒或 QQ 拒绝回复时不重试，不改成主动广播。私聊请求和普通重连不会往群里发消息。

**请只使用可信的源码目录和上游分支。** QQ 中的重启请求可以触发本机源码及上游代码运行。无法从消息里指定仓库、分支、路径或命令。Git 访问为非交互式，SSH 需要本机已信任主机并能免交互认证。自动回滚只恢复部署版本，不会把源码工作区、数据库或配置回退到旧状态。若更新后构建失败，应先修复工作区再重试。

### 主人授权改码

**默认关闭。** 启用后，批准一条需求就允许 Kasumi 使用模型额度、改写本机源码并运行通过检查的版本，切换时会短暂重连 QQ。自动检查无法保证改动完全正确，也不能隔离新版运行时的全部权限。只在可信的仓库和模型服务上使用，批准前先核对完整需求。

1. 在 [主人名单](configuration.md#香澄和主人) 配置准确的用户 OpenID。从 Git 仓库根目录运行 `uv sync --locked`，保留项目的 `.venv`、Ruff 和 pytest。
2. 在 `kasumi.toml` 的 `[service]` 段设置 `self_edit = true`。环境变量或 `.env` 里的 `KASUMI_SELF_EDIT=true` 优先。首次从不支持这个字段的旧版升级时，先用环境变量，旧版也能读原来的 TOML。
3. 执行 `uv run --locked kasumi --check`，确认显示「主人授权改码 开」。使用 `uv run --locked kasumi up` 或 `up --detach` 启动。已经在用 `up` 时，让主人从 QQ 发「重启一下吧」加载新版。独立的 `run`、终端聊天和容器里的普通进程不能自动发布改动。

**主人自己提需求**　私聊或在群内直接 @ 后发送一条「改代码：优化短气泡断句，尽量保留完整句子」。主人发起的改动直接开始，无需再批准。聊天讨论、他人的转发和模型回复不构成批准。回复消息只看发送者自己输入的正文。

**别人提需求**　其他获准聊天的成员用同样的格式提交，Kasumi 只登记并回复 10 位编号。主人可私聊查看全部待审批需求，在群内直接 @ 时只处理本群的申请。以下编号仅为示例。

| 主人发送 | 结果 |
| --- | --- |
| `改码列表` | 每页显示 5 条，用 `/a code list 2` 翻页 |
| `查看改码 9c4ae120bf` | 核对需求全文，或查看处理结果 |
| `批准改码 9c4ae120bf` | 授权这一条需求并开始处理，同一编号不能再次执行 |
| `拒绝改码 9c4ae120bf` | 结束申请，不调用改码模型 |

每条需求限单行 600 字。待审批有效期 24 小时，每人同时最多 3 条，所有成员合计最多 40 条。按当前消息的 AppID 和用户 OpenID 核验主人。群主、管理员、昵称、跨聊天画像和引用作者均不授予权限。审批记录包含需求原文、申请人、审批人和状态，保存在本机 SQLite，后续处理改码指令时清理超过 30 天的记录。请勿在需求中写入秘密。

**一次授权会发生什么**

1. 机器人先确认 QQ 已收到开始提示，发布进程再核对配置、当前版本和审批消息。它只使用本地源码，不同步上游。审批失效、重复请求、当前版本和本地源码不一致都会停止执行。
2. 生成请求使用配置的主模型。模型会收到需求、授权来源、可用文件名以及它选读的源码片段。只提供源码搜索和按行阅读，不附聊天历史、记忆、附件、联网、终端或写文件工具。不会把 `.env`、本地配置或数据库作为源码提供。
3. 允许修改 [9 个业务模块](../src/kasumi/editing/workspace.py) 中已经读过的现有函数体，覆盖气泡、Markdown、群上下文、任务与绘图等逻辑。每次最多 3 个文件、12 处。授权、配置、命令分发、网关、发布、依赖、测试和改码模块均不可写。新增导入、未获准的调用或修改权限检查都会被拒绝。
4. 检查 Python 语法和变更范围，在临时副本执行 Ruff 和指定的本地回归测试，独立构建并检查配置。旧实例在此期间继续服务。写回前再次核实主人、源码和候选版本，备份数据库，并保存 `.kasumi/changes/<编号>.diff`。
5. 检查通过后写回源码并切换版本。新实例未通过 QQ 健康检查时，尝试恢复旧实例和本次修改的文件。不会覆盖你在此期间另行修改的文件，遇到冲突请对照差异记录核实。结果只回复发起或批准的会话。回执超时可以发「查看改码 编号」。

成功的修改保留在本地工作区，Kasumi 不会自动提交或推送。工作区有改动时，普通重启会跳过远端快进。后续要合并远端更新，请先检查 `git diff` 并处理本地修改。事后手动执行 `rollback` 只切换已安装的版本，源码和数据库仍需单独核对。

### 离线发布演练

本地已有锁定依赖和构建工具的 uv 缓存时，可执行 `uv run --locked python tests/daemon_smoke.py`。脚本在临时副本中替换 QQ 网关和回执，使用本地 Git 远端和伪终端，检查独立构建、主人重启、本地更新、远端快进、固定回执、自动与手动回滚、升级中按 Ctrl+C 和面板意外退出。没有正式 QQ 或 OpenAI 请求。

`uv run --locked python tests/edit_smoke.py` 会在临时 Git 仓库使用模拟网关和模型，验证成员提交、主人审批、重复审批、越界改动、健康检查和源码恢复。

## 日志与排障

`uv run kasumi run` 默认按 `INFO` 输出到标准错误。每条 QQ 消息都有一个进程内临时编号，方便在并发对话中跟踪接收、过滤、合并、模型调用和 QQ 回执。重启后重新编号。示例中的数值均为模拟数据。

```text
收到消息 #12 GROUP_MESSAGE_CREATE 群聊 直接 @
引用解析 #12 节点=1 原文=5000 整理后=5020 截断=False
模型输入 #12 前台 历史=2 图片=1 PDF=0 本地工具=0 允许联网=False 本轮文本=5041 其中引用=5020 背景=180 允许画图=False
#12 生成完成 model=mini 模型耗时=1480ms 轮次=1 用量返回=1/1 input_tokens=5310 output_tokens=38 total_tokens=5348 cached_tokens=0 reasoning_tokens=10 web_search_calls=0
发送成功 #12 群聊 Markdown seq=1
收到消息 #13 GROUP_MESSAGE_CREATE · 已过滤 未直接 @ 且群未列入 full_groups
仅归档 #14 普通发言，本群未列入 full_groups
不回复 #15 普通发言已加入本群上下文
群上下文 #16 近期发言=3 引用=0
```

排查[画图](configuration.md#按需画图和改图)时，请按同一消息编号查日志。`允许画图=True` 表示本轮提供了工具。模型选用后会出现 `画图请求` 和参考图数量，随后分别记录 `画图完成` 或 `改图完成` 的耗时与 Token 用量。`发送成功 … 图片` 表示 QQ 已确认发送。仅有文字模型的 `生成完成` 不能证明图片已经生成。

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

### 缓存命中率

`kasumi up` 面板和 `kasumi status` 显示本次运行中成功文本生成的缓存读取量除以对应输入量。工具轮次合并，缺少任一轮输入或读取计数的生成不参与统计。无样本时显示 `–`。旧版面板进程在 QQ 热重启后可能仍用旧布局，另开终端运行 `uv run --locked kasumi status` 即可查看。

启用[提示缓存](configuration.md#提示缓存)时，`缓存对照` 针对同会话相邻请求的首轮模型调用。首差位置 0 表示模型、推理设置或工具，1 表示固定指令，后面依次为输入消息。首次和相同时位置无意义。`共同历史消息` 按完整消息计数，一问一答算两条。`历史追加` 表示原有主对话没变，后面接入了新一轮。摘要对比无法还原服务端的精确公共 Token 数。

`cached_tokens` 是实际读取量，`cache_write_tokens` 是服务端报告的写入量。若返回诊断，`diagnostic` 和 `reason` 表示服务端判定，`comparison_reusable_tokens` 和 `cache_missed_tokens` 分别表示上次可复用量与本次估计错失量。用 `生成完成` 统计总量，避免把首轮对照再加一次。

## 健康检查与备份

`kasumi health` 检查本机连接状态和后台服务心跳，前台面板模式下约每秒更新，其他模式约每 5 秒更新，超过 35 秒或 WebSocket 未就绪会返回非零。它不验证 OpenAI 额度。`kasumi health --idle` 在有运行中任务时返回 3。macOS 和 Linux 还会验证同一状态目录与 AppID 的网关锁。`kasumi health --stopped` 可检查网关是否已完全退出。

收到 SIGTERM 后停止接收消息并等待收尾，默认 `[service].shutdown_seconds = 60`，Compose 预留 90 秒。超过宽限期后前台任务会停止，独立任务归还队列。

`uv run kasumi backup ./.kasumi/backups/kasumi-20261214.sqlite3` 使用 SQLite 在线备份，检查完整性，拒绝覆盖已有文件。备份可能包含聊天、私聊笔记、管理记录和未结束任务，请妥善保护。手写的人格、记忆、表情库和私有配置需另行备份。恢复时请先停服，并核对快照中的未完成任务和待审申请。

## Docker Compose

按[快速开始](../README.md#快速开始)在项目目录准备 `.env`，跳过宿主机上的 `kasumi up`。Compose 以 UID 10001 运行，不开放入站端口，私有目录保存在 `kasumi-data` 命名卷中。镜像包含 FFmpeg、antiword 和 Git。需要仓库读取时把单独的可公开 Git 副本以只读方式挂载到配置的绝对路径，并确保运行用户可以读取。不要挂载个人家目录、SSH 配置和 Docker 套接字。

```bash
docker compose config --quiet
docker compose build
docker compose run --rm kasumi init
docker compose run --rm kasumi --check
docker compose up -d --wait --wait-timeout 120
docker compose exec kasumi kasumi health --idle
docker compose logs --tail 80 kasumi
```

用 `docker compose logs -f kasumi` 跟看日志，`docker compose down` 停止服务并保留数据卷。

如果需要在宿主机编辑配置，可先把[配置模板](../src/kasumi/templates/kasumi.toml)复制成项目根目录的 `kasumi.toml`，然后在本地 `compose.override.yaml` 中追加只读挂载。

```yaml
services:
  kasumi:
    volumes:
      - ./kasumi.toml:/app/kasumi.toml:ro
```

健康检查读取连接记录和本地服务锁。正常返回 0，未就绪或记录过期返回 1，`--idle` 发现运行中任务时返回 3，包括通知和入群申请复核。停服时暂停下一次自动审批，宽限期内等待本次审批回执。中途退出留下的“待确认”记录不会自动重发，请先核实平台结果。

Compose 的健康状态便于诊断，容器进程崩溃由重启策略处理，网关断开时由客户端按退避时间重连。模型连接失败可按 `[openai].retry_transient` 有限重试。服务不会修改宿主机代理。

升级前检查旧服务空闲状态，并把备份复制到受保护的宿主机目录。示例中的备份文件名每次需不同。

```bash
docker compose exec kasumi kasumi backup /var/lib/kasumi/backups/pre-upgrade-01.sqlite3
docker compose cp kasumi:/var/lib/kasumi/backups/pre-upgrade-01.sqlite3 ./pre-upgrade-01.sqlite3
```

保留当前镜像的版本标签、配置和数据库快照，再构建新镜像并验证。启动失败时用保留的镜像及其配置重新创建服务。数据库恢复须单独评估新记录、待办和可能重复的已发送操作。不要删除命名卷。

### 无网络的镜像自测

在项目根目录执行。临时容器只使用 tmpfs，没有凭证和持久卷。自测包含实际 MP4 生成、抽帧、中文解码、SQLite 备份、配置初始化和离线校验。

```bash
docker build -t kasumi-ci .
docker run --rm -i --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --tmpfs /tmp:size=256m,mode=1777 \
  --tmpfs /var/lib/kasumi:uid=10001,gid=10001,mode=700 \
  --entrypoint /app/.venv/bin/python kasumi-ci - < tests/docker_smoke.py
```

## macOS 用户服务

[scripts/release.py](../scripts/release.py) 使用当前用户的 launchd 域。需要 uv、Python 3.12 以上和可用的图形登录会话。`--home` 默认 `~/.kasumi`，作为工作目录、配置和数据根目录。将 `.env` 放在该目录，权限建议 600。服务不会继承交互终端里的临时密钥。其他配置可放在同目录的 `kasumi.toml`。系统启动项不保存密钥。

以下三条只构建、检查和查看状态，不注册服务。每次构建使用不同版本名，成品为依据当前检出代码和 `uv.lock` 安装的独立虚拟环境，源码改动不会自动进入已安装版本。

```bash
uv run python scripts/release.py build release-01
uv run python scripts/release.py check release-01
uv run python scripts/release.py status
```

以下命令会操作本机 launchd，并使用真实配置启动机器人。激活前请停止原先手工运行或 Compose 中的同一机器人。建议先在单独的测试 AppID 验证权限。

```bash
uv run python scripts/release.py activate release-01
uv run python scripts/release.py build release-02
uv run python scripts/release.py --timeout 180 activate release-02
uv run python scripts/release.py rollback
```

1. 同一目录只允许一个发布进程。激活前先检查目标配置，首次激活还会确认本地网关锁空闲。已有版本时，等待会话空闲，自动备份 SQLite 到 `backups/`，再请求旧进程退出并等待其释放服务锁。普通升级在超时或备份失败时会中止。
2. 切换 `service/current` 符号链接，注册或重新加载用户启动项，等待新版本的 QQ 健康检查。首次成功后会随用户登录启动。标签由私有目录计算，`status` 显示该标签，日志位于 `service/kasumi.log`。
3. 新版本未通过健康检查时，尝试恢复原链接，重新启动旧服务并再次等待就绪。首次启动失败会取消切换并清理本次创建且未被修改的启动项。发布成功后，`service/previous` 保留上一版本，`rollback` 也可用于当前版本已经离线的情形。回滚只切换程序，保留现有数据库、配置和备份。
4. 若要在升级成功后续接任务，可在 `activate` 后加 `--wake-user 主人OpenID --wake "复核上次方案"`。仅在新版本健康后写入本地任务队列。唤醒失败不会回滚已通过检查的版本。
5. 旧版本在 `service/releases/`，不会自动删除。保留当前、上一版本和有排查价值的备份。更换配置或数据目录前应先备份并核对启动项。

没有启用 QQ 主动通知时，外部任务结果可用 `/a jobs` 和 `/a job 任务组ID` 领取。应用权限、Webhook 与 WebSocket 的接入设置、主动消息额度都需要在 QQ 开放平台确认。故障排查时请隐藏密钥、OpenID、验证码、附件链接和入群回答。
