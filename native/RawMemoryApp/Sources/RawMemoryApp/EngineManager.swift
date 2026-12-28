import AppKit
import CryptoKit
import Darwin
import Foundation

@_silgen_name("posix_spawn_file_actions_addchdir_np")
private func rmPosixSpawnFileActionsAddChdirNP(
    _ fileActions: UnsafeMutablePointer<posix_spawn_file_actions_t?>,
    _ path: UnsafePointer<CChar>
) -> Int32

/// POSIX child process wrapper spawned via `posix_spawn` with `POSIX_SPAWN_SETPGROUP`
/// (`pgid == childPid != getpgrp()`) so managed daemons (`workbench`, `collectors`) and all
/// of their grandchildren (such as `cloudflared`) belong to an isolated process group that can
/// be torn down cleanly via `kill(-pgid, SIGTERM/SIGKILL)` without risking signaling `RawMemoryApp`.
final class ManagedChildProcess {
    var executableURL: URL?
    var currentDirectoryURL: URL?
    var arguments: [String]?
    var environment: [String: String]?
    var standardOutput: FileHandle?
    var standardError: FileHandle?
    var terminationHandler: ((ManagedChildProcess) -> Void)?

    private let stateLock = NSLock()
    private var _pid: pid_t = 0
    private var _pgid: pid_t = 0
    private var _isRunning: Bool = false
    private var _terminationStatus: Int32 = 0
    private var _terminationReason: Process.TerminationReason = .exit
    private var exitSource: DispatchSourceProcess?
    private static let reapQueue = DispatchQueue(label: "app.rawmemory.desktop.child-reap", qos: .utility)

    var processIdentifier: pid_t {
        stateLock.withLock { _pid }
    }

    /// Process group ID assigned atomically at spawn (`pgid == pid`), or `0` if not isolated.
    var processGroupIdentifier: pid_t {
        stateLock.withLock { _pgid }
    }

    var isRunning: Bool {
        pollReapIfExited()
        return stateLock.withLock { _isRunning }
    }

    var terminationStatus: Int32 {
        stateLock.withLock { _terminationStatus }
    }

    var terminationReason: Process.TerminationReason {
        stateLock.withLock { _terminationReason }
    }

    func run() throws {
        guard let executableURL else {
            throw POSIXError(.EINVAL)
        }
        let alreadyRunning = stateLock.withLock { _isRunning || _pid > 0 }
        guard !alreadyRunning else {
            throw POSIXError(.EBUSY)
        }

        let argvStrings = [executableURL.path] + (arguments ?? [])
        var cArgv: [UnsafeMutablePointer<CChar>?] = argvStrings.map { strdup($0) }
        cArgv.append(nil)
        defer {
            for ptr in cArgv {
                if let ptr { free(ptr) }
            }
        }

        let envDict = environment ?? ProcessInfo.processInfo.environment
        var cEnvp: [UnsafeMutablePointer<CChar>?] = envDict.map { strdup("\($0.key)=\($0.value)") }
        cEnvp.append(nil)
        defer {
            for ptr in cEnvp {
                if let ptr { free(ptr) }
            }
        }

        var fileActions: posix_spawn_file_actions_t?
        let faInitRC = posix_spawn_file_actions_init(&fileActions)
        guard faInitRC == 0 else {
            throw POSIXError(POSIXErrorCode(rawValue: faInitRC) ?? .ENOMEM)
        }
        defer { _ = posix_spawn_file_actions_destroy(&fileActions) }

        let stdinRC = posix_spawn_file_actions_addopen(&fileActions, STDIN_FILENO, "/dev/null", O_RDONLY, 0)
        guard stdinRC == 0 else {
            throw POSIXError(POSIXErrorCode(rawValue: stdinRC) ?? .EIO)
        }

        let stdoutRC: Int32
        if let outFH = standardOutput {
            stdoutRC = posix_spawn_file_actions_adddup2(&fileActions, outFH.fileDescriptor, STDOUT_FILENO)
        } else {
            stdoutRC = posix_spawn_file_actions_addopen(&fileActions, STDOUT_FILENO, "/dev/null", O_WRONLY, 0)
        }
        guard stdoutRC == 0 else {
            throw POSIXError(POSIXErrorCode(rawValue: stdoutRC) ?? .EIO)
        }

        let stderrRC: Int32
        if let errFH = standardError {
            stderrRC = posix_spawn_file_actions_adddup2(&fileActions, errFH.fileDescriptor, STDERR_FILENO)
        } else {
            stderrRC = posix_spawn_file_actions_addopen(&fileActions, STDERR_FILENO, "/dev/null", O_WRONLY, 0)
        }
        guard stderrRC == 0 else {
            throw POSIXError(POSIXErrorCode(rawValue: stderrRC) ?? .EIO)
        }

        if let cwd = currentDirectoryURL {
            let chdirRC = cwd.path.withCString { rmPosixSpawnFileActionsAddChdirNP(&fileActions, $0) }
            guard chdirRC == 0 else {
                throw POSIXError(POSIXErrorCode(rawValue: chdirRC) ?? .EIO)
            }
        }

        var attr: posix_spawnattr_t?
        let attrInitRC = posix_spawnattr_init(&attr)
        guard attrInitRC == 0 else {
            throw POSIXError(POSIXErrorCode(rawValue: attrInitRC) ?? .ENOMEM)
        }
        defer { _ = posix_spawnattr_destroy(&attr) }

        let spawnFlags = Int16(
            POSIX_SPAWN_SETPGROUP
                | POSIX_SPAWN_CLOEXEC_DEFAULT
                | POSIX_SPAWN_SETSIGDEF
                | POSIX_SPAWN_SETSIGMASK
        )
        guard posix_spawnattr_setflags(&attr, spawnFlags) == 0,
              posix_spawnattr_setpgroup(&attr, 0) == 0
        else {
            throw POSIXError(.EINVAL)
        }

        var sigDef = sigset_t()
        sigemptyset(&sigDef)
        sigaddset(&sigDef, SIGTERM)
        sigaddset(&sigDef, SIGINT)
        var sigMask = sigset_t()
        sigemptyset(&sigMask)
        guard posix_spawnattr_setsigdefault(&attr, &sigDef) == 0,
              posix_spawnattr_setsigmask(&attr, &sigMask) == 0
        else {
            throw POSIXError(.EINVAL)
        }

        var childPid: pid_t = 0
        let spawnRC = cArgv.withUnsafeMutableBufferPointer { argvBuf in
            cEnvp.withUnsafeMutableBufferPointer { envpBuf in
                posix_spawn(
                    &childPid,
                    executableURL.path,
                    &fileActions,
                    &attr,
                    argvBuf.baseAddress,
                    envpBuf.baseAddress
                )
            }
        }
        guard spawnRC == 0, childPid > 0 else {
            throw POSIXError(POSIXErrorCode(rawValue: spawnRC) ?? .EIO)
        }

        let selfPgid = Darwin.getpgrp()
        let selfPid = Darwin.getpid()
        let isolatedPgid: pid_t = (childPid > 1 && childPid != selfPgid && childPid != selfPid) ? childPid : 0

        stateLock.withLock {
            _pid = childPid
            _pgid = isolatedPgid
            _isRunning = true
            let source = DispatchSource.makeProcessSource(
                identifier: childPid,
                eventMask: .exit,
                queue: Self.reapQueue
            )
            source.setEventHandler {
                self.pollReapIfExited()
            }
            exitSource = source
            source.resume()
        }

        // Catch children that already exited before the DispatchSource armed.
        pollReapIfExited()
    }

    func terminate() {
        let pidToSignal: pid_t? = stateLock.withLock {
            guard _isRunning, _pid > 1 else { return nil }
            return _pid
        }
        if let pid = pidToSignal {
            _ = Darwin.kill(pid, SIGTERM)
        }
    }

    private func pollReapIfExited() {
        let handlerToInvoke: ((ManagedChildProcess) -> Void)? = stateLock.withLock {
            guard _isRunning, _pid > 0 else { return nil }
            var status: Int32 = 0
            while true {
                let res = Darwin.waitpid(_pid, &status, WNOHANG)
                if res == _pid {
                    let low7 = status & 0x7f
                    if low7 == 0x7f {
                        // Stopped, not terminated
                        return nil
                    }
                    _isRunning = false
                    if low7 == 0 {
                        _terminationStatus = (status >> 8) & 0xff
                        _terminationReason = .exit
                    } else {
                        _terminationStatus = low7
                        _terminationReason = .uncaughtSignal
                    }
                    let src = exitSource
                    exitSource = nil
                    src?.cancel()
                    let handler = terminationHandler
                    terminationHandler = nil
                    return handler
                } else if res == 0 {
                    return nil
                } else if errno == EINTR {
                    continue
                } else if errno == ECHILD {
                    _isRunning = false
                    let src = exitSource
                    exitSource = nil
                    src?.cancel()
                    let handler = terminationHandler
                    terminationHandler = nil
                    return handler
                } else {
                    return nil
                }
            }
        }
        if let handler = handlerToInvoke {
            Self.reapQueue.async {
                handler(self)
            }
        }
    }
}

struct ChannelCountsSummary {
    var total: Int = 0
    var browser: Int = 0
    var clipboard: Int = 0
    var aiChat: Int = 0
    var voice: Int = 0
    var window: Int = 0
    var plugins: Int = 0
}

struct EngineHealth {
    let ok: Bool
    let hostMode: String
    let pid: Int?
    let service: String
    var deviceBoundSupported = false

    static func reportsDeviceBoundSupport(_ capability: Any?) -> Bool {
        guard let value = capability as? NSNumber,
              CFGetTypeID(value) == CFBooleanGetTypeID() else { return false }
        return value.boolValue
    }
}

struct BatchIngestStats {
    let ok: Bool
    let created: Int
    let existing: Int

    /// Both the standalone Hub and Workbench report these four disjoint outcomes.
    /// A 2xx response alone is insufficient to release an offline focus batch.
    static func confirmsWindowBatch(_ receipt: [String: Any], expected: Int) -> Bool {
        func count(_ key: String) -> Int? {
            guard let value = receipt[key] as? NSNumber,
                  CFGetTypeID(value) == CFNumberGetTypeID(), !CFNumberIsFloatType(value),
                  let n = value as? Int, n >= 0, n <= expected else { return nil }
            return n
        }
        if let ok = receipt["ok"] {
            guard let value = ok as? NSNumber, CFGetTypeID(value) == CFBooleanGetTypeID(),
                  value.boolValue else { return false }
        }
        if let status = receipt["status"] {
            guard let text = status as? String, ["ok", "success"].contains(text) else { return false }
        }
        guard receipt["error"] == nil, receipt["errors"] == nil else { return false }
        for key in ["accepted", "submitted"] where receipt[key] != nil && count(key) != expected {
            return false
        }
        for key in ["failed", "rejected", "dropped", "spooled"] where receipt[key] != nil && count(key) != 0 {
            return false
        }
        var remaining = expected
        for key in ["created", "updated", "existing", "deleted_skipped"] {
            guard let n = count(key), n <= remaining else { return false }
            remaining -= n
        }
        return remaining == 0
    }
}

struct PulseChannelItem: Identifiable, Sendable {
    var id: String { source }
    let source: String
    let label: String
    let today: Int
    let total: Int
    let lastTStart: Int64
    let route: String
}

struct PulseDaemonItem: Identifiable, Sendable {
    let id: String
    let name: String
    let source: String
    let running: Bool
    let pid: Int?
    let today: Int
    let lastTStart: Int64
    let cpuPct: Double
    let rssMb: Double
}

