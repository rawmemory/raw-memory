import Darwin
import Foundation

enum StandaloneConnectionResult {
    case connected, existing, protectedSettings, failed, moveApp
}

enum StandaloneSetup {
    private static let activeChildrenLock = NSLock()
    private static var activeChildren: [ObjectIdentifier: Process] = [:]
    private static var cancelledChildKeys: Set<ObjectIdentifier> = []
    private static var isShuttingDown = false
    private static let setupTimeoutSeconds: TimeInterval = 30.0
    private static let sigkillGraceSeconds: TimeInterval = 2.0

    private static func canBindIPv4Loopback(port: UInt16) -> Bool {
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { return false }
        defer { close(fd) }
        // Deliberately omit SO_REUSEADDR so binding 127.0.0.1:port fails with EADDRINUSE
        // when another service is already bound to 0.0.0.0:port or 127.0.0.1:port.
        var address = sockaddr_in()
        address.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        address.sin_family = sa_family_t(AF_INET)
        address.sin_addr.s_addr = inet_addr("127.0.0.1")
        address.sin_port = port.bigEndian
        return withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size)) == 0
            }
        }
    }

    private static func canBindIPv6Loopback(port: UInt16) -> Bool {
        let fd = socket(AF_INET6, SOCK_STREAM, 0)
        if fd < 0 {
            return errno == EAFNOSUPPORT || errno == EPROTONOSUPPORT
        }
        defer { close(fd) }
        var v6Only: Int32 = 1
        _ = setsockopt(fd, IPPROTO_IPV6, IPV6_V6ONLY, &v6Only, socklen_t(MemoryLayout<Int32>.size))
        // Deliberately omit SO_REUSEADDR so binding [::1]:port detects [::]:port and [::1]:port conflicts.
        var address = sockaddr_in6()
        address.sin6_len = UInt8(MemoryLayout<sockaddr_in6>.size)
        address.sin6_family = sa_family_t(AF_INET6)
        address.sin6_addr = in6addr_loopback
        address.sin6_port = port.bigEndian
        let rc = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in6>.size))
            }
        }
        if rc == 0 { return true }
        return errno == EADDRNOTAVAIL
    }

    // Don't attach a trial to a running installation or duplicate its collectors.
    // Probe both IPv4 127.0.0.1 and IPv6 ::1 locally without SO_REUSEADDR or HTTP requests.
    static func canStartWorkbench(port: Int) -> Bool {
        guard let portNumber = UInt16(exactly: port), portNumber > 0 else { return false }
        return canBindIPv4Loopback(port: portNumber) && canBindIPv6Loopback(port: portNumber)
    }

    static let mustMove: Bool = {
        let url = Bundle.main.bundleURL.resolvingSymlinksInPath()
        let readOnly = try? url.resourceValues(forKeys: [.volumeIsReadOnlyKey]).volumeIsReadOnly
        return readOnly == true || url.pathComponents.contains("AppTranslocation")
    }()

    private static func terminateWithEscalation(
        _ child: Process,
        graceSeconds: TimeInterval = sigkillGraceSeconds
    ) {
        guard child.isRunning else { return }
        child.terminate()
        DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + graceSeconds) {
            let pid = child.processIdentifier
            if child.isRunning && pid > 0 {
                kill(pid, SIGKILL)
            }
        }
    }

    /// Terminate any in-flight standalone setup helper processes on app shutdown so
    /// detached `sample` / `connect-codex` children cannot linger after `RawMemoryApp` exits.
    static func cancelActiveProcesses() {
        let running: [Process] = activeChildrenLock.withLock {
            isShuttingDown = true
            let procs = Array(activeChildren.values)
            activeChildren.removeAll()
            return procs
        }
        let alive = running.filter { $0.isRunning }
        guard !alive.isEmpty else { return }
        for child in alive where child.isRunning {
            child.terminate()
        }
        let termDeadline = ProcessInfo.processInfo.systemUptime + 1.0
        while alive.contains(where: { $0.isRunning }) && ProcessInfo.processInfo.systemUptime < termDeadline {
            Thread.sleep(forTimeInterval: 0.05)
        }
        for child in alive where child.isRunning {
            let pid = child.processIdentifier
            if pid > 0 {
                kill(pid, SIGKILL)
            }
        }
    }

    // No command strings or system Python. Never pass credentials, developer overrides,
    // or a user Python path to this short-lived process.
    static func run(python: URL, action: String, home: URL, dataDir: URL) async -> Int32 {
        let child = Process()
        child.executableURL = python
        child.currentDirectoryURL = python.deletingLastPathComponent()
        child.arguments = ["-IB", "-m", "context_eval.desktop_setup", action]
        child.environment = [
            "HOME": home.path,
            "CONTEXT_HUB_DATA_DIR": dataDir.path,
            "PATH": "/usr/bin:/bin",
            "LANG": "en_US.UTF-8",
        ]
        child.standardInput = FileHandle.nullDevice
        child.standardOutput = FileHandle.nullDevice
        child.standardError = FileHandle.nullDevice
        let childKey = ObjectIdentifier(child)

        return await withTaskCancellationHandler {
            await withCheckedContinuation { continuation in
                DispatchQueue.global(qos: .userInitiated).async {
                    let abortedBeforeSpawn: Bool = activeChildrenLock.withLock {
                        isShuttingDown || cancelledChildKeys.contains(childKey)
                    }
                    if abortedBeforeSpawn {
                        activeChildrenLock.withLock { _ = cancelledChildKeys.remove(childKey) }
                        continuation.resume(returning: 1)
                        return
                    }
                    do {
                        try child.run()
                    } catch {
                        activeChildrenLock.withLock { _ = cancelledChildKeys.remove(childKey) }
                        continuation.resume(returning: 1)
                        return
                    }
                    let abortedAfterSpawn: Bool = activeChildrenLock.withLock {
                        if isShuttingDown || cancelledChildKeys.contains(childKey) {
                            return true
                        }
                        activeChildren[childKey] = child
                        return false
                    }
                    if abortedAfterSpawn {
                        terminateWithEscalation(child)
                    }
                    let killWork = DispatchWorkItem {
                        let pid = child.processIdentifier
                        if child.isRunning && pid > 0 {
                            kill(pid, SIGKILL)
                        }
                    }
                    let timeout = DispatchWorkItem {
                        if child.isRunning {
                            child.terminate()
                            DispatchQueue.global(qos: .utility).asyncAfter(
                                deadline: .now() + sigkillGraceSeconds,
                                execute: killWork
                            )
                        }
                    }
                    DispatchQueue.global(qos: .utility).asyncAfter(
                        deadline: .now() + setupTimeoutSeconds,
                        execute: timeout
                    )
                    child.waitUntilExit()
                    timeout.cancel()
                    killWork.cancel()
                    activeChildrenLock.withLock {
                        activeChildren.removeValue(forKey: childKey)
                        cancelledChildKeys.remove(childKey)
                    }
                    let code: Int32 = child.terminationReason == .exit ? child.terminationStatus : 1
                    continuation.resume(returning: code)
                }
            }
        } onCancel: {
            let toTerminate: Process? = activeChildrenLock.withLock {
                cancelledChildKeys.insert(childKey)
                return activeChildren[childKey]
            }
            if let proc = toTerminate {
                terminateWithEscalation(proc)
            }
        }
    }
}

extension AppState {
    func verifyStandaloneSample() async -> Bool {
        guard showWelcome, !StandaloneSetup.mustMove,
              let python = engine.runtimeBin("python3.12") else { return false }
        return await StandaloneSetup.run(
            python: python, action: "sample",
            home: FileManager.default.temporaryDirectory, dataDir: FileManager.default.temporaryDirectory
        ) == 0
    }

    func connectStandaloneCodex() async -> StandaloneConnectionResult {
        guard !StandaloneSetup.mustMove else { return .moveApp }
        refreshStandalonePort()
        guard showWelcome, !standalonePortBusy,
              let python = engine.runtimeBin("python3.12") else { return .failed }
        switch await StandaloneSetup.run(
            python: python, action: "connect-codex",
            home: FileManager.default.homeDirectoryForCurrentUser, dataDir: engine.dataDir
        ) {
        case 0: return .connected
        case 10: return .existing
        case 11: return .protectedSettings
        default: return .failed
        }
    }
}
