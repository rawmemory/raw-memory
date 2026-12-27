<p align="center">
  <a href="https://rawmemory.app/zh/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="assets/raw-memory-banner-zh-dark.png" />
      <source media="(prefers-color-scheme: light)" srcset="assets/raw-memory-banner-zh-light.png" />
      <img src="assets/raw-memory-banner-zh.png" alt="Raw Memory · 你的完整上下文，都在聊天框之外。" width="100%" />
    </picture>
  </a>
</p>

<h1 align="center">Raw Memory · 本地优先个人原始数据与记忆引擎</h1>

<p align="center">
  <strong>你的完整上下文，都在聊天框之外。</strong><br />
  在 Mac 上采集录音、剪贴板、网页、窗口焦点和 AI 对话。你可以查原文、改 Markdown 记忆，也能让自己连接的助手接着用。
</p>

<p align="center">
  <a href="https://github.com/rawmemory/raw-memory/actions/workflows/ci.yml"><img src="https://github.com/rawmemory/raw-memory/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-brightgreen.svg" alt="MIT License" /></a>
  <a href="https://github.com/rawmemory/raw-memory/releases"><img src="https://img.shields.io/github/v/release/rawmemory/raw-memory?include_prereleases&label=release" alt="Release" /></a>
  <a href="https://rawmemory.app/zh/"><img src="https://img.shields.io/badge/website-rawmemory.app%2Fzh-111111.svg" alt="中文官网" /></a>
  <a href="benchmarks/results/longmemeval_s_e2e.json"><img src="https://img.shields.io/badge/v0.9_LongMemEval--S_E2E-89.6%25-16a34a.svg" alt="v0.9 LongMemEval-S E2E 89.6%" /></a>
  <a href="benchmarks/README.md"><img src="https://img.shields.io/badge/v0.9_LoCoMo_E2E-76.9%25_4--cat-2563eb.svg" alt="v0.9 LoCoMo E2E 76.9% (4 categories, population-weighted)" /></a>
  <a href="benchmarks/results/baseline_v03_bm25_summary.json"><img src="https://img.shields.io/badge/v0.3_BM25%2BRRF-1.93_ms_p50-0f172a.svg" alt="v0.3 LongMemEval-S lexical BM25+RRF retrieval, 1.93 ms p50" /></a>
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong> · <a href="https://github.com/rawmemory">Raw Memory 组织</a> · <a href="https://github.com/rawmemory/raw-memory/releases">macOS 客户端 (.dmg)</a> · <a href="https://rawmemory.app/zh/mcp">CLI &amp; MCP</a> · <a href="https://rawmemory.app/zh/benchmarks">公开评测</a> · <a href="https://github.com/rawmemory/awesome-personal-context/blob/main/README.zh-CN.md">个人上下文图谱</a> · <a href="docs/PLUGIN_SDK.md">插件 SDK</a>
</p>

---

用 Obsidian 或文本编辑器改一篇笔记，换到另一个已连接的 AI 助手就能查到新内容，无需重新导入。按[互操作验证指南](docs/INTEROPERABILITY.md)试一次，还可以用 SHA-256 核对召回前后的文件内容。

1. **在本机存储和检索。** 原始记录和 SQLite 检索索引保存在本机。切换到 Markdown 后，整理出的记忆和决策只以文件为准。旧库在迁移前沿用原格式。个人资料和凭据另存于加密私密库。存储与检索无需厂商云服务。
2. **追溯记忆来源。** 记忆与决策通过 `evidence_ids` 关联原始证据，可以查看对话上下文和决策变更记录。
3. **选择来源和助手。** 开启需要的来源，在工作台「接入 Agent」中手动连接本机助手。无需先生成记忆卡，助手就能检索符合条件的原始记录，包括你[导入的 AI 对话](channels/ai-chat/README.md)。通过 [CLI 或 MCP 获取带出处的简报](docs/context-brief.md)，查看近期日程、阻塞和已确认决定。
4. **分级授权。** 加密私密库用 AES-256-GCM 逐条加密。助手可直接读取 T1 字段，读取 T2 字段需经审批。T3 凭据可用于绑定域名的盲填等操作，助手看不到凭据明文。
5. **按需开启连接器。** 主程序随附 13 个可选连接器，覆盖文件、日历、邮件和项目管理等来源。选好来源和采集范围再开启。[社区插件](docs/PLUGIN_SDK.md)在独立进程中运行。微信连接器独立提供，默认关闭，主安装包和安装脚本均不捆绑。你也可以直接[手动导入有权使用的对话](channels/chat/README.md)。

