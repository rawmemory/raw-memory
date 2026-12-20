import AppKit
import SwiftUI

extension Notification.Name {
    static let rawMemoryReloadWorkbench = Notification.Name("app.rawmemory.reloadWorkbench")
    static let rawMemoryNavigateRoute = Notification.Name("app.rawmemory.navigateRoute")
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    let appState = AppState()

    func applicationDidFinishLaunching(_ notification: Notification) {
        CrashAndFeedbackManager.shared.install(dataDir: appState.engine.dataDir, port: appState.engine.port)
        let shouldAutoOpen = appState.shouldAutoOpenWorkbenchOnLaunch()
        NSApp.setActivationPolicy(shouldAutoOpen ? .regular : .accessory)
        installStandardEditMenuIfNeeded()
        appState.bootstrap()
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
        appState.shutdown()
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
struct RawMemoryDesktopApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate

    var body: some Scene {
        MenuBarExtra {
            MenuBarView(state: delegate.appState)
        } label: {
            MenuBarIconView(state: delegate.appState)
        }
        .menuBarExtraStyle(.window)

        Window("Raw Memory", id: "workbench") {
            WorkbenchWindowView(state: delegate.appState)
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
            if let nsImg = Self.cachedTemplateImage {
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
