# Chat Archive Importer & Community Connector Bridge

使用[离线导入器](../../packages/collectors/src/context_collectors/chat.py)导入选定的聊天记录。手动连接本机 Agent 后，它可以检索这些新记录。想跳过某个会话，可在工作台排除该会话。排除只影响以后的采集，已保存的记录要另行撤回。升级不会自动改变历史受限记录的权限。

> **手动导入无需插件。** 微信连接器是独立的可选组件，默认关闭，不随主安装包或安装脚本安装。请只选择有权处理的对话，先移除无关内容，再通过下方通用入口导入文件或粘贴文本。连接器权限与安装说明见[插件指南](../../docs/PLUGIN_SDK.md)。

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
