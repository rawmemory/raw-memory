import AppKit
import Darwin
import SwiftUI

extension Notification.Name {
    static let rawMemoryReloadWorkbench = Notification.Name("app.rawmemory.reloadWorkbench")
    static let rawMemoryNavigateRoute = Notification.Name("app.rawmemory.navigateRoute")
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    let appState = AppState()
    private var signalSources: [DispatchSourceSignal] = []
    private var didBeginShutdown: Bool = false

    func applicationDidFinishLaunching(_ notification: Notification) {
        installTerminationSignalHandlers()
        CrashAndFeedbackManager.shared.install(dataDir: appState.engine.dataDir, port: appState.engine.port)
        let shouldAutoOpen = appState.shouldAutoOpenWorkbenchOnLaunch()
        NSApp.setActivationPolicy(shouldAutoOpen ? .regular : .accessory)
        installStandardEditMenuIfNeeded()
        if !appState.showWelcome { appState.bootstrap() }
        if shouldAutoOpen {
            appState.requestOpenWorkbench()
        }
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !flag {
            appState.requestOpenWorkbench()
        } else {
            NSApp.activate(ignoringOtherApps: true)
        }
        return true
    }

    func applicationWillTerminate(_ notification: Notification) {
        performShutdownOnce()
    }

    /// Ignore default POSIX `SIGTERM`/`SIGINT` delivery and handle them via retained GCD
    /// signal sources on `.main` so `killall RawMemoryApp` runs `appState.shutdown()` cleanly
    /// instead of dying immediately and reparenting `workbench` / `raw-collectors` to PID 1.
    private func installTerminationSignalHandlers() {
        guard signalSources.isEmpty else { return }
        signal(SIGTERM, SIG_IGN)
        signal(SIGINT, SIG_IGN)
        for sig in [SIGTERM, SIGINT] {
            let source = DispatchSource.makeSignalSource(signal: sig, queue: .main)
            source.setEventHandler { [weak self] in
                MainActor.assumeIsolated {
                    guard let self else {
                        Darwin.exit(0)
                    }
                    self.handleTerminationSignal()
                }
            }
            source.resume()
            signalSources.append(source)
        }
    }

    private func performShutdownOnce() {
        guard !didBeginShutdown else { return }
        didBeginShutdown = true
        for source in signalSources {
            source.cancel()
        }
        signalSources.removeAll()
        appState.shutdown()
    }

    private func handleTerminationSignal() {
        performShutdownOnce()
        NSApp.terminate(nil)
        // `NSApp.terminate(nil)` does not return on normal termination; if a modal session
        // or accessory run-loop state defers it, exit cleanly now that owned children are stopped.
        DispatchQueue.global(qos: .userInitiated).asyncAfter(deadline: .now() + 0.3) {
            Darwin.exit(0)
        }
    }

    /// LSUIElement accessory apps can miss the standard macOS Edit menu when opening a WKWebView window,
    /// breaking Cmd+C / Cmd+V / Cmd+X / Cmd+A / Cmd+Z inside inputs. Install standard responder items explicitly.
    private func installStandardEditMenuIfNeeded() {
        let mainMenu = NSApp.mainMenu ?? NSMenu()
        if mainMenu.item(withTitle: "Edit") == nil {
            let editMenuItem = NSMenuItem(title: "Edit", action: nil, keyEquivalent: "")
            let editMenu = NSMenu(title: "Edit")
            editMenu.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
            let redo = editMenu.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "Z")
            redo.keyEquivalentModifierMask = [.command, .shift]
            editMenu.addItem(.separator())
            editMenu.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
            editMenu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
            editMenu.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
            editMenu.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
            editMenuItem.submenu = editMenu
            mainMenu.addItem(editMenuItem)
        }
        if NSApp.mainMenu == nil {
            NSApp.mainMenu = mainMenu
        }
    }
}

