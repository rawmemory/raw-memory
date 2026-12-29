# Raw Memory 社区连接器插件协议 v2 使用指南（兼容 v1）

在工作台选择需要的来源，检查每个连接器的权限后再开启。

- **微信连接器独立提供。** 主安装包和安装脚本均不捆绑，也不会默认启用。若只需导入一份有权处理的对话，可直接[手动导入文件或粘贴文本](../channels/chat/README.md)，无需插件。
- **社区插件使用独立进程。** 作者发布 `.rmplugin` 包，用户选择安装，插件通过 `POST http://127.0.0.1:8765/api/v2/events/batch` 将事件写入本机。
- **选择采集和使用范围。** 用户开启连接器后，手动连接的本机 Agent 就能检索新记录。采集不会自动连接助手。应提供暂停、排除和撤回入口，保留既有受限记录的权限。

---

## 一、插件使用方法（用户侧）

打开 Raw Memory 桌面端或浏览器访问 `http://127.0.0.1:8765/`，在左侧栏点击 **「连接器」** 进入管理中心。

### 方式 A：导入本地 `.rmplugin` / `.zip` 插件包（推荐）

1. 从社区插件作者的 GitHub Releases 下载 `*.rmplugin`（或 `.zip`）文件，并可核对作者发布的 `SHA-256` 校验值。
2. 在 **「连接器 → 安装插件（使用方法）」** 页面，将 `.rmplugin` 文件拖入上传框或点击选择文件。
3. 内核会自动执行 **Zip-Slip 路径安全检查 + `manifest.json` Schema 强校验**，校验通过后解压至：
   ```text
   ~/.local/share/context-hub-v2/plugins/<plugin_id>/
   ```
4. 安装成功后，该连接器会立刻出现在左侧栏 **「社区连接器」** 分组中。

### 方式 B：通过 URL / Git 仓库 / 本机目录安装

在 **「连接器 → 安装插件（使用方法）」** 的链接输入框中粘贴以下任意一种地址，点击 **「安装」**：

- 直链下载包：`https://github.com/<author>/<plugin-repo>/releases/download/v0.4.0/<id>-v0.4.0.rmplugin`
- Git 仓库地址：`https://github.com/<author>/<plugin-repo>.git`（自动 `git clone --depth 1`）
- 本机开发目录：`/Users/<you>/path/to/my-connector-plugin`（适合本地自测）

> 等价 HTTP API：
> ```bash
> curl -X POST http://127.0.0.1:8765/api/plugins/install/url \
>   -H "Content-Type: application/json" \
>   -d '{"url": "/path/to/my-plugin-v0.1.0.rmplugin"}'
> ```

### 方式 C：订阅第三方社区插件目录（Registry）

Raw Memory 主程序**不预置**任何第三方社区目录。如果你想浏览社区维护的插件清单（Magpie 模式）：

1. 在 **「连接器 → 安装插件 → 社区插件目录」** 粘贴第三方社区维护的 `registry.json` URL（或本地 JSON 路径）并点击 **「订阅目录」**。
2. 订阅后即可在目录列表中查看各插件的版本、作者、免责声明与 SHA-256，并一键安装。
3. 可随时取消订阅，已安装插件不受影响。

### 日常管理与卸载

