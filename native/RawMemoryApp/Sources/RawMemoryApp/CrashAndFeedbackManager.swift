import AppKit
import Darwin
import Foundation
import SwiftUI

/// Captures macOS native crashes / WebView terminations into `<dataDir>/logs/ai_diagnostics.jsonl`
/// and provides a zero-dependency offline scrubbed diagnostics & direct feedback sheet when `:8765` is down.
final class CrashAndFeedbackManager {
    static let shared = CrashAndFeedbackManager()

    private let lock = NSLock()
    private let logWriteLock = NSLock()
    static let maxDiagnosticsLogBytes: UInt64 = 2 * 1024 * 1024
    private var dataDir: URL = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent(".local/share/context-hub-v2", isDirectory: true)
    private var workbenchPort: Int = 8765
    private var installed = false
    private lazy var loopbackSession: URLSession = {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.connectionProxyDictionary = [:]
        cfg.timeoutIntervalForRequest = 2.5
        cfg.timeoutIntervalForResource = 3.0
        return URLSession(configuration: cfg)
    }()

    private init() {}

    func install(dataDir: URL, port: Int = 8765) {
        lock.lock()
        self.dataDir = dataDir
        self.workbenchPort = port
        let shouldInstall = !installed
        installed = true
        lock.unlock()

        guard shouldInstall else { return }
        NSSetUncaughtExceptionHandler { exception in
            let frames = exception.callStackSymbols.prefix(20).map { String($0) }
            CrashAndFeedbackManager.shared.recordEvent(
                event: "uncaught_nsexception",
                severity: "error",
                detail: "\(exception.name.rawValue): \(exception.reason ?? "")",
                frames: frames
            )
        }
    }

    func recordEvent(
        event: String,
        severity: String = "error",
        detail: String,
        frames: [String] = [],
        route: String = "",
        errorType: String = "",
        critical: Bool = false
    ) {
        lock.lock()
        let root = dataDir
        lock.unlock()

        let now = Date()
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]

        var rec: [String: Any] = [
            "ts": formatter.string(from: now),
            "ts_ms": Int64(now.timeIntervalSince1970 * 1000.0),
            "ver": appVersionString(),
            "comp": "macos_app",
            "ev": Self.scrubText(event, maxLen: 48),
            "sev": severity,
            "sig": "macos_app|\(Self.scrubText(event, maxLen: 60))",
            "detail": Self.scrubText(detail, maxLen: 400),
        ]
        if !route.isEmpty {
            rec["path"] = Self.scrubText(route, maxLen: 120)
        }
        if !errorType.isEmpty {
            rec["exc"] = Self.scrubText(errorType, maxLen: 64)
        }
        if critical {
            rec["crit"] = true
        }
        if !frames.isEmpty {
            rec["frames"] = frames.prefix(20).map { Self.scrubText($0, maxLen: 220) }
        }
        guard let data = try? JSONSerialization.data(withJSONObject: rec, options: []),
              var line = String(data: data, encoding: .utf8)
        else { return }
        line.append("\n")
        guard let bytes = line.data(using: .utf8) else { return }

