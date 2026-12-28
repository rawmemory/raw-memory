import AppKit
import SwiftUI
import WebKit

/// Transparent native AppKit drag strip occupying the unified-titlebar top band (right of macOS traffic lights).
/// Guarantees native window dragging, Sequoia/Tahoe window tiling, double-click zoom, and unified traffic-light inset
/// so traffic lights sit cleanly inside the detached rounded sidebar without intersecting its border.
private final class TitlebarDragNSView: NSView {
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

private struct NativeTitlebarDragStrip: NSViewRepresentable {
    func makeNSView(context: Context) -> TitlebarDragNSView {
        let view = TitlebarDragNSView(frame: .zero)
        view.wantsLayer = true
        view.layer?.backgroundColor = NSColor.clear.cgColor
        return view
    }

    func updateNSView(_ nsView: TitlebarDragNSView, context: Context) {
        nsView.configureWindowChrome()
    }
}

struct WorkbenchWebViewRepresentable: NSViewRepresentable {
    let url: URL
    let reloadToken: Int
    let routeToken: Int
    let pendingRoute: String?
    let state: AppState
    let onOpenPermissions: () -> Void

    func makeCoordinator() -> Coordinator {
        Coordinator(state: state, onOpenPermissions: onOpenPermissions)
    }

    static var isDeveloperExtrasEnabled: Bool {
        #if DEBUG
        return true
        #else
        return false
        #endif
    }

    func makeNSView(context: Context) -> WKWebView {
        let cfg = WKWebViewConfiguration()
        #if DEBUG
        cfg.preferences.setValue(true, forKey: "developerExtrasEnabled")
        #else
        cfg.preferences.setValue(false, forKey: "developerExtrasEnabled")
        #endif
        cfg.userContentController.add(context.coordinator, name: "windowDrag")
        cfg.userContentController.add(context.coordinator, name: "nativeAction")
        let webView = WKWebView(frame: .zero, configuration: cfg)
        webView.uiDelegate = context.coordinator
        webView.navigationDelegate = context.coordinator
        context.coordinator.webView = webView
        context.coordinator.lastReloadToken = reloadToken
        context.coordinator.lastRouteToken = routeToken
        if let route = pendingRoute, !route.isEmpty {
            context.coordinator.queuedRoute = route
        }
        if state.engine.canContactWorkbench {
            webView.load(Self.freshRequest(for: url))
        }
        return webView
    }

    private static func freshRequest(for url: URL) -> URLRequest {
        URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData)
    }

    func updateNSView(_ webView: WKWebView, context: Context) {
        guard state.engine.canContactWorkbench else {
            webView.stopLoading()
            return
        }
        context.coordinator.onOpenPermissions = onOpenPermissions
        if context.coordinator.lastReloadToken != reloadToken {
            context.coordinator.lastReloadToken = reloadToken
            if webView.url != nil {
                webView.reloadFromOrigin()
            } else {
                webView.load(Self.freshRequest(for: url))
            }
        }
        if context.coordinator.lastRouteToken != routeToken, let route = pendingRoute, !route.isEmpty {
            context.coordinator.lastRouteToken = routeToken
            context.coordinator.navigateToTab(route)
        }
    }

    static func dismantleNSView(_ webView: WKWebView, coordinator: Coordinator) {
        webView.stopLoading()
        webView.navigationDelegate = nil
        webView.uiDelegate = nil
        webView.configuration.userContentController.removeScriptMessageHandler(forName: "windowDrag")
        webView.configuration.userContentController.removeScriptMessageHandler(forName: "nativeAction")
    }

    final class Coordinator: NSObject, WKUIDelegate, WKNavigationDelegate, WKScriptMessageHandler, WKDownloadDelegate {
        weak var webView: WKWebView?
        let state: AppState
        var onOpenPermissions: () -> Void
        var lastReloadToken: Int = 0
        var lastRouteToken: Int = 0
        var queuedRoute: String? = nil
        private var downloadDestinations: [ObjectIdentifier: URL] = [:]

