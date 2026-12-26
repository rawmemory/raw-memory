# Chat Archive Importer & Community Connector Bridge

使用[离线导入器](../../packages/collectors/src/context_collectors/chat.py)导入选定的聊天记录。手动连接本机 Agent 后，它可以检索这些新记录。想跳过某个会话，可在工作台排除该会话。排除只影响以后的采集，已保存的记录要另行撤回。升级不会自动改变历史受限记录的权限。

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
# 导入选定的本地离线聊天备份文件
uv run raw-collectors import-im export.jsonl

# 导入选定的对话文本
uv run raw-collectors paste-chat --session-name "项目讨论" --file thread.txt
```