- **启停独立进程**：若插件包含本地采集守护进程（`daemon`），在 **「已安装」** 卡片或该连接器工作区顶部点击 **「启动 / 停止进程」**；Raw Memory 会以独立子进程启动它，并把运行日志持久化到 `~/.local/share/context-hub-v2/logs/plugin_<id>.log`（同时 `daemon.auto_start: true` 的已启用插件会在调度器启动时自动拉起；动作执行摘要也会追加写入同一日志文件）。
- **后台自动同步与隐私暂停**：已启用且声明了标准同步动作（`sync` / `sync_now` / `sync_once`）的插件，会在后台调度周期内按冷却间隔（默认 15 分钟，可通过 `sync_interval_seconds` 或插件配置调整，设 `enabled_auto_sync: false` 可关闭）自动增量同步；当用户开启全局「隐私暂停」时自动跳过。
- **安装安全与校验**：安装 `.rmplugin` 包时强制执行 Zip-Slip 路径检查、符号链接拒绝、解压文件数/体积上限、核心命名空间与重复命名空间防冲突校验，以及可选的 `expected_sha256` 完整性强校验；升级插件时自动保留原有 `checkpoint.json` 与持久化状态目录 `plugin_state/<id>/`。
- **子进程环境变量隔离**：插件进程仅继承安全白名单环境变量（如 `PATH`、`HOME`、代理变量及 `RAW_MEMORY_*`），绝不向第三方插件透传宿主 `OPENAI_*`、`ANTHROPIC_*`、`AWS_*`、`*_TOKEN`、`*_SECRET`、`*_API_KEY` 等敏感凭据。
- **macOS 独立系统权限**：如果某个社区插件需要「录屏」或「辅助功能」权限，请在 macOS 系统设置中**仅授权该插件自身的二进制程序**（位于 `~/.local/share/context-hub-v2/plugins/<id>/bin/...`），主程序 `Raw Memory.app` 无需也不申请录屏权限。
- **插件参数配置**：点击连接器右上角 **「设置」**，界面会根据该插件 `manifest.json` 里的 `settings_schema` 自动渲染配置表单并写入该插件的 `config_file`。
- **控制采集。** 用户可以暂停连接器，或排除特定会话。排除只影响之后的采集。已保存记录可在工作台撤回。远程访问需单独授权，限定设备的记录不能通过远程 MCP 返回。
- **停用与彻底卸载**：在 **「连接器 → 已安装」** 中点击 **「停用」**（保留文件并停止后台进程）或 **「卸载」**（停止进程并删除插件目录；已沉淀到 `hub.sqlite3` 的个人历史数据默认保留，不会误删）。

---

## 二、插件开发与上传发布方法（作者侧）

任何人都可以用 Python、Swift、Node.js、Go 或 Rust 开发一个社区连接器插件，只需遵循 **Connector Plugin Protocol v1**。

### 1. 插件目录结构

```text
rawmemory-connector-example/
├── manifest.json          # 必填：插件元数据、界面视图、动态表单、守护进程与动作声明
├── README.md              # 推荐：安装说明、权限说明与独立免责声明
├── bin/                   # 可选：原生编译二进制（打包与安装时自动保留 +x 执行权限）
│   └── example-helper
└── scripts/               # 可选：Python / Shell 等同步或辅助脚本
    └── sync.py
```

### 2. `manifest.json` 完整规范（Schema v1）

```json
{
  "schema_version": 1,
  "id": "rawmemory-connector-example",
  "name": "Example Connector",
  "version": "0.1.0",
  "author": "Community Author",
  "license": "MIT",
  "homepage": "https://github.com/<you>/rawmemory-connector-example",
  "repository": "https://github.com/<you>/rawmemory-connector-example",
  "description": "社区维护的连接器，将本地数据通过开放总线写入 Raw Memory。",
  "disclaimer": "本插件为社区独立维护的非官方连接器，与原平台及 Raw Memory 主项目无官方关联。",
  "source_namespace": "im.example",
  "icon": "chat",
  "default_privacy": "shareable",
  "ui_views": ["im_threads", "social_feed", "article_reader"],
  "surface_labels": {
    "im_threads": "聊天会话",
    "social_feed": "动态信息流",
    "article_reader": "长文阅读"
  },
  "capabilities": ["paste_import", "archive_import"],
  "platforms": ["darwin", "linux", "win32"],
  "config_file": "plugins/rawmemory-connector-example/config.json",
  "settings_schema": [
    {
      "key": "enabled",
      "type": "boolean",
      "label": "启用自动采集",
      "description": "采集新记录，供你手动连接的本机 Agent 检索",
      "default": true,
      "group": "采集设置"
    },
    {
      "key": "watch_keywords",
      "type": "string_list",
      "label": "关键词白名单",
      "description": "每行一项，仅采集匹配内容",
      "default": [],
      "group": "隐私门控"
    }
  ],
  "daemon": {
    "command": ["bin/example-helper"],
    "args": [
      "--endpoint", "{workbench_url}/api/v2/events/batch",
      "--config", "{config_path}",
      "--data-dir", "{data_dir}"
    ],
    "permissions_hint": "如需系统权限，请仅授予本插件独立二进制程序。",
    "auto_start": false
  },
  "actions": [
    {
      "id": "sync_once",
      "label": "立即增量同步",
      "description": "执行一次本地归档导入或增量拉取",
      "command": ["python3", "scripts/sync.py"],
      "args": ["--data-dir", "{data_dir}", "--endpoint", "{workbench_url}/api/v2/events/batch"]
    }
  ]
}
```

