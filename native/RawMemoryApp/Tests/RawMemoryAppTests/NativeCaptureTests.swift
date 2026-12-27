import Foundation
import SQLite3
import XCTest
@testable import RawMemoryApp

private final class SyntheticWorkbench: URLProtocol {
    private static let lock = NSLock()
    private static var supportsDeviceBound: [Bool] = []
    private static var requests: [String] = []
    private static var receipt: [String: Any] = [:]

    static func reset(_ support: [Bool], receipt: [String: Any]? = nil) {
        lock.withLock {
            supportsDeviceBound = support
            requests = []
            Self.receipt = receipt ?? ["created": 1, "existing": 0, "updated": 0, "deleted_skipped": 0]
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
            return Self.receipt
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

    func testFocusCaptureRequiresDeviceSupportForEveryAttempt() async {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [SyntheticWorkbench.self]
        let session = URLSession(configuration: config)
        defer { session.invalidateAndCancel() }
        let engine = EngineManager(dataDir: FileManager.default.temporaryDirectory, port: 0, session: session)
        let privacy = NativeFocusSensor.capturePrivacy
        XCTAssertEqual(privacy["tier"] as? String, "shareable")
        XCTAssertEqual(privacy["locked"] as? Bool, true)
        XCTAssertEqual(privacy["device_bound"] as? Bool, true)
        let payload: [String: Any] = ["source": "window", "privacy": privacy]
        SyntheticWorkbench.reset([false])
        let unsupported = await engine.ingestBatchWithStats([payload])
        XCTAssertFalse(unsupported.ok)
        XCTAssertEqual(SyntheticWorkbench.paths, ["/api/v2/health"])
        SyntheticWorkbench.reset([true, false])
        let partial = await engine.ingestBatchWithStats([payload, payload], chunkSize: 1)
        XCTAssertFalse(partial.ok)
        XCTAssertEqual(SyntheticWorkbench.paths, ["/api/v2/health", "/api/v2/events/batch", "/api/v2/health"])
        SyntheticWorkbench.reset([true])
        let retry = await engine.ingestBatchWithStats([payload])
        XCTAssertTrue(retry.ok)
        XCTAssertEqual(SyntheticWorkbench.paths, ["/api/v2/health", "/api/v2/events/batch"])
    }

    func testFocusReceiptRequiresCompleteIntegerCountsAndRejectsFalseSuccess() async throws {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [SyntheticWorkbench.self]
        let session = URLSession(configuration: config)
        defer { session.invalidateAndCancel() }
        let dir = try fixtureDirectory()
        let engine = EngineManager(dataDir: dir, port: 0, session: session)
        let events = (0..<4).map(focusPayload)
        let complete: [String: Any] = ["created": 1, "updated": 1, "existing": 1, "deleted_skipped": 1]
        SyntheticWorkbench.reset([true], receipt: ["created": 1])
        let partial = await engine.ingestBatchWithStats(events)
        XCTAssertFalse(partial.ok)
        SyntheticWorkbench.reset([true], receipt: complete)
        let retry = await engine.ingestBatchWithStats(events)
        XCTAssertTrue(retry.ok)
        for (key, value) in [
            ("ok", false as Any), ("ok", 1), ("failed", 1), ("status", "partial"), ("dropped", 1),
            ("submitted", 5), ("accepted", 3), ("error", "partial"), ("existing", true),
            ("updated", -1), ("created", "1"), ("existing", 0), ("existing", 2),
            ("deleted_skipped", NSNull()), ("created", Int.max), ("spooled", 1),
        ] {
            var receipt = complete
            receipt[key] = value
            XCTAssertFalse(BatchIngestStats.confirmsWindowBatch(receipt, expected: 4), key)
        }
        var missing = complete
        missing.removeValue(forKey: "updated")
        XCTAssertFalse(BatchIngestStats.confirmsWindowBatch(missing, expected: 3))
        var fractional = complete
        fractional["existing"] = NSNumber(value: 1.0)
        XCTAssertFalse(BatchIngestStats.confirmsWindowBatch(fractional, expected: 4))
        SyntheticWorkbench.reset([true], receipt: ["created": 1])
        let calendar = await engine.ingestBatchWithStats([["source": "calendar.local"]])
        XCTAssertTrue(calendar.ok)
    }

    func testExclusionsApplyBeforeCaptureAndToQueuedWindows() {
        for (app, bundle, title, blocked, legacyBlocked) in [
            ("Mail", "com.apple.mail", "Inbox", false, true),
            ("Localized", "com.microsoft.outlook", "Inbox", false, true),
            ("Messages", "com.apple.MobileSMS", "Names", false, true),
            ("Banking", "org.example.pay", "Balance", true, true),
            ("Wallet", "com.apple.wallet", "Payment", true, true),
            ("钱包", "org.example.pay", "支付", true, true),
            ("1Password", "org.example.passwords", "Login", true, true),
            ("Browser", "org.example.browser", "Private Browsing", true, true),
            ("Browser", "org.example.browser", "演示 · 无痕模式", true, true),
            ("Mail", "com.apple.mail", "密码", true, true),
            ("Mail", "com.apple.mail", "Verification code 123456", true, true),
            ("Mail", "com.apple.mail", "OTP 654321", true, true),
            ("Chat", "org.example.chat", "api_key=example", true, true),
            ("Chat", "org.example.chat", "Sprint notes", false, false),
            ("Editor", "org.example.ide", "Mailing list", false, false),
        ] {
            XCTAssertEqual(NativeFocusSensor.isBlockedWindow(
                appName: app, bundleID: bundle, windowTitle: title
            ), blocked)
            var payload: [String: Any] = [
                "source": "window", "kind": "window_focus", "privacy": ["tier": "shareable"],
                "context": ["app_name": app, "app_bundle": bundle, "window_title": title],
            ]
            XCTAssertEqual(NativeFocusSensor.canReplay(payload), !legacyBlocked)
            payload["privacy"] = NativeFocusSensor.capturePrivacy
            XCTAssertEqual(NativeFocusSensor.canReplay(payload), !blocked)
            for invalid in [false, 1, "true", NSNull()] as [Any] {
                payload["privacy"] = ["tier": "shareable", "locked": true, "device_bound": invalid]
                XCTAssertFalse(NativeFocusSensor.canReplay(payload))
            }
            payload["privacy"] = ["tier": "local_only"]
            XCTAssertFalse(NativeFocusSensor.canReplay(payload))
            payload.removeValue(forKey: "privacy")
            XCTAssertFalse(NativeFocusSensor.canReplay(payload))
        }
        XCTAssertFalse(NativeFocusSensor.canReplay([:]))
    }

    private func fixtureDirectory() throws -> URL {
        let fm = FileManager.default
        let tmp = ProcessInfo.processInfo.environment["TMPDIR"] ?? fm.temporaryDirectory.path
        let dir = URL(fileURLWithPath: tmp).appendingPathComponent(UUID().uuidString)
        try fm.createDirectory(at: dir.appendingPathComponent("logs"), withIntermediateDirectories: true,
                               attributes: [.posixPermissions: 0o700])
        addTeardownBlock { try fm.removeItem(at: dir) }
        return dir
    }

    private func focusPayload(_ index: Int) -> [String: Any] {
        [
            "source": "window", "kind": "window_focus", "privacy": NativeFocusSensor.capturePrivacy,
            "context": ["app_name": "Mail", "app_bundle": "com.apple.mail",
                        "window_title": "Meeting {\(index)} \"]\" \\ 讨论"],
            "provenance": ["connector": "focus-for-agent/macos-app", "source_id": "fixture-\(index)"],
            "t_start": index,
        ]
    }

    func testFocusQueueRetainsEveryUnacknowledgedCaptureAcrossRestarts() throws {
        let dir = try fixtureDirectory()
        let legacy = dir.appendingPathComponent("logs/focus_pending_queue.json")
        var excluded = focusPayload(-1)
        excluded["privacy"] = ["tier": "shareable"] // Old Mail records were never allowed.
        let original = try JSONSerialization.data(withJSONObject: [excluded] + (0..<5_000).map(focusPayload))
        try original.write(to: legacy)
        var spool = FocusSpool(dataDir: dir)
        let first = try spool.head()
        XCTAssertEqual(first.count, 200)
        XCTAssertFalse(FileManager.default.fileExists(atPath: legacy.path))
        // Simulate a restart with no receipt, and a crash after migration commit but before unlink.
        try original.write(to: legacy)
        spool = FocusSpool(dataDir: dir)
        XCTAssertEqual(try spool.head().map(\.seq), first.map(\.seq))
        XCTAssertFalse(FileManager.default.fileExists(atPath: legacy.path))
        try spool.append(focusPayload(5_000))
        try spool.acknowledge(through: XCTUnwrap(first.last?.seq))
        var next = 200
        while true {
            spool = FocusSpool(dataDir: dir)
            let rows = try spool.head()
            if rows.isEmpty { break }
            XCTAssertLessThanOrEqual(rows.count, 200)
            XCTAssertEqual(rows.compactMap { $0.payload["t_start"] as? Int }, Array(next..<(next + rows.count)))
            next += rows.count
            try spool.acknowledge(through: XCTUnwrap(rows.last?.seq))
            if next > 5_001 { XCTFail("duplicated queued events"); break }
        }
        XCTAssertEqual(next, 5_001)
        try spool.append(focusPayload(next))
        try spool.acknowledge(through: XCTUnwrap(first.last?.seq))
        XCTAssertEqual(try spool.head().first?.payload["t_start"] as? Int, next)
    }

    func testFocusSpoolDamagedLegacyIsPreservedWithoutBlockingNewWritesOrRestarts() throws {
        let blob = try JSONSerialization.data(withJSONObject: [focusPayload(1)])
        for broken in [Data(), blob.dropLast() + Data(",{".utf8), Data("[{}]".utf8), Data("[{\"x\":}]".utf8)] {
            let dir = try fixtureDirectory()
            let legacy = dir.appendingPathComponent("logs/focus_pending_queue.json")
            try broken.write(to: legacy)
            var notices = 0
            var spool = FocusSpool(dataDir: dir) { notices += 1 }
            try spool.append(focusPayload(2))
            XCTAssertEqual(try spool.head().compactMap { $0.payload["t_start"] as? Int }, [2])
            XCTAssertEqual(notices, 1)
            spool = FocusSpool(dataDir: dir) { notices += 1 }
            let rows = try spool.head()
            XCTAssertEqual(rows.compactMap { $0.payload["t_start"] as? Int }, [2])
            try spool.acknowledge(through: XCTUnwrap(rows.last?.seq))
            XCTAssertTrue(try spool.head().isEmpty)
            XCTAssertEqual(notices, 2)
            XCTAssertEqual(try Data(contentsOf: legacy), broken)
            // Simulate restoring a complete backup. No partial prefix was imported.
            try blob.write(to: legacy, options: .atomic)
            XCTAssertEqual(try FocusSpool(dataDir: dir).head().compactMap { $0.payload["t_start"] as? Int }, [1])
        }
    }

    func testFocusSpoolRejectsInvalidPayloadBeforeQueuingAndAllowsNextWrite() throws {
        let dir = try fixtureDirectory()
        let spool = FocusSpool(dataDir: dir)
        try spool.append(focusPayload(1))
        var bad = focusPayload(3)
        bad["attention"] = Double.nan
        for invalid in [bad, ["source": "window"], ["bad": Date()]] {
            XCTAssertThrowsError(try spool.append(invalid)) {
                XCTAssertEqual($0 as? FocusSpool.Failure, .invalidPayload)
            }
        }
        try spool.append(focusPayload(2))
        let rows = try spool.head()
        XCTAssertEqual(rows.compactMap { $0.payload["t_start"] as? Int }, [1, 2])
        try spool.acknowledge(through: XCTUnwrap(rows.last?.seq))
        XCTAssertTrue(try FocusSpool(dataDir: dir).head().isEmpty)
    }

    #if DEBUG
    func testFocusSpoolReclaimsAcknowledgedRowsWhenNextWriteStillHitsSQLiteFull() throws {
        let dir = try fixtureDirectory()
        let spool = FocusSpool(dataDir: dir)
        XCTAssertTrue(try spool.fullSyncEnabledForTest())
        for index in 0..<40 { try spool.append(focusPayload(index)) }
        let last = try XCTUnwrap(spool.head().last)
        try spool.limitPagesForTest(1)
        var large = focusPayload(40)
        large["content"] = ["text": String(repeating: "x", count: 1024 * 1024)]
        XCTAssertThrowsError(try spool.append(large)) {
            XCTAssertEqual($0 as? FocusSpool.Failure, .storage(SQLITE_FULL))
        }
        XCTAssertThrowsError(try spool.acknowledge(through: last.seq)) {
            XCTAssertEqual($0 as? FocusSpool.Failure, .storage(SQLITE_FULL))
        }
        XCTAssertTrue(try FocusSpool(dataDir: dir).head().isEmpty)
        try spool.limitPagesForTest(8192)
        try spool.flush()
        XCTAssertEqual(try spool.head().compactMap { $0.payload["t_start"] as? Int }, [40])
    }

    func testFocusSpoolFullDuringMigrationKeepsArchiveAndDoesNotDuplicateRows() throws {
        let dir = try fixtureDirectory()
        let archive = dir.appendingPathComponent("logs/focus_pending_queue.json")
        let original = try JSONSerialization.data(withJSONObject: (0..<500).map(focusPayload))
        try original.write(to: archive)
        let spool = FocusSpool(dataDir: dir)
        try spool.limitPagesForTest(1)
        XCTAssertThrowsError(try spool.head()) { error in
            XCTAssertEqual(error as? FocusSpool.Failure, .storage(SQLITE_FULL))
        }
        XCTAssertEqual(try Data(contentsOf: archive), original)
        try spool.limitPagesForTest(8192)
        for count in [200, 200, 100] {
            let rows = try spool.head()
            XCTAssertEqual(rows.count, count)
            try spool.acknowledge(through: XCTUnwrap(rows.last?.seq))
        }
        XCTAssertTrue(try spool.head().isEmpty)
        XCTAssertFalse(FileManager.default.fileExists(atPath: archive.path))
    }

    func testFocusSpoolSQLiteFullRetainsNewPayloadAndRetriesWithoutLosingExistingRows() throws {
        let dir = try fixtureDirectory()
        let spool = FocusSpool(dataDir: dir)
        try spool.append(focusPayload(1))
        try spool.limitPagesForTest(1)
        var large = focusPayload(2)
        large["content"] = ["text": String(repeating: "x", count: 512 * 1024)]
        XCTAssertThrowsError(try spool.append(large)) { error in
            XCTAssertEqual(error as? FocusSpool.Failure, .storage(SQLITE_FULL))
        }
        XCTAssertEqual(try FocusSpool(dataDir: dir).head().compactMap { $0.payload["t_start"] as? Int }, [1])
        try spool.limitPagesForTest(8192)
        try spool.flush()
        XCTAssertEqual(try FocusSpool(dataDir: dir).head().compactMap { $0.payload["t_start"] as? Int }, [1, 2])
    }
    #endif

    func testFocusSpoolRejectsRedirectedDirectoriesDatabasesAndLegacyQueues() throws {
        let fm = FileManager.default
        let dir = try fixtureDirectory()
        let location = dir.appendingPathComponent("focus-pending")
        let target = try fixtureDirectory()
        let rootLink = dir.appendingPathComponent("redirect")
        try fm.createSymbolicLink(at: rootLink, withDestinationURL: target)
        XCTAssertThrowsError(try FocusSpool(dataDir: rootLink).head())
        try fm.createSymbolicLink(at: location, withDestinationURL: target)
        XCTAssertThrowsError(try FocusSpool(dataDir: dir).head())
        XCTAssertFalse(fm.fileExists(atPath: target.appendingPathComponent("queue.sqlite3").path))
        try fm.removeItem(at: location)
        let victim = target.appendingPathComponent("preserve")
        let sentinel = Data("fixture".utf8)
        try sentinel.write(to: victim)
        try fm.createDirectory(at: location, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
        let hardLink = location.appendingPathComponent("queue.sqlite3")
        try fm.linkItem(at: victim, to: hardLink)
        XCTAssertThrowsError(try FocusSpool(dataDir: dir).head())
        try fm.removeItem(at: hardLink)
        for path in ["focus-pending/queue.sqlite3", "focus-pending/queue.sqlite3-journal",
                     "focus-pending/queue.sqlite3-wal", "focus-pending/queue.sqlite3-shm",
                     "logs/focus_pending_queue.json"] {
            let link = dir.appendingPathComponent(path)
            try fm.createSymbolicLink(at: link, withDestinationURL: victim)
            XCTAssertThrowsError(try FocusSpool(dataDir: dir).head(), path)
            try fm.removeItem(at: link)
            XCTAssertEqual(try Data(contentsOf: victim), sentinel)
        }
    }

    func testFocusSpoolPrivatePermissionsAndFailedAckRetry() throws {
        let dir = try fixtureDirectory()
        let fm = FileManager.default
        let location = dir.appendingPathComponent("focus-pending")
        let database = location.appendingPathComponent("queue.sqlite3")
        let spool = FocusSpool(dataDir: dir)
        try spool.append(focusPayload(1))
        try spool.append(focusPayload(2))
        let first = try XCTUnwrap(spool.head().first)
        XCTAssertEqual(try fm.attributesOfItem(atPath: location.path)[.posixPermissions] as? Int, 0o700)
        XCTAssertEqual(try fm.attributesOfItem(atPath: database.path)[.posixPermissions] as? Int, 0o600)
        var handle: OpaquePointer?
        XCTAssertEqual(sqlite3_open_v2(database.path, &handle, SQLITE_OPEN_READWRITE, nil), SQLITE_OK)
        defer { sqlite3_close_v2(handle) }
        XCTAssertEqual(sqlite3_exec(handle, "BEGIN IMMEDIATE; DELETE FROM pending", nil, nil, nil), SQLITE_OK)
        let journal = try fm.attributesOfItem(atPath: database.path + "-journal")
        XCTAssertEqual(journal[.posixPermissions] as? Int, 0o600)
        XCTAssertEqual(sqlite3_exec(handle, "ROLLBACK", nil, nil, nil), SQLITE_OK)
        try fm.setAttributes([.posixPermissions: 0o500], ofItemAtPath: location.path)
        XCTAssertThrowsError(try spool.acknowledge(through: first.seq))
        try fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: location.path)
        XCTAssertEqual(try FocusSpool(dataDir: dir).head().count, 2)
        try spool.flush()
        XCTAssertEqual(try spool.head().compactMap { $0.payload["t_start"] as? Int }, [2])
    }
}
