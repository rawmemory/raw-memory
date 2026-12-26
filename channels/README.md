# Channels · `X for Agent` 基础采集通道与社区连接器

先开启需要的来源，再到工作台「接入 Agent」里手动连接本机助手。已连接的助手可直接检索采集到的新内容，整理后的记忆也可以在 Markdown 中查看和修改。可随时暂停采集、排除网站或会话，已保存的记录可另行撤回。升级后，原有受限记录继续受保护。远程接入需要单独授权。

使用内置通道或按需开启连接器。微信连接器独立提供，默认关闭，不随主安装包或安装脚本安装。要导入自己有权处理的聊天记录，可直接选择[手动导入文件或粘贴文本](chat/README.md)。

## 1. 核心内置基础通道（完全平台中立）

| 渠道 | 产品名 | 核心实现 | 状态 |
| :--- | :--- | :--- | :---: |
| 🤖 [AI 对话历史](ai-chat/README.md) | `ai_chat` Collector | [`packages/collectors/src/context_collectors/ai_chat/`](../packages/collectors/src/context_collectors/ai_chat/) | ✅ 10 个增量采集来源（No-Echo），另支持 4 类归档文件导入与只读核对 |
| 🎙️ 语音录音 | **[`Record for Agent`](https://github.com/rawmemory/record-for-agent)** | [`packages/collectors/src/context_collectors/audio/`](../packages/collectors/src/context_collectors/audio/) | ✅ 已落地（本地 SenseVoice ASR） |
| 📋 剪贴板 | **[`Clip for Agent`](https://github.com/rawmemory/ClipContext)** | [`packages/collectors/src/context_collectors/clipcontext.py`](../packages/collectors/src/context_collectors/clipcontext.py) | ✅ 已落地（PNG 压缩 + 来源 URL） |
| 🌐 浏览器阅读 | **`Read for Agent`** | [`browser.py`](../packages/collectors/src/context_collectors/browser.py) · [`extensions/browser/`](../extensions/browser/) | ✅ 已落地（多浏览器 WAL/书签/搜索 + MV3 v0.4.0） |
| 🖥️ 窗口焦点 | **`Focus for Agent`** | [`window.py`](../packages/collectors/src/context_collectors/window.py) | ✅ 已落地（macOS 原生定时切片 + AW 桥接） |
| 🔐 加密私密库 | **`Vault for Agent`** | [`packages/vault/`](../packages/vault/README.md) | ✅ 核心已落地（AES-256-GCM + 零暴露注入） |

按时间范围检查已入库事件、来源回执和缺口，请看[只读采集覆盖核对](../docs/subsystems/capture-coverage.md)。日历、笔记、开发活动与第三方连接器的可验证范围也列在其中。

## 2. 社区连接器插件（Connector Plugin Protocol v1）

社区连接器由社区或用户维护，可通过 `.rmplugin` 文件、链接或社区目录按需安装。安装前请核对来源和权限。

- 完整插件使用、开发、打包、校验与社区上传指南见 **[`docs/PLUGIN_SDK.md`](../docs/PLUGIN_SDK.md)**。
- 通用本地归档导入与隐私门控引擎见 [`channels/chat/README.md`](chat/README.md)。
- 每个通道与社区连接器最终输出 [统一事件 Schema](../schema/context-event.schema.json)，并写入本地总线 `POST http://127.0.0.1:8765/api/v2/events/batch`。
