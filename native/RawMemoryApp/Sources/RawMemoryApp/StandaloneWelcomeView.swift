import AppKit
import SwiftUI

private final class StandaloneTitlebarDragNSView: NSView {
    private static let unifiedToolbarIdentifier = NSToolbar.Identifier("RawMemoryUnifiedTitlebar")

    override var mouseDownCanMoveWindow: Bool { true }

    override func viewDidMoveToWindow() {
        super.viewDidMoveToWindow()
        configureWindowChrome()
    }

    func configureWindowChrome() {
        guard let win = window else { return }
        win.isMovable = true
        win.isMovableByWindowBackground = true
        win.styleMask.insert(.fullSizeContentView)
        win.titleVisibility = .hidden
        win.titlebarAppearsTransparent = true
        win.titlebarSeparatorStyle = .none
        if win.toolbar?.identifier != Self.unifiedToolbarIdentifier {
            let toolbar = NSToolbar(identifier: Self.unifiedToolbarIdentifier)
            toolbar.displayMode = .iconOnly
            toolbar.allowsUserCustomization = false
            toolbar.autosavesConfiguration = false
            win.toolbar = toolbar
        }
        if win.toolbarStyle != .unified {
            win.toolbarStyle = .unified
        }
    }

    override func menu(for event: NSEvent) -> NSMenu? { nil }

    override func mouseDown(with event: NSEvent) {
        guard let win = window else {
            super.mouseDown(with: event)
            return
        }
        if event.clickCount == 2 {
            win.performZoom(nil)
        } else {
            win.performDrag(with: event)
        }
    }
}

private struct StandaloneTitlebarDragStrip: NSViewRepresentable {
    func makeNSView(context: Context) -> StandaloneTitlebarDragNSView {
        let view = StandaloneTitlebarDragNSView(frame: .zero)
        view.wantsLayer = true
        view.layer?.backgroundColor = NSColor.clear.cgColor
        return view
    }

    func updateNSView(_ nsView: StandaloneTitlebarDragNSView, context: Context) {
        nsView.configureWindowChrome()
    }
}

struct StandaloneWelcomeView: View {
    @ObservedObject var state: AppState
    @State private var sampleVerified: Bool?
    @State private var attempt = 0
    @State private var connection: StandaloneConnectionResult?
    @State private var connecting = false
    @State private var allowCollection = false
    @State private var existingHub = false
    @State private var moveFailed = false

    private var phase: StandaloneWelcomeScreen.Phase {
        if StandaloneSetup.mustMove { return .move }
        if state.standalonePortBusy { return .busy }
        if sampleVerified == nil { return .checking }
        return sampleVerified == true ? .ready : .failed
    }

    var body: some View {
        StandaloneWelcomeScreen(
            phase: phase, port: state.engine.port, connection: connection,
            connecting: connecting, allowCollection: $allowCollection,
            icon: NSApp.applicationIconImage,
            onConnect: connect,
            onContinue: proceed, existingHub: existingHub,
            rechecks: attempt, moveFailed: moveFailed
        )
        .overlay(alignment: .top) {
            StandaloneTitlebarDragStrip()
                .frame(height: 24)
                .padding(.leading, 92)
                .ignoresSafeArea(edges: .top)
        }
        .task(id: attempt) {
            guard !StandaloneSetup.mustMove, sampleVerified != true else { return }
            state.refreshStandalonePort()
            guard !state.standalonePortBusy else { return }
            existingHub = FileManager.default.fileExists(
                atPath: state.engine.dataDir.appendingPathComponent("hub.sqlite3").path
            )
            let verified = await state.verifyStandaloneSample()
            guard !Task.isCancelled else { return }
            sampleVerified = verified
            state.refreshStandalonePort()
        }
    }

    private func connect() {
        guard phase == .ready, !connecting else { return }
        connecting = true
        Task { @MainActor in
            connection = await state.connectStandaloneCodex()
            connecting = false
        }
    }

    private func proceed() {
        guard !connecting else { return }
        switch phase {
        case .move:
            if NSWorkspace.shared.open(URL(fileURLWithPath: "/Applications", isDirectory: true)) {
                // Otherwise Launch Services might reopen the mounted copy.
                NSApp.terminate(nil)
            } else {
                moveFailed = true
            }
        case .busy, .failed:
            // Retrying only re-runs the checks. Never start capture or replace a service.
            sampleVerified = nil
            allowCollection = false
            if connection == .failed { connection = nil }
            attempt += 1
        case .checking:
            break
        case .ready:
            state.startStandaloneWorkbench(allowCollection: allowCollection)
        }
    }
}

