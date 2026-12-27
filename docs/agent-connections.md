# 在 Codex 和其他本机助手之间接续工作

本说明适用于带有 `raw-memory agent verify` 的开发版本。先执行 `raw-memory agent --help` 确认安装版本。使用源码时，在本仓库的开发环境中用 `uv run raw-memory` 代替 `raw-memory`。

假设你在 Codex 里确定了展台布置，第二天想在 Gemini 中接着做。让两个客户端连接同一个本机资料库。第一端保存你明确要求记住的原句，第二端凭关键词找出对应的 Markdown 卡片，再展开原始证据。未保存的终端内容、登录信息和内部推理不会通过这个流程自动传递。

## 在 Codex 中以插件方式使用

希望在插件目录和 Skill 选择器中找到 Raw Memory 时，可以选用[本地 Codex 插件包](../agent-plugins/README.md)。它和下面的工作台接入是两种独立的安装方式。已有同名 Skill 时先在客户端检查来源，避免重复安装。

1. 将构建出的 `codex-plugin.zip` 解压到固定位置，进入包含 `.agents` 与 `plugins` 的目录。核对来源后运行 `codex plugin marketplace add "$PWD"`，再执行 `codex plugin add raw-memory@raw-memory-local`。
2. 用 `codex plugin list` 核对插件。新开会话并选择 Raw Memory，试问“这个项目上次定了什么？请列出原文依据。” 如果工作区没有可用证据，返回未找到即可。
3. 要卸载本地插件，运行 `codex plugin remove raw-memory@raw-memory-local`。若该本地源已不再需要，可用 `codex plugin marketplace remove raw-memory-local` 移除。记忆保留在本地。

该插件按需运行本地工具，需要可用的 Raw Memory 命令。只装插件不会自动采集数据或开启 MCP。工作台的「验证连接」和下方 `agent verify` 只检查由工作台或 Raw Memory CLI 管理的连接。通过插件目录单独安装时，请从 Codex 里验证。

## 在工作台操作

1. 在「接入 Agent」中选中一个本机客户端，核对后再连接。每个客户端单独选择。
2. 点击卡片上的「验证连接」。程序核对配置与资料库是否匹配，用本机 CLI 或 MCP 在临时库中读取一条合成样例并展开证据。与之匹配的仅本机可见对照记录应保持隐藏。结束后删除临时库。
3. 「本机验证通过」表明所选配置和本机工具能配合工作。新开一个客户端会话，确认工具已加载。若客户端要求信任或批准，请先核对操作范围。对私密项目，留意云端模型可能收到工具返回的片段。
4. 请助手“用 Raw Memory 查找展台布置的决定，并展开原文。找不到就告诉我”。观察是否真的调用工具，核对证据和原句。切换助手后可重复此步骤。

## 从命令行选择接入方式

在空白测试资料库中演练时，两端需使用同一个绝对路径。下例会在确认执行连接命令后修改当前用户的两个客户端配置。先查看已有设置和预览。只需一个助手时省略另一端。

```sh
raw-memory agent audit
raw-memory agent connect --client codex --mode lite --dry-run
raw-memory agent connect --client gemini_cli --mode lite --dry-run
```

确认预览中的客户端和目标文件后，再运行以下命令。已有配置不会自动切换模式。

```sh
raw-memory agent connect --client codex --mode lite
raw-memory agent verify --client codex --json
raw-memory agent connect --client gemini_cli --mode lite
raw-memory agent verify --client gemini_cli --json
```

指定资料库时，在每条命令开头使用 `raw-memory --data-dir "/absolute/path/to/library" agent …`。要把配置写入隔离的测试主目录，给子命令加 `--home-dir "/absolute/path/to/test-home"`。使用不同的测试主目录时，启动对应客户端也要选择相同的主目录。

| 模式 | 用途 |
| --- | --- |
| `auto` | 默认保留已有通道。首次连接优先安装单个 CLI Skill，Claude Desktop 和 Zed 默认启用 Lite MCP。 |
| `cli` | 助手按需运行本机命令。需要宿主允许执行命令。 |
| `lite` | MCP 暴露 `recall`、`expand`、`remember`。记录时需用户明确授权，使用逐字原句或现有证据。 |
| `brief` | 只读 MCP 仅提供 `get_brief` 和 `expand_evidence`，用于简报及其引用。 |

- 支持 Skill 和自动写入 MCP 配置的客户端有 `codex`、`claude_code`、`gemini_cli`、`opencode`、`cursor`、`windsurf` 和 `antigravity`。
- `claude_desktop` 和 `zed` 使用 MCP。`deepseek_harness` 和 `workbuddy` 支持 Skill，手动导入 MCP 的方法见[接入说明](AGENT_INSTALL.md)。
- 工具读取当前进程中的 `CODEX_HOME`、`CLAUDE_CONFIG_DIR`、`GEMINI_CLI_HOME` 和 OpenCode 的 `XDG_CONFIG_HOME`。自定义路径应为当前主目录内的绝对路径。在图形应用和终端的环境变量不同时，请从与客户端相同的环境运行命令，核对预览路径。
- `ready` 与 `host_verified: false` 一起返回。此检查不启动模型，不验证账号登录、工作区信任、宿主是否重载配置，或模型是否主动调用工具。
- `configuration_changed` 表示启动命令、资料库、工具限制或 Skill 与当前预期不同。`profile_conflict` 表示已有另一种接入模式。先核对配置或在工作台预览升级，工具不会在命令行静默覆盖这些差异。

## 暂停、恢复和断开

```sh
raw-memory agent pause
raw-memory agent resume
raw-memory agent disconnect --client codex --dry-run
raw-memory agent disconnect --client codex
```

暂停会阻止本机 Agent 继续读取，包括已打开的 MCP 会话。恢复前切回暂停时的配置目录。暂停期间断开某个客户端，该客户端不会随恢复重新连接。断开清理该客户端由 Raw Memory 管理的接入项，操作后重启客户端以结束已加载的服务。已交付的上下文不能从客户端历史中收回。远程授权需单独管理。

## Cross-client check

Connect each chosen client to the same library. Use `--dry-run` to review the target, then connect and verify. A local sample checks configuration and the selected CLI or MCP profile. Start a fresh conversation to confirm that the host actually invokes the tool. To test a handoff, explicitly save a harmless fact in one client, retrieve its source in another and check that withdrawing the source prevents subsequent reads.
