import Foundation
import XCTest
@testable import RawMemoryApp

private final class SyntheticWorkbench: URLProtocol {
    private static let lock = NSLock()
    private static var supportsDeviceBound: [Bool] = []
    private static var requests: [String] = []

    static func reset(_ support: [Bool]) {
        lock.withLock {
            supportsDeviceBound = support
            requests = []
        }
    }

    static var paths: [String] { lock.withLock { requests } }

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func stopLoading() {}

    override func startLoading() {
        let url = request.url!
        let result: [String: Any] = Self.lock.withLock {
            Self.requests.append(url.path)
            if url.path == "/api/v2/health" {
                var reply: [String: Any] = ["service": "raw-memory-workbench", "status": "ok"]
                if !Self.supportsDeviceBound.isEmpty, Self.supportsDeviceBound.removeFirst() {
                    reply["device_bound_supported"] = true
                }
                return reply
            }
            return ["created": 1, "existing": 0]
        }
        let response = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: try! JSONSerialization.data(withJSONObject: result))
        client?.urlProtocolDidFinishLoading(self)
    }
}

final class NativeCaptureTests: XCTestCase {
    func testLegacyEngineReceivesNoDeviceBoundContentsEvenAfterRestartBetweenChunks() async {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [SyntheticWorkbench.self]
        let session = URLSession(configuration: config)
        defer { session.invalidateAndCancel() }
        let engine = EngineManager(dataDir: FileManager.default.temporaryDirectory, port: 0, session: session)
        let sample: [String: Any] = ["source": "calendar.local", "privacy": NativeCalendarSensor.capturePrivacy]
        let health = "/api/v2/health"
        let ingest = "/api/v2/events/batch"
        SyntheticWorkbench.reset([false])
        let legacy = await engine.ingestBatchWithStats([sample])
        XCTAssertFalse(legacy.ok)
        XCTAssertEqual(SyntheticWorkbench.paths, [health])
        SyntheticWorkbench.reset([true, false])
        let restarted = await engine.ingestBatchWithStats([sample, sample], chunkSize: 1)
        XCTAssertFalse(restarted.ok)
        XCTAssertEqual(restarted.created, 1)
        XCTAssertEqual(SyntheticWorkbench.paths, [health, ingest, health])
        SyntheticWorkbench.reset([true])
        let current = await engine.ingestBatchWithStats([sample])
        XCTAssertTrue(current.ok)
        XCTAssertEqual(SyntheticWorkbench.paths, [health, ingest])
    }

    func testCalendarPayloadAndEngineCapabilityMustAgree() throws {
        let privacy = NativeCalendarSensor.capturePrivacy
        XCTAssertEqual(privacy["tier"] as? String, "shareable")
        XCTAssertEqual(privacy["device_bound"] as? Bool, true)
        XCTAssertFalse(EngineHealth.reportsDeviceBoundSupport(nil))
        for (json, expected) in [
            ("true", true), ("false", false), ("1", false), ("null", false), ("\"true\"", false),
        ] {
            let value = try JSONSerialization.jsonObject(with: Data(json.utf8), options: [.fragmentsAllowed])
            XCTAssertEqual(EngineHealth.reportsDeviceBoundSupport(value), expected, json)
        }
    }

    func testExclusionsApplyBeforeCaptureAndToQueuedWindows() {
        for (app, bundle, title, blocked) in [
            ("Mail", "com.apple.mail", "Inbox", true),
            ("Localized", "com.microsoft.outlook", "Inbox", true),
            ("Messages", "com.apple.MobileSMS", "Names", true),
            ("Banking", "org.example.pay", "Balance", true),
            ("1Password", "org.example.passwords", "Login", true),
            ("Browser", "org.example.browser", "Private Browsing", true),
            ("Browser", "org.example.browser", "演示 · 无痕模式", true),
            ("Browser", "org.example.browser", "密码", true),
            ("Chat", "org.example.chat", "Sprint notes", false),
            ("Editor", "org.example.ide", "Mailing list", false),
        ] {
            XCTAssertEqual(NativeFocusSensor.isBlockedWindow(
                appName: app, bundleID: bundle, windowTitle: title
            ), blocked)
            var payload: [String: Any] = [
                "source": "window", "kind": "window_focus", "privacy": ["tier": "shareable"],
                "context": ["app_name": app, "app_bundle": bundle, "window_title": title],
            ]
            XCTAssertEqual(NativeFocusSensor.canReplay(payload), !blocked)
            payload["privacy"] = ["tier": "local_only"]
            XCTAssertFalse(NativeFocusSensor.canReplay(payload))
            payload.removeValue(forKey: "privacy")
            XCTAssertFalse(NativeFocusSensor.canReplay(payload))
        }
        XCTAssertFalse(NativeFocusSensor.canReplay([:]))
    }
}