// Opaque native equivalents of the Workbench surface, ink and semantic status tokens.
// A solid background keeps subtitles legible with any wallpaper or accessibility settings.
private struct WelcomePalette {
    let dark: Bool

    private func color(_ light: Int, _ darkValue: Int) -> Color {
        let rgb = dark ? darkValue : light
        return Color(.sRGB, red: Double((rgb >> 16) & 255) / 255,
                     green: Double((rgb >> 8) & 255) / 255, blue: Double(rgb & 255) / 255)
    }

    var canvas: Color { color(0xF4F4F5, 0x131314) }
    var surface: Color { color(0xFFFFFF, 0x1E1F20) }
    var ink: Color { color(0x1F1F1F, 0xE3E3E3) }
    var body: Color { color(0x444746, 0xB4B6B8) }
    var buttonLabel: Color { color(0xFFFFFF, 0x131314) }
    var tonal: Color { color(0xEBEBED, 0x2B2C2F) }
    var line: Color { ink.opacity(0.11) }
    var success: Color { color(0x18794E, 0x81C995) }
    var warning: Color { color(0x9A5B13, 0xF6C873) }
    var issue: Color { color(0xB42318, 0xF28B82) }
}

private struct WelcomeButtonStyle: ButtonStyle {
    var primary = false
    @Environment(\.colorScheme) private var scheme
    @Environment(\.isEnabled) private var enabled
    @State private var hovering = false

    func makeBody(configuration: Configuration) -> some View {
        let palette = WelcomePalette(dark: scheme == .dark)
        configuration.label
            .font(.system(size: 13, weight: .semibold))
            .fixedSize()
            .padding(.horizontal, primary ? 20 : 15)
            .frame(height: primary ? 38 : 32)
            .foregroundStyle(primary ? palette.buttonLabel : palette.ink)
            .background(primary ? palette.ink : palette.tonal, in: Capsule())
            .overlay(Capsule().stroke(hovering && enabled ? palette.body : .clear))
            .contentShape(Capsule())
            .opacity(!enabled ? 0.45 : configuration.isPressed ? 0.76 : 1)
            .onHover { hovering = $0 }
    }
}

/// Pure presentation. Allows visual review of every first-run state without starting
/// capture, touching the real Hub or asking macOS for access to another application.
struct StandaloneWelcomeScreen: View {
    enum Phase { case move, busy, checking, failed, ready }

    let phase: Phase
    let port: Int
    let connection: StandaloneConnectionResult?
    let connecting: Bool
    @Binding var allowCollection: Bool
    let icon: NSImage
    let onConnect: () -> Void
    let onContinue: () -> Void
    var existingHub = false
    var rechecks = 0
    var moveFailed = false
    var chinese = Locale.preferredLanguages.first?.hasPrefix("zh") == true
    @Environment(\.colorScheme) private var scheme

    private var palette: WelcomePalette { WelcomePalette(dark: scheme == .dark) }

    private func localized(_ zh: String, _ en: String) -> String { chinese ? zh : en }

    var body: some View {
        ViewThatFits(in: .vertical) {
            VStack(spacing: 20) { content(compact: false); actions }
                .fixedSize(horizontal: false, vertical: true)
            VStack(spacing: 10) {
                ScrollView { content(compact: true) }
                    .scrollBounceBehavior(.basedOnSize)
                actions
            }
        }
        .frame(maxWidth: 600)
        .padding(.horizontal, 28)
        .padding(.top, 42)
        .padding(.bottom, 26)
        .frame(minWidth: 520, maxWidth: .infinity, minHeight: 440, maxHeight: .infinity)
        .foregroundStyle(palette.ink)
        .background(palette.canvas.ignoresSafeArea())
    }

