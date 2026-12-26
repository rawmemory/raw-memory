# Chat Archive Importer & Community Connector Bridge

主仓库仅保留 **平台中立的本地归档导入能力**（[`packages/collectors/src/context_collectors/chat.py`](../../packages/collectors/src/context_collectors/chat.py)）以及通用聊天隐私边界控制器（所有导入消息默认 `privacy.tier = "local_only"`，需用户按会话显式放行后才对 Agent MCP 可见）。

> **第三方 IM 实时采集与生态隔离**：
> 所有针对特定第三方 IM / 社交客户端的实时采集能力均**已完全剥离出 Raw Memory 主产品**，通过 **Connector Plugin Protocol v1** 以独立社区连接器插件（`.rmplugin`）形式按需安装与独立进程运行。
> 详见 **[`docs/PLUGIN_SDK.md`](../../docs/PLUGIN_SDK.md)**。

## 核心支持的通用本地导出格式（离线文件导入）

- 标准 JSON / JSONL（含 ChatLab、增量归档 JSONL 等通用结构）
- UTF-8 CSV / 多行 TXT / HTML / ZIP 离线备份包
- Workbench 通用剪贴板文本粘贴导入（`POST /api/channels/chat/paste` 或 `uv run raw-collectors paste-chat`）

## 常用 CLI

收件箱只在文件稳定、结构完整且全部消息已确认送达后保存进度。导入中断或归档损坏时保留旧进度，待文件完整后再试。要单独核对一份已追踪归档，可使用[只读采集核对](../../docs/subsystems/capture-coverage.md)的 `--collector im --compare --im-archive` 选项。

```bash
# 导入本地离线聊天备份文件（默认 local_only）
uv run raw-collectors import-im export.jsonl

# 导入粘贴的对话文本（默认 local_only）
uv run raw-collectors paste-chat --session-name "项目讨论" --file thread.txt
```
