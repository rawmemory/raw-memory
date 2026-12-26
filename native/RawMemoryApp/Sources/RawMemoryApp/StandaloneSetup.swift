import Darwin
import Foundation

enum StandaloneConnectionResult {
    case connected, existing, protectedSettings, failed, moveApp
}

enum StandaloneSetup {
    // Don't attach a trial to a running installation or duplicate its collectors.
    // Probe the bind locally without making a request to the existing service.
    static func canStartWorkbench(port: Int) -> Bool {
        guard let portNumber = UInt16(exactly: port) else { return false }
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { return false }
        defer { close(fd) }
        var reuse: Int32 = 1
        setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &reuse, socklen_t(MemoryLayout<Int32>.size))
        var address = sockaddr_in()
        address.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        address.sin_family = sa_family_t(AF_INET)
        address.sin_addr.s_addr = inet_addr("127.0.0.1")
        address.sin_port = portNumber.bigEndian
        return withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size)) == 0
            }
        }
    }

    static let mustMove: Bool = {
        let url = Bundle.main.bundleURL.resolvingSymlinksInPath()
        let readOnly = try? url.resourceValues(forKeys: [.volumeIsReadOnlyKey]).volumeIsReadOnly
        return readOnly == true || url.pathComponents.contains("AppTranslocation")
    }()

    // No command strings or system Python. Never pass credentials, developer overrides,
    // or a user Python path to this short-lived process.
    static func run(python: URL, action: String, home: URL, dataDir: URL) async -> Int32 {
        await Task.detached(priority: .userInitiated) {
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
            do {
                try child.run()
                let timeout = DispatchWorkItem {
                    if child.isRunning { child.terminate() }
                }
                DispatchQueue.global().asyncAfter(deadline: .now() + 30, execute: timeout)
                child.waitUntilExit()
                timeout.cancel()
                return child.terminationReason == .exit ? child.terminationStatus : 1
            } catch {
                return 1
            }
        }.value
    }
}

extension AppState {
    func verifyStandaloneSample() async -> Bool {
        guard showWelcome, let python = engine.runtimeBin("python3.12") else { return false }
        return await StandaloneSetup.run(
            python: python, action: "sample",
            home: FileManager.default.temporaryDirectory, dataDir: FileManager.default.temporaryDirectory
        ) == 0
    }

    func connectStandaloneCodex() async -> StandaloneConnectionResult {
        guard !StandaloneSetup.mustMove else { return .moveApp }
        guard showWelcome, let python = engine.runtimeBin("python3.12") else { return .failed }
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
