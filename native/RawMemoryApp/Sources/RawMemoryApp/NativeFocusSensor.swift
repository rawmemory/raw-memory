import AppKit
import ApplicationServices
import CoreGraphics
import Foundation

/// 0ms Event-Driven Focus for Agent sensor powered by `NSWorkspace.didActivateApplicationNotification`.
/// Includes HID idle-aware `active_dwell_ms` / `idle_ms` accounting, display/system sleep & screen-lock
/// gating, strictly passive macOS Accessibility `AXDocument` extraction (50ms off-main IPC timeout,
/// zero TCC prompts, strict fail-closed sensitive-path / password-manager / URL-token scrubbing),
/// macOS system overlay daemon filtering, privacy-pause segment truncation, and a sequence-tracked
/// disk-backed offline spool queue so transient backend disconnects never drop valid focus intervals.
final class NativeFocusSensor {
    struct DocumentMetadata: Equatable {
        let path: String
        let name: String
        let ext: String
        let project: String
    }

    /// One immutable observation. Never carry title or document data through a failed read.
    struct WindowMetadata: Equatable {
        enum Status: String {
            case pending, present, empty
            case permissionDenied = "permission_denied"
            case accessRevoked = "access_revoked"
            case windowUnavailable = "window_unavailable"
            case titleUnavailable = "title_unavailable"
        }

        let status: Status
        let title: String
        let document: DocumentMetadata?
        let containsSecureInput: Bool

        init(_ status: Status, title: String = "", document: DocumentMetadata? = nil, containsSecureInput: Bool = false) {
            self.status = status
            self.containsSecureInput = containsSecureInput
            self.title = status == .present ? title : ""
            self.document = status == .present || status == .empty ? document : nil
        }

        var accessibilityTrusted: Bool {
            status != .permissionDenied && status != .accessRevoked
        }

        /// A permission change between the last heartbeat and ANY flush (switch, lock,
        /// pause or quit) must not commit the old labels. A grant never rewrites history.
        func atFlush(trusted: Bool) -> WindowMetadata {
            accessibilityTrusted && !trusted ? WindowMetadata(.accessRevoked) : self
        }

        enum Update { case discard, rebind, retry, adopt, split }

        func update(
            with next: WindowMetadata, sameSession: Bool, trusted: Bool, canRetry: Bool
        ) -> Update {
            guard sameSession else { return .discard }
            guard trusted == accessibilityTrusted, next.accessibilityTrusted == trusted else {
                return .rebind
            }
            if self == next { return .discard }
            if canRetry && [.windowUnavailable, .titleUnavailable, .empty].contains(next.status) {
                return .retry
            }
            // Only the immediate activation read can fill an unlabelled interval.
            // Later recoveries start a fresh interval rather than backdating a title.
            return status == .pending ? .adopt : .split
        }
    }

    private let engine: EngineManager
    private let isPaused: () -> Bool
    private let onEventsIngested: (Int) -> Void
    enum SpoolStatus { case blocked, restored, damagedLegacy, invalidPayload }
    private let onSpoolStatus: (SpoolStatus) -> Void
    private let axQueue = DispatchQueue(label: "app.rawmemory.desktop.focus-ax", qos: .utility)

    private var observer: NSObjectProtocol?
    private var sessionResignObserver: NSObjectProtocol?
    private var sessionActiveObserver: NSObjectProtocol?
    private var screenLockedObserver: NSObjectProtocol?
    private var screenUnlockedObserver: NSObjectProtocol?
    private var heartbeatTimer: Timer?
    private var isRunning: Bool = false
    private var isSystemSleeping: Bool = false
    private var isScreenLocked: Bool = false
    private var activeAppName: String = ""
    private var activeBundleID: String = ""
    private var activePID: pid_t = 0
    private var activeMetadata = WindowMetadata(.pending)
    private var sessionStartMs: Int64 = 0
    private var lastTickMs: Int64 = 0
    private var lastIdleSec: TimeInterval = 0
    private var accumulatedIdleMs: Int64 = 0
    /// Tracks the currently-growing trailing idle stretch separately from completed prior
    /// pauses so backdating `endMs = now - idleMs` on AFK/lock/sleep/pause never subtracts
    /// the same trailing idle stretch twice.
    private var ongoingIdleMs: Int64 = 0
    private var sessionGeneration: UInt64 = 0
    static let legacySpoolFilename = "focus_pending_queue.json"
    private let spool: FocusSpool
    private let spoolQueue = DispatchQueue(label: "app.rawmemory.desktop.focus-spool", qos: .utility)
    private var pendingQueue: [FocusSpool.Record] = []
    private var spoolBlocked = false
    private var isDrainingQueue: Bool = false

    private static let heartbeatIntervalSec: TimeInterval = 15.0
    private static let heartbeatToleranceSec: TimeInterval = 3.0
    private static let idlePauseThresholdSec: TimeInterval = 30.0
    private static let idleThresholdSec: TimeInterval = 180.0
    private static let minDwellMs: Int64 = 10_000
    private static let maxSliceDurationMs: Int64 = 300_000
    private static let maxUnbrokenSliceMs: Int64 = 900_000
    private static let axMessagingTimeoutSec: Float = 0.05

    private static let blockedAppTokens = [
        "1password", "bitwarden", "keychain", "keepass", "passwords",
        "lastpass", "dashlane", "keepersecurity", "enpass", "protonpass",
        "com.apple.wallet",
        "loginwindow", "screensaver", "securityagent", "authagent",
        "usernotificationcenter", "notificationcenter", "controlcenter",
        "coreservicesuiagent", "coreautha", "localauthentication.uiagent",
        "universalcontrol", "com.apple.dock", "com.apple.spotlight",
        "com.apple.windowmanager", "com.apple.systemuiserver",
    ]
    private static let blockedExactAppNames: Set<String> = [
        "dock", "spotlight", "windowmanager", "systemuiserver", "coreauthui",
    ]
    private static let blockedTitleTokens = [
        "incognito", "inprivate", "private browsing", "无痕", "隐私浏览",
        "password", "密码", "passkey", "私钥", "助记词", "seed phrase",
        "验证码", "verification code", "sign-in code", "one-time code", "passcode",
    ]
    // Queued titles can outlive the process before Hub-side redaction runs.
    private static let credentialTitle = #"\b(?:(?:api[_-]?key|access[_-]?token|auth[_-]?token|secret|authorization)\s*[:=]|bearer\s+[a-z0-9._-]{12,}|(?:sk-|gh[pousr]_|github_pat_|xox[bp]-|akia)[a-z0-9_-]{12,}|otp\b.{0,16}\d{4,8}\b)"#
    static let capturePrivacy: [String: Any] = ["tier": "shareable", "locked": true, "device_bound": true]

