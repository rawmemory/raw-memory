import CryptoKit
import Foundation
import XCTest
@testable import RawMemoryApp

final class StandaloneUpdateTests: XCTestCase {
    private let old = "v0.6.0-beta.9"
    private let newer = "v0.6.0-beta.10"

    private func feed(_ tag: String) throws -> Data {
        try JSONSerialization.data(withJSONObject: [
            "release_tag": tag, "install_command": "ignored", "release_download_url": "https://example.invalid/"
        ])
    }

    @MainActor
    func testPublishOnlyOnNewVersionAndKeepManualCheckAvailable() {
        let now = Date(timeIntervalSince1970: 100000)
        XCTAssertTrue(StandaloneUpdates.canPoll(after: nil, now: now))
        XCTAssertFalse(StandaloneUpdates.canPoll(after: now.addingTimeInterval(-21599), now: now))
        XCTAssertTrue(StandaloneUpdates.canPoll(after: now.addingTimeInterval(-21600), now: now))
        XCTAssertTrue(StandaloneUpdates.canPoll(after: now.addingTimeInterval(60), now: now))
        XCTAssertEqual(StandaloneUpdates.presentation(tag: nil, ignored: nil, manual: false), .hidden)
        XCTAssertEqual(StandaloneUpdates.presentation(tag: nil, ignored: old, manual: true), .noUpdate)
        XCTAssertEqual(StandaloneUpdates.presentation(tag: newer, ignored: old, manual: false), .available)
        XCTAssertEqual(StandaloneUpdates.presentation(tag: newer, ignored: newer, manual: false), .hidden)
        XCTAssertEqual(StandaloneUpdates.presentation(tag: newer, ignored: newer, manual: true), .available)
    }

    func testOnlyForwardWithinChannel() throws {
        XCTAssertEqual(try StandaloneRelease.nextTag(feed(newer), current: old), newer)
        XCTAssertEqual(try StandaloneRelease.nextTag(feed("v0.6.0"), current: newer), "v0.6.0")
        XCTAssertEqual(try StandaloneRelease.nextTag(feed("v1.0.0"), current: "v0.6.0"), "v1.0.0")
        XCTAssertNil(try StandaloneRelease.nextTag(feed(newer), current: newer))
        XCTAssertNil(try StandaloneRelease.nextTag(feed(old), current: newer))
        XCTAssertNil(try StandaloneRelease.nextTag(feed(newer), current: "v0.5.0"))
        XCTAssertEqual(try StandaloneRelease.asset(newer).absoluteString,
            "https://github.com/rawmemory/raw-memory/releases/download/\(newer)/RawMemory-Standalone-\(newer)-darwin-arm64.dmg")
    }

    func testTagInjectionAndUnknownInstalledVersionsAreRejected() throws {
        for tag in ["", "v1.0", "v1.0.0-beta.0", "v1.0.0-beta.01", "v2.0.0/../", "v2.0.0\n", "v1.0.0?x",
                    "v2.0.0#1", "v1.00.0", "v18446744073709551617.2.3"] {
            XCTAssertThrowsError(try StandaloneRelease.nextTag(feed(tag), current: old))
            XCTAssertThrowsError(try StandaloneRelease.nextTag(feed(newer), current: tag))
            XCTAssertThrowsError(try StandaloneRelease.asset(tag))
        }
        XCTAssertThrowsError(try StandaloneRelease.nextTag(Data(), current: old))
    }

    func testRedirectRequiresReleaseAssetCDN() throws {
        let cdn = "release-assets.githubusercontent.com"
        let path = "/github-production-release-asset/fixture"
        XCTAssertTrue(UpdateTransfer.allowedCDN(try XCTUnwrap(URL(string: "https://" + cdn + path))))
        for base in ["http://" + cdn, "https://x@" + cdn, "https://" + cdn + ".invalid",
                     "https://" + cdn + ":8443", "https://" + cdn + "/elsewhere"] {
            XCTAssertFalse(UpdateTransfer.allowedCDN(try XCTUnwrap(URL(string: base + path))))
        }
    }