**字段要点说明**：

- `id`：全小写字母/数字/`.`/`-`/`_`，2–64 字符，全球唯一。
- `source_namespace`：写入 `raw_events.source` 的命名空间（如 `im.example`、`notes.notion`、`rss.feed`），匹配 `^[a-z][a-z0-9_]*(\.[a-z0-9_]+)*$`。
- `icon`：可选 `chat` | `rss` | `globe` | `mail` | `calendar` | `doc` | `tasks` | `code` | `plug`。
- `ui_views`：控制通用插件工作区自动渲染哪些视图标签，支持任意组合：
  - `im_threads` 显示会话列表、消息和会话排除开关，读取 `context.session_id` 与 `context.session_name`。
  - `social_feed`：动态流卡片视图（匹配 `kind == "social_post"`）
  - `article_reader`：长文阅读视图（匹配 `kind == "article"`）
  - `other_feeds`：其他子面视图（收藏、轻应用等非会话非文章内容）
  - `raw_stream`：通用非聊天三栏阅读器（笔记 / 日程 / 待办 / 代码 / 邮件），支持全文搜索、按 `kind` 筛选、单条隐私开关、一键「✦ 沉淀为记忆」与复制给 Agent
- `settings_schema` 支持字段类型：`boolean` | `string` | `text` | `string_list` | `select`。
- `daemon.args` 与 `actions[].args` 支持 6 个运行时变量插值（同时作为环境变量 `RAW_MEMORY_PLUGIN_DIR`、`RAW_MEMORY_DATA_DIR`、`RAW_MEMORY_PLUGIN_CONFIG`、`RAW_MEMORY_PLUGIN_STATE_DIR`、`RAW_MEMORY_WORKBENCH_URL` 注入进程）：
  - `{plugin_dir}`：当前插件安装目录绝对路径
  - `{data_dir}`：Raw Memory 数据目录（默认 `~/.local/share/context-hub-v2`）
  - `{config_path}`：该插件的配置文件绝对路径
  - `{state_dir}`：跨版本升级持久保留的插件运行状态目录（`<data_dir>/plugin_state/<id>`，推荐存放 `checkpoint.json`）
  - `{workbench_url}`：本地 Workbench 地址（默认 `http://127.0.0.1:8765`）
  - `{source_namespace}`：当前插件声明的数据命名空间
- **结构化同步输出契约**：同步动作向 `stdout` 输出单行 JSON 摘要（`{"status": "ok"|"auth_required"|"cli_missing"|"permission_denied"|"error"|"degraded", "ingest": {"created": 0, "updated": 0, "existing": 0}, "notes": [...]}`）。即使进程退出码为 `0`，非正常 `status` 也会被宿主识别为失败/降级、记录到 `last_run` 与 `logs/plugin_<id>.log` 并在界面提示。

### 3. 写入数据协议：`POST /api/v2/events/batch`

插件进程只需向本地总线发起标准 HTTP POST 即可将事件写入 Raw Memory，同一条记录按 `(source, provenance.connector, provenance.source_id)` 去重：

