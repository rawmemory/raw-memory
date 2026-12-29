# 在一个时间段内核对采集覆盖

先看该时间段实际入库了哪些事件，再决定要不要用本人已经授权的本机来源逐项核对。事件数、访问次数、消息数和文件数的单位不同，不能互相相除得出全量覆盖率。

## 只读入口

在已经安装项目依赖的工作树中运行。用本机已存在的 Hub 目录替换 `$HUB`。以下示例都只输出固定分类和计数。

```bash
# 先按选择的渠道查询索引，附每个非空 UTC 日期的计数
.venv/bin/python -IB scripts/audit_capture_coverage.py --source-dir "$HUB" \
  --collector window,calendar,notes,github,im,voice,clipboard,browser --days 7 --daily

# 仅核对选择的本机 AI 来源。START_MS 和 END_MS 是毫秒时间戳，两个端点都包含
.venv/bin/python -IB scripts/audit_capture_coverage.py --source-dir "$HUB" \
  --collector ai_chat --provider codex,claude --since-ms "$START_MS" --through-ms "$END_MS" --compare

# 核对本人选中的一份已导入并有稳定检查点的聊天归档
.venv/bin/python -IB scripts/audit_capture_coverage.py --source-dir "$HUB" \
  --collector im --im-archive "$ARCHIVE" --compare

# 指定一个已知插件来源。输出用 slot 表示选择顺序，省略插件名
.venv/bin/python -IB scripts/audit_capture_coverage.py --source-dir "$HUB" \
  --collector plugins --plugin-source example.activity

# 在相同时间段内分别统计系统日历与飞书日历和任务
.venv/bin/python -IB scripts/audit_capture_coverage.py --source-dir "$HUB" \
  --collector calendar,plugins --plugin-source calendar.lark --days 30
```

默认回看 7 天，排除最近 10 分钟内可能仍在写入的事件。可指定 `--days` 和 `--settle-minutes`。按绝对时间核对时须成对传入两个端点，跨度最多 90 天。为复核同一窗口，请保存输出中的 `since_ms` 和 `through_ms`。后续补采、删除、过期或来源变化仍可能影响同一窗口的结果。

脚本不会初始化 Hub、修复配置、写检查点、请求解锁、运行插件、启动采集、访问网络或主动请求系统权限。默认只读本机索引和访问策略。启用 `--compare` 后，未追踪的渠道跳过来源发现。可比渠道只解析已追踪且符合本机访问条件的来源。历史数据库可能需要私有临时快照。发现文件不可用、云占位、读取失败或有变化时，不把失败当作无数据。若本机暂停、渠道被关停或读取配置失败，相应计数不可用。

## 各来源能验证什么

| 选择项 | 本机来源和授权 | 增量、撤回与可验证范围 |
| --- | --- | --- |
| `ai_chat` | [已启用的本机会话文件和数据库](../../channels/ai-chat/README.md)。必须明确选择 `--provider` | 按文件位置、大小、标识和数据库 WAL 检查进度。核对单个回合的原生标识、角色、时间、正文指纹及可用的顺序。能识别入库时的脱敏和同源撤回。手工网页归档、显式指定的其他桌面数据库、未支持的消息格式不在这个分母中。 |
| `browser` | 已启用并追踪的本机浏览器历史。部分目录受 macOS 读取权限限制 | 按原生访问序号、快照和配置核对历史。页面和搜索分别计数，一个访问可能产生两类证据。合并页面要有明细才能证明子访问。书签、扩展主动保存、正文抓取和已清除的历史无法用此项证明。 |
| `clipboard` | 本机 Clip 归档清单及已追踪的数据块 | 校验修订、块摘要及条目数，按首次复制时间核对保留项的标识。过滤、撤回和过期分开。不能证明生产端运行期间捕获了全部系统剪贴板变化。 |
| `voice` | 本机收件箱中已追踪的录音元数据 | 核对录音时间、转写回执及多传输别名，区分无转写、旧回执和撤回。不会播放、转写或下载录音。仅有云端历史回执时没有可按录音时间比较的本机分母。 |
| `im` | 用户选取的[本地消息导出](../../channels/chat/README.md)。新导入的消息可供手动连接的本机 Agent 检索 | 默认统计渠道索引。给出 `--compare --im-archive` 时只核对这一份归档中解析出的消息与撤回通知的标识、类型和时间。需与上一次完整收件箱导入的文件签名及解析数相符。不会打开监视目录、连接客户端或证明正文一致。 |
| `window` | 用户启用的 macOS 焦点采样或 ActivityWatch。窗口标题和文档信息受辅助功能授权限制 | 只统计已合并的 `window_focus` 事件。锁屏、空闲、短暂焦点切换及隐私过滤都会产生空段。没有独立原始历史，无法推导全部前台停留。 |
| `calendar` | 原生 EventKit 日历与提醒事项各自需要用户授权。兼容 `calendar.local` 连接器 | 按已入库的 `calendar_event` 和 `reminder` 分组，不查询日历或触发刷新。不能证明未授权列表、范围外重复事件或上游删除已经同步。 |
| `notes` | 用户选择的本地 Markdown 目录或 `notes.obsidian` 连接器 | 只统计已入库笔记，未打开目录或触发云端文件下载。不能证明所有文件、历史版本和删除均已同步。 |
| `github` | 由用户配置的 `dev.github` 连接器及其已有权限 | 按已有 PR、Issue、提交等计数，不调用命令行凭据或远端 API。未授权仓库、分页和远端删除需要独立上游清单。 |
| `plugins` | [连接器协议](../PLUGIN_SDK.md) 中明确选择的来源命名空间 | 仅按本机索引计数。第三方同步范围、保留期、分页与撤回契约由连接器决定。和其他选择项可能重叠，不能跨行求和。 |