        logWriteLock.lock()
        defer { logWriteLock.unlock() }
        _ = Self.appendDiagnosticsBytes(bytes, in: root, maxBytes: Self.maxDiagnosticsLogBytes)
    }

    /// Securely append one JSONL record to `<dataDir>/logs/ai_diagnostics.jsonl` with:
    /// - `logs/` created at `0o700` and verified as a real non-symlink directory (`lstat` `S_IFDIR`),
    /// - bounded rotation to `ai_diagnostics.jsonl.1` (`0o600`) at `maxBytes` (default 2 MiB),
    /// - atomic `open(..., O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW | O_NONBLOCK, 0o600)` +
    ///   `fstat` `S_IFREG` verification (zero permission race; refuses symlinks and FIFOs).
    @discardableResult
    static func appendDiagnosticsBytes(
        _ bytes: Data,
        in root: URL,
        maxBytes: UInt64 = maxDiagnosticsLogBytes
    ) -> Bool {
        let logsDir = root.appendingPathComponent("logs", isDirectory: true)
        var dirStat = stat()
        if Darwin.lstat(logsDir.path, &dirStat) == 0 {
            guard (dirStat.st_mode & S_IFMT) == S_IFDIR else { return false }
        } else if errno == ENOENT {
            do {
                try FileManager.default.createDirectory(
                    at: logsDir,
                    withIntermediateDirectories: true,
                    attributes: [.posixPermissions: 0o700]
                )
            } catch {
                return false
            }
            var createdStat = stat()
            guard Darwin.lstat(logsDir.path, &createdStat) == 0,
                  (createdStat.st_mode & S_IFMT) == S_IFDIR
            else {
                return false
            }
            _ = Darwin.chmod(logsDir.path, mode_t(0o700))
        } else {
            return false
        }

        let logFile = logsDir.appendingPathComponent("ai_diagnostics.jsonl")
        let rotatedFile = logsDir.appendingPathComponent("ai_diagnostics.jsonl.1")

        var existingStat = stat()
        if Darwin.lstat(logFile.path, &existingStat) == 0 {
            guard (existingStat.st_mode & S_IFMT) == S_IFREG else { return false }
            let currentSize = existingStat.st_size > 0 ? UInt64(existingStat.st_size) : 0
            let incomingSize = UInt64(bytes.count)
            if maxBytes > 0 && (currentSize >= maxBytes || (currentSize > 0 && currentSize + incomingSize > maxBytes)) {
                var rotStat = stat()
                if Darwin.lstat(rotatedFile.path, &rotStat) == 0,
                   (rotStat.st_mode & S_IFMT) != S_IFREG
                {
                    return false
                }
                if Darwin.rename(logFile.path, rotatedFile.path) == 0 {
                    _ = Darwin.chmod(rotatedFile.path, mode_t(0o600))
                }
            }
        } else if errno != ENOENT {
            return false
        }

        let fd = Darwin.open(
            logFile.path,
            O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW | O_NONBLOCK,
            mode_t(0o600)
        )
        guard fd >= 0 else { return false }
        defer { Darwin.close(fd) }

        var openStat = stat()
        guard Darwin.fstat(fd, &openStat) == 0,
              (openStat.st_mode & S_IFMT) == S_IFREG
        else {
            return false
        }
        _ = Darwin.fchmod(fd, mode_t(0o600))

        return bytes.withUnsafeBytes { rawBuf in
            guard let base = rawBuf.baseAddress else { return bytes.isEmpty }
            var offset = 0
            let total = rawBuf.count
            while offset < total {
                let n = Darwin.write(fd, base.advanced(by: offset), total - offset)
                if n > 0 {
                    offset += n
                } else if n < 0 && errno == EINTR {
                    continue
                } else {
                    return false
                }
            }
            return true
        }
    }

    /// Fail-closed local check mirroring Python's `telemetry_config.json` & DNT env vars.
    func isAutoErrorTelemetryOptedIn() -> Bool {
        let env = ProcessInfo.processInfo.environment
        for key in ["DO_NOT_TRACK", "RAWMEMORY_TELEMETRY_DISABLED"] {
            let v = (env[key] ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            if v == "1" || v == "true" || v == "yes" || v == "on" {
                return false
            }
        }
        lock.lock()
        let root = dataDir
        lock.unlock()

        let cfgURL = root.appendingPathComponent("telemetry_config.json")
        guard let raw = try? Data(contentsOf: cfgURL),
              let obj = try? JSONSerialization.jsonObject(with: raw) as? [String: Any]
        else {
            return false
        }
        guard (obj["enabled"] as? Bool) == true else {
            return false
        }
        if let autoErr = obj["auto_error_reports"] as? Bool {
            return autoErr
        }
        return true
    }

    /// Fire-and-forget loopback handoff into `/api/v1/telemetry/client-error` ONLY when explicitly opted in.
    /// Zero blocking, zero PII, zero proxy interference.
    func reportNativeErrorToLocalTelemetry(
        event: String,
        severity: String = "critical",
        errorType: String,
        message: String,
        route: String = "native/app",
        frames: [String] = [],
        alreadyRecorded: Bool = false
    ) {
        guard isAutoErrorTelemetryOptedIn() else { return }
        lock.lock()
        let port = workbenchPort
        lock.unlock()

        let cleanEvent = Self.scrubText(event, maxLen: 48)
        let cleanType = Self.scrubText(errorType, maxLen: 64)
        let cleanMsg = Self.scrubText(message, maxLen: 300)
        let cleanRoute = Self.scrubText(route, maxLen: 120)
        let cleanStack = frames.prefix(20)
            .map { Self.scrubText($0, maxLen: 200) }
            .filter { !$0.isEmpty }
            .joined(separator: "\n")
        let boundedStack = cleanStack.count > 2400 ? String(cleanStack.prefix(2399)) + "…" : cleanStack

        let payload: [String: Any] = [
            "component": "native",
            "event": cleanEvent.isEmpty ? "macos_crash" : cleanEvent,
            "severity": (severity == "critical") ? "critical" : "error",
            "error_type": cleanType.isEmpty ? "MacOSCrash" : cleanType,
            "message": cleanMsg.isEmpty ? "Native runtime error" : cleanMsg,
            "route": cleanRoute.isEmpty ? "native/app" : cleanRoute,
            "stack": boundedStack,
            "already_recorded": alreadyRecorded,
        ]
        guard let url = URL(string: "http://127.0.0.1:\(port)/api/v1/telemetry/client-error"),
              let body = try? JSONSerialization.data(withJSONObject: payload)
        else { return }

        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = 2.5
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = body

        let session = self.loopbackSession
        Task.detached(priority: .utility) {
            _ = try? await session.data(for: req)
        }
    }

    func appVersionString() -> String {
        let short = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "0.5.0"
        let build = Bundle.main.object(forInfoDictionaryKey: "CFBundleVersion") as? String ?? ""
        return build.isEmpty ? short : "\(short) (\(build))"
    }

    static let maxDiagnosticTailBytes: UInt64 = 64 * 1024

    private static let scrubRegexes: [(NSRegularExpression, String)] = {
        let defs: [(String, String)] = [
            (#"/Users/[^/\s"':,;)\]]+"#, "/Users/<USER>"),
            (#"/home/[^/\s"':,;)\]]+"#, "/home/<USER>"),
            (#"[A-Za-z]:\\Users\\[^\\\s"':,;)\]]+"#, #"C:\Users\<USER>"#),
            (#"(?i)((?:proxy[-_])?authorization["']?[ \t]*[:=][ \t]*["']?bearer[ \t]+)[^\s"',;}\]]+"#, "$1<REDACTED_TOKEN>"),
            (#"(?i)((?:proxy[-_])?authorization["']?[ \t]*[:=][ \t]*["']?basic[ \t]+)[^\s"',;}\]]+"#, "$1<REDACTED_TOKEN>"),
            (#"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"#, "<EMAIL>"),
            (#"\b(?:(?:sk|pk|rk|ak)[-_][A-Za-z0-9_-]{12,}|(?:ghp|gho|ghu|ghs|ghr|github_pat|xoxb|xoxp|xoxa|xoxr|AIza|lin_api)[A-Za-z0-9_-]{10,})\b"#, "<REDACTED_TOKEN>"),
            (#"(?i)(\bbearer[ \t]+)(?!(?:token|auth|header)\b)[A-Za-z0-9._~+/=-]{10,}"#, "$1<REDACTED_TOKEN>"),
            (#"(?i)((?:["']?\b(?:password|passphrase|passcode|secret|api[_-]?key|x[_-]?api[_-]?key|access[_-]?token|refresh[_-]?token|grant[_-]?token|extension[_-]?token|auth[_-]?token|cookie)\b["']?\s*[:=]\s*|["']\btoken\b["']\s*[:=]\s*|\btoken\s*=\s*))(?!<REDACTED(?:_TOKEN)?>)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s"',;&}\]]+)"#, "$1<REDACTED>"),
            (#"\b(?!127\.0\.0\.1\b)(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b"#, "<IP>"),
        ]
        return defs.compactMap { pat, rep in
            guard let rx = try? NSRegularExpression(pattern: pat) else { return nil }
            return (rx, rep)
        }
    }()

    private static let pemBeginPrefixBytes: [UInt8] = Array("-----begin ".utf8)
    private static let pemEndPrefixBytes: [UInt8] = Array("-----end ".utf8)
    private static let pemDashesBytes: [UInt8] = Array("-----".utf8)
    private static let pemRedactedMarkerBytes: [UInt8] = Array("<REDACTED_PRIVATE_KEY>".utf8)
    private static let pemKeyWordBytes: [UInt8] = Array("key".utf8)
    private static let pemPrivateWordBytes: [UInt8] = Array("private".utf8)
    private static let pemSecretWordBytes: [UInt8] = Array("secret".utf8)

    @inline(__always)
    private static func asciiLower(_ b: UInt8) -> UInt8 {
        (b >= 0x41 && b <= 0x5A) ? (b + 32) : b
    }

    private static func matchesASCIIPrefix(_ bytes: [UInt8], at index: Int, lowerPrefix: [UInt8]) -> Bool {
        let end = index + lowerPrefix.count
        guard end <= bytes.count else { return false }
        for offset in 0..<lowerPrefix.count {
            if asciiLower(bytes[index + offset]) != lowerPrefix[offset] {
                return false
            }
        }
        return true
    }

    private static func sliceContainsASCIIWord(
        _ bytes: [UInt8],
        start: Int,
        end: Int,
        lowerWord: [UInt8]
    ) -> Bool {
        let wordLen = lowerWord.count
        guard end - start >= wordLen else { return false }
        let lastStart = end - wordLen
        var pos = start
        while pos <= lastStart {
            if matchesASCIIPrefix(bytes, at: pos, lowerPrefix: lowerWord) {
                return true
            }
            pos += 1
        }
        return false
    }

    private static func isPrivateOrSecretKeyHeader(_ bytes: [UInt8], start: Int, end: Int) -> Bool {
        guard sliceContainsASCIIWord(bytes, start: start, end: end, lowerWord: pemKeyWordBytes) else {
            return false
        }
        return sliceContainsASCIIWord(bytes, start: start, end: end, lowerWord: pemPrivateWordBytes)
            || sliceContainsASCIIWord(bytes, start: start, end: end, lowerWord: pemSecretWordBytes)
    }

    /// Scans a bounded PEM/PGP header label (at most 80 bytes, single line) immediately following
    /// `-----BEGIN ` or `-----END `. Guaranteed O(1) time.
    private static func scanPemMarkerLabelBytes(
        _ bytes: [UInt8],
        from start: Int
    ) -> (labelEnd: Int, afterMarker: Int) {
        let limit = min(bytes.count, start + 80)
        var idx = start
        while idx < limit {
            let b = bytes[idx]
            if b == 0x0A || b == 0x0D {
                break
            }
            if b == 0x2D && matchesASCIIPrefix(bytes, at: idx, lowerPrefix: pemDashesBytes) {
                return (idx, idx + pemDashesBytes.count)
            }
            idx += 1
        }
        return (idx, idx)
    }

    /// Pure UTF-8 single-pass O(N) redactor for multi-line, single-line (including escaped `\n`),
    /// and truncated PEM/PGP private or secret key blocks (`-----BEGIN ... PRIVATE/SECRET KEY...`).
    /// Zero regex backtracking and zero Foundation NSString bridging (immune to ReDoS).
    static func redactPrivateKeyBlocks(_ input: String) -> String {
        guard input.utf8.count >= pemBeginPrefixBytes.count else {
            return input
        }
        let bytes = Array(input.utf8)
        let n = bytes.count
        var out: [UInt8] = []
        var copyStart = 0
        var i = 0
        var modified = false

        while i < n {
            if bytes[i] == 0x2D && matchesASCIIPrefix(bytes, at: i, lowerPrefix: pemBeginPrefixBytes) {
                let labelStart = i + pemBeginPrefixBytes.count
                let beginScan = scanPemMarkerLabelBytes(bytes, from: labelStart)
                if isPrivateOrSecretKeyHeader(bytes, start: labelStart, end: beginScan.labelEnd) {
                    if !modified {
                        out.reserveCapacity(n)
                        modified = true
                    }
                    if copyStart < i {
                        out.append(contentsOf: bytes[copyStart..<i])
                    }
                    out.append(contentsOf: pemRedactedMarkerBytes)

                    // Scan strictly forward for a matching `-----END ... PRIVATE/SECRET KEY...` marker.
                    var j = beginScan.afterMarker
                    var matchedEnd: Int? = nil
                    while j < n {
                        if bytes[j] == 0x2D && matchesASCIIPrefix(bytes, at: j, lowerPrefix: pemEndPrefixBytes) {
                            let endLabelStart = j + pemEndPrefixBytes.count
                            let endScan = scanPemMarkerLabelBytes(bytes, from: endLabelStart)
                            if isPrivateOrSecretKeyHeader(bytes, start: endLabelStart, end: endScan.labelEnd) {
                                matchedEnd = endScan.afterMarker
                                break
                            }
                            j = endLabelStart
                            continue
                        }
                        j += 1
                    }

                    if let endIdx = matchedEnd {
                        i = endIdx
                        copyStart = endIdx
                    } else {
                        // Truncated PEM/PGP private key without closing END marker: redact fail-closed to end.
                        copyStart = n
                        i = n
                    }
                    continue
                }
                i = labelStart
                continue
            }
            i += 1
        }

        guard modified else { return input }
        if copyStart < n {
            out.append(contentsOf: bytes[copyStart..<n])
        }
        return String(decoding: out, as: UTF8.self)
    }

    static func isSymbolicLink(_ url: URL) -> Bool {
        var st = stat()
        guard lstat(url.path, &st) == 0 else { return false }
        return (st.st_mode & S_IFMT) == S_IFLNK
    }

    static func isRegularNonSymlinkFile(_ url: URL) -> Bool {
        var st = stat()
        guard lstat(url.path, &st) == 0 else { return false }
        return (st.st_mode & S_IFMT) == S_IFREG
    }

    /// Atomically opens a regular non-symlink file with `O_NOFOLLOW | O_NONBLOCK` and reads at most
    /// the trailing `maxBytes` (default 64 KB) via `FileHandle`, dropping any split first line on seek.
    static func readTailBounded(at url: URL, maxBytes: UInt64 = maxDiagnosticTailBytes) -> String? {
        guard maxBytes > 0 else { return "" }
        let fd = open(url.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard fd >= 0 else { return nil }

        var st = stat()
        guard fstat(fd, &st) == 0, (st.st_mode & S_IFMT) == S_IFREG else {
            close(fd)
            return nil
        }

        let fh = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? fh.close() }

        let fileSize = UInt64(max(0, st.st_size))
        if fileSize == 0 {
            return ""
        }
        let startOffset: UInt64 = fileSize > maxBytes ? (fileSize - maxBytes) : 0
        let readCount = Int(min(fileSize - startOffset, maxBytes))
        do {
            try fh.seek(toOffset: startOffset)
            guard let data = try fh.read(upToCount: readCount) else { return nil }
            if startOffset > 0, let newlineIdx = data.firstIndex(of: 0x0A) {
                let nextIdx = data.index(after: newlineIdx)
                return String(decoding: data[nextIdx...], as: UTF8.self)
            }
            return String(decoding: data, as: UTF8.self)
        } catch {
            return nil
        }
    }

    static func scrubText(_ input: String, maxLen: Int = 500) -> String {
        var s = input.replacingOccurrences(of: "\r\n", with: "\n")
            .replacingOccurrences(of: "\r", with: "\n")
        s = redactPrivateKeyBlocks(s)
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        if home.count > 3 {
            s = s.replacingOccurrences(of: home, with: "/Users/<USER>")
        }
        let user = NSUserName()
        for (rx, rep) in scrubRegexes {
            let range = NSRange(s.startIndex..<s.endIndex, in: s)
            s = rx.stringByReplacingMatches(in: s, range: range, withTemplate: rep)
        }
        if user.count >= 3, let rx = try? NSRegularExpression(pattern: "(?i)(?<![A-Za-z0-9])\(NSRegularExpression.escapedPattern(for: user))(?![A-Za-z0-9])") {
            let range = NSRange(s.startIndex..<s.endIndex, in: s)
            s = rx.stringByReplacingMatches(in: s, range: range, withTemplate: "<USER>")
        }
        if maxLen > 0 && s.count > maxLen {
            return String(s.prefix(maxLen - 1)) + "…"
        }
        return s
    }

    func collectRecentCrashReports(maxReports: Int = 2) -> [[String: Any]] {
        let reportsDir = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Logs/DiagnosticReports", isDirectory: true)
        guard let urls = try? FileManager.default.contentsOfDirectory(
            at: reportsDir,
            includingPropertiesForKeys: [.contentModificationDateKey],
            options: [.skipsHiddenFiles]
        ) else {
            return []
        }
        let cutoff = Date().addingTimeInterval(-48 * 3600)
        let matching = urls.filter { u in
            guard u.pathExtension.lowercased() == "ips" else { return false }
            let low = u.lastPathComponent.lowercased()
            guard low.hasPrefix("rawmemory") || low.hasPrefix("raw memory") else { return false }
            let mdate = (try? u.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate) ?? .distantPast
            return mdate >= cutoff
        }.sorted { a, b in
            let da = (try? a.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate) ?? .distantPast
            let db = (try? b.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate) ?? .distantPast
            return da > db
        }

        var out: [[String: Any]] = []
        for url in matching.prefix(maxReports) {
            guard let raw = try? String(contentsOf: url, encoding: .utf8) else { continue }
            let lines = raw.prefix(512 * 1024).split(separator: "\n", maxSplits: 1, omittingEmptySubsequences: false)
            guard lines.count == 2,
                  let bodyData = String(lines[1]).data(using: .utf8),
                  let body = try? JSONSerialization.jsonObject(with: bodyData) as? [String: Any]
            else { continue }
            let header = (try? JSONSerialization.jsonObject(with: Data(String(lines[0]).utf8)) as? [String: Any]) ?? [:]
            let exc = body["exception"] as? [String: Any] ?? [:]
            let term = body["termination"] as? [String: Any] ?? [:]
            let usedImages = body["usedImages"] as? [[String: Any]] ?? []
            var frames: [String] = []
            if let faulting = body["faultingThread"] as? Int,
               let threads = body["threads"] as? [[String: Any]],
               faulting >= 0 && faulting < threads.count,
               let rawFrames = threads[faulting]["frames"] as? [[String: Any]] {
                for fr in rawFrames.prefix(16) {
                    var parts: [String] = []
                    if let idx = fr["imageIndex"] as? Int, idx >= 0 && idx < usedImages.count,
                       let imgName = usedImages[idx]["name"] as? String, !imgName.isEmpty {
                        parts.append(imgName)
                    }
                    if let sym = fr["symbol"] as? String, !sym.isEmpty {
                        parts.append(sym)
                    }
                    if let src = fr["sourceFile"] as? String, !src.isEmpty {
                        let lineNo = fr["sourceLine"] as? Int
                        parts.append(lineNo != nil ? "\(src):\(lineNo!)" : src)
                    }
                    if !parts.isEmpty {
                        frames.append(Self.scrubText(parts.joined(separator: " · "), maxLen: 200))
                    }
                }
            }
            out.append([
                "file": Self.scrubText(url.lastPathComponent, maxLen: 120),
                "timestamp": Self.scrubText((header["timestamp"] as? String) ?? (body["captureTime"] as? String) ?? "", maxLen: 48),
                "exception": Self.scrubText("\((exc["type"] as? String) ?? "") \((exc["signal"] as? String) ?? "")".trimmingCharacters(in: .whitespaces), maxLen: 120),
                "termination": Self.scrubText("\((term["namespace"] as? String) ?? "") \((term["indicator"] as? String) ?? "")".trimmingCharacters(in: .whitespaces), maxLen: 160),
                "frames": frames,
            ])
        }
        return out
    }

    func buildOfflineDiagnosticsText(engineHostMode: String, statusNote: String) -> String {
        lock.lock()
        let root = dataDir
        lock.unlock()

        func tailScrubbed(_ name: String, maxLines: Int = 24, maxLineLen: Int = 480) -> [String] {
            let logsDir = root.appendingPathComponent("logs", isDirectory: true)
            let candidates: [URL] = Self.isSymbolicLink(logsDir)
                ? [root.appendingPathComponent(name)]
                : [
                    logsDir.appendingPathComponent(name),
                    root.appendingPathComponent(name),
                ]
            guard let target = candidates.first(where: { Self.isRegularNonSymlinkFile($0) }),
                  let raw = Self.readTailBounded(at: target, maxBytes: Self.maxDiagnosticTailBytes)
            else { return [] }
            let redacted = Self.redactPrivateKeyBlocks(raw)
            return redacted.split(whereSeparator: \.isNewline)
                .suffix(maxLines)
                .map { Self.scrubText(String($0), maxLen: maxLineLen) }
                .filter { !$0.isEmpty }
        }

        let osVer = ProcessInfo.processInfo.operatingSystemVersion
        let formatter = ISO8601DateFormatter()
        var arch = "unknown"
        #if arch(arm64)
        arch = "arm64"
        #elseif arch(x86_64)
        arch = "x86_64"
        #endif

        var errorLogs: [String: Any] = [
            "workbench.err.log": tailScrubbed("workbench.err.log", maxLines: 25),
            "collectors.err.log": tailScrubbed("collectors.err.log", maxLines: 20),
            "dream.err.log": tailScrubbed("dream.err.log", maxLines: 15),
            "ai_diagnostics.jsonl": tailScrubbed("ai_diagnostics.jsonl", maxLines: 15, maxLineLen: 1200),
            "swift_crash_reports": collectRecentCrashReports(maxReports: 2),
        ]

        func serializePayload(pretty: Bool) -> String? {
            let payload: [String: Any] = [
                "schema": "rawmemory-macos-offline-diagnostics/v2",
                "generated_at_utc": formatter.string(from: Date()),
                "system": [
                    "os": "Darwin",
                    "macos_version": "\(osVer.majorVersion).\(osVer.minorVersion).\(osVer.patchVersion)",
                    "arch": arch,
                    "app_version": Self.scrubText(appVersionString(), maxLen: 64),
                ],
                "engine": [
                    "host_mode": Self.scrubText(engineHostMode, maxLen: 48),
                    "online": false,
                    "status_note": Self.scrubText(statusNote, maxLen: 200),
                ],
                "error_logs_scrubbed": errorLogs,
            ]
            let opts: JSONSerialization.WritingOptions = pretty ? [.prettyPrinted, .sortedKeys] : [.sortedKeys]
            guard let data = try? JSONSerialization.data(withJSONObject: payload, options: opts),
                  let text = String(data: data, encoding: .utf8)
            else { return nil }
            return text
        }

        // Every leaf value is scrubbed before serialization; enforce <= 24000 chars by trimming log arrays
        // rather than slicing/regex-scrubbing the serialized JSON text.
        let maxDiagChars = 24000
        var text = serializePayload(pretty: true) ?? "{}"
        if text.count > maxDiagChars {
            for keep in [8, 3, 0] {
                for key in ["collectors.err.log", "workbench.err.log", "dream.err.log", "ai_diagnostics.jsonl"] {
                    if text.count <= maxDiagChars { break }
                    if let lines = errorLogs[key] as? [String], lines.count > keep {
                        errorLogs[key] = keep > 0 ? Array(lines.suffix(keep)) : []
                        text = serializePayload(pretty: true) ?? text
                    }
                }
                if text.count <= maxDiagChars { break }
            }
        }
        if text.count > maxDiagChars, let crashes = errorLogs["swift_crash_reports"] as? [[String: Any]], crashes.count > 1 {
            errorLogs["swift_crash_reports"] = Array(crashes.prefix(1))
            text = serializePayload(pretty: true) ?? text
        }
        if text.count > maxDiagChars {
            text = serializePayload(pretty: false) ?? text
        }
        return text
    }
}

struct OfflineFeedbackWindowView: View {
    @ObservedObject var state: AppState
    @Environment(\.dismiss) private var dismiss

    @State private var category: String = "bug"
    @State private var message: String = ""
    @State private var contact: String = ""
    @State private var includeDiag: Bool = true
    @State private var showPreview: Bool = false
    @State private var diagText: String = ""
    @State private var isSubmitting: Bool = false
    @State private var resultBanner: (ok: Bool, text: String)? = nil

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                VStack(alignment: .leading, spacing: 3) {
                    Text("离线诊断与问题反馈")
                        .font(.system(size: 16, weight: .semibold))
                    Text("即使本地引擎 :8765 未启动，也可直接采集脱敏日志并上报")
                        .font(.system(size: 11.5))
                        .foregroundStyle(.secondary)
                }
                Spacer()
                Button("刷新日志") { reloadDiag() }
                    .buttonStyle(.bordered)
                    .controlSize(.small)
            }

            Picker("类型", selection: $category) {
                Text("Bug / 崩溃").tag("bug")
                Text("体验卡顿").tag("ux")
                Text("功能建议").tag("feature")
            }
            .pickerStyle(.segmented)

            TextEditor(text: $message)
                .font(.system(size: 12.5))
                .frame(minHeight: 86, maxHeight: 120)
                .padding(6)
                .overlay(
                    RoundedRectangle(cornerRadius: 8)
                        .stroke(Color.secondary.opacity(0.25), lineWidth: 1)
                )

            TextField("联系方式（选填，邮箱或 GitHub 账号，仅用于回复）", text: $contact)
                .textFieldStyle(.roundedBorder)

            VStack(alignment: .leading, spacing: 6) {
                HStack {
                    Toggle("附带本机脱敏日志与崩溃栈（强烈推荐）", isOn: $includeDiag)
                        .font(.system(size: 12, weight: .medium))
                    Spacer()
                    Button(showPreview ? "收起预览" : "预览脱敏全文") {
                        showPreview.toggle()
                    }
                    .buttonStyle(.link)
                    .font(.system(size: 11.5))
                }
                Text("仅含版本号、系统架构、脱敏错误日志与崩溃帧；绝不包含记忆、对话、剪贴板或加密资料。")
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                if showPreview {
                    ScrollView {
                        Text(diagText.isEmpty ? "(暂无日志)" : diagText)
                            .font(.system(size: 10.5, design: .monospaced))
                            .textSelection(.enabled)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(8)
                    }
                    .frame(height: 150)
                    .background(Color.secondary.opacity(0.08), in: RoundedRectangle(cornerRadius: 8))
                }
            }

            if let banner = resultBanner {
                Text(banner.text)
                    .font(.system(size: 12))
                    .foregroundStyle(banner.ok ? Color.green : Color.red)
                    .textSelection(.enabled)
            }

            HStack {
                Button("复制脱敏报告") {
                    let combined = """
                    [Category] \(category)
                    [Message]
                    \(message)

                    [Scrubbed Diagnostics]
                    \(includeDiag ? diagText : "(omitted)")
                    """
                    NSPasteboard.general.clearContents()
                    NSPasteboard.general.setString(combined, forType: .string)
                    resultBanner = (true, "已复制到剪贴板，可直接粘贴到 GitHub Issue")
                }
                .buttonStyle(.bordered)

                Spacer()

                Button("关闭") { dismiss() }
                    .buttonStyle(.bordered)

                Button(isSubmitting ? "发送中…" : "立即发送反馈") {
                    submitFeedback()
                }
                .buttonStyle(.borderedProminent)
                .disabled(isSubmitting || message.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            }
        }
        .padding(18)
        .frame(width: 520)
        .onAppear { reloadDiag() }
    }

    private func reloadDiag() {
        let hostMode = state.engineHostMode
        let statusNote = state.statusNote
        Task.detached(priority: .userInitiated) {
            let text = CrashAndFeedbackManager.shared.buildOfflineDiagnosticsText(
                engineHostMode: hostMode,
                statusNote: statusNote
            )
            await MainActor.run {
                diagText = text
            }
        }
    }

    private func submitFeedback() {
        let trimmed = message.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        isSubmitting = true
        resultBanner = nil

        let payload: [String: Any] = [
            "source": "macos-offline",
            "category": category,
            "releaseTag": "v" + CrashAndFeedbackManager.shared.appVersionString(),
            "lang": "zh",
            "contact": contact.trimmingCharacters(in: .whitespacesAndNewlines),
            "blocker": category == "feature" ? "" : trimmed,
            "suggestions": category == "feature" ? trimmed : "",
            "diagnostics": includeDiag ? diagText : "",
        ]
        guard let url = URL(string: "https://rawmemory.app/api/beta-feedback"),
              let bodyData = try? JSONSerialization.data(withJSONObject: payload)
        else {
            isSubmitting = false
            resultBanner = (false, "构造反馈数据失败，请点击左侧「复制脱敏报告」")
            return
        }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = 12
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = bodyData

        Task {
            do {
                let (data, resp) = try await URLSession.shared.data(for: req)
                let status = (resp as? HTTPURLResponse)?.statusCode ?? 0
                let parsed = (try? JSONSerialization.jsonObject(with: data) as? [String: Any]) ?? [:]
                await MainActor.run {
                    isSubmitting = false
                    if status >= 200 && status < 300 && (parsed["ok"] as? Bool) == true {
                        let fid = (parsed["id"] as? String) ?? ""
                        resultBanner = (true, "✓ 反馈已送达开发团队（编号 \(fid)），感谢！")
                        message = ""
                    } else {
                        let err = (parsed["error"] as? String) ?? "HTTP \(status)"
                        resultBanner = (false, "提交失败（\(err)），可点击「复制脱敏报告」手动反馈")
                    }
                }
            } catch {
                await MainActor.run {
                    isSubmitting = false
                    resultBanner = (false, "网络暂不可达（\(error.localizedDescription)），请点击「复制脱敏报告」")
                }
            }
        }
    }
}