        init(state: AppState, onOpenPermissions: @escaping () -> Void) {
            self.state = state
            self.onOpenPermissions = onOpenPermissions
        }

        /// Strictly validate that a URL belongs to the configured local Workbench origin.
        private func isTrustedWorkbenchURL(_ candidate: URL?) -> Bool {
            guard state.engine.canContactWorkbench, let u = candidate,
                  let scheme = u.scheme?.lowercased(), scheme == "http",
                  let host = u.host?.lowercased(), (host == "127.0.0.1" || host == "localhost")
            else { return false }
            if EngineManager.isStandalone && host != "127.0.0.1" { return false }
            let actualPort = u.port ?? 80
            return actualPort == state.engine.port
        }

        /// Strictly validate a same-origin `blob:` URL minted by the live trusted Workbench page
        /// (`blob:http://127.0.0.1:<port>/<uuid>` or `blob:http://localhost:<port>/<uuid>`).
        /// Rejects opaque (`blob:null/...`), external, wrong-port, host-mismatched, userinfo,
        /// query, fragment, or non-UUID `blob:` URLs.
        private func isTrustedWorkbenchBlobURL(_ url: URL) -> Bool {
            guard url.scheme?.lowercased() == "blob" else { return false }
            let raw = url.absoluteString
            guard raw.count > 5, raw.lowercased().hasPrefix("blob:") else { return false }
            let innerRaw = String(raw.dropFirst(5))
            guard let comps = URLComponents(string: innerRaw),
                  comps.user == nil,
                  comps.password == nil,
                  comps.query == nil,
                  comps.fragment == nil,
                  let innerURL = comps.url,
                  isTrustedWorkbenchURL(innerURL)
            else { return false }

            guard let mainURL = webView?.url,
                  isTrustedWorkbenchURL(mainURL),
                  innerURL.host?.lowercased() == mainURL.host?.lowercased(),
                  (innerURL.port ?? 80) == (mainURL.port ?? 80)
            else { return false }

            let path = comps.path
            guard path.hasPrefix("/") else { return false }
            let uuidSegment = String(path.dropFirst())
            guard uuidSegment.count == 36,
                  !uuidSegment.contains("/"),
                  UUID(uuidString: uuidSegment) != nil
            else { return false }
            return true
        }

        private func isSafeExternalURL(_ candidate: URL?) -> Bool {
            guard let u = candidate,
                  let scheme = u.scheme?.lowercased(),
                  (scheme == "http" || scheme == "https"),
                  let host = u.host, !host.isEmpty
            else { return false }
            return true
        }

        private func isAttachmentResponse(_ response: URLResponse) -> Bool {
            guard let http = response as? HTTPURLResponse else { return false }
            let disp = (http.value(forHTTPHeaderField: "Content-Disposition") ?? "")
                .trimmingCharacters(in: .whitespacesAndNewlines)
                .lowercased()
            return disp.hasPrefix("attachment")
        }

        private func sanitizeDownloadFilename(_ suggested: String) -> String {
            let base = URL(fileURLWithPath: suggested).lastPathComponent
                .trimmingCharacters(in: .whitespacesAndNewlines)
            let cleaned = base.replacingOccurrences(of: "/", with: "_")
                .replacingOccurrences(of: ":", with: "_")
            if cleaned.isEmpty || cleaned == "." || cleaned == ".." {
                return "raw-memory-attachment"
            }
            return cleaned
        }

        static let navigateToTabJS =
            "if (typeof window.switchTab === 'function') { window.switchTab.apply(null, args); }"
        static let deliverNativeResultJS =
            "if (typeof window.__onNativeActionResult === 'function') { window.__onNativeActionResult(payload); }"

        static func routeArguments(for route: String) -> [String] {
            let parts = route.split(separator: "/", maxSplits: 1).map(String.init)
            return parts.count == 2 ? [parts[0], parts[1]] : [route]
        }

