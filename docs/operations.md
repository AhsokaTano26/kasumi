# 运行与升级

同一 AppID、同一份状态库只运行一个 QQ 网关。离线检查不会连接 QQ 或 OpenAI，健康检查则需要已运行的服务。日志不应公开。私有目录和备份可能含有聊天、笔记和入群验证资料。

macOS 和 Linux 通过文件锁阻止同一状态目录内相同 AppID 的第二个进程。健康记录带有本次启动的随机标识，异常退出后旧记录立即失效。`kasumi health --stopped` 在锁已释放时返回 0，启动、运行或收尾期间返回 3。锁文件本身可以长期存在，请勿在运行中删除。使用不同状态目录或独立容器卷时，仍需手动避免重复启动。

## 后台启动与回滚

在 macOS 或 Linux 上，从准备好 `.env` 的源码目录执行。第一次使用前，请让原先的前台进程退出，或停用相同 AppID 的其他部署。若本机检测到独立网关，命令会在构建前停止，不会接管它。

```bash
uv run --locked kasumi --check
uv run --locked kasumi up
uv run --locked kasumi status
tail -F ~/.kasumi/background/kasumi.log
```

- 首次启动和更新都用 `up`。每次按工作区当前源码和 `uv.lock` 构建独立环境，包含本地未提交的源码改动。不会执行 Git 拉取、提交或推送。更换过 `KASUMI_HOME` 时请使用 `status` 显示的日志路径。指定 TOML 时在子命令前加 `--config 路径`，后续管理命令沿用同一工作目录和配置。
- 终端会等到检查结束。后台进程与终端分离，关闭终端后继续运行。此模式不注册开机启动项，也不在进程崩溃后反复拉起。需要随登录启动可使用下文的 macOS 用户服务。
- `uv run --locked kasumi up --timeout 180` 调整等待旧版空闲和等待新版就绪的时限，单位为秒，默认 120。构建、离线配置检查、日志权限、空闲检查或备份失败时保留旧进程。
- [发布流程](../src/kasumi/release.py)和[后台进程控制](../src/kasumi/daemon.py)使用 `$KASUMI_HOME/background/`，默认在 `~/.kasumi/background/`。同一时间只能执行一次发布。启动前用 SQLite 在线备份现有数据库到 `backups/`，等待旧进程收尾和服务锁释放，再原子替换 `current` 链接。切换期间 QQ 会短暂断线，无法保证平台补发其间的消息。
- 启动成功需要本次后台进程持有运行锁，且新 QQ 实例连续就绪 6 秒并更新心跳。提前退出、超时、稳定期断线或心跳停止时，先清理失败的候选进程，恢复原链接并重新验证旧版。自动恢复成功仍返回非零，表示本次升级没有成功。首次启动没有可回滚版本，失败时取消链接并保留日志。
- `uv run --locked kasumi rollback` 切回 `previous` 并检查连接。`uv run --locked kasumi down` 等待后台进程收尾退出，保留版本和状态。控制命令通过本地锁和本次启动标识识别进程。请勿手动删除运行中的锁文件。
- 发布只切换程序。配置、密钥和数据库都沿用当前值。若新旧版本都无法登录，请先核查这些配置和日志。旧环境保存在 `background/releases/`，旧版本和数据库快照不会自动删除。请按需检查磁盘空间，保留当前、上一版本和需要的备份。

### 主人从 QQ 重启

私聊发「请重启一下」，群里直接 @ 后发「重启一下吧」。只认当条消息发送者在 `[access].owners` 中的 OpenID。命令处理不调用模型，其他群管理权限保持不变。正在发布、配置不通过、权限已撤销或 QQ 未确认发送回执时会保留当前进程。正常重启会等待在途任务收尾，沿用原启动参数和 Python 环境。用 `up` 安装的版本不会因编辑了源码而改变，更新代码请再次执行 `up`。

### 离线发布演练

本地已有锁定依赖和构建工具的 uv 缓存时，可执行 `uv run --locked python tests/daemon_smoke.py`。脚本在临时副本中替换 QQ 网关和回执，检查独立构建、主人重启、只改源码的更新、失败自动恢复、手动回滚和停止。没有正式 QQ 或 OpenAI 请求。

## Docker Compose

在项目目录准备 `.env`，首次运行按 [README](../README.md#docker-compose) 初始化。Compose 以 UID 10001 运行，不开放入站端口。镜像包含 FFmpeg、antiword 和 Git。需要仓库读取时把单独的可公开 Git 副本以只读方式挂载到配置的绝对路径，并确保运行用户可以读取。不要挂载个人家目录、SSH 配置和 Docker 套接字。

```bash
docker compose config --quiet
docker compose build
docker compose run --rm kasumi --check
docker compose up -d --wait --wait-timeout 120
docker compose exec kasumi kasumi health --idle
docker compose logs --tail 80 kasumi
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