struct PulseRecentItem: Identifiable, Sendable {
    let id: String
    let source: String
    let sourceLabel: String
    let kind: String
    let title: String
    let masked: Bool
    let tStart: Int64
    let route: String
}

struct PulseAgentClient: Identifiable, Sendable {
    let id: String
    let name: String
    let connected: Bool
    let live: Bool
    let sessions: Int
}

struct PulseAgentsHealth: Sendable {
    var binaryReady: Bool = true
    var connectedCount: Int = 0
    var installedCount: Int = 0
    var liveSessionCount: Int = 0
    var connectedNames: [String] = []
    var remoteEnabled: Bool = false
    var remoteActiveGrants: Int = 0
    var remotePublicUrl: String = ""
    var clients: [PulseAgentClient] = []
    var shareableMemories: Int = 0
    var shareableDecisions: Int = 0
}

struct AgentHandshakeResult: Sendable {
    let ok: Bool
    let toolCount: Int
    let latencyMs: Int
    let error: String
    let checkedAt: Date
}

struct PulseProcessUsage: Identifiable, Sendable {
    let id: String
    let pluginId: String
    let label: String
    let kind: String
    let cpuPct: Double
    let rssMb: Double
    let count: Int
}

struct PulseDiskUsage: Sendable {
    var dbMb: Double = 0
    var coreMb: Double = 0
    var modelsMb: Double = 0
    var inboxMb: Double = 0
    var otherMb: Double = 0
    var totalMb: Double = 0
}

struct PulseResourcesHealth: Sendable {
    var level: String = "normal"
    var warning: String = ""
    var totalCpuPct: Double = 0
    var totalRssMb: Double = 0
    var coreCpuPct: Double = 0
    var coreRssMb: Double = 0
    var pluginCpuPct: Double = 0
    var pluginRssMb: Double = 0
    var processes: [PulseProcessUsage] = []
    var disk: PulseDiskUsage = PulseDiskUsage()
}

struct PulseVaultHealth: Sendable {
    var initialized: Bool = false
    var unlocked: Bool = false
    var blindDelegateArmed: Bool = false
    var blindApprovalMode: String = "natural_language"
    var pendingRequests: Int = 0
}

struct PulseAppUpdate: Sendable {
    var currentVersion: String = ""
    var latestVersion: String = ""
    var updateAvailable: Bool = false
    var dismissed: Bool = false
    var releaseNotes: String = ""
    var releaseUrl: String = "https://rawmemory.app/beta"
    var checked: Bool = false
    var offline: Bool = false
}

struct MenuBarPulse: Sendable {
    var engineHostMode: String = ""
    var todayTotal: Int = 0
    var totalEvents: Int = 0
    var mv3Connected: Bool = false
    var channels: [PulseChannelItem] = []
    var enabledPluginCount: Int = 0
    var pluginToday: Int = 0
    var pluginTotal: Int = 0
    var pluginLastTStart: Int64 = 0
    var pluginDaemons: [PulseDaemonItem] = []
    var agents: PulseAgentsHealth = PulseAgentsHealth()
    var resources: PulseResourcesHealth = PulseResourcesHealth()
    var vault: PulseVaultHealth = PulseVaultHealth()
    var update: PulseAppUpdate = PulseAppUpdate()
    var recent: [PulseRecentItem] = []
    var loaded: Bool = false
}

final class EngineManager {
    static let workbenchAgentLabel = "app.rawmemory.workbench"
    static let collectorsAgentLabel = "app.rawmemory.collectors"
    /// NativeFocusSensor exclusively captures macOS foreground focus when RawMemoryApp owns collectors,
    /// avoiding double-counting with the Python window collector. AudioCollector bounds per-tick ASR
    /// work so watch cycles stay fast even when an audio backlog exists.
    static let defaultWatchCollectors = "ai_chat,browser,clipcontext,audio"
    static let defaultColdStartHealthTimeoutSec: TimeInterval = 25.0
    static let defaultHealthWaitMaxAttempts: Int = 100
    static let healthPollIntervalNs: UInt64 = 250_000_000
    private static let maxLogBytes: UInt64 = 5 * 1024 * 1024
    private static let logRotationIntervalSec: TimeInterval = 30.0 * 60.0
    private static let logRotationLeewaySec: Int = 120
    private static let managedDaemonLogFiles: [String] = [
        "workbench.out.log",
        "workbench.err.log",
        "collectors.out.log",
        "collectors.err.log",
    ]
    private static let supervisorWindowSec: TimeInterval = 120.0
    private static let supervisorMaxRestartsPerWindow: Int = 5

    static let isStandalone = Bundle.main.object(forInfoDictionaryKey: "RawMemoryEmbeddedEngine") as? Bool == true
    private var _collectionEnabled: Bool = !EngineManager.isStandalone
    var collectionEnabled: Bool {
        get { processStateLock.withLock { _collectionEnabled } }
        set { processStateLock.withLock { _collectionEnabled = newValue } }
    }
    let dataDir: URL
    let port: Int
    private var workbenchProcess: ManagedChildProcess?
    // A running child alone is not proof that the loopback server belongs to it.
    // Revoke access on every restart, including when the OS recycles a PID.
    private weak var verifiedWorkbenchProcess: ManagedChildProcess?
    @MainActor var onStandaloneWorkbenchExit: (() -> Void)?
    private var collectorProcess: ManagedChildProcess?
    private var collectorIntervalSec: Int = 60
    private var collectorsStartTask: Task<Void, Never>?
    private let processStateLock = NSLock()
    private let logRotationLock = NSLock()
    private let logQueue = DispatchQueue(label: "app.rawmemory.desktop.diagnostic-log", qos: .utility)
    private var logRotationTimer: DispatchSourceTimer?
    private var logSleepObservers: [NSObjectProtocol] = []
    private var logSleepObserversInstalled: Bool = false
    private var isSystemSleeping: Bool = false
    private var isDisplaySleeping: Bool = false
    private var lastLogSweepUptime: TimeInterval = 0
    private var isShuttingDown: Bool = false
    private var intentionalStopPids: Set<Int32> = []
    private var workbenchRestartTimes: [Date] = []
    // Shared by menu refresh, bootstrap, power changes and the supervisor.
    // Read and write under processStateLock. The timer only wakes the manager.
    struct CollectorRestartGate {
        enum Action: Equatable {
            case ignore
            case circuitOpen(count: Int)
            case respawn(delaySec: Double, attempt: Int)
        }

        private var restarts: [TimeInterval] = []
        private var retryAt: TimeInterval?
        var pausedUntil: Date?

        func permitsStart(at uptime: TimeInterval, now: Date, enabled: Bool, shuttingDown: Bool) -> Bool {
            guard enabled, !shuttingDown, (pausedUntil ?? .distantPast) <= now else { return false }
            return retryAt.map { uptime >= $0 } ?? true
        }

        mutating func started(at uptime: TimeInterval) {
            // Count only recovery starts, not initial launches or deliberate power-mode changes.
            guard retryAt != nil else { return }
            prune(at: uptime)
            restarts.append(uptime)
            retryAt = nil
        }

        mutating func unexpectedExit(at uptime: TimeInterval) -> Action {
            prune(at: uptime)
            if restarts.count >= EngineManager.supervisorMaxRestartsPerWindow, let first = restarts.first {
                retryAt = first + EngineManager.supervisorWindowSec
                return .circuitOpen(count: restarts.count)
            }
            let delay = min(16.0, pow(2.0, Double(restarts.count)))
            retryAt = uptime + delay
            return .respawn(delaySec: delay, attempt: restarts.count + 1)
        }

        private mutating func prune(at uptime: TimeInterval) {
            restarts.removeAll { uptime - $0 >= EngineManager.supervisorWindowSec }
        }
    }

    private var collectorGate = CollectorRestartGate()
    func setCollectorPause(until: Date?) {
        processStateLock.withLock { collectorGate.pausedUntil = until }
    }

    private func permitsCollectorStartLocked() -> Bool {
        collectorGate.permitsStart(
            at: ProcessInfo.processInfo.systemUptime, now: Date(),
            enabled: _collectionEnabled, shuttingDown: isShuttingDown
        )
    }

    private var workbenchRespawnTask: Task<Void, Never>?
    private var collectorRespawnTask: Task<Void, Never>?
    private let session: URLSession
    private let syncSession: URLSession
    private var isBootingEngine: Bool = false
    private var _hostMode: String = "unknown"

    var hostMode: String {
        processStateLock.withLock { _hostMode }
    }

    private func setHostMode(_ mode: String) {
        processStateLock.withLock {
            _hostMode = mode
            if mode == "conflict" { verifiedWorkbenchProcess = nil }
        }
    }

    var baseURL: URL {
        URL(string: "http://127.0.0.1:\(port)")!
    }

    var isAppOwned: Bool {
        processStateLock.withLock {
            (workbenchProcess?.isRunning == true) || (!Self.isStandalone && _hostMode == "app-owned")
        }
    }

    private func ownedWorkbenchPid() -> Int? {
        processStateLock.withLock {
            guard let proc = workbenchProcess, proc.isRunning, proc.processIdentifier > 0 else {
                return nil
            }
            return Int(proc.processIdentifier)
        }
    }

    /// In standalone mode, NEVER send HTTP traffic to `127.0.0.1:<port>` unless our own spawned
    /// workbench child process is running (prevents hijacking or mutating an external core service).
    var canContactWorkbench: Bool {
        guard Self.isStandalone else { return true }
        return processStateLock.withLock {
            guard let owned = workbenchProcess, owned === verifiedWorkbenchProcess else { return false }
            return owned.isRunning && !isShuttingDown
        }
    }

    var isCollectorsRunning: Bool {
        processStateLock.withLock {
            collectorProcess?.isRunning == true
        }
    }

    init(dataDir: URL? = nil, port: Int = 8765, session: URLSession? = nil) {
        if let custom = dataDir {
            self.dataDir = custom
        } else if let env = ProcessInfo.processInfo.environment["CONTEXT_HUB_DATA_DIR"], !env.isEmpty {
            self.dataDir = URL(fileURLWithPath: (env as NSString).expandingTildeInPath)
        } else {
            self.dataDir = FileManager.default.homeDirectoryForCurrentUser
                .appendingPathComponent(".local/share/context-hub-v2")
        }
        self.port = port
        let cfg = URLSessionConfiguration.ephemeral
        cfg.connectionProxyDictionary = [:]
        cfg.timeoutIntervalForRequest = 4.0
        cfg.timeoutIntervalForResource = 10.0
        self.session = session ?? URLSession(configuration: cfg)
        let syncCfg = URLSessionConfiguration.ephemeral
        syncCfg.connectionProxyDictionary = [:]
        syncCfg.timeoutIntervalForRequest = 30.0
        syncCfg.timeoutIntervalForResource = 90.0
        self.syncSession = URLSession(configuration: syncCfg)
        self.lastLogSweepUptime = ProcessInfo.processInfo.systemUptime
    }

    deinit {
        let (timer, observers): (DispatchSourceTimer?, [NSObjectProtocol]) = processStateLock.withLock {
            let activeTimer = logRotationTimer
            logRotationTimer = nil
            let obs = logSleepObservers
            logSleepObservers.removeAll()
            logSleepObserversInstalled = false
            return (activeTimer, obs)
        }
        timer?.cancel()
        if !observers.isEmpty {
            let wsCenter = NSWorkspace.shared.notificationCenter
            for obs in observers {
                wsCenter.removeObserver(obs)
            }
        }
    }

