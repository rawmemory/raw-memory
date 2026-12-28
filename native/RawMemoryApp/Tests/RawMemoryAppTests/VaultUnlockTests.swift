import Foundation
import LocalAuthentication
import Security
import XCTest
@testable import RawMemoryApp

final class VaultUnlockTests: XCTestCase {
    typealias Receipts = VaultKeychainHelper.ReadReceipts

    private func receipts() throws -> Receipts {
        let name = "test.vault.unlock.\(UUID().uuidString)"
        let isolated = try XCTUnwrap(UserDefaults(suiteName: name))
        addTeardownBlock { isolated.removePersistentDomain(forName: name) }
        return Receipts(defaults: isolated, buildID: "synthetic-build-a")
    }

    func testDuplicateOrRefusedSaveNeverUpdatesExistingMasterOrFallsBackAfterDenial() throws {
        let policy = try receipts()
        for statuses in [[errSecDuplicateItem], [errSecUserCanceled], [errSecAuthFailed],
                         [errSecInteractionNotAllowed], [errSecMissingEntitlement, errSecDuplicateItem]] {
            var attempts = statuses[...]
            let ok = VaultKeychainHelper.savePassphrase(
                "fixture-only", account: "sample", receipts: policy,
                add: { attrs in
                    guard let result = attempts.popFirst() else {
                        XCTFail("Unexpected save retry")
                        return errSecAuthFailed
                    }
                    XCTAssertEqual(attrs[kSecAttrService as String] as? String, "app.rawmemory.vault.master")
                    return result
                }
            )
            XCTAssertFalse(ok)
            XCTAssertTrue(attempts.isEmpty)
            XCTAssertFalse(policy.matches("sample"))
        }
    }

    func testBuildReceiptIsPerLibraryAndNeverTransfersToBlindDelegation() throws {
        let saved = try receipts()
        saved.record("sample")
        XCTAssertTrue(saved.matches("sample"))
        XCTAssertFalse(saved.matches("other"))
        XCTAssertFalse(saved.matches("sample", blind: true))
        saved.record("sample", blind: true)
        XCTAssertTrue(saved.matches("sample", blind: true))
        saved.clear("sample")
        XCTAssertFalse(saved.matches("sample"))
        XCTAssertTrue(saved.matches("sample", blind: true))
        for build in ["replacement", "", nil] {
            let other = Receipts(defaults: saved.defaults, buildID: build)
            XCTAssertFalse(other.permitsRead("sample", blind: true, allowPrevious: false))
            XCTAssertFalse(other.permitsRead("sample", blind: true, allowPrevious: true))
        }
    }

    func testOneTimeRecoveryRequiresSeparateChoiceAndVerifiedOwnerForFutureShortcut() throws {
        let saved = try receipts()
        for (recovery, remember, token) in [(true, false, "valid"), (true, true, ""), (false, true, "valid")] {
            saved.confirmShortcut("sample", recovery: recovery, remember: remember, ownerToken: token)
            XCTAssertFalse(saved.matches("sample"))
        }
        saved.confirmShortcut("sample", recovery: true, remember: true, ownerToken: "valid")
        XCTAssertTrue(saved.matches("sample"))
        XCTAssertFalse(saved.matches("sample", blind: true))
    }

    func testPreReceiptOrRebuiltAppCannotAccessPreviousItemDuringOrdinaryUnlock() async throws {
        let saved = try receipts()
        for policy in [saved, Receipts(defaults: saved.defaults, buildID: "synthetic-build-b")] {
            let res = await VaultKeychainHelper.retrieveWithBiometrics(
                account: "sample", reason: "test", receipts: policy,
                authenticate: { _, _ in XCTFail("Unexpected authentication"); return "no" },
                copyMatching: { _ in XCTFail("Unexpected Keychain access"); return (errSecAuthFailed, nil) }
            )
            XCTAssertNil(res.passphrase)
            XCTAssertTrue(res.error?.contains("主口令") == true)
            saved.record("sample")
        }
    }

    func testCancellationStopsEvenExplicitRecoveryBeforeReadingAnySecret() async throws {
        let saved = try receipts()
        let res = await VaultKeychainHelper.retrieveWithBiometrics(
            account: "sample", reason: "test", allowPrevious: true, receipts: saved,
            authenticate: { _, _ in "已取消验证" },
            copyMatching: { _ in XCTFail("Unexpected Keychain access"); return (errSecAuthFailed, nil) }
        )
        XCTAssertNil(res.passphrase)
        XCTAssertTrue(res.error?.contains("已取消") == true)
        XCTAssertFalse(saved.matches("sample"))
    }

    func testOnlyExplicitRecoveryCanRequestKeychainInteractionAfterOwnerAuthentication() async throws {
        let saved = try receipts()
        for recovery in [true, false] {
            if !recovery { saved.record("sample") }
            var context: LAContext?
            var calls = 0
            let res = await VaultKeychainHelper.retrieveWithBiometrics(
                account: "sample", reason: "test", allowPrevious: recovery, receipts: saved,
                authenticate: { ctx, _ in
                    XCTAssertEqual(ctx.touchIDAuthenticationAllowableReuseDuration, 0)
                    XCTAssertFalse(ctx.interactionNotAllowed)
                    context = ctx
                    return nil
                },
                copyMatching: { query in
                    calls += 1
                    let readContext = query[kSecUseAuthenticationContext as String] as? LAContext
                    XCTAssertTrue(readContext === context)
                    XCTAssertEqual(readContext?.interactionNotAllowed, !recovery)
                    XCTAssertEqual(query[kSecAttrService as String] as? String, "app.rawmemory.vault.master")
                    XCTAssertEqual(query[kSecAttrAccount as String] as? String, "sample")
                    XCTAssertEqual(query[kSecReturnData as String] as? Bool, true)
                    return (errSecSuccess, Data("fixture-only".utf8) as NSData)
                }
            )
            XCTAssertEqual(res.passphrase, "fixture-only")
            XCTAssertNil(res.error)
            XCTAssertEqual(calls, 1)
            // Nothing persists before the Vault backend verifies the password.
            XCTAssertEqual(saved.matches("sample"), !recovery)
        }
    }

    func testStaleReceiptCannotKeepRetryingAfterReadNeedsInteraction() async throws {
        let saved = try receipts()
        saved.record("sample")
        let result = await VaultKeychainHelper.retrieveWithBiometrics(
            account: "sample", reason: "test", receipts: saved,
            authenticate: { _, _ in nil },
            copyMatching: { _ in (errSecInteractionNotAllowed, nil) }
        )
        XCTAssertNil(result.passphrase)
        XCTAssertFalse(saved.matches("sample"))
    }

    func testDeniedOrMalformedKeychainResponseNeverRetriesInteractively() async throws {
        let saved = try receipts()
        for status in [errSecInteractionNotAllowed, errSecAuthFailed, errSecUserCanceled,
                       errSecItemNotFound, errSecMissingEntitlement, errSecSuccess] {
            var calls = 0
            let res = await VaultKeychainHelper.retrieveWithBiometrics(
                account: "sample", reason: "test", allowPrevious: true, receipts: saved,
                authenticate: { _, _ in nil },
                copyMatching: { _ in
                    calls += 1
                    return (status, Data([0xff]) as NSData)
                }
            )
            XCTAssertEqual(calls, 1)
            XCTAssertNil(res.passphrase)
            XCTAssertTrue(res.error?.contains("主口令") == true)
            XCTAssertFalse(saved.matches("sample"))
        }
    }
}
