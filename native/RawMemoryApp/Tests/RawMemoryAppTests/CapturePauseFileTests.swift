import Foundation
import XCTest
@testable import RawMemoryApp

final class CapturePauseFileTests: XCTestCase {
    func testPauseAndResumeBetweenPollsLeavesPersistentMarker() throws {
        let fm = FileManager.default
        let root = fm.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? fm.removeItem(at: root) }
        let url = root.appendingPathComponent("privacy_pause.json")
        let now = Date(timeIntervalSince1970: 1_800_000_000)
        let end = now.addingTimeInterval(90)
        XCTAssertNil(CapturePauseFile.activeUntil(at: url, now: now))
        XCTAssertFalse(fm.fileExists(atPath: url.path))

        try CapturePauseFile.save(until: end, at: url, now: now)
        XCTAssertEqual(CapturePauseFile.activeUntil(at: url, now: now), end)
        try CapturePauseFile.save(until: nil, at: url, now: now.addingTimeInterval(5))
        let marker = try Data(contentsOf: url)
        let resumed = try JSONDecoder().decode([String: Int64].self, from: marker)
        XCTAssertEqual(resumed["paused_until_ms"], 0)
        XCTAssertEqual(resumed["updated_at_ms"], 1_800_000_005_000)
        XCTAssertNil(CapturePauseFile.activeUntil(at: url, now: now.addingTimeInterval(10)))
        XCTAssertEqual(try Data(contentsOf: url), marker)
    }

    func testLoadingExpiredPausePreservesTransition() throws {
        let fm = FileManager.default
        let root = fm.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? fm.removeItem(at: root) }
        let url = root.appendingPathComponent("privacy_pause.json")
        let now = Date()
        try CapturePauseFile.save(until: now.addingTimeInterval(-30), at: url)
        let old = try Data(contentsOf: url)
        XCTAssertNil(CapturePauseFile.activeUntil(at: url, now: now))
        XCTAssertEqual(try Data(contentsOf: url), old)
    }
}
