# Raw Memory Desktop

macOS 14 及以上的菜单栏应用，用 SwiftUI 展示首启向导，在 WKWebView 中打开本机工作台。焦点传感器与日历接入由原生程序管理，第三方连接器在应用外单独运行。

## 用独立版开始

独立版名为 **Raw Memory Standalone.app**，适用于 Apple 芯片 Mac。应用内含 Python 运行时和工作台，使用前无需打开终端或另装 Python、uv。若已有资料库，请先完整备份，退出使用同一资料库的旧应用和引擎。

1. 打开已签名并公证的独立版磁盘映像，把应用拖入「应用程序」。如果已有同名应用，请先核对版本，保留正在使用的副本。
2. 从「应用程序」启动。首次检查在临时目录检索并清除一条内置样例。如果本机已有 Raw Memory 资料库，向导会在打开前提示。
3. 可选接入 Codex。只添加缺少的 Skill，保留既有连接、暂停状态、自定义文件与配置。接入后保持应用位置不变，重新打开 Codex。云端助手可能把检索内容发给模型提供商。
4. 选择「打开工作台」可直接按需使用。采集默认关闭。主动打开采集开关后，采集限于本次运行，退出后停止。重启时需要再次选择。

### 从旧版升级

若旧版时间线的手记没有出现在 Markdown 中，可在「记忆全景 → 记忆目录」点「核对旧版手记」。逐条查看原文，选择保存或不再提示。关闭窗口会保留未处理的原状。旧版手动删过的文件可能没有删除凭据，请核对后再决定。已归档、已撤回、受限或无法核对的记录不会自动导入。独立版没有登录时自动启动的开关。

## 选择采集内容和助手

在工作台开启需要的来源，在「接入 Agent」里手动连接要使用的本机助手。连接后，助手按请求检索已采集的内容，无需逐条设置。可在菜单栏暂停采集，或在工作台排除来源、撤回已有记录。升级不会改变历史受限记录的权限。远程接入需要单独授权，使用云端模型的助手可能将检索到的片段交给模型提供商。

日历和提醒事项分别请求 macOS 完全访问权限。Raw Memory 只读取所选时间范围的日程和未完成的提醒，不修改原记录。新记录可供手动连接的本机助手检索，远程 MCP 无法读取。若提示升级引擎，请更新并重启本地服务后重新同步。焦点采集会跳过已识别的密码管理器、隐私浏览、邮件、短信和金融应用窗口。

## 常见问题与本机测试

在 macOS 上运行 `swift test --package-path native/RawMemoryApp`。测试以合成请求核对日历访问范围、旧版服务拒收和敏感窗口过滤，不读取系统日历或真实窗口。若仓库位于同步盘，可用 `--scratch-path "$(mktemp -d -t rawmemory-native-tests)"` 指定本地临时构建目录。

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

### 正式候选包的本机公证配置

组织签名仍需 `RM_ORG_CERT_SHA1` 与 `RM_ORG_TEAM_ID` 同时匹配。发布人员应在本机选择一种已获授权的公证凭据，彻底取消另一组环境变量。即使变量值为空，同时设置两组也会被拒绝。

| 配置方式 | 本机需要的引用 |
| --- | --- |
| 已有钥匙串配置 | 仅设置 `RM_NOTARY_PROFILE`，值为已配置的 profile 名称。 |
| App Store Connect 团队密钥 | 同时设置 `RM_ASC_KEY_ID` 和 `RM_ASC_ISSUER`。前者是 10 位大写英文字母或数字，后者是带连字符的小写标准 UUID。个人密钥不属于此流程。 |

团队密钥的路径固定为 `~/.appstoreconnect/private_keys/AuthKey_<ID>.p8`。文件必须已完整保存在本地、归当前用户所有、非空、无其他硬链接，权限为 `0400` 或 `0600`。路径各级不能是符号链接，用户目录及其下的凭据目录不允许其他用户写入。脚本只检查元数据，将文件路径、Key ID 和 Issuer ID 交给系统的 `xcrun notarytool`。不要把密钥内容写入命令、配置、日志或仓库。

`doctor` 只报告版本、签名身份数量、配置状态与工具可用性。它不会向 Apple 提交文件，也无法证明远端凭据有效。只有经授权并完整指定 `--submit-to-apple` 的 `notarize` 和 `finalize` 操作才可能上传。候选包摘要一致时可继续等待已有任务，若凭据在提交和等待之间变动则停止。公开下载校验另需 `--approve-download`。

离线回归可运行 `uv run --frozen pytest tests/test_standalone_release.py tests/test_standalone_notary.py`。测试使用合成文件和替代工具，不调用系统签名、公证或上传服务。
