# Focus for Agent · 窗口焦点通道

实现位于 [`packages/collectors/src/context_collectors/window.py`](../../packages/collectors/src/context_collectors/window.py)：

- **双后端支持**：
  1. 若本机运行 ActivityWatch（`http://127.0.0.1:5600`），自动增量拉取 `aw-watcher-window` 事件；
  2. 否则自动回退至零依赖 macOS 原生前台窗口采样（`osascript` + `ioreg` `HIDIdleTime` 空闲检测）。
- **停留会话聚类（Session Coalescing）**：自动合并连续同窗口采样，过滤 `< 10s` 的高频切窗抖动。
- 手动连接本机 Agent 后，助手可按需检索已采集的焦点记录。原生 Mac 应用跳过密码管理器、锁屏界面、隐私浏览，以及识别到的邮件、短信、钱包和银行应用窗口。旧版受限记录不会随着升级开放。
- **命令**：`uv run raw-collectors doctor --collector window` / `uv run raw-collectors watch --collector window --interval 15`
