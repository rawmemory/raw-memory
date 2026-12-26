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

    private let chinese = Locale.preferredLanguages.first?.hasPrefix("zh") == true

    private func localized(_ zh: String, _ en: String) -> String {
        chinese ? zh : en
    }

    var body: some View {
        GeometryReader { viewport in
            ScrollView {
                VStack(spacing: 24) {
                    VStack(spacing: 8) {
                        Image(nsImage: NSApp.applicationIconImage)
                            .resizable()
                            .frame(width: 80, height: 80)
                            .accessibilityHidden(true)
                        Text("Raw Memory")
                            .font(.system(size: 30, weight: .bold, design: .rounded))
                            .accessibilityAddTraits(.isHeader)
                        Text(localized("用内置样例试试本地检索，无需导入个人资料。",
                                       "Try local search with a built-in sample, without importing your data."))
                            .foregroundStyle(.secondary)
                            .multilineTextAlignment(.center)
                    }

                    VStack(alignment: .leading, spacing: 18) {
                        sample
                        Divider()
                        codex
                        Divider()
                        collection
                    }
                    .padding(22)
                    .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 16))
                    .overlay(RoundedRectangle(cornerRadius: 16).stroke(.separator, lineWidth: 0.5))

                    if StandaloneSetup.mustMove {
                        Text(localized("请退出，将应用拖入「应用程序」，再打开工作台。",
                                       "Quit and drag the app into Applications before opening Workbench."))
                            .foregroundStyle(.secondary)
                    } else if state.standalonePortBusy {
                        Text(localized("本机 8765 端口不可用。可以继续使用原工作台，或退出原服务后重试。",
                                       "Local port 8765 is unavailable. Keep using your existing Workbench or close the running service and retry."))
                            .foregroundStyle(.secondary)
                    }
                    HStack {
                        Button(localized("退出", "Quit")) { NSApp.terminate(nil) }
                            .keyboardShortcut(.cancelAction)
                        Spacer()
                        Button(localized("打开工作台", "Open Workbench")) {
                            state.startStandaloneWorkbench(allowCollection: allowCollection)
                        }
                        .buttonStyle(.borderedProminent)
                        .keyboardShortcut(.defaultAction)
                        .disabled(sampleVerified != true || connecting || StandaloneSetup.mustMove)
                    }
                    .controlSize(.large)
                }
                .padding(.horizontal, 28)
                .padding(.vertical, 36)
                .frame(maxWidth: 660)
                .frame(maxWidth: .infinity, minHeight: viewport.size.height)
            }
        }
        .frame(minWidth: 520, minHeight: 440)
        .background(Color(nsColor: .windowBackgroundColor))
        .overlay(alignment: .top) {
            StandaloneTitlebarDragStrip()
                .frame(height: 24)
                .padding(.leading, 92)
                .ignoresSafeArea(edges: .top)
        }
        .task(id: attempt) {
            guard sampleVerified == nil else { return }
            let verified = await state.verifyStandaloneSample()
            guard !Task.isCancelled else { return }
            sampleVerified = verified
        }
    }

    @ViewBuilder private var sample: some View {
        if let verified = sampleVerified {
            if verified {
                Label(localized("已找到样例笔记", "Sample note found"), systemImage: "checkmark.circle.fill")
                    .foregroundStyle(.green)
                    .font(.headline)
                Text(localized("搜索「Defuddle」找到了这条笔记。它能提取网页正文，再用 SQLite 在本机检索。样例已清除。",
                               "Searching for “Defuddle” found a note about extracting web pages and searching them locally with SQLite. The sample has been cleared."))
                    .fixedSize(horizontal: false, vertical: true)
            } else {
                HStack {
                    Label(localized("未能检索样例，请重试。", "Sample search failed. Please try again."),
                          systemImage: "exclamationmark.triangle")
                    Spacer()
                    Button(localized("重试", "Retry")) {
                        sampleVerified = nil
                        attempt += 1
                    }
                }
            }
        } else {
            HStack {
                ProgressView().controlSize(.small)
                Text(localized("正在本机检索样例…", "Searching the sample on this Mac…"))
            }
        }
    }

    private var codex: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text(localized("接入 Codex（可选）", "Codex · Optional")).font(.headline)
                Spacer()
                if connecting {
                    ProgressView().controlSize(.small)
                        .accessibilityLabel(localized("正在接入 Codex", "Connecting Codex"))
                } else {
                    switch connection {
                    case .connected:
                        Image(systemName: "checkmark.circle.fill").foregroundStyle(.green)
                    case .moveApp, .protectedSettings, .existing:
                        EmptyView()
                    case .failed, nil:
                        Button(localized("接入 Codex", "Connect Codex")) {
                            connecting = true
                            Task { @MainActor in
                                connection = await state.connectStandaloneCodex()
                                connecting = false
                            }
                        }
                        .disabled(sampleVerified != true)
                    }
                }
            }
            Group {
                switch connection {
                case .connected:
                    Text(localized("已安装 Skill。请重启 Codex 以加载它。", "Skill installed. Restart Codex to load it."))
                case .existing:
                    Text(localized("已保留现有配置。如果移动了应用，请在工作台的「接入 Agent」中重新连接。",
                                   "Existing settings preserved. If you moved the app, reconnect in Workbench under Connect Agents."))
                case .protectedSettings:
                    Text(localized("已保留原设置。请在工作台检查暂停状态、配置文件或自定义 Skill。",
                                   "Nothing changed. Check for a paused connection, a custom skill or a configuration issue in Workbench."))
                case .failed:
                    Text(localized("接入失败。请检查 ~/.codex/skills 的写入权限后重试，或跳过此步。",
                                   "Check write access to ~/.codex/skills and retry, or skip this step."))
                case .moveApp:
                    Text(localized("请退出，将 Raw Memory 拖入「应用程序」，再从那里打开并接入。",
                                   "Quit, drag Raw Memory into Applications, then reopen it there to connect."))
                case nil:
                    Text(localized("先把应用拖入「应用程序」并保留在原位。接入只会将 Skill 写入 ~/.codex/skills/raw-memory，不导入对话。",
                                   "Move Raw Memory to Applications first and keep it there. Connecting adds a skill to ~/.codex/skills/raw-memory without importing chats."))
                }
                Text(localized("云端助手可能将检索结果发给模型提供商。",
                               "Hosted assistants may send search results to their model providers."))
            }
            .fixedSize(horizontal: false, vertical: true)
            .foregroundStyle(.secondary)
        }
    }

    private var collection: some View {
        VStack(alignment: .leading, spacing: 8) {
            Toggle(localized("仅本次运行时启用后台采集", "Collect in the background for this session"),
                   isOn: $allowCollection)
                .toggleStyle(.switch)
                .font(.headline)
            Text(localized("开启后可采集窗口焦点、AI 对话、浏览记录、剪贴板历史、录音及已授权的日历和提醒事项。工作台会检测本机数据源。关闭此选项时，已有服务照常运行。",
                           "Includes active windows, AI chats, browsing and clipboard history, recordings and permitted calendars and reminders. Workbench detects local sources. Leaving this off keeps existing services unchanged."))
                .fixedSize(horizontal: false, vertical: true)
                .foregroundStyle(.secondary)
        }
    }
}