        static func sanitizeBridgePayload(_ payload: [String: Any]) -> [String: Any]? {
            guard JSONSerialization.isValidJSONObject(payload),
                  let data = try? JSONSerialization.data(withJSONObject: payload),
                  let normalized = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
            else { return nil }
            return normalized
        }

        @MainActor
        func navigateToTab(_ route: String) {
            guard let webView else {
                queuedRoute = route
                return
            }
            if webView.isLoading || !isTrustedWorkbenchURL(webView.url) {
                queuedRoute = route
                return
            }
            queuedRoute = nil
            let args = Self.routeArguments(for: route)
            webView.callAsyncJavaScript(
                Self.navigateToTabJS,
                arguments: ["args": args],
                in: nil,
                in: .page,
                completionHandler: nil
            )
        }

        @MainActor
        func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
            if let route = queuedRoute, !route.isEmpty, isTrustedWorkbenchURL(webView.url) {
                queuedRoute = nil
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.12) { [weak self] in
                    self?.navigateToTab(route)
                }
            }
        }

        @MainActor
        func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
            guard state.engine.canContactWorkbench else { return }
            let detail = "WKWebView WebContent process terminated unexpectedly"
            CrashAndFeedbackManager.shared.recordEvent(
                event: "webview_process_terminated",
                severity: "error",
                detail: detail,
                route: "native/webview",
                errorType: "WKWebViewProcessTerminated",
                critical: true
            )
            CrashAndFeedbackManager.shared.reportNativeErrorToLocalTelemetry(
                event: "webview_process_terminated",
                severity: "critical",
                errorType: "WKWebViewProcessTerminated",
                message: detail,
                route: "native/webview",
                alreadyRecorded: true
            )
            if isTrustedWorkbenchURL(webView.url) {
                webView.reloadFromOrigin()
            } else if let nativeURL = URL(string: "http://127.0.0.1:\(state.engine.port)/?native=1") {
                webView.load(WorkbenchWebViewRepresentable.freshRequest(for: nativeURL))
            }
        }

        func webView(
            _ webView: WKWebView,
            decidePolicyFor navigationAction: WKNavigationAction,
            decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
        ) {
            guard state.engine.canContactWorkbench else {
                decisionHandler(.cancel)
                return
            }
            let targetURL = navigationAction.request.url
            if navigationAction.targetFrame?.isMainFrame == true || navigationAction.targetFrame == nil {
                if isTrustedWorkbenchURL(targetURL) {
                    if navigationAction.shouldPerformDownload {
                        decisionHandler(.download)
                    } else {
                        decisionHandler(.allow)
                    }
                    return
                }
                if isSafeExternalURL(targetURL), let u = targetURL {
                    NSWorkspace.shared.open(u)
                }
                decisionHandler(.cancel)
                return
            }
            if isTrustedWorkbenchURL(targetURL) {
                if navigationAction.shouldPerformDownload {
                    decisionHandler(.download)
                } else {
                    decisionHandler(.allow)
                }
            } else if let targetFrame = navigationAction.targetFrame,
                      !targetFrame.isMainFrame,
                      let blobURL = targetURL,
                      !navigationAction.shouldPerformDownload,
                      navigationAction.sourceFrame.isMainFrame,
                      isTrustedWorkbenchURL(navigationAction.sourceFrame.request.url),
                      isTrustedWorkbenchURL(webView.url),
                      isTrustedWorkbenchBlobURL(blobURL)
            {
                decisionHandler(.allow)
            } else {
                decisionHandler(.cancel)
            }
        }

        func webView(
            _ webView: WKWebView,
            decidePolicyFor navigationResponse: WKNavigationResponse,
            decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void
        ) {
            let responseURL = navigationResponse.response.url
            if isTrustedWorkbenchURL(responseURL) {
                if !navigationResponse.canShowMIMEType || isAttachmentResponse(navigationResponse.response) {
                    decisionHandler(.download)
                } else {
                    decisionHandler(.allow)
                }
                return
            }
            if !navigationResponse.isForMainFrame,
               let blobURL = responseURL,
               isTrustedWorkbenchURL(webView.url),
               isTrustedWorkbenchBlobURL(blobURL)
            {
                let mimeType = (navigationResponse.response.mimeType ?? "")
                    .split(separator: ";", maxSplits: 1)
                    .first?
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                    .lowercased() ?? ""
                if mimeType == "application/pdf", navigationResponse.canShowMIMEType {
                    decisionHandler(.allow)
                } else {
                    decisionHandler(.cancel)
                }
                return
            }
            decisionHandler(.cancel)
        }

        func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
            download.delegate = self
        }

        func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
            download.delegate = self
        }

        func download(
            _ download: WKDownload,
            decideDestinationUsing response: URLResponse,
            suggestedFilename: String,
            completionHandler: @escaping (URL?) -> Void
        ) {
            guard isTrustedWorkbenchURL(response.url) else {
                completionHandler(nil)
                return
            }
            let safeName = sanitizeDownloadFilename(suggestedFilename)
            DispatchQueue.main.async { [weak self] in
                let panel = NSSavePanel()
                panel.title = "保存文件"
                panel.nameFieldStringValue = safeName
                panel.canCreateDirectories = true
                panel.isExtensionHidden = false
                panel.directoryURL = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask).first
                let finish: (NSApplication.ModalResponse) -> Void = { resp in
                    guard resp == .OK, let dest = panel.url else {
                        completionHandler(nil)
                        return
                    }
                    // WKDownload requires destination not to pre-exist if user chose Replace in NSSavePanel
                    if FileManager.default.fileExists(atPath: dest.path) {
                        try? FileManager.default.removeItem(at: dest)
                    }
                    self?.downloadDestinations[ObjectIdentifier(download)] = dest
                    completionHandler(dest)
                }
                if let win = self?.webView?.window {
                    panel.beginSheetModal(for: win, completionHandler: finish)
                } else {
                    panel.begin(completionHandler: finish)
                }
            }
        }

        func downloadDidFinish(_ download: WKDownload) {
            let key = ObjectIdentifier(download)
            if let dest = downloadDestinations.removeValue(forKey: key),
               FileManager.default.fileExists(atPath: dest.path) {
                NSWorkspace.shared.activateFileViewerSelecting([dest])
            }
        }

        func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
            downloadDestinations.removeValue(forKey: ObjectIdentifier(download))
        }

        @MainActor
        func userContentController(
            _ userContentController: WKUserContentController,
            didReceive message: WKScriptMessage
        ) {
            // Only accept bridge messages from the trusted Workbench main frame
            guard message.frameInfo.isMainFrame,
                  isTrustedWorkbenchURL(message.frameInfo.request.url),
                  isTrustedWorkbenchURL(webView?.url)
            else { return }

            if message.name == "windowDrag" {
                guard let win = webView?.window else { return }
                let action = (message.body as? String) ?? "drag"
                if action == "zoom" {
                    win.performZoom(nil)
                    return
                }
                if let event = NSApp.currentEvent {
                    win.performDrag(with: event)
                }
                return
            }

            if message.name == "nativeAction" {
                guard let body = message.body as? [String: Any],
                      let action = body["action"] as? String
                else { return }
                let requestId = (body["requestId"] as? String) ?? ""
                handleNativeAction(action: action, requestId: requestId, body: body)
            }
        }

        @MainActor
        private func handleNativeAction(action: String, requestId: String, body: [String: Any]) {
            switch action {
            case "getStatus":
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    var payload = await self.state.nativeStatusPayloadFresh()
                    payload["requestId"] = requestId
                    self.deliverNativeResult(payload)
                }

            case "syncCalendar":
                let daysBack = (body["daysBack"] as? Int)
                    ?? Int((body["daysBack"] as? Double) ?? 30)
                let daysAhead = (body["daysAhead"] as? Int)
                    ?? Int((body["daysAhead"] as? Double) ?? 14)
                let includeReminders = (body["includeReminders"] as? Bool) ?? true
                let promptIfNeeded = (body["promptIfNeeded"] as? Bool) ?? true
                let includeSubscriptions = (body["includeSubscriptions"] as? Bool) ?? false
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    let res = await self.state.syncNativeCalendar(
                        daysBack: daysBack,
                        daysAhead: daysAhead,
                        includeReminders: includeReminders,
                        promptIfNeeded: promptIfNeeded,
                        includeSubscriptions: includeSubscriptions
                    )
                    var payload = res.toDictionary()
                    payload["requestId"] = requestId
                    let freshPerms = await self.state.refreshPermissionsAsync()
                    payload["permissions"] = self.state.permissionsPayload(freshPerms)
                    self.deliverNativeResult(payload)
                }

            case "requestPermission":
                let key = ((body["key"] as? String) ?? (body["pane"] as? String) ?? "")
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                guard PermissionsManager.isKnownPermissionKey(key) else {
                    deliverNativeResult(["requestId": requestId, "ok": false, "error": "unknown_permission_key", "key": key])
                    return
                }
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    let freshPerms = await self.state.requestPermission(key)
                    self.deliverNativeResult([
                        "requestId": requestId,
                        "ok": true,
                        "key": key,
                        "permissions": self.state.permissionsPayload(freshPerms),
                    ])
                }

            case "openSystemSettings":
                let pane = ((body["pane"] as? String) ?? "")
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                switch pane {
                case "calendars", "calendar":
                    PermissionsManager.openCalendarsSettings()
                case "reminders":
                    PermissionsManager.openRemindersSettings()
                case "accessibility":
                    PermissionsManager.openAccessibilitySettings()
                case "fullDiskAccess":
                    PermissionsManager.openFullDiskAccessSettings()
                case "screenRecording":
                    PermissionsManager.openScreenRecordingSettings()
                default:
                    deliverNativeResult(["requestId": requestId, "ok": false, "error": "unknown_pane", "pane": pane])
                    return
                }
                deliverNativeResult(["requestId": requestId, "ok": true, "pane": pane])

            case "relaunchApp":
                let scheduled = state.relaunchSelfForPermissions()
                deliverNativeResult(["requestId": requestId, "ok": scheduled])

            case "openPermissionsWindow":
                onOpenPermissions()
                deliverNativeResult(["requestId": requestId, "ok": true])

            case "checkStandaloneUpdate":
                let supported = state.standaloneUpdates.supported
                if supported { state.standaloneUpdates.check(manually: true) }
                deliverNativeResult(["requestId": requestId, "ok": supported])

            case "runAppUpdate": // Legacy clients can only open the review page.
                let ok = state.openUpdateGuide()
                deliverNativeResult(["requestId": requestId, "ok": ok])

            case "setLaunchAtLogin":
                if EngineManager.isStandalone {
                    state.toggleLaunchAtLogin(false)
                    deliverNativeResult([
                        "requestId": requestId,
                        "ok": false,
                        "error": "unsupported_in_standalone",
                        "launchAtLogin": false,
                        "launchAtLoginStatus": state.launchAtLoginStatusString(),
                        "statusNote": state.statusNote,
                    ])
                    return
                }
                let enabled = (body["enabled"] as? Bool) ?? true
                state.toggleLaunchAtLogin(enabled)
                deliverNativeResult([
                    "requestId": requestId,
                    "ok": true,
                    "launchAtLogin": state.launchAtLogin,
                    "launchAtLoginStatus": state.launchAtLoginStatusString(),
                    "statusNote": state.statusNote,
                ])

            case "vaultNativeStatus":
                deliverNativeResult([
                    "requestId": requestId,
                    "ok": true,
                    "hasKeychainPassphrase": state.vaultApprovals.hasKeychainPassphrase,
                    "needsKeychainConfirmation": state.vaultApprovals.hasKeychainPassphrase && !state.vaultApprovals.canUseTouchID,
                    "blindDelegateKeychain": state.vaultApprovals.blindDelegateEnabledInKeychain,
                    "blindDelegateArmed": state.vaultApprovals.blindDelegateArmed,
                    "watcherActive": state.isVaultApprovalWatcherActive,
                    "watcherWatching": state.vaultApprovals.isWatching,
                    "watcherStatus": state.vaultApprovals.watcherStatus,
                ])

            case "vaultTouchIDUnlock":
                let allowPrevious = (body["allowPreviousKeychain"] as? Bool) == true
                let rememberShortcut = (body["rememberShortcut"] as? Bool) == true
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    let res = await self.state.vaultApprovals.unlockWithTouchID(
                        allowPrevious: allowPrevious, rememberShortcut: rememberShortcut
                    )
                    self.state.periodicRefresh()
                    self.deliverNativeResult([
                        "requestId": requestId,
                        "ok": res.ok,
                        "ownerToken": res.ownerToken,
                        "error": res.error,
                    ])
                }

            case "vaultSaveKeychain":
                let pw = (body["passphrase"] as? String) ?? ""
                let confirmed = (body["saveForTouchID"] as? Bool) == true
                let saved = confirmed && !pw.isEmpty && !state.vaultApprovals.hasKeychainPassphrase
                    && state.vaultApprovals.saveMasterPassphraseToKeychain(pw)
                deliverNativeResult([
                    "requestId": requestId,
                    "ok": saved,
                    "hasKeychainPassphrase": state.vaultApprovals.hasKeychainPassphrase,
                    "blindDelegateKeychain": state.vaultApprovals.blindDelegateEnabledInKeychain,
                    "blindDelegateArmed": state.vaultApprovals.blindDelegateArmed,
                ])

            case "vaultClearKeychain":
                state.vaultApprovals.clearStoredKeychainPassphrase()
                deliverNativeResult([
                    "requestId": requestId,
                    "ok": true,
                    "hasKeychainPassphrase": state.vaultApprovals.hasKeychainPassphrase,
                ])

            case "vaultCopyConcealed":
                let val = (body["value"] as? String) ?? ""
                let ttl = (body["ttlSeconds"] as? Double)
                    ?? Double((body["ttlSeconds"] as? Int) ?? 30)
                guard !val.isEmpty else {
                    deliverNativeResult(["requestId": requestId, "ok": false, "error": "empty_value"])
                    return
                }
                VaultConcealedClipboard.copyConcealed(val, clearAfterSeconds: max(1.0, min(ttl, 300.0)))
                deliverNativeResult(["requestId": requestId, "ok": true])

            case "vaultSetBlindDelegate":
                let enabled = (body["enabled"] as? Bool) ?? false
                let pw = body["passphrase"] as? String
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    if enabled {
                        let res = await self.state.vaultApprovals.enableBlindDelegate(passphrase: pw)
                        self.state.periodicRefresh()
                        self.deliverNativeResult([
                            "requestId": requestId,
                            "ok": res.ok,
                            "error": res.error,
                            "blindDelegateArmed": self.state.vaultApprovals.blindDelegateArmed,
                            "blindDelegateKeychain": self.state.vaultApprovals.blindDelegateEnabledInKeychain,
                            "hasKeychainPassphrase": self.state.vaultApprovals.hasKeychainPassphrase,
                        ])
                    } else {
                        let ok = await self.state.vaultApprovals.disableBlindDelegate()
                        self.state.periodicRefresh()
                        self.deliverNativeResult([
                            "requestId": requestId,
                            "ok": ok,
                            "blindDelegateArmed": self.state.vaultApprovals.blindDelegateArmed,
                            "blindDelegateKeychain": self.state.vaultApprovals.blindDelegateEnabledInKeychain,
                        ])
                    }
                }

            case "openExternalUrl":
                let raw = ((body["url"] as? String) ?? "")
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                if let target = URL(string: raw), isSafeExternalURL(target) {
                    let opened = NSWorkspace.shared.open(target)
                    deliverNativeResult(["requestId": requestId, "ok": opened, "url": target.absoluteString])
                } else {
                    deliverNativeResult(["requestId": requestId, "ok": false, "error": "invalid_url"])
                }

            default:
                deliverNativeResult(["requestId": requestId, "ok": false, "status": "unknown_action"])
            }
        }

        @MainActor
        private func deliverNativeResult(_ payload: [String: Any]) {
            guard let webView,
                  isTrustedWorkbenchURL(webView.url),
                  let safePayload = Self.sanitizeBridgePayload(payload)
            else { return }
            webView.callAsyncJavaScript(
                Self.deliverNativeResultJS,
                arguments: ["payload": safePayload],
                in: nil,
                in: .page,
                completionHandler: nil
            )
        }

        func webView(
            _ webView: WKWebView,
            runOpenPanelWith parameters: WKOpenPanelParameters,
            initiatedByFrame frame: WKFrameInfo,
            completionHandler: @escaping ([URL]?) -> Void
        ) {
            guard frame.isMainFrame, isTrustedWorkbenchURL(frame.request.url) else {
                completionHandler(nil)
                return
            }
            let panel = NSOpenPanel()
            panel.canChooseFiles = true
            panel.canChooseDirectories = false
            panel.allowsMultipleSelection = parameters.allowsMultipleSelection
            panel.begin { response in
                completionHandler(response == .OK ? panel.urls : nil)
            }
        }

        func webView(
            _ webView: WKWebView,
            runJavaScriptAlertPanelWithMessage message: String,
            initiatedByFrame frame: WKFrameInfo,
            completionHandler: @escaping () -> Void
        ) {
            let alert = NSAlert()
            alert.messageText = "Raw Memory"
            alert.informativeText = message
            alert.addButton(withTitle: "好")
            alert.runModal()
            completionHandler()
        }

        func webView(
            _ webView: WKWebView,
            runJavaScriptConfirmPanelWithMessage message: String,
            initiatedByFrame frame: WKFrameInfo,
            completionHandler: @escaping (Bool) -> Void
        ) {
            let alert = NSAlert()
            alert.messageText = "Raw Memory"
            alert.informativeText = message
            alert.addButton(withTitle: "确认")
            alert.addButton(withTitle: "取消")
            completionHandler(alert.runModal() == .alertFirstButtonReturn)
        }

        func webView(
            _ webView: WKWebView,
            runJavaScriptTextInputPanelWithPrompt prompt: String,
            defaultText: String?,
            initiatedByFrame frame: WKFrameInfo,
            completionHandler: @escaping (String?) -> Void
        ) {
            let alert = NSAlert()
            alert.messageText = "Raw Memory"
            alert.informativeText = prompt
            let input = NSTextField(frame: NSRect(x: 0, y: 0, width: 280, height: 24))
            input.stringValue = defaultText ?? ""
            alert.accessoryView = input
            alert.addButton(withTitle: "确认")
            alert.addButton(withTitle: "取消")
            alert.window.initialFirstResponder = input
            let response = alert.runModal()
            completionHandler(response == .alertFirstButtonReturn ? input.stringValue : nil)
        }

        func webView(
            _ webView: WKWebView,
            createWebViewWith configuration: WKWebViewConfiguration,
            for navigationAction: WKNavigationAction,
            windowFeatures: WKWindowFeatures
        ) -> WKWebView? {
            if state.engine.canContactWorkbench, isSafeExternalURL(navigationAction.request.url),
               let target = navigationAction.request.url {
                NSWorkspace.shared.open(target)
            }
            return nil
        }
    }
}