    // Older builds excluded these apps. Do not start delivering a previously
    // rejected queue item just because the owner now permits new captures.
    private static let legacyExcludedBundleIDs: Set<String> = [
        "com.apple.mail",
        "com.microsoft.outlook",
        "com.apple.mobilesms",
        "com.readdle.smartemail-macos",
        "com.freron.mailmate",
        "com.postbox-inc.postbox",
        "org.mozilla.thunderbird",
    ]
    private static let legacyExcludedAppNames: Set<String> = [
        "mail", "apple mail", "microsoft outlook", "outlook", "messages",
    ]
    private static let sensitiveWindowTokens = [
        "bank", "wallet", "银行", "钱包", "ledger live", "trezor", "metamask",
    ]
    private static let ideAppNames: Set<String> = [
        "code", "visual studio code", "cursor", "xcode", "antigravity",
        "windsurf", "zed", "pycharm", "intellij idea", "goland",
    ]
    private static let sensitiveDocFilenames: Set<String> = [
        ".env", ".netrc", ".npmrc", ".pypirc",
        "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa",
        "credentials", "vault.sqlite3", "login data", "cookies",
        "keychain.db", "login.keychain-db",
    ]
    private static let sensitiveDocExtensions: Set<String> = [
        "pem", "key", "p12", "pfx", "kdbx", "keychain", "keychain-db", "1pux", "opvault",
    ]
    private static let sensitiveDocSegments: Set<String> = [
        ".ssh", ".gnupg", ".aws", ".kube", "keychains", "passwords", "secrets", "credentials",
    ]
    private static let sensitiveDocDomains = [
        "1password.com", "bitwarden.com", "lastpass.com",
        "dashlane.com", "keepersecurity.com", "pass.proton.me",
    ]
    private static let sensitiveURLTokenPrefixes = [
        "sk-", "ghp_", "gho_", "ghu_", "ghs_", "akia", "xoxb-", "xoxp-",
    ]
    private static let genericPathDirs: Set<String> = [
        "", "/", "~", "users", "home", "desktop", "documents", "downloads", "library",
        "applications", "movies", "music", "pictures", "public", "mobile documents",
        "com~apple~clouddocs", "icloud drive", "src", "source", "sources", "packages",
        "package", "pkg", "lib", "app", "apps", "docs", "doc", "tests", "test", "scripts",
        "bin", "dist", "build", "out", "assets", "resources", "native", "web", "frontend",
        "backend", "server", "client", "internal", "cmd", "config", "configs", "data",
        "tmp", "private", "var", "etc", "opt", "usr", "volumes", "projects", "project",
        "code", "dev", "developer", "workspace", "workspaces", "work", "repos", "repo",
        "git", "github", "gitlab", "worktrees", ".worktrees", "orca",
    ]
    private static let projectContainerDirs: Set<String> = [
        "workspaces", "workspace", "projects", "project", "repos", "repo",
        "code", "developer", "dev", "github", "gitlab", "work",
    ]

    init(
        engine: EngineManager,
        isPaused: @escaping () -> Bool,
        onEventsIngested: @escaping (Int) -> Void,
        onSpoolStatus: @escaping (SpoolStatus) -> Void = { _ in }
    ) {
        self.engine = engine
        self.isPaused = isPaused
        self.onEventsIngested = onEventsIngested
        self.onSpoolStatus = onSpoolStatus
        self.spool = FocusSpool(dataDir: engine.dataDir) {
            DispatchQueue.main.async { onSpoolStatus(.damagedLegacy) }
        }
    }

    private var isTrackingInactive: Bool {
        isPaused() || isSystemSleeping || isScreenLocked || spoolBlocked
    }

    private var shouldRunHeartbeatTimer: Bool {
        isRunning && !isSystemSleeping && !isScreenLocked
    }

    private func suspendHeartbeatTimer() {
        heartbeatTimer?.invalidate()
        heartbeatTimer = nil
    }

    private func syncHeartbeatTimerState() {
        guard shouldRunHeartbeatTimer else {
            suspendHeartbeatTimer()
            return
        }
        // Prevent double-scheduling when display wake and screen unlock fire back-to-back.
        if let existing = heartbeatTimer, existing.isValid {
            return
        }
        heartbeatTimer?.invalidate()
        let timer = Timer.scheduledTimer(withTimeInterval: Self.heartbeatIntervalSec, repeats: true) { [weak self] _ in
            self?.handleHeartbeatTick()
        }
        // Allow macOS timer coalescing to batch wakeups for better energy efficiency.
        timer.tolerance = Self.heartbeatToleranceSec
        heartbeatTimer = timer
    }

    private static func nowMs() -> Int64 {
        Int64(Date().timeIntervalSince1970 * 1000.0)
    }

