import Darwin
import Foundation

/// Exercise the shipped native bootstrap from a relocated, verified app without
/// launching a GUI in the current login session. No host, port, path or input
/// data is accepted from the command line. The verifier supplies an empty HOME.
enum StandaloneInstallationCheck {
    static let requested = CommandLine.arguments.contains("--verify-standalone")

    private enum Failure: String, Error {
        case unsupportedBundle, unsafeHome, privatePort, conflictGuard, sample, bootstrap, status
    }

    @MainActor static func run() -> Never {
        Task { @MainActor in
            do {
                let port = try await verify()
                print("RAW_MEMORY_NATIVE_CHECK_OK \(port)")
                exit(0)
            } catch {
                let reason = (error as? Failure)?.rawValue ?? "failed"
                FileHandle.standardError.write(Data("Native installation check: \(reason)\n".utf8))
                exit(1)
            }
        }
        RunLoop.main.run()
        exit(1)
    }

    private static func isolatedHome() throws -> URL {
        guard CommandLine.arguments.count == 2, EngineManager.isStandalone, !StandaloneSetup.mustMove,
              ["app.rawmemory.desktop.preview", "app.rawmemory.desktop.standalone"].contains(Bundle.main.bundleIdentifier),
              Bundle.main.object(forInfoDictionaryKey: "RawMemoryInstallationCheck") as? Int == 1
        else { throw Failure.unsupportedBundle }

        let env = ProcessInfo.processInfo.environment
        let files = FileManager.default
        let home = files.homeDirectoryForCurrentUser.resolvingSymlinksInPath()
        // Foundation can present the Darwin /private/var temp root as /var.
        guard home.lastPathComponent.hasPrefix("raw-memory-check-"),
              let supplied = env["HOME"], supplied == files.currentDirectoryPath,
              env["CFFIXED_USER_HOME"] == supplied, env["TMPDIR"] == supplied,
              URL(fileURLWithPath: supplied).resolvingSymlinksInPath().path == home.path,
              env["CONTEXT_HUB_DATA_DIR"] == nil, env["RAW_MEMORY_WORKBENCH_URL"] == nil,
              let attrs = try? files.attributesOfItem(atPath: home.path),
              attrs[.ownerAccountID] as? UInt32 == getuid(),
              attrs[.posixPermissions] as? Int == 0o700,
              try files.contentsOfDirectory(atPath: home.path).isEmpty
        else { throw Failure.unsafeHome }
        return home
    }

    // Hold a real second listener during preflight. Never probe the machine's
    // default Workbench port, which may be serving a different installation.
    private static func listener() throws -> (Int32, Int) {
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { throw Failure.privatePort }
        var address = sockaddr_in()
        address.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        address.sin_family = sa_family_t(AF_INET)
        address.sin_addr.s_addr = inet_addr("127.0.0.1")
        var size = socklen_t(MemoryLayout<sockaddr_in>.size)
        let ready = withUnsafeMutablePointer(to: &address) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.bind(fd, $0, size) == 0 && listen(fd, 1) == 0 && getsockname(fd, $0, &size) == 0
            }
        }
        let port = Int(UInt16(bigEndian: address.sin_port))
        guard ready, port > 1024, port != 8765 else {
            close(fd)
            throw Failure.privatePort
        }
        return (fd, port)
    }

    @MainActor private static func verify() async throws -> Int {
        let home = try isolatedHome()
        let (fd, port) = try listener()
        let engine = EngineManager(dataDir: home.appendingPathComponent(".local/share/context-hub-v2"), port: port)
        let state = AppState(engine: engine)
        defer { state.shutdown() }
        do {
            defer { close(fd) }
            state.startStandaloneWorkbench(allowCollection: false)
            let health = await engine.fetchHealth()
            guard state.showWelcome, state.standalonePortBusy, !engine.canContactWorkbench,
                  !engine.collectionEnabled, !health.ok, health.hostMode == "conflict"
            else { throw Failure.conflictGuard }
        }

        state.refreshStandalonePort()
        guard !state.standalonePortBusy, await state.verifyStandaloneSample() else { throw Failure.sample }
        state.startStandaloneWorkbench(allowCollection: false)
        for _ in 0..<300 {
            if state.pulse.loaded || state.standalonePortBusy { break }
            try await Task.sleep(nanoseconds: 100_000_000)
        }
        guard !state.showWelcome, state.engineOnline, state.isStandaloneCollectionPaused,
              engine.canContactWorkbench, !engine.isCollectorsRunning, !state.isVaultApprovalWatcherActive,
              state.pulse.loaded, state.pulse.engineHostMode == "app-owned", state.pulse.totalEvents == 0
        else { throw Failure.bootstrap }
        guard let counts = await engine.fetchChannelCounts(), counts.total == 0 else { throw Failure.status }
        return port
    }
}
