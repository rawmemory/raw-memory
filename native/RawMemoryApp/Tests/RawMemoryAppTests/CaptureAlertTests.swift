import XCTest
@testable import RawMemoryApp

final class CaptureAlertTests: XCTestCase {
    let now = Date(timeIntervalSince1970: 1800000000)

    func testDecodeAndDistinguishOptionalSetup() throws {
        let raw = #"{"as_of_ms":1800000000000,"paused":false,"blocked":0,"review":0,"setup":1}"#
        let result = try JSONDecoder().decode(CaptureAlertSummary.self, from: Data(raw.utf8))
        XCTAssertTrue(result.isFresh(at: now))
        XCTAssertEqual(result.attention, 0)
        XCTAssertEqual(result.label, "网页 AI 可配对")
        XCTAssertFalse(result.isFresh(at: now.addingTimeInterval(210)))
        XCTAssertFalse(result.isFresh(at: now.addingTimeInterval(-5)))
    }

    func testPausedAndInvalidSamplesAreNotAlerts() {
        func check(_ paused: Bool, _ blocked: Int) -> CaptureAlertSummary {
            .init(asOfMs: 1800000000000, paused: paused, blocked: blocked, review: 0, setup: 0)
        }
        XCTAssertTrue(check(true, 0).isFresh(at: now))
        XCTAssertFalse(check(true, 1).isFresh(at: now))
        XCTAssertFalse(check(false, -1).isFresh(at: now))
        XCTAssertFalse(check(false, Int.max).isFresh(at: now))
        XCTAssertEqual(check(false, 2).label, "2 项受阻")
    }

    func testOldOrWrongPayloadIsUnknown() {
        for json in ["{}", #"{"as_of_ms":1800000000000,"paused":false,"blocked":true,"review":0,"setup":0}"#] {
            XCTAssertThrowsError(try JSONDecoder().decode(CaptureAlertSummary.self, from: Data(json.utf8)))
        }
    }
}
