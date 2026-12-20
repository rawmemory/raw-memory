import AppKit
import Foundation
import SwiftUI

/// Captures macOS native crashes / WebView terminations into `<dataDir>/logs/ai_diagnostics.jsonl`
/// and provides a zero-dependency offline scrubbed diagnostics & direct feedback sheet when `:8765` is down.
final class CrashAndFeedbackManager {
    static let shared = CrashAndFeedbackManager()

    private let lock = NSLock()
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

        let logsDir = root.appendingPathComponent("logs", isDirectory: true)
        let logFile = logsDir.appendingPathComponent("ai_diagnostics.jsonl")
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

        do {
            try FileManager.default.createDirectory(at: logsDir, withIntermediateDirectories: true)
            if FileManager.default.fileExists(atPath: logFile.path) {
                let fh = try FileHandle(forWritingTo: logFile)
                defer { try? fh.close() }
                try fh.seekToEnd()
                try fh.write(contentsOf: bytes)
            } else {
                try bytes.write(to: logFile, options: .atomic)
                try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: logFile.path)
            }
        } catch {
            // Never crash on diagnostic writes.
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

    static func scrubText(_ input: String, maxLen: Int = 500) -> String {
        var s = input.replacingOccurrences(of: "\r\n", with: "\n")
            .replacingOccurrences(of: "\r", with: "\n")
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        if home.count > 3 {
            s = s.replacingOccurrences(of: home, with: "/Users/<USER>")
        }
        let user = NSUserName()
        let patterns: [(String, String)] = [
            (#"/Users/[^/\s"':,;)\]]+"#, "/Users/<USER>"),
            (#"/home/[^/\s"':,;)\]]+"#, "/home/<USER>"),
            (#"[A-Za-z]:\\Users\\[^\\\s"':,;)\]]+"#, #"C:\Users\<USER>"#),
            (#"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"#, "<EMAIL>"),
            (#"\b(?:(?:sk|pk|rk|ak)[-_][A-Za-z0-9_-]{12,}|(?:ghp|gho|ghu|ghs|ghr|github_pat|xoxb|xoxp|xoxa|xoxr|AIza|lin_api)[A-Za-z0-9_-]{10,})\b"#, "<REDACTED_TOKEN>"),
            (#"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s"']+"#, "$1<REDACTED_TOKEN>"),
            (#"(?i)(\bbearer\s+)(?!(?:token|auth|header)\b)[A-Za-z0-9._~+/=-]{10,}"#, "$1<REDACTED_TOKEN>"),
            (#"(?i)((?:["']?\b(?:password|passphrase|passcode|secret|api[_-]?key|x[_-]?api[_-]?key|access[_-]?token|refresh[_-]?token|grant[_-]?token|extension[_-]?token|auth[_-]?token|cookie)\b["']?\s*[:=]\s*|["']\btoken\b["']\s*[:=]\s*|\btoken\s*=\s*))(?!<REDACTED(?:_TOKEN)?>)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s"',;&}\]]+)"#, "$1<REDACTED>"),
            (#"\b(?!127\.0\.0\.1\b)(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b"#, "<IP>"),
        ]
        for (pat, rep) in patterns {
            if let rx = try? NSRegularExpression(pattern: pat) {
                let range = NSRange(s.startIndex..<s.endIndex, in: s)
                s = rx.stringByReplacingMatches(in: s, range: range, withTemplate: rep)
            }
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
            let candidates = [
                root.appendingPathComponent("logs").appendingPathComponent(name),
                root.appendingPathComponent(name),
            ]
            guard let target = candidates.first(where: { FileManager.default.fileExists(atPath: $0.path) }),
                  let raw = try? String(contentsOf: target, encoding: .utf8)
            else { return [] }
            return raw.split(whereSeparator: \.isNewline)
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
