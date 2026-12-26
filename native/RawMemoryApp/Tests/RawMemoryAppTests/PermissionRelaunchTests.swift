import Darwin
import Foundation
import XCTest
@testable import RawMemoryApp

final class PermissionRelaunchTests: XCTestCase {
    /// Exercise the exact PID wait script with a printer in place of Launch Services.
    private func simulateRelaunch(pid: Int32, waits: Int) throws -> (Int32, String) {
        let bundle = "/Synthetic Volume/Raw Memory 'demo' $HOME.app"
        let args = PermissionsManager.bundleRelaunchArguments(pid: pid, bundlePath: bundle)
        guard args.count == 10, args[0] == "-c", !args[1].contains("/usr/bin/open"),
              Array(args.suffix(5)) == ["/usr/bin/open", "-n", bundle, "--args", "--open-workbench"]
        else { throw POSIXError(.EINVAL) }
        XCTAssertEqual(args[3], String(pid))
        XCTAssertEqual(args[4], "100")
        let printer = Pipe()
        let helper = Process()
        helper.executableURL = URL(fileURLWithPath: "/bin/sh")
        helper.arguments = Array(args.prefix(4))
            + [String(waits), "/usr/bin/printf", "%s\\n"] + Array(args.suffix(4))
        helper.standardOutput = printer
        try helper.run()
        helper.waitUntilExit()
        let output = printer.fileHandleForReading.readDataToEndOfFile()
        return (helper.terminationStatus, String(decoding: output, as: UTF8.self))
    }

    func testRelaunchBudgetNeverOpensWhilePreviousProcessIsAlive() throws {
        let result = try simulateRelaunch(pid: ProcessInfo.processInfo.processIdentifier, waits: 1)
        XCTAssertNotEqual(result.0, 0)
        XCTAssertEqual(result.1, "")
    }

    func testRelaunchOfExitedProcessPreservesBundleArgumentAndWorkbenchFlag() throws {
        let previous = Process()
        previous.executableURL = URL(fileURLWithPath: "/usr/bin/true")
        try previous.run()
        previous.waitUntilExit()
        let result = try simulateRelaunch(pid: previous.processIdentifier, waits: 1)
        XCTAssertEqual(result.0, 0)
        XCTAssertEqual(result.1, "-n\n/Synthetic Volume/Raw Memory 'demo' $HOME.app\n--args\n--open-workbench\n")
    }

    private func withServer(
        family: Int32, wildcard: Bool = false, option: Int32? = nil,
        body: (Int32, UnsafePointer<sockaddr>, socklen_t, Int) throws -> Void
    ) throws -> Int {
        let server = socket(family, SOCK_STREAM, 0)
        guard server >= 0 else { throw POSIXError(.EAFNOSUPPORT) }
        defer { close(server) }
        var yes: Int32 = 1
        let optLen = socklen_t(MemoryLayout.size(ofValue: yes))
        if let option {
            XCTAssertEqual(setsockopt(server, SOL_SOCKET, option, &yes, optLen), 0)
        }
        if family == AF_INET6 {
            XCTAssertEqual(setsockopt(server, IPPROTO_IPV6, IPV6_V6ONLY, &yes, optLen), 0)
        }
        var info: UnsafeMutablePointer<addrinfo>?
        var hints = addrinfo()
        hints.ai_family = family
        hints.ai_flags = AI_NUMERICHOST | AI_NUMERICSERV
        hints.ai_socktype = SOCK_STREAM
        let ip = family == AF_INET6 ? (wildcard ? "::" : "::1") : (wildcard ? "0.0.0.0" : "127.0.0.1")
        guard getaddrinfo(ip, "0", &hints, &info) == 0, let info else {
            throw POSIXError(.EINVAL)
        }
        defer { freeaddrinfo(info) }
        let address = try XCTUnwrap(info.pointee.ai_addr)
        var size = info.pointee.ai_addrlen
        guard Darwin.bind(server, address, size) == 0,
              getsockname(server, address, &size) == 0 else { throw POSIXError(.EADDRINUSE) }
        var service = [CChar](repeating: 0, count: 16)
        let rc = getnameinfo(address, size, nil, 0, &service, socklen_t(service.count), NI_NUMERICSERV)
        XCTAssertEqual(rc, 0)
        let port = try XCTUnwrap(Int(String(cString: service)))
        try body(server, address, size, port)
        return port
    }

    func testRejectsInvalidReservedAndListeningPortsUntilReleased() throws {
        for port in [-1, 0, 65_536, Int.max] {
            XCTAssertFalse(StandaloneSetup.canStartWorkbench(port: port))
        }
        for family in [AF_INET, AF_INET6] {
            for wildcard in [false, true] {
                for option: Int32? in [nil, SO_REUSEADDR, SO_REUSEPORT] {
                    let port = try withServer(family: family, wildcard: wildcard, option: option) {
                        server, _, _, port in
                        XCTAssertFalse(StandaloneSetup.canStartWorkbench(port: port))
                        // Keep all listeners local. A wildcard reservation must already block startup.
                        if !wildcard {
                            XCTAssertEqual(listen(server, 1), 0)
                            XCTAssertFalse(StandaloneSetup.canStartWorkbench(port: port))
                        }
                    }
                    XCTAssertTrue(StandaloneSetup.canStartWorkbench(port: port))
                }
            }
        }
    }

    func testClosedWorkbenchDoesNotLookLikeAConflictDuringTimeWait() throws {
        for family in [AF_INET, AF_INET6] {
            let port = try withServer(family: family, option: SO_REUSEADDR) { server, address, size, port in
                guard listen(server, 1) == 0 else { throw POSIXError(.EINVAL) }
                let client = socket(family, SOCK_STREAM, 0)
                guard client >= 0 else { throw POSIXError(.EMFILE) }
                defer { close(client) }
                guard Darwin.connect(client, address, size) == 0 else { throw POSIXError(.ECONNREFUSED) }
                let peer = accept(server, nil, nil)
                guard peer >= 0 else { throw POSIXError(.ECONNABORTED) }
                // The old server initiates a clean close, just like the app-owned HTTP worker.
                close(peer)
                var byte: UInt8 = 0
                XCTAssertEqual(recv(client, &byte, 1, 0), 0)
                XCTAssertFalse(StandaloneSetup.canStartWorkbench(port: port))
            }
            XCTAssertTrue(StandaloneSetup.canStartWorkbench(port: port), "closed server, family \(family)")
        }
    }
}