```json
{
  "events": [
    {
      "source": "im.example",
      "kind": "message",
      "t_start": 1795945000000,
      "actor": "Alice",
      "content": {
        "title": "项目群",
        "text": "周三下午三点对齐方案 B 细节。"
      },
      "context": {
        "session_id": "room_42",
        "session_name": "项目群",
        "surface": "chat",
        "sender": "Alice",
        "is_self": false
      },
      "provenance": {
        "connector": "rawmemory-connector-example",
        "source_id": "msg_room42_99182"
      },
      "privacy": {
        "tier": "shareable", "device_bound": true
      }
    }
  ]
}
```

> 推荐 `kind` 约定：`message`（聊天消息）、`social_post`（动态流）、`article`（长文/公众号）、`favorite`（收藏）、`note`（笔记）。

#### 实时事件如何续期和失效

清单里的 `consumption_mode` 可以是 `narrative`、`live_state` 或 `hybrid`。实时事件由连接器给出毫秒时间戳 `t_observed` 和 `valid_until`。日程建议用结束时间加短暂宽限期。未结束的任务按每次成功观察续期。取消或完成的工作要送回原来的 `source_id`、结束状态和已过期的时间戳。如果这次无法读到来源，请报告 `degraded`，不要仅因查询为空就把整批事项当作已完成。

- `provenance.content_hash` 表示业务内容，包括标题、正文、日程时间、状态和需要判断变更的字段。轮询时间和只因续期而变化的截止时间无需加入摘要。
- 同内容续期计为 `existing`，保留原文 ID、版本、索引和证据关系。续期保存在当前数据库中。仅从原文日志恢复后需再次同步以确认最新时效。首次设置或缩短有效期会写为更新，缺失截止字段不会取消已有期限。
- `context.state` 或 `context.status` 的值为 `closed`、`merged`、`completed`、`done`、`canceled` 或 `cancelled` 时，事项离开实时列表。授权范围内仍能检索历史。旧观察不能撤销较新的状态，权限收紧仍会生效。
- `GET /api/v2/context/health` 的 `live_active_count` 统计所有符合条件的活跃事项。默认 14 天日程窗口与 Agent 一致。单次返回的前 12 项、最多 50 项仅限制展示数量。
- `last_event_at_ms` 表示最后新增事件，`last_sync_at_ms` 和 `last_successful_sync_at_ms` 分别表示最后一次同步尝试与成功。只有 `sync`、`sync_now` 和 `sync_once` 参与同步冷却计时。手动导入动作 `sync_inbox` 只计入健康统计，保持手动触发。检测权限和检查环境不延迟新一轮采集。

### 4. 一键生成脚手架、校验与打包（`.rmplugin`）

无需手写样板文件，可以直接在 Raw Memory 客户端里完成全流程：

1. 打开 **「连接器 → 开发与上传插件」**。
2. **生成插件脚手架**：填写插件 ID、显示名、命名空间、作者与目标目录，点击 **「生成模板」**，自动产出 `manifest.json`、`scripts/sync.py` 与 `README.md`（等价 API：`POST /api/plugins/scaffold`）。
3. **开发并本地安装联调**：写完逻辑后，在「安装插件」里直接输入该本地目录路径安装调试，查看实时日志与 UI 渲染效果。
4. **校验与打包 `.rmplugin`**：在 **「校验与打包」** 输入插件目录路径，点击 **「校验清单」**（`POST /api/plugins/validate`）确认 0 Error，然后点击 **「打包 .rmplugin」**（`POST /api/plugins/pack`）。
5. 打包完成后会自动在 `<plugin_dir>/dist/` 下生成两份发布产物：
   - `<plugin_id>-v<version>.rmplugin`（可直接发给任何人拖拽安装的插件包）
   - `registry-entry.json`（含自动计算的 `sha256`、`download_url` 与元数据，用于提交社区目录 PR）

### 5. 上传与发布到社区市场（Magpie 模式）

