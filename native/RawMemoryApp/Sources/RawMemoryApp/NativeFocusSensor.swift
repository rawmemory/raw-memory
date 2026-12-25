import AppKit
import ApplicationServices
import CoreGraphics
import Foundation

/// 0ms Event-Driven Focus for Agent sensor powered by `NSWorkspace.didActivateApplicationNotification`.
/// Includes HID idle-aware AFK truncation, display/system sleep gating, macOS system overlay daemon
/// filtering, privacy-pause segment truncation, and a disk-backed offline spool queue so transient
/// backend disconnects or app shutdown never drop valid focus intervals.
final class NativeFocusSensor {
    private struct SanitizedAXDocument {
        let documentPath: String
        let documentName: String
        let documentExt: String
    }

    private struct QueuedFocusEvent {
        let seq: UInt64
        let payload: [String: Any]
    }

    private let engine: EngineManager
    private let isPaused: () -> Bool
    private let onEventsIngested: (Int) -> Void
    private let axQueue = DispatchQueue(label: "app.rawmemory.desktop.focus-ax", qos: .utility)

    private var observer: NSObjectProtocol?
    private var heartbeatTimer: Timer?
    private var isSystemSleeping: Bool = false
    private var activeAppName: String = ""
    private var activeBundleID: String = ""
    private var activeWindowTitle: String = ""
    private var activeDocumentPath: String = ""
    private var activeDocumentName: String = ""
    private var activeDocumentExt: String = ""
    private var activeAccessibilityTrusted: Bool = AXIsProcessTrusted()
    private var sessionStartMs: Int64 = 0
    private var sessionGeneration: UInt64 = 0
    private var nextQueueSeq: UInt64 = 1
    private var pendingQueue: [QueuedFocusEvent] = []
    private var isDrainingQueue: Bool = false

    private var spoolFileURL: URL {
        engine.dataDir.appendingPathComponent("logs/focus_pending_queue.json")
    }

