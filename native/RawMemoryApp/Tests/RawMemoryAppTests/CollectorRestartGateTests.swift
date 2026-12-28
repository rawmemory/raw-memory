import Foundation
import XCTest
@testable import RawMemoryApp

final class CollectorRestartGateTests: XCTestCase {
    // Both lite (background) and full (menu visible) pulses ask the same manager to start.
    private struct Host {
        var gate = EngineManager.CollectorRestartGate()
        var uptime: TimeInterval = 0
        var wallTime = Date(timeIntervalSince1970: 1_800_000_000)
        var enabled = true
        var shuttingDown = false
        var running = false
        var starts = 0

        mutating func refresh() {
            guard !running, gate.permitsStart(
                at: uptime, now: wallTime, enabled: enabled, shuttingDown: shuttingDown
            ) else { return }
            gate.started(at: uptime)
            running = true
            starts += 1
        }

        mutating func exit() -> EngineManager.CollectorRestartGate.Action {
            XCTAssertTrue(running)
            running = false
            return gate.unexpectedExit(at: uptime)
        }
    }

    func testFastExitsAndBothRefreshPathsRespectBackoffAndSlidingWindow() {
        var host = Host()
        host.refresh()
        for (i, delay) in [1.0, 2, 4, 8, 16].enumerated() {
            XCTAssertEqual(host.exit(), .respawn(delaySec: delay, attempt: i + 1))
            let deadline = host.uptime + delay
            host.uptime = deadline - 0.01
            host.refresh()
            host.refresh()
            XCTAssertEqual(host.starts, i + 1)
            host.uptime = deadline
            host.refresh()
            host.refresh()
            XCTAssertEqual(host.starts, i + 2)
        }
        XCTAssertEqual(host.exit(), .circuitOpen(count: 5))
        host.wallTime.addTimeInterval(3600) // A wall-clock jump must not clear the breaker.
        for t in [31.0, 45, 90, 120, 120.99] {
            host.uptime = t
            host.refresh()
            host.refresh()
        }
        XCTAssertEqual(host.starts, 6)
        host.uptime = 121 // The first retry was at 1s, not at the initial launch.
        host.refresh()
        host.refresh()
        XCTAssertEqual(host.starts, 7)
        XCTAssertEqual(host.exit(), .circuitOpen(count: 5))
        host.uptime = 122.99
        host.refresh()
        XCTAssertEqual(host.starts, 7)
        host.uptime = 123
        host.refresh()
        XCTAssertEqual(host.starts, 8)
        host.uptime = 300
        XCTAssertEqual(host.exit(), .respawn(delaySec: 1, attempt: 1))
    }

    func testPausedDisabledAndShuttingDownNeverConsumeRetries() {
        var host = Host()
        host.refresh()
        XCTAssertEqual(host.exit(), .respawn(delaySec: 1, attempt: 1))
        host.gate.pausedUntil = host.wallTime.addingTimeInterval(90)
        host.uptime = 1
        host.refresh()
        XCTAssertEqual(host.starts, 1)
        host.wallTime.addTimeInterval(90)
        host.enabled = false
        host.refresh()
        XCTAssertEqual(host.starts, 1)
        host.enabled = true
        host.refresh()
        XCTAssertEqual(host.starts, 2)
        XCTAssertEqual(host.exit(), .respawn(delaySec: 2, attempt: 2))
        host.shuttingDown = true
        host.uptime = 3
        host.refresh()
        XCTAssertEqual(host.starts, 2)
    }
}
