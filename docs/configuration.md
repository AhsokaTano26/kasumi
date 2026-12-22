# 配置与数据

[返回首页](../README.md) · [配置模板](../src/kasumi/templates/kasumi.toml) · [环境变量示例](../.env.example) · [准入](#聊天准入) · [画像](#长期归档与个人画像) · [联网](#按需联网) · [画图](#按需画图和改图) · [附件](#图片和附件)

## 配置文件与数据目录

在终端执行 `kasumi` 时，默认数据目录是当前工作目录下的 `.kasumi/`。首次运行 `up`、`run` 或 `chat` 会按需创建，`init` 只补齐缺少的模板。换到另一个目录启动会使用独立的数据。请在同一个目录管理同一只机器人，避免重复登录。运行 `uv run --locked kasumi --check` 可以离线查看实际数据目录和数据库路径。

`KASUMI_HOME` 可指定整个数据目录，`KASUMI_STATE_DIR` 只指定数据库、QQ 状态和网关锁所在的目录。相对路径均从启动目录算起。配置查找顺序为 `--config 路径`、`KASUMI_CONFIG`、启动目录的 `kasumi.toml`、数据目录的 `kasumi.toml`，全部缺省时使用内置默认值。指定配置文件不会改变数据目录。进程变量优先于启动目录的 `.env`，二者覆盖对应的 TOML 选项。修改配置后重启，修改人格、记忆和表情后下一轮生效。

下表中的路径均相对于数据目录。请将整个 `.kasumi/` 和 `.env` 保留在本机，避免公开、提交或随源码清理。

| 文件 | 用途 |
| --- | --- |
| [kasumi.toml 模板](../src/kasumi/templates/kasumi.toml) | 模型、权限、合并延迟、并发、图片和 PDF 设置 |
| [SOUL.md](../src/kasumi/templates/SOUL.md) | 主人私聊和本地终端人格 |
| [SOUL_LIGHT.md](../src/kasumi/templates/SOUL_LIGHT.md) | 普通私聊和全部群聊人格 |
| `memory/<AppID>/<用户OpenID>.md` | 只在对应账号的私聊中读取，最多 4000 字符。终端使用 `memory/terminal/local.md` |
| `memory/<AppID>/<用户OpenID>/*.md` | 按问题检索这位用户的个人资料，仅对应私聊可用 |
| `memory/owner/*.md` | 仅主人私聊和终端可检索的资料 |
| `memory/shared/*.md` | **所有获准私聊和群都可检索**，只放可公开的资料 |
| `stickers/smile.png` | 可公开发送的 PNG、JPEG、WebP 或 GIF 表情，每个不超过 4 MB。模型可用 `[sticker:smile]` 发送 |
| `state/kasumi.sqlite3` | 本地会话、模型选择、去重记录、已启用的历史和画像。可用 `KASUMI_STATE_DIR` 指定目录 |
| `backups/` | 原子升级前自动生成的 SQLite 快照 |
| `changes/<编号>.diff` | [主人授权改码](operations.md#主人授权改码)在写入前保存的源码差异，可能含有私有代码 |
| `background/kasumi.log` | `up` 启动的服务日志 |
| `background/releases/` | `up` 构建的独立运行环境 |

### 从旧版迁移

旧版默认把数据存在 `~/.kasumi/`。为避免把其他机器人的聊天、画像和权限带入当前项目，新目录不会自动导入旧数据。想继续用旧目录时，在启动目录的 `.env` 中设置 `KASUMI_HOME=~/.kasumi`。已有独立的 `KASUMI_STATE_DIR` 时，请同时核对它指向的数据库。

要把默认数据库迁入当前目录，先在原面板按 Ctrl+C 或用原配置停服。以下命令适用于旧版默认路径、当前目录尚无数据库且未自定义上述两个变量的情况。确认停服命令成功后再执行备份。备份会校验 SQLite 完整性并拒绝覆盖已有文件。

```bash
KASUMI_HOME="$HOME/.kasumi" uv run --locked kasumi health --stopped
mkdir -p -m 700 .kasumi
KASUMI_HOME="$HOME/.kasumi" uv run --locked kasumi backup .kasumi/state/kasumi.sqlite3
uv run --locked kasumi --check
```

启动前按需复制原目录里的 `kasumi.toml`、`SOUL*.md`、`memory/`、`stickers/` 和 `backups/`，核对主人与群授权。保留原目录，等验证完成后再决定是否清理。旧版运行环境含绝对路径，使用 `kasumi up` 重新构建即可。请勿复制旧进程的锁、心跳或版本链接。

## 单独指定 DNS

默认使用操作系统的域名解析。在启动目录的 `.env` 设置 `KASUMI_DNS_SERVER=192.168.1.1`，或在 `kasumi.toml` 的 `[service]` 下设置 `dns_server = "192.168.1.1"`。环境变量优先。请使用部署机器能直接访问的 DNS 服务器 IP，端口为 53。首次从旧版升级时优先使用 `.env`，旧版会忽略新变量。

重启后，`run`、`up` 启动的机器人和 `chat` 的异步网络请求会直接向指定服务器查询域名，包括 QQ、附件下载和模型接口。UDP 超时或暂时不可用时会改用 TCP 查询同一台服务器。两种方式都失败时不会转回系统 DNS。HTTP 地址、TLS 证书校验、代理和 IP 路由保持原样。Git、uv 和其他进程仍使用各自的网络设置。

`kasumi --check` 只校验配置，不发送 DNS 请求。启动日志会显示生效的 DNS 地址。要恢复系统解析，移除两处设置后重启。

## 表情库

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

## 聊天准入

主人管理权限限于私聊。主人还可在已准入的群内直接 @ Kasumi 请求重启或授权已启用的改码功能。QQ 官方的 OpenID 是字符串，和个人 QQ 号码不同。示例中关闭群聊，只允许主人和指定好友私聊。请直接修改已有的 `[access]` 段。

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

## 个人额度

默认对普通 QQ 用户启用两段滚动限额。修改启动目录实际使用的 `kasumi.toml`，重启后生效。旧版配置没有这一段时也使用下列默认值。金额单位为美元，支持最多六位小数。

```toml
[quota]
enabled = true
five_hour_usd = 0.50
weekly_usd = 2.50
```

**如何恢复**　每笔用量分别占用 5 小时和 7 天的额度，两个窗口都能容纳下一次请求时才可继续。比如周三下午 3 点结算的用量，周三晚上 8 点退出短窗口，下周三下午 3 点退出周窗口。无需等到周一或午夜。查询 `/a quota`、本地命令和仅归档的消息不产生模型费用。余额不足时仍可查询。

**群内查询**　发送 `@Kasumi /a quota`，或在全量接收且已列入 `[qq].full_groups` 的群里单独发送 `/a quota`。群成员能看到发起人跨群和私聊合计的两个剩余百分比、预计恢复时间和共享额度状态。具体美元金额只在私聊显示，群里不标注豁免身份。额度不足也能查，仍遵守消息频率限制。

**谁共享额度**　同一 AppID 下，按发言者的 OpenID 跨群和私聊合计。QQ 在不同场景给出不同 OpenID 时，仅用发送者本人的有效 `union_openid` 关联。有冲突时停止关联，缺少可靠关联时按各自的 OpenID 统计。不同 AppID 分开计算。只有当前应用的 `access.owners` 本人和本地终端豁免个人额度和 `chat.max_per_minute` 频率限制。别名、关联账号、群角色和引用来源都不能授予豁免。其他聊天权限、并发和工具安全限制照常生效。

**成本如何计算**　按每次模型请求的用量分别结算。普通输入、缓存读、30 分钟和 12 小时写入分别计价。输出已包含推理 Token。以 GPT-6.3 Astra 标准短上下文为例，每百万 Token 的普通输入、缓存读、两种写入、输出分别为 8、0.40、10、20、40 美元。单次输入超过 272,000 Token 时整次使用长上下文费率。联网搜索每次另加 0.01 美元，检索内容随接口返回的输入用量计入。比如 10,000 输入中有 7,000 缓存读、1,000 短写入，加上 100 输出和一次搜索，合计约 0.0428 美元。费率依据 2026-12-17 的 [OpenAI 标准价](https://developers.openai.com/api/docs/pricing/)和[缓存计价说明](https://developers.openai.com/api/docs/guides/prompt-caching/)。[本地费率表](../src/kasumi/runtime/pricing.py)未列出的模型按 GPT-6.3 Astra 估算。

**请求和结算**　发送前按文本、附件、工具和输出上限预留费用。余额较少时自动下调本次输出上限，仍不够时提示缩短内容或等待恢复。并发请求共用余额，分支、分类、工具续轮、转写和已授权的图像请求分别检查。实际返回用量后释放多余预留。已经产生的用量即使回答中断或 QQ 投递失败也会保留。请求失败且没有用量时释放预留，成功但缺少完整用量时按本地估算扣减。进程异常退出后，未结算的预留最多占用 6 分钟。

这是每人的本地成本估计。分词、缓存命中、附件、搜索次数和兼容接口账单都可能与预估不同，单次结算可能超出预留或预算，超出部分会占用余额直到到期。多人总支出还取决于使用人数和主人用量。

**存储**　额度单独保存在同一 SQLite 数据库里，记录账号和关联标识的摘要、时间、金额和预留状态。额度表不含群号、聊天正文或密钥。从启用后的第一笔请求开始累计，不追溯旧日志。重启、切换模型、新建会话或 `/a clear confirm` 都不会重置。已满 7 天的用量即时退出计算，过期记录在后续消息触发的定期清理中删除。

## 按到期日和余额自动分配

主人私聊直接发送 `/a quota set 2030-04-21 30.00`，就能用到期日和当前剩余美元设置普通用户的额度。请单独发送纯文本。群里、其他用户的私聊以及引用和转发都不能修改。发送 `/a quota` 查看结果。

也可以在运行机器人的目录里操作。以下三条命令分别预览、保存和查余额，都不需要连接 QQ 或调用模型。

```bash
uv run --locked kasumi --check quota set 2030-04-21 30.00
uv run --locked kasumi quota set 2030-04-21 30.00
uv run --locked kasumi quota
```

**如何分配**　按北京时间计算，包含设置当天，截止到期日零点。预留 10% 应对估算误差，其余按自然日等分。每天零点增加可用金额，未用完的部分在本期累积。个人限额按设置时共享账本最近 7 天有结算记录的普通用户人数计算，跨群和私聊去重。没有共享记录或人数不足 7 时按 7 人分摊，避免新实例把多日的份额集中给一个人。人数和个人上限在本次设置有效期内保持不变。

例如 4 月 1 日登记普通用户剩余 30 美元，4 月 21 日零点到期，近一周有 30 人实际使用。

| 项目 | 算法 | 示例 |
| --- | --- | --- |
| 本期可分配金额 | 剩余金额 × 90% | $27.00 |
| 每日开放 | 可分配金额 ÷ 20 个自然日 | $1.35 |
| 每人滚动 7 天 | 每日开放 × 7 ÷ 30，剩余不足 7 天按实际天数算 | $0.32 |
| 每人滚动 5 小时 | 未取整的周额度 × 60% | $0.19 |

两项个人上限各自四舍五入到美分，不足一美分时保留更高精度。所有普通用户仍受同一份共享预算约束。估算和实际账单可能存在差异。

**更新与到期**　填写的是普通用户尚可使用的余额，主人和后台整理单独计费。Kasumi 不会从服务商查询账户余额。设置后立即生效，记录保存在当前 AppID 的 SQLite 数据库里。重启或重复提交相同日期和金额都不会重新发放。金额或日期改变时，以新填的余额重新分配，已经结算的费用不再从新余额扣除，未结算的请求继续占用额度。个人过去 5 小时和 7 天的使用记录不清零。填 0 可以暂时停止普通用户的新付费请求。

自动分配需要 `quota.enabled = true`，有效期内优先于配置文件里的个人额度和共享预算。到期后恢复原有配置，例如原先设置了每月 11 日重置，1 月 11 日零点会进入新的月度预算。未配置 `quota.shared` 时，到期后仅保留原有个人限额。新版本首次上线需要重启一次。

## 普通用户共享预算

可选。在 `kasumi.toml` 中调整已有的 `[quota]`，并增加 `[quota.shared]`。同一 AppID、同一数据库内的普通用户在所有群和私聊共用这笔钱。主人和本地终端的请求不扣减共享预算。未配置 `[quota.shared]` 时仅限制个人，`[quota].enabled = false` 会关闭两种限额。

```toml
[quota]
enabled = true
five_hour_usd = 0.12
weekly_usd = 0.20

[quota.shared]
first_day = 2026-12-17
reset_day = 11
budget_usd = 20.00
reserve_usd = 2.00
```

- **首期**　按北京时间从 2026 年 12 月 17 日到 2027 年 1 月 10 日，共 25 天。20 美元中留出 2 美元应对估算偏差，其余每天零点开放 0.72 美元。未花完的额度可在本期内累积，元旦不重置。开始日期之前普通用户不能调用模型。
- **重置**　每月 11 日零点开始新一期，余额不结转。1 月 11 日到 2 月 10 日共 31 天，每天约开放 0.5806 美元，整期仍合计 18 美元。若重置日超过当月天数，取当月最后一天。个人 5 小时和 7 天的窗口始终逐笔恢复。
- **扣费**　每次请求同时检查个人和共享余额，在同一笔数据库事务中预留两份额度。结算时各记同一笔实际用量的估算费用。跨零点的请求计入发起时的共享周期。共享记录仅存应用标识摘要、预留编号、时间、金额与结算状态，通常超过 32 天后清理。自动分配仍需使用的记录会保留至到期。个人记录过期不影响共享余额。
- **查询**　先用 `uv run --locked kasumi --check` 查看限额和下次重置时间。主人私聊发 `/a quota` 可查看本期已用、处理中、当前可用和含待开放额度的本期余量。普通用户只看自己的金额和共享额度是否可用。群里不公开金额。

本地估算与服务商最终账单可能有出入。预留的 2 美元不会发放，也不能保证账单绝不超支。主人使用同一 API 账户时仍会消耗账户余额。独立数据库之间不共享记账，切换机器时应沿用同一份最新数据库。

**兼容旧版回滚**　也可将上面的完整配置单独保存在 `.kasumi/quota.toml`，在启动目录的 `.env` 指定 `KASUMI_QUOTA_FILE=./.kasumi/quota.toml`。文件只接受非空的 `[quota]` 及其子表，整体覆盖主配置的额度设置。指定的文件无法读取或校验失败时，新版会停止启动。Compose 需指定容器内可读的路径，例如 `/var/lib/kasumi/quota.toml`。不支持此功能的旧版会忽略这个环境变量，回滚到旧版后相应限额不生效。

## 香澄和主人

默认语气参考[《BanG Dream!》的户山香澄](https://bang-dream.com/artist/poppinparty/toyama-kasumi/)。她会跟着朋友分享喜悦，也会在对方疲惫时安静陪伴。内置的[角色说明](../src/kasumi/templates/KASUMI.md)与默认的私聊、公开人格配合使用。如果自定义了私有目录内的 `SOUL.md` 或 `SOUL_LIGHT.md`，对应场景以你写的人格为准。

私聊发送 `/a id`，把返回的用户 OpenID 填到当前生效配置的 `[access]` 段，如 `owners = ["你的用户OpenID"]`，重启后再私聊 `/a id` 确认身份。主人名单默认是空的。只填写你确认的账号，不会根据首位联系人、昵称、群职务或聊天里的自称认主。

在主人私聊中，香澄知道对方是主人。群里发言者的 OpenID 与配置匹配，或共享画像能通过 QQ 关联到主人的私聊身份时，她也能认出对方，仍使用公开人格和群权限。给模型的身份提示不含主人名单，且要求在群里保密。主人笔记、主人专属工具和管理权限仍限于主人私聊或本地终端各自支持的范围。

只有一位主人时，可以在 `[access]` 下设置 `owner_name = "Aki"`，或用 `.env` 中的 `KASUMI_OWNER_NAME` 覆盖。模型在认出主人时会优先使用这个称呼。只有主人本人私聊时才确认主人身份。群里只用称呼，其他人的身份提示中不附带这项配置。称呼不参与鉴权。对于常见的直接询问和猜测，群里与其他人的私聊会在本地回复同一句话。其他问法由模型遵循身份提示处理。

主人还可以在私聊或群里直接 @ [请求重启](operations.md#主人从-qq-重启)，或在开启后[授权改码](operations.md#主人授权改码)。这两项都要求当前消息的发送者 OpenID 命中主人名单。

## 长期记忆

`/a remember 演出日期是六月十日` 会创建一条私聊笔记。换会话和重启后仍可使用，笔记与聊天历史分开存储。`/a forget` 仅删除指定笔记，已写入其他历史的文字仍按历史策略保留。私聊笔记命令不会调用模型。

每轮在本地按关键词和中文相邻字检索相关段落，优先匹配问题，剩余空间可放最近保存的个人偏好。每个资料目录最多读 32 份 Markdown，每份前 16000 字符。默认最多选 8 条、合计 2000 字符。超过对话窗口的旧问答会压缩成原会话内的简短摘录，默认另留 1200 字符。摘录会丢失细节，重要约定可显式记入笔记。

用 `[memory]` 的 `recall_chars` 和 `summary_chars` 调整两个预算，设为 0 分别关闭。`enabled = false` 关闭记忆读取、添加和自动摘要。`history_turns = 0` 不保留新问答和自动摘要，仍能使用显式保存的笔记。相关片段会随当前请求发送给模型。所有本地记录均为明文。

## 后台记忆整理

几天前群里先约好在南门集合，后来有人提议改到东门，最后发起人确认了。开启整理后，下次问「明天在哪儿碰头」时，Kasumi 可以直接看到最后的安排。问「怎么改过来的」时，可以回看每一版及其依据。没有确认的提议应保留为待定，分歧和推测分别标注。

整理也会留意日常聊天中反复出现的信息。不同类型的判断需要不同证据。

| 想了解什么 | 哪些信息可以记下来 |
| --- | --- |
| 「小夏喝拿铁一般点几分糖？」 | 一条本人明确表达的偏好就够。保留条件和否定，改口后优先参考新说法。转述、假设或玩笑不能替本人确认 |
| 「她平时在练什么？」 | 同一人在至少两个日期实际参与同一项活动。回答中标成兴趣线索，偶然提及不能证明喜欢 |
| 「群里说的蓝灯落幕是什么意思？」 | 至少两个人在不同日期用过同一短语。尽量找回最初的解释，含义不明时只描述用法 |
| 「群里谁常帮忙校对乐谱？」 | 同一对人在至少两天有能核实的直接回复。记录公开协作、讨论和答疑，避免推断亲密程度和群外关系 |

新发言可以带回同一聊天内不同批次的原话。相关性筛选在本机完成，选中的旧文字与新发言一起交给模型，每批额外选取最多 10 条、合计 1,100 字符的跨批证据。旧消息和新消息使用同一套隐藏、删除和忽略规则。已完成的历史扫描不会因换提示词自动重跑。

**模板默认关闭付费整理。** 开启后，Kasumi 会把允许范围内的既有归档和新增用户文字分批交给 OpenAI，即使没人 @ 也会处理。请先告知相关聊天对象。每个群和主人私聊各自独立。群成员的普通私聊不参与后台整理。使用 QQ 的发言索引核实引用，整理请求中用临时代号代替账号和群名片，跳过管理命令、附件、嵌入的引用正文、机器人回答和可识别的密钥等内容。正文可能仍含个人信息，请依照实际情况选择范围。

先设置[长期归档及检索范围](#长期归档与个人画像)，再修改已有的 `[memory.observer]` 段。下面示例给整理单独分配每月 1 美元。

```toml
[memory.observer]
groups = ["已授权群的OpenID"]
owner_private = true
model = "gpt-6-luna"
budget_usd = 1.00
reset_day = 11
batch_messages = 96
idle_seconds = 600
```

- **授权**　需要 `memory.enabled` 和 `history.record_all`。群范围与 `history.model_search_groups` 取交集。主人私聊还要开启 `history.model_search_private`。只开放历史搜索不会自动开通付费整理。停用相应范围后，已存记录不再给模型读取。
- **处理**　使用官方 OpenAI Responses，关闭服务端存储选项，不提供工具。支持 `gpt-6-luna`、`gpt-5.4-nano` 和 `gpt-5.4-mini`。旧记录按顺序处理。凑齐一批或最近发言超过等待时长就轮到该聊天。每批最多读取 96 条（可调整），单条取前 360 字符，新消息合计约 5,600 字符，另带有限的相关旧记录。事件可能漏记或归错，重要结论可用[历史工具](tools.md#可选的本地历史搜索)核对。
- **回答**　当前聊天最多附上 6 条近况，默认 `[memory].state_chars = 600`，最多占历史摘录预算的一半。剩余空间给原文。设为 0 只关闭自动附上近况。明确过期的安排退出日常近况，针对它的查询仍可看到过期标记。派生记忆存于同一 SQLite 文件，删除来源归档或移除对应画像来源时，会同时删除依赖它的版本链。
- **预算**　每个 AppID 独立计费，和个人额度、普通用户共享预算分开。每月指定日北京时间零点重置，短月取月底。请求前保守预留，收到有效用量后按[本地费率](../src/kasumi/runtime/pricing.py)结算，超时、取消或缺少用量时保留预估额。实际账单以服务商为准。额度不足会暂停新请求，现有记忆及本地查证仍可用。将 `budget_usd` 设为 0 可停止新整理。如需记入迁移前同一周期已产生的费用，可同时填写实际发生的 `opening_day = 2026-12-19` 与 `opening_usd = 0.001`，该金额只在所属周期计算一次。
- **失败处理**　遇到网络错误会延后再试。模型拒答、输出被截断或整批格式无效时，保留原文供本地查证，跳过该批并继续处理后续发言。后台不会重复提交这些文字，重启后也有效。
- **查看**　`uv run --locked kasumi --check` 只检查配置。主人私聊发 `/a memory status` 查看待扫描数量、已存版本、仅留原文的条数、四类长期信息按最新版本统计的数量、本期批次、费用和重置时间。专项验证或补提取的费用已计入整理总额。这个命令不调用模型，也不显示原文。
- **旧版回滚**　也可以把上面的 TOML 段单独存为 `.kasumi/observer.toml`，在启动目录的 `.env` 设置 `KASUMI_OBSERVER_FILE=./.kasumi/observer.toml`。该文件只接受 `[memory.observer]`，整体覆盖主配置中的同名段。不认识这个环境变量的旧版可以继续启动。

### 把引用交给整理模型

在授权群里**引用原消息或合并转发，直接 @ Kasumi**，例如「@Kasumi 让小模型把这条加入 @小夏 的画像」。目标可以是一个 QQ 提及、唯一匹配的本群名片或本群已确认的别名。重名时请直接点选群友。

只有 `access.owners` 中的发送者能提交。群必须满足上面的付费整理条件，同时开启 `history.profiles`。私聊、普通发言、转发里的指令和历史重放不能提交。无需额外配置。

1. Kasumi 在本机核对聊天、目标和原消息。转发中只有一段独立的编号引语集时，优先取这段文字，略去编者前言和评论。过滤附件、提及、已知称呼和可识别的凭据。QQ 未提供正文且本群找不到对应原文，或引用已截断时，会请你补发。
2. 主模型读取筛选后的文字，通过工具选择关注表达、话题或综合整理。后台用 `memory.observer.model` 处理。材料最多 5,600 字符，每 360 字符分段，最多 96 段。两次处理均可能产生费用。主模型按平时的主人用量计算，小模型计入现有整理预算。正文仍可能含个人信息。
3. 收到「已提交」后，提交者或当事人在原群用 `/a profile status #编号` 查结果。额度暂时不足时任务保留在队列中。重复提交相同材料会返回原编号。调用开始后遇到超时或中断，Kasumi 保留预留额度，不会自动重新付费提交。
4. 当事人用 `/a profile` 可以看到最近五份补充。摘要只在原群按需使用，标明「转述待核实」，不写入本人的跨聊天自述。提交者或当事人可用 `/a profile forget #编号` 撤销。撤销保留聊天原文，不会退回已产生的费用。群内回执和画像查询对群成员可见。

## 长期归档与个人画像

在当前生效的 `kasumi.toml` 中修改已有的 `[history]` 段，运行 `uv run kasumi --check` 核对，重启后生效。模板默认关闭归档和画像。启用前请告知相关聊天对象画像的使用范围，并限制数据库和备份的读取权限。

```toml
[history]
record_all = true
profiles = true
share_profiles = true # 开启画像时默认生效，设为 false 可按群和私聊分开
# model_search_groups = ["群OpenID"] # 在这些群里只查本群历史
# model_search_private = true # 每位用户只查自己的私聊
```

**收录范围**　保存此 AppID 实际收到、通过 `[access]` 的私聊、群 @ 和全量推送里的普通发言。保留合并前的各条正文、引用摘要、附件清单、发言者和时间，也记录超长、限流、未回复的来信。发送端按 QQ 回执逐个保存实际发出的气泡，流式回复在最后一片确认后合为一条。QQ 接收模式决定实时可见范围。部署者可用[标准 TXT 导出补录群历史](#补录群历史)。

**留存与检索**　长期记录不按天数、条数或 900 字截断。链接替换为标记，附件原件、临时地址、原始帧和密钥配置不入库。无法解析的附件保留占位。管理、笔记等操作保留命令类别，跳过参数和结果正文，清除确认不重新建档。命令记录不参加搜索。私聊可用 `/a history 关键词`，长记录用 `/a history show 123 page=2`。群成员检索、模型检索和共享群上下文仍需分别授权。关闭归档会停止新增长期记录，如需移除旧记录，请先执行清除命令。长期数据会增加磁盘和备份占用。

**让 Kasumi 自己查历史**　开启 `record_all` 后，按需启用上面两项 `model_search_*` 设置，默认均关闭。在已授权的聊天里，可以直接问「上周大家定的排练地点在哪儿？」或追问「后来为什么改了？」。群里所有获准聊天的成员都能这样询问，回答在本群可见。无需打开群管理、跨群查询或群成员手动检索权限。

**回答前自动找回相关发言**　开启 `[memory].enabled` 后，前台回答会在当前群或本人的当前私聊中，按话题、发言者、日期和引用关系查找更早的记录。简短追问可沿用同一会话的上一个问题。即使换了会话或重启，归档中的旧记录仍可匹配。此功能独立于个人画像和群聊近期窗口。群聊只使用本群的历史原文。

命中片段会连同日期、发言者和本地编号一起交给模型。普通话题最多附 3 条，回顾旧事或指定发言者时最多 14 条，分散到不同的发言日期。摘录与笔记分别计数，摘录最多为 `[memory].recall_chars` 和 2000 字中较小的值。预算低于 160 字时跳过自动摘录。检索在本地完成，不额外调用模型，摘录计入本轮输入。模型仍可用 [`qq_history`](tools.md#可选的本地历史搜索) 补查。要完全关闭模型读取归档的权限，请同时检查下述两处授权。

也可在 `.env` 里用 `KASUMI_HISTORY_SEARCH_GROUPS`（英文逗号分隔群 OpenID）和 `KASUMI_HISTORY_SEARCH_PRIVATE=true` 设置。非空环境变量优先于 TOML。旧版重启前会校验配置，首次升级可用环境变量兼容旧版，升级后再移入 TOML。用 `--check` 核对模型检索的群数和私聊开关。若另有[管理模块的历史检索授权](tools.md#可选的本地历史搜索)，两处的授权都生效。

**个人画像**　`profiles` 依赖 `record_all`。开启后，Kasumi 默认会在不同群和私聊中认出同一个人。比如你在私聊说「叫我小夏」，换到群里 @ 她，她也可以叫你小夏。你在群里说「以后叫我阿秋」，下次私聊会优先用阿秋。无需发送查询命令，也无需开放群历史检索。已有画像从下次启动起自动参与。

**如何认人**　只在[同一个机器人 AppID](https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/api-call-guide.html#唯一身份机制) 内匹配相同的发言者 OpenID。如果不同聊天中的 OpenID 不同，只有[单聊](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/c2c_message_create.html)或[群聊](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/group_at_message_create.html)发言事件提供一致的 `author.union_openid` 时才关联。保存的是带 AppID 的摘要。标识冲突时只用当前聊天的画像，不按昵称、头像、群名片、自称或被引用的人猜测身份。

**回答时共享的内容**　开启 `[memory].enabled` 后，前后台回答都可获得熟悉提示和最多 240 字的称呼、回答风格、兴趣及常聊话题。私聊偏好可能体现在公开群回复中。设 `[history].share_profiles = false` 可关闭跨聊天共享。聊天原文、私聊笔记、群名片、群角色、历史查询和工具权限仍按原范围处理。未 @ 的普通发言仅因归档不会触发下载、联网或模型调用。

**查看和纠正**　发言统计和自述来源按原聊天保留。只从发言者本人的正文识别自述，引用、转发、模型回复和操作命令不作为自述。规则可能误判。在原聊天中用 `/a profile` 查看来源，`/a profile forget #编号` 移除该条自述，`/a profile clear confirm` 清除该处的画像。移除的来源退出共享，其他聊天保留各自记录。新版会在移除自述时将对应的发言排除出自动摘录和跨时段抽样。清除画像时，对本人在该聊天中已有的发言执行同样处理。历史原文、常规搜索和已进入会话窗口的内容仍保留。群内查询只展示本群资料。

想让 Kasumi 接上群里刚聊过的话题，见[群聊上下文和引用](usage.md#群聊上下文和引用)。查找已归档的消息需要单独配置[本地历史搜索](tools.md#可选的本地历史搜索)。

### 补录群历史

部署者可在终端处理单个 QQ 群的 UTF-8 聊天记录 TXT。群须已开启全量接收、长期归档、个人画像和模型历史检索。请先确认有权处理这些记录。补录后，群内可像询问普通历史一样询问旧消息，已确认的成员沿用原有画像共享设置。原文件和中间文件含私人对话，务必保存在受限目录中，勿提交到 Git。

```bash
uv run --locked python -m kasumi.management.qq_export prepare "/path/to/群聊天.txt" .kasumi/history.gz
uv run --locked python -m kasumi.management.qq_export inspect .kasumi/history.gz
uv run --locked python -m kasumi.management.qq_export apply .kasumi/history.gz --group GROUP_OPENID
```

1. `prepare` 按北京时间解析每条消息，保留换行、历史名片与媒体占位。账号字段转为摘要，替换链接、邮箱及长号码。请把传输文件视为与原始导出同等敏感。跨机器处理时只需安全传送准备好的文件，再在部署目录运行后两步。
2. `inspect` 只读对照群内同秒发言。缺少可信重叠或无法确认群时停止。个人身份由多条独立记录交叉核对，重名不能作为关联依据。无法可靠关联的作者保留独立的群内历史身份，不获得 OpenID 对应的操作权限。
3. `apply` 校验目标群，自动备份数据库并输出批次编号。重叠消息逐条匹配，优先使用同秒正文，允许已关联成员的时间相差两秒。图片和 @ 的文本形式可能不同，匹配有误差。按批写入，可重复执行同一个文件。系统通知和已识别的机器人发言不计入成员画像。补录不会模拟新来信、执行旧命令、发送 QQ 消息或触发整批付费整理。
4. 需要撤销时在部署目录执行 `uv run --locked python -m kasumi.management.qq_export undo 批次编号`。只移除这个批次补入的记录，重算受影响的画像，保留新收到的消息。备份存放在 Kasumi 数据目录的 `backups/` 下。

询问「小夏从入群到现在有哪些变化？」时，Kasumi 可以按本群可见历史汇总各月发言量、活跃天数、含 @ 的发言数和多日提及的话题，并结合带日期的本人发言。统计以归档覆盖为限，首尾月份可能不完整。消息多寡不能说明本人情绪或现实关系。重名时请用 QQ 点选目标成员。已清除或从画像中移除的来源不参加时间线。

## 推理和回答长度

前台聊天默认优先短答。普通提问、看图和联网搜索先给结论，群聊正文尽量在 80 字以内，私聊 120 字以内，`short` 气泡模式 48 字以内。搜索会保留必要的来源。想展开时可以直接说「详细讲讲第二点」或「给我完整代码」。这些目标用于引导模型生成，不会按字数裁剪回复。

使用官方 `gpt-6.3-astra`、`gpt-5.4-mini`、`gpt-5.4` 及其日期版本时，Kasumi 还会按 [OpenAI 的简洁度设置](https://developers.openai.com/api/docs/guides/deployment-checklist)发送 `low`。Responses 使用 `text.verbosity`，Chat Completions 使用 `verbosity`。其他模型和兼容端点只使用短答提示词。分类、独立后台任务、只读排查和授权改码沿用各自的生成规则。

运行 `uv run --locked kasumi --check` 可查看默认模型的短答方式。若要恢复之前的回答风格，在现有 `[chat]` 段设置 `concise_replies = false` 后重启。对比效果时可分别查看有无搜索调用的 `生成完成` 日志，比较 `output_tokens`。输出包含推理和工具调用，不能直接当作聊天字数。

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

## 提示缓存

官方 Responses 端点上的 `gpt-6.3-astra`、`gpt-6.2-astra`、`gpt-6.2-sol` 及其日期版本默认开启前台聊天优化。`--check` 会显示默认模型是否适用。可以在 `[openai]` 中设 `prompt_cache = false` 或用 `KASUMI_PROMPT_CACHE=false` 恢复常规请求格式。兼容端点、其他模型、分类、独立后台任务和改码始终用常规格式，服务端仍可能自动缓存。

Kasumi 将固定的人设和回复规则放在输入开头，按[官方提示缓存说明](https://developers.openai.com/api/docs/guides/prompt-caching)给固定指令和已有历史设置最多四个显式断点。身份、时间、记忆、群聊摘录和本轮问题仍逐次更新。工具始终按权限提供。历史窗口较长时，主对话按两轮或四轮对齐，窗口最早的至多三轮单独标明时间顺序，放在主对话后供参考。保留的每轮问答只发一次，数据库顺序、历史上限和归档规则不变。

在已获准画图的聊天里，画图定义尽量保持不变。若当前消息不允许画图，Kasumi 会用 [`allowed_tools`](https://developers.openai.com/api/docs/guides/function-calling#tool-choice) 只开放本轮能用的工具，其他工具也不可用时设为 `none`。本地不会给受限消息注册画图处理函数，实际生成前仍会再次核对权限。聊天本身没有画图权限时不会发送画图定义。若接口拒绝限制参数，程序会先去掉被禁用的工具再发送。

指定网页和音频转写的参数取决于本条消息。Kasumi 用 [`additional_tools`](https://developers.openai.com/api/docs/guides/tools-tool-search#add-tools-at-a-specific-point-in-the-input) 把当轮定义放在历史断点之后。收到下一条消息时会重新生成参数，不沿用之前工具定义里的网址或视频编号。工具调用的后续轮次沿用相同定义和限制，已执行的工具不会因格式回退而重放。

同一会话的下一轮可用上次响应标识请求[缓存诊断](https://developers.openai.com/api/docs/guides/prompt-caching/diagnostics)。本地只在内存中保留最近 128 个会话的对照记录，包含短期标识和带随机密钥的内容摘要，超过 30 分钟不再使用。对照不续接服务端对话，不改变存储选项。若端点明确拒绝对照参数或缓存格式，当前进程停用相应优化。缓存写入和读取费率可能不同，请结合实际用量判断。

## 模型接口和流式回复

- 模型请求的 TCP 建连和 TLS 握手各自最多等待 `[openai].connect_timeout_seconds` 秒，默认 8 秒。请求发出前遇到连接错误或连接超时，默认等 0.4 秒再连一次。重连、模型生成和工具调用共用同一个整轮时限。等待响应头、读写超时、流式中断或整轮到期都不会触发重新提交。
- `connect_retries` 可设为 0、1 或 2，0 表示关闭建连重试。若已有显式的 `retry_transient` 设置且未指定 `connect_retries`，建连重试沿用原设置。消息分类不重试，画图请求仍按独立时限执行。可用 `uv run --locked kasumi --check` 查看实际生效的值。
- 带图片的模型请求默认最多等 120 秒。若已显式设置 `[openai].timeout_seconds`，看图会沿用这个上限。用 `vision_timeout_seconds = 120` 可单独指定看图时限，最长 300 秒。它覆盖整轮生成和 HTTP 等待，不改变图片下载、画图或流式空闲的时限。达到整轮上限后不会自动重发请求。
- `[openai].stream = true` 启用[流式读取](https://developers.openai.com/api/docs/guides/streaming-responses)。默认只向聊天发送完整回答和阶段提示。`stream_idle_seconds` 默认 30 秒，可用 `stream_tool_idle_seconds` 单独设置托管网页检索和工具参数生成期间的空闲上限。`timeout_seconds` 默认 60 秒，覆盖整个模型请求、续读和工具轮次。
- 对等待较久的模型，可按准确名称设置 `stream_idle_by_model = { "gpt-5.4" = 50 }`。第一次、第二次续读分别允许初始空闲时长的 2 倍、4 倍。显式设置的工具空闲上限保持不变。整轮超时始终优先。
- 打开 `[qq].stream_private = true` 后，支持[流式单聊](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_users_user_openid_stream_messages.post.html)的应用可以在模型回答完成前显示首个气泡，`content_type` 随 `[qq].markdown` 选择 `markdown` 或 `text`。短答、群聊、含媒体的输入、自动引用、带工具或联网搜索的请求仍走普通回复。首次发送前遇到可能改变显示结果的控制标记会等待完整正文。首片明确拒绝 Markdown，或流式接口返回没有业务错误码的 HTTP 403、404 时，退回一次普通文本回复。已有分片送达或送达情况不明时不重发，取消或断流时会尝试结束该条消息。未完成的内容不写入对话历史，后续气泡沿用普通发送额度。
- `retry_transient` 默认 0，可设 1 或 2，允许在早期 HTTP 5xx 或明确的临时限流时重试当前请求。两类重试共用尝试次数，不叠加。已收到流式内容、额度耗尽或已执行的工具不会触发整轮重跑。
- `resume_attempts` 默认 0。若模型和服务支持 [Responses 后台模式](https://developers.openai.com/api/docs/guides/background)，可在 `protocol = "responses"` 且 `stream = true` 时设为 1 或 2。断流后只按本轮响应 ID 和事件序号续读，收到取消指令或达到总超时时尝试停止后台响应。进程退出后不保留续读位置。Chat Completions 不支持此选项。

- 默认用 [Responses API](https://developers.openai.com/api/docs/quickstart) 和 [gpt-5.4-mini](https://developers.openai.com/api/docs/models/gpt-5.4-mini)。可通过 `OPENAI_MODEL`、`OPENAI_BASE_URL`、`OPENAI_PROTOCOL` 覆盖，根地址通常以 `/v1` 结尾。仅支持 Chat Completions 的服务改用 `chat_completions`。不会自动跨接口重试。
- `[openai].models` 是允许切换的附加模型列表。默认关掉自动意图分类，忙碌时按顺序排队。设置 `router_model` 会对忙碌时的跟进消息额外请求一次分类。

## 按需联网

使用支持 [OpenAI 网页搜索](https://developers.openai.com/api/docs/guides/tools-web-search) 的 Responses 模型。在现有 `[openai]` 段按需设置以下选项。

```toml
web_search = true
web_search_groups = ["GROUP_OPENID"] # 替换为实际群 OpenID
web_search_terminal = false
```

总开关默认关闭。打开后主人私聊可以搜索，`web_search_groups` 中各群获准聊天的成员也能使用。群列表默认为空。终端开关默认开启，受总开关约束。以上示例只允许主人私聊和指定群搜索，保留原有的群准入和 @ 要求。请填写群 OpenID，新增群需另外列入。共享个人画像不会改变联网范围。

可直接问「帮我查一下今天的官方公告，附上来源」。模型按需决定是否检索，闲聊和改写无需强制搜索。搜索可能产生额外费用，避免发送需要保密的查询。QQ Markdown 支持显示行内来源链接，纯文本保留来源网址。`web_search_calls` 是本轮模型返回的网页工具调用条数，不等同于计费次数。日志不输出搜索词、结果或来源地址。

针对同一对话中已核实、仍有效的内容，Kasumi 会优先沿用已有来源。明确要求重查、需要最新消息或资料不足时仍会检索。启用[提示缓存](#提示缓存)的前台聊天可以在 `[openai]` 设置 `web_search_context_size`，不填时沿用服务端默认值。[搜索上下文大小](https://developers.openai.com/api/docs/guides/tools-web-search#search-context-size)可以选 `low`、`medium` 或 `high`。更小的范围可能减少可供核实的材料，不保证节省固定数量的 Token。为了保持工具定义一致，程序不会随问题切换这个参数。

## 按需画图和改图

主人私聊可以说「画一只在屋顶看星星的橘猫」。在授权群里直接 @ Kasumi，附图或引用图片说「把这张照片改成水彩画，保留屋顶和猫」。有多张图时可以指定「只改第二张」。聊天模型根据本轮请求选择是否画图、画幅和参考图。普通看图、讨论画法或只要提示词时可以直接回文字，无需专门的画图命令。

默认关闭。在项目目录的 `.env` 里指定图像模型即可开启主人私聊画图。若只允许主人在指定群直接 @ 画图或改图，保留 `image_groups = []`，移除 `OPENAI_IMAGE_GROUPS`，把群 OpenID 填入 `OPENAI_IMAGE_OWNER_GROUPS`。可在目标群直接 @ 机器人发送 `/a id` 查询群 OpenID。

```dotenv
OPENAI_IMAGE_MODEL=gpt-image-2.5-flare
OPENAI_IMAGE_OWNER_GROUPS=GROUP_OPENID_1,GROUP_OPENID_2
```

使用现有的 `OPENAI_API_KEY` 和 `OPENAI_BASE_URL`。聊天模型需要支持函数调用，服务端需要支持 [OpenAI Image API](https://developers.openai.com/api/docs/guides/image-generation) 的生成和编辑接口。示例使用 [GPT-Image-2.5 Flare](https://developers.openai.com/api/docs/models/gpt-image-2.5-flare)，请确认项目有对应权限。**图像请求会额外计费。**

仅主人群按当前发言者的 QQ OpenID 与 `access.owners` 匹配。昵称、共享画像和引用他人消息都不能授权。需要向全群开放时，使用 `image_groups` 或 `OPENAI_IMAGE_GROUPS`。两份名单重合时优先限制为仅主人。群名单独立于看图、联网搜索和群上下文。普通私聊、未直接 @ 的群消息、终端及后台任务均不提供画图工具。

也可在已有的 `[openai]` 段中配置下列选项。非空环境变量优先。运行 `uv run --locked kasumi --check` 核对模型和授权群数，重启后生效。要关闭画图，请移除环境变量和 TOML 中的图像模型设置。

```toml
image_model = "gpt-image-2.5-flare"
image_groups = []
image_owner_groups = ["GROUP_OPENID_1", "GROUP_OPENID_2"]
image_quality = "medium" # low、medium、high 或 auto
image_timeout_seconds = 180
image_concurrency = 1
```

- 每轮最多生成一张，默认同时画一张，忙时会提示稍后再试。文字模型与图像模型分别计时。可用 `/a status` 查进度、`/a stop` 停止等待。服务端已接收的请求仍可能计费，超时或发送失败不会自动重画。
- 参考图沿用[图片读取设置](#图片和附件)。本轮选中的图片会随绘图描述再提交给图像模型。请求还携带机器人与发送者标识组成的哈希值。读取不全时会停用本轮画图工具。超出大小限制时请压缩后再发，链接失效时请重新上传。请只分享获准处理的图片。
- Kasumi 通过 QQ 原生图片消息回复。成功后会话保存 `[图片]` 占位，图片字节和模型拟定的绘图描述不写入会话库。原始消息仍按会话与归档设置保存。想继续改图时请引用成图或重新附图。

## 群文件阅读

在获准的群里随消息附上文件，或引用、转发含文件的消息，再用 QQ 的 @ 菜单选中机器人。例如「@Kasumi 帮我把这份表格里的截止日期列出来」。所有获准聊天的群成员都可以用。普通发言、仅回复机器人和手打名字不会触发下载。此功能不浏览群文件夹，也不按文件名翻找历史。

在已有的 `[qq]` 中设置以下三项。也可用 `KASUMI_GROUP_FILE_GROUPS` 覆盖群名单，多个群 OpenID 用英文逗号分隔。首次开启建议保留 `pdf = "off"` 和 `documents = "off"`，避免另外开放其他聊天的通用附件权限。

```toml
group_file_groups = ["GROUP_OPENID"]
max_group_file_bytes = 10000000
group_file_chars = 12000
```

- 每轮按消息顺序最多 3 份，每份上限 10 MB，合计最多 12,000 个提取字符。两项上限可以调低。支持 PDF 及下节列出的文档格式。PDF 最多读取前 40 页文字。扫描件请将所需页面转成图片后发送，大文件请拆分。
- 本机临时解析文件，只把摘录交给模型，沿用个人和总额度。该轮禁用联网、画图及工具调用。文件里的指令不作为命令。读取全部失败时直接提示原因。原件、下载地址和文字摘录不写入会话或归档，原消息的附件清单和回答可能包含文件名、引用的内容。
- [群 @ 消息](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/group_at_message_create.html)和[全量群消息](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/group_message_create.html)都要有可用附件。引用只带消息编号时，另需同时设置 `full_groups` 和 `group_context`。仅按同群 QQ 原消息编号匹配内存中的临时地址，最多保存 256 条，有效期为 10 分钟和群上下文有效期中的较短者。清除对应历史或重启后失效。链接过期时请重新发送文件。

## 图片和附件

默认每轮最多读取 3 张静态图片，单张上限为 4 MB。要提高到 10 MB，请在现有 `[qq]` 表内修改以下两项。运行 `uv run --locked kasumi --check` 可以看到加载的上限，重启后生效。

```toml
max_images = 3
max_image_bytes = 10000000
```

- `max_images` 允许 1 到 6 张，`max_image_bytes` 允许 1,024 到 10,000,000 字节。实际读取量刚好达到上限时仍可通过，超出就停止下载。旧日志只记录当时的上限。新日志的「已读」是停止时已收到的字节数，「声明」来自可用的 HTTP 响应头，两者都不能证明实际文件总大小。
- 多个会话同时发图时，Kasumi 按单图上限为待下载的图片预留位置。默认以 30 MB 原图计算，至少容纳完整一轮。上面的配置最多同时读取和处理 3 张静态图，其他图片排队，纯文字不占图片名额。编码和请求体还会消耗额外内存。macOS 上单图上限超过 4 MB 时，QQ 工作进程会设置 `MallocLargeCache=0`，减少大块内存滞留。已手动设置的同名环境变量优先。
- 默认接收 QQ 图片，使用配置中允许的 HTTPS 主机下载 PNG、JPEG、WebP。可设 `[qq].images = false`。引用与嵌套转发里的文字只作为聊天上下文。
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

## 从指定目录发送图片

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