你可以暂停采集，也可以排除网站或会话。排除只影响后续采集，已保存的内容可另行撤回。升级后，历史受限记录继续受保护。安装或开启采集不会自动连接助手，也不会把历史记录上传到云端。

### 哪些内容可能离开设备

- **助手推理。** 你接入的助手会收到请求召回的上下文。即使 CLI 或 MCP 服务运行在本机，使用云端模型的助手也可能把片段发给模型提供商。
- **记忆整理。** 请在「今天」检查 AutoDream 定时任务。新装 Mac 独立版需手动开启，其他安装方式可能已设为每天运行。`auto` 模式仅使用你手动接入的助手或配置在本机回环地址的模型服务。已连接的助手可能使用云端模型。直接调用远程模型需要单独选择，整理时会排除仅供本机助手使用的记录。可按[安装指南](docs/AGENT_INSTALL.md)切换为手动整理。
- **远程访问。** [Remote MCP](packages/hub/src/context_hub/remote_mcp.py) 需要单独授权。远程客户端无法读取限定设备的记录、历史受限内容或加密私密库中的密钥。获授 `knowledge:read` 权限的客户端可查询 Markdown 笔记摘要。文件夹同步由你选择的存储服务决定。

### 历史端到端答题准确率

以下是项目公布的 **v0.9 端到端（E2E）评测**。版本号标识评测所用的引擎。一个模型阅读召回内容并作答，另一个模型判分。

| 数据集 | 准确率 | 阅读模型 | 裁判模型 |
| --- | --- | --- | --- |
| [LongMemEval-S](benchmarks/results/longmemeval_s_e2e.json) | **89.6%**（448/500，含 30 道应拒答题） | Gemini Flash | GPT-4o |
| [LoCoMo Curated](benchmarks/README.md) | **76.9%**（[抽样 392 题](benchmarks/results/locomo10_curated_e2e_gemini25_gpt4o_judge.json)，按 4 类题目在总体中的占比加权得 76.94%，不含对抗题） | Gemini 2.5 Flash | GPT-4o |

[评测方法与分组权重](benchmarks/README.md)列出了各类题目的样本量。公开报告含汇总结果和部分错题，检索延迟另见下文。

---

## 本仓库包含的核心组件（引擎 + 原生桌面 App 一体仓）