`calendar` 只统计 `calendar.local`。飞书日历与任务使用随附目录中独立的 `calendar.lark`，按插件的选择顺序显示为 `slot`。重复指定同一来源只计一次。插件参数对日历来源只接受 `calendar.lark`，新增连接器不会自动获得例外。Vault 始终排除。上述两项只统计现有索引，返回 `index_only`，不会连接日历或运行插件。

工作台「事项 → 来源覆盖」按来源和连接器分行。两项标识都与随附目录相符时显示连接器卡片名称和来源，展开可查看连接器标识。项目视图只显示该项目可读的来源。这里的可读数与命令行的索引有效数口径不同。

本机 AI 可选 `codex`、`claude`、`antigravity`、`antigravity_cli`、`cursor`、`opencode`、`gemini_cli`、`workbuddy`、`qclaw`、`deepseek`。Codex 支持普通 JSONL 和压缩归档。Python 3.14 起使用标准库解码，3.12 与 3.13 的解码器随项目安装，独立 App 不需要 shell 工具。

加密 Vault 属于单独的授权存储，不参与此核对。预留的来源名称也不能证明已经安装连接器或接通上游。

## 如何判断结果

- `indexed_events` 按索引事件起始时间计数。当前有效、撤回、过期分别为 `active`、`withdrawn`、`expired`。已从索引删除而只保留匿名撤回凭据的记录可能没有可用日期。未知事件类型归入 `other`。最长空白日期数包含窗口两端的部分 UTC 日期，空白日期可能是休息日。
- `counts.eligible` 等于 `matched + deleted + time_only + unmatched`。其中 `deleted` 也包含冷重建后的撤回凭据和适用的旧搜索按日删除。单独的时间命中不算匹配。分母仅限本次成功解析和可核验的证据。
- `gap_hints` 解释浏览器仍待核验的记录。旧版同日同词记录与本次对应的页面共存，记为 `legacy_day_with_page`。今日重复访问可能让之前的短停留通过阈值，记为 `possible_short_revisit`。同一访问的词与页面相同、来源属性不同，记为 `changed_search_source`。证据不足留作 `unverified`。这些分类不会提高匹配数或触发补采。
- `previously_tracked_unseen` 统计近期修改但未重新发现的检查点。已追踪的同名压缩替代候选单列，仍需逐回合验收。AI 标识冲突双方都退出分母。正文相同而时间或顺序不同也保留冲突。仅在索引中出现的回合按待稳定会话、未发现会话和其余项分类，会话归属只是定位线索。
- 退出码 **0** 表示每项都是 `observed_match`，即所选范围存在可比、未撤回的证据且观察到的项目均匹配。**1** 表示仅有索引或需要复核，包括部分可读、缺口、全部撤回和没有可比来源。**2** 表示参数、权限、档案或读取失败。结果不对来源完整性、未支持格式或用户授权前的数据作保证。

### 浏览器历史缺口可以证明什么