@main
enum RawMemoryEntryPoint {
    @MainActor static func main() {
        // The verifier must never instantiate the normal app delegate, menu,
        // crash reporter or WebView, even on malformed installation checks.
        if StandaloneInstallationCheck.requested {
            StandaloneInstallationCheck.run()
        }
        RawMemoryDesktopApp.main()
    }
}

struct RawMemoryDesktopApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate

    var body: some Scene {
        MenuBarExtra {
            LaunchSurface(state: delegate.appState, menu: true)
        } label: {
            MenuBarIconView(state: delegate.appState)
        }
        .menuBarExtraStyle(.window)

        Window("Raw Memory", id: "workbench") {
            LaunchSurface(state: delegate.appState, menu: false)
        }
        .windowStyle(.hiddenTitleBar)
        .defaultSize(width: 1180, height: 760)
        .commands {
            CommandGroup(after: .appInfo) {
                Button("检查更新…") {
                    delegate.appState.checkForUpdatesNow()
                }
            }
            CommandGroup(after: .toolbar) {
                Button("刷新工作台") {
                    NotificationCenter.default.post(name: .rawMemoryReloadWorkbench, object: nil)
                }
                .keyboardShortcut("r", modifiers: .command)
            }
        }

        Window("系统权限", id: "permissions") {
            PermissionsWindowView(state: delegate.appState)
        }
        .windowResizability(.contentSize)

        Window("离线诊断与反馈", id: "offline-feedback") {
            OfflineFeedbackWindowView(state: delegate.appState)
        }
        .windowResizability(.contentSize)
    }
}

// Do not mount the normal menu or WebView until the user opens Workbench.
// Both views start polling services on appearance.
private struct LaunchSurface: View {
    @ObservedObject var state: AppState
    let menu: Bool

    var body: some View {
        if state.showWelcome {
            if menu {
                VStack(spacing: 12) {
                    Button("Raw Memory") { state.requestOpenWorkbench() }
                    Button(Locale.preferredLanguages.first?.hasPrefix("zh") == true ? "退出" : "Quit") {
                        NSApp.terminate(nil)
                    }
                }.padding()
            } else {
                StandaloneWelcomeView(state: state)
            }
        } else if menu {
            MenuBarView(state: state)
        } else {
            WorkbenchWindowView(state: state)
        }
    }
}

private struct MenuBarIconView: View {
    @ObservedObject var state: AppState
    @Environment(\.openWindow) private var openWindow
    @State private var handledOpenRequest: Int = 0

    private static let cachedTemplateImage: NSImage? = {
        guard let url = Bundle.main.url(forResource: "menubar", withExtension: "png"),
              let img = NSImage(contentsOf: url)
        else { return nil }
        img.size = NSSize(width: 18, height: 18)
        img.isTemplate = true
        return img
    }()

    private func consumeOpenWorkbenchRequestIfNeeded() {
        guard state.openWorkbenchRequestCount > handledOpenRequest else { return }
        handledOpenRequest = state.openWorkbenchRequestCount
        openWindow(id: "workbench")
        NSApp.setActivationPolicy(.regular)
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.15) {
            NSApp.activate(ignoringOtherApps: true)
        }
    }

    var body: some View {
        Group {
            if (state.captureCheck?.blocked ?? 0) > 0 {
                Image(systemName: "exclamationmark.circle")
                    .accessibilityLabel("Raw Memory 采集受阻")
            } else if let nsImg = Self.cachedTemplateImage {
                Image(nsImage: nsImg)
                    .renderingMode(.template)
                    .opacity(state.isPrivacyPaused ? 0.45 : 1.0)
            } else {
                Image(systemName: state.isPrivacyPaused ? "pause.circle" : "brain.head.profile")
            }
        }
        .onAppear {
            consumeOpenWorkbenchRequestIfNeeded()
        }
        .task {
            consumeOpenWorkbenchRequestIfNeeded()
        }
        .onChange(of: state.openWorkbenchRequestCount) { _, _ in
            consumeOpenWorkbenchRequestIfNeeded()
        }
    }
}