[Raw Memory](https://github.com/rawmemory) 在本仓库维护本地记忆引擎与原生桌面客户端。`main` 上的功能与[已发布的安装包](https://github.com/rawmemory/raw-memory/releases)可能有差异。

| 组件 | 路径 | 说明 |
| :--- | :--- | :--- |
| **`Raw Memory.app`（macOS 14+）** | [`native/RawMemoryApp/`](native/RawMemoryApp/README.md) | 原生 SwiftUI 菜单栏客户端、嵌入式工作台与焦点采集，安装包见 [Releases](https://github.com/rawmemory/raw-memory/releases) |
| **核心引擎与 CLI / MCP** | [`packages/hub/`](packages/hub/) · [`packages/collectors/`](packages/collectors/) | `L0–L4` SQLite FTS5 混合检索、Wiki Vault、`~47-token` CLI 与 7 工具 Compact MCP |
| **分级加密私密库** | [`packages/vault/`](packages/vault/README.md) | 逐条 AES-256-GCM 加密存储、Touch ID 审批与域名绑定 Blind Fill |
| **工作台与评测套件** | [`packages/eval/`](packages/eval/) · [`benchmarks/`](benchmarks/README.md) | 本地 `:8765` Workbench UI、一键接入 Agent Studio 与 LoCoMo / LongMemEval 基准 |
| **`Read for Agent` 浏览器扩展** | [`extensions/browser/`](extensions/browser/README.md) | MV3 扩展，Defuddle 正文提纯、有效停留门控与 Vault 盲填 |

---

## 快速安装

### 直接安装 Mac 版

如果你的 Mac 使用 Apple 芯片并运行 macOS 14 或更新系统，可在[下载页](https://rawmemory.app/zh/beta)选择已开放下载的独立版。将 **Raw Memory Standalone.app** 拖入「应用程序」，弹出磁盘映像，再启动应用。它已带有引擎。先试用样例，再按需开启数据源、手动连接助手。

升级或换机前，请先退出旧应用、停止写入同一个库的引擎与定时任务，再备份整个资料库。请将 Markdown 文件、隐藏清单 `memory/.raw-memory-manifest.json` 和原始记录一起保存在同一份备份里。只复制 `.md` 仍能阅读文字，但助手需要核对引用才能使用有依据的卡片。恢复时请用完整备份，避免用旧清单覆盖新库。

若以前同时使用过 Markdown 和旧版时间线，可在「记忆全景 → 记忆目录」选择「核对旧版手记」。有些原文可能是你曾经主动移除的内容，只有逐条确认保存才会生成 Markdown 卡片。

### 命令行方式 1 · 复制一段话给你的 AI Agent 协助安装

把下面这段话粘贴给 **Claude Code、Cursor、Codex、Antigravity 或 Windsurf**，让助手核对安装，再由你选择是否接入。

```text
请按 https://rawmemory.app/agent-install.md 或 https://github.com/rawmemory/raw-memory 的 docs/AGENT_INSTALL.md 核对安装脚本。优先复用已有的 Raw Memory，缺失时再安装。先用隔离样本验证召回和原文，告诉我验证结果，并指出在哪里手动连接当前助手。导入私人记录前，请与我确认来源和日期范围。生成首批记忆或开启定时整理前，说明哪些内容会发给哪个模型，等我选择。告诉我如何打开本地工作台。
```

> 审查完整的非破坏性执行步骤：**[`docs/AGENT_INSTALL.md`](docs/AGENT_INSTALL.md)** · **[`rawmemory.app/agent-install.md`](https://rawmemory.app/agent-install.md)**

### 命令行方式 2 · 在终端安装并核对校验值（macOS 14+）

按[安装指南的第一步](docs/AGENT_INSTALL.md)检查现有环境。首次安装会先核对脚本的 SHA-256，再安装独立的 Python 3.12 运行目录和浏览器扩展。Apple 芯片 Mac 还会把菜单栏应用放入 `~/Applications`。这个流程会跳过剪贴板伴侣、录音 Skill 和后台任务注册。

已安装命令行工具时，可用 `raw-memory upgrade --check` 查询版本。使用独立 Mac 应用时，请在[下载页](https://rawmemory.app/zh/beta)查看对应的签名版本。

---

## 架构一览

详细设计见 **[RFC-0002：Raw Memory & Agent-as-Curator](docs/rfc/0002-hub-v2-agent-curator.md)** 与 **[RFC-0003：Reflexive Meta Memory Benchmark](docs/rfc/0003-meta-memory-benchmark.md)**。

```text
X for Agent 基础采集矩阵 + 开放社区连接器总线
  ├─ AI 会话（10 个增量来源，4 类文件导入）   ├─ Record for Agent (iOS/Watch + 本地 SenseVoice Skill)
  ├─ Clip for Agent (macOS 剪贴板, PNG 无损)  ├─ Read for Agent (Chrome/Arc/Safari + MV3 Defuddle + Blind Fill)
  ├─ Focus for Agent (macOS 活跃窗口)        ├─ Vault for Agent (AES-256-GCM T1/T2/T3 + Touch ID 审批)
  └─ Community Connectors (.rmplugin 独立插件进程 → 开放总线 POST /api/v2/events/batch)
                       │
                       ▼
Raw Memory 引擎: L0 raw/ (不可变原档) + L0.5 blobs/
              ──► hub.sqlite3（全文检索、可选向量索引、会话与证据关系）
              ──► memory/（可以直接编辑的 Markdown 记忆、项目档案与决策）
              ──► memory/MEMORY.md（当前记忆卡片索引，最多 200 行）
              ──► 核对原文、撤回记录和决策更新
              ──► 工作台（:8765）、命令行与手动连接的本机 Agent（MCP 或 Skill）
```

---

## 产品模块状态

| 渠道 / 模块 | 产品名 | 形态 / 路径 | 状态 | 核心能力 |
| :--- | :--- | :--- | :---: | :--- |
| 🧠 后端引擎 | **`Raw Memory`** | [`packages/hub/`](packages/hub/README.md) · `raw-memory` | ✅ 运行中 | L0–L4 存储、混合 BM25+RRF、Wiki v6、`Project Profiles`、双时序决策、7 工具 Compact MCP |
| 🍏 桌面端 | **`Raw Memory.app`** | [`native/RawMemoryApp/`](native/RawMemoryApp/README.md) | ✅ 已落地 | 原生 macOS 菜单栏健康守护、应用托管引擎（TCC 归属）、EventKit 日历/提醒、Touch ID Vault 审批、资源与低电量降频 |
| 📊 评测与调试 | **`Raw Memory Eval`** | [`packages/eval/`](packages/eval/) · `raw-memory-eval` | ✅ 运行中 | 本地调试工作台（`:8765`）、接入 Agent Studio、Feed Diffs、LoCoMo / LongMemEval / RFC-0003 反身性基准 |
| 🔐 私密库 | **`Vault for Agent`** | [`packages/vault/`](packages/vault/README.md) · `raw-vault` | ✅ 已落地 | 逐条 AES-256-GCM 加密孤岛、T1/T2/T3 分级 Broker、Touch ID 审批、域名绑定 Blind Fill 与脱敏盲执行 |
| 🌐 浏览器 | **`Read for Agent`** | [`extensions/browser/`](extensions/browser/README.md) + `browser.py` | ✅ 已落地 | WAL 无锁浏览历史 + MV3 v0.5.0 Defuddle 正文提纯、3 层有效停留、隐私防火墙与 Vault Blind Fill |
| 🤖 AI 会话 & 焦点 | `ai_chat` & `Focus` | [来源清单](channels/ai-chat/README.md) · [采集器](packages/collectors/src/context_collectors/) | ✅ 已落地 | 10 个本地 AI 会话增量采集来源（No-Echo），另支持 4 类归档文件导入，以及窗口焦点、剪贴板和音频采集 |
| 🔌 社区连接器 | **`Connector Plugins`** | [`docs/PLUGIN_SDK.md`](docs/PLUGIN_SDK.md) | ✅ 已落地 | 类似 Magpie 的开放 `.rmplugin` 协议、Zip-Slip 校验、社区 `registry.json` 目录订阅与脚手架工具链 |
| 🎙️ 语音配套 | **[`Record for Agent`](https://apps.apple.com/us/app/record-for-agent/id6831018336)** | iOS/watchOS + [`record-for-agent-skill`](https://github.com/rawmemory/record-for-agent-skill) | ✅ 已上线 (`v1.1.3`) | Watch/iPhone 免费录音（原生 iCloud Drive 直存 + 手表后台 AAC）+ 开源零 API SenseVoice-Small / 3D-Speaker 离线声纹分轨 Skill |

---

## 历史检索基准

LongMemEval-S 的检索延迟取决于引擎配置。以下两项均不含模型作答或 MCP 连接耗时。

- **v0.3 词法检索 BM25+RRF** 的 p50 为 [1.929 ms（约 1.93 ms）](benchmarks/results/baseline_v03_bm25_summary.json)。
- **v0.8 语义检索与重排** 的 p50 为 [2,796.24 ms](benchmarks/results/longmemeval_s.md)。

| 检索套件 | 计分题数 | [v0.2 基线](benchmarks/results/baseline_v02_summary.json) | [v0.3 词法检索 BM25+RRF](benchmarks/results/baseline_v03_bm25_summary.json) | v0.3 p50 |
| :--- | ---: | ---: | ---: | ---: |
| LongMemEval-S | 470 | 会话 R@5 3.2% | 会话 R@5 96.6% · 轮次 R@5 77.0% | [1.93 ms](benchmarks/results/baseline_v03_bm25_summary.json) |
| LongMemEval-Oracle | 470 | 会话 R@5 3.2% | 会话 R@1 100% · 轮次 R@5 84.3% | 0.64 ms |
| LoCoMo Curated | 1,982 | R@5 0.1% | R@5 61.25% · R@10 72.5% | 2.04 ms |

[Reflexive Meta 报告](benchmarks/results/reflexive_meta.md)另外用 18 个合成案例评估过期决策泄漏和召回效果。

---

## 接入 AI 助手

在本地工作台打开「接入 Agent」，选中一个客户端，核对配置后点连接。新开一个对话，验证能否召回。`main` 上的 [11 个接入预设](docs/AGENT_INSTALL.md)中，9 个默认使用 CLI Skill，2 个默认使用 Lite MCP。支持自动写入 MCP 配置的有 9 个，DeepSeek Harness 和 WorkBuddy 需要手动配置 MCP。

从 0.5.0-beta.11 开始，使用 `raw-memory agent verify` 可以[逐个连接和验证客户端](docs/agent-connections.md)，可以用 Codex 写入一条记忆，再让另一个助手核对原文。

## 源码开发快速开始

```bash
# 1. 安装依赖（Python 3.12 + uv）
uv sync --extra dev

# 2. 检查本机采集通道可用性（只读，不修改数据）
uv run raw-collectors doctor --collector all --since-days 7

# 3. 启动本地调试台（Workbench :8765）
uv run raw-memory-eval workbench --port 8765

# 4. 运行全量 lint、JS 检查、安全/中立性守卫与单测
make check-all
```

---

## Raw Memory 生态全景

| 仓库 | 定位 | 说明 |
| :--- | :---: | :--- |
| **[rawmemory/raw-memory](https://github.com/rawmemory/raw-memory)** | 核心引擎 + App | 本地优先个人记忆引擎、`Raw Memory.app`、`Read for Agent`、CLI/MCP 与 Touch ID Vault *（当前仓库）* |
| **[rawmemory/awesome-personal-context](https://github.com/rawmemory/awesome-personal-context)** | 中立研究图谱 | 严格人工审核的 73+ 纯个人上下文系统目录与四阶段闭环看板 |
| **[rawmemory/record-for-agent-skill](https://github.com/rawmemory/record-for-agent-skill)** | 官方语音 Skill | 零 API SenseVoice 离线转写与 3D-Speaker 声纹分轨（配套 [Record for Agent App](https://apps.apple.com/us/app/record-for-agent/id6831018336)） |
| **[BENZEMA216/rawmemory-connectors](https://github.com/BENZEMA216/rawmemory-connectors)** · **[社区目录](https://github.com/BENZEMA216/rawmemory-connectors-registry)** | 独立社区生态 | 与核心物理隔离的 `.rmplugin` 社区连接器与 SHA-256 校验目录 |

## 导航与开源治理

- **架构与协议**：[RFC-0002](docs/rfc/0002-hub-v2-agent-curator.md) · [RFC-0003](docs/rfc/0003-meta-memory-benchmark.md) · [事件 Schema](schema/context-event.schema.json) · [插件 SDK](docs/PLUGIN_SDK.md) · [Roadmap](ROADMAP.md)
- **开源社区**：[贡献指南 (CONTRIBUTING)](CONTRIBUTING.md) · [安全策略 (SECURITY)](SECURITY.md) · [行为准则 (CODE_OF_CONDUCT)](CODE_OF_CONDUCT.md) · [GitHub Discussions](https://github.com/rawmemory/raw-memory/discussions)
- **开源协议**：本项目基于 **[MIT License](LICENSE)** 开源。
