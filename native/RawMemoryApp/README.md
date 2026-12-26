# Raw Memory Desktop

macOS 14 及以上的菜单栏应用，用 SwiftUI 展示首启向导，在 WKWebView 中打开本机工作台。焦点传感器与日历接入由原生程序管理，第三方连接器在应用外单独运行。

## 用独立版开始

独立版适用于 Apple 芯片 Mac，应用内含 Python 运行时和工作台。安装和使用无需终端、Python 或 uv。

1. 打开已签名并公证的独立版磁盘映像，把应用拖入「应用程序」。如果已有同名应用，请先核对版本，保留正在使用的副本。
2. 从「应用程序」启动。首次检查在临时目录检索并清除一条内置样例。如果本机已有 Raw Memory 资料库，向导会在打开前提示。
3. 可选接入 Codex。只添加缺少的 Skill，保留既有连接、暂停状态、自定义文件与配置。接入后保持应用位置不变，重新打开 Codex。云端助手可能把检索内容发给模型提供商。
4. 选择「打开工作台」可直接按需使用。采集默认关闭。主动打开采集开关后，采集限于本次运行，退出后停止。重启时需要再次选择。

若提示端口 8765 正在使用，原有服务会继续运行。希望保留原有使用方式时直接退出即可。切换版本时先自行正常退出占用该端口的服务，再点「重新检查」。遇到样例检查错误可重试，持续失败时请从原下载渠道重新取得完整应用。

## 构建与验收

开发机需有 Xcode 命令行工具、uv 和 uv 管理的 Python 3.12。以下命令从仓库根目录执行。

```bash
# 主应用依赖已安装的外部引擎。默认签名为 ad hoc。
SIGN_IDENTITY=- bash native/RawMemoryApp/scripts/build_app.sh

# 构建含运行时的本机预览和 DMG
SIGN_IDENTITY=- bash native/RawMemoryApp/scripts/build_app.sh --standalone --dmg
uv run --frozen python -IBu native/RawMemoryApp/scripts/verify_standalone.py \
  dist/deliverables/macos-app/standalone/RawMemory-Preview-arm64.dmg
```

预览命名为 `Raw Memory Preview.app`，仅用于本机构建验收。校验脚本检查摘要、磁盘映像、应用签名与权限声明，复制到含中文、空格和单引号的路径，再运行隔离自检。无需替换「应用程序」中的任何副本或停止现有服务。

自检要求独立包具备 `RawMemoryInstallationCheck` 协议标记。脚本准备一个空的私有 HOME，将工作目录、`CFFIXED_USER_HOME` 与 `TMPDIR` 指向同处，屏蔽外部 PATH，直接运行包内原生入口。端口由系统分配，地址固定为 `127.0.0.1`。先模拟端口占用，释放后运行真实首启样例、手动模式、引擎归属校验、菜单脉冲、来源状态和退出。验收还检查零事件、无采集器、无自启项、工作台静态资源，以及另一临时 HOME 中的 Codex 重复接入与示例检索。

正式独立包由 `scripts/release_standalone.py` 的专用流程生成，使用独立的应用标识和组织签名。该流程的镜像验证也运行上述自检。发布还需要签名、公证、票据、Gatekeeper 和干净测试账户中的图形界面验收。不要将预览或依赖外部引擎的 DMG 改名分发。