为了让其他用户既能直接下载，又能通过社区目录一键订阅，按以下 4 步发布：

1. **创建独立 GitHub 仓库**（建议与 Raw Memory 主仓完全独立，例如 `https://github.com/<your-handle>/<plugin-id>`），并在 `README.md` 与 `manifest.json` 中写明社区免责声明和开源协议。
2. **发布 GitHub Release 并上传 `.rmplugin`**：
   ```bash
   gh release create v0.1.0 dist/<plugin_id>-v0.1.0.rmplugin \
     --title "v0.1.0" \
     --notes "SHA-256: <打包输出的 sha256>"
   ```
   > 用户现在已经可以通过「安装插件 → 粘贴 Release `.rmplugin` 链接」直接安装你的插件。
3. **提交 PR 到社区插件目录（Registry）**：
   - 将打包生成的 `dist/registry-entry.json` 追加到社区维护的目录仓库（格式参考 [`docs/community-registry-template.json`](community-registry-template.json)）的 `plugins` 数组中，并发起 Pull Request。
   - 社区维护者核对 `sha256`、合规声明与基础安全项后合并 PR。
4. **用户端自动可见**：所有订阅了该社区 `registry.json` 的 Raw Memory 用户，刷新目录后即可看到你的插件并一键安装更新。

---

## 三、完整插件管理 HTTP API 速查

| 端点 | 方法 | 用途 |
| :--- | :---: | :--- |
| `/api/plugins` | `GET` | 列出已安装插件、启用状态、守护进程状态、事件统计与已订阅目录 |
| `/api/plugins/install/upload` | `POST` | 上传 `.rmplugin` / `.zip`（支持 `multipart/form-data` 或 JSON `content_b64`） |
| `/api/plugins/install/url` | `POST` | 从 HTTPS `.rmplugin` 链接、Git URL 或本地目录/文件安装（支持可选 `expected_sha256` 校验） |
| `/api/plugins/{id}/enable` | `POST` | 启用或停用插件（停用自动终止其守护进程） |
| `/api/plugins/{id}` | `DELETE` | 卸载插件（停止进程并清理插件目录） |
| `/api/plugins/{id}/config` | `GET` / `POST` | 读取或保存插件动态配置（匹配 `settings_schema`） |
| `/api/plugins/{id}/daemon/start` | `POST` | 启动插件独立后台守护进程 |
| `/api/plugins/{id}/daemon/stop` | `POST` | 停止插件独立后台守护进程 |
| `/api/plugins/{id}/action/{action_id}` | `POST` | 执行插件声明的自定义动作（如权限引导、手动同步） |
| `/api/plugins/scaffold` | `POST` | 生成标准插件项目脚手架 |
| `/api/plugins/validate` | `POST` | 校验插件目录与 `manifest.json` 规范 |
| `/api/plugins/verify` | `POST` | 运行完整合规检验：静态安全/语法扫描 + 隔离沙箱双轮同步幂等校验 |
| `/api/plugins/pack` | `POST` | 打包 `.rmplugin`、计算 SHA-256 并生成 `registry-entry.json` |
| `/api/plugins/registries` | `GET` / `POST` / `DELETE` | 查询、订阅或取消订阅社区 `registry.json` 目录 |
| `/api/plugins/registries/catalog` | `GET` | 拉取指定社区目录的在线插件清单 |
| `/api/channels/source/{source}/events` | `GET` | 通用 `raw_stream` 插件内容流查询（支持 `kind`、`privacy`、`q` 过滤） |
| `/api/v2/health` | `GET` | 核对引擎是否支持设备限制 |
| `/api/channels/source/event/promote` | `POST` | 将任意插件事件绑定真实 `evidence_id` 一键沉淀为 L3 `Memory` / `Decision` |

---

## 四、插件工程规范、检验标准与开发者沙箱环境

所有提交至社区目录（Registry）的插件必须遵守以下 6 条硬性规则，并通过 `raw-memory-eval plugin verify` 自动化校验：

