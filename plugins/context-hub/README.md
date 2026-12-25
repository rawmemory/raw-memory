# Context Hub · Agent-Rooted Plugin (`plugins/context-hub`)

Context Hub is designed around two primary user experiences:
1. **Desktop Client / Background Collectors** (`context-collectors watch` + upcoming macOS menu bar helper)
2. **An Agent-Rooted Plugin** that gives your AI Agent (Antigravity / Codex / Claude Code / WorkBuddy) both structured Memory recall + curation tools (MCP) and **deep-linkable local Web Workbench views** opened directly from chat.

## What's Inside

- `plugin.json` — Plugin manifest declaring the 7-tool compact JIT MCP server, skills, and valid Workbench hash routes (`http://127.0.0.1:8765/#/<tab>`).
- `mcp.json` — Drop-in stdio MCP configuration (`raw-memory mcp --profile compact`, 7-tool compact JIT profile). If `raw-memory` is not on `PATH`, copy the resolved binary path from Workbench `#/agents` or run via `uv --directory /path/to/repo run raw-memory mcp --profile compact`.
- `skills/context-recall/SKILL.md` — Progressive-disclosure retrieval & in-chat deep-link behavior.
- `../../skills/context-curator/SKILL.md` — Agent-as-Curator synthesis rules & evidence-gating invariants.

## Quick Setup

1. Ensure the local Hub + Collectors are installed:
   ```bash
   uv sync
   uv run context-collectors doctor
   uv run context-collectors sync
   ```
2. Optional: start the local Web Workbench server (`:8765`) so in-chat deep links open instantaneously (or launch `Raw Memory.app`):
   ```bash
   uv run raw-memory-eval workbench --port 8765
   ```
3. Mount `mcp.json` into your Agent host (Antigravity, Codex `.codex/config.toml`, Claude Code `.mcp.json`, or WorkBuddy MCP settings) and load `skills/context-recall/SKILL.md` + `skills/context-curator/SKILL.md`.

## WorkBuddy 快速接入 / WorkBuddy setup

首次使用先装好本机 Raw Memory。已从手机同步的录音由 Mac 按你的选择导入 Hub。
仅在 Hub 中可供助手使用的内容会进入召回。无需向助手分享整个云盘、数据库或同步文件夹。

1. 打开 Raw Memory 工作台的连接中心，选择 WorkBuddy。能调用本机命令时只需一个 Skill。
2. 无终端时，改用「复制模板」，将内容填入 WorkBuddy 自定义 MCP 连接器。名称为 `raw-memory`，
   选择本机 stdio，命令为 `raw-memory`，三个参数依次是 `mcp`、`--profile`、`lite`。
   如果显示找不到命令，使用工作台模板里的完整程序路径。只启用一种方式。
3. 开一个新会话，明确说「请记住，演练周报要先写下一步」。换一个连接同一 Hub 的助手，
   询问「演练周报先写什么，请给出我的原话」。确认能召回后，主动要求替换旧偏好并复查。
   云端助手可能接收你主动调出的结果。请用合成示例试用。

The [client packages](../../agent-plugins/README.md) ship a three-tool stdio template.
The older `mcp.json` here is an opt-in seven-tool developer template. Avoid loading both.
If you manage a CodeBuddy CLI profile, the bundled CLI accepts the following local registration.

```sh
codebuddy mcp add -s user -t stdio raw-memory -- raw-memory mcp --profile lite
codebuddy mcp get raw-memory
```

The CLI writes to its selected profile. A separate desktop account may have different settings.
To disconnect, remove the connector in the same UI or use `codebuddy mcp remove raw-memory -s user`.
This leaves the Hub and the original recording intact. A [storage assessment](../../docs/WORKBUDDY_DRIVE.md)
covers separate cloud upload decisions.