struct WorkbenchWindowView: View {
    @ObservedObject var state: AppState
    @Environment(\.openWindow) private var openWindow
    @State private var reloadToken: Int = 0
    @State private var routeToken: Int = 0
    @State private var pendingRoute: String? = nil
    @State private var hasMountedWebView: Bool = false
    @State private var retryingLocalEngine = false

    private var nativeURL: URL {
        URL(string: "http://127.0.0.1:\(state.engine.port)/?native=1") ?? state.engine.baseURL
    }

    private var canDisplayWorkbench: Bool {
        if EngineManager.isStandalone { return state.engineOnline && state.engine.canContactWorkbench }
        return state.engineOnline || hasMountedWebView
    }

    var body: some View {
        ZStack(alignment: .top) {
            if canDisplayWorkbench {
                WorkbenchWebViewRepresentable(
                    url: nativeURL,
                    reloadToken: reloadToken,
                    routeToken: routeToken,
                    pendingRoute: pendingRoute,
                    state: state,
                    onOpenPermissions: {
                        openWindow(id: "permissions")
                        NSApp.activate(ignoringOtherApps: true)
                    }
                )
                .ignoresSafeArea()
                .onAppear { hasMountedWebView = true }
            }

            if EngineManager.isStandalone && !canDisplayWorkbench {
                StandaloneLaunchView(
                    port: state.engine.port, busy: state.standalonePortBusy,
                    missingRuntime: state.engine.runtimeBin("python3.12") == nil,
                    restarting: state.isRestartingEngine,
                    onRetry: state.restartEngineNow
                )
            } else if !state.engineOnline && !hasMountedWebView {
                StandaloneLaunchView(
                    port: state.engine.port, busy: false, missingRuntime: false,
                    restarting: retryingLocalEngine || state.isRestartingEngine,
                    onRetry: {
                        guard !retryingLocalEngine else { return }
                        retryingLocalEngine = true
                        Task { @MainActor in
                            defer { retryingLocalEngine = false }
                            let ok = await state.engine.ensureRunning(preferAppOwned: true)
                            state.engineOnline = ok
                            state.engineHostMode = state.engine.hostMode
                            if ok { reloadToken += 1 }
                        }
                    },
                    externalStatus: state.statusNote,
                    onDiagnostics: {
                        openWindow(id: "offline-feedback")
                        NSApp.activate(ignoringOtherApps: true)
                    }
                )
            } else if !state.engineOnline && hasMountedWebView {
                HStack(spacing: 8) {
                    ProgressView().controlSize(.small)
                    Text("本地引擎重连中…")
                        .font(.system(size: 12, weight: .medium))
                    Button("立即重连") {
                        Task {
                            let ok = await state.engine.ensureRunning(preferAppOwned: true)
                            state.engineOnline = ok
                            state.engineHostMode = state.engine.hostMode
                        }
                    }
                    .buttonStyle(.bordered)
                    .controlSize(.small)
                }
                .padding(.horizontal, 12)
                .padding(.vertical, 6)
                .background(.ultraThinMaterial, in: Capsule())
                .padding(.top, 30)
            }

            // Always-draggable native AppKit top titlebar strip (leaves left 92pt clear for unified traffic lights x=19..79pt)
            HStack(spacing: 0) {
                Color.clear
                    .frame(width: 92, height: 24)
                    .allowsHitTesting(false)
                NativeTitlebarDragStrip()
                    .frame(maxWidth: .infinity, maxHeight: 24)
            }
            .frame(height: 24)
            .ignoresSafeArea(edges: .top)
        }
        .overlay(alignment: .bottomTrailing) {
            if canDisplayWorkbench {
                StandaloneUpdateCard(updates: state.standaloneUpdates).padding(20)
            }
        }
        .frame(minWidth: 960, minHeight: 640)
        .onReceive(NotificationCenter.default.publisher(for: .rawMemoryReloadWorkbench)) { _ in
            reloadToken += 1
        }
        .onReceive(NotificationCenter.default.publisher(for: .rawMemoryNavigateRoute)) { note in
            if let tab = note.object as? String, !tab.isEmpty {
                pendingRoute = tab
                routeToken += 1
            }
        }
        .onAppear {
            NSApp.setActivationPolicy(.regular)
            NSApp.activate(ignoringOtherApps: true)
            state.periodicRefresh()
        }
        .onDisappear {
            // Return to clean menu-bar accessory mode when no regular windows remain open
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.15) {
                let hasVisible = NSApp.windows.contains { $0.isVisible && $0.level == .normal && !$0.title.isEmpty }
                if !hasVisible {
                    NSApp.setActivationPolicy(.accessory)
                }
            }
        }
    }
}