    private static func systemIdleSeconds() -> TimeInterval {
        guard let anyInput = CGEventType(rawValue: UInt32.max) else { return 0 }
        let idle = CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: anyInput)
        return (idle.isFinite && idle >= 0) ? idle : 0
    }

    static func isBlockedWindow(appName: String, bundleID: String, windowTitle: String) -> Bool {
        if isSensitiveWindowApp(appName: appName, bundleID: bundleID) { return true }
        let exactName = appName.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if blockedExactAppNames.contains(exactName) {
            return true
        }
        let appLow = "\(appName) \(bundleID)".lowercased()
        if blockedAppTokens.contains(where: { appLow.contains($0) }) {
            return true
        }
        let titleLow = windowTitle.lowercased()
        return blockedTitleTokens.contains(where: { titleLow.contains($0) })
            || titleLow.range(of: credentialTitle, options: .regularExpression) != nil
    }

    private static func isSensitiveWindowApp(appName: String, bundleID: String) -> Bool {
        let exactName = appName.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let exactBundle = bundleID.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let appLow = "\(exactName) \(exactBundle)"
        return sensitiveWindowTokens.contains(where: { appLow.contains($0) })
    }

    private static func hasControlChars(_ value: String) -> Bool {
        value.unicodeScalars.contains { $0.value < 32 || $0.value == 127 }
    }

    private static func validDocExt(from filename: String) -> String {
        guard let dotIdx = filename.lastIndex(of: "."), dotIdx != filename.startIndex else { return "" }
        let candidate = String(filename[filename.index(after: dotIdx)...]).lowercased()
        guard !candidate.isEmpty, candidate.count <= 16 else { return "" }
        guard candidate.allSatisfy({ $0.isASCII && ($0.isLetter || $0.isNumber) }) else { return "" }
        return candidate
    }

    private static func inferProjectFromDocPath(_ normPath: String) -> String {
        guard !normPath.isEmpty,
              !normPath.hasPrefix("http://"),
              !normPath.hasPrefix("https://")
        else { return "" }
        let parts = normPath.split(separator: "/").map(String.init)
        guard parts.count >= 2 else { return "" }
        let dirParts = Array(parts.dropLast())
        if dirParts.count >= 2 {
            for idx in 0..<(dirParts.count - 1) {
                if projectContainerDirs.contains(dirParts[idx].lowercased()) {
                    let cand = dirParts[idx + 1].trimmingCharacters(in: .whitespacesAndNewlines)
                    if !cand.isEmpty, !cand.hasPrefix("."), !genericPathDirs.contains(cand.lowercased()) {
                        return String(cand.prefix(80))
                    }
                }
            }
        }
        for seg in dirParts.reversed() {
            let clean = seg.trimmingCharacters(in: .whitespacesAndNewlines)
            if clean.isEmpty || clean.hasPrefix(".") { continue }
            if !genericPathDirs.contains(clean.lowercased()) {
                return String(clean.prefix(80))
            }
        }
        return ""
    }

    private static func inferProjectFromWindow(
        appName: String,
        windowTitle: String,
        documentProject: String
    ) -> String? {
        if !documentProject.isEmpty {
            return String(documentProject.prefix(80))
        }
        let trimmed = windowTitle.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty,
              ideAppNames.contains(appName.trimmingCharacters(in: .whitespacesAndNewlines).lowercased())
        else {
            return nil
        }
        let separators = [" — ", " – ", " - "]
        var parts = [trimmed]
        for sep in separators {
            parts = parts.flatMap { $0.components(separatedBy: sep) }
        }
        let cleaned = parts.map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }.filter { !$0.isEmpty }
        guard cleaned.count >= 2 else { return nil }
        let filtered = cleaned.filter { !ideAppNames.contains($0.lowercased()) }
        if filtered.count >= 2, let cand = filtered.last, !cand.contains(".") || cand.contains("/") {
            return String((cand.split(separator: "/").last.map(String.init) ?? cand).prefix(80))
        }
        if let first = filtered.first, !first.contains(".") {
            return String(first.prefix(80))
        }
        return nil
    }

    private static func isSensitiveDocumentName(_ name: String) -> Bool {
        let cleaned = name.trimmingCharacters(in: .whitespacesAndNewlines)
        if cleaned.isEmpty || hasControlChars(cleaned) {
            return true
        }
        let low = cleaned.lowercased()
        if sensitiveDocFilenames.contains(low)
            || sensitiveDocSegments.contains(low)
            || low.hasPrefix(".env.")
            || low.hasSuffix(".env")
            || low.contains("password")
            || low.contains("secret")
            || low.contains("credential")
        {
            return true
        }
        if let dotIdx = cleaned.lastIndex(of: "."), dotIdx != cleaned.startIndex {
            let ext = String(cleaned[cleaned.index(after: dotIdx)...]).lowercased()
            if sensitiveDocExtensions.contains(ext) {
                return true
            }
        } else if cleaned.hasPrefix(".") {
            let stripped = String(cleaned.dropFirst()).lowercased()
            if sensitiveDocExtensions.contains(stripped) {
                return true
            }
        }
        return false
    }

    private static func isSensitiveURLPathSegment(_ seg: String) -> Bool {
        let cleaned = seg.trimmingCharacters(in: .whitespacesAndNewlines)
        if cleaned.isEmpty || hasControlChars(cleaned) || isSensitiveDocumentName(cleaned) {
            return true
        }
        let low = cleaned.lowercased()
        if low == "oauth" || low == "signin" || low == "magic-link" || low.contains("reset-password") {
            return true
        }
        return sensitiveURLTokenPrefixes.contains(where: { low.hasPrefix($0) })
    }

    /// Sanitize a standard macOS Accessibility `AXDocument` string (`file://`, POSIX path, or `http(s)://`).
    /// Fail-closed on sensitive files, credential stores, temporary folders, password-manager domains,
    /// and embedded URL credentials/query/fragment/path tokens.
    static func sanitizeAXDocument(_ raw: String?) -> DocumentMetadata? {
        guard let raw else { return nil }
        let s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !s.isEmpty, s.count <= 4096, !hasControlChars(s) else { return nil }

        let low = s.lowercased()
        if low.hasPrefix("http://") || low.hasPrefix("https://") {
            guard var comps = URLComponents(string: s),
                  let scheme = comps.scheme?.lowercased(),
                  (scheme == "http" || scheme == "https"),
                  let host = comps.host?.lowercased().trimmingCharacters(in: CharacterSet(charactersIn: ".")),
                  !host.isEmpty
            else { return nil }
            if sensitiveDocDomains.contains(where: { host == $0 || host.hasSuffix("." + $0) }) {
                return nil
            }
            comps.user = nil
            comps.password = nil
            comps.query = nil
            comps.fragment = nil
            guard let cleanURL = comps.url?.absoluteString ?? comps.string else { return nil }
            let pathSegs = comps.path.split(separator: "/").map {
                String($0).trimmingCharacters(in: .whitespacesAndNewlines)
            }.filter { !$0.isEmpty }
            if pathSegs.contains(where: { isSensitiveURLPathSegment($0) }) {
                return nil
            }
            let docName = String((pathSegs.last ?? host).prefix(160))
            let ext = validDocExt(from: docName)
            return DocumentMetadata(
                path: String(cleanURL.prefix(320)),
                name: docName,
                ext: ext,
                project: ""
            )
        }

        let pathStr: String
        if low.hasPrefix("file://") {
            guard let url = URL(string: s), url.isFileURL else { return nil }
            pathStr = url.path
        } else if s.hasPrefix("/") || s.hasPrefix("~/") {
            let trimmed = s.split(separator: "?", maxSplits: 1).first.map(String.init) ?? s
            let noFrag = trimmed.split(separator: "#", maxSplits: 1).first.map(String.init) ?? trimmed
            pathStr = noFrag.removingPercentEncoding ?? noFrag
        } else {
            return nil
        }

        // Validate AFTER percent-decoding so %00 / %0A / trailing %20 cannot bypass rules.
        guard !hasControlChars(pathStr) else { return nil }
        var normalized = pathStr.trimmingCharacters(in: .whitespacesAndNewlines)
        while normalized.contains("//") {
            normalized = normalized.replacingOccurrences(of: "//", with: "/")
        }
        while normalized.count > 1 && normalized.hasSuffix("/") {
            normalized.removeLast()
        }
        guard !normalized.isEmpty, normalized != "/", normalized != "~" else { return nil }

        let homePath = FileManager.default.homeDirectoryForCurrentUser.path.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        let fullHome = "/" + homePath
        if !homePath.isEmpty && (normalized == fullHome || normalized.hasPrefix(fullHome + "/")) {
            normalized = "~" + String(normalized.dropFirst(fullHome.count))
        } else if normalized.hasPrefix("/Users/") {
            let afterUsers = normalized.dropFirst("/Users/".count)
            if let slashIdx = afterUsers.firstIndex(of: "/") {
                normalized = "~" + String(afterUsers[slashIdx...])
            } else {
                normalized = "~"
            }
        }

        let normLow = normalized.lowercased()
        if normLow.hasPrefix("/private/var/folders/")
            || normLow.hasPrefix("/var/folders/")
            || normLow.hasPrefix("/tmp/")
            || normLow.hasPrefix("/private/tmp/")
        {
            return nil
        }
        let segs = normalized.split(separator: "/").map {
            String($0).trimmingCharacters(in: .whitespacesAndNewlines)
        }.filter { !$0.isEmpty }
        guard let filename = segs.last, !filename.isEmpty else { return nil }
        // Check ALL segments including the leaf so opening Finder on ~/.ssh or ~/.aws fails closed.
        if segs.contains(where: { sensitiveDocSegments.contains($0.lowercased()) }) {
            return nil
        }
        if isSensitiveDocumentName(filename) {
            return nil
        }
        let ext = validDocExt(from: filename)
        return DocumentMetadata(
            path: String(normalized.prefix(320)),
            name: String(filename.prefix(160)),
            ext: ext,
            project: inferProjectFromDocPath(normalized)
        )
    }

    private func beginSession(
        for app: NSRunningApplication,
        startMs: Int64,
        idleSec: TimeInterval = 0,
        preloadedMeta: WindowMetadata? = nil
    ) {
        sessionGeneration &+= 1
        let gen = sessionGeneration
        let pid = app.processIdentifier
        let appName = app.localizedName ?? ""
        let bundleID = app.bundleIdentifier ?? ""
        let meta = preloadedMeta ?? WindowMetadata(.pending)
        if Self.isBlockedWindow(appName: appName, bundleID: bundleID, windowTitle: meta.title)
            || meta.containsSecureInput {
            resetActiveSessionState()
            return
        }
        let trustedNow = AXIsProcessTrusted()

        activeAppName = appName
        activeBundleID = bundleID
        activePID = pid
        activeMetadata = trustedNow ? (preloadedMeta ?? WindowMetadata(.pending)) : WindowMetadata(.permissionDenied)
        sessionStartMs = startMs
        lastTickMs = startMs
        lastIdleSec = idleSec
        accumulatedIdleMs = 0
        ongoingIdleMs = 0

        if trustedNow && preloadedMeta == nil {
            refreshMetadata(generation: gen, canRetry: true)
        }
    }

    /// Called on main after the permission panel rechecks macOS. Also polled on the
    /// normal heartbeat, so granting access never requires a restart or app switch.
    func recheckAccessibility() {
        guard isRunning, !isTrackingInactive, sessionStartMs > 0,
              activeMetadata.accessibilityTrusted != AXIsProcessTrusted() else { return }
        handleHeartbeatTick()
    }

    private func retryMetadata(generation: UInt64) {
        // A newly activated window may not exist at the first 50 ms AX read.
        // Retry just once, revalidating ownership and privacy on both sides of IPC.
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.25) { [weak self] in
            self?.refreshMetadata(generation: generation, canRetry: false)
        }
    }

    private func refreshMetadata(generation: UInt64, canRetry: Bool) {
        let pid = activePID
        let appName = activeAppName
        let bundleID = activeBundleID
        guard isRunning, !isTrackingInactive, generation == sessionGeneration, sessionStartMs > 0,
              pid > 0, !Self.isBlockedWindow(appName: appName, bundleID: bundleID, windowTitle: "")
        else { return }
        guard NSWorkspace.shared.frontmostApplication?.processIdentifier == pid else {
            if canRetry { retryMetadata(generation: generation) }
            return
        }
        axQueue.async { [weak self] in
            let meta = Self.readFrontWindowMetadataOffMain(pid: pid, appName: appName, bundleID: bundleID)
            DispatchQueue.main.async { [weak self] in
                guard let self, self.isRunning, !self.isTrackingInactive, self.sessionStartMs > 0,
                      let front = NSWorkspace.shared.frontmostApplication,
                      front.processIdentifier == pid, self.sessionGeneration == generation else { return }
                if Self.isBlockedWindow(appName: appName, bundleID: bundleID, windowTitle: meta.title)
                    || meta.containsSecureInput {
                    self.resetActiveSessionState()
                    return
                }
                switch self.activeMetadata.update(
                    with: meta, sameSession: self.sessionGeneration == generation,
                    trusted: AXIsProcessTrusted(), canRetry: canRetry
                ) {
                case .discard:
                    return
                case .rebind:
                    // An off-main read can observe denial followed by re-grant
                    // before this callback runs. Never reuse the old labels.
                    let splitMs = Self.nowMs()
                    self.flushCurrentSession(keepOpen: false, customEndMs: splitMs, accessWasRevoked: true)
                    self.beginSession(for: front, startMs: splitMs, idleSec: Self.systemIdleSeconds())
                case .retry:
                    self.retryMetadata(generation: generation)
                case .adopt:
                    self.activeMetadata = meta
                case .split:
                    let splitMs = Self.nowMs()
                    self.flushCurrentSession(keepOpen: false, customEndMs: splitMs)
                    self.beginSession(for: front, startMs: splitMs, idleSec: Self.systemIdleSeconds(), preloadedMeta: meta)
                }
            }
        }
    }

    private static func readFrontWindowMetadataOffMain(
        pid: pid_t,
        appName: String,
        bundleID: String
    ) -> WindowMetadata {
        guard AXIsProcessTrusted() else { return WindowMetadata(.permissionDenied) }
        guard pid > 0 else { return WindowMetadata(.windowUnavailable) }
        // Shift-left fail-closed BEFORE AX IPC on blocked/sensitive apps (password managers, auth dialogs).
        if isBlockedWindow(appName: appName, bundleID: bundleID, windowTitle: "") {
            return WindowMetadata(.windowUnavailable)
        }
        let appElem = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(appElem, axMessagingTimeoutSec)
        // Inspect the focused control's role only. Never request its contents.
        var controlRef: CFTypeRef?
        if AXUIElementCopyAttributeValue(appElem, kAXFocusedUIElementAttribute as CFString, &controlRef) == .success,
           let control = controlRef, CFGetTypeID(control) == AXUIElementGetTypeID() {
            let element = unsafeBitCast(control, to: AXUIElement.self)
            AXUIElementSetMessagingTimeout(element, axMessagingTimeoutSec)
            var subrole: CFTypeRef?
            if AXUIElementCopyAttributeValue(element, kAXSubroleAttribute as CFString, &subrole) == .success,
               subrole as? String == kAXSecureTextFieldSubrole {
                return WindowMetadata(.windowUnavailable, containsSecureInput: true)
            }
        }
        var winRef: CFTypeRef?
        guard AXUIElementCopyAttributeValue(appElem, kAXFocusedWindowAttribute as CFString, &winRef) == .success,
              let win = winRef,
              CFGetTypeID(win) == AXUIElementGetTypeID()
        else {
            return WindowMetadata(.windowUnavailable)
        }
        let axWin = unsafeBitCast(win, to: AXUIElement.self)
        AXUIElementSetMessagingTimeout(axWin, axMessagingTimeoutSec)

        var titleRef: CFTypeRef?
        guard AXUIElementCopyAttributeValue(axWin, kAXTitleAttribute as CFString, &titleRef) == .success,
              let rawTitle = titleRef as? String else {
            // A failed title probe cannot rule out a private window. Skip AXDocument.
            return WindowMetadata(.titleUnavailable)
        }
        let title = rawTitle.trimmingCharacters(in: .whitespacesAndNewlines)

        // Shift-left fail-closed AFTER reading title (e.g. Incognito / Private Browsing / Password sheet).
        if isBlockedWindow(appName: appName, bundleID: bundleID, windowTitle: title) {
            return WindowMetadata(.present, title: title)
        }

        var docRef: CFTypeRef?
        let sanitizedDoc: DocumentMetadata?
        if AXUIElementCopyAttributeValue(axWin, kAXDocumentAttribute as CFString, &docRef) == .success,
           let rawDoc = docRef as? String
        {
            sanitizedDoc = sanitizeAXDocument(rawDoc)
        } else {
            sanitizedDoc = nil
        }
        return WindowMetadata(title.isEmpty ? .empty : .present, title: title, document: sanitizedDoc)
    }

    func start() {
        stop()
        isRunning = true
        let wsCenter = NSWorkspace.shared.notificationCenter
        observer = wsCenter.addObserver(
            forName: NSWorkspace.didActivateApplicationNotification,
            object: nil,
            queue: .main
        ) { [weak self] note in
            guard let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication else { return }
            self?.handleActivation(app)
        }
        sessionResignObserver = wsCenter.addObserver(
            forName: NSWorkspace.sessionDidResignActiveNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            self?.onScreenLockChanged(locked: true)
        }
        sessionActiveObserver = wsCenter.addObserver(
            forName: NSWorkspace.sessionDidBecomeActiveNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            self?.onScreenLockChanged(locked: false)
        }
        let distCenter = DistributedNotificationCenter.default()
        screenLockedObserver = distCenter.addObserver(
            forName: NSNotification.Name("com.apple.screenIsLocked"),
            object: nil,
            queue: .main
        ) { [weak self] _ in
            self?.onScreenLockChanged(locked: true)
        }
        screenUnlockedObserver = distCenter.addObserver(
            forName: NSNotification.Name("com.apple.screenIsUnlocked"),
            object: nil,
            queue: .main
        ) { [weak self] _ in
            self?.onScreenLockChanged(locked: false)
        }

        if !isTrackingInactive, Self.systemIdleSeconds() < Self.idleThresholdSec,
           let front = NSWorkspace.shared.frontmostApplication
        {
            handleActivation(front)
        }
        // Poll HID idle state and focused document every 15s while awake and unlocked so AFK
        // stretches stop cleanly at the last real input, intra-app document switches are captured
        // off-main, and continuous active sessions flush every 5 minutes without an app switch.
        // Suspended during system/display sleep or screen lock to avoid idle energy wakeups.
        syncHeartbeatTimerState()
        drainPendingQueueAsync()
    }

    private func resetActiveSessionState() {
        sessionGeneration &+= 1
        activeAppName = ""
        activeBundleID = ""
        activePID = 0
        activeMetadata = WindowMetadata(.pending)
        sessionStartMs = 0
        lastTickMs = 0
        lastIdleSec = 0
        accumulatedIdleMs = 0
        ongoingIdleMs = 0
    }

    /// Immediately truncate active tracking when entering privacy pause, and reset start time on resume
    /// so paused intervals are never folded into post-resume focus time.
    func onPrivacyPauseChanged(paused: Bool) {
        if paused {
            let idleSec = Self.systemIdleSeconds()
            let nowMs = Self.nowMs()
            let backdated = idleSec >= 5.0
            let effectiveEndMs: Int64? = backdated ? (nowMs - Int64(idleSec * 1000.0)) : nil
            flushCurrentSession(
                keepOpen: false,
                allowWhilePaused: true,
                customEndMs: effectiveEndMs,
                includeOngoingIdle: !backdated
            )
            resetActiveSessionState()
        } else {
            if !isTrackingInactive, Self.systemIdleSeconds() < Self.idleThresholdSec,
               let front = NSWorkspace.shared.frontmostApplication
            {
                beginSession(for: front, startMs: Self.nowMs(), idleSec: Self.systemIdleSeconds())
            } else {
                resetActiveSessionState()
            }
            drainPendingQueueAsync()
        }
    }

    /// Suspend focus recording across display/system sleep so overnight idle or dark-wake cycles
    /// never emit bogus focus slices.
    func onSystemSleepChanged(sleeping: Bool) {
        if sleeping {
            isSystemSleeping = true
            syncHeartbeatTimerState()
            let idleSec = Self.systemIdleSeconds()
            let nowMs = Self.nowMs()
            let backdated = idleSec >= 5.0
            let effectiveEndMs: Int64? = backdated ? (nowMs - Int64(idleSec * 1000.0)) : nil
            flushCurrentSession(
                keepOpen: false,
                allowWhilePaused: true,
                customEndMs: effectiveEndMs,
                includeOngoingIdle: !backdated
            )
            resetActiveSessionState()
        } else {
            isSystemSleeping = false
            if !isTrackingInactive, Self.systemIdleSeconds() < Self.idleThresholdSec,
               let front = NSWorkspace.shared.frontmostApplication
            {
                beginSession(for: front, startMs: Self.nowMs(), idleSec: Self.systemIdleSeconds())
            } else {
                // Dark wake / Power Nap while still idle: keep closed until real input returns.
                resetActiveSessionState()
            }
            syncHeartbeatTimerState()
            drainPendingQueueAsync()
        }
    }

    /// Suspend focus recording immediately when macOS screen locks (`⌃⌘Q` or fast-user-switch).
    func onScreenLockChanged(locked: Bool) {
        if locked {
            isScreenLocked = true
            syncHeartbeatTimerState()
            let idleSec = Self.systemIdleSeconds()
            let nowMs = Self.nowMs()
            let backdated = idleSec >= 5.0
            let effectiveEndMs: Int64? = backdated ? (nowMs - Int64(idleSec * 1000.0)) : nil
            flushCurrentSession(
                keepOpen: false,
                allowWhilePaused: true,
                customEndMs: effectiveEndMs,
                includeOngoingIdle: !backdated
            )
            resetActiveSessionState()
        } else {
            isScreenLocked = false
            if !isTrackingInactive, Self.systemIdleSeconds() < Self.idleThresholdSec,
               let front = NSWorkspace.shared.frontmostApplication
            {
                beginSession(for: front, startMs: Self.nowMs(), idleSec: Self.systemIdleSeconds())
            } else {
                resetActiveSessionState()
            }
            syncHeartbeatTimerState()
            drainPendingQueueAsync()
        }
    }

    func stop() {
        isRunning = false
        let wsCenter = NSWorkspace.shared.notificationCenter
        if let obs = observer { wsCenter.removeObserver(obs); observer = nil }
        if let obs = sessionResignObserver { wsCenter.removeObserver(obs); sessionResignObserver = nil }
        if let obs = sessionActiveObserver { wsCenter.removeObserver(obs); sessionActiveObserver = nil }
        let distCenter = DistributedNotificationCenter.default()
        if let obs = screenLockedObserver { distCenter.removeObserver(obs); screenLockedObserver = nil }
        if let obs = screenUnlockedObserver { distCenter.removeObserver(obs); screenUnlockedObserver = nil }
        suspendHeartbeatTimer()
        sessionGeneration &+= 1
        let idleSec = Self.systemIdleSeconds()
        let nowMs = Self.nowMs()
        let backdated = idleSec >= 5.0
        let effectiveEndMs: Int64? = backdated ? (nowMs - Int64(idleSec * 1000.0)) : nil
        if let evt = buildCurrentSessionEvent(
            keepOpen: false,
            allowWhilePaused: false,
            customEndMs: effectiveEndMs,
            includeOngoingIdle: !backdated
        ) {
            enqueueEvent(evt)
        }
        // Wait for queued writes before teardown, including the final interval.
        do { try spoolQueue.sync { try spool.flush() } }
        catch {
            setSpoolBlocked(true)
            NSLog("Raw Memory: 窗口采集停止前仍有记录未能存盘，请检查可用空间和目录权限。")
        }
    }

    private func handleHeartbeatTick() {
        if spoolBlocked || !pendingQueue.isEmpty { drainPendingQueueAsync() }
        if isTrackingInactive {
            resetActiveSessionState()
            return
        }
        let nowMs = Self.nowMs()
        let idleSec = Self.systemIdleSeconds()
        if idleSec >= Self.idleThresholdSec {
            if sessionStartMs > 0 {
                // Backdating `effectiveEndMs` already excludes the trailing AFK stretch; discard
                // `ongoingIdleMs` so we never double-subtract it from active dwell.
                let effectiveEndMs = nowMs - Int64(idleSec * 1000.0)
                flushCurrentSession(keepOpen: false, customEndMs: effectiveEndMs, includeOngoingIdle: false)
                resetActiveSessionState()
            }
            return
        }
        if sessionStartMs == 0 {
            if let front = NSWorkspace.shared.frontmostApplication {
                beginSession(
                    for: front,
                    startMs: nowMs - Int64(min(idleSec, Self.heartbeatIntervalSec) * 1000.0),
                    idleSec: idleSec
                )
            }
            drainPendingQueueAsync()
            return
        }

        // Track ongoing trailing idle separately from completed prior pauses to prevent double-subtraction.
        let dtMs = max(0, nowMs - (lastTickMs > 0 ? lastTickMs : sessionStartMs))
        if idleSec >= Self.idlePauseThresholdSec {
            if lastIdleSec >= Self.idlePauseThresholdSec && idleSec < lastIdleSec {
                accumulatedIdleMs += ongoingIdleMs
                ongoingIdleMs = min(dtMs, Int64((idleSec - Self.idlePauseThresholdSec) * 1000.0))
            } else if lastIdleSec < Self.idlePauseThresholdSec {
                ongoingIdleMs += min(dtMs, Int64((idleSec - Self.idlePauseThresholdSec) * 1000.0))
            } else {
                let deltaIdleMs = min(dtMs, Int64((idleSec - lastIdleSec) * 1000.0))
                ongoingIdleMs += max(0, deltaIdleMs)
            }
        } else if ongoingIdleMs > 0 {
            accumulatedIdleMs += ongoingIdleMs
            ongoingIdleMs = 0
        }
        lastTickMs = nowMs
        lastIdleSec = idleSec

        // Check trust BEFORE slicing or suppressing AX work. Revocation invalidates
        // in-flight probes, and permission recovery must not relabel the denied interval.
        let front = NSWorkspace.shared.frontmostApplication
        let trusted = AXIsProcessTrusted()
        if trusted != activeMetadata.accessibilityTrusted || (front != nil && front?.processIdentifier != activePID) {
            flushCurrentSession(keepOpen: false, customEndMs: nowMs, accessWasRevoked: !trusted)
            resetActiveSessionState()
            if let front {
                beginSession(for: front, startMs: nowMs, idleSec: idleSec)
            }
            return
        }
        if nowMs - sessionStartMs >= Self.maxSliceDurationMs {
            flushCurrentSession(keepOpen: true, includeOngoingIdle: true)
        }

        if trusted && sessionStartMs > 0 {
            refreshMetadata(generation: sessionGeneration, canRetry: true)
        }
    }

    private func handleActivation(_ app: NSRunningApplication) {
        let nowMs = Self.nowMs()
        let idleSec = Self.systemIdleSeconds()
        let backdated = idleSec >= 5.0
        let effectiveEndMs: Int64? = backdated ? (nowMs - Int64(idleSec * 1000.0)) : nil
        flushCurrentSession(keepOpen: false, customEndMs: effectiveEndMs, includeOngoingIdle: !backdated)

        if isTrackingInactive || idleSec >= Self.idleThresholdSec {
            resetActiveSessionState()
            return
        }

        beginSession(for: app, startMs: nowMs, idleSec: idleSec)
    }

    private func buildCurrentSessionEvent(
        keepOpen: Bool,
        allowWhilePaused: Bool,
        customEndMs: Int64? = nil,
        includeOngoingIdle: Bool = true,
        accessWasRevoked: Bool = false
    ) -> [String: Any]? {
        if !allowWhilePaused && isTrackingInactive {
            sessionStartMs = 0
            accumulatedIdleMs = 0
            ongoingIdleMs = 0
            return nil
        }
        guard !activeAppName.isEmpty, sessionStartMs > 0 else { return nil }
        let nowMs = Self.nowMs()
        let endMs = customEndMs ?? nowMs
        let wallDwellMs = endMs - sessionStartMs
        guard wallDwellMs >= Self.minDwellMs, wallDwellMs <= Self.maxUnbrokenSliceMs else {
            if !keepOpen || wallDwellMs > Self.maxUnbrokenSliceMs {
                sessionStartMs = 0
                accumulatedIdleMs = 0
                ongoingIdleMs = 0
            }
            return nil
        }
        let trailingIdle = includeOngoingIdle ? ongoingIdleMs : 0
        let idleMs = min(wallDwellMs, max(0, accumulatedIdleMs + max(0, trailingIdle)))
        let activeDwellMs = max(0, wallDwellMs - idleMs)
        guard activeDwellMs >= Self.minDwellMs else {
            if !keepOpen {
                sessionStartMs = 0
                accumulatedIdleMs = 0
                ongoingIdleMs = 0
            }
            return nil
        }

        // Test the original title against private-window rules before clearing stale
        // labels. Otherwise a revoked private session could turn into an app-only event.
        let blocked = Self.isBlockedWindow(
            appName: activeAppName, bundleID: activeBundleID, windowTitle: activeMetadata.title
        )
        activeMetadata = activeMetadata.atFlush(trusted: !accessWasRevoked && AXIsProcessTrusted())
        let activeAccessibilityTrusted = activeMetadata.accessibilityTrusted
        let activeWindowTitle = activeMetadata.title
        let activeDocumentName = activeMetadata.document?.name ?? ""
        let activeDocumentPath = activeMetadata.document?.path ?? ""
        let activeDocumentExt = activeMetadata.document?.ext ?? ""
        let activeDocumentProject = activeMetadata.document?.project ?? ""
        if blocked {
            sessionStartMs = keepOpen ? endMs : 0
            accumulatedIdleMs = 0
            ongoingIdleMs = 0
            return nil
        }

        let dwellSec = (Double(activeDwellMs) / 1000.0 * 10.0).rounded() / 10.0
        let docLabel = activeDocumentName.isEmpty ? activeDocumentPath : activeDocumentName
        let title: String
        if !activeWindowTitle.isEmpty {
            title = "\(activeAppName): \(activeWindowTitle)"
        } else if !docLabel.isEmpty {
            title = "\(activeAppName): \(docLabel)"
        } else {
            title = activeAppName
        }
        let sourceID = EngineManager.sha256Prefix(
            "macos_app:\(activeAppName):\(activeWindowTitle):\(activeDocumentPath):\(sessionStartMs)",
            length: 24
        )
        let attention = min(1.0, ((0.3 + min(Double(activeDwellMs), 600_000.0) / 800_000.0) * 1000.0).rounded() / 1000.0)
        let docSuffix = (!docLabel.isEmpty && !activeWindowTitle.contains(docLabel)) ? " · doc=\(docLabel)" : ""
        let idleSuffix = idleMs >= 1000 ? ", idle \((Double(idleMs) / 1000.0 * 10.0).rounded() / 10.0)s" : ""
        let summaryTarget = activeDocumentName.isEmpty ? activeAppName : "\(activeAppName) (\(activeDocumentName))"

        var context: [String: Any] = [
            "app_name": activeAppName,
            "app_bundle": activeBundleID,
            "window_title": String(activeWindowTitle.prefix(240)),
            "dwell_ms": activeDwellMs,
            "active_dwell_ms": activeDwellMs,
            "idle_ms": idleMs,
            "wall_dwell_ms": wallDwellMs,
            "capture_backend": "macos_app_workspace",
            "accessibility_trusted": activeAccessibilityTrusted,
            "window_title_status": activeMetadata.status.rawValue,
        ]
        if !activeDocumentName.isEmpty {
            context["document_name"] = String(activeDocumentName.prefix(160))
        }
        if !activeDocumentPath.isEmpty {
            context["document_path"] = String(activeDocumentPath.prefix(320))
        }
        if !activeDocumentExt.isEmpty {
            context["document_ext"] = String(activeDocumentExt.prefix(16))
        }

        var event: [String: Any] = [
            "source": "window",
            "kind": "window_focus",
            "t_start": sessionStartMs,
            "t_end": endMs,
            "actor": "self",
            "device_id": EngineManager.defaultDeviceID(),
            "attention": attention,
            "content": [
                "title": String(title.prefix(240)),
                "text": "[\(activeAppName)] \(activeWindowTitle)\(docSuffix) (focus \(dwellSec)s\(idleSuffix))".trimmingCharacters(in: .whitespaces),
                "summary": "Focused \(summaryTarget) for \(dwellSec)s",
            ],
            "context": context,
            "provenance": [
                "connector": "focus-for-agent/macos-app",
                "source_id": sourceID,
                "locator": "window://\(activeBundleID.isEmpty ? activeAppName : activeBundleID)#\(sessionStartMs)",
            ],
            "privacy": Self.capturePrivacy,
        ]
        if let inferredProject = Self.inferProjectFromWindow(
            appName: activeAppName,
            windowTitle: activeWindowTitle,
            documentProject: activeDocumentProject
        ) {
            event["project"] = inferredProject
        }

        sessionStartMs = keepOpen ? endMs : 0
        lastTickMs = keepOpen ? endMs : 0
        accumulatedIdleMs = 0
        ongoingIdleMs = 0
        return event
    }

    private func flushCurrentSession(
        keepOpen: Bool,
        allowWhilePaused: Bool = false,
        customEndMs: Int64? = nil,
        includeOngoingIdle: Bool = true,
        accessWasRevoked: Bool = false
    ) {
        if let evt = buildCurrentSessionEvent(
            keepOpen: keepOpen,
            allowWhilePaused: allowWhilePaused,
            customEndMs: customEndMs,
            includeOngoingIdle: includeOngoingIdle,
            accessWasRevoked: accessWasRevoked
        ) {
            enqueueEvent(evt)
        } else if !isPaused() && !pendingQueue.isEmpty {
            drainPendingQueueAsync()
        }
    }

    private func enqueueEvent(_ evt: [String: Any]) {
        spoolQueue.async { [weak self, spool] in
            do {
                try spool.append(evt)
                DispatchQueue.main.async { [weak self] in self?.drainPendingQueueAsync() }
            } catch FocusSpool.Failure.invalidPayload {
                DispatchQueue.main.async { [weak self] in self?.onSpoolStatus(.invalidPayload) }
            } catch {
                DispatchQueue.main.async { [weak self] in self?.setSpoolBlocked(true) }
            }
        }
    }

    private func setSpoolBlocked(_ blocked: Bool) {
        if blocked { resetActiveSessionState() }
        if blocked || spoolBlocked != blocked { onSpoolStatus(blocked ? .blocked : .restored) }
        spoolBlocked = blocked
    }

    private func drainPendingQueueAsync() {
        guard isRunning, !isDrainingQueue, spoolBlocked || !isTrackingInactive else { return }
        isDrainingQueue = true
        if !pendingQueue.isEmpty && !spoolBlocked {
            sendPendingBatch()
            return
        }
        spoolQueue.async { [weak self, spool] in
            let rows = try? spool.head()
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                self.setSpoolBlocked(rows == nil)
                self.pendingQueue = rows ?? []
                self.sendPendingBatch()
            }
        }
    }

    private func sendPendingBatch() {
        // A legacy engine cannot acknowledge device-bound events. Limit each
        // delivery attempt without evicting unacknowledged records on disk.
        let snapshot = pendingQueue.prefix(200)
        guard isRunning, !isTrackingInactive, let maxSentSeq = snapshot.last?.seq else {
            isDrainingQueue = false
            return
        }
        let batch = snapshot.map(\.payload).filter(Self.canReplay)
        let eng = engine
        let onIngested = onEventsIngested
        Task { [weak self] in
            let stats = await eng.ingestBatchWithStats(batch, chunkSize: 50)
            await self?.finishDrain(maxSentSeq: maxSentSeq, stats: stats, onIngested: onIngested)
        }
    }

    @MainActor
    private func finishDrain(
        maxSentSeq: Int64,
        stats: BatchIngestStats,
        onIngested: @escaping @MainActor (Int) -> Void
    ) {
        guard stats.ok else {
            isDrainingQueue = false
            return
        }
        if stats.created > 0 { onIngested(stats.created) }
        saveAcknowledgement(through: maxSentSeq) { [weak self] saved in
            guard let self else { return }
            self.isDrainingQueue = false
            self.setSpoolBlocked(!saved)
            guard saved else { return }
            self.pendingQueue.removeAll { $0.seq <= maxSentSeq }
            self.drainPendingQueueAsync()
        }
    }

    private func saveAcknowledgement(
        through maxSentSeq: Int64,
        completion: @escaping @MainActor @Sendable (Bool) -> Void
    ) {
        spoolQueue.async { [spool] in
            let saved = (try? spool.acknowledge(through: maxSentSeq)) != nil
            DispatchQueue.main.async { completion(saved) }
        }
    }

    // Apply current exclusions before retrying older queued payloads. Never upgrade them.
    static func canReplay(_ payload: [String: Any]) -> Bool {
        guard (payload["source"] as? String) == "window",
              (payload["kind"] as? String) == "window_focus",
              let privacy = payload["privacy"] as? [String: Any],
              privacy["tier"] as? String == "shareable",
              let context = payload["context"] as? [String: Any],
              let app = context["app_name"] as? String, !app.isEmpty,
              let bundle = context["app_bundle"] as? String,
              let title = context["window_title"] as? String else { return false }
        guard !isBlockedWindow(appName: app, bundleID: bundle, windowTitle: title) else { return false }
        if privacy["device_bound"] != nil || privacy["locked"] != nil {
            return EngineHealth.reportsDeviceBoundSupport(privacy["device_bound"])
                && EngineHealth.reportsDeviceBoundSupport(privacy["locked"])
        }
        // Preserve the original audience of previously permitted ordinary events.
        return !legacyExcludedAppNames.contains(app.trimmingCharacters(in: .whitespacesAndNewlines).lowercased())
            && !legacyExcludedBundleIDs.contains(bundle.trimmingCharacters(in: .whitespacesAndNewlines).lowercased())
    }

}