    private func content(compact: Bool) -> some View {
        let size: CGFloat = compact ? 34 : 68
        return VStack(alignment: .leading, spacing: compact ? 10 : 22) {
            HStack(spacing: 14) {
                Image(nsImage: icon)
                    .resizable().interpolation(.high)
                    .frame(width: size, height: size)
                    .accessibilityHidden(true)
                VStack(alignment: .leading, spacing: 4) {
                    Text("Raw Memory")
                        .font(.system(size: compact ? 19 : 28, weight: .semibold))
                        .accessibilityAddTraits(.isHeader)
                    if !compact {
                        Text(localized("在这台 Mac 上找回笔记、对话和决定。",
                                       "Find your notes, conversations and decisions on this Mac."))
                            .font(.system(size: 14))
                            .foregroundStyle(palette.body)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
            }
            VStack(alignment: .leading, spacing: compact ? 8 : 18) {
                if phase == .move {
                    HStack(spacing: 24) {
                        Image(nsImage: icon).resizable().frame(width: 56, height: 56)
                        Image(systemName: "arrow.right").font(.system(size: 21, weight: .medium))
                        Image(systemName: "folder.fill").font(.system(size: 44))
                    }
                    .foregroundStyle(palette.body)
                    .frame(maxWidth: .infinity)
                    .accessibilityHidden(true)
                }
                readiness
                if phase == .ready || phase == .checking {
                    separator
                    codex
                    separator
                    collection
                }
            }
            .padding(compact ? 12 : 22)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(palette.surface, in: RoundedRectangle(cornerRadius: 14))
            .overlay(RoundedRectangle(cornerRadius: 14).strokeBorder(palette.line))
        }
    }

    private var separator: some View {
        Rectangle().fill(palette.line).frame(height: 1).padding(.leading, 36)
    }

    private func row<Accessory: View>(
        _ title: String, symbol: String, color: Color, text: String,
        @ViewBuilder accessory: () -> Accessory
    ) -> some View {
        HStack(alignment: .top, spacing: 12) {
            Image(systemName: symbol)
                .font(.system(size: 17, weight: .medium))
                .foregroundStyle(color)
                .frame(width: 24, height: 24)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 6) {
                HStack(spacing: 10) {
                    Text(title)
                        .font(.system(size: 15, weight: .semibold))
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityAddTraits(.isHeader)
                    Spacer(minLength: 0)
                    accessory()
                }
                .frame(minHeight: 24)
                Text(text)
                    .font(.system(size: 13))
                    .lineSpacing(3)
                    .foregroundStyle(palette.body)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .accessibilityElement(children: .contain)
    }

    @ViewBuilder private var readiness: some View {
        switch phase {
        case .move:
            row(localized("先把应用拖入「应用程序」", "Move the app to Applications"),
                symbol: "folder", color: moveFailed ? palette.issue : palette.ink,
                text: moveFailed
                    ? localized("请手动退出，在访达按 ⇧⌘A 打开「应用程序」，拖入应用后从那里打开。",
                                "Quit, press ⇧⌘A in Finder to open Applications, then drag the app there and open it.")
                    : localized("退出后，从磁盘映像把应用拖入「应用程序」，再从那里打开。这一步不会启动采集或更改 Codex 设置。",
                                "After quitting, drag the app from the disk image to Applications and open it there. Collection and Codex settings stay unchanged.")) { EmptyView() }
        case .busy:
            row(rechecks == 0 ? localized("本机端口 \(port) 正在使用", "Local port \(port) is in use")
                              : localized("第 \(rechecks) 次复查，端口 \(port) 仍被占用",
                                          "Check \(rechecks) · Port \(port) is still in use"),
                symbol: "exclamationmark.triangle", color: palette.warning,
                text: localized("现有服务仍在运行。如要打开这个版本，请先退出占用端口的应用，再点「重新检查」。检查不会接管服务或开启采集。",
                                "The existing service is still running. To use this version, quit the app using this port, then check again. Checking won’t replace a service or start collection.")) { EmptyView() }
        case .failed:
            row(localized("本地检索未通过检查", "Local search needs attention"),
                symbol: "exclamationmark.circle", color: palette.issue,
                text: localized("内置引擎未能检索样例。请重试，若仍失败，请从原下载渠道重新安装完整应用。无需另外安装 Python。",
                                "The built-in engine couldn’t find the sample. Try again, or reinstall the complete app from the original source. There’s no need to install Python.")) { EmptyView() }
        case .checking:
            row(localized("正在测试本地检索", "Checking local search"),
                symbol: "magnifyingglass", color: palette.body,
                text: localized("正在临时目录检索内置样例。这个步骤不会导入你的资料。",
                                "Looking up a built-in sample in a temporary folder. This check won’t import your files.")) {
                ProgressView().controlSize(.small).accessibilityHidden(true)
            }
        case .ready:
            row(existingHub ? localized("已发现本机资料库", "Existing local library found")
                            : localized("本地检索已就绪", "Local search is ready"),
                symbol: "checkmark.circle.fill", color: palette.success,
                text: existingHub
                    ? localized("样例检查已通过。继续后将使用已有的 Raw Memory 资料库。想保留原来的使用方式，可以直接退出。",
                                "Sample passed. Continuing opens the existing Raw Memory library. Quit to leave your current setup as it is.")
                    : localized("已检索并清除内置样例，没有导入你的资料。",
                                "Sample found and cleared. No personal data was imported.")) { EmptyView() }
        }
    }

    private var connectionText: String {
        switch connection {
        case .connected:
            return localized("已安装 Skill。请重启 Codex 以加载它，之后请保留应用的位置。",
                             "Skill installed. Restart Codex to load it and keep this app in place.")
        case .existing:
            return localized("已保留现有配置。如果移动过应用，请在工作台的「接入 Agent」中重新连接。",
                             "Existing settings preserved. If you moved the app, reconnect under Connect Agents in Workbench.")
        case .protectedSettings:
            return localized("未改动现有设置。请在工作台检查暂停状态、配置文件或自定义 Skill。",
                             "Your settings are unchanged. Check for a paused connection, a custom skill or a configuration issue in Workbench.")
        case .failed:
            return localized("请检查 ~/.codex/skills 的写入权限后重试。也可以先打开工作台。",
                             "Check write access to ~/.codex/skills and try again, or open Workbench now.")
        case .moveApp:
            return localized("请先将应用拖入「应用程序」，再从那里打开。", "Move the app to Applications and open it there.")
        case nil:
            return localized("只向 ~/.codex/skills 添加缺少的 Skill，不会导入对话。使用云端助手时，检索结果可能发送给模型提供商。",
                             "Adds a missing skill to ~/.codex/skills. Hosted assistants may send search results to model providers.")
        }
    }

    private var codex: some View {
        row(localized("接入 Codex（可选）", "Connect Codex (optional)"),
            symbol: "link", color: palette.ink, text: connectionText) {
            if connecting {
                ProgressView().controlSize(.small)
                    .accessibilityLabel(localized("正在接入 Codex", "Connecting Codex"))
            } else if connection == nil || connection == .failed {
                Button(connection == nil ? localized("接入", "Connect") : localized("重试", "Retry"), action: onConnect)
                    .buttonStyle(WelcomeButtonStyle())
                    .accessibilityLabel(localized("接入 Codex", "Connect Codex"))
                    .accessibilityIdentifier("standalone.connect")
                    .disabled(phase != .ready)
            } else if connection == .connected {
                Image(systemName: "checkmark.circle.fill").foregroundStyle(palette.success)
                    .accessibilityLabel(localized("已接入", "Connected"))
            }
        }
    }

    private var collection: some View {
        let label = localized("本次运行期间采集", "Collect during this session")
        return row(label, symbol: "tray.and.arrow.down", color: palette.ink,
                   text: localized("可采集窗口焦点、AI 对话、浏览和剪贴板历史、录音，以及已授权的日历和提醒。退出应用后停止，下次打开时默认关闭。",
                                   "Includes active windows, AI chats, browsing and clipboard history, recordings and authorized calendars and reminders. Off by default. Stops on quit.")) {
            Toggle(label, isOn: $allowCollection)
                .labelsHidden().toggleStyle(.switch)
                .tint(palette.success)
                .accessibilityLabel(label)
                .accessibilityIdentifier("standalone.collection")
                .disabled(phase != .ready || connecting)
        }
    }

    private var actionLabel: String {
        switch phase {
        case .move: return localized("打开「应用程序」并退出", "Show Applications and Quit")
        case .busy: return localized("重新检查", "Check Again")
        case .failed: return localized("重试检索", "Retry Search")
        case .checking: return localized("正在检查…", "Checking…")
        case .ready:
            if allowCollection { return localized("开启采集并打开工作台", "Start Collection and Open Workbench") }
            return existingHub ? localized("打开现有资料库", "Open Existing Library")
                               : localized("打开工作台", "Open Workbench")
        }
    }

    private var actions: some View {
        HStack {
            Button(localized("退出", "Quit")) { NSApp.terminate(nil) }
                .buttonStyle(WelcomeButtonStyle())
                .keyboardShortcut(.cancelAction)
                .accessibilityIdentifier("standalone.quit")
            Spacer()
            Button(actionLabel, action: onContinue)
                .buttonStyle(WelcomeButtonStyle(primary: true))
                .keyboardShortcut(.defaultAction)
                .accessibilityIdentifier("standalone.continue")
                .disabled(phase == .checking || connecting)
        }
    }
}

struct StandaloneLaunchView: View {
    let port: Int
    let busy: Bool
    let missingRuntime: Bool
    let restarting: Bool
    let onRetry: () -> Void
    var externalStatus: String? = nil
    var onDiagnostics: (() -> Void)? = nil
    var chinese = Locale.preferredLanguages.first?.hasPrefix("zh") == true
    @Environment(\.colorScheme) private var scheme
    @State private var delayed = false

    private var palette: WelcomePalette { WelcomePalette(dark: scheme == .dark) }
    private func localized(_ zh: String, _ en: String) -> String { chinese ? zh : en }
    private var working: Bool { restarting || (!busy && !missingRuntime && !delayed) }
    private var title: String {
        if working { return localized("正在打开工作台", "Opening Workbench") }
        if busy { return localized("本机端口 \(port) 已被占用", "Local port \(port) is in use") }
        if missingRuntime { return localized("缺少内置引擎", "Built-in engine missing") }
        return localized("工作台还未就绪", "Workbench is taking longer than expected")
    }

    private var detail: String {
        if working {
            return localized("正在这台 Mac 上启动本地引擎，完成后会自动打开。",
                             "Starting the local engine on this Mac. Workbench will open automatically.")
        }
        if busy {
            return localized("为保护已有服务，连接已停止。请先退出占用端口的应用，再按上一步的选择重试启动。",
                             "The existing service was left alone. Quit the app using this port, then retry with your previous choices.")
        }
        if missingRuntime {
            return localized("请退出，再从原下载渠道重新安装完整应用。无需另装 Python。",
                             "Quit and install the complete app again from the original source. No separate Python installation is needed.")
        }
        if let externalStatus { return externalStatus }
        return localized("正在尝试恢复本地连接。你也可以重试启动，或退出后重新打开应用。",
                         "Trying to restore the local connection. You can retry now or quit and reopen the app.")
    }

    var body: some View {
        VStack(spacing: 16) {
            if working {
                ProgressView().controlSize(.regular).accessibilityHidden(true)
            } else {
                Image(systemName: "exclamationmark.triangle").font(.system(size: 26))
                    .foregroundStyle(palette.warning).accessibilityHidden(true)
            }
            Text(title).font(.system(size: 21, weight: .semibold)).accessibilityAddTraits(.isHeader)
            Text(detail).font(.system(size: 14)).foregroundStyle(palette.body)
                .lineSpacing(3).multilineTextAlignment(.center).frame(maxWidth: 420)
            if !working {
                HStack(spacing: 12) {
                    Button(localized("退出", "Quit")) { NSApp.terminate(nil) }
                        .buttonStyle(WelcomeButtonStyle()).keyboardShortcut(.cancelAction)
                    if let onDiagnostics {
                        Button(localized("提交离线诊断反馈", "Offline Feedback"), action: onDiagnostics)
                            .buttonStyle(WelcomeButtonStyle())
                    }
                    if !missingRuntime {
                        Button(localized("重试启动", "Retry Startup"), action: onRetry)
                            .buttonStyle(WelcomeButtonStyle(primary: true)).keyboardShortcut(.defaultAction)
                    }
                }.padding(.top, 8)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .foregroundStyle(palette.ink)
        .background(palette.canvas.ignoresSafeArea())
        .task(id: restarting) {
            delayed = false
            guard !restarting else { return }
            do {
                try await Task.sleep(for: .seconds(EngineManager.defaultColdStartHealthTimeoutSec))
                delayed = true
            } catch { return }
        }
    }
}
