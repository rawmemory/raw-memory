# AI 对话历史

| 接入方式 | 支持的来源 |
| --- | --- |
| [本地增量采集](../../packages/collectors/src/context_collectors/ai_chat/collector.py)（10 种） | Antigravity、Antigravity CLI、Codex、Claude Code、Cursor、OpenCode、Gemini CLI、WorkBuddy、QClaw、DeepSeek |
| [网页会话归档导入](../../packages/collectors/src/context_collectors/ai_chat/archive.py)（4 类） | ChatGPT、Claude Web、DeepSeek、Gemini Takeout 的受支持 JSON 和 ZIP。需要自己提供导出文件。 |

在工作台「数据源 → AI 对话」按会话查看记录。日常同步检查最近 14 天内更新的本机文件。用「补齐历史」额外检查更早的本地文件。个别文件不完整时保留缺口，等来源可读后重试。

## 区分桌面会话和命令行输入

Antigravity CLI 在本机另存一套历史。它会给交互输入和脚本传入的指令打上相同标记。工作台将来源不明的提问显示为「命令行输入」。默认锁定为仅本机可读，保留会话和原始顺序，不根据提问里的路径推断项目，也不把这类输入当作本人的承诺。工作台有意忽略带内部标记的后台整理、会话续接指令和对应答复。

启用本机 AI 对话采集且未指定目录时，会检查 `~/.gemini/antigravity-cli/brain` 下各会话的 `.system_generated/logs/transcript.jsonl`。不跟随软链接，不接收多重硬链接文件。指定 `CONTEXT_ANTIGRAVITY_BRAIN_DIR`、`CONTEXT_ANTIGRAVITY_EXTRA_BRAIN_DIRS` 或 `CONTEXT_ANTIGRAVITY_SESSION_ROOTS` 后不会额外扫描默认命令行目录。需要核对时，可将下方命令的来源替换为 `antigravity_cli`。

手动导入独立文件时，用 `context-collectors import-chat --source antigravity_cli <文件>`。同步和导入都只写本机库，不进入 HTTP 发送队列。使用 `--hub-url` 时会跳过这类文件，并在同步报告中列出 `local_store_required`。去掉该参数后可以重试。

## 核对本机已有的对话

在「事项 → 来源覆盖 → 采集核对」选一个本机助手，再点「核对」。切换助手只改变选择。按下按钮才会读取该助手已启用、进度匹配的本地文件。默认核对近 30 天，跳过最近 10 分钟。暂停采集时不可用。

```sh
context-collectors audit --collector ai_chat --provider claude --days 30
```

可将 `claude` 换成 `codex`、`antigravity`、`antigravity_cli`、`cursor`、`opencode`、`gemini_cli`、`workbuddy`、`qclaw` 或 `deepseek`。省略 `--provider` 时只核对 Codex。这里只核对本机助手的主数据库或本地会话文件，不扫描网页账号、项目标记文件或额外的工作区数据库。

- 先看核对范围。正在写入、解析不完整或没有进度的文件单独列出。没有合格样本时无法计算覆盖率。待确认正文、时间无效和格式异常的计数可来自整个已检查文件，无法确定它们全都在所选日期内。
- 再看消息编号。每条可比消息只计一次。来源编号命中、仅时间相近、已撤回和未匹配各自统计。同编号出现不同版本时另记差异，不从编号推断哪一版正确。
- 在编号命中的消息里，核对清理后的正文指纹、时间和角色。原始顺序只看双方都有的来源序号，工具调用、空记录和过滤规则可能改变展示轮次。大段文本使用索引中的内容指纹，文件能否真正读取请在「核对原始记录」中确认。

结果只含计数。不会补采、推进采集进度、向 Agent 授权或发送对话内容。比对与采集共用清理规则，因此仍可能同时忽略未支持的记录格式。

两份记录的编号相同，可能有不同原因。

- Codex 有时在界面回答之外附带结构化的记忆引用。采集时先去除这类内部字段，保留前后的回答，再合并重复消息。
- Antigravity 的同一会话可能重复使用步骤编号。若两次用户输入的时间和轮次都明确不同，已归档的第一条保留原标识，另一条单独保存并锁定为仅本机可见。删除过的步骤不会借此重新出现。缺少时间或轮次时无法据此认定是两次输入。

## 核对和导入网页归档

在「历史导入」可先点「核对网页覆盖率」，对比同一账号、工作区和时段的记录。此操作只读取和统计。独立参考清单只能用于核对。首选有原生 ID 的会话和消息。把无法核对的 ID、正文、原始时间和顺序分别看作未知。原始节点可能为空白、附件、工具输出、分支或重复项，和可见消息的数量通常不同。部分导出仅包含提问。

点「导入到本机」才会写入，单个文件上限 128 MiB。新导入的网页对话默认为 `local_only`。暂停采集时保留只读核对。出现部分完成或冲突时请先核对文件，恢复采集后可安全重试。导入结果不能证明浏览器此前已经采到，也不代表账号全量历史。

```sh
context-collectors --data-dir /path/to/local-data import-chat --source auto /path/to/conversations.zip
```

网页归档只支持直接本机写入。不要使用 `--hub-url`。跨助手读取请看 [Agent 接入指南](../../docs/AGENT_INSTALL.md) 和 [简报与证据](../../docs/context-brief.md)。
