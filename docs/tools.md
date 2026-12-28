# 工具与 QQ 管理

[返回首页](../README.md) · [工具授权](#按聊天授权的工具) · [网页与视频](#网页和哔哩哔哩) · [QQ 管理](#qq-管理) · [历史搜索](#可选的本地历史搜索) · [入群申请](#入群申请)

要让模型自行选择搜索词并查找公开资料，见[按需联网](configuration.md#按需联网)。这里的网页工具只读取明确提供且已获授权的链接。各项权限见[配置模板](../src/kasumi/templates/kasumi.toml)。

## 按聊天授权的工具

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

### 本地工具用量

主对话和独立后台任务均可使用 [OpenAI 函数调用](https://developers.openai.com/api/docs/guides/function-calling)。每次回答单独计数。模型一次请求查 4 条历史，算 1 轮、4 次本地调用。OpenAI 内置联网搜索单独计费，不占这两个计数。单次工具默认最多返回 4000 字符，超时 10 秒。

`[tools]` 的 `max_rounds` 默认为 4，可设 1 到 12。`max_calls` 默认为 6，可设 1 到 24。需要多轮检索时，可在已有的 `[tools]` 段内修改这两项，下面的示例使用最高值。

```toml
[tools]
max_rounds = 12
max_calls = 24
```

任一上限用完，Kasumi 会关闭工具，让模型用已有资料作答。若只剩 1 次，模型却同时请求 2 次，这批请求会全部跳过，之前的结果仍会保留。收尾最多再请求一次模型，资料不足时要求模型说明缺口。多轮调用会增加耗时和费用，收尾也受原有整轮超时和额度限制。

工具返回值不单独写入历史，回答可能引用这些内容。模型不能指定远端、分支、命令或提交修改。

### 网页和哔哩哔哩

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

## QQ 管理

`[management]` 默认关闭。设 `enabled = true` 并配置 `groups` 后，可在主人私聊中发送 `/a qq` 查看帮助。此处的 `groups` 是单独的管理名单，空列表表示不管理任何群。管理命令不交给模型。

当前消息的昵称、群名片和群内角色可以作为聊天背景提供给模型，不影响权限。需要自动补全时，在 `[management]` 开启 `profile_private = true` 或在 `profile_groups` 列出已纳管的群。前者仅在缺少私聊昵称时查询[好友资料](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_users_user_openid_info.get.html)，后者可查询[群名](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_info.get.html)和缺少的[成员昵称](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_members_member_openid.get.html)。接口需要相应权限。资料按群和私聊隔离，仅在内存中缓存，24 小时后按需刷新，查询失败时最多沿用到 48 小时。普通旁听消息不触发额外查询。

| 接在 `/a qq` 后的命令 | 功能 |
| --- | --- |
| `contacts`、`groups` 后接关键词和 `page=页码`，`events [页码]` | 在本地收到或查过的用户、群资料中按名称或 OpenID 检索。纯数字关键词写成 `q=123`。关系事件含添加、移除和推送开关变化 |
| `user 用户ID`、`group 群ID`、`bot 群ID` | 向 QQ 查询用户、群资料和机器人在群内的角色及接收设置 |
| `members 群ID [页码] [段号]`、`member 群ID 成员ID` | 按游标分页查询群成员，单段最多 6 人。查询具体成员可查看角色和入群时间 |
| `members 群ID 关键词 [page=页码]` | 按昵称、已见群名片、角色或成员 OpenID 搜索。每次最多新增 5 个平台页，按提示重复查询可继续。成员页在内存中复用 120 秒 |
| `requests [页码]`、`resolve 请求ID` | 列出、办结已登记的请求 |
| `send user 用户ID 正文`、`send group 群ID 正文` | 只向 `send_users` 或 `send_groups` 明确列出的目标主动发文字，需平台授权。群还必须在管理名单中 |
| `send-image group 群ID 乐队/合照.png`、`send-image user 用户ID 乐队/合照.png` | 发送单张图片，要求发送者和目标同时获准使用该目录。上传失败不会再发文字 |
| `send group 群ID reply=last 明天见` | 引用该目标最近一条已观察的非命令来信。可将 `last` 换为 QQ 消息 ID 或引用索引，文字和图片均可用。仅匹配内存中同一聊天一小时内可引用的消息，最多 2048 个查找键 |
| `sent`、`recall 消息ID` | 列出或撤回本应用两分钟内有本地发送记录的机器人消息。不会撤回其他成员的消息 |

主动发送前同时检查本地拒收记录和平台的 [好友推送开关](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_users_user_openid_info.get.html) 或 [群推送开关](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_bot_state.get.html)。无法确认允许时不发送。按 [单聊](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_users_user_openid_messages.post.html) 和 [群聊](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_messages.post.html) 分别限制每分钟 30 条，单聊另限每秒 5 条。同一目标每分钟最多 20 条、滚动 24 小时最多 1000 条。按发送尝试计数，跨重启保留目标和时间。平台可能另有限制。[原生表情表态](https://bot.q.qq.com/wiki/develop/api-v2/server-inter/message/trans/emoji.html)只适用于频道，群聊和私聊不调用该接口。

`member_query_groups` 可列出允许主人用 `/a members [关键词]` 查本群名单的纳管群。不会显示完整成员 OpenID。此功能依赖 QQ [群成员列表](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_members.get.html)权限。只有再加入 `member_tool_groups` 的群才会向模型开放只读的 `qq_members` 查询，命中的昵称和角色会交给模型。两项默认都关闭。管理启用后，通讯录中的私聊昵称、手动查询的群名与人数按 `keep_days` 保留，不存头像或跨应用标识。

`owner_alerts` 仅可填入 `[access].owners` 中的用户。默认为空。配置后会尝试主动通知关系变化和新登记的请求，发送前检查推送开关。`first_contact = true` 可单独开启首次私聊提示，默认只显示 OpenID。`preview_chars` 可加入最多 60 字私聊预览，启用前请告知聊天对象。命令内容不进入预览。

如有固定的自动问候文本，可填入 `[management].auto_greetings`，默认空列表。另可设 `system_greetings = true` 识别常见的系统问候，例如“我通过了你的朋友验证请求，现在我们可以开始聊天了”。“我是来自群……”的固定介绍还需匹配群场景。[添加好友事件](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/friend_add.html)后的 120 秒内，只检查访客第一条私聊是否完整匹配。命令、引用、附件和主人消息照常处理。窗口重启后保留，按时间排除迟到的旧消息。仅记录来源类别，不读取分享回调参数作为验证附言。

`requests = true` 允许主人在已准入的私聊或纳管群发送 `/a request 内容`，登记文字和当前聊天标识。此设置不向其他成员开放命令。最长 240 字，24 小时内最多 3 条，相同文字去重。事件和请求默认保留 30 天，关系状态会保留用于判断拒收。QQ 管理接口还受 [官方平台权限和频控](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_members.get.html) 约束。

### 阅读群文件

在[已授权的群](configuration.md#群文件阅读)直接 @ 并附上、引用或转发文档即可。Kasumi 在本地提取文字，无需命令。这项权限不开放历史附件重读、按文件名检索或跨群读取。

### 提交群内画像材料

主人在已授权群内引用一条消息，直接 @ Kasumi 说「把这些加入 @小夏 的画像」。主模型本轮只可调用 `submit_profile_material` 选择关注方向。程序按原始 QQ 消息绑定群、目标和证据。工具没有账号、自由文本或任意检索参数。提交后会唤醒整理任务。[查看配置、进度和撤销方法](configuration.md#把引用交给整理模型)。

### 可选的本地历史搜索

开启长期归档及模型检索后，Kasumi 会按[记忆设置](configuration.md#长期归档与个人画像)在首次回答前补充相关旧消息。它会优先挑选与问题匹配的片段，并兼顾较早和较晚的发言。对群里有人提问、另一个人引用作答的情况，还会沿 QQ 的引用关系查找直接答复。归档缺少原消息或引用索引时，无法据此还原对话。自动摘录不写回问答历史。

模型还可以用同一个 `qq_history` 工具补查。以下是工具参数示例，聊天时直接用自然语言即可。

| 要找的资料 | 模型可用的查询 |
| --- | --- |
| 以前几次排练地点的变化 | `recall 排练 场地 地点` |
| 被 @ 成员以前提过学车吗 | `recall from=mentioned 驾照` 在[近义检索](long-term-memory.md#本地近义检索)开启时也能补查「科目三」等原话 |
| 本次改期的前因后果 | `thread #123`，按同一聊天内的 QQ 引用双向查找，最多 4 层、10 条 |
| 哪个方案已被取代，哪个还没决定 | `timeline 场地`，查看[已整理的变化](configuration.md#后台记忆整理)；可用 `timeline from=me` 查看当前发言者的个人记录 |
| 某位群友的状态变化、兴趣和互动 | `timeline name=小夏` 或 `timeline from=mentioned`，[跨月时间线](long-term-memory.md)会带上分月发言量、本人表述、简短改口和来源编号 |
| 群里每天、每周、每月都聊了什么 | `digest day`、`digest week`、`digest month` 可加发言人和日期，详见[日、周、月回顾](long-term-memory.md#分时段回顾) |
| [群内用语、互动和共同经历](long-term-memory.md#群内用语、互动和共同经历) | `community culture`、`community relations`、`community events` 只查本群可核实的记录 |
| 一句群内惯用语是怎样用起来的 | `timeline 蓝灯落幕` 查整理结果，按其中的原文编号用 `show` 核对语境 |
| 一段时间里提到吉他的频率 | `stats 吉他 after=2026-12-01 before=2027-01-01`，按可见用户正文统计匹配条数、总条数和涉及人数 |
| 当前发言者上个月的计划 | `recall from=me after=2026-11-01 before=2026-12-01 计划` |
| 被 @ 的那位群友在不同时期的发言 | `recall from=mentioned` |
| 引用作者说过的路线 | `recall from=quoted 路线` |
| 名片对应的同一人在本群的旧发言 | `recall name="北 星"` |
| 最早提到这件事的原文及前后文 | `排练 order=asc`，再按编号用 `show 123` 或 `around 123` |

`stats` 只统计文字的字面匹配，去除引用正文、附件说明和机器人回答。结果限于可见归档，包含[补录的历史](configuration.md#补录群历史)，频率不能证明本人态度。`timeline` 和 `stats` 支持日期及发言者条件。前台回顾旧事时，若只有一个文字命中且无法确认引用，最多补充随后两分钟内的四条用户发言，并标记关联未确认。

词语按本地文字匹配，可以换用近义词补查。指定发言者时优先使用本轮 QQ 顶层 @ 的成员标识，引用作者通过当前聊天保存的消息索引确认。仅有文字昵称时只接受本群中唯一匹配的完整名片。遇到重名请直接 @ 一个人。常规搜索仍可按昵称片段过滤。日志中的「历史召回」记录所选条数、天数、跨度、字符数和耗时，省略昵称、账号、关键词和正文。

主人还可在私聊使用 `/a qq profile 群ID 成员ID` 查看已纳管群内成员的本群画像。此命令要求 QQ 管理和个人画像均已开启，不能跨群或读取对方私聊画像。

归档和对话记忆分别配置。`[management]` 下的 `archive_private`、`archive_groups`、`member_history_groups` 均默认关闭或为空。启用前请告知相应聊天对象。`archive_private = true` 开启私聊归档，主人可用命令检索自己的私聊。`archive_groups` 指定纳管群，主人可在私聊用 `/a qq history 群ID 关键词` 检索。只有列入 `member_history_groups` 的群才允许主人在群中用命令检索本群记录，结果所有群成员可见。未开启全量长期归档时，收录未 @ 的普通发言还需平台开通全量接收权限并配置 `[qq].full_groups`。归档不依赖 `group_context`。

**模型检索**　使用长期归档时，可以直接在 [`[history]`](configuration.md#长期归档与个人画像) 里配置 `model_search_groups` 和 `model_search_private`。已有管理配置也可以继续用 `[management]` 的 `history_tool_groups`（已开放群内检索的群）或 `history_tool_private = true`（已开启私聊归档）。任一途径授权即可。要撤销访问，检查两处和对应环境变量。

提问时不需要输入命令。Kasumi 可调用只读的 `qq_history` 查关键词、日期、昵称和引用，也可用 `from=me` 只看当前发言者。工具只能读取该机器人在当前群或这一个私聊里的本地记录。收到一连串合并提问时，以第一条提问的本地入库位置为界向前查，避免把问题本身或后来插入的消息当成上一句。管理命令和命令回执不会出现在结果里。命中片段会发给模型。工具无法切换聊天、清除记录或下载附件。日志中的「历史检索」会显示场景和返回长度，省略查询词和结果正文。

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

### 入群申请

需机器人在目标群担任管理员，且应用具备 [入群申请事件](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/group_join_request.html) 和 [审批接口](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_approval_join_request_member_openid.post.html) 权限。在已有 `[management]` 段配置 `enabled = true`，将同一群 OpenID 放入 `groups` 和 `review_groups`，重启后才会额外订阅 `GROUP_MEMBER_EVENT`。未配置规则时全部留给人工处理。

1. `/a qq pending 群ID [页码]` 列出本地待办和 12 位申请编号。`/a qq sync 群ID` 从 QQ [分页补查](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_join_request_list.get.html)。默认每 300 秒补查一次，`sync_seconds = 0` 可关闭定时补查。
2. `/a qq review 申请编号` 查看申请人、邀请人、验证内容和平台提示。`/a qq hold 申请编号` 停止自动处理。
3. `/a qq approve 申请编号` 或 `/a qq decline 申请编号 [理由]` 复核并提交决定。审批超时会转为“待确认”，请先核实平台结果。若确认仍需操作，先用 `hold` 转为人工再处理。

可选的 `[[management.join_rules]]` 见配置模板。按顺序使用首条匹配规则，只判断申请人的验证文字或问答中的回答。`match` 可选 `all`、`any`、`exact`，依次表示包含全部关键词、包含任一关键词或整条回答等于某个关键词。`action` 可选 `hold`、`approve`、`decline`。规则也适用于补查到的存量申请，配置前请检查现有待办。`delay_seconds` 默认为 60，后台每 10 秒检查到期项。执行前再次核对平台列表、申请人、申请 ID 和规则。机器人账号、风险提示、答案不全或规则发生变化的申请留待人工处理。审批状态在本地持久化，已结申请按 `keep_days` 清理，未决申请保留至办结。验证内容不会交给模型。