### 1. 六条开发硬规则
1. **零外部运行时依赖优先**：脚本类插件优先使用 Python 3 标准库（或单文件原生二进制），严禁要求用户在全局环境 `pip install` 第三方包。
2. **命名空间隔离**：只能写入 `manifest.json` 中声明的 `source_namespace`；严禁抢占内置活跃通道（`browser`、`clipboard`、`window`、`ai_chat`、`voice`、`vault`、`notes.manual`）。可接管预留槽位（如 `notes.obsidian`、`calendar.local`、`email.local`、`location`）或使用规范二级命名空间（`im.*`、`dev.*`、`tasks.*`、`feed.*`）。
3. **严格幂等去重**：每条事件必须提供稳定确定性的 `provenance.source_id`（基于源平台主键或规范路径 + 内容指纹），连续执行两次同步时第二次必须 `created == 0`。
4. **防止旧服务忽略设备限制。** 通讯、邮件、日历等需要设备限制的新记录应携带 `privacy.device_bound=true`，并在每批发送前确认 `/api/v2/health` 明确返回布尔值 `device_bound_supported: true`。若不支持，请停止发送并提示升级。升级不能扩大历史记录的使用范围，也不能绕过排除、撤回或凭据保护。
5. **零硬编码凭据与个人路径**：源码与夹具（`fixtures/`）中严禁出现任何 API Key / Token / 私钥、个人本机路径（`/Users/<name>/`）或真实个人数据；仅使用合成测试夹具。
6. **内置离线 Fixture 测试模式**：每个插件根目录提供 `fixtures/` 合成样例，并在同步脚本支持环境变量 `RAW_MEMORY_CONFORMANCE_FIXTURE=1` 与 `RAW_MEMORY_FIXTURE_DIR`，确保在无账号/无本地 App 的 GitHub Actions CI 中也能 100% 跑通全链路沙箱校验。

### 2. 本地开发者 CLI 工具链
```bash
# 1. 生成标准插件脚手架
raw-memory-eval plugin scaffold ./rawmemory-connector-demo \
  --id rawmemory-connector-demo \
  --name "Demo Connector" \
  --source notes.demo

# 2. 运行全量合规与沙箱幂等检验（自动起隔离临时 HubStore，跑 2 轮同步校验 Schema/隐私/幂等性）
raw-memory-eval plugin verify ./rawmemory-connector-demo

# 3. 打包成 .rmplugin + 计算 SHA-256 + 生成 registry-entry.json
raw-memory-eval plugin pack ./rawmemory-connector-demo --out-dir ./dist
```


## 工作台采集健康

同步动作可在标准 JSON 摘要顶层返回可选的 `capture_health` 对象。宿主只接收下列非负整数，缺失项保持未知。不要把个人标识、查询条件或错误原文放进这个对象。

| 字段 | 含义 |
| --- | --- |
| `eligible` | 确认枚举完整后，当前范围内符合条件的条目数。没有确切总数时省略 |
| `fetched` | 本轮扫描已取得的条目数。分批时按同一范围累计 |
| `limited` | 已取得的条目中只有部分内容的数量 |
| `last_complete_ms` | 当前范围最近一次完整读取且本地接收确认的时间，Unix 毫秒 |
| `first_incomplete_ms` | 上次完整同步后首次发现未完成的时间，Unix 毫秒。恢复后清除 |

账号或选择范围变化时请隔离累计值。宿主另行记录本轮连续失败的首次观测时间。权限检查和配置动作不能覆盖同步回执。工作台只展示已观测到的时间和数量，不能由此推定漏采条数或完整率。

## 本机采集回执

`sync`、`sync_now`、`sync_once` 和手动 `sync_inbox` 动作可以在标准输出的单个 JSON 摘要中加入顶层 `capture_receipt`。下面这轮同步提交了 4 条事件，另有 2 条还在等待下载。

