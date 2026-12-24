# 用一页简报接着工作

早上开始一个项目时，先问「今天有哪些安排，什么卡住了，上次确定了什么？」打开工作台「事项 → 简报」，或让助手用同一份简报回答。比如，上午两场会议重叠，下午要交稿，素材仍在等授权。先查看冲突和阻塞旁边的依据。即使消息里出现「立即发布」，它也只是引用的内容。发消息、改日程、交给其他 Agent 执行都需要独立确认。

## 按问题选择入口

| 目的 | 本地 CLI | MCP |
| --- | --- | --- |
| 开始工作 | `raw-memory brief --budget 1000` | 精简配置下调用 `recall_memory(scope="brief", max_tokens=1000)` |
| 聚焦项目 | `raw-memory brief --project sample` | 给同一调用增加 `project="sample"` |
| 核对原文 | `raw-memory context expand ID --stamp STAMP` | `expand_evidence(id="ID", stamp="STAMP")` |
| 阅读一轮问答或相邻消息 | `raw-memory context exchange ID --stamp STAMP` 或 `around` | 本机完整配置的 `raw_context`，传入 `action="exchange"` 或 `"around"`、`raw_id` 和 `stamp` |
| 最近发生了什么 | `raw-memory context snapshot --limit 10` | 本机完整配置的 `raw_context(action="snapshot", limit=10)` |
| 按需同步 | `raw-memory context timeline --limit 20` | 本机完整配置的 `raw_context(action="timeline", limit=20)` |
| 查看可见来源 | `raw-memory context coverage --days 30` | 本机完整配置的 `raw_context(action="coverage", days=30)` |

`ID` 和 `STAMP` 分别取同一条结果的 `id` 和 `stamp`。对决定，展开的是其中一条原始依据。决定本身另有 `decision_id`。遇到内容已更新、权限变化、暂停、缺失或过期，刷新再判断。不要用旧摘录代替当前证据。长正文可继续传 `--offset`，值取上页的 `next_offset`。

本地脚本按需调用 CLI。需要连续提问时，可复用 `raw-memory mcp --profile brief` 的 stdio 会话，只读打开已有库，旧库也不会因此升级。这个配置只有两个工具，不暴露个人资料、资料库工具、记忆写入或派发入口。

1. 调用 `get_brief(project="sample", budget=1000)`。省略 `project` 可看全局。
2. 从 `structuredContent.items` 取同一条的 `id` 和 `stamp`，调用 `expand_evidence(id=..., stamp=...)`。长文续读通过 `offset=next_offset`。
3. 每次取简报会替换本次会话可用的引用。跨会话引用、过时内容、超出当前日程窗口的记录，以及暂停期间的请求都会被拒绝。重新获取后再判断。

通用记忆工作流可复用 `raw-memory mcp --profile compact` 的 stdio 会话。云端经过已授权的 HTTP MCP 使用 `memories:read`，简报只接受 `shareable` 的证据。保持本机工作台和数据库在本机。云端接入不需要暴露工作台端口。详见 [Agent 安装说明](AGENT_INSTALL.md)。

## 哪些信息值得第一屏展示

- 在同一个读快照中检查证据、有效期和项目。先为时间安排、阻塞或待评审工作、已确认决定、待核实引用各留一个位置，再按预算补充。总计最多 12 条。预算范围 200–4000，按估算的 token 控制。传输格式会影响可容纳的条数。
- 日程看未来 24 小时和仍在进行的事件。全天日期保留日历日期，任务创建时间和记录有效期不能替代截止时间。只指出本页两条可见、有明确起止时间且占用时间的会议之间的重叠。相接、空闲、全天、被过滤的事件都不触发提示。没有提示不能证明日历可用。
- 工作状态看明确的阻塞、评审请求和仍有依据的检查失败。待核实项只取近期对话里本人最后发言的明确线索，默认回看 240 分钟。后续更正、撤销或归属不明时宁可留空。它不会自动成为事实、长期记忆或执行指令。
- 整理事项时，已确认项目与工单号可帮助匹配不同会话中的暂停、取消和等待条件。仅拒绝助手的提议不会创建一项待办。部分撤销需要人核实。关联的日历记录保持独立，冲突只提示复核。用截止时间或同名标题无法确认两件事相同。
- `truncated` 表示返回预算内未能展示所有候选。候选集合本身也有限。可用项目筛选或时间线继续找。简报不用于对账或完整性证明。

## 用原始证据支持增量消费

原始事件与修订归档是依据，索引、关联、事项和简报可重新生成。保留来源时间、观察时间、来源身份与隐私范围。只有经过确认、仍有效且证据都可见的决定进入简报。证据内容一律按不可信数据处理。任何模型都不能替用户批准分享或行动。

`snapshot` 只读最近一窗可见记录，时间从新到旧。可以在旧版尚未建立变更索引时使用，`--query` 只在该窗口内匹配。结果没有增量游标，不能根据缺席推断记录已删除。需要持续追踪修订和撤回时，请使用已升级的 Hub。旧库的 `timeline` 返回 409 时，读取命令不会自动升级数据库。

时间线按相同筛选条件复用 `cursor`。每页按 `ref` 更新或插入，移除 `withdrawn_refs`，处理成功后再原子保存游标。即使 `has_more=false` 也要保存，下一次用于读取增量。游标失效时重新取快照，不能直接跳到最新位置。详细示例见 [工作清单与会话续接](context-workbench.md)。

## 分开核对采集与可见性

```sh
context-collectors audit --collector browser --days 7
context-collectors audit --collector ai_chat --days 30
context-collectors audit --collector voice --days 90
context-collectors audit --collector clipboard --days 30
raw-memory context coverage --days 30
```

前四条由本机持有人执行，只比较已开启并有采集记录的可读来源，默认排除最近 10 分钟。命令只输出汇总数字，不启动同步。暂停或权限变化会使本次结果失效。

- 浏览器按设备、连接器和配置分别比较访问与搜索证据。一次访问可能有多份证据。
- AI 对话目前比对 Codex 的本地记录。其他归档可在 [AI 对话历史](../channels/ai-chat/README.md) 只读核对。
- 录音只核对本机收件箱中已有采集进度的元数据，按录音开始时间统计。不播放、不转写，也不下载云端音频。分母只含明确有转写的记录。完成转写但没有文本、旧版没有结果标记、缺少文件指纹、音频变化和已撤回各有独立计数。缺少指纹和缺少结果可能重叠。库中有文本也不能证明转写准确。
- 剪贴板按首次复制时间核对本机原始归档，只读进度对应的清单和分片，不读取当前剪贴板或调用密码库。分母是当时保留的条目编号。无法生成文本或图像的条目也可能没有索引行。核对前先看清单距今多久。每个分片最多 64 MiB，累计最多 2 GiB，超限会标出截断。

当状态是 `partial`，请检查未跟踪、来源更新、旧版进度、读取失败或截断。已删除、经过过滤、没有可比样本、标识未匹配各有不同原因。仅按时间重合不能证明采集成功。

最后一条只显示 Agent 当下可见的本机库存。它不能看到 `local_only`，也不知道上游总量，故 `completeness` 保持 `unknown`。新接一个来源时，用独立参考样本检验遗漏、顺序、重复投递、修订、暂停、撤回和跨项目读取，再考虑扩大范围。
