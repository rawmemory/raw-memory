# Raw Memory JSONL 归档格式

[context-event.schema.json](context-event.schema.json) 使用 JSON Schema Draft 2020-12。
对每个非空行单独校验。每行是一个 UTF-8 JSON 对象，以换行符结束。两种记录分开存放。

| 相对于数据目录的路径 | 每行内容 |
| --- | --- |
| `raw/YYYY/MM/DD/<source>.jsonl` | 一条 ContextEvent。按 `t_start` 的 UTC 日期分桶，文件名中的 `/` 和 `..` 替换为 `_`。 |
| `raw/_tombstones.jsonl` | 一条撤销记录，仅含原事件 `id` 和撤销时间 `deleted_at`。 |

例如，以下事件写入 `raw/2025/01/01/notes.fixture.jsonl`。

```json
{"id":"ev_sample","source":"notes.fixture","kind":"note","t_start":1735689600000,"t_end":1735689600000,"t_observed":1735689601000,"project":"garden","content":{"text":"Plant seeds"},"provenance":{"connector":"fixture","source_id":"note-1"},"privacy":{"tier":"shareable","device_bound":true}}
```

撤销该事件时，向 `raw/_tombstones.jsonl` 追加一行。

```json
{"id":"ev_sample","deleted_at":1735689700000}
```

## 外部写入与撤销

- 在线写入请使用 Hub 的 `POST /api/v2/events/batch`，由 Hub 处理隐私规则、去重、持久化与索引。归档 schema 描述的是落盘记录，API 可在接收后补齐部分字段。
- 离线写入请使用独立数据目录，先按 schema 校验，避免与 Hub 并发写入。仅追加完整行，落盘后再确认成功。保留原始文件及顺序，不要就地修改、截断或重用已撤销的 ID。以下划线开头的文件名保留给系统。
- 为每条证据分配唯一且稳定的 `id`。同一来源记录使用固定的 `source`、`provenance.connector`、`provenance.source_id` 和证据 ID。使用内置来源或类似 `notes.fixture` 的命名空间。扩展字段放入 `content`、`context` 或 `provenance.extra`，不要添加自定义顶层键。
- 时间为 Unix 毫秒，`t_end >= t_start`。可选的 `valid_until` 表示观察结果的有效期。浏览记录可带 `context.curation_tier`，例如 `raw_history` 或 `low_signal`。
- 显式指定 `privacy.tier`。上例中的 `shareable` 与 `device_bound: true` 允许用户手动连接的本机助手检索符合条件的记录，同时禁止 Raw Memory 通过远程接口分发这条记录。助手自身可能使用云端模型。设备限制字段缺失或为 `false` 都不代表用户授权远程访问。
- 离线写入供本机助手检索的新记录时，必须显式写入 `device_bound: true`。重放会沿用归档记录的权限，不会应用今天的采集默认值。不要批量改写历史记录。密钥、排除项和受限记录继续受保护。归档可能包含全文，应限制目录访问权限。
- 按来源撤销时，向 `POST /api/v2/events/revoke` 提交 `source`、`connector` 和 `source_id`。Hub 撤下相关索引和引用，在数据库提交后记录 tombstone。读取归档时，先收集撤销 ID，再排除这些 ID 的**所有版本**。原始文件仍保留历史字节，撤销不会擦除已有副本。直接追加文件不会即时更新运行中的 Hub。

## 重放和备份

在独立数据目录中运行 `raw-memory --data-dir <目录> rebuild`。重建先处理撤销，再按路径排序、文件内按行重放日志。缺失的事件按正常接收流程恢复。对 SQLite 中已有的 ID，保留当前版本、人工校对、隐私设置、软删除状态及录音别名。需要更新已有事件时请走 Hub 写入接口。

重建会刷新全文和分块索引、实体、锚点和自动链接，并清除原始事件的可选语义向量。整理者添加的链接、情景归属、记忆与决策的证据关系保留，已撤销的证据除外。SQLite 在一个事务中完成重建，提交前检查外键和数据库完整性。解析、重放或检查失败会回滚数据库变更。

命令输出中的 `replayed_raw_events` 统计未撤销的日志行数，包含同一 ID 的多次写入。`restored_raw_events` 统计新恢复的记录数，`indexed_raw_events` 统计最终参与索引的未删除记录数。

备份请保留整个数据目录，包括一致的 `hub.sqlite3` 快照、`raw/` 和 `blobs/`。仅凭 JSONL 无法恢复人工整理状态、所有录音别名或后续隐私设置。

协议背景见 [RFC 0001 §4](../docs/rfc/0001-context-integration.md)。[归档契约测试](../tests/test_context_event_schema.py) 通过实际写入与撤销生成样本，在完整 pytest 测试中逐行校验。