    func runtimeBin(_ name: String) -> URL? {
        if Self.isStandalone {
            guard let runtime = Bundle.main.resourceURL?.appendingPathComponent("runtime"),
                  FileManager.default.fileExists(atPath: runtime.appendingPathComponent(".raw-memory-bundled").path)
            else { return nil }
            let bin = runtime.appendingPathComponent("bin").appendingPathComponent(name)
            return FileManager.default.isExecutableFile(atPath: bin.path) ? bin : nil
        }
        let candidates = [
            dataDir.appendingPathComponent("runtime/bin/\(name)"),
            FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".local/bin/\(name)"),
            URL(fileURLWithPath: "/opt/homebrew/bin/\(name)"),
            URL(fileURLWithPath: "/usr/local/bin/\(name)"),
        ]
        for url in candidates {
            if FileManager.default.isExecutableFile(atPath: url.path) {
                return url
            }
        }
        return nil
    }

    func fetchHealth() async -> EngineHealth {
        let startingChild = processStateLock.withLock { workbenchProcess }
        if Self.isStandalone && startingChild?.isRunning != true {
            // Never ask an unrelated listener for health, even during a relaunch.
            let mode = StandaloneSetup.canStartWorkbench(port: port) ? "offline" : "conflict"
            if mode == "conflict" { setHostMode(mode) }
            return EngineHealth(ok: false, hostMode: mode, pid: nil, service: "")
        }
        let url = baseURL.appendingPathComponent("api/v2/health")
        do {
            let (data, resp) = try await session.data(from: url)
            guard (resp as? HTTPURLResponse)?.statusCode == 200,
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  (obj["status"] as? String) == "ok"
            else {
                return EngineHealth(ok: false, hostMode: "offline", pid: nil, service: "")
            }
            let service = (obj["service"] as? String) ?? ""
            // Reject unrelated local servers returning 200 on :8765
            if !service.isEmpty && service != "raw-memory-workbench" {
                self.setHostMode("conflict")
                return EngineHealth(ok: false, hostMode: "conflict", pid: nil, service: service)
            }
            let mode = (obj["engine_host_mode"] as? String) ?? "standalone"
            let pid = obj["pid"] as? Int
            if Self.isStandalone {
                // Standalone builds must ONLY treat their own spawned workbench process as healthy;
                // never silently attach to a concurrently started external core service on the same port.
                guard let startingChild, startingChild.isRunning,
                      processStateLock.withLock({ workbenchProcess === startingChild })
                else { return EngineHealth(ok: false, hostMode: "offline", pid: nil, service: "") }
                guard service == "raw-memory-workbench", mode == "app-owned",
                      let root = obj["data_dir"] as? String,
                      URL(fileURLWithPath: root).resolvingSymlinksInPath().path == dataDir.resolvingSymlinksInPath().path,
                      let expectedPid = ownedWorkbenchPid(),
                      let reportedPid = pid,
                      reportedPid == expectedPid
                else {
                    self.setHostMode("conflict")
                    return EngineHealth(ok: false, hostMode: "conflict", pid: pid, service: service)
                }
                let current = processStateLock.withLock {
                    guard let owned = workbenchProcess, owned === startingChild,
                          owned.isRunning, !isShuttingDown else { return false }
                    verifiedWorkbenchProcess = owned
                    return true
                }
                guard current else { return EngineHealth(ok: false, hostMode: "offline", pid: nil, service: "") }
            }
            self.setHostMode(mode)
            return EngineHealth(
                ok: true, hostMode: mode, pid: pid, service: service,
                deviceBoundSupported: service == "raw-memory-workbench"
                    && EngineHealth.reportsDeviceBoundSupport(obj["device_bound_supported"])
            )
        } catch {
            return EngineHealth(ok: false, hostMode: "offline", pid: nil, service: "")
        }
    }

    func checkHealth() async -> Bool {
        await fetchHealth().ok
    }

    /// Ensure Workbench (:8765) is running and preferably owned by RawMemoryApp so macOS TCC
    /// attributes all child process & plugin permissions to "Raw Memory" rather than "python3.12".
    func ensureRunning(preferAppOwned: Bool = true) async -> Bool {
        enum BootDecision {
            case shuttingDown
            case alreadyBooting
            case acquired
        }
        let decision: BootDecision = processStateLock.withLock {
            if isShuttingDown { return .shuttingDown }
            if isBootingEngine { return .alreadyBooting }
            isBootingEngine = true
            return .acquired
        }
        switch decision {
        case .shuttingDown:
            return false
        case .alreadyBooting:
            return await waitForHealth()
        case .acquired:
            break
        }
        defer {
            processStateLock.withLock { isBootingEngine = false }
        }

        if Self.isStandalone {
            if let running = processStateLock.withLock({ workbenchProcess }), running.isRunning {
                let ok = await waitForHealth(ownedProcess: running)
                if ok {
                    setHostMode("app-owned")
                    await ensureCollectorsRunning()
                }
                return ok
            }
            // Refuse to silently attach to a concurrently started external service on the same port
            // (closing the TOCTOU window between StandaloneSetup.canStartWorkbench and spawn).
            guard StandaloneSetup.canStartWorkbench(port: port) else {
                setHostMode("conflict")
                appendSupervisorLog(
                    "workbench.err.log",
                    message: "standalone port \(port) already in use; refusing to attach to external service"
                )
                return false
            }
            guard let bin = runtimeBin("python3.12") else {
                return false
            }
            let started = spawnOwnedWorkbench(bin: bin)
            guard started else { return false }
            let spawned = processStateLock.withLock { workbenchProcess }
            let ok = await waitForHealth(ownedProcess: spawned)
            if ok {
                setHostMode("app-owned")
                await ensureCollectorsRunning()
            } else if hostMode != "conflict", !StandaloneSetup.canStartWorkbench(port: port) {
                setHostMode("conflict")
            }
            return ok
        }

        let initial = await fetchHealth()
        if initial.ok {
            let ownedRunning = processStateLock.withLock { workbenchProcess?.isRunning == true }
            if ownedRunning || initial.hostMode == "app-owned" {
                setHostMode("app-owned")
                await ensureCollectorsRunning()
                return true
            }
            // If the standalone LaunchAgent holds :8765, hand off cleanly to app-owned mode.
            // If a developer started workbench manually in a terminal (not launchd), leave it untouched.
            if preferAppOwned, !Self.isStandalone,
               runtimeBin("raw-memory-eval") != nil,
               await isLaunchAgentLoaded(Self.workbenchAgentLabel)
            {
                await bootoutLaunchAgent(Self.workbenchAgentLabel)
                let released = await waitUntilPortReleased(maxAttempts: 24)
                if !released {
                    setHostMode(initial.hostMode)
                    return true
                }
            } else {
                setHostMode(initial.hostMode)
                return true
            }
        }

        if let running = processStateLock.withLock({ workbenchProcess }), running.isRunning {
            return await waitForHealth(ownedProcess: running)
        }

        let bin: URL? = Self.isStandalone ? runtimeBin("python3.12") : runtimeBin("raw-memory-eval")
        guard let bin else {
            return await checkHealth()
        }

        let started = spawnOwnedWorkbench(bin: bin)
        guard started else { return false }
        let spawned = processStateLock.withLock { workbenchProcess }
        let ok = await waitForHealth(ownedProcess: spawned)
        if ok {
            setHostMode("app-owned")
            await ensureCollectorsRunning()
        }
        return ok
    }

    /// Ensure background core collectors run as a child of RawMemoryApp so macOS TCC permissions
    /// granted to Raw Memory (Full Disk Access, etc.) automatically cover Safari & local collectors.
    /// Serialized single-flight so concurrent refresh/bootstrap callers can never spawn duplicates.
    func ensureCollectorsRunning() async {
        guard collectionEnabled else { return }
        guard canContactWorkbench else { return }
        guard let task = acquireOrCreateCollectorsStartTask() else {
            return
        }
        await task.value
    }

    private func acquireOrCreateCollectorsStartTask() -> Task<Void, Never>? {
        return processStateLock.withLock {
            if !permitsCollectorStartLocked() {
                return nil
            }
            if let existing = collectorsStartTask {
                return existing
            }
            // A reaped process stays registered until its asynchronous exit
            // callback has set the backoff in the very same critical section.
            if collectorProcess != nil {
                return nil
            }
            let task = Task { [weak self] in
                guard let self else { return }
                defer { self.clearCollectorsStartTask() }
                guard !Task.isCancelled,
                      !self.isAppShuttingDown(),
                      !self.isCollectorsRunning,
                      let bin = Self.isStandalone ? self.runtimeBin("python3.12") : self.runtimeBin("raw-collectors")
                else { return }
                if await self.isLaunchAgentLoaded(Self.collectorsAgentLabel) {
                    // Standalone trials must never evict a user's existing service.
                    if Self.isStandalone { return }
                    await self.bootoutLaunchAgent(Self.collectorsAgentLabel)
                    for _ in 0..<10 {
                        if Task.isCancelled || self.isAppShuttingDown() { return }
                        if !(await self.isLaunchAgentLoaded(Self.collectorsAgentLabel)) { break }
                        try? await Task.sleep(nanoseconds: 150_000_000)
                    }
                }
                if !Task.isCancelled, !self.isAppShuttingDown(), !self.isCollectorsRunning,
                   self.canContactWorkbench {
                    _ = self.spawnOwnedCollectors(bin: bin)
                }
            }
            collectorsStartTask = task
            return task
        }
    }

    private func clearCollectorsStartTask() {
        processStateLock.withLock {
            collectorsStartTask = nil
        }
    }

    /// Re-apply collector polling interval when macOS Low Power Mode changes.
    func syncCollectorsPowerMode(lowPowerMode: Bool) async {
        let targetInterval = lowPowerMode ? 180 : 60
        let existing: ManagedChildProcess? = processStateLock.withLock {
            let owned = (workbenchProcess?.isRunning == true) || _hostMode == "app-owned"
            guard owned,
                  !isShuttingDown,
                  let proc = collectorProcess,
                  proc.isRunning,
                  collectorIntervalSec != targetInterval
            else { return nil }
            if proc.processIdentifier > 0 {
                intentionalStopPids.insert(proc.processIdentifier)
            }
            return proc
        }
        guard let proc = existing else { return }
        await terminateProcessGracefullyAsync(proc)
        processStateLock.withLock {
            if collectorProcess === proc {
                collectorProcess = nil
            }
        }
        await ensureCollectorsRunning()
    }

    func isConnectorEnabled(_ sourceNamespace: String) async -> Bool {
        guard canContactWorkbench else { return false }
        let url = baseURL.appendingPathComponent("api/plugins")
        do {
            let (data, resp) = try await session.data(from: url)
            guard (resp as? HTTPURLResponse)?.statusCode == 200,
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let plugins = obj["plugins"] as? [[String: Any]]
            else { return false }
            return plugins.contains {
                ($0["source_namespace"] as? String) == sourceNamespace && (($0["enabled"] as? Bool) ?? false)
            }
        } catch {
            return false
        }
    }

    /// Restart the app-owned Workbench (e.g. after upgrading the local Python wheel).
    func restartOwnedWorkbench() async -> Bool {
        let existing: ManagedChildProcess? = processStateLock.withLock {
            workbenchRespawnTask?.cancel()
            workbenchRespawnTask = nil
            let p = workbenchProcess
            if let p {
                if p.processIdentifier > 0 {
                    intentionalStopPids.insert(p.processIdentifier)
                }
                workbenchProcess = nil
            }
            return p
        }
        if let p = existing, p.isRunning {
            await terminateProcessGracefullyAsync(p)
            _ = await waitUntilPortReleased(maxAttempts: 16)
        }
        return await ensureRunning(preferAppOwned: true)
    }

    private func nvmNodeBinPaths(home: String) -> [String] {
        let nvmRoot = URL(fileURLWithPath: "\(home)/.nvm/versions/node", isDirectory: true)
        guard let entries = try? FileManager.default.contentsOfDirectory(
            at: nvmRoot,
            includingPropertiesForKeys: [.isDirectoryKey],
            options: [.skipsHiddenFiles]
        ) else {
            return []
        }
        func versionTuple(_ name: String) -> [Int] {
            let trimmed = name.hasPrefix("v") ? String(name.dropFirst()) : name
            return trimmed.split(separator: ".").map { Int($0) ?? 0 }
        }
        let sorted = entries.sorted { a, b in
            let va = versionTuple(a.lastPathComponent)
            let vb = versionTuple(b.lastPathComponent)
            for idx in 0..<max(va.count, vb.count) {
                let da = idx < va.count ? va[idx] : 0
                let db = idx < vb.count ? vb[idx] : 0
                if da != db { return da > db }
            }
            return a.lastPathComponent > b.lastPathComponent
        }
        return sorted.compactMap { dir in
            let bin = dir.appendingPathComponent("bin").path
            return FileManager.default.fileExists(atPath: bin) ? bin : nil
        }
    }

    /// Return macOS's canonical OS-owned per-user temp directory via `confstr(_CS_DARWIN_USER_TEMP_DIR)`,
    /// falling back to `"/tmp"` if unavailable or not writable. Never inherits ephemeral session subdirs.
    private static func canonicalSystemTempDirectory() -> String {
        let len = confstr(_CS_DARWIN_USER_TEMP_DIR, nil, 0)
        if len > 0 {
            var buf = [CChar](repeating: 0, count: len)
            if confstr(_CS_DARWIN_USER_TEMP_DIR, &buf, len) > 0 {
                let candidate = String(cString: buf)
                var isDir: ObjCBool = false
                if !candidate.isEmpty,
                   FileManager.default.fileExists(atPath: candidate, isDirectory: &isDir),
                   isDir.boolValue,
                   FileManager.default.isWritableFile(atPath: candidate) {
                    return candidate
                }
            }
        }
        return "/tmp"
    }

    private func buildChildEnvironment() -> [String: String] {
        var env = ProcessInfo.processInfo.environment
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        if StandaloneInstallationCheck.requested {
            // No inherited keys, client paths, proxies or custom Hub endpoints.
            return [
                "HOME": home, "CFFIXED_USER_HOME": home, "TMPDIR": home,
                "LANG": "en_US.UTF-8", "PATH": "/nonexistent",
                "CONTEXT_HUB_DATA_DIR": dataDir.path,
                "RAW_MEMORY_NATIVE_HOST": "1",
                "RAW_MEMORY_DISABLE_WARMUP": "1",
                "RAWMEMORY_UPDATE_CHECK_DISABLED": "1",
                "RAWMEMORY_TELEMETRY_DISABLED": "1",
                "RAW_MEMORY_WORKBENCH_URL": baseURL.absoluteString,
            ]
        }
        let runtimeBinDir = Self.isStandalone
            ? Bundle.main.bundleURL.appendingPathComponent("Contents/Resources/runtime/bin").path
            : dataDir.appendingPathComponent("runtime/bin").path
        var requiredPaths: [String] = [
            runtimeBinDir,
            "\(home)/.local/bin",
        ]
        requiredPaths.append(contentsOf: nvmNodeBinPaths(home: home))
        requiredPaths.append(contentsOf: [
            "\(home)/.volta/bin",
            "\(home)/.fnm/current/bin",
            "\(home)/.local/share/fnm/aliases/default/bin",
            "\(home)/Library/pnpm",
            "\(home)/.local/share/pnpm",
            "\(home)/.bun/bin",
            "/Applications/Antigravity.app/Contents/Resources/app/bin",
            "\(home)/Applications/Antigravity.app/Contents/Resources/app/bin",
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
            "/usr/sbin",
            "/sbin",
        ])
        let existing = (env["PATH"] ?? "").split(separator: ":").map(String.init)
        var merged: [String] = []
        for entry in requiredPaths + existing where !entry.isEmpty && !merged.contains(entry) {
            merged.append(entry)
        }
        env["PATH"] = merged.joined(separator: ":")
        env["CONTEXT_HUB_DATA_DIR"] = dataDir.path
        env["PYTHONUNBUFFERED"] = "1"
        env["RAW_MEMORY_NATIVE_HOST"] = "1"
        if Self.isStandalone {
            // No automatic nightly registration, including when collection is enabled.
            env["RAW_MEMORY_DISABLE_WARMUP"] = "1"
            env["RAWMEMORY_UPDATE_CHECK_DISABLED"] = "1"
        }
        env["RAW_MEMORY_WORKBENCH_URL"] = baseURL.absoluteString
        // Always assign macOS's canonical OS-owned per-user temp directory (never inherit
        // ephemeral shell/sandbox TMPDIR subdirs that may vanish while daemons keep running).
        env.removeValue(forKey: "TEMP")
        env.removeValue(forKey: "TMP")
        env["TMPDIR"] = Self.canonicalSystemTempDirectory()

        let stagedExt = dataDir.appendingPathComponent("extensions/browser/dist")
        if FileManager.default.fileExists(atPath: stagedExt.path) {
            env["CONTEXT_BROWSER_EXT_DIST"] = stagedExt.path
        }
        return env
    }

    private static func isSafeDirectory(atPath path: String) -> Bool {
        var st = stat()
        guard Darwin.lstat(path, &st) == 0 else { return false }
        return (st.st_mode & S_IFMT) == S_IFDIR
    }

    private static func inspectRegularFileOrAbsent(atPath path: String) -> (exists: Bool, isRegular: Bool, size: UInt64) {
        var st = stat()
        if Darwin.lstat(path, &st) != 0 {
            if errno == ENOENT {
                return (false, false, 0)
            }
            return (true, false, 0)
        }
        let isReg = (st.st_mode & S_IFMT) == S_IFREG
        let sz = st.st_size > 0 ? UInt64(st.st_size) : 0
        return (true, isReg, sz)
    }

    private static func writeAllBytes(fd: Int32, buffer: UnsafePointer<UInt8>, count: Int) -> Bool {
        var offset = 0
        while offset < count {
            let written = Darwin.write(fd, buffer.advanced(by: offset), count - offset)
            if written > 0 {
                offset += written
            } else if written < 0 && errno == EINTR {
                continue
            } else {
                return false
            }
        }
        return true
    }

    /// Symlink-refusing in-place copy-truncate rotation (`current + .1 <= 2 * maxBytes`, mode `0o600`).
    /// Safe for continuously running daemons whose stdout/stderr FDs were opened with `O_APPEND`.
    @discardableResult
    static func rotateLogFileInPlaceIfNeeded(
        logDir: URL,
        filename: String,
        maxBytes: UInt64 = EngineManager.maxLogBytes
    ) -> Bool {
        guard maxBytes > 0, isSafeDirectory(atPath: logDir.path) else { return false }
        let logURL = logDir.appendingPathComponent(filename)
        let rotatedURL = logDir.appendingPathComponent("\(filename).1")

        let curInfo = inspectRegularFileOrAbsent(atPath: logURL.path)
        guard curInfo.exists, curInfo.isRegular, curInfo.size >= maxBytes else { return false }
        let rotInfo = inspectRegularFileOrAbsent(atPath: rotatedURL.path)
        if rotInfo.exists && !rotInfo.isRegular {
            return false
        }

        let srcFd = Darwin.open(logURL.path, O_RDWR | O_NOFOLLOW)
        guard srcFd >= 0 else { return false }
        defer { Darwin.close(srcFd) }

        var openStat = stat()
        guard Darwin.fstat(srcFd, &openStat) == 0,
              (openStat.st_mode & S_IFMT) == S_IFREG,
              openStat.st_size >= 0
        else {
            return false
        }
        let fileSize = UInt64(openStat.st_size)
        guard fileSize >= maxBytes else { return false }

        let copyBytes = min(fileSize, maxBytes)
        let startOffset = off_t(fileSize > maxBytes ? fileSize - maxBytes : 0)
        guard Darwin.lseek(srcFd, startOffset, SEEK_SET) == startOffset else { return false }

        let tmpName = ".\(filename).1.\(getpid()).\(UUID().uuidString.prefix(8)).tmp"
        let tmpURL = logDir.appendingPathComponent(tmpName)
        let dstFd = Darwin.open(
            tmpURL.path,
            O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW,
            mode_t(0o600)
        )
        guard dstFd >= 0 else { return false }

        var copyOK = true
        var remaining = copyBytes
        var buf = [UInt8](repeating: 0, count: 65536)
        while remaining > 0 {
            let chunkSize = Int(min(UInt64(buf.count), remaining))
            let bytesRead: Int = buf.withUnsafeMutableBytes { rawBuf in
                guard let base = rawBuf.baseAddress else { return -1 }
                while true {
                    let n = Darwin.read(srcFd, base, chunkSize)
                    if n < 0 && errno == EINTR { continue }
                    return n
                }
            }
            if bytesRead < 0 {
                copyOK = false
                break
            }
            if bytesRead == 0 {
                break
            }
            let wrote = buf.withUnsafeBufferPointer { ptr -> Bool in
                guard let base = ptr.baseAddress else { return false }
                return writeAllBytes(fd: dstFd, buffer: base, count: bytesRead)
            }
            if !wrote {
                copyOK = false
                break
            }
            remaining -= UInt64(bytesRead)
        }

        if copyOK {
            _ = Darwin.fchmod(dstFd, mode_t(0o600))
            if Darwin.fsync(dstFd) != 0 {
                copyOK = false
            }
        }
        Darwin.close(dstFd)

        guard copyOK else {
            _ = Darwin.unlink(tmpURL.path)
            return false
        }

        let rotRecheck = inspectRegularFileOrAbsent(atPath: rotatedURL.path)
        if rotRecheck.exists && !rotRecheck.isRegular {
            _ = Darwin.unlink(tmpURL.path)
            return false
        }
        guard Darwin.rename(tmpURL.path, rotatedURL.path) == 0 else {
            _ = Darwin.unlink(tmpURL.path)
            return false
        }
        _ = Darwin.chmod(rotatedURL.path, mode_t(0o600))

        guard Darwin.ftruncate(srcFd, 0) == 0 else { return false }
        _ = Darwin.fchmod(srcFd, mode_t(0o600))
        return true
    }

    private func hasRunningOwnedProcess(forLogFilename filename: String) -> Bool {
        processStateLock.withLock {
            if filename.hasPrefix("workbench.") {
                return workbenchProcess?.isRunning == true
            }
            if filename.hasPrefix("collectors.") {
                return collectorProcess?.isRunning == true
            }
            return false
        }
    }

    func rotateManagedLogsIfNeeded() {
        let logDir = dataDir.appendingPathComponent("logs")
        let nowUptime = ProcessInfo.processInfo.systemUptime
        processStateLock.withLock {
            lastLogSweepUptime = nowUptime
        }
        for filename in Self.managedDaemonLogFiles {
            logRotationLock.withLock {
                _ = Self.rotateLogFileInPlaceIfNeeded(
                    logDir: logDir,
                    filename: filename,
                    maxBytes: Self.maxLogBytes
                )
            }
        }
    }

    private func shouldRunLogRotationTimerLocked() -> Bool {
        guard !isShuttingDown, !isSystemSleeping, !isDisplaySleeping else { return false }
        return (workbenchProcess?.isRunning == true) || (collectorProcess?.isRunning == true)
    }

    private func syncLogRotationTimerStateLocked() {
        guard shouldRunLogRotationTimerLocked() else {
            logRotationTimer?.cancel()
            logRotationTimer = nil
            return
        }
        if logRotationTimer != nil {
            return
        }
        let timer = DispatchSource.makeTimerSource(queue: logQueue)
        timer.schedule(
            deadline: .now() + Self.logRotationIntervalSec,
            repeating: Self.logRotationIntervalSec,
            leeway: .seconds(Self.logRotationLeewaySec)
        )
        timer.setEventHandler { [weak self] in
            guard let self else { return }
            let shouldSweep = self.processStateLock.withLock {
                self.shouldRunLogRotationTimerLocked()
            }
            guard shouldSweep else { return }
            self.rotateManagedLogsIfNeeded()
        }
        logRotationTimer = timer
        timer.resume()
    }

    private func syncLogRotationTimerState() {
        processStateLock.withLock {
            syncLogRotationTimerStateLocked()
        }
    }

    private func handleLogSleepStateChange(systemSleeping: Bool? = nil, displaySleeping: Bool? = nil) {
        let shouldSweepNow: Bool = processStateLock.withLock {
            if let s = systemSleeping { isSystemSleeping = s }
            if let d = displaySleeping { isDisplaySleeping = d }
            syncLogRotationTimerStateLocked()
            guard shouldRunLogRotationTimerLocked() else { return false }
            let uptime = ProcessInfo.processInfo.systemUptime
            guard (uptime - lastLogSweepUptime) >= Self.logRotationIntervalSec else { return false }
            lastLogSweepUptime = uptime
            return true
        }
        if shouldSweepNow {
            logQueue.async { [weak self] in
                self?.rotateManagedLogsIfNeeded()
            }
        }
    }

    private func ensureLogSleepObserversInstalled() {
        let shouldInstall: Bool = processStateLock.withLock {
            guard !isShuttingDown, !logSleepObserversInstalled else { return false }
            logSleepObserversInstalled = true
            return true
        }
        guard shouldInstall else { return }

        let wsCenter = NSWorkspace.shared.notificationCenter
        let created: [NSObjectProtocol] = [
            wsCenter.addObserver(forName: NSWorkspace.willSleepNotification, object: nil, queue: nil) { [weak self] _ in
                self?.handleLogSleepStateChange(systemSleeping: true)
            },
            wsCenter.addObserver(forName: NSWorkspace.screensDidSleepNotification, object: nil, queue: nil) { [weak self] _ in
                self?.handleLogSleepStateChange(displaySleeping: true)
            },
            wsCenter.addObserver(forName: NSWorkspace.didWakeNotification, object: nil, queue: nil) { [weak self] _ in
                self?.handleLogSleepStateChange(systemSleeping: false)
            },
            wsCenter.addObserver(forName: NSWorkspace.screensDidWakeNotification, object: nil, queue: nil) { [weak self] _ in
                self?.handleLogSleepStateChange(displaySleeping: false)
            },
        ]

        let aborted: Bool = processStateLock.withLock {
            if isShuttingDown {
                logSleepObserversInstalled = false
                return true
            }
            logSleepObservers = created
            return false
        }
        if aborted {
            for obs in created {
                wsCenter.removeObserver(obs)
            }
        }
    }

    private func openAppendLogHandle(_ filename: String) -> FileHandle? {
        let inUseByChild = hasRunningOwnedProcess(forLogFilename: filename)
        let logDir = dataDir.appendingPathComponent("logs")
        return logRotationLock.withLock {
            var dirStat = stat()
            if Darwin.lstat(logDir.path, &dirStat) == 0 {
                guard (dirStat.st_mode & S_IFMT) == S_IFDIR else { return nil }
            } else if errno == ENOENT {
                try? FileManager.default.createDirectory(
                    at: logDir,
                    withIntermediateDirectories: true,
                    attributes: [.posixPermissions: 0o700]
                )
                guard Self.isSafeDirectory(atPath: logDir.path) else { return nil }
            } else {
                return nil
            }

            let logURL = logDir.appendingPathComponent(filename)
            let rotatedURL = logDir.appendingPathComponent("\(filename).1")
            let curInfo = Self.inspectRegularFileOrAbsent(atPath: logURL.path)
            if curInfo.exists && !curInfo.isRegular {
                return nil
            }
            let rotInfo = Self.inspectRegularFileOrAbsent(atPath: rotatedURL.path)
            if rotInfo.exists && !rotInfo.isRegular {
                return nil
            }

            // Rotate logs exceeding 5 MB so disk usage stays bounded (copy-truncate if child holds FD).
            if curInfo.exists && curInfo.size >= Self.maxLogBytes {
                if inUseByChild || curInfo.size > Self.maxLogBytes * 2 {
                    _ = Self.rotateLogFileInPlaceIfNeeded(
                        logDir: logDir,
                        filename: filename,
                        maxBytes: Self.maxLogBytes
                    )
                } else if Darwin.rename(logURL.path, rotatedURL.path) == 0 {
                    _ = Darwin.chmod(rotatedURL.path, mode_t(0o600))
                }
            }

            // Always open with O_APPEND | O_NOFOLLOW so child daemons stay safe across in-place ftruncate.
            let fd = Darwin.open(
                logURL.path,
                O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW,
                mode_t(0o600)
            )
            guard fd >= 0 else { return nil }
            var openStat = stat()
            guard Darwin.fstat(fd, &openStat) == 0,
                  (openStat.st_mode & S_IFMT) == S_IFREG
            else {
                Darwin.close(fd)
                return nil
            }
            _ = Darwin.fchmod(fd, mode_t(0o600))
            return FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        }
    }

    private func isAppShuttingDown() -> Bool {
        processStateLock.withLock { isShuttingDown }
    }

    private func markIntentionalStop(_ proc: ManagedChildProcess) {
        let pid = proc.processIdentifier
        guard pid > 0 else { return }
        processStateLock.withLock {
            _ = intentionalStopPids.insert(pid)
        }
    }

    func appendDiagnosticLog(_ filename: String, tag: String, message: String) {
        let ts = ISO8601DateFormatter().string(from: Date())
        let line = "[\(ts)] [\(tag)] \(message)\n"
        logQueue.async { [weak self] in
            guard let self, let fh = self.openAppendLogHandle(filename) else { return }
            defer { try? fh.close() }
            if let data = line.data(using: .utf8) {
                try? fh.write(contentsOf: data)
            }
        }
    }

    private func appendSupervisorLog(_ filename: String, message: String) {
        appendDiagnosticLog(filename, tag: "RawMemoryApp supervisor", message: message)
    }

    private func handleOwnedWorkbenchExit(_ terminated: ManagedChildProcess) {
        let pid = terminated.processIdentifier
        let status = terminated.terminationStatus
        let reasonRaw = terminated.terminationReason.rawValue

        enum Action {
            case ignore
            case circuitOpen(count: Int)
            case respawn(delaySec: Double, attempt: Int)
        }

        let action: Action = processStateLock.withLock {
            if workbenchProcess === terminated {
                workbenchProcess = nil
            }
            syncLogRotationTimerStateLocked()
            if isShuttingDown || intentionalStopPids.remove(pid) != nil {
                return .ignore
            }
            if workbenchRespawnTask != nil {
                return .ignore
            }
            let now = Date()
            workbenchRestartTimes = workbenchRestartTimes.filter {
                now.timeIntervalSince($0) < Self.supervisorWindowSec
            }
            if workbenchRestartTimes.count >= Self.supervisorMaxRestartsPerWindow {
                return .circuitOpen(count: workbenchRestartTimes.count)
            }
            let attemptIdx = workbenchRestartTimes.count
            let delaySec = min(16.0, pow(2.0, Double(attemptIdx)))
            workbenchRestartTimes.append(now)
            return .respawn(delaySec: delaySec, attempt: attemptIdx + 1)
        }

        if Self.isStandalone {
            // Drop the mounted WebView and native sensors without waiting for
            // the next menu pulse. A fresh child has to prove ownership again.
            Task { @MainActor [weak self] in
                guard let self, !self.isAppShuttingDown(), !self.canContactWorkbench else { return }
                self.onStandaloneWorkbenchExit?()
            }
            let collector: ManagedChildProcess? = processStateLock.withLock {
                guard workbenchProcess == nil, let proc = collectorProcess, proc.isRunning else { return nil }
                intentionalStopPids.insert(proc.processIdentifier)
                collectorProcess = nil
                return proc
            }
            if let collector { terminateProcessGracefully(collector) }
        }
        switch action {
        case .ignore:
            return
        case .circuitOpen(let count):
            let msg = "workbench exited unexpectedly (status=\(status), reason=\(reasonRaw)); circuit breaker open (\(count) restarts within \(Int(Self.supervisorWindowSec))s)"
            appendSupervisorLog("workbench.err.log", message: "workbench pid=\(pid) \(msg)")
            CrashAndFeedbackManager.shared.recordEvent(
                event: "macos_crash",
                severity: "error",
                detail: msg,
                route: "native/workbench_supervisor",
                errorType: "WorkbenchCircuitOpen",
                critical: true
            )
            return
        case .respawn(let delaySec, let attempt):
            appendSupervisorLog(
                "workbench.err.log",
                message: "workbench pid=\(pid) exited unexpectedly (status=\(status), reason=\(reasonRaw)); scheduling self-heal respawn in \(Int(delaySec))s (attempt \(attempt)/\(Self.supervisorMaxRestartsPerWindow))"
            )
            let task = Task { [weak self] in
                guard let self else { return }
                defer {
                    self.processStateLock.withLock {
                        self.workbenchRespawnTask = nil
                    }
                }
                try? await Task.sleep(nanoseconds: UInt64(delaySec * 1_000_000_000))
                guard !Task.isCancelled, !self.isAppShuttingDown() else { return }
                _ = await self.ensureRunning(preferAppOwned: true)
            }
            processStateLock.withLock {
                if isShuttingDown {
                    task.cancel()
                } else {
                    workbenchRespawnTask = task
                }
            }
        }
    }

    private func handleOwnedCollectorsExit(_ terminated: ManagedChildProcess) {
        let pid = terminated.processIdentifier
        let status = terminated.terminationStatus
        let reasonRaw = terminated.terminationReason.rawValue

        let action: CollectorRestartGate.Action = processStateLock.withLock {
            defer { syncLogRotationTimerStateLocked() }
            let intentional = intentionalStopPids.remove(pid) != nil
            guard collectorProcess === terminated else { return .ignore }
            collectorProcess = nil
            guard !isShuttingDown, !intentional else { return .ignore }
            let action = collectorGate.unexpectedExit(at: ProcessInfo.processInfo.systemUptime)
            collectorRespawnTask?.cancel()
            collectorRespawnTask = nil
            if case .respawn(let delay, _) = action {
                collectorRespawnTask = Task { [weak self] in
                    try? await Task.sleep(nanoseconds: UInt64(delay * 1_000_000_000))
                    guard !Task.isCancelled else { return }
                    await self?.ensureCollectorsRunning()
                }
            }
            return action
        }

        switch action {
        case .ignore:
            return
        case .circuitOpen(let count):
            let msg = "collectors exited unexpectedly (status=\(status), reason=\(reasonRaw)); circuit breaker open (\(count) restarts within \(Int(Self.supervisorWindowSec))s)"
            appendSupervisorLog("collectors.err.log", message: "collectors pid=\(pid) \(msg)")
            CrashAndFeedbackManager.shared.recordEvent(
                event: "macos_crash",
                severity: "error",
                detail: msg,
                route: "native/collectors_supervisor",
                errorType: "CollectorsCircuitOpen",
                critical: true
            )
            CrashAndFeedbackManager.shared.reportNativeErrorToLocalTelemetry(
                event: "macos_crash",
                severity: "critical",
                errorType: "CollectorsCircuitOpen",
                message: msg,
                route: "native/collectors_supervisor",
                alreadyRecorded: true
            )
            return
        case .respawn(let delaySec, let attempt):
            appendSupervisorLog(
                "collectors.err.log",
                message: "collectors pid=\(pid) exited unexpectedly (status=\(status), reason=\(reasonRaw)); scheduling self-heal respawn in \(Int(delaySec))s (attempt \(attempt)/\(Self.supervisorMaxRestartsPerWindow))"
            )
        }
    }

    private func spawnOwnedWorkbench(bin: URL) -> Bool {
        let proc = ManagedChildProcess()
        proc.executableURL = bin
        proc.currentDirectoryURL = dataDir
        if Self.isStandalone {
            proc.arguments = [
                "-IBu", "-m", "context_eval.desktop_setup", "workbench",
                "--data-dir", dataDir.path,
                "--host", "127.0.0.1",
                "--port", String(port),
            ] + (collectionEnabled ? ["--enable-collector-probes"] : [])
        } else {
            proc.arguments = [
                "workbench",
                "--data-dir", dataDir.path,
                "--host", "127.0.0.1",
                "--port", String(port),
            ]
        }
        proc.environment = buildChildEnvironment()

        let outFH = openAppendLogHandle("workbench.out.log")
        let errFH = openAppendLogHandle("workbench.err.log")
        proc.standardOutput = outFH ?? FileHandle.nullDevice
        proc.standardError = errFH ?? FileHandle.nullDevice
        proc.terminationHandler = { [weak self] terminated in
            self?.handleOwnedWorkbenchExit(terminated)
        }

        let shouldAbortBeforeSpawn: Bool = processStateLock.withLock {
            isShuttingDown || (workbenchProcess?.isRunning == true)
        }
        if shouldAbortBeforeSpawn {
            proc.terminationHandler = nil
            try? outFH?.close()
            try? errFH?.close()
            return false
        }

        do {
            try proc.run()
            let abortedAfterSpawn: Bool = processStateLock.withLock {
                if isShuttingDown {
                    if proc.processIdentifier > 0 {
                        intentionalStopPids.insert(proc.processIdentifier)
                    }
                    return true
                }
                self.workbenchProcess = proc
                return false
            }
            try? outFH?.close()
            try? errFH?.close()
            if abortedAfterSpawn {
                terminateProcessGracefully(proc)
                return false
            }
            ensureLogSleepObserversInstalled()
            syncLogRotationTimerState()
            return true
        } catch {
            proc.terminationHandler = nil
            try? outFH?.close()
            try? errFH?.close()
            return false
        }
    }

    // Publish ownership and debit the retry atomically with posix_spawn.
    // Even an immediate exit is delivered asynchronously on the reap queue.
    private func spawnOwnedCollectors(bin: URL) -> Bool {
        let proc = ManagedChildProcess()
        proc.executableURL = bin
        proc.currentDirectoryURL = dataDir
        let intervalInt = ProcessInfo.processInfo.isLowPowerModeEnabled ? 180 : 60
        if Self.isStandalone {
            proc.arguments = [
                "-IBu", "-m", "context_eval.desktop_setup", "watch-collect-only",
                "--data-dir", dataDir.path,
                "--collector", Self.defaultWatchCollectors,
                "--interval", String(intervalInt),
                "--asr-mode", "existing_only",
            ]
        } else {
            proc.arguments = [
                "--data-dir", dataDir.path,
                "watch",
                "--collector", Self.defaultWatchCollectors,
                "--interval", String(intervalInt),
            ]
        }
        proc.environment = buildChildEnvironment()

        let outFH = openAppendLogHandle("collectors.out.log")
        let errFH = openAppendLogHandle("collectors.err.log")
        proc.standardOutput = outFH ?? FileHandle.nullDevice
        proc.standardError = errFH ?? FileHandle.nullDevice
        proc.terminationHandler = { [weak self] in self?.handleOwnedCollectorsExit($0) }

        defer {
            try? outFH?.close()
            try? errFH?.close()
        }
        do {
            let started = try processStateLock.withLock {
                guard !isShuttingDown, collectorProcess == nil, permitsCollectorStartLocked() else { return false }
                if Self.isStandalone {
                    guard let owned = workbenchProcess,
                          owned === verifiedWorkbenchProcess, owned.isRunning else { return false }
                }
                try proc.run()
                collectorProcess = proc
                collectorIntervalSec = intervalInt
                collectorGate.started(at: ProcessInfo.processInfo.systemUptime)
                return true
            }
            guard started else { return false }
            ensureLogSleepObserversInstalled()
            syncLogRotationTimerState()
            return true
        } catch {
            proc.terminationHandler = nil
            return false
        }
    }

    private func launchctlDomain() -> String {
        "gui/\(getuid())"
    }

    private func runLaunchctl(_ args: [String]) async -> Int32 {
        await Task.detached(priority: .utility) {
            let proc = Process()
            proc.executableURL = URL(fileURLWithPath: "/bin/launchctl")
            proc.arguments = args
            proc.standardOutput = FileHandle.nullDevice
            proc.standardError = FileHandle.nullDevice
            do {
                try proc.run()
                proc.waitUntilExit()
                return proc.terminationStatus
            } catch {
                return 1
            }
        }.value
    }

    private func isLaunchAgentLoaded(_ label: String) async -> Bool {
        let rc = await runLaunchctl(["print", "\(launchctlDomain())/\(label)"])
        return rc == 0
    }

    private func bootoutLaunchAgent(_ label: String) async {
        _ = await runLaunchctl(["bootout", "\(launchctlDomain())/\(label)"])
    }

    /// Fast check for leftover conflicting Workbench/Collectors LaunchAgent plists so steady-state
    /// refreshes do not spawn `launchctl` subprocesses when no conflict exists.
    func hasConflictingBackgroundLaunchAgentPlists() -> Bool {
        guard !Self.isStandalone else { return false }
        let agentsDir = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/LaunchAgents", isDirectory: true)
        for label in [Self.workbenchAgentLabel, Self.collectorsAgentLabel] {
            let plistURL = agentsDir.appendingPathComponent("\(label).plist")
            if let attrs = try? FileManager.default.attributesOfItem(atPath: plistURL.path),
               (attrs[.type] as? FileAttributeType) == .typeRegular
            {
                return true
            }
        }
        return false
    }

    /// Prevent port :8765 / collector double-start races on macOS login when Raw Memory.app
    /// manages login auto-start via SMAppService.mainApp (keeps nightly AutoDream plist intact).
    func disableConflictingBackgroundLaunchAgents() async {
        guard !Self.isStandalone else { return }
        let agentsDir = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/LaunchAgents", isDirectory: true)
        for label in [Self.workbenchAgentLabel, Self.collectorsAgentLabel] {
            await bootoutLaunchAgent(label)
            let plistURL = agentsDir.appendingPathComponent("\(label).plist")
            if let attrs = try? FileManager.default.attributesOfItem(atPath: plistURL.path),
               (attrs[.type] as? FileAttributeType) == .typeRegular
            {
                try? FileManager.default.removeItem(at: plistURL)
            }
        }
    }

    private func waitUntilPortReleased(maxAttempts: Int) async -> Bool {
        for _ in 0..<maxAttempts {
            if !(await checkHealth()) {
                return true
            }
            try? await Task.sleep(nanoseconds: 200_000_000)
        }
        return false
    }

    private func waitForHealth(
        maxAttempts: Int = EngineManager.defaultHealthWaitMaxAttempts,
        timeoutSeconds: TimeInterval = EngineManager.defaultColdStartHealthTimeoutSec,
        ownedProcess: ManagedChildProcess? = nil
    ) async -> Bool {
        let attempts = max(1, maxAttempts)
        let deadline = ProcessInfo.processInfo.systemUptime + max(1.0, timeoutSeconds)
        for attempt in 0..<attempts {
            if Task.isCancelled || isAppShuttingDown() { return false }
            if await checkHealth() {
                return !Task.isCancelled && !isAppShuttingDown()
            }
            if let proc = ownedProcess, !proc.isRunning {
                return false
            }
            if attempt + 1 >= attempts || ProcessInfo.processInfo.systemUptime >= deadline {
                break
            }
            do {
                try await Task.sleep(nanoseconds: Self.healthPollIntervalNs)
            } catch {
                return false
            }
        }
        return false
    }

    /// Return the isolated child process group ID safe to signal (`kill(-pgid, sig)`), or `nil`
    /// if signaling the process group could ever target RawMemoryApp (`pgid == getpgrp()`) or an
    /// invalid/non-child group (`pid <= 1`, `pgid != childPid`).
    static func safeProcessGroupToSignal(
        childPid: pid_t,
        knownPgid: pid_t = 0,
        livePgid: pid_t? = nil,
        selfPgid: pid_t = Darwin.getpgrp(),
        selfPid: pid_t = Darwin.getpid()
    ) -> pid_t? {
        guard childPid > 1 else { return nil }
        let resolvedPgid: pid_t
        if let live = livePgid {
            resolvedPgid = live
        } else {
            let queried = Darwin.getpgid(childPid)
            resolvedPgid = queried > 0 ? queried : knownPgid
        }
        guard resolvedPgid > 1,
              resolvedPgid == childPid,
              resolvedPgid != selfPgid,
              resolvedPgid != selfPid
        else {
            return nil
        }
        return resolvedPgid
    }

    /// Return true if any process in the isolated child process group `pgid` is still alive.
    static func hasLiveProcessInGroup(
        _ pgid: pid_t,
        selfPgid: pid_t = Darwin.getpgrp(),
        selfPid: pid_t = Darwin.getpid()
    ) -> Bool {
        guard pgid > 1, pgid != selfPgid, pgid != selfPid else { return false }
        if Darwin.kill(-pgid, 0) == 0 {
            return true
        }
        return errno == EPERM
    }

    @discardableResult
    static func signalProcessGroupIfSafe(
        childPid: pid_t,
        knownPgid: pid_t,
        signal: Int32,
        selfPgid: pid_t = Darwin.getpgrp(),
        selfPid: pid_t = Darwin.getpid()
    ) -> Bool {
        guard let pgid = safeProcessGroupToSignal(
            childPid: childPid,
            knownPgid: knownPgid,
            selfPgid: selfPgid,
            selfPid: selfPid
        ) else {
            return false
        }
        return Darwin.kill(-pgid, signal) == 0
    }

    private func terminateProcessGracefullyAsync(_ proc: ManagedChildProcess) async {
        let pid = proc.processIdentifier
        let pgid = Self.safeProcessGroupToSignal(
            childPid: pid,
            knownPgid: proc.processGroupIdentifier
        )
        guard proc.isRunning || (pgid.map { Self.hasLiveProcessInGroup($0) } ?? false) else { return }
        if let pgid {
            _ = Darwin.kill(-pgid, SIGTERM)
        }
        if proc.isRunning {
            proc.terminate()
        }
        let deadline = Date().addingTimeInterval(1.5)
        while (proc.isRunning || (pgid.map { Self.hasLiveProcessInGroup($0) } ?? false))
              && Date() < deadline
        {
            try? await Task.sleep(nanoseconds: 50_000_000)
        }
        let groupStillAlive = pgid.map { Self.hasLiveProcessInGroup($0) } ?? false
        if proc.isRunning || groupStillAlive {
            if let pgid {
                _ = Darwin.kill(-pgid, SIGKILL)
            }
            if proc.isRunning && pid > 0 {
                kill(pid, SIGKILL)
            }
            let killDeadline = Date().addingTimeInterval(0.6)
            while (proc.isRunning || (pgid.map { Self.hasLiveProcessInGroup($0) } ?? false))
                  && Date() < killDeadline
            {
                try? await Task.sleep(nanoseconds: 50_000_000)
            }
        }
    }

    func terminateManagedProcessesForTesting(
        _ procs: [ManagedChildProcess],
        gracefulTimeout: TimeInterval = 1.5,
        killTimeout: TimeInterval = 0.5
    ) {
        terminateProcessesGracefully(
            procs,
            gracefulTimeout: gracefulTimeout,
            killTimeout: killTimeout
        )
    }

    private func terminateProcessesGracefully(
        _ procs: [ManagedChildProcess],
        gracefulTimeout: TimeInterval = 1.5,
        killTimeout: TimeInterval = 0.5
    ) {
        let running = procs.filter {
            $0.isRunning || Self.hasLiveProcessInGroup($0.processGroupIdentifier)
        }
        guard !running.isEmpty else { return }
        let trackedPgids: [(pid: pid_t, pgid: pid_t)] = running.compactMap { proc in
            let pid = proc.processIdentifier
            guard let pgid = Self.safeProcessGroupToSignal(
                childPid: pid,
                knownPgid: proc.processGroupIdentifier
            ) else {
                return nil
            }
            return (pid, pgid)
        }
        // Signal SIGTERM upfront to every owned child and its isolated process group in parallel
        // so collector, workbench, and grandchildren (e.g. cloudflared) shut down concurrently
        // within a single bounded wait loop (~1.5s vs 4.2s sequential).
        for proc in running where proc.isRunning {
            let pid = proc.processIdentifier
            _ = Self.signalProcessGroupIfSafe(
                childPid: pid,
                knownPgid: proc.processGroupIdentifier,
                signal: SIGTERM
            )
            proc.terminate()
        }
        for entry in trackedPgids where Self.hasLiveProcessInGroup(entry.pgid) {
            _ = Darwin.kill(-entry.pgid, SIGTERM)
        }
        let termDeadline = ProcessInfo.processInfo.systemUptime + max(0.1, gracefulTimeout)
        while running.contains(where: { $0.isRunning })
              || trackedPgids.contains(where: { Self.hasLiveProcessInGroup($0.pgid) })
        {
            if ProcessInfo.processInfo.systemUptime >= termDeadline { break }
            Thread.sleep(forTimeInterval: 0.05)
        }
        let survivors = running.filter { $0.isRunning }
        let survivingPgids = trackedPgids.filter { Self.hasLiveProcessInGroup($0.pgid) }
        if !survivors.isEmpty || !survivingPgids.isEmpty {
            for proc in survivors {
                let pid = proc.processIdentifier
                if pid > 0 && proc.isRunning {
                    _ = Self.signalProcessGroupIfSafe(
                        childPid: pid,
                        knownPgid: proc.processGroupIdentifier,
                        signal: SIGKILL
                    )
                    kill(pid, SIGKILL)
                }
            }
            for entry in survivingPgids {
                _ = Self.signalProcessGroupIfSafe(
                    childPid: entry.pid,
                    knownPgid: entry.pgid,
                    signal: SIGKILL
                )
            }
            let killDeadline = ProcessInfo.processInfo.systemUptime + max(0.1, killTimeout)
            while survivors.contains(where: { $0.isRunning })
                  || survivingPgids.contains(where: { Self.hasLiveProcessInGroup($0.pgid) })
            {
                if ProcessInfo.processInfo.systemUptime >= killDeadline { break }
                Thread.sleep(forTimeInterval: 0.05)
            }
        }
    }

    private func terminateProcessGracefully(_ proc: ManagedChildProcess) {
        terminateProcessesGracefully([proc])
    }

    func stopOwnedProcesses() {
        let (owned, timer, observers): ([ManagedChildProcess], DispatchSourceTimer?, [NSObjectProtocol]) = processStateLock.withLock {
            isShuttingDown = true
            let activeTimer = logRotationTimer
            logRotationTimer = nil
            let obs = logSleepObservers
            logSleepObservers.removeAll()
            logSleepObserversInstalled = false
            collectorsStartTask?.cancel()
            collectorsStartTask = nil
            workbenchRespawnTask?.cancel()
            workbenchRespawnTask = nil
            collectorRespawnTask?.cancel()
            collectorRespawnTask = nil
            var procs: [ManagedChildProcess] = []
            if let cp = collectorProcess {
                if cp.processIdentifier > 0 {
                    intentionalStopPids.insert(cp.processIdentifier)
                }
                procs.append(cp)
                collectorProcess = nil
            }
            if let wp = workbenchProcess {
                if wp.processIdentifier > 0 {
                    intentionalStopPids.insert(wp.processIdentifier)
                }
                procs.append(wp)
                workbenchProcess = nil
            }
            return (procs, activeTimer, obs)
        }
        timer?.cancel()
        if !observers.isEmpty {
            let wsCenter = NSWorkspace.shared.notificationCenter
            for obs in observers {
                wsCenter.removeObserver(obs)
            }
        }
        terminateProcessesGracefully(owned)
    }

    func fetchChannelCounts() async -> ChannelCountsSummary? {
        guard canContactWorkbench else { return nil }
        let url = baseURL.appendingPathComponent("api/channels/status")
        do {
            let (data, resp) = try await session.data(from: url)
            guard (resp as? HTTPURLResponse)?.statusCode == 200,
                  let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let channels = obj["channels"] as? [[String: Any]]
            else { return nil }
            var out = ChannelCountsSummary()
            for ch in channels {
                guard let src = ch["source"] as? String,
                      let counts = ch["counts"] as? [String: Any]
                else { continue }
                let tot = counts["total"] as? Int ?? 0
                let isPlugin = (ch["is_plugin"] as? Bool) ?? false
                out.total += tot
                if isPlugin {
                    out.plugins += tot
                } else {
                    switch src {
                    case "browser": out.browser = tot
                    case "clipboard": out.clipboard = tot
                    case "ai_chat": out.aiChat = tot
                    case "voice": out.voice = tot
                    case "window": out.window = tot
                    default: break
                    }
                }
            }
            return out
        } catch {
            return nil
        }
    }

    func fetchCaptureAlerts() async -> CaptureAlertSummary? {
        guard canContactWorkbench, collectionEnabled else { return nil }
        var request = URLRequest(url: baseURL.appendingPathComponent("api/todos/sources/alerts"))
        request.setValue("todos", forHTTPHeaderField: "X-Raw-Memory-Workbench")
        request.cachePolicy = .reloadIgnoringLocalCacheData
        request.timeoutInterval = 2
        guard let (data, response) = try? await session.data(for: request),
              (response as? HTTPURLResponse)?.statusCode == 200, data.count <= 1024,
              let summary = try? JSONDecoder().decode(CaptureAlertSummary.self, from: data),
              summary.isFresh(at: Date()) else { return nil }
        return summary
    }

    func fetchMenuBarPulse(recentLimit: Int = 3, mode: String = "full") async -> MenuBarPulse? {
        guard canContactWorkbench else { return nil }
        var comps = URLComponents(url: baseURL.appendingPathComponent("api/menubar/pulse"), resolvingAgainstBaseURL: false)
        comps?.queryItems = [
            URLQueryItem(name: "recent_limit", value: String(recentLimit)),
            URLQueryItem(name: "mode", value: mode),
        ]
        guard let url = comps?.url else { return nil }
        do {
            let (data, resp) = try await session.data(from: url)
            guard (resp as? HTTPURLResponse)?.statusCode == 200,
                  let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any]
            else { return nil }

            if Self.isStandalone {
                guard canContactWorkbench, let expectedPid = ownedWorkbenchPid(),
                      (obj["pid"] as? Int) == expectedPid else { return nil }
            }
            var out = MenuBarPulse()
            out.loaded = true
            out.engineHostMode = obj["engine_host_mode"] as? String ?? ""
            out.todayTotal = obj["today_total"] as? Int ?? 0
            out.totalEvents = obj["total_events"] as? Int ?? 0
            out.mv3Connected = obj["mv3_connected"] as? Bool ?? false

            if let chArr = obj["channels"] as? [[String: Any]] {
                out.channels = chArr.compactMap { row in
                    guard let src = row["source"] as? String else { return nil }
                    return PulseChannelItem(
                        source: src,
                        label: row["label"] as? String ?? src,
                        today: row["today"] as? Int ?? 0,
                        total: row["total"] as? Int ?? 0,
                        lastTStart: (row["last_t_start"] as? NSNumber)?.int64Value ?? 0,
                        route: row["route"] as? String ?? "channels/\(src)"
                    )
                }
            }

            if let pl = obj["plugins"] as? [String: Any] {
                out.enabledPluginCount = pl["enabled_count"] as? Int ?? 0
                out.pluginToday = pl["today"] as? Int ?? 0
                out.pluginTotal = pl["total"] as? Int ?? 0
                out.pluginLastTStart = (pl["last_t_start"] as? NSNumber)?.int64Value ?? 0
                if let dArr = pl["daemons"] as? [[String: Any]] {
                    out.pluginDaemons = dArr.compactMap { row in
                        guard let pidStr = row["id"] as? String else { return nil }
                        return PulseDaemonItem(
                            id: pidStr,
                            name: row["name"] as? String ?? pidStr,
                            source: row["source"] as? String ?? "",
                            running: row["running"] as? Bool ?? false,
                            pid: row["pid"] as? Int,
                            today: row["today"] as? Int ?? 0,
                            lastTStart: (row["last_t_start"] as? NSNumber)?.int64Value ?? 0,
                            cpuPct: (row["cpu_pct"] as? NSNumber)?.doubleValue ?? 0,
                            rssMb: (row["rss_mb"] as? NSNumber)?.doubleValue ?? 0
                        )
                    }
                }
            }

            if let ag = obj["agents"] as? [String: Any] {
                var ah = PulseAgentsHealth()
                ah.binaryReady = ag["binary_ready"] as? Bool ?? true
                ah.connectedCount = ag["connected_count"] as? Int ?? 0
                ah.installedCount = ag["installed_count"] as? Int ?? 0
                ah.liveSessionCount = ag["live_session_count"] as? Int ?? 0
                ah.connectedNames = ag["connected_names"] as? [String] ?? []
                ah.remoteEnabled = ag["remote_enabled"] as? Bool ?? false
                ah.remoteActiveGrants = ag["remote_active_grants"] as? Int ?? 0
                ah.remotePublicUrl = ag["remote_public_url"] as? String ?? ""
                ah.shareableMemories = ag["shareable_memories"] as? Int ?? 0
                ah.shareableDecisions = ag["shareable_decisions"] as? Int ?? 0
                if let cArr = ag["clients"] as? [[String: Any]] {
                    ah.clients = cArr.compactMap { row in
                        guard let cid = row["id"] as? String else { return nil }
                        return PulseAgentClient(
                            id: cid,
                            name: row["name"] as? String ?? cid,
                            connected: row["connected"] as? Bool ?? false,
                            live: row["live"] as? Bool ?? false,
                            sessions: row["sessions"] as? Int ?? 0
                        )
                    }
                }
                out.agents = ah
            }

            if let rs = obj["resources"] as? [String: Any] {
                var rh = PulseResourcesHealth()
                rh.level = rs["level"] as? String ?? "normal"
                rh.warning = rs["warning"] as? String ?? ""
                rh.totalCpuPct = (rs["total_cpu_pct"] as? NSNumber)?.doubleValue ?? 0
                rh.totalRssMb = (rs["total_rss_mb"] as? NSNumber)?.doubleValue ?? 0
                rh.coreCpuPct = (rs["core_cpu_pct"] as? NSNumber)?.doubleValue ?? 0
                rh.coreRssMb = (rs["core_rss_mb"] as? NSNumber)?.doubleValue ?? 0
                rh.pluginCpuPct = (rs["plugin_cpu_pct"] as? NSNumber)?.doubleValue ?? 0
                rh.pluginRssMb = (rs["plugin_rss_mb"] as? NSNumber)?.doubleValue ?? 0
                if let pArr = rs["processes"] as? [[String: Any]] {
                    rh.processes = pArr.compactMap { row in
                        guard let rid = row["id"] as? String else { return nil }
                        return PulseProcessUsage(
                            id: rid,
                            pluginId: row["plugin_id"] as? String ?? "",
                            label: row["label"] as? String ?? rid,
                            kind: row["kind"] as? String ?? "core",
                            cpuPct: (row["cpu_pct"] as? NSNumber)?.doubleValue ?? 0,
                            rssMb: (row["rss_mb"] as? NSNumber)?.doubleValue ?? 0,
                            count: row["count"] as? Int ?? 1
                        )
                    }
                }
                if let dk = rs["disk"] as? [String: Any] {
                    rh.disk = PulseDiskUsage(
                        dbMb: (dk["db_mb"] as? NSNumber)?.doubleValue ?? 0,
                        coreMb: (dk["core_mb"] as? NSNumber)?.doubleValue ?? 0,
                        modelsMb: (dk["models_mb"] as? NSNumber)?.doubleValue ?? 0,
                        inboxMb: (dk["inbox_mb"] as? NSNumber)?.doubleValue ?? 0,
                        otherMb: (dk["other_mb"] as? NSNumber)?.doubleValue ?? 0,
                        totalMb: (dk["total_mb"] as? NSNumber)?.doubleValue ?? 0
                    )
                }
                out.resources = rh
            }

            if let vt = obj["vault"] as? [String: Any] {
                out.vault = PulseVaultHealth(
                    initialized: vt["initialized"] as? Bool ?? false,
                    unlocked: vt["unlocked"] as? Bool ?? false,
                    blindDelegateArmed: vt["blind_delegate_armed"] as? Bool ?? false,
                    blindApprovalMode: vt["blind_approval_mode"] as? String ?? "natural_language",
                    pendingRequests: vt["pending_requests"] as? Int ?? 0
                )
            }

            if let up = obj["update"] as? [String: Any] {
                out.update = Self.parseAppUpdate(up)
            }

            if let rArr = obj["recent"] as? [[String: Any]] {
                out.recent = rArr.compactMap { row in
                    guard let rid = row["id"] as? String else { return nil }
                    let masked = row["masked"] as? Bool ?? true
                    return PulseRecentItem(
                        id: rid,
                        source: row["source"] as? String ?? "",
                        sourceLabel: row["source_label"] as? String ?? "",
                        kind: row["kind"] as? String ?? "",
                        title: masked ? "受限记录，内容已隐藏" : (row["title"] as? String ?? ""),
                        masked: masked,
                        tStart: (row["t_start"] as? NSNumber)?.int64Value ?? 0,
                        route: row["route"] as? String ?? "today"
                    )
                }
            }
            return out
        } catch {
            return nil
        }
    }

    private static func parseAppUpdate(_ obj: [String: Any]) -> PulseAppUpdate {
        PulseAppUpdate(
            currentVersion: obj["current_version"] as? String ?? "",
            latestVersion: obj["latest_version"] as? String ?? "",
            updateAvailable: obj["update_available"] as? Bool ?? false,
            dismissed: obj["dismissed"] as? Bool ?? false,
            releaseNotes: obj["release_notes"] as? String ?? "",
            releaseUrl: obj["release_url"] as? String ?? "https://rawmemory.app/beta",
            checked: obj["checked"] as? Bool ?? false,
            offline: obj["offline"] as? Bool ?? false
        )
    }

    func checkAppUpdate(force: Bool = false) async -> PulseAppUpdate? {
        guard canContactWorkbench else { return nil }
        var comps = URLComponents(url: baseURL.appendingPathComponent("api/v1/app/update"), resolvingAgainstBaseURL: false)
        comps?.queryItems = [URLQueryItem(name: "force", value: force ? "true" : "false")]
        guard let url = comps?.url else { return nil }
        var req = URLRequest(url: url)
        req.timeoutInterval = force ? 8.0 : 3.5
        do {
            let (data, resp) = try await syncSession.data(for: req)
            guard (resp as? HTTPURLResponse)?.statusCode == 200,
                  let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any]
            else { return nil }
            return Self.parseAppUpdate(obj)
        } catch {
            return nil
        }
    }

    func dismissAppUpdate(version: String) async -> PulseAppUpdate? {
        guard canContactWorkbench else { return nil }
        let url = baseURL.appendingPathComponent("api/v1/app/update/dismiss")
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["version": version])
        do {
            let (data, resp) = try await syncSession.data(for: req)
            guard (resp as? HTTPURLResponse)?.statusCode == 200,
                  let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any]
            else { return nil }
            return Self.parseAppUpdate(obj)
        } catch {
            return nil
        }
    }

    func startPluginDaemon(pluginId: String) async -> Bool {
        guard canContactWorkbench else { return false }
        let url = baseURL.appendingPathComponent("api/plugins/\(pluginId)/daemon/start")
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        do {
            let (_, resp) = try await syncSession.data(for: req)
            return (resp as? HTTPURLResponse)?.statusCode == 200
        } catch {
            return false
        }
    }

    func stopPluginDaemon(pluginId: String) async -> Bool {
        guard canContactWorkbench else { return false }
        let url = baseURL.appendingPathComponent("api/plugins/\(pluginId)/daemon/stop")
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        do {
            let (data, resp) = try await session.data(for: req)
            guard (resp as? HTTPURLResponse)?.statusCode == 200 else { return false }
            if let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               let ok = obj["ok"] as? Bool
            {
                return ok
            }
            return true
        } catch {
            return false
        }
    }

    func testAgentMCPHandshake() async -> AgentHandshakeResult {
        guard canContactWorkbench else {
            return AgentHandshakeResult(ok: false, toolCount: 0, latencyMs: 0, error: "独立版未连接自有引擎", checkedAt: Date())
        }
        let url = baseURL.appendingPathComponent("api/agents/test")
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.timeoutInterval = 12.0
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["include_pack": false])
        do {
            let (data, resp) = try await session.data(for: req)
            guard (resp as? HTTPURLResponse)?.statusCode == 200,
                  let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any]
            else {
                return AgentHandshakeResult(ok: false, toolCount: 0, latencyMs: 0, error: "服务响应异常", checkedAt: Date())
            }
            let h = obj["handshake"] as? [String: Any] ?? [:]
            let ok = (obj["ok"] as? Bool) ?? (h["ok"] as? Bool) ?? false
            let tools = h["tool_count"] as? Int ?? 0
            let lat = Int((h["latency_ms"] as? Double ?? 0).rounded())
            let err = h["error"] as? String ?? ""
            return AgentHandshakeResult(ok: ok, toolCount: tools, latencyMs: lat, error: err, checkedAt: Date())
        } catch {
            return AgentHandshakeResult(
                ok: false,
                toolCount: 0,
                latencyMs: 0,
                error: error.localizedDescription,
                checkedAt: Date()
            )
        }
    }

    func triggerCollectorSync(_ collector: String) async -> Bool {
        guard canContactWorkbench else { return false }
        let url = baseURL.appendingPathComponent("api/channels/sync")
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        let body: [String: Any] = ["collector": collector, "since_days": 14.0]
        req.httpBody = try? JSONSerialization.data(withJSONObject: body)
        do {
            let (_, resp) = try await syncSession.data(for: req)
            return (resp as? HTTPURLResponse)?.statusCode == 200
        } catch {
            return false
        }
    }

    /// Push native sensor RawEvents directly to local `:8765/api/v2/events/batch` in safe chunks.
    func ingestBatchWithStats(_ events: [[String: Any]], chunkSize: Int = 100) async -> BatchIngestStats {
        guard canContactWorkbench else {
            return BatchIngestStats(ok: false, created: 0, existing: 0)
        }
        guard !events.isEmpty else {
            return BatchIngestStats(ok: true, created: 0, existing: 0)
        }
        let url = baseURL.appendingPathComponent("api/v2/events/batch")
        var totalCreated = 0
        var totalExisting = 0
        var allOK = true

        var idx = 0
        while idx < events.count {
            let end = min(idx + max(1, chunkSize), events.count)
            let slice = Array(events[idx..<end])
            idx = end

            // Recheck after a service restart, before sending any device-bound contents.
            if slice.contains(where: { ($0["privacy"] as? [String: Any])?["device_bound"] as? Bool == true }) {
                let health = await fetchHealth()
                guard health.ok, health.deviceBoundSupported, canContactWorkbench else {
                    return BatchIngestStats(ok: false, created: totalCreated, existing: totalExisting)
                }
            }

            var req = URLRequest(url: url)
            req.httpMethod = "POST"
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            let payload: [String: Any] = ["events": slice]
            guard let body = try? JSONSerialization.data(withJSONObject: payload) else {
                allOK = false
                continue
            }
            req.httpBody = body
            do {
                let (data, resp) = try await session.data(for: req)
                guard let http = resp as? HTTPURLResponse, (200...299).contains(http.statusCode),
                      let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
                else {
                    allOK = false
                    continue
                }
                if slice.contains(where: { $0["source"] as? String == "window" }),
                   !BatchIngestStats.confirmsWindowBatch(obj, expected: slice.count) {
                    return BatchIngestStats(ok: false, created: totalCreated, existing: totalExisting)
                }
                totalCreated += obj["created"] as? Int ?? 0
                totalExisting += obj["existing"] as? Int ?? 0
            } catch {
                allOK = false
            }
        }
        return BatchIngestStats(ok: allOK, created: totalCreated, existing: totalExisting)
    }

    @discardableResult
    func ingestBatch(_ events: [[String: Any]]) async -> Int {
        await ingestBatchWithStats(events).created
    }

    static func sha256Prefix(_ text: String, length: Int = 20) -> String {
        let digest = SHA256.hash(data: Data(text.utf8))
        let hex = digest.map { String(format: "%02x", $0) }.joined()
        return String(hex.prefix(length))
    }

    static func defaultDeviceID() -> String {
        Host.current().localizedName ?? ProcessInfo.processInfo.hostName.split(separator: ".").first.map(String.init) ?? "mac-local"
    }
}
