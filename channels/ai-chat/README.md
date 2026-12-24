# AI 对话历史

| 接入方式 | 支持的来源 |
| --- | --- |
| [本地增量采集](../../packages/collectors/src/context_collectors/ai_chat/collector.py)（9 个） | Antigravity、Codex、Claude Code、Cursor、OpenCode、Gemini CLI、WorkBuddy、QClaw、DeepSeek |
| [网页会话归档导入](../../packages/collectors/src/context_collectors/ai_chat/archive.py)（4 类） | ChatGPT、Claude Web、DeepSeek、Gemini Takeout 的受支持 JSON 和 ZIP。需要自己提供导出文件。 |

在工作台「数据源 → AI 对话」按会话查看记录。日常同步检查最近 14 天内更新的本机文件。用「补齐历史」额外检查更早的本地文件。个别文件不完整时保留缺口，等来源可读后重试。

两份记录的编号相同，可能有不同原因。

- Codex 有时在界面回答之外附带结构化的记忆引用。采集时先去除这类内部字段，保留前后的回答，再合并重复消息。
- Antigravity 的同一会话可能重复使用步骤编号。若两次用户输入的时间和轮次都明确不同，已归档的第一条保留原标识，另一条单独保存并锁定为仅本机可见。删除过的步骤不会借此重新出现。缺少时间或轮次时无法据此认定是两次输入。

在「历史导入」可先点「核对网页覆盖率」，对比同一账号、工作区和时段的记录。此操作只读取和统计。独立参考清单只能用于核对。首选有原生 ID 的会话和消息。把无法核对的 ID、正文、原始时间和顺序分别看作未知。原始节点可能为空白、附件、工具输出、分支或重复项，和可见消息的数量通常不同。部分导出仅包含提问。

点「导入到本机」才会写入，单个文件上限 128 MiB。新导入的网页对话默认为 `local_only`。暂停采集时保留只读核对。出现部分完成或冲突时请先核对文件，恢复采集后可安全重试。导入结果不能证明浏览器此前已经采到，也不代表账号全量历史。

```sh
context-collectors --data-dir /path/to/local-data import-chat --source auto /path/to/conversations.zip
```

网页归档只支持直接本机写入。不要使用 `--hub-url`。跨助手读取请看 [Agent 接入指南](../../docs/AGENT_INSTALL.md) 和 [简报与证据](../../docs/context-brief.md)。