    func testDigestBindsExactStandaloneBasenameAndActualBytes() throws {
        let data = Data("sample".utf8)
        let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
        let name = try StandaloneRelease.asset(newer).lastPathComponent
        let line = "\(digest)  \(name)\n"
        let release = try StandaloneRelease(tag: newer, checksum: Data(line.utf8))
        for invalid in [digest, line + line, line.replacingOccurrences(of: "Standalone-", with: ""),
                        line.replacingOccurrences(of: newer, with: old), "x" + line, line + "-"] {
            XCTAssertThrowsError(try StandaloneRelease(tag: newer, checksum: Data(invalid.utf8)))
        }
        let image = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: image) }
        try data.write(to: image)
        XCTAssertNoThrow(try release.verifyBytes(image))
        try Data("changed".utf8).write(to: image)
        XCTAssertThrowsError(try release.verifyBytes(image))
        try Data().write(to: image)
        XCTAssertThrowsError(try release.verifyBytes(image))
    }

    func testBundleAndEmbeddedEngineMustBothMatchBeforeRelaunch() throws {
        let files = FileManager.default
        let app = files.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".app")
        defer { try? files.removeItem(at: app) }
        let runtime = app.appendingPathComponent("Contents/Resources/runtime")
        let site = runtime.appendingPathComponent("lib/python3.12/site-packages/context_instrumentality-0.6.0b10.dist-info")
        try files.createDirectory(at: site, withIntermediateDirectories: true)
        try files.createDirectory(at: runtime.appendingPathComponent("bin"), withIntermediateDirectories: true)
        let command = runtime.appendingPathComponent("bin/raw-memory")
        try Data().write(to: command)
        try files.setAttributes([.posixPermissions: 0o700], ofItemAtPath: command.path)
        try Data().write(to: runtime.appendingPathComponent(".raw-memory-bundled"))
        func writeInfo(_ identifier: String, minimum: String = "14.0") throws {
            let info: [String: Any] = [
                "CFBundleIdentifier": identifier, "RawMemoryEmbeddedEngine": true, "RawMemoryRelease": newer,
                "CFBundleExecutable": "RawMemoryApp", "CFBundleVersion": "6010", "LSMinimumSystemVersion": minimum
            ]
            try PropertyListSerialization.data(fromPropertyList: info, format: .binary, options: 0)
                .write(to: app.appendingPathComponent("Contents/Info.plist"))
        }
        func validate(_ number: Int = 6009) throws -> Int {
            try StandaloneUpdateInstaller.validateBundle(app, tag: newer, newerThan: number)
        }
        let metadata = site.appendingPathComponent("METADATA")
        try writeInfo(StandaloneRelease.identifier)
        XCTAssertThrowsError(try validate())
        try Data("Name: context-instrumentality\nVersion: 0.6.0b9\n".utf8).write(to: metadata)
        XCTAssertThrowsError(try validate())
        try Data("Name: context-instrumentality\nVersion: 0.6.0b10\n".utf8).write(to: metadata)
        XCTAssertEqual(try validate(), 6010)
        XCTAssertThrowsError(try validate(6010))
        XCTAssertThrowsError(try validate(7000))
        try writeInfo("app.rawmemory.desktop.preview")
        XCTAssertThrowsError(try validate())
        try writeInfo(StandaloneRelease.identifier, minimum: "5000.0")
        XCTAssertThrowsError(try validate())
    }

    func testRealDirectoryExchangeRestoresOriginalWhenRestartCannotBeScheduled() throws {
        let files = FileManager.default
        let dir = files.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? files.removeItem(at: dir) }
        let live = dir.appendingPathComponent("应用 A.app")
        let staged = dir.appendingPathComponent("应用 B.app")
        let name = "marker"
        for (url, value) in [(live, "old"), (staged, "new")] {
            try files.createDirectory(at: url, withIntermediateDirectories: true)
            try Data(value.utf8).write(to: url.appendingPathComponent(name))
        }
        func read(_ url: URL) -> String? {
            try? String(contentsOf: url.appendingPathComponent(name), encoding: .utf8)
        }
        XCTAssertThrowsError(try StandaloneUpdateInstaller.exchange(live, staged) {
            XCTAssertEqual(read(live), "new")
            return false
        })
        XCTAssertEqual(read(live), "old")
        XCTAssertEqual(read(staged), "new")
        try StandaloneUpdateInstaller.exchange(live, staged) { true }
        XCTAssertEqual(read(live), "new")
        XCTAssertEqual(read(staged), "old")
        try files.removeItem(at: staged)
        XCTAssertThrowsError(try StandaloneUpdateInstaller.exchange(live, staged) {
            XCTFail("Never restart after a failed exchange")
            return true
        })
        XCTAssertEqual(read(live), "new")
    }
}