`--collector browser --compare` 在有待核验的访问或搜索时返回 `history_review`。`review_only` 是 `time_only` 与 `unmatched` 的合计，单位为证据条目。`automatic_replay` 固定为 `false`。核对不会启动同步、改动检查点或补写历史。

例如，同一 UTC 日连续访问两次同一个页面，浏览器今天给两次访问都关联了同一个词。旧版按日合并搜索时，可能留下两次页面访问和一条搜索。用户在第二次访问时关闭搜索采集，后来重新打开，也可能留下相同的记录。单凭今天的设置和旧页面，无法区分这两种情况。

| 线索 | 能核对的证据 | 尚不能确认的事实 |
| --- | --- | --- |
| `legacy_day_with_page` | 同一 UTC 日有同词记录，该次访问有对应页面。`by_current_source` 仅按今天可读的 URL、网址关联词或浏览器访问标注分组 | 当时是否采到这次搜索、当时是否允许采集搜索、过滤规则是否一直相同 |
| `possible_short_revisit` | 当前网址累计访问次数已达到阈值，历史停留时间很短 | 在首次采集时累计次数是否已达阈值 |
| `changed_search_source` | 同一访问的页面和词相同，两边记录的词来源不同 | 现在的标注在首次采集时是否存在 |
| `time_only` | 时间相同 | 是否为同一条原生访问或搜索回执 |

`time_only` 与 `gap_hints` 是对同一批证据的不同分组，不能相加。`by_current_source` 中的 `content_annotations` 是浏览器标注，不证明用户输入了这些词。请保留原有删除、过期和排除规则。扩大回看天数不会让同步越过已确认的旧断点，清空断点可能重新导入当时被排除的内容。

新版本为每次搜索保留访问编号。Chromium 本机直连采集器在访问后 120 秒内共用 32 个核验名额，优先处理尚无证据的访问。短访问因复访达到阈值时，还要核对新出现的原生访问记录。首次成功入库的独立页面若当时没有搜索词，可在后续同步时单独接收同一访问的新标注，要求设备、资料库、原始页面、权限和采集规则仍一致。已有词的来源变化仍需核对。这个短时核验不会追补旧历史，也不会由只读核对触发。

若要检查 L0 账本与本机索引是否一致，可另用 `scripts/audit_raw_context.py`。若要独立验证手工导入的网页对话，使用 [AI 对话归档核对](../../channels/ai-chat/README.md) 的参考文件流程。两者的证据范围与本机实时来源不同。

## 将来怎样接入 App 数据

这是后续接入的设计约定。当前不启用采集，也不引入新的服务、表或 App 专用的记忆入口。

例如，手机离线时生成第 41、42、43 段。重连后先收到 41 和 43，又从另一台设备收到同一份 43。如果来源能证明这三段属于同一条连续序列，界面应显示「已收到 2/3 段，缺第 42 段」，连续确认到 41。补齐 42 后再确认到 43。没有清单或连续序号时，只能说「收到 2 段，总量未知」，不能用最后一次成功时间推算完整率。

| 接入时需要回答的问题 | 复用方式与验收条件 |
| --- | --- |
| 这是谁的哪一条记录？ | 新来源走[连接器规范](../PLUGIN_SDK.md)，按 [RawEventIn](../../packages/hub/src/context_hub/models.py) 传入。固定 `source`、`provenance.connector` 与 `provenance.source_id`。源编号按资料库或账号隔离，跨设备转送保持一致。设备、路径、标题和收件时间都不能单独用来判重。已有录音沿用[录音标识和校验规则](../AUDIO_EVIDENCE.md)。 |
| 何时发生，何时收齐？ | 用 `t_start`、`t_end`、`tz` 表示原时间，`t_observed` 记录观察时间，`device_id` 可缺省。连接器按来源和序列保存进度。仅在本机持久化成功后确认，重放同一版本应零新增。正文先到、原件未到时分开报告，来源重置序号后重新核对。 |
| 哪些内容可以给 Agent？ | 新的私密输入默认 `local_only`。按原授权执行设备限制，不能核实权限时不提供给 Agent。原文经现有证据链进入检索，App 不能直接写入长期记忆或把机器转写标成已人工核对。 |
| 撤回后旧设备又传一次怎么办？ | 本机接到撤回后，停止检索、展开及引用相关证据。旧副本重放不得恢复可见性。重连先核对撤回与权限，再处理积压记录。离线副本及外部 Agent 已收到的对话无法保证同步清除。 |