    private static let heartbeatIntervalSec: TimeInterval = 30.0
    private static let idleThresholdSec: TimeInterval = 180.0
    private static let maxSliceDurationMs: Int64 = 300_000
    private static let maxUnbrokenSliceMs: Int64 = 900_000
    private static let axMessagingTimeoutSec: Float = 0.5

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
    ]
    // Shift-left single-layer gate (REC-319): match sensitive email/SMS/banking/wallet apps
    // precisely by bundle ID or exact app name — never via a broad `"chat"` substring that
    // quarantined everyday AI assistants and desktop collaboration apps into `local_only`.
    private static let sensitiveWindowBundleIDs: Set<String> = [
        "com.apple.mail",
        "com.microsoft.outlook",
        "com.apple.mobilesms",
        "com.apple.wallet",
        "com.readdle.smartemail-macos",
        "com.freron.mailmate",
        "com.postbox-inc.postbox",
        "org.mozilla.thunderbird",
    ]
    private static let sensitiveWindowExactNames: Set<String> = [
        "mail", "apple mail", "microsoft outlook", "outlook", "messages", "wallet",
    ]
    private static let sensitiveWindowTokens = [
        "banking", "mobilebank", "ledger live", "trezor", "metamask",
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

    init(
        engine: EngineManager,
        isPaused: @escaping () -> Bool,
        onEventsIngested: @escaping (Int) -> Void
    ) {
        self.engine = engine
        self.isPaused = isPaused
        self.onEventsIngested = onEventsIngested
        loadSpoolFromDisk()
    }

    private static func systemIdleSeconds() -> TimeInterval {
        guard let anyInput = CGEventType(rawValue: UInt32.max) else { return 0 }
        let idle = CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: anyInput)
        return (idle.isFinite && idle >= 0) ? idle : 0
    }

    private static func isBlockedWindow(appName: String, bundleID: String, windowTitle: String) -> Bool {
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
    }

    private static func isSensitiveWindowApp(appName: String, bundleID: String) -> Bool {
        let exactName = appName.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let exactBundle = bundleID.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if sensitiveWindowExactNames.contains(exactName) || sensitiveWindowBundleIDs.contains(exactBundle) {
            return true
        }
        let appLow = "\(exactName) \(exactBundle)"
        return sensitiveWindowTokens.contains(where: { appLow.contains($0) })
    }

    private static func hasControlChars(_ value: String) -> Bool {
        value.unicodeScalars.contains { $0.value < 32 || $0.value == 127 }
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

    private static func sanitizeAXDocument(_ raw: String?) -> SanitizedAXDocument? {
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
            guard let cleanURL = comps.string else { return nil }
            let pathSegs = comps.path.split(separator: "/").map { String($0) }
            for seg in pathSegs where hasControlChars(seg) || isSensitiveDocumentName(seg) {
                return nil
            }
            let docName = pathSegs.last ?? host
            var ext = ""
            if let dotIdx = docName.lastIndex(of: "."), dotIdx != docName.startIndex {
                let cand = String(docName[docName.index(after: dotIdx)...]).lowercased()
                if cand.count >= 1, cand.count <= 16, cand.allSatisfy({ $0.isASCII && ($0.isLetter || $0.isNumber) }) {
                    ext = cand
                }
            }
            return SanitizedAXDocument(
                documentPath: String(cleanURL.prefix(320)),
                documentName: String(docName.prefix(160)),
                documentExt: ext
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
        let segs = normalized.split(separator: "/").map { String($0).trimmingCharacters(in: .whitespacesAndNewlines) }.filter { !$0.isEmpty }
        guard let filename = segs.last else { return nil }
        if segs.contains(where: { sensitiveDocSegments.contains($0.lowercased()) }) {
            return nil
        }
        if isSensitiveDocumentName(filename) {
            return nil
        }
        var ext = ""
        if let dotIdx = filename.lastIndex(of: "."), dotIdx != filename.startIndex {
            let cand = String(filename[filename.index(after: dotIdx)...]).lowercased()
            if cand.count >= 1, cand.count <= 16, cand.allSatisfy({ $0.isASCII && ($0.isLetter || $0.isNumber) }) {
                ext = cand
            }
        }
        return SanitizedAXDocument(
            documentPath: String(normalized.prefix(320)),
            documentName: String(filename.prefix(160)),
            documentExt: ext
        )
    }

    private func beginSession(for app: NSRunningApplication, startMs: Int64) {
        sessionGeneration &+= 1
        let gen = sessionGeneration
        let pid = app.processIdentifier
        let trustedNow = AXIsProcessTrusted()

        activeAppName = app.localizedName ?? ""
        activeBundleID = app.bundleIdentifier ?? ""
        activeWindowTitle = ""
        activeDocumentPath = ""
        activeDocumentName = ""
        activeDocumentExt = ""
        activeAccessibilityTrusted = trustedNow
        sessionStartMs = startMs

        guard trustedNow, pid > 0 else { return }
        axQueue.async { [weak self] in
            let meta = Self.readFrontWindowMetadataOffMain(pid: pid)
            DispatchQueue.main.async { [weak self] in
                guard let self, self.sessionGeneration == gen else { return }
                self.activeAccessibilityTrusted = meta.accessibilityTrusted
                self.activeWindowTitle = meta.title
                self.activeDocumentPath = meta.document?.documentPath ?? ""
                self.activeDocumentName = meta.document?.documentName ?? ""
                self.activeDocumentExt = meta.document?.documentExt ?? ""
            }
        }
    }

    private static func readFrontWindowMetadataOffMain(
        pid: pid_t
    ) -> (title: String, document: SanitizedAXDocument?, accessibilityTrusted: Bool) {
        let trusted = AXIsProcessTrusted()
        guard trusted, pid > 0 else { return ("", nil, trusted) }
        let appElem = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(appElem, axMessagingTimeoutSec)
        var winRef: CFTypeRef?
        guard AXUIElementCopyAttributeValue(appElem, kAXFocusedWindowAttribute as CFString, &winRef) == .success,
              let win = winRef,
              CFGetTypeID(win) == AXUIElementGetTypeID()
        else { return ("", nil, trusted) }
        let axWin = unsafeBitCast(win, to: AXUIElement.self)
        AXUIElementSetMessagingTimeout(axWin, axMessagingTimeoutSec)

        var titleRef: CFTypeRef?
        let title: String
        if AXUIElementCopyAttributeValue(axWin, kAXTitleAttribute as CFString, &titleRef) == .success {
            title = (titleRef as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        } else {
            title = ""
        }

        var docRef: CFTypeRef?
        let sanitizedDoc: SanitizedAXDocument?
        if AXUIElementCopyAttributeValue(axWin, kAXDocumentAttribute as CFString, &docRef) == .success,
           let rawDoc = docRef as? String
        {
            sanitizedDoc = sanitizeAXDocument(rawDoc)
        } else {
            sanitizedDoc = nil
        }
        return (title, sanitizedDoc, trusted)
    }

    func start() {
        stop()
        if !isPaused(), !isSystemSleeping, Self.systemIdleSeconds() < Self.idleThresholdSec,
           let front = NSWorkspace.shared.frontmostApplication
        {
            handleActivation(front)
        }
        observer = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didActivateApplicationNotification,
            object: nil,
            queue: .main
        ) { [weak self] note in
            guard let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication else { return }
            self?.handleActivation(app)
        }
        // Poll HID idle state every 30s so AFK/overnight stretches stop cleanly at the last real input
        // while continuous active sessions still flush every 5 minutes without requiring an app switch.
        heartbeatTimer = Timer.scheduledTimer(withTimeInterval: Self.heartbeatIntervalSec, repeats: true) { [weak self] _ in
            self?.handleHeartbeatTick()
        }
        drainPendingQueueAsync()
    }

    /// Immediately truncate active tracking when entering privacy pause, and reset start time on resume
    /// so paused intervals are never folded into post-resume focus time.
    func onPrivacyPauseChanged(paused: Bool) {
        if paused {
            let idleSec = Self.systemIdleSeconds()
            let nowMs = Int64(Date().timeIntervalSince1970 * 1000.0)
            let effectiveEndMs: Int64? = idleSec >= 5.0 ? (nowMs - Int64(idleSec * 1000.0)) : nil
            flushCurrentSession(keepOpen: false, allowWhilePaused: true, customEndMs: effectiveEndMs)
            sessionGeneration &+= 1
            sessionStartMs = 0
        } else {
            if !isSystemSleeping, Self.systemIdleSeconds() < Self.idleThresholdSec,
               let front = NSWorkspace.shared.frontmostApplication
            {
                beginSession(for: front, startMs: Int64(Date().timeIntervalSince1970 * 1000.0))
            } else {
                sessionGeneration &+= 1
                sessionStartMs = 0
            }
            drainPendingQueueAsync()
        }
    }

    /// Suspend focus recording across display/system sleep so overnight idle or dark-wake cycles
    /// never emit bogus focus slices.
    func onSystemSleepChanged(sleeping: Bool) {
        if sleeping {
            isSystemSleeping = true
            let idleSec = Self.systemIdleSeconds()
            let nowMs = Int64(Date().timeIntervalSince1970 * 1000.0)
            let effectiveEndMs: Int64? = idleSec >= 5.0 ? (nowMs - Int64(idleSec * 1000.0)) : nil
            flushCurrentSession(keepOpen: false, allowWhilePaused: true, customEndMs: effectiveEndMs)
            sessionGeneration &+= 1
            sessionStartMs = 0
        } else {
            isSystemSleeping = false
            if !isPaused(), Self.systemIdleSeconds() < Self.idleThresholdSec,
               let front = NSWorkspace.shared.frontmostApplication
            {
                beginSession(for: front, startMs: Int64(Date().timeIntervalSince1970 * 1000.0))
            } else {
                // Dark wake / Power Nap while still idle: keep closed until real input returns.
                sessionGeneration &+= 1
                sessionStartMs = 0
            }
            drainPendingQueueAsync()
        }
    }

    func stop() {
        if let obs = observer {
            NSWorkspace.shared.notificationCenter.removeObserver(obs)
            observer = nil
        }
        heartbeatTimer?.invalidate()
        heartbeatTimer = nil
        sessionGeneration &+= 1
        let idleSec = Self.systemIdleSeconds()
        let nowMs = Int64(Date().timeIntervalSince1970 * 1000.0)
        let effectiveEndMs: Int64? = idleSec >= 5.0 ? (nowMs - Int64(idleSec * 1000.0)) : nil
        if let evt = buildCurrentSessionEvent(keepOpen: false, allowWhilePaused: false, customEndMs: effectiveEndMs) {
            enqueueEvent(evt)
        }
        saveSpoolToDisk()
    }

    private func handleHeartbeatTick() {
        if isPaused() || isSystemSleeping {
            sessionGeneration &+= 1
            sessionStartMs = 0
            return
        }
        let nowMs = Int64(Date().timeIntervalSince1970 * 1000.0)
        let idleSec = Self.systemIdleSeconds()
        if idleSec >= Self.idleThresholdSec {
            if sessionStartMs > 0 {
                let effectiveEndMs = nowMs - Int64(idleSec * 1000.0)
                flushCurrentSession(keepOpen: false, customEndMs: effectiveEndMs)
                sessionGeneration &+= 1
                sessionStartMs = 0
            }
            return
        }
        if sessionStartMs == 0 {
            if let front = NSWorkspace.shared.frontmostApplication {
                beginSession(for: front, startMs: nowMs - Int64(min(idleSec, Self.heartbeatIntervalSec) * 1000.0))
            }
            drainPendingQueueAsync()
            return
        }
        if nowMs - sessionStartMs >= Self.maxSliceDurationMs {
            flushCurrentSession(keepOpen: true)
        }
    }

    private func handleActivation(_ app: NSRunningApplication) {
        let nowMs = Int64(Date().timeIntervalSince1970 * 1000.0)
        let idleSec = Self.systemIdleSeconds()
        let effectiveEndMs: Int64? = idleSec >= 5.0 ? (nowMs - Int64(idleSec * 1000.0)) : nil
        flushCurrentSession(keepOpen: false, customEndMs: effectiveEndMs)

        if isPaused() || isSystemSleeping || idleSec >= Self.idleThresholdSec {
            sessionGeneration &+= 1
            sessionStartMs = 0
            return
        }

        beginSession(for: app, startMs: nowMs)
    }

    private func buildCurrentSessionEvent(
        keepOpen: Bool,
        allowWhilePaused: Bool,
        customEndMs: Int64? = nil
    ) -> [String: Any]? {
        if !allowWhilePaused && (isPaused() || isSystemSleeping) {
            sessionStartMs = 0
            return nil
        }
        guard !activeAppName.isEmpty, sessionStartMs > 0 else { return nil }
        let nowMs = Int64(Date().timeIntervalSince1970 * 1000.0)
        let endMs = customEndMs ?? nowMs
        let dwellMs = endMs - sessionStartMs
        guard dwellMs >= 10_000, dwellMs <= Self.maxUnbrokenSliceMs else {
            if !keepOpen || dwellMs > Self.maxUnbrokenSliceMs {
                sessionStartMs = 0
            }
            return nil
        }

        if Self.isBlockedWindow(appName: activeAppName, bundleID: activeBundleID, windowTitle: activeWindowTitle) {
            sessionStartMs = keepOpen ? endMs : 0
            return nil
        }

        let isSensitiveApp = Self.isSensitiveWindowApp(appName: activeAppName, bundleID: activeBundleID)
        let dwellSec = (Double(dwellMs) / 1000.0 * 10.0).rounded() / 10.0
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
        let attention = min(1.0, ((0.3 + min(Double(dwellMs), 600_000.0) / 800_000.0) * 1000.0).rounded() / 1000.0)
        let docSuffix = (!docLabel.isEmpty && !activeWindowTitle.contains(docLabel)) ? " · doc=\(docLabel)" : ""

        var context: [String: Any] = [
            "app_name": activeAppName,
            "app_bundle": activeBundleID,
            "window_title": String(activeWindowTitle.prefix(240)),
            "dwell_ms": dwellMs,
            "active_dwell_ms": dwellMs,
            "wall_dwell_ms": dwellMs,
            "capture_backend": "macos_app_workspace",
            "accessibility_trusted": activeAccessibilityTrusted,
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

        let event: [String: Any] = [
            "source": "window",
            "kind": "window_focus",
            "t_start": sessionStartMs,
            "t_end": endMs,
            "actor": "self",
            "device_id": EngineManager.defaultDeviceID(),
            "attention": attention,
            "content": [
                "title": String(title.prefix(240)),
                "text": "[\(activeAppName)] \(activeWindowTitle)\(docSuffix) (focus \(dwellSec)s)".trimmingCharacters(in: .whitespaces),
                "summary": "Focused \(activeAppName) for \(dwellSec)s",
            ],
            "context": context,
            "provenance": [
                "connector": "focus-for-agent/macos-app",
                "source_id": sourceID,
                "locator": "window://\(activeBundleID.isEmpty ? activeAppName : activeBundleID)#\(sessionStartMs)",
            ],
            "privacy": [
                "tier": isSensitiveApp ? "local_only" : "shareable",
                "pii_tags": isSensitiveApp ? ["sensitive_app"] : [],
            ],
        ]

        sessionStartMs = keepOpen ? endMs : 0
        return event
    }

    private func flushCurrentSession(keepOpen: Bool, allowWhilePaused: Bool = false, customEndMs: Int64? = nil) {
        if let evt = buildCurrentSessionEvent(
            keepOpen: keepOpen,
            allowWhilePaused: allowWhilePaused,
            customEndMs: customEndMs
        ) {
            enqueueEvent(evt)
            saveSpoolToDisk()
            drainPendingQueueAsync()
        } else if !isPaused() && !pendingQueue.isEmpty {
            drainPendingQueueAsync()
        }
    }

    private func enqueueEvent(_ evt: [String: Any]) {
        let seq = nextQueueSeq
        nextQueueSeq &+= 1
        pendingQueue.append(QueuedFocusEvent(seq: seq, payload: evt))
        if pendingQueue.count > 200 {
            pendingQueue.removeFirst(pendingQueue.count - 200)
        }
    }

    private func drainPendingQueueAsync() {
        guard !isDrainingQueue, !pendingQueue.isEmpty else { return }
        isDrainingQueue = true
        let snapshot = pendingQueue
        guard let maxSentSeq = snapshot.last?.seq else {
            isDrainingQueue = false
            return
        }
        let batch = snapshot.map(\.payload)
        let eng = engine
        let onIngested = onEventsIngested
        Task { [weak self] in
            let stats = await eng.ingestBatchWithStats(batch, chunkSize: 50)
            await self?.finishDrain(maxSentSeq: maxSentSeq, stats: stats, onIngested: onIngested)
        }
    }

    @MainActor
    private func finishDrain(
        maxSentSeq: UInt64,
        stats: BatchIngestStats,
        onIngested: @escaping @MainActor (Int) -> Void
    ) {
        isDrainingQueue = false
        if stats.ok {
            pendingQueue.removeAll { $0.seq <= maxSentSeq }
            saveSpoolToDisk()
            if stats.created > 0 {
                onIngested(stats.created)
            }
            if !pendingQueue.isEmpty && !isPaused() {
                drainPendingQueueAsync()
            }
        }
    }

    private func loadSpoolFromDisk() {
        guard FileManager.default.fileExists(atPath: spoolFileURL.path),
              let data = try? Data(contentsOf: spoolFileURL),
              let arr = try? JSONSerialization.jsonObject(with: data) as? [[String: Any]]
        else { return }
        pendingQueue = Array(arr.suffix(200)).map { payload in
            let seq = nextQueueSeq
            nextQueueSeq &+= 1
            return QueuedFocusEvent(seq: seq, payload: payload)
        }
    }

    private func saveSpoolToDisk() {
        let dir = spoolFileURL.deletingLastPathComponent()
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        if pendingQueue.isEmpty {
            try? FileManager.default.removeItem(at: spoolFileURL)
            return
        }
        let rawPayloads = pendingQueue.map(\.payload)
        guard let data = try? JSONSerialization.data(withJSONObject: rawPayloads) else { return }
        try? data.write(to: spoolFileURL, options: .atomic)
    }
}
