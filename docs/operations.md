# 运行与升级

同一 AppID、同一份状态库只运行一个 QQ 网关。离线检查不会连接 QQ 或 OpenAI，健康检查则需要已运行的服务。日志不应公开。私有目录和备份可能含有聊天、笔记和入群验证资料。

macOS 和 Linux 通过文件锁阻止同一状态目录内相同 AppID 的第二个进程。健康记录带有本次启动的随机标识，异常退出后旧记录立即失效。`kasumi health --stopped` 在锁已释放时返回 0，启动、运行或收尾期间返回 3。锁文件本身可以长期存在，请勿在运行中删除。使用不同状态目录或独立容器卷时，仍需手动避免重复启动。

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
