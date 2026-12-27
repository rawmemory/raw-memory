import XCTest
@testable import RawMemoryApp

/// Synthetic state transitions only. No Accessibility, screen, real app or TCC probes.
final class FocusRecoveryTests: XCTestCase {
    typealias Observation = NativeFocusSensor.WindowMetadata
    private let titled = Observation(
        .present, title: "Fixture",
        document: .init(path: "~/Example/fixture.txt", name: "fixture.txt", ext: "txt", project: "Example")
    )

    func testRevokeBeforeAnyFlushForgetsTitlesDocumentsAndProject() {
        let closed = titled.atFlush(trusted: false)
        XCTAssertEqual(closed.status, .accessRevoked)
        XCTAssertFalse(closed.accessibilityTrusted)
        XCTAssertEqual(closed.title, "")
        XCTAssertNil(closed.document)
        XCTAssertEqual(closed.atFlush(trusted: true), closed)
        XCTAssertEqual(titled.atFlush(trusted: true), titled)
    }

    func testGrantStartsSeparateSessionWithoutRetrofittingDeniedTime() {
        let denied = Observation(.permissionDenied)
        XCTAssertEqual(denied.atFlush(trusted: true), denied)
        XCTAssertEqual(denied.update(with: titled, sameSession: true, trusted: true, canRetry: true), .rebind)
        XCTAssertEqual(Observation(.pending).update(
            with: titled, sameSession: true, trusted: true, canRetry: true
        ), .adopt)
        XCTAssertEqual(titled.update(with: titled, sameSession: true, trusted: true, canRetry: true), .discard)
    }

    func testStaleActivationAndPermissionChangesDuringRead() {
        XCTAssertEqual(titled.update(with: titled, sameSession: false, trusted: false, canRetry: true), .discard)
        XCTAssertEqual(titled.update(with: titled, sameSession: true, trusted: false, canRetry: false), .rebind)
        XCTAssertEqual(titled.update(
            with: Observation(.permissionDenied), sameSession: true, trusted: false, canRetry: true
        ), .rebind)
        XCTAssertEqual(titled.update(
            with: Observation(.permissionDenied), sameSession: true, trusted: true, canRetry: true
        ), .rebind)
        XCTAssertEqual(Observation(.pending).update(
            with: titled, sameSession: false, trusted: true, canRetry: true
        ), .discard)
    }

    func testTransientActivationIsRetriedOnlyOnceAndLateTitleStartsNewSlice() {
        for status in [Observation.Status.windowUnavailable, .titleUnavailable, .empty] {
            let blank = Observation(status)
            XCTAssertEqual(blank.update(
                with: blank, sameSession: true, trusted: true, canRetry: true
            ), .discard)
            XCTAssertEqual(Observation(.pending).update(
                with: blank, sameSession: true, trusted: true, canRetry: true
            ), .retry)
            XCTAssertEqual(Observation(.pending).update(
                with: blank, sameSession: true, trusted: true, canRetry: false
            ), .adopt)
            XCTAssertEqual(titled.update(
                with: blank, sameSession: true, trusted: true, canRetry: false
            ), .split)
            XCTAssertEqual(blank.update(
                with: titled, sameSession: true, trusted: true, canRetry: true
            ), .split)
        }
    }
}
