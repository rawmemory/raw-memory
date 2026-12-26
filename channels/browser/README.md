# Read for Agent · 浏览器通道

参阅[浏览器上下文的证据边界](../../docs/browser-context.md)，核对配置档、页面、正文和操作的来源。

1. **本地多浏览器无锁采集器**（[`packages/collectors/src/context_collectors/browser.py`](../../packages/collectors/src/context_collectors/browser.py)）：
   - 自动发现 Chrome / Arc / **Ego Lite** / Brave / Edge / Dia / Comet / Vivaldi / Opera / Safari / **Firefox / Zen** 历史与书签库（支持 `CONTEXT_BROWSER_PATHS` 扩展自定义路径）。
   - 从只读快照分页采集。同步报告按配置档标记积压、权限和 WAL 读取问题。
   - 过滤 OAuth/登录/子帧跳板噪声，按设置抽取**搜索词**（`kind="search_query"`）、同步**书签**（`kind="bookmark"`）、分组保存短时间连续重复访问和各次明细，并支持用户自定义屏蔽域（`browser_config.json`）。
   - 命令：`uv run raw-collectors sync --collector browser --since-days 7`
2. **Chrome / Arc / Ego Lite MV3 深度阅读扩展**（[`extensions/browser/`](../../extensions/browser/README.md)）：
   - 三层有效停留门禁（含无痕模式绝对防火墙 + Service Worker 休眠后实时状态恢复）+ Defuddle / Readability 正文转 Markdown。
   - 选区、复制分别保存为 `excerpt`，主动收藏 `page_pin` 可附批注。额外的 `page_activity` 默认关闭。可排除网站以停止后续采集，已保存的记录可另行撤回。
   - 在原扩展的提示中可撤销新剪藏和 Note，无需配对。旧记录或重装前的记录在工作台「浏览器」列表中删除。
   - 桌面配套版的[关联侧边栏](../../docs/browser-context.md#撤销和关联侧边栏)默认关闭，需先配对再手动开启。两步均不影响本机助手接入。

## 助手访问范围

桌面配套版按设置采集，跳过隐身窗口、排除网站和敏感内容。手动连接的本机助手可检索符合条件的新活动、阅读进度、信息流及相关摘录、跳转、对象事件、Note 和书签变化。私有统计和聚合视图仍只在工作台展示。

这些新记录不向远程客户端、跨设备同步或导出开放。使用云模型时，助手可能把检索片段发给服务商。旧离线队列、历史私密记录和明确设置的限制保持不变。独立商店送审版仍需在扩展中单独授权助手读取。
