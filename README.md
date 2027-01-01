<h1 align="center">
  <img src="docs/assets/kasumi.svg" alt="Kasumi" width="100%">
</h1>

<p align="center">
  <strong>一只可以自己部署的 QQ 机器人。私聊直接说，群里 @ 她。</strong>
</p>

<p align="center">
  <a href="https://github.com/AhsokaTano26/kasumi/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/AhsokaTano26/kasumi/actions/workflows/ci.yml/badge.svg?branch=main"></a>
  <a href="pyproject.toml"><img alt="Python 3.12+" src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&amp;logoColor=white"></a>
  <a href="https://q.qq.com/"><img alt="QQ OpenAPI v2" src="https://img.shields.io/badge/QQ-OpenAPI%20v2-EC6589"></a>
  <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/License-MIT-6E62B5"></a>
</p>

<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="docs/usage.md">命令手册</a> ·
  <a href="docs/configuration.md">配置指南</a> ·
  <a href="docs/operations.md#docker-compose">Docker</a> ·
  <a href="#文档导航">全部文档</a>
</p>

Kasumi（香澄）能看懂你引用的图片，记住私聊里的约定，也能在长任务进行时另开分支接着聊。她的语气参考户山香澄，你可以分别[定制私聊和群聊人格](docs/configuration.md#香澄和主人)。

她通过 **QQ 官方 WebSocket** 接收消息，调用 **OpenAI API** 理解文字和图片，再通过 QQ OpenAPI 回复。部署在自己的电脑或服务器上即可，无需开放入站端口。

> **群聊示例**<br>
> **小林**　（引用一张排练时间表）`@Kasumi` 哪天五个人都能来？<br>
> **香澄**　周五晚上七点到九点！最后半小时刚好够我们从头合一遍♪<br>
> **小林**　`@Kasumi` 那帮我写句群通知，提醒大家带谱子。<br>
> **香澄**　周五晚七点到九点排练，最后半小时合全曲。谱子记得带上哦！

## 在 QQ 里试试

普通聊天无需命令。在 QQ 里，所有获准聊天的成员都可以用 `/a quota` 查自己的额度。**其余 `/a` 和 `/k` 命令仅限[已配置的主人](docs/configuration.md#香澄和主人)**，群管理员和免额度成员也遵守这条规则。

| 想做什么 | 试着发一条消息 |
| --- | --- |
| [阅读群文件](docs/configuration.md#群文件阅读)（需开启） | 引用排练安排的 PDF，发「@Kasumi 整理一下每个人的到场时间」 |
| [回顾群友的变化](docs/configuration.md#补录群历史)（需授权历史） | 「@Kasumi 小夏从入群到现在，常聊的话题有什么变化？」 |
| [回忆一起聊过的事](docs/companion.md)（需开启） | 「还记得上次给琴房起的名字吗？」或者直接告诉她「这个梗就别再提啦」 |
| [听听她的想法](docs/companion.md#她自己想到的点子)（需开启） | 「为什么后来改了主意？」「你最近有什么新点子？」 |
| [画图和改图](docs/configuration.md#按需画图和改图)（需开启） | 「画一张黄昏的露天演出海报」，或引用图片说「把舞台灯光换成粉色」 |
| [收藏表情包](docs/configuration.md#表情库)（主人） | 引用图片说「@Kasumi 收藏这张表情包」。主模型看图标注情绪、梗意和场景，正常回复和主动接话都能选用 |
| 接着聊上次的话题 | `/a ls` 查看会话，按固定编号用 `/a #2` 切回去 |
| 让长任务继续，顺便问个问题 | `/a fork 如果排练室只剩一小时，先练哪段？` |
| 留一条跨会话的私聊笔记 | `/a remember 我每周三晚上有吉他课` |
| 让回复短一点 | `/a bubbles short`，也可以用 `/a bubbles reset` 恢复默认 |
| 看看还能聊多少 | 群里发 `@Kasumi /a quota` 查看[个人额度](docs/configuration.md#个人额度)百分比和恢复时间。全量接收的指定群可免 @，私聊可查金额 |
| 在后台准备材料 | 主人私聊发送 `/a bg 列一份演出前的设备检查清单`，用 `/a jobs` 看进度 |

在群里请用 QQ 的 @ 菜单选中机器人，手打名字不会触发回复。主人可发送 `/a help` 查看帮助，也可查阅[完整命令表](docs/usage.md#命令速查)。

## 快速开始

准备 [uv](https://docs.astral.sh/uv/)、[OpenAI API 密钥](https://platform.openai.com/api-keys) 和 [QQ 开放平台](https://q.qq.com/) 的 AppID、AppSecret。QQ 应用需开通 WebSocket 接入及私聊、群聊 @ 事件。以下命令适用于 macOS 和 Linux。还没有 QQ 应用？可以先[在终端试聊](#只试-openai)。

### 1. 下载并初始化

```bash
git clone https://github.com/AhsokaTano26/kasumi.git
cd kasumi
uv sync --locked
cp -n .env.example .env
chmod 600 .env
uv run --locked kasumi init
```

`init` 在当前目录的 `.kasumi/` 补齐配置和人格文件，保留已有内容。聊天记录保存在 `.kasumi/state/kasumi.sqlite3`。以后请从同一目录启动和管理机器人。旧版用户请先看[如何沿用或迁移原数据](docs/configuration.md#从旧版迁移)。

编辑当前目录的 `.env`，把下面三个值换成自己的凭证。其他选项见 [.env.example](.env.example)。

```dotenv
QQ_BOT_ID=你的AppID
QQ_BOT_SECRET=你的AppSecret
OPENAI_API_KEY=你的OpenAI密钥
```

默认使用 OpenAI Responses API 和 `gpt-5.4-mini`。如需换模型，在 `.env` 中设置 `OPENAI_MODEL`，详见[模型配置](docs/configuration.md#模型接口和流式回复)。

### 2. 检查配置并启动

> [!IMPORTANT]
> 默认允许所有能联系机器人的用户私聊或在群里 @ 她，模型调用可能产生费用。公开使用前请设置[用户和群白名单](docs/configuration.md#聊天准入)。请勿提交 `.env` 或公开聊天数据库。

默认每人最近 5 小时可用 0.50 美元，最近 7 天可用 2.50 美元，按模型成本估算。所有群和私聊共用一份个人额度，主人豁免。将成员的用户 OpenID 填进 `[access]` 下的 `unlimited_users`，可以单独免除其个人额度和共享预算限制，其他权限仍按普通成员处理。可在 `kasumi.toml` 的 `[quota]` 段[调整个人限额](docs/configuration.md#个人额度)，也可为所有普通用户设置[按天开放的共享预算](docs/configuration.md#普通用户共享预算)。

知道剩余预算和到期日时，主人可以私聊发送 `/a quota set 2030-04-21 30.00`。Kasumi 会按剩余天数和活跃人数[自动计算共享预算和个人限额](docs/configuration.md#按到期日和余额自动分配)，发送 `/a quota` 可查看分配结果。

```bash
uv run --locked kasumi --check
uv run --locked kasumi up
```

`--check` 只做离线检查。`up` 构建独立版本，在当前终端显示连接、心跳、任务和模型用量，下方滚动显示本次启动以来的实时日志。**按 Ctrl+C 会停止服务。** 同一 AppID 只运行一个实例。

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
  搜索   7 次                              缓存命中 62.5%  读取 70,000 / 112,000
  ───────────────────────────────────────────────────────────────────────────
  Ctrl+C  停止 Kasumi 并退出                                         10:46:40
  实时日志 ──────────────────────────────────────────────────────────────────
  10:46:36 INFO  收到消息 #12 GROUP_MESSAGE_CREATE 群聊 直接 @
  10:46:36 INFO  群上下文 #12 近期发言=3 引用=0
  10:46:39 INFO  #12 生成完成  3208ms  入 5310  出 38  缓存 3200  搜索 0
  10:46:40 INFO  发送成功 #12 群聊 Markdown seq=1
```

</details>

### 3. 发出第一条消息

等面板显示 **QQ WebSocket 在线**，私聊发送 `/a quota` 测试收发，再问一句「今天想弹什么歌？」测试模型。

**设置主人（可选）**　编辑 `init` 创建的 `.kasumi/kasumi.toml`。如果启动目录已有 `kasumi.toml`，优先编辑那一份。在已有的 `[access]` 段中，把 `owners = []` 改成 `owners = ["你的用户OpenID"]`。请先[在本机核实 OpenID](docs/configuration.md#香澄和主人)，别填 QQ 号码。保存后重启，再私聊发 `/a id` 确认身份。自定义了目录时，先确认[哪份配置生效](docs/configuration.md#配置文件与数据目录)。

### 只试 OpenAI

先按第 1 步下载并初始化，在 `.env` 中只填 `OPENAI_API_KEY`，然后在项目目录执行以下命令。

```bash
uv run --locked kasumi --check chat
uv run --locked kasumi chat
```

终端会话独立于 QQ，使用主人私聊人格。输入 `/a new` 换个话题，`/exit` 退出。也可以用 `uv run --locked kasumi chat "你是谁？"` 只问一次。

## 运行与更新

| 场景 | 在项目目录执行 |
| --- | --- |
| 在当前终端查看运行面板 | `uv run --locked kasumi up` |
| 关闭终端后继续运行 | `uv run --locked kasumi up --detach` |
| 在另一终端查看版本、连接和日志路径 | `uv run --locked kasumi status` |
| 切回上一版本 | `uv run --locked kasumi rollback` |
| 停止由 `up` 启动的服务 | `uv run --locked kasumi down` |
| 开发时直接运行源码，查看实时日志 | `uv run --locked kasumi run` |

### 用 QQ 重启

主人可以私聊说「重启一下吧」，或在群里直接 @Kasumi 说同一句话。用 `up` 启动的实例会检查本地源码和当前 Git 分支的上游。工作区干净且能快进时会自动更新。有代码变化就构建新版本，连接检查失败会尝试回滚。请只使用可信的源码和上游分支。详见[升级与回滚](docs/operations.md#主人从-qq-重启)。

> **重启前**<br>
> ⭐ 让星光在琴弦上歇一会儿吧。香橙去重启一下，帮我记住这一拍哦♪
>
> **重新上线后，回复发起重启的群**<br>
> ⭐ 星光落回琴弦，香橙重新上线啦！我们从刚才那一拍接着唱吧♪

### 让 Kasumi 排查运行问题

在 `.env` 设置 `KASUMI_DIAGNOSTICS=true` 并重启。主人私聊发 `/a diagnose` 可直接查看本次运行的用量和[缓存命中率](docs/operations.md#缓存命中率)，无需模型请求。

发「帮我查一下缓存命中率为什么这么低」或 `/a diagnose 为什么引用图片没读到`，Kasumi 可以结合脱敏日志和当前版本的源码回答。群里需要主人直接 @，只显示结论。群里有明确的图片下载失败记录时可直接由本机答复，其他排查可能调用模型。详见[只读排查](docs/operations.md#只读排查)。

### 让 Kasumi 修改自己的代码

默认关闭。用可信的 Git 仓库启动 `up`，配置好主人，再在 `.env` 设置 `KASUMI_SELF_EDIT=true` 并重启。开启后，主人可在私聊或群内直接 @ 发送「改代码：优化短气泡的断句，尽量保留完整句子」。

其他人的需求只会登记。主人可用「改码列表」「查看改码 编号」核对原文，再发「批准改码 编号」或「拒绝改码 编号」。每次批准只对一条需求有效。

获准后，Kasumi 会把需求和相关源码片段交给已配置的模型，可能产生 API 费用。检查通过后自动升级，启动失败会尝试恢复。启用前请阅读[改码范围、风险与回滚](docs/operations.md#主人授权改码)。

## 文档导航

| 主题 | 从这里开始 |
| --- | --- |
| 日常聊天 | [会话与分支](docs/usage.md) · [后台任务](docs/usage.md#独立后台任务) · [智能气泡](docs/usage.md#智能气泡) · [QQ Markdown](docs/usage.md#qq-原生-markdown) |
| 群聊与记忆 | [群上下文与引用](docs/usage.md#群聊上下文和引用) · [低频接话](docs/configuration.md#低频接话) · [自己的经历、反思与主动联系](docs/companion.md) · [私聊笔记](docs/configuration.md#长期记忆) · [归档与画像](docs/configuration.md#长期归档与个人画像) · [人物档案与时间线](docs/long-term-memory.md) · [后台整理](docs/configuration.md#后台记忆整理) · [按需查历史](docs/tools.md#可选的本地历史搜索) |
| 模型与工具 | [配置模板](src/kasumi/templates/kasumi.toml) · [联网搜索](docs/configuration.md#按需联网) · [画图和改图](docs/configuration.md#按需画图和改图) · [图片和附件](docs/configuration.md#图片和附件) · [工具与群管理](docs/tools.md) |
| 部署与排障 | [终端和后台运行](docs/operations.md) · [Docker Compose](docs/operations.md#docker-compose) · [macOS 服务](docs/operations.md#macos-用户服务) · [日志解读](docs/operations.md#日志与排障) |
| 实现与对照 | [消息流程](docs/architecture.md) · [Agent Harness](docs/madoka-current.md) · [54 项功能对照](docs/implementation.md) · [QQ 官方接口范围](docs/qq-coverage.md) |

**数据范围**　默认按聊天和发送者分开保存会话。模型会收到当前问题、相关上下文和适用的附件。群共享上下文、长期归档、个人画像、联网搜索、画图和群管理默认关闭。开启画像后，同一人的部分偏好默认可跨聊天使用。启用前请阅读[数据与权限说明](docs/configuration.md#长期归档与个人画像)，并告知群成员。

想让 Kasumi 在几个熟悉的群里认出同一人，可以单独配置[跨群回顾](docs/long-term-memory.md#同一成员的跨群回顾)，群内称呼以提问群为准。维护者可在本机查看自动更新的 `memory/people/INDEX.md`，也可以[复核旧画像和记忆](docs/long-term-memory.md#复核已有记忆)。

## 开发与验证

测试使用临时目录和本机模拟服务，无需 QQ 或 OpenAI 凭证。更多验证步骤见[架构说明](docs/architecture.md#验证清单)。

```bash
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest -q
uv build --no-sources
```

## 致谢

感谢 [@majmadoka](https://github.com/majmadoka) 和 [Madoka](https://github.com/majmadoka/madoka) 的贡献者。Kasumi 参考了 Madoka 的连续消息合并、分支交接、后台唤醒和原子升级设计，用 Python 独立实现。最初的[源码对照](docs/madoka-comparison.md)保留了对应的上游实现链接。

[MIT License](LICENSE) · Copyright 2026 Tano