```json
{
  "status": "degraded",
  "ingest": {"submitted": 4, "created": 2, "updated": 1, "existing": 1, "deleted_skipped": 0},
  "capture_receipt": {
    "schema": "capture-receipt-v1",
    "scope": "incremental",
    "submitted": 4,
    "created": 2,
    "updated": 1,
    "existing": 1,
    "deleted_skipped": 0,
    "unavailable": 2,
    "limits": ["cloud_placeholder", "partial"]
  }
}
```

| 回执字段 | 填写要求 |
| --- | --- |
| `schema` | 必填，固定为 `capture-receipt-v1` |
| `scope` | 必填。增量同步用 `incremental`，当前快照用 `snapshot`，受查询条数限制的样本用 `sample` |
| `submitted`、`created`、`updated`、`existing`、`deleted_skipped` | 必填，与本轮 `ingest` 逐项一致。提交数等于新增、更新、已存在和因撤回跳过四项之和 |
| `discovered`、`read`、`parsed` | 可选。同一范围、同一计量单位下发现、已读、已解析的条数，从左到右不得递增 |
| `filtered`、`excluded`、`pending`、`failed`、`unavailable`、`truncated` | 可选。分别记录被过滤、按设置排除、待处理、失败、当前不可读、正文被截断的条数。不同阶段可能重叠，不要相加推算总数 |
| `limits` | 可选。无重复的数组，仅接受 `source_cap`、`cloud_placeholder`、`pagination`、`unreadable`、`time_budget`、`partial`、`content_truncated` |

所有计数使用小于 2⁵³ 的非负整数。未知项请省略，只有确认零条时才填 0。不要加路径、账号、原始标识、正文、错误信息或其他字段。重复键、未知字段、超出 65,536 个字符的摘要、来源不符或数目不平都会使本轮回执失效。正常退出且摘要为 `ok` 或 `success` 时可提供回执。正常退出但只完成一部分时请用 `degraded`，并在 `limits` 中加入 `partial`。超时、执行失败和测试夹具不能提供有效的实采回执。旧版没有回执的同步仍可运行。

SDK 在发送到本机的事件批次中使用本轮宿主下发的临时标记。同进程 Hub 在提交成功后独立累计接收结果。只有实际接收了事件且两边计数相符才标记 `matched`，不一致标记 `mismatch` 并拒收该回执。零提交、未回传标记或接收端在另一进程时标记 `unobserved`。这些状态由宿主生成，插件不能自行确认。请勿记录或转发临时标记。

本机所有者可以查看最近 48 小时内最后一次适用的同步回执。宿主在 `last_syncs` 保存这份记录，普通动作、健康列表及权限检查不展示或刷新它。停用和隐私暂停期间不提供回执，重装、版本或配置变化后需重新同步。出现限制时，`gap_since_ms` 是宿主在最近 48 小时内首次看到本轮连续同类信号的时间。范围、动作或信号变化后单独计时。该时间不能确定实际中断起点。一次回执只能说明该轮的处理情况，判断上游覆盖率还需要独立的来源清单。

### 上游独立清单

对账程序应单独读取已授权的上游快照。SDK 提供纯函数 `build_capture_reference`。来源、采集器与闭区间必须和[本机完整性检查](context-integrity.md)完全相同。清单不随同步回执上传。示例假设独立快照有一个普通笔记。

```python
reference = build_capture_reference(
    source="sample.notes", connector="sample-reader",
    since_ms=start_ms, through_ms=finish_ms, snapshot_ms=snapshot_ms,
    total=1, complete=True,
    items=[dict(source_id=note_id, kind="note", t_start=modified_ms, body=text, title=title)],
)
```

函数按来源、采集器、原生标识计算键，正文和标题仅以 SHA-256 摘要进入清单。版本化记录还要提供相同的 `version`。对 `excluded`、`withdrawn`、`expired` 项只传入 `source_id` 和 `state`。如果只能遍历样本，保留默认 `complete=False`，不要把插件已提交的条数或本地数据库条数当作来源总量。