接入验收可复用上述三段样本。额外检查同编号不同账号互不覆盖、写入中断不推进进度，以及撤回 43 后从另一设备重放仍不可读。采集缺口、用户主动排除和待下载原件分开统计。

## 核对字段与上游清单

```sh
.venv/bin/python -IB scripts/audit_capture_coverage.py --source-dir "$HUB" \
  --collector window,clipboard,browser --since-ms "$START_MS" --through-ms "$END_MS" \
  --compare --fields

.venv/bin/python -IB scripts/audit_capture_manifest.py --source-dir "$HUB" --manifest "$REFERENCE"
```

`--fields` 限于显式选择的渠道。它检查索引中已收到的记录，`independent_total` 始终为空，不能从中推出上游有多少条。即使访问历史相符，字段检查也不会给出全渠道成功。首次拒绝和连续拒绝的起点都限于当前窗口内有记录的时刻。没有焦点事件的时间段仍无法判断。

- 窗口只看实际窗口标题和权限状态。应用名、自动生成的摘要、空标题不算可用标题。
- 剪贴板列出最新复制时间和有文本长度的条数。文件更新时间、进程启动、旧队列排空都不足以证明新复制成功。验证恢复要让一条合法的新复制经过上游归档、检查点和入库。零样本不能推断丢失了几条。
- 网页把同一设备、配置档、标签页、文档和访问的阅读进度与正文关联。按预览、直接快照、截断、间接来源、空正文、撤回、过期、无法核实分别计数。无正文按前台停留时长分组，达到 30 秒也可能是列表或未授权页面。历史访问、停留和字数估计都不能直接充当应采正文总数。无阅读进度的页面另列。

### 独立清单约定

每份 UTF-8 JSON 只覆盖一个 `source` 和一个 `connector`。在授权范围内由上游原始记录独立生成，禁止用 Hub 索引、采集器输出或同一解析器反推期望值。多账户的稳定 ID 应包含账号作用域。上游无法枚举全量、有分页遗漏、只取部分账号或仓库时，必须设 `complete=false`。对账器无法证明出具方的声明本身可信。清单和摘要也应仅保留在本机。

下例展示如何从上游导出的一条合成记录生成可比项。时间均为毫秒，起止两端均包含。快照时间须覆盖截止时间且不晚于现在。最多 90 天、100,000 项、32 MiB。调用方应在导出前后确认权限和上游快照未发生变化。

```python
from hashlib import sha256
import json

source, connector = "example.sample", "reader"
key = json.dumps([source, connector, "account-a/42"], ensure_ascii=False, separators=(",", ":"))
reference = {
    "schema": "capture-reference-v1", "source": source, "connector": connector,
    "since_ms": 1700000000000, "through_ms": 1700000059999, "snapshot_ms": 1700000061000,
    "complete": False, "total": 1,
    "items": [{
        "key": sha256(key.encode()).hexdigest(), "state": "expected",
        "kind": "entry", "version": "v1", "t_start": 1700000010000,
        "body_sha256": sha256("synthetic fixture".encode()).hexdigest()
    }]
}
```

- `total` 表示来源声明的清单总项数，包含排除、撤回、过期。按约定生成标准化正文或标题，在入库前独立计算 UTF-8 字节摘要。可同时提供 `body_sha256`、`title_sha256`、`window_title_sha256`。至少提供一项。对话、复制、消息、转写片段和阅读正文必须校验正文，窗口必须校验窗口标题。索引有版本而清单没有提供 `version`，或仅提供标题却有未核实的正文时，保留为待复核。窗口的自动摘要除外。输出 `fields_requested` 表示实际要求的字段范围。
- `excluded`、`withdrawn`、`expired` 项只提供 `key` 和 `state`。撤回要有删除记录或冷重建保留的删除凭据，过期要有对应期限。排除项只核对是否仍在本地有效索引中。该检查无法证明所有外部副本都被删除。
- 退出 0 表示来源声明完整、有可核验样本、要求的字段均相符且没有未解释的差异。退出 1 表示需复核，含零样本、部分清单和重复标识。退出 2 表示检查不可用，含权限变化、格式错误或读取期间发生变化。输出只含状态、时间和计数。另用 `audit_raw_context.py` 核对原始归档到索引，注意该命令的结束时间不包含端点。
