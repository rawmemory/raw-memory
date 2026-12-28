import AppKit
import Foundation
import LocalAuthentication
import os
import Security
import SwiftUI

struct VaultAttachmentSummary: Identifiable, Equatable, Sendable {
    var id: String { attachmentId }
    let attachmentId: String
    let recordId: String
    let recordTitle: String
    let slot: String
    let slotLabel: String
    let label: String
    let filename: String
    let mimeType: String
    let byteSize: Int

    var displaySlotTitle: String {
        if !slotLabel.isEmpty { return slotLabel }
        if !label.isEmpty { return label }
        switch slot {
        case "id_front": return "身份证人像面"
        case "id_back": return "身份证国徽面"
        case "id_handheld": return "手持身份证"
        case "license_original": return "营业执照正本"
        case "license_copy": return "营业执照副本"
        case "license_stamped": return "盖章复印件"
        case "passport_bio": return "护照资料页"
        default: return "证件/图片原件"
        }
    }

    var formattedByteSize: String {
        if byteSize <= 0 { return "" }
        if byteSize < 1024 { return "\(byteSize) B" }
        if byteSize < 1024 * 1024 {
            return "\(max(1, Int((Double(byteSize) / 1024.0).rounded()))) KB"
        }
        return String(format: "%.1f MB", Double(byteSize) / (1024.0 * 1024.0))
    }
}

struct VaultPendingRequest: Identifiable, Equatable, Sendable {
    let id: String
    let mode: String
    let agentName: String
    let subjectId: String
    let recordId: String
    let requestedFields: [String]
    let requestedFieldLabels: [String: String]
    let purpose: String
    let targetOrigin: String
    let command: [String]
    let copyTtlSeconds: Int
    let httpMethod: String
    let httpUrl: String
    let attachmentSummaries: [VaultAttachmentSummary]
    let deliveryMode: String
    let watermark: Bool
    let watermarkText: String
    let ttlSeconds: Int
    let createdAt: Int64
    let expiresAt: Int64

    var isBlindMode: Bool {
        mode == "blind_grant" || mode == "blind_exec" || mode == "blind_copy" || mode == "blind_http"
    }

    var isScopedFileMode: Bool {
        mode == "scoped_file"
    }

    var formattedAgentName: String {
        let raw = agentName.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !raw.isEmpty else { return "AI 助手" }
        switch raw.lowercased() {
        case "antigravity": return "Antigravity"
        case "codex": return "Codex"
        case "claude", "claude_desktop", "claude-desktop": return "Claude"
        case "claude_code", "claude-code": return "Claude Code"
        case "cursor": return "Cursor"
        case "windsurf": return "Windsurf"
        case "gemini", "gemini_cli", "gemini-cli": return "Gemini CLI"
        case "opencode": return "OpenCode"
        case "zed": return "Zed"
        case "agent": return "AI 助手"
        default: return raw
        }
    }

    static func humanizedFieldLabel(for key: String, labels: [String: String] = [:]) -> String {
        let lower = key.lowercased()
        switch lower {
        case "full_name": return "姓名"
        case "legal_name_en": return "英文法定名"
        case "holder_name": return "持有人姓名"
        case "birth_date": return "出生日期"
        case "role_relation": return "身份关系"
        case "phone", "phones": return "联系电话"
        case "email", "emails": return "电子邮箱"
        case "address", "addresses", "billing_address", "registered_address": return "地址"
        case "postal_code": return "邮政编码"
        case "doc_type": return "证件类型"
        case "doc_number": return "证件号码"
        case "issue_date": return "签发日期"
        case "expiry_date": return "有效期"
        case "expiry_month": return "有效期（月）"
        case "expiry_year": return "有效期（年）"
        case "issuing_authority": return "签发机关"
        case "company_name": return "公司名称"
        case "legal_representative": return "法定代表人"
        case "credit_code", "tax_id", "unified_social_credit_code": return "统一社会信用代码 / 税号"
        case "bank_name": return "开户银行"
        case "bank_account", "bank_accounts": return "银行账号"
        case "card_number": return "银行卡号"
        case "cardholder_name": return "持卡人姓名"
        case "cvv", "cvc": return "安全码"
        case "username": return "登录账号"
        case "password": return "登录密码"
        case "totp_secret": return "验证码密钥"
        case "api_key", "apikey", "access_token", "secret_key": return "API Key"
        case "token", "secret", "value":
            if let mapped = labels[key]?.trimmingCharacters(in: .whitespacesAndNewlines),
               !mapped.isEmpty,
               mapped != key,
               !mapped.contains("/")
            {
                return mapped
            }
            return "加密凭据"
        default:
            if let mapped = labels[key]?.trimmingCharacters(in: .whitespacesAndNewlines),
               !mapped.isEmpty,
               mapped != key
            {
                return mapped
            }
            let words = key.split(whereSeparator: { $0 == "_" || $0 == "-" }).map { $0.capitalized }
            return words.isEmpty ? key : words.joined(separator: " ")
        }
    }

    static func cleanOriginHost(from raw: String) -> String {
        let candidate = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !candidate.isEmpty else { return "" }
        if let comps = URLComponents(string: candidate), let host = comps.host, !host.isEmpty {
            let hostPort = comps.port.map { "\(host):\($0)" } ?? host
            if comps.scheme?.lowercased() == "http" {
                return "http://\(hostPort)"
            }
            return hostPort
        }
        return candidate
            .replacingOccurrences(of: "https://", with: "")
            .trimmingCharacters(in: CharacterSet(charactersIn: "/"))
    }

    func displayFieldLabel(for key: String) -> String {
        Self.humanizedFieldLabel(for: key, labels: requestedFieldLabels)
    }

    var modeBadgeTitle: String {
        switch mode {
        case "scoped_file": return "证件图片临时授权（到期自动擦除）"
        case "blind_grant": return "高敏凭据自动填表（明文不给 AI）"
        case "blind_exec": return "本地命令安全注入（输出自动脱敏）"
        case "blind_copy":
            return attachmentSummaries.isEmpty
                ? "安全剪贴板交付（防采集 · 自动清空）"
                : "证件图片安全剪贴板（防采集 · 自动清空）"
        case "blind_http":
            return attachmentSummaries.isEmpty
                ? "受控 API 代理请求（零密钥暴露）"
                : "受控证件上传代理（零原图暴露）"
        default: return "隐私字段单次确认"
        }
    }

    var displayOriginHost: String {
        let trimmedTarget = targetOrigin.trimmingCharacters(in: .whitespacesAndNewlines)
        let candidate = !trimmedTarget.isEmpty ? trimmedTarget : (mode == "blind_http" ? httpUrl.trimmingCharacters(in: .whitespacesAndNewlines) : "")
        return Self.cleanOriginHost(from: candidate)
    }

    var hasWebsiteOrigin: Bool {
        !targetOrigin.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    /// Strict security boundary: permanent website trust is ONLY offered for non-attachment blind
    /// website modes (`blind_grant`, `blind_http`) so T2 plaintext/document prompts cannot silently
    /// elevate an origin into global T3 `trusted_hosts`.
    var supportsPermanentTrust: Bool {
        hasWebsiteOrigin && (mode == "blind_grant" || (mode == "blind_http" && attachmentSummaries.isEmpty))
    }

    var compactHeaderTitle: String {
        switch mode {
        case "blind_grant":
            return "\(formattedAgentName) 请求自动填表"
        case "blind_exec":
            return "\(formattedAgentName) 请求注入凭据"
        case "blind_copy":
            return attachmentSummaries.isEmpty
                ? "\(formattedAgentName) 请求安全复制"
                : "\(formattedAgentName) 请求复制证件"
        case "blind_http":
            return attachmentSummaries.isEmpty
                ? "\(formattedAgentName) 请求代理调用"
                : "\(formattedAgentName) 请求上传证件"
        case "scoped_file":
            return "\(formattedAgentName) 请求使用证件"
        default:
            return "\(formattedAgentName) 请求读取信息"
        }
    }

    var compactHeaderSubtitle: String {
        switch mode {
        case "scoped_file":
            return watermark ? "\(ttlSeconds)s 自动擦除 · 动态水印" : "\(ttlSeconds)s 自动擦除 · 只读副本"
        case "blind_copy":
            return "防采集剪贴板 · \(copyTtlSeconds)s 清空"
        case "blind_exec":
            return "本地命令注入 · 输出脱敏"
        case "blind_http":
            return attachmentSummaries.isEmpty ? "受控代理 · 零密钥暴露" : "受控代理 · 零原图暴露"
        case "blind_grant":
            return "明文不经过 AI"
        default:
            return "单次确认放行"
        }
    }

    var targetSummaryText: String {
        if !displayOriginHost.isEmpty {
            return displayOriginHost
        }
        switch mode {
        case "blind_exec": return "本地命令执行"
        case "blind_copy": return "安全剪贴板"
        case "scoped_file": return "受限临时目录"
        default: return "本次会话"
        }
    }
}

struct VaultConcealedField: Identifiable, Sendable {
    var id: String { key }
    let key: String
    let label: String
    let value: String
    let recordKind: String

    init(key: String, label: String, value: String, recordKind: String = "") {
        self.key = key
        self.label = label
        self.value = value
        self.recordKind = recordKind
    }

    var semanticLabel: String {
        let lowerKey = key.lowercased()
        let lowerKind = recordKind.lowercased()
        if lowerKey == "value" {
            switch lowerKind {
            case "api_key": return "API Key"
            case "credential": return "登录密码"
            case "note": return "加密备忘"
            default: break
            }
        }
        return label
    }

    var copyButtonTitle: String {
        let lowerKey = key.lowercased()
        let lowerKind = recordKind.lowercased()
        switch lowerKey {
        case "password": return "复制登录密码"
        case "username": return "复制登录账号"
        case "api_key", "apikey", "access_token", "secret_key": return "复制 API Key"
        case "totp_secret": return "复制验证码/密钥"
        case "card_number": return "复制卡号"
        case "cvv", "cvc": return "复制安全码"
        case "expiry_month": return "复制有效期（月）"
        case "expiry_year": return "复制有效期（年）"
        case "cardholder_name": return "复制持卡人姓名"
        case "doc_number": return "复制证件号码"
        case "bank_account", "bank_accounts": return "复制银行账号"
        case "phone", "phones": return "复制联系电话"
        case "email", "emails": return "复制电子邮箱"
        case "value":
            if lowerKind == "api_key" { return "复制 API Key" }
            if lowerKind == "credential" { return "复制登录密码" }
            if semanticLabel == "API Key" { return "复制 API Key" }
            return "复制安全凭据"
        case "token", "secret":
            return semanticLabel == "API Key" ? "复制 API Key" : "复制安全凭据"
        default:
            return "复制\(semanticLabel)"
        }
    }
}

enum VaultKeychainHelper {
    enum AccessProtectionMode: String, Sendable {
        case unknown = "unknown"
        case accessControl = "sec_access_control"
        case loginKeychainFallback = "login_keychain_fallback"
    }

    private static let service = "app.rawmemory.vault.master"
    private static let blindDelegateService = "app.rawmemory.vault.blind_delegate"
    private static let logger = Logger(subsystem: "app.rawmemory.desktop", category: "VaultKeychain")
    private static let stateLock = NSLock()
    private static var _masterProtectionMode: AccessProtectionMode = .unknown
    private static var _lastAccessControlFallbackStatus: OSStatus?

    static var masterProtectionMode: AccessProtectionMode {
        stateLock.lock()
        defer { stateLock.unlock() }
        return _masterProtectionMode
    }

    static var usedAccessControlFallback: Bool {
        masterProtectionMode == .loginKeychainFallback
    }

    static var lastAccessControlFallbackStatus: OSStatus? {
        stateLock.lock()
        defer { stateLock.unlock() }
        return _lastAccessControlFallbackStatus
    }

    private static func recordProtectionMode(_ mode: AccessProtectionMode, fallbackStatus: OSStatus?) {
        stateLock.lock()
        _masterProtectionMode = mode
        _lastAccessControlFallbackStatus = fallbackStatus
        stateLock.unlock()
    }

    static func accountKey(for dataDir: URL) -> String {
        EngineManager.sha256Prefix(dataDir.standardizedFileURL.path, length: 24)
    }

    // A login-keychain item can keep an ACL for a previous ad-hoc build. Attribute
    // queries alone don't tell us if reading its data would open a system dialog.
    // Receipts contain no secrets and can only suppress an attempted read. The
    // Keychain ACL, owner authentication and Vault verification remain mandatory.
    struct ReadReceipts {
        let defaults: UserDefaults
        let buildID: String?

        private func key(_ account: String, blind: Bool) -> String {
            "rawmemory.vault.keychainBuild.\(blind ? "delegate" : "master").\(account)"
        }

        func matches(_ account: String, blind: Bool = false) -> Bool {
            guard let buildID, !buildID.isEmpty else { return false }
            return defaults.string(forKey: key(account, blind: blind)) == buildID
        }

        func permitsRead(_ account: String, blind: Bool, allowPrevious: Bool) -> Bool {
            matches(account, blind: blind) || (!blind && allowPrevious)
        }

        func confirmShortcut(_ account: String, recovery: Bool, remember: Bool, ownerToken: String) {
            guard recovery, remember, !ownerToken.isEmpty else { return }
            record(account)
        }

        func record(_ account: String, blind: Bool = false) {
            defaults.set(buildID, forKey: key(account, blind: blind))
        }

        func clear(_ account: String, blind: Bool = false) {
            defaults.removeObject(forKey: key(account, blind: blind))
        }

        static let current = ReadReceipts(defaults: .standard, buildID: PermissionsManager.keychainBuildID)
    }

    private static func blindDelegateFlagKey(for account: String) -> String {
        "rawmemory.vault.blindDelegateEnabled.\(account)"
    }

    private static func blindDelegateOptOutKey(for account: String) -> String {
        "rawmemory.vault.blindDelegateOptedOut.\(account)"
    }

    static func isBlindDelegateOptedOut(account: String) -> Bool {
        UserDefaults.standard.bool(forKey: blindDelegateOptOutKey(for: account))
    }

    static func setBlindDelegateOptedOut(_ optedOut: Bool, account: String) {
        UserDefaults.standard.set(optedOut, forKey: blindDelegateOptOutKey(for: account))
    }

    static func isBlindDelegateEnabled(account: String) -> Bool {
        !isBlindDelegateOptedOut(account: account)
            && UserDefaults.standard.bool(forKey: blindDelegateFlagKey(for: account))
            && ReadReceipts.current.matches(account, blind: true)
            && hasBlindDelegatePassphrase(account: account)
    }

    static func setBlindDelegateEnabled(_ enabled: Bool, account: String) {
        UserDefaults.standard.set(enabled, forKey: blindDelegateFlagKey(for: account))
    }

    static func hasStoredPassphrase(account: String) -> Bool {
        let ctx = LAContext()
        ctx.interactionNotAllowed = true
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecMatchLimit as String: kSecMatchLimitOne,
            kSecReturnAttributes as String: true,
            kSecUseAuthenticationContext as String: ctx,
        ]
        var result: AnyObject?
        let status = SecItemCopyMatching(query as CFDictionary, &result)
        return status == errSecSuccess || status == errSecInteractionNotAllowed
    }

    static func hasBlindDelegatePassphrase(account: String) -> Bool {
        let ctx = LAContext()
        ctx.interactionNotAllowed = true
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: blindDelegateService,
            kSecAttrAccount as String: account,
            kSecMatchLimit as String: kSecMatchLimitOne,
            kSecReturnAttributes as String: true,
            kSecUseAuthenticationContext as String: ctx,
        ]
        var result: AnyObject?
        let status = SecItemCopyMatching(query as CFDictionary, &result)
        return status == errSecSuccess || status == errSecInteractionNotAllowed
    }

    private static func updateExistingKeychainItem(
        service itemService: String,
        account: String,
        data: Data
    ) -> OSStatus {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: itemService,
            kSecAttrAccount as String: account,
        ]
        let updateAttrs: [String: Any] = [
            kSecValueData as String: data,
        ]
        return SecItemUpdate(query as CFDictionary, updateAttrs as CFDictionary)
    }

    private static func addKeychainItem(
        service itemService: String,
        account: String,
        data: Data,
        accessFlags: SecAccessControlCreateFlags,
        add: ([String: Any]) -> OSStatus = KeychainACLUpgradeOps.live.add
    ) -> Bool {
        var accessErr: Unmanaged<CFError>?
        defer { _ = accessErr?.takeRetainedValue() }
        var aclStatus: OSStatus = errSecParam
        if let accessControl = SecAccessControlCreateWithFlags(
            kCFAllocatorDefault,
            kSecAttrAccessibleWhenUnlockedThisDeviceOnly,
            accessFlags,
            &accessErr
        ) {
            let hardenedAttrs: [String: Any] = [
                kSecClass as String: kSecClassGenericPassword,
                kSecAttrService as String: itemService,
                kSecAttrAccount as String: account,
                kSecAttrAccessControl as String: accessControl,
                kSecAttrSynchronizable as String: kCFBooleanFalse as Any,
                kSecValueData as String: data,
            ]
            aclStatus = add(hardenedAttrs)
            if aclStatus == errSecSuccess {
                if itemService == service {
                    recordProtectionMode(.accessControl, fallbackStatus: nil)
                }
                return true
            }
            if aclStatus == errSecDuplicateItem { return false }
        }
        // Never turn a refusal or an unexpected error into a second, less protected save.
        guard [errSecMissingEntitlement, errSecUnimplemented, errSecParam].contains(aclStatus) else {
            return false
        }
        // Clean fallback for ad-hoc / unsigned or file-based login Keychain builds without Data Protection Keychain entitlements
        if !accessFlags.isEmpty {
            logger.notice(
                "Keychain ACL fallback active (service=\(itemService, privacy: .public), acl_fallback=true, acl_status=\(aclStatus, privacy: .public))"
            )
        }
        let fallbackAttrs: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: itemService,
            kSecAttrAccount as String: account,
            kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly,
            kSecAttrSynchronizable as String: kCFBooleanFalse as Any,
            kSecValueData as String: data,
        ]
        let fallbackStatus = add(fallbackAttrs)
        if fallbackStatus == errSecSuccess {
            if itemService == service {
                recordProtectionMode(.loginKeychainFallback, fallbackStatus: aclStatus)
            }
            return true
        }
        if fallbackStatus == errSecDuplicateItem { return false }
        logger.error(
            "Keychain item add failed (service=\(itemService, privacy: .public), status=\(fallbackStatus, privacy: .public))"
        )
        return false
    }

    /// Injectable Security framework operations so Keychain `.userPresence` ACL upgrade & rollback
    /// paths can be unit-tested deterministically without mutating the user's real Keychain.
    struct KeychainACLUpgradeOps {
        var copyMatching: ([String: Any]) -> (OSStatus, AnyObject?)
        var add: ([String: Any]) -> OSStatus
        var delete: ([String: Any]) -> OSStatus
        var createAccessControl: (SecAccessControlCreateFlags) -> (SecAccessControl?, OSStatus)

        static let live = KeychainACLUpgradeOps(
            copyMatching: { query in
                var result: AnyObject?
                let status = SecItemCopyMatching(query as CFDictionary, &result)
                return (status, result)
            },
            add: { attrs in
                SecItemAdd(attrs as CFDictionary, nil)
            },
            delete: { query in
                SecItemDelete(query as CFDictionary)
            },
            createAccessControl: { flags in
                var accessErr: Unmanaged<CFError>?
                defer { _ = accessErr?.takeRetainedValue() }
                if let acl = SecAccessControlCreateWithFlags(
                    kCFAllocatorDefault,
                    kSecAttrAccessibleWhenUnlockedThisDeviceOnly,
                    flags,
                    &accessErr
                ) {
                    return (acl, errSecSuccess)
                }
                return (nil, errSecParam)
            }
        )
    }

    /// Detect whether an existing Keychain item lacks `SecAccessControl` (i.e. was saved under
    /// `.loginKeychainFallback`) and can therefore be upgraded to `.userPresence`.
    /// Fails safe (`false`) on unexpected errors so already-hardened items are never replaced.
    static func existingItemNeedsACLUpgrade(
        service itemService: String,
        account: String,
        ops: KeychainACLUpgradeOps = .live
    ) -> Bool {
        let attrCtx = LAContext()
        attrCtx.interactionNotAllowed = true
        let attrQuery: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: itemService,
            kSecAttrAccount as String: account,
            kSecMatchLimit as String: kSecMatchLimitOne,
            kSecReturnAttributes as String: true,
            kSecUseAuthenticationContext as String: attrCtx,
        ]
        let (attrStatus, attrObj) = ops.copyMatching(attrQuery)
        if attrStatus == errSecInteractionNotAllowed {
            if itemService == service {
                recordProtectionMode(.accessControl, fallbackStatus: nil)
            }
            return false
        }
        guard attrStatus == errSecSuccess else {
            return false
        }
        if let attrs = attrObj as? [String: Any], attrs[kSecAttrAccessControl as String] != nil {
            if itemService == service {
                recordProtectionMode(.accessControl, fallbackStatus: nil)
            }
            return false
        }

        // Confirm the item's secret payload is silently readable without user presence
        // (rules out locked Keychain false positives).
        let dataCtx = LAContext()
        dataCtx.interactionNotAllowed = true
        let dataQuery: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: itemService,
            kSecAttrAccount as String: account,
            kSecMatchLimit as String: kSecMatchLimitOne,
            kSecReturnData as String: true,
            kSecUseAuthenticationContext as String: dataCtx,
        ]
        let (dataStatus, _) = ops.copyMatching(dataQuery)
        if dataStatus == errSecInteractionNotAllowed {
            if itemService == service {
                recordProtectionMode(.accessControl, fallbackStatus: nil)
            }
            return false
        }
        return dataStatus == errSecSuccess
    }

    /// Upgrade an existing `.loginKeychainFallback` item to stronger `SecAccessControl` (`.userPresence`)
    /// when running on a build that supports Data Protection Keychain ACLs.
    ///
    /// Safety invariant:
    /// 1. Pre-flight probes ACL support with a benign temporary account BEFORE deleting the existing item;
    ///    if the build cannot add `.userPresence` items (e.g. unsigned/ad-hoc `-34018`), the existing
    ///    item is never touched or deleted.
    /// 2. If the hardened re-add fails unexpectedly after delete, immediately rolls back by re-adding
    ///    the fallback item with `data` so the stored secret is never lost.
    @discardableResult
    static func upgradeExistingItemACLIfNeeded(
        service itemService: String,
        account: String,
        data: Data,
        accessFlags: SecAccessControlCreateFlags,
        ops: KeychainACLUpgradeOps = .live
    ) -> Bool {
        guard !accessFlags.isEmpty else { return true }
        guard existingItemNeedsACLUpgrade(service: itemService, account: account, ops: ops) else {
            return true
        }

        let (maybeACL, createStatus) = ops.createAccessControl(accessFlags)
        guard let accessControl = maybeACL else {
            if itemService == service {
                recordProtectionMode(.loginKeychainFallback, fallbackStatus: createStatus)
            }
            return true
        }

        // Step 1: Pre-flight probe on a temporary staging account so unsigned builds never delete
        // the working fallback item.
        let probeAccount = "\(account).acl_probe.\(UUID().uuidString)"
        let probeAttrs: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: itemService,
            kSecAttrAccount as String: probeAccount,
            kSecAttrAccessControl as String: accessControl,
            kSecAttrSynchronizable as String: kCFBooleanFalse as Any,
            kSecValueData as String: Data([0x00]),
        ]
        let probeStatus = ops.add(probeAttrs)
        if probeStatus == errSecSuccess {
            let probeDeleteQuery: [String: Any] = [
                kSecClass as String: kSecClassGenericPassword,
                kSecAttrService as String: itemService,
                kSecAttrAccount as String: probeAccount,
            ]
            _ = ops.delete(probeDeleteQuery)
        } else {
            if itemService == service {
                recordProtectionMode(.loginKeychainFallback, fallbackStatus: probeStatus)
            }
            logger.notice(
                "Keychain ACL upgrade skipped; fallback item preserved (service=\(itemService, privacy: .public), acl_upgrade_skipped=true, acl_status=\(probeStatus, privacy: .public))"
            )
            return true
        }

        // Step 2: Replace fallback item with hardened `.userPresence` ACL item, with rollback on failure.
        let deleteQuery: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: itemService,
            kSecAttrAccount as String: account,
        ]
        let deleteStatus = ops.delete(deleteQuery)
        guard deleteStatus == errSecSuccess || deleteStatus == errSecItemNotFound else {
            if itemService == service {
                recordProtectionMode(.loginKeychainFallback, fallbackStatus: deleteStatus)
            }
            logger.error(
                "Keychain ACL upgrade delete failed; existing item preserved (service=\(itemService, privacy: .public), status=\(deleteStatus, privacy: .public))"
            )
            return true
        }

        let hardenedAttrs: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: itemService,
            kSecAttrAccount as String: account,
            kSecAttrAccessControl as String: accessControl,
            kSecAttrSynchronizable as String: kCFBooleanFalse as Any,
            kSecValueData as String: data,
        ]
        let hardenedStatus = ops.add(hardenedAttrs)
        if hardenedStatus == errSecSuccess {
            if itemService == service {
                recordProtectionMode(.accessControl, fallbackStatus: nil)
            }
            logger.notice(
                "Keychain item upgraded to SecAccessControl (service=\(itemService, privacy: .public), acl_upgraded=true)"
            )
            return true
        }

        // Rollback: restore the fallback item immediately so the secret is never lost.
        let fallbackAttrs: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: itemService,
            kSecAttrAccount as String: account,
            kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly,
            kSecAttrSynchronizable as String: kCFBooleanFalse as Any,
            kSecValueData as String: data,
        ]
        let rollbackStatus = ops.add(fallbackAttrs)
        if rollbackStatus == errSecSuccess {
            if itemService == service {
                recordProtectionMode(.loginKeychainFallback, fallbackStatus: hardenedStatus)
            }
            logger.error(
                "Keychain ACL upgrade add failed; rolled back to fallback item (service=\(itemService, privacy: .public), acl_status=\(hardenedStatus, privacy: .public))"
            )
            return true
        }
        logger.error(
            "Keychain ACL upgrade rollback failed (service=\(itemService, privacy: .public), acl_status=\(hardenedStatus, privacy: .public), rollback_status=\(rollbackStatus, privacy: .public))"
        )
        return false
    }

    private static func upsertKeychainItem(
        service itemService: String,
        account: String,
        data: Data,
        accessFlags: SecAccessControlCreateFlags
    ) -> Bool {
        let updateStatus = updateExistingKeychainItem(
            service: itemService,
            account: account,
            data: data
        )
        if updateStatus == errSecSuccess {
            if !accessFlags.isEmpty {
                return upgradeExistingItemACLIfNeeded(
                    service: itemService,
                    account: account,
                    data: data,
                    accessFlags: accessFlags
                )
            }
            return true
        }
        if updateStatus == errSecItemNotFound {
            return addKeychainItem(
                service: itemService,
                account: account,
                data: data,
                accessFlags: accessFlags
            )
        }
        // Preserve existing Keychain secret on unexpected update failure instead of deleting it.
        logger.error(
            "Keychain atomic update failed; existing item preserved (service=\(itemService, privacy: .public), status=\(updateStatus, privacy: .public))"
        )
        return false
    }

    @discardableResult
    static func savePassphrase(
        _ passphrase: String, account: String, receipts: ReadReceipts = .current,
        add: ([String: Any]) -> OSStatus = KeychainACLUpgradeOps.live.add
    ) -> Bool {
        guard let data = passphrase.data(using: .utf8), !data.isEmpty else { return false }
        // Only create a new shortcut. A stale UI or a concurrent save must never
        // replace a previous password, even if attribute lookup reported no item.
        let saved = addKeychainItem(
            service: service,
            account: account,
            data: data,
            accessFlags: .userPresence,
            add: add
        )
        if saved { receipts.record(account) }
        return saved
    }

    static func deletePassphrase(account: String) {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
        SecItemDelete(query as CFDictionary)
        ReadReceipts.current.clear(account)
        recordProtectionMode(.unknown, fallbackStatus: nil)
    }

    @discardableResult
    static func saveBlindDelegatePassphrase(_ passphrase: String, account: String) -> Bool {
        guard let data = passphrase.data(using: .utf8), !data.isEmpty else { return false }
        let ok = upsertKeychainItem(
            service: blindDelegateService,
            account: account,
            data: data,
            accessFlags: []
        )
        if ok {
            ReadReceipts.current.record(account, blind: true)
            setBlindDelegateEnabled(true, account: account)
        }
        return ok
    }

    static func deleteBlindDelegatePassphrase(account: String) {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: blindDelegateService,
            kSecAttrAccount as String: account,
        ]
        SecItemDelete(query as CFDictionary)
        ReadReceipts.current.clear(account, blind: true)
        setBlindDelegateEnabled(false, account: account)
    }

    /// Reads the owner-opted-in blind-delegate key silently on app launch.
    /// STRICT INVARIANT: This credential MUST ONLY be posted to `/api/vault/blind-delegate/arm`
    /// with `unlock_ui: false` (T3 non-plaintext blind use only) — NEVER to `/api/vault/unlock`.
    static func readBlindDelegatePassphraseSilently(account: String) -> String? {
        guard !isBlindDelegateOptedOut(account: account),
              UserDefaults.standard.bool(forKey: blindDelegateFlagKey(for: account))
        else { return nil }
        return readSavedCredential(account: account, blind: true, context: LAContext())
    }

    private static func authenticateOwner(_ ctx: LAContext, reason: String) async -> String? {
        var authErr: NSError?
        guard ctx.canEvaluatePolicy(.deviceOwnerAuthentication, error: &authErr) else {
            return authErr?.localizedDescription ?? "本机未启用 Touch ID 或系统密码验证"
        }
        let evalResult: (Bool, String?) = await withCheckedContinuation { cont in
            ctx.evaluatePolicy(.deviceOwnerAuthentication, localizedReason: reason) { ok, err in
                if ok && err == nil {
                    cont.resume(returning: (true, nil))
                } else if let laErr = err as? LAError {
                    let msg: String
                    switch laErr.code {
                    case .userCancel, .appCancel, .systemCancel:
                        msg = "已取消生物识别验证"
                    case .biometryLockout:
                        msg = "Touch ID 已被系统锁定，请先输入设备密码解锁"
                    case .authenticationFailed:
                        msg = "Touch ID / 身份验证未通过"
                    default:
                        msg = laErr.localizedDescription
                    }
                    cont.resume(returning: (false, msg))
                } else {
                    cont.resume(returning: (false, err?.localizedDescription ?? "生物识别验证失败"))
                }
            }
        }
        return evalResult.0 ? nil : (evalResult.1 ?? "已取消生物识别验证")
    }

    // File-based login keychains do not offer the same UI guarantees as the
    // Data Protection keychain. Check the build *before* requesting secret data.
    private static func readSavedCredential(
        account: String, blind: Bool, context: LAContext, allowPrevious: Bool = false,
        receipts: ReadReceipts = .current,
        copyMatching: ([String: Any]) -> (OSStatus, AnyObject?) = KeychainACLUpgradeOps.live.copyMatching
    ) -> String? {
        guard receipts.permitsRead(account, blind: blind, allowPrevious: allowPrevious) else { return nil }
        // Only the explicit "use previously saved password" action may prompt.
        context.interactionNotAllowed = blind || !allowPrevious
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: blind ? blindDelegateService : service,
            kSecAttrAccount as String: account,
            kSecMatchLimit as String: kSecMatchLimitOne,
            kSecReturnData as String: true,
            kSecUseAuthenticationContext as String: context,
        ]
        let (status, item) = copyMatching(query)
        if status == errSecInteractionNotAllowed || status == errSecAuthFailed || status == errSecUserCanceled {
            // A receipt does not prove the OS still trusts this application.
            receipts.clear(account, blind: blind)
        }
        guard status == errSecSuccess, let data = item as? Data,
              let pw = String(data: data, encoding: .utf8), !pw.isEmpty else { return nil }
        return pw
    }

    static func retrieveWithBiometrics(
        account: String, reason: String, allowPrevious: Bool = false,
        receipts: ReadReceipts = .current,
        authenticate: (LAContext, String) async -> String? = authenticateOwner,
        copyMatching: ([String: Any]) -> (OSStatus, AnyObject?) = KeychainACLUpgradeOps.live.copyMatching
    ) async -> (passphrase: String?, error: String?) {
        guard receipts.permitsRead(account, blind: false, allowPrevious: allowPrevious) else {
            return (nil, "请使用资料库主口令，或在「加密资料库」中选择已保存的口令。")
        }
        let ctx = LAContext()
        ctx.touchIDAuthenticationAllowableReuseDuration = 0
        if let error = await authenticate(ctx, reason) {
            return (nil, "\(error)。也可以改用资料库主口令。")
        }
        guard let pw = readSavedCredential(
            account: account, blind: false, context: ctx, allowPrevious: allowPrevious,
            receipts: receipts, copyMatching: copyMatching
        ) else {
            return (nil, "无法读取已存口令。请改用资料库主口令，原有钥匙串记录已保留。")
        }
        return (pw, nil)
    }
}

enum VaultConcealedClipboard {
    private static let concealedType = NSPasteboard.PasteboardType("org.nspasteboard.ConcealedType")
    private static let transientType = NSPasteboard.PasteboardType("org.nspasteboard.TransientType")

    @MainActor
    static func copyConcealed(_ value: String, clearAfterSeconds: TimeInterval = 20.0) {
        let pb = NSPasteboard.general
        pb.clearContents()
        let item = NSPasteboardItem()
        item.setString(value, forType: .string)
        item.setData(Data(), forType: concealedType)
        item.setData(Data(), forType: transientType)
        pb.writeObjects([item])
        let stamp = pb.changeCount
        DispatchQueue.main.asyncAfter(deadline: .now() + clearAfterSeconds) {
            if NSPasteboard.general.changeCount == stamp {
                NSPasteboard.general.clearContents()
            }
        }
    }
}

@MainActor
final class VaultApprovalCoordinator: ObservableObject {
    @Published var pendingRequests: [VaultPendingRequest] = []
    @Published var vaultUnlocked: Bool = false
    @Published var blindDelegateArmed: Bool = false
    @Published var blindDelegateEnabledInKeychain: Bool = false
    @Published var isDeciding: Bool = false
    @Published var isUnlockingVault: Bool = false
    @Published var errorMessage: String = ""
    @Published var approvedGrantOrigin: String = ""
    @Published var approvedGrantFields: [VaultConcealedField] = []
    @Published var copiedFieldKey: String = ""
    @Published var copiedFieldKeys: Set<String> = []
    @Published var copyAutoDismissPending: Bool = false
    @Published var hasKeychainPassphrase: Bool = false
    var canUseTouchID: Bool {
        hasKeychainPassphrase && VaultKeychainHelper.ReadReceipts.current.matches(keychainAccount)
    }
    @Published private(set) var isWatching: Bool = false
    @Published private(set) var watcherStatus: String = "stopped"

    var approvedGrantHost: String {
        VaultPendingRequest.cleanOriginHost(from: approvedGrantOrigin)
    }

    private static let logger = Logger(subsystem: "app.rawmemory.desktop", category: "VaultApprovalWatcher")
    private static let initialReconnectBackoffNs: UInt64 = 2_000_000_000
    private static let maxReconnectBackoffNs: UInt64 = 5_000_000_000

    private static func makeLongPollSession() -> URLSession {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.connectionProxyDictionary = [:]
        cfg.timeoutIntervalForRequest = 36.0
        cfg.timeoutIntervalForResource = 40.0
        return URLSession(configuration: cfg)
    }

    private let engine: EngineManager
    private var longPollSession: URLSession?
    private var watchTask: Task<Void, Never>?
    private var watchTaskToken: UUID?
    private var refreshPendingTask: Task<Void, Never>?
    private var lastSeq: Int = 0
    private var consecutivePollFailures: Int = 0
    private var seenPopupIds: Set<String> = []
    private var isSleeping: Bool = false
    private var userFullLocked: Bool = false
    private var serverDisarmedByOwner: Bool = false
    private var hasSyncedServerState: Bool = false
    private var autoArmAuthRejected: Bool = false
    private var lastAutoArmAttemptAt: Date = .distantPast
    private var panel: NSPanel?
    private var hudPanel: NSPanel?
    private var hudDismissWorkItem: DispatchWorkItem?
    private var copyAutoDismissWorkItem: DispatchWorkItem?
    private var previousFrontmostApp: NSRunningApplication?
    private var panelCloseDelegate: VaultApprovalPanelDelegate?
    private var pendingFocusRestoreWorkItem: DispatchWorkItem?

    var keychainAccount: String {
        VaultKeychainHelper.accountKey(for: engine.dataDir)
    }

    private var loadedKeychainStatus = false

    init(engine: EngineManager) {
        self.engine = engine
        self.longPollSession = Self.makeLongPollSession()
        if !EngineManager.isStandalone { loadKeychainStatusIfNeeded() }
    }

    private func loadKeychainStatusIfNeeded() {
        guard !loadedKeychainStatus, !StandaloneInstallationCheck.requested else { return }
        loadedKeychainStatus = true
        let acct = VaultKeychainHelper.accountKey(for: engine.dataDir)
        self.hasKeychainPassphrase = VaultKeychainHelper.hasStoredPassphrase(account: acct)
        self.blindDelegateEnabledInKeychain = VaultKeychainHelper.isBlindDelegateEnabled(account: acct)
    }

    private func activeLongPollSession() -> URLSession {
        if let session = longPollSession {
            return session
        }
        let session = Self.makeLongPollSession()
        longPollSession = session
        return session
    }

    private func refreshKeychainStateOffMainActor() async {
        let acct = keychainAccount
        let snapshot = await Task.detached(priority: .utility) {
            (
                hasMaster: VaultKeychainHelper.hasStoredPassphrase(account: acct),
                hasBlindDelegate: VaultKeychainHelper.isBlindDelegateEnabled(account: acct)
            )
        }.value
        guard !Task.isCancelled else { return }
        self.hasKeychainPassphrase = snapshot.hasMaster
        self.blindDelegateEnabledInKeychain = snapshot.hasBlindDelegate
    }

    private func updateWatcherState(status: String, watching: Bool, reason: String) {
        let prevStatus = watcherStatus
        let prevWatching = isWatching
        watcherStatus = status
        isWatching = watching
        if prevStatus != status || prevWatching != watching {
            Self.logger.info(
                "Vault approval watcher transition: \(prevStatus, privacy: .public) -> \(status, privacy: .public) (watching=\(watching, privacy: .public), reason=\(reason, privacy: .public))"
            )
            engine.appendDiagnosticLog(
                "vault_watcher.log",
                tag: "VaultApprovalWatcher",
                message: "state \(prevStatus) -> \(status) (watching=\(watching), reason=\(reason))"
            )
        }
    }

    func start() {
        guard engine.canContactWorkbench else {
            updateWatcherState(status: "stopped", watching: false, reason: "start_skipped_unowned_standalone")
            return
        }
        loadKeychainStatusIfNeeded()
        guard !isSleeping else {
            updateWatcherState(status: "sleeping", watching: false, reason: "start_skipped_sleeping")
            return
        }
        if let existing = watchTask, !existing.isCancelled {
            return
        }
        watchTask?.cancel()
        if longPollSession == nil {
            longPollSession = Self.makeLongPollSession()
        }
        let token = UUID()
        watchTaskToken = token
        consecutivePollFailures = 0
        hasSyncedServerState = false
        updateWatcherState(status: "reconnecting", watching: true, reason: "start")
        watchTask = Task { @MainActor [weak self] in
            guard let self else { return }
            defer {
                if self.watchTaskToken == token {
                    self.watchTask = nil
                    self.watchTaskToken = nil
                    let nextStatus = self.isSleeping ? "sleeping" : "stopped"
                    self.updateWatcherState(status: nextStatus, watching: false, reason: "loop_exit")
                }
            }
            await self.refreshKeychainStateOffMainActor()
            guard !Task.isCancelled, !self.isSleeping, self.watchTaskToken == token else { return }
            await self.autoArmBlindDelegateIfConfigured(force: true)
            guard !Task.isCancelled, !self.isSleeping, self.watchTaskToken == token else { return }
            await self.runWatchLoop(taskToken: token)
        }
    }

    func stop() {
        watchTaskToken = nil
        watchTask?.cancel()
        watchTask = nil
        refreshPendingTask?.cancel()
        refreshPendingTask = nil
        longPollSession?.invalidateAndCancel()
        longPollSession = nil
        updateWatcherState(status: "stopped", watching: false, reason: "stop")
        dismissBriefHud()
        dismissPanel()
    }

    func setSleeping(_ sleeping: Bool) {
        isSleeping = sleeping
        if sleeping {
            watchTaskToken = nil
            watchTask?.cancel()
            watchTask = nil
            refreshPendingTask?.cancel()
            refreshPendingTask = nil
            longPollSession?.invalidateAndCancel()
            longPollSession = nil
            updateWatcherState(status: "sleeping", watching: false, reason: "system_sleep")
        } else {
            start()
        }
    }

    @discardableResult
    func saveMasterPassphraseToKeychain(_ passphrase: String, alsoEnableBlindDelegate: Bool? = nil) -> Bool {
        let ok = VaultKeychainHelper.savePassphrase(passphrase, account: keychainAccount)
        if ok {
            hasKeychainPassphrase = true
            if VaultKeychainHelper.usedAccessControlFallback {
                let statusText = VaultKeychainHelper.lastAccessControlFallbackStatus.map(String.init) ?? "unknown"
                engine.appendDiagnosticLog(
                    "vault_watcher.log",
                    tag: "VaultKeychain",
                    message: "master_keychain_acl_fallback=true acl_status=\(statusText)"
                )
            }
        } else {
            hasKeychainPassphrase = VaultKeychainHelper.hasStoredPassphrase(account: keychainAccount)
        }
        guard let alsoEnableBlindDelegate else { return ok }
        if !alsoEnableBlindDelegate {
            VaultKeychainHelper.setBlindDelegateOptedOut(true, account: keychainAccount)
            return ok
        }
        if ok {
            let acct = keychainAccount
            Task { @MainActor [weak self] in
                guard let self else { return }
                // Respect explicit owner opt-out (`disableBlindDelegate()`), and never auto-arm
                // blind delegate in strict `touch_id` mode (fail-closed if mode unreadable).
                guard !VaultKeychainHelper.isBlindDelegateOptedOut(account: acct) else {
                    return
                }
                guard let mode = await self.fetchBlindApprovalMode(), mode != "touch_id" else {
                    return
                }
                let savedDelegate = VaultKeychainHelper.saveBlindDelegatePassphrase(passphrase, account: acct)
                self.blindDelegateEnabledInKeychain = savedDelegate
                    ? true
                    : VaultKeychainHelper.isBlindDelegateEnabled(account: acct)
                self.userFullLocked = false
                self.serverDisarmedByOwner = false
                self.autoArmAuthRejected = false
                let res = await self.postBlindDelegateArm(passphrase: passphrase)
                if res.ok {
                    self.blindDelegateArmed = true
                }
            }
        }
        return ok
    }

    func clearStoredKeychainPassphrase() {
        VaultKeychainHelper.deletePassphrase(account: keychainAccount)
        VaultKeychainHelper.deleteBlindDelegatePassphrase(account: keychainAccount)
        VaultKeychainHelper.setBlindDelegateOptedOut(false, account: keychainAccount)
        hasKeychainPassphrase = false
        blindDelegateEnabledInKeychain = false
        autoArmAuthRejected = false
    }

    /// Silently arms RAM-only T3 non-plaintext blind delegation if the owner previously opted in.
    /// NEVER unlocks plaintext Vault UI (`unlock_ui: false`), NEVER auto-arms when `blind_approval_mode == "touch_id"`,
    /// and strictly respects explicit owner full-lock/disarm.
    func autoArmBlindDelegateIfConfigured(force: Bool = false) async {
        if force {
            await refreshKeychainStateOffMainActor()
        }
        guard blindDelegateEnabledInKeychain,
              !userFullLocked,
              !serverDisarmedByOwner,
              !autoArmAuthRejected
        else { return }
        let now = Date()
        if !force && now.timeIntervalSince(lastAutoArmAttemptAt) < 1.5 {
            return
        }
        lastAutoArmAttemptAt = now
        // Fail-closed: check current server blind_approval_mode before arming; never auto-arm in `touch_id` mode.
        guard let mode = await fetchBlindApprovalMode(), mode != "touch_id" else {
            return
        }
        guard !userFullLocked, !serverDisarmedByOwner, !autoArmAuthRejected else { return }
        let acct = keychainAccount
        let pw = await Task.detached(priority: .utility) {
            VaultKeychainHelper.readBlindDelegatePassphraseSilently(account: acct)
        }.value
        guard let pw, !pw.isEmpty else { return }
        let res = await postBlindDelegateArm(passphrase: pw)
        if res.ok {
            blindDelegateArmed = true
            autoArmAuthRejected = false
        } else if res.statusCode == 401 || res.statusCode == 403 {
            // Stop retrying if the stored Keychain passphrase no longer matches the Vault master key.
            autoArmAuthRejected = true
        }
    }

    func unlockWithTouchID(
        reason: String = "使用 Touch ID 解锁本地 Raw Memory 加密资料库",
        allowPrevious: Bool = false,
        rememberShortcut: Bool = false
    ) async -> (ok: Bool, ownerToken: String, error: String) {
        guard !isUnlockingVault else { return (false, "", "正在验证中…") }
        let account = keychainAccount
        let endpoint = engine.baseURL
        hasKeychainPassphrase = VaultKeychainHelper.hasStoredPassphrase(account: account)
        guard hasKeychainPassphrase else {
            return (false, "", "未找到已保存的口令。请使用资料库主口令。")
        }
        isUnlockingVault = true
        defer { isUnlockingVault = false }

        let bio = await VaultKeychainHelper.retrieveWithBiometrics(
            account: account, reason: reason, allowPrevious: allowPrevious
        )
        guard let pw = bio.passphrase, !pw.isEmpty else {
            return (false, "", bio.error ?? "Touch ID 验证失败")
        }

        guard account == keychainAccount, endpoint == engine.baseURL, engine.canContactWorkbench else {
            return (false, "", "资料库连接已变更，请重新解锁。")
        }
        let url = endpoint.appendingPathComponent("api/vault/unlock")
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["passphrase": pw])
        do {
            let (data, resp) = try await activeLongPollSession().data(for: req)
            let code = (resp as? HTTPURLResponse)?.statusCode ?? 500
            let obj = (try? JSONSerialization.jsonObject(with: data) as? [String: Any]) ?? [:]
            if code == 200 {
                guard account == keychainAccount, endpoint == engine.baseURL,
                      engine.canContactWorkbench, obj["unlocked"] as? Bool == true,
                      let token = obj["owner_token"] as? String, !token.isEmpty
                else { return (false, "", "未能确认本次解锁，请使用资料库主口令。") }
                vaultUnlocked = true
                userFullLocked = false
                serverDisarmedByOwner = false
                autoArmAuthRejected = false
                let armed = obj["blind_delegate_armed"] as? Bool ?? false
                blindDelegateArmed = armed
                // Never silently persist an unprotected (`accessFlags: []`) blind-delegate Keychain
                // entry on Touch ID UI unlock: `/api/vault/unlock` can return `blind_delegate_armed: true`
                // even in strict `touch_id` mode (e.g. per-record `auto_blind`) or after explicit owner
                // opt-out (`disableBlindDelegate()`). Persisting blind-delegate requires explicit opt-in
                // via `enableBlindDelegate()` or `saveMasterPassphraseToKeychain(..., alsoEnableBlindDelegate: true)`.
                blindDelegateEnabledInKeychain = VaultKeychainHelper.isBlindDelegateEnabled(account: keychainAccount)
                VaultKeychainHelper.ReadReceipts.current.confirmShortcut(
                    account, recovery: allowPrevious, remember: rememberShortcut, ownerToken: token
                )
                return (true, token, "")
            }
            return (false, "", obj["detail"] as? String ?? "解锁失败（HTTP \(code)）")
        } catch {
            return (false, "", error.localizedDescription)
        }
    }

    func enableBlindDelegate(passphrase: String?) async -> (ok: Bool, error: String) {
        var pwToUse: String? = (passphrase?.isEmpty == false) ? passphrase : nil
        if pwToUse == nil {
            hasKeychainPassphrase = VaultKeychainHelper.hasStoredPassphrase(account: keychainAccount)
            guard hasKeychainPassphrase else {
                return (false, "请先将主口令存入 macOS 钥匙串（或在解锁时勾选保存）以支持重启后自动安全托管")
            }
            let bio = await VaultKeychainHelper.retrieveWithBiometrics(
                account: keychainAccount,
                reason: "启用 Vault 锁定态受控托管（明文资料库仍保持锁定）"
            )
            guard let pw = bio.passphrase, !pw.isEmpty else {
                return (false, bio.error ?? "Touch ID 验证已取消")
            }
            pwToUse = pw
        }

        guard let pw = pwToUse, !pw.isEmpty else {
            return (false, "缺少 Vault 主口令")
        }

        let res = await postBlindDelegateArm(passphrase: pw)
        guard res.ok else {
            return (false, res.error.isEmpty ? "启用安全托管失败" : res.error)
        }
        VaultKeychainHelper.setBlindDelegateOptedOut(false, account: keychainAccount)
        _ = VaultKeychainHelper.saveBlindDelegatePassphrase(pw, account: keychainAccount)
        hasKeychainPassphrase = VaultKeychainHelper.hasStoredPassphrase(account: keychainAccount)
        blindDelegateEnabledInKeychain = VaultKeychainHelper.isBlindDelegateEnabled(account: keychainAccount)
        userFullLocked = false
        serverDisarmedByOwner = false
        autoArmAuthRejected = false
        blindDelegateArmed = true
        return (true, "")
    }

    func disableBlindDelegate() async -> Bool {
        let storedDelegatePw = VaultKeychainHelper.readBlindDelegatePassphraseSilently(account: keychainAccount)
        VaultKeychainHelper.deleteBlindDelegatePassphrase(account: keychainAccount)
        VaultKeychainHelper.setBlindDelegateOptedOut(true, account: keychainAccount)
        blindDelegateEnabledInKeychain = false
        userFullLocked = true
        serverDisarmedByOwner = true

        if let pw = storedDelegatePw, !pw.isEmpty {
            let url = engine.baseURL.appendingPathComponent("api/vault/blind-delegate/disarm")
            var req = URLRequest(url: url)
            req.httpMethod = "POST"
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            req.httpBody = try? JSONSerialization.data(withJSONObject: ["passphrase": pw])
            do {
                let (_, resp) = try await activeLongPollSession().data(for: req)
                let code = (resp as? HTTPURLResponse)?.statusCode ?? 500
                if code == 200 {
                    blindDelegateArmed = false
                    serverDisarmedByOwner = true
                    return true
                }
            } catch {
                // Fall through to full lock fallback below
            }
        }
        return await lockVault(fullLock: true)
    }

    func lockVault(fullLock: Bool = false) async -> Bool {
        let url = engine.baseURL.appendingPathComponent("api/vault/lock")
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["full_lock": fullLock])
        do {
            let (_, resp) = try await activeLongPollSession().data(for: req)
            let ok = (resp as? HTTPURLResponse)?.statusCode == 200
            if ok {
                vaultUnlocked = false
                if fullLock {
                    blindDelegateArmed = false
                    userFullLocked = true
                    serverDisarmedByOwner = true
                }
            }
            return ok
        } catch {
            return false
        }
    }

    private func runWatchLoop(taskToken: UUID) async {
        while !Task.isCancelled && !isSleeping && watchTaskToken == taskToken {
            if hasSyncedServerState && !blindDelegateArmed && !userFullLocked && !serverDisarmedByOwner && !autoArmAuthRejected && blindDelegateEnabledInKeychain {
                await self.autoArmBlindDelegateIfConfigured()
                guard !Task.isCancelled, !isSleeping, watchTaskToken == taskToken else { break }
            }
            // Use an immediate probe (timeout_seconds=0) while connecting/reconnecting so status flips to
            // "active" and any queued approvals appear without waiting 25s, then switch to 25s zero-CPU long-poll.
            let pollTimeout = (watcherStatus == "active") ? 25 : 0
            let result = await fetchPendingWait(sinceSeq: lastSeq, timeoutSeconds: pollTimeout)
            guard !Task.isCancelled, !isSleeping, watchTaskToken == taskToken else { break }
            if let res = result {
                self.consecutivePollFailures = 0
                self.hasSyncedServerState = true
                self.updateWatcherState(status: "active", watching: true, reason: "connected")
                self.lastSeq = res.seq
                self.vaultUnlocked = res.vaultUnlocked
                self.blindDelegateArmed = res.blindDelegateArmed
                if res.blindDelegateDisarmedByOwner {
                    self.serverDisarmedByOwner = true
                } else if res.blindDelegateArmed {
                    self.serverDisarmedByOwner = false
                }
                self.pendingRequests = res.pending
                if !res.blindDelegateArmed && !userFullLocked && !self.serverDisarmedByOwner && !res.blindDelegateDisarmedByOwner && !autoArmAuthRejected && blindDelegateEnabledInKeychain {
                    await self.autoArmBlindDelegateIfConfigured()
                    guard !Task.isCancelled, !isSleeping, watchTaskToken == taskToken else { break }
                }
                let activeIds = Set(res.pending.map(\.id))
                seenPopupIds.formIntersection(activeIds)
                let newIds = res.pending.map(\.id).filter { !seenPopupIds.contains($0) }
                if !newIds.isEmpty {
                    for nid in newIds { seenPopupIds.insert(nid) }
                    showApprovalPanel()
                } else if !isDeciding && res.pending.isEmpty && approvedGrantFields.isEmpty && panel != nil {
                    dismissPanel()
                }
            } else {
                // Engine offline or transient poll failure: reset sequence & require fresh sync,
                // but NEVER clear `serverDisarmedByOwner` (respect owner disarm across transient errors).
                self.consecutivePollFailures += 1
                self.lastSeq = 0
                self.hasSyncedServerState = false
                self.updateWatcherState(status: "reconnecting", watching: true, reason: "poll_failed")
                let backoffNs: UInt64 = self.consecutivePollFailures <= 3
                    ? Self.initialReconnectBackoffNs
                    : Self.maxReconnectBackoffNs
                try? await Task.sleep(nanoseconds: backoffNs)
            }
        }
    }

    private func refreshPendingNow() {
        refreshPendingTask?.cancel()
        refreshPendingTask = Task { @MainActor [weak self] in
            guard let self else { return }
            guard let res = await self.fetchPendingWait(sinceSeq: 0, timeoutSeconds: 0) else { return }
            guard !Task.isCancelled, !self.isSleeping, !self.isDeciding else { return }
            if self.watcherStatus == "active" && res.seq < self.lastSeq {
                return
            }
            self.lastSeq = res.seq
            self.vaultUnlocked = res.vaultUnlocked
            self.blindDelegateArmed = res.blindDelegateArmed
            self.serverDisarmedByOwner = res.blindDelegateDisarmedByOwner
            self.pendingRequests = res.pending
            let activeIds = Set(res.pending.map(\.id))
            self.seenPopupIds.formIntersection(activeIds)
            if self.panel != nil {
                self.seenPopupIds.formUnion(activeIds)
            }
        }
    }

    private func capturePreviousFrontmostAppIfNeeded(refresh: Bool = false) {
        guard refresh || previousFrontmostApp == nil else { return }
        guard let front = NSWorkspace.shared.frontmostApplication else { return }
        if front.processIdentifier != ProcessInfo.processInfo.processIdentifier {
            previousFrontmostApp = front
        }
    }

    private func yieldAndActivate(_ app: NSRunningApplication) {
        if NSApp.isActive {
            NSApp.yieldActivation(to: app)
        }
        app.activate()
    }

    private func yieldMainAppFocusWhileKeepingPanelFloating() {
        guard let app = previousFrontmostApp, !app.isTerminated else { return }
        let selfPid = ProcessInfo.processInfo.processIdentifier
        let frontPid = NSWorkspace.shared.frontmostApplication?.processIdentifier
        if NSApp.isActive || frontPid == selfPid {
            yieldAndActivate(app)
            panel?.orderFrontRegardless()
        }
        // Also guard against delayed LocalAuthentication sheet dismissal bouncing focus back to RawMemoryApp.
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.10) { [weak self] in
            guard let self, let activePanel = self.panel, !app.isTerminated else { return }
            let delayedFrontPid = NSWorkspace.shared.frontmostApplication?.processIdentifier
            if NSApp.isActive || delayedFrontPid == selfPid {
                self.yieldAndActivate(app)
                activePanel.orderFrontRegardless()
            }
        }
    }

    private func restorePreviousAppFocusIfNeeded(_ app: NSRunningApplication?) {
        guard let app, !app.isTerminated else { return }
        pendingFocusRestoreWorkItem?.cancel()
        pendingFocusRestoreWorkItem = nil
        let selfPid = ProcessInfo.processInfo.processIdentifier
        let frontPid = NSWorkspace.shared.frontmostApplication?.processIdentifier
        if NSApp.isActive || frontPid == nil || frontPid == selfPid {
            yieldAndActivate(app)
        }
        // Handle asynchronous LocalAuthentication (Touch ID) sheet dismissal which can briefly bounce focus back.
        let workItem = DispatchWorkItem { [weak self] in
            guard let self else { return }
            self.pendingFocusRestoreWorkItem = nil
            guard self.panel == nil, !app.isTerminated else { return }
            let delayedFrontPid = NSWorkspace.shared.frontmostApplication?.processIdentifier
            if NSApp.isActive || delayedFrontPid == selfPid {
                self.yieldAndActivate(app)
            }
        }
        pendingFocusRestoreWorkItem = workItem
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.10, execute: workItem)
    }

    private func positionPanelOnActiveScreen(_ p: NSPanel) {
        p.layoutIfNeeded()
        let mouseLoc = NSEvent.mouseLocation
        let screen = NSScreen.screens.first(where: { NSMouseInRect(mouseLoc, $0.frame, false) }) ?? NSScreen.main
        if let vf = screen?.visibleFrame {
            let size = p.frame.size
            let x = vf.midX - size.width / 2.0
            let y = vf.midY - size.height / 2.0 + min(48.0, vf.height * 0.06)
            p.setFrameOrigin(NSPoint(x: round(x), y: round(y)))
        } else {
            p.center()
        }
    }

    func showApprovalPanel() {
        pendingFocusRestoreWorkItem?.cancel()
        pendingFocusRestoreWorkItem = nil
        Task { @MainActor [weak self] in
            await self?.refreshKeychainStateOffMainActor()
        }
        errorMessage = ""
        if pendingRequests.isEmpty && approvedGrantFields.isEmpty {
            refreshPendingNow()
        }
        if let existing = panel {
            existing.orderFrontRegardless()
            existing.makeKey()
            return
        }
        capturePreviousFrontmostAppIfNeeded()
        let view = VaultApprovalPanelView(coordinator: self)
        let host = NSHostingController(rootView: view)
        host.sizingOptions = [.intrinsicContentSize, .preferredContentSize]
        host.safeAreaRegions = []
        let p = VaultApprovalPanel(
            contentRect: NSRect(x: 0, y: 0, width: 388, height: 220),
            styleMask: [.titled, .closable, .fullSizeContentView, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        p.title = "Raw Memory Vault · 安全审批"
        p.titleVisibility = .hidden
        p.titlebarAppearsTransparent = true
        p.isMovableByWindowBackground = true
        p.isFloatingPanel = true
        p.hidesOnDeactivate = false
        p.becomesKeyOnlyIfNeeded = false
        p.isOpaque = false
        p.backgroundColor = .clear
        p.hasShadow = true
        p.level = .floating
        p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .transient, .ignoresCycle]
        p.standardWindowButton(.closeButton)?.isHidden = true
        p.standardWindowButton(.miniaturizeButton)?.isHidden = true
        p.standardWindowButton(.zoomButton)?.isHidden = true
        p.contentViewController = host
        let fit = host.sizeThatFits(in: NSSize(width: 388, height: CGFloat.greatestFiniteMagnitude))
        if fit.width > 0 && fit.height > 0 {
            p.setContentSize(fit)
        }
        let closeDelegate = VaultApprovalPanelDelegate { [weak self] in
            self?.handlePanelDidCloseExternally()
        }
        p.delegate = closeDelegate
        self.panelCloseDelegate = closeDelegate
        self.panel = p
        positionPanelOnActiveScreen(p)
        // Non-activating floating panel: brings ONLY the approval sheet forward without activating RawMemoryApp's main window.
        p.orderFrontRegardless()
        p.makeKey()
    }

    private func handlePanelDidCloseExternally() {
        copyAutoDismissWorkItem?.cancel()
        copyAutoDismissWorkItem = nil
        let appToRestore = previousFrontmostApp
        previousFrontmostApp = nil
        panelCloseDelegate = nil
        panel = nil
        approvedGrantOrigin = ""
        approvedGrantFields = []
        copiedFieldKey = ""
        copiedFieldKeys = []
        copyAutoDismissPending = false
        errorMessage = ""
        if let appToRestore {
            restorePreviousAppFocusIfNeeded(appToRestore)
        }
    }

    func dismissPanel() {
        copyAutoDismissWorkItem?.cancel()
        copyAutoDismissWorkItem = nil
        guard panel != nil
            || previousFrontmostApp != nil
            || !approvedGrantFields.isEmpty
            || !approvedGrantOrigin.isEmpty
            || !copiedFieldKey.isEmpty
            || !copiedFieldKeys.isEmpty
            || copyAutoDismissPending
            || !errorMessage.isEmpty
        else { return }
        let appToRestore = previousFrontmostApp
        previousFrontmostApp = nil
        let closingPanel = panel
        panel = nil
        panelCloseDelegate = nil
        approvedGrantOrigin = ""
        approvedGrantFields = []
        copiedFieldKey = ""
        copiedFieldKeys = []
        copyAutoDismissPending = false
        errorMessage = ""
        closingPanel?.delegate = nil
        closingPanel?.orderOut(nil)
        closingPanel?.close()
        if let appToRestore {
            restorePreviousAppFocusIfNeeded(appToRestore)
        }
    }

    private func dismissBriefHud() {
        hudDismissWorkItem?.cancel()
        hudDismissWorkItem = nil
        let closingHud = hudPanel
        hudPanel = nil
        closingHud?.orderOut(nil)
        closingHud?.close()
    }

    /// Shows a lightweight, non-blocking, click-through Quiet macOS Glass pill HUD for ~1.2s
    /// without ever activating the app or stealing focus from the restored foreground window.
    private func showBriefApprovalHud(message: String, detail: String = "", duration: TimeInterval = 1.2) {
        dismissBriefHud()
        let hudView = VaultApprovalHudView(message: message, detail: detail)
        let host = NSHostingController(rootView: hudView)
        host.sizingOptions = [.intrinsicContentSize, .preferredContentSize]
        host.safeAreaRegions = []
        let p = NSPanel(
            contentRect: NSRect(x: 0, y: 0, width: 240, height: 42),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        p.isFloatingPanel = true
        p.hidesOnDeactivate = false
        p.ignoresMouseEvents = true
        p.isOpaque = false
        p.backgroundColor = .clear
        p.hasShadow = true
        p.level = .floating
        p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .transient, .ignoresCycle]
        p.contentViewController = host
        let fit = host.sizeThatFits(in: NSSize(width: 340, height: CGFloat.greatestFiniteMagnitude))
        if fit.width > 0 && fit.height > 0 {
            p.setContentSize(NSSize(width: min(fit.width, 340), height: fit.height))
        }
        let mouseLoc = NSEvent.mouseLocation
        let screen = NSScreen.screens.first(where: { NSMouseInRect(mouseLoc, $0.frame, false) }) ?? NSScreen.main
        if let vf = screen?.visibleFrame {
            let size = p.frame.size
            let x = vf.midX - size.width / 2.0
            let y = vf.maxY - size.height - 28.0
            p.setFrameOrigin(NSPoint(x: round(x), y: round(y)))
        } else {
            p.center()
        }
        hudPanel = p
        p.orderFrontRegardless()
        let item = DispatchWorkItem { [weak self] in
            self?.dismissBriefHud()
        }
        hudDismissWorkItem = item
        DispatchQueue.main.asyncAfter(deadline: .now() + duration, execute: item)
    }

    func approveRequest(
        _ req: VaultPendingRequest,
        selectedFields: [String],
        selectedAttachmentIds: [String]? = nil,
        manualPassphrase: String,
        saveToKeychain: Bool,
        useTouchID: Bool,
        trustOrigin: Bool = false
    ) async {
        guard !isDeciding else { return }
        isDeciding = true
        errorMessage = ""
        defer { isDeciding = false }

        var passphraseToSend: String? = manualPassphrase.isEmpty ? nil : manualPassphrase
        if useTouchID {
            capturePreviousFrontmostAppIfNeeded(refresh: true)
            let trimmedPurpose = req.purpose.trimmingCharacters(in: .whitespacesAndNewlines)
            let reason = trimmedPurpose.isEmpty
                ? "批准 \(req.formattedAgentName) 使用本地加密资料"
                : "批准 \(req.formattedAgentName) 使用本地加密资料（\(trimmedPurpose)）"
            let res = await VaultKeychainHelper.retrieveWithBiometrics(account: keychainAccount, reason: reason)
            guard let pw = res.passphrase else {
                errorMessage = res.error ?? "Touch ID 验证失败"
                yieldMainAppFocusWhileKeepingPanelFloating()
                return
            }
            passphraseToSend = pw
        }

        guard let pw = passphraseToSend, !pw.isEmpty else {
            errorMessage = "请输入 Vault 主口令或使用 Touch ID 批准"
            return
        }

        let res = await submitDecision(
            requestId: req.id,
            approve: true,
            passphrase: pw,
            approvedFields: selectedFields,
            approvedAttachmentIds: selectedAttachmentIds,
            trustOrigin: trustOrigin
        )
        if !res.ok {
            errorMessage = res.error.isEmpty ? "审批失败（请确认主口令是否正确）" : res.error
            if useTouchID {
                yieldMainAppFocusWhileKeepingPanelFloating()
            }
            return
        }

        if saveToKeychain && !useTouchID && !hasKeychainPassphrase && !manualPassphrase.isEmpty {
            if VaultKeychainHelper.savePassphrase(pw, account: keychainAccount) {
                hasKeychainPassphrase = true
            }
        }

        pendingRequests.removeAll { $0.id == req.id }

        // Smart post-approval routing (REC-283):
        // Show the concise manual copy fallback ONLY when browser auto-fill is unavailable
        // and the owner actually needs to copy & paste the credential manually.
        if req.mode == "blind_grant",
           res.needsManualCopy,
           panel != nil,
           let gid = res.grantId,
           !gid.isEmpty,
           let peek = await fetchOwnerGrantPeek(grantId: gid, passphrase: pw),
           !peek.fields.isEmpty
        {
            // Re-check panel after async peek so decrypted fields are never orphaned if user dismissed mid-flight.
            guard panel != nil else { return }
            copyAutoDismissWorkItem?.cancel()
            copyAutoDismissWorkItem = nil
            approvedGrantOrigin = peek.boundOrigin
            approvedGrantFields = peek.fields
            copiedFieldKey = ""
            copiedFieldKeys = []
            copyAutoDismissPending = false
            if useTouchID {
                yieldMainAppFocusWhileKeepingPanelFloating()
            }
            return
        }

        let hudMessage: String
        let hudDetail: String
        switch req.mode {
        case "blind_grant":
            hudMessage = res.autofillAvailable ? "已授权，正在自动填入" : "已授权"
            hudDetail = req.displayOriginHost
        case "blind_copy":
            hudMessage = "已授权，已复制到剪贴板"
            hudDetail = "20 秒后自动清除"
        default:
            hudMessage = "已授权"
            hudDetail = req.displayOriginHost
        }

        if pendingRequests.isEmpty {
            dismissPanel()
            showBriefApprovalHud(message: hudMessage, detail: hudDetail, duration: 1.2)
        } else if useTouchID {
            yieldMainAppFocusWhileKeepingPanelFloating()
        }
    }

    func denyRequest(_ req: VaultPendingRequest, manualPassphrase: String = "") async {
        guard !isDeciding else { return }
        isDeciding = true
        errorMessage = ""
        defer { isDeciding = false }

        var passphraseToSend: String? = manualPassphrase.isEmpty ? nil : manualPassphrase
        var usedBiometrics = false

        if passphraseToSend == nil,
           let delegatePw = VaultKeychainHelper.readBlindDelegatePassphraseSilently(account: keychainAccount),
           !delegatePw.isEmpty
        {
            passphraseToSend = delegatePw
        }

        if passphraseToSend == nil {
            hasKeychainPassphrase = VaultKeychainHelper.hasStoredPassphrase(account: keychainAccount)
            if hasKeychainPassphrase {
                capturePreviousFrontmostAppIfNeeded(refresh: true)
                let bio = await VaultKeychainHelper.retrieveWithBiometrics(
                    account: keychainAccount,
                    reason: "验证身份以拒绝 \(req.formattedAgentName) 的资料访问请求"
                )
                guard let pw = bio.passphrase, !pw.isEmpty else {
                    errorMessage = bio.error ?? "Touch ID 验证失败，请输入主口令后重试"
                    yieldMainAppFocusWhileKeepingPanelFloating()
                    return
                }
                passphraseToSend = pw
                usedBiometrics = true
            }
        }

        guard let pw = passphraseToSend, !pw.isEmpty else {
            errorMessage = "请输入 Vault 主口令以确认拒绝该请求"
            return
        }

        let res = await submitDecision(
            requestId: req.id,
            approve: false,
            passphrase: pw,
            approvedFields: nil,
            trustOrigin: false
        )
        if !res.ok {
            if !usedBiometrics && manualPassphrase.isEmpty {
                hasKeychainPassphrase = VaultKeychainHelper.hasStoredPassphrase(account: keychainAccount)
                if hasKeychainPassphrase {
                    capturePreviousFrontmostAppIfNeeded(refresh: true)
                    let bio = await VaultKeychainHelper.retrieveWithBiometrics(
                        account: keychainAccount,
                        reason: "验证身份以拒绝 \(req.formattedAgentName) 的资料访问请求"
                    )
                    if let bioPw = bio.passphrase, !bioPw.isEmpty {
                        let retry = await submitDecision(
                            requestId: req.id,
                            approve: false,
                            passphrase: bioPw,
                            approvedFields: nil,
                            trustOrigin: false
                        )
                        if retry.ok {
                            pendingRequests.removeAll { $0.id == req.id }
                            if pendingRequests.isEmpty && approvedGrantFields.isEmpty {
                                dismissPanel()
                            } else {
                                yieldMainAppFocusWhileKeepingPanelFloating()
                            }
                            return
                        }
                        errorMessage = retry.error.isEmpty ? "拒绝失败（请确认主口令是否正确）" : retry.error
                        yieldMainAppFocusWhileKeepingPanelFloating()
                        return
                    }
                }
            }
            errorMessage = res.error.isEmpty ? "拒绝失败（请确认主口令是否正确）" : res.error
            if usedBiometrics {
                yieldMainAppFocusWhileKeepingPanelFloating()
            }
            return
        }

        pendingRequests.removeAll { $0.id == req.id }
        if pendingRequests.isEmpty && approvedGrantFields.isEmpty {
            dismissPanel()
        } else if usedBiometrics {
            yieldMainAppFocusWhileKeepingPanelFloating()
        }
    }

    func finishApprovedGrantFallback() {
        copyAutoDismissWorkItem?.cancel()
        copyAutoDismissWorkItem = nil
        copyAutoDismissPending = false
        if pendingRequests.isEmpty {
            dismissPanel()
        } else {
            approvedGrantOrigin = ""
            approvedGrantFields = []
            copiedFieldKey = ""
            copiedFieldKeys = []
        }
    }

    func copyConcealedField(_ f: VaultConcealedField) {
        VaultConcealedClipboard.copyConcealed(f.value, clearAfterSeconds: 20.0)
        copiedFieldKey = f.key
        copiedFieldKeys.insert(f.key)

        copyAutoDismissWorkItem?.cancel()
        copyAutoDismissWorkItem = nil
        let allCopied = approvedGrantFields.count <= 1
            || approvedGrantFields.allSatisfy { copiedFieldKeys.contains($0.key) }

        if !allCopied {
            // Multi-field grant with remaining uncopied fields: yield focus back to the previous app
            // so the user can paste immediately while keeping the floating panel open for remaining fields.
            copyAutoDismissPending = false
            yieldMainAppFocusWhileKeepingPanelFloating()
            return
        }

        copyAutoDismissPending = true
        let workItem = DispatchWorkItem { [weak self] in
            guard let self else { return }
            self.copyAutoDismissWorkItem = nil
            self.copyAutoDismissPending = false
            self.finishApprovedGrantFallback()
            self.showBriefApprovalHud(
                message: "已复制，请直接粘贴",
                detail: "20 秒后自动从剪贴板清除",
                duration: 1.2
            )
        }
        copyAutoDismissWorkItem = workItem
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.85, execute: workItem)
    }

    func cancelCopyAutoDismiss() {
        copyAutoDismissWorkItem?.cancel()
        copyAutoDismissWorkItem = nil
        copyAutoDismissPending = false
    }

    // MARK: - Loopback HTTP Calls

    private func fetchBlindApprovalMode() async -> String? {
        let url = engine.baseURL.appendingPathComponent("api/vault/status")
        do {
            let (data, resp) = try await activeLongPollSession().data(from: url)
            guard (resp as? HTTPURLResponse)?.statusCode == 200,
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  (obj["initialized"] as? Bool) == true
            else { return nil }
            if (obj["blind_delegate_disarmed_by_owner"] as? Bool) == true {
                self.serverDisarmedByOwner = true
                return nil
            }
            guard let settings = obj["blind_settings"] as? [String: Any],
                  let mode = settings["blind_approval_mode"] as? String,
                  !mode.isEmpty
            else { return nil }
            return mode
        } catch {
            return nil
        }
    }

    private func postBlindDelegateArm(passphrase: String) async -> (ok: Bool, statusCode: Int, error: String) {
        let url = engine.baseURL.appendingPathComponent("api/vault/blind-delegate/arm")
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: [
            "passphrase": passphrase,
            "unlock_ui": false,
        ])
        do {
            let (data, resp) = try await activeLongPollSession().data(for: req)
            let code = (resp as? HTTPURLResponse)?.statusCode ?? 500
            if code == 200 {
                return (true, code, "")
            }
            let obj = (try? JSONSerialization.jsonObject(with: data) as? [String: Any]) ?? [:]
            return (false, code, obj["detail"] as? String ?? "HTTP \(code)")
        } catch {
            return (false, 0, error.localizedDescription)
        }
    }

    private func fetchPendingWait(
        sinceSeq: Int,
        timeoutSeconds: Int
    ) async -> (
        seq: Int,
        vaultUnlocked: Bool,
        blindDelegateArmed: Bool,
        blindDelegateDisarmedByOwner: Bool,
        pending: [VaultPendingRequest]
    )? {
        guard var comps = URLComponents(
            url: engine.baseURL.appendingPathComponent("api/vault/requests/wait"),
            resolvingAgainstBaseURL: false
        ) else { return nil }
        comps.queryItems = [
            URLQueryItem(name: "since_seq", value: "\(sinceSeq)"),
            URLQueryItem(name: "timeout_seconds", value: "\(timeoutSeconds)"),
        ]
        guard let url = comps.url, let session = longPollSession else { return nil }
        do {
            let (data, resp) = try await session.data(from: url)
            guard (resp as? HTTPURLResponse)?.statusCode == 200,
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
            else { return nil }
            let seq = obj["seq"] as? Int ?? sinceSeq
            let unlocked = obj["vault_unlocked"] as? Bool ?? false
            let armed = obj["blind_delegate_armed"] as? Bool ?? false
            let disarmedByOwner = obj["blind_delegate_disarmed_by_owner"] as? Bool ?? false
            let arr = obj["pending"] as? [[String: Any]] ?? []
            let parsed: [VaultPendingRequest] = arr.compactMap { row in
                guard let rid = row["id"] as? String else { return nil }
                let rawAtts = row["attachment_summaries"] as? [[String: Any]] ?? []
                let parsedAtts: [VaultAttachmentSummary] = rawAtts.compactMap { item in
                    guard let aid = (item["attachment_id"] as? String) ?? (item["id"] as? String),
                          !aid.isEmpty
                    else { return nil }
                    return VaultAttachmentSummary(
                        attachmentId: aid,
                        recordId: item["record_id"] as? String ?? "",
                        recordTitle: item["record_title"] as? String ?? "",
                        slot: item["slot"] as? String ?? "custom",
                        slotLabel: item["slot_label"] as? String ?? "",
                        label: item["label"] as? String ?? "",
                        filename: item["filename"] as? String ?? "",
                        mimeType: item["mime_type"] as? String ?? "",
                        byteSize: (item["byte_size"] as? NSNumber)?.intValue ?? 0
                    )
                }
                let ttlVal = (row["file_ttl_seconds"] as? NSNumber)?.intValue
                    ?? (row["ttl_seconds"] as? NSNumber)?.intValue
                    ?? 90
                return VaultPendingRequest(
                    id: rid,
                    mode: row["mode"] as? String ?? "scoped_fields",
                    agentName: row["agent_name"] as? String ?? "agent",
                    subjectId: row["subject_id"] as? String ?? "self",
                    recordId: row["record_id"] as? String ?? "",
                    requestedFields: row["requested_fields"] as? [String] ?? [],
                    requestedFieldLabels: row["requested_field_labels"] as? [String: String] ?? [:],
                    purpose: row["purpose"] as? String ?? "",
                    targetOrigin: row["target_origin"] as? String ?? "",
                    command: row["command"] as? [String] ?? [],
                    copyTtlSeconds: (row["copy_ttl_seconds"] as? NSNumber)?.intValue ?? 30,
                    httpMethod: row["http_method"] as? String ?? "",
                    httpUrl: row["http_url"] as? String ?? "",
                    attachmentSummaries: parsedAtts,
                    deliveryMode: row["delivery_mode"] as? String ?? "",
                    watermark: row["watermark"] as? Bool ?? false,
                    watermarkText: row["watermark_text"] as? String ?? "",
                    ttlSeconds: ttlVal,
                    createdAt: (row["created_at"] as? NSNumber)?.int64Value ?? 0,
                    expiresAt: (row["expires_at"] as? NSNumber)?.int64Value ?? 0
                )
            }
            return (seq, unlocked, armed, disarmedByOwner, parsed)
        } catch {
            return nil
        }
    }

    private func submitDecision(
        requestId: String,
        approve: Bool,
        passphrase: String?,
        approvedFields: [String]?,
        approvedAttachmentIds: [String]? = nil,
        trustOrigin: Bool
    ) async -> (ok: Bool, error: String, grantId: String?, autofillAvailable: Bool, needsManualCopy: Bool) {
        let url = engine.baseURL.appendingPathComponent("api/vault/requests/\(requestId)/decide")
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        var body: [String: Any] = [
            "approve": approve,
            "keep_unlocked": false,
            "trust_origin": trustOrigin,
            "decider": "native_macos_owner",
        ]
        if let pw = passphrase { body["passphrase"] = pw }
        if let fields = approvedFields { body["approved_fields"] = fields }
        if let attIds = approvedAttachmentIds { body["approved_attachment_ids"] = attIds }
        req.httpBody = try? JSONSerialization.data(withJSONObject: body)
        do {
            let (data, resp) = try await activeLongPollSession().data(for: req)
            let code = (resp as? HTTPURLResponse)?.statusCode ?? 500
            let obj = (try? JSONSerialization.jsonObject(with: data) as? [String: Any]) ?? [:]
            if code == 200 {
                let grantId = obj["grant_id"] as? String
                let autofillAvailable = obj["autofill_available"] as? Bool ?? false
                let needsManualCopy: Bool
                if let explicit = obj["needs_manual_copy"] as? Bool {
                    needsManualCopy = explicit
                } else {
                    needsManualCopy = (grantId != nil && !(grantId ?? "").isEmpty) && !autofillAvailable
                }
                return (true, "", grantId, autofillAvailable, needsManualCopy)
            }
            return (false, obj["detail"] as? String ?? "HTTP \(code)", nil, false, false)
        } catch {
            return (false, error.localizedDescription, nil, false, false)
        }
    }

    private func fetchOwnerGrantPeek(
        grantId: String,
        passphrase: String
    ) async -> (boundOrigin: String, fields: [VaultConcealedField])? {
        let url = engine.baseURL.appendingPathComponent("api/vault/grants/\(grantId)/owner-peek")
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["passphrase": passphrase])
        do {
            let (data, resp) = try await activeLongPollSession().data(for: req)
            guard (resp as? HTTPURLResponse)?.statusCode == 200,
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let fieldsDict = obj["fields"] as? [String: Any]
            else { return nil }
            let labels = obj["field_labels"] as? [String: String] ?? [:]
            let fieldKinds = obj["field_kinds"] as? [String: String] ?? [:]
            let origin = obj["bound_origin"] as? String ?? ""
            let items: [VaultConcealedField] = fieldsDict.keys.sorted().map { k in
                let rawVal = fieldsDict[k]
                let strVal: String
                if let s = rawVal as? String {
                    strVal = s
                } else if let d = try? JSONSerialization.data(withJSONObject: rawVal ?? ""),
                          let s = String(data: d, encoding: .utf8)
                {
                    strVal = s
                } else {
                    strVal = "\(rawVal ?? "")"
                }
                return VaultConcealedField(
                    key: k,
                    label: VaultPendingRequest.humanizedFieldLabel(for: k, labels: labels),
                    value: strVal,
                    recordKind: fieldKinds[k] ?? ""
                )
            }
            return (origin, items)
        } catch {
            return nil
        }
    }
}

private final class VaultApprovalPanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }
}

@MainActor
private final class VaultApprovalPanelDelegate: NSObject, NSWindowDelegate {
    private let onClose: () -> Void

    init(onClose: @escaping () -> Void) {
        self.onClose = onClose
    }

    func windowWillClose(_ notification: Notification) {
        onClose()
    }
}

// MARK: - Quiet macOS Glass Palette (REC-281 · Plan A)

private struct VaultPanelPalette {
    let isDark: Bool

    var glassTint: Color {
        isDark
            ? Color(red: 0.125, green: 0.129, blue: 0.145).opacity(0.62)
            : Color(red: 0.992, green: 0.992, blue: 0.996).opacity(0.68)
    }

    var outerStroke: Color {
        isDark ? Color.white.opacity(0.12) : Color.black.opacity(0.09)
    }

    var topHighlight: Color {
        isDark ? Color.white.opacity(0.11) : Color.white.opacity(0.92)
    }

    var groupFill: Color {
        isDark ? Color.white.opacity(0.05) : Color.white.opacity(0.76)
    }

    var groupStroke: Color {
        isDark ? Color.white.opacity(0.08) : Color.black.opacity(0.065)
    }

    var divider: Color {
        isDark ? Color.white.opacity(0.08) : Color.black.opacity(0.065)
    }

    var iconTileFill: Color {
        isDark ? Color.white.opacity(0.09) : Color.white.opacity(0.92)
    }

    var iconTileStroke: Color {
        isDark ? Color.white.opacity(0.12) : Color.black.opacity(0.08)
    }

    var ink: Color {
        isDark
            ? Color(red: 0.949, green: 0.949, blue: 0.961) // #F2F2F5
            : Color(red: 0.094, green: 0.094, blue: 0.106) // #18181B
    }

    var inkSecondary: Color {
        isDark
            ? Color(red: 0.627, green: 0.631, blue: 0.663) // #A0A1A9
            : Color(red: 0.392, green: 0.392, blue: 0.424) // #64646C
    }

    var inkMuted: Color {
        isDark
            ? Color(red: 0.486, green: 0.494, blue: 0.525) // #7C7E86
            : Color(red: 0.545, green: 0.545, blue: 0.580) // #8B8B94
    }

    var ctaFill: Color {
        isDark
            ? Color(red: 0.949, green: 0.949, blue: 0.961)
            : Color(red: 0.094, green: 0.094, blue: 0.106)
    }

    var ctaInk: Color {
        isDark
            ? Color(red: 0.078, green: 0.078, blue: 0.090)
            : Color.white
    }

    var secondaryBtnFill: Color {
        isDark ? Color.white.opacity(0.085) : Color.black.opacity(0.055)
    }

    var secondaryBtnStroke: Color {
        isDark ? Color.white.opacity(0.09) : Color.black.opacity(0.06)
    }

    var closeFill: Color {
        isDark ? Color.white.opacity(0.085) : Color.black.opacity(0.055)
    }

    var inputFill: Color {
        isDark ? Color.black.opacity(0.28) : Color.white.opacity(0.92)
    }

    var inputStroke: Color {
        isDark ? Color.white.opacity(0.14) : Color.black.opacity(0.13)
    }

    var originPillFill: Color {
        isDark ? Color(red: 0.541, green: 0.706, blue: 0.973).opacity(0.14) : Color(red: 0.114, green: 0.306, blue: 0.847).opacity(0.085)
    }

    var originPillInk: Color {
        isDark ? Color(red: 0.541, green: 0.706, blue: 0.973) : Color(red: 0.114, green: 0.306, blue: 0.847)
    }

    var blindPillFill: Color {
        isDark ? Color.white.opacity(0.09) : Color.black.opacity(0.055)
    }

    var blindPillInk: Color {
        isDark ? Color(red: 0.82, green: 0.84, blue: 0.90) : Color(red: 0.25, green: 0.26, blue: 0.30)
    }

    var okFill: Color {
        isDark ? Color(red: 0.204, green: 0.827, blue: 0.541).opacity(0.15) : Color(red: 0.094, green: 0.475, blue: 0.306).opacity(0.10)
    }

    var okInk: Color {
        isDark ? Color(red: 0.431, green: 0.906, blue: 0.659) : Color(red: 0.094, green: 0.475, blue: 0.306)
    }

    var warnFill: Color {
        isDark ? Color(red: 0.961, green: 0.690, blue: 0.255).opacity(0.15) : Color(red: 0.631, green: 0.384, blue: 0.027).opacity(0.10)
    }

    var warnInk: Color {
        isDark ? Color(red: 0.988, green: 0.827, blue: 0.302) : Color(red: 0.573, green: 0.251, blue: 0.055)
    }

    var dangerFill: Color {
        isDark ? Color(red: 0.949, green: 0.545, blue: 0.510).opacity(0.14) : Color(red: 0.706, green: 0.137, blue: 0.094).opacity(0.08)
    }

    var dangerInk: Color {
        isDark ? Color(red: 0.949, green: 0.545, blue: 0.510) : Color(red: 0.706, green: 0.137, blue: 0.094)
    }
}

private struct VaultQuietActionStyle: ButtonStyle {
    let fill: Color
    let foreground: Color
    let stroke: Color?
    let height: CGFloat

    init(fill: Color, foreground: Color, stroke: Color? = nil, height: CGFloat = 36) {
        self.fill = fill
        self.foreground = foreground
        self.stroke = stroke
        self.height = height
    }

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.system(size: 12.5, weight: .semibold))
            .foregroundStyle(foreground)
            .frame(maxWidth: .infinity)
            .frame(height: height)
            .background(
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .fill(fill.opacity(configuration.isPressed ? 0.82 : 1.0))
            )
            .overlay(
                Group {
                    if let stroke {
                        RoundedRectangle(cornerRadius: 10, style: .continuous)
                            .strokeBorder(stroke, lineWidth: 1)
                    }
                }
            )
            .scaleEffect(configuration.isPressed ? 0.985 : 1.0)
            .animation(.easeOut(duration: 0.10), value: configuration.isPressed)
    }
}

private struct VaultApprovalPanelView: View {
    @ObservedObject var coordinator: VaultApprovalCoordinator
    @Environment(\.colorScheme) private var colorScheme
    @State private var checkedFields: Set<String> = []
    @State private var checkedAttachments: Set<String> = []
    @State private var currentReqId: String = ""
    @State private var passphrase: String = ""
    @State private var saveToKeychain: Bool = false
    @State private var trustOrigin: Bool = false
    @State private var showManualPassphrase: Bool = false
    @FocusState private var passphraseFocused: Bool

    private var palette: VaultPanelPalette {
        VaultPanelPalette(isDark: colorScheme == .dark)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            if !coordinator.approvedGrantFields.isEmpty {
                approvedGrantSuccessView
            } else if let req = coordinator.pendingRequests.first {
                pendingRequestView(req)
                    .onAppear { syncSelection(for: req) }
                    .onChange(of: req.id) { _, _ in syncSelection(for: req) }
                    .onChange(of: coordinator.hasKeychainPassphrase) { _, hasKeychain in
                        if !hasKeychain { showManualPassphrase = true }
                    }
            } else {
                emptyStateView
            }
        }
        .padding(16)
        .frame(width: 388)
        .background(palette.glassTint, in: RoundedRectangle(cornerRadius: 18, style: .continuous))
        .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 18, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 18, style: .continuous)
                .strokeBorder(
                    LinearGradient(
                        colors: [palette.topHighlight, palette.outerStroke, palette.outerStroke],
                        startPoint: .top,
                        endPoint: .bottom
                    ),
                    lineWidth: 1
                )
        )
        .fixedSize(horizontal: true, vertical: true)
    }

    private func syncSelection(for req: VaultPendingRequest) {
        if currentReqId != req.id {
            currentReqId = req.id
            checkedFields = Set(req.requestedFields)
            checkedAttachments = Set(req.attachmentSummaries.map(\.attachmentId))
            passphrase = ""
            trustOrigin = false
            saveToKeychain = false
            showManualPassphrase = !coordinator.canUseTouchID
            passphraseFocused = !coordinator.canUseTouchID
        }
    }

    private func canApprove(_ req: VaultPendingRequest, requirePassphrase: Bool) -> Bool {
        if coordinator.isDeciding { return false }
        if !req.requestedFields.isEmpty && checkedFields.isEmpty { return false }
        if req.isScopedFileMode && !req.attachmentSummaries.isEmpty && checkedAttachments.isEmpty { return false }
        if requirePassphrase && passphrase.isEmpty { return false }
        return true
    }

    private var emptyStateView: some View {
        VStack(spacing: 12) {
            ZStack {
                RoundedRectangle(cornerRadius: 12, style: .continuous)
                    .fill(palette.okFill)
                    .frame(width: 44, height: 44)
                Image(systemName: "checkmark.shield.fill")
                    .font(.system(size: 20, weight: .medium))
                    .foregroundStyle(palette.okInk)
            }
            Text("当前没有待审批的 Vault 请求")
                .font(.system(size: 13.5, weight: .semibold))
                .foregroundStyle(palette.ink)
            Button("关闭") { coordinator.dismissPanel() }
                .buttonStyle(VaultQuietActionStyle(fill: palette.ctaFill, foreground: palette.ctaInk, height: 34))
                .frame(width: 128)
                .keyboardShortcut(.escape, modifiers: [])
        }
        .frame(maxWidth: .infinity)
        .padding(.vertical, 10)
    }

    private func headerIconName(for req: VaultPendingRequest) -> String {
        if req.isBlindMode { return "eye.slash.fill" }
        if req.isScopedFileMode { return "doc.text.fill" }
        return "key.fill"
    }

    private func shouldScrollDetails(for req: VaultPendingRequest) -> Bool {
        let itemCount = req.requestedFields.count + req.attachmentSummaries.count
        if itemCount > 4 { return true }
        if req.purpose.count > 96 || req.purpose.components(separatedBy: .newlines).count > 4 { return true }
        if !req.command.isEmpty && req.command.joined(separator: " ").count > 72 { return true }
        if req.mode == "blind_http" && !req.httpUrl.isEmpty && itemCount > 2 { return true }
        return false
    }

    private func estimatedScrollMinHeight(for req: VaultPendingRequest) -> CGFloat {
        let itemCount = req.requestedFields.count + req.attachmentSummaries.count
        let purposeLines = max(
            req.purpose.components(separatedBy: .newlines).count,
            Int(ceil(Double(max(1, req.purpose.count)) / 24.0))
        )
        let codeExtra: CGFloat = (!req.command.isEmpty || (req.mode == "blind_http" && !req.httpUrl.isEmpty)) ? 44 : 0
        let est = CGFloat(60 + min(purposeLines, 8) * 18 + itemCount * 30) + codeExtra
        return min(272, max(112, est))
    }

    @ViewBuilder
    private func pendingRequestView(_ req: VaultPendingRequest) -> some View {
        let usingManualMode = !coordinator.canUseTouchID || showManualPassphrase
        let queueCount = coordinator.pendingRequests.count

        // 1. Quiet macOS Header: Who + Action + Eye icon (blind) + Circular Close
        HStack(alignment: .center, spacing: 11) {
            ZStack {
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .fill(palette.iconTileFill)
                    .frame(width: 36, height: 36)
                    .overlay(
                        RoundedRectangle(cornerRadius: 10, style: .continuous)
                            .strokeBorder(palette.iconTileStroke, lineWidth: 1)
                    )
                Image(systemName: headerIconName(for: req))
                    .font(.system(size: 15, weight: .semibold))
                    .foregroundStyle(palette.ink)
            }
            .help(req.isBlindMode ? "隐私保护：明文不会提供给 AI" : req.modeBadgeTitle)

            VStack(alignment: .leading, spacing: 2) {
                Text(req.compactHeaderTitle)
                    .font(.system(size: 13.5, weight: .semibold))
                    .foregroundStyle(palette.ink)
                    .lineLimit(1)
                    .truncationMode(.tail)

                HStack(spacing: 5) {
                    Text(req.compactHeaderSubtitle)
                        .font(.system(size: 11.5))
                        .foregroundStyle(palette.inkSecondary)
                        .lineLimit(1)
                    if queueCount > 1 {
                        Text("· 队列 1/\(queueCount)")
                            .font(.system(size: 11, weight: .medium))
                            .monospacedDigit()
                            .foregroundStyle(palette.inkMuted)
                    }
                }
            }

            Spacer(minLength: 4)

            Button {
                coordinator.dismissPanel()
            } label: {
                Image(systemName: "xmark")
                    .font(.system(size: 10.5, weight: .semibold))
                    .foregroundStyle(palette.inkSecondary)
                    .frame(width: 24, height: 24)
                    .background(palette.closeFill, in: Circle())
            }
            .buttonStyle(.plain)
            .help("稍后处理")
            .accessibilityLabel("关闭")
        }

        // 2. Single Unified Inset Grouped Card (Target website + Purpose + Requested items, multi-content safe)
        Group {
            if shouldScrollDetails(for: req) {
                ScrollView(.vertical, showsIndicators: true) {
                    unifiedDetailGroup(req)
                }
                .frame(minHeight: estimatedScrollMinHeight(for: req), maxHeight: 272)
            } else {
                unifiedDetailGroup(req)
            }
        }
        .background(palette.groupFill, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 12, style: .continuous)
                .strokeBorder(palette.groupStroke, lineWidth: 1)
        )
        .clipShape(RoundedRectangle(cornerRadius: 12, style: .continuous))

        // 3. Permanent website trust option ("以后永远信任该网站") strictly for non-attachment blind website modes
        if req.supportsPermanentTrust {
            quietCheckToggleRow(
                isOn: $trustOrigin,
                title: "以后永远信任该网站",
                trailingText: req.displayOriginHost,
                subtitle: "加入信任网站列表，可在资料库随时撤销"
            )
        }

        // 4. Error banner (if biometric or passphrase failed)
        if !coordinator.errorMessage.isEmpty {
            HStack(alignment: .top, spacing: 7) {
                Image(systemName: "exclamationmark.triangle.fill")
                    .font(.system(size: 11.5))
                    .foregroundStyle(palette.dangerInk)
                    .padding(.top, 1.5)
                Text(coordinator.errorMessage)
                    .font(.system(size: 11.5))
                    .foregroundStyle(palette.dangerInk)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 8)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(palette.dangerFill, in: RoundedRectangle(cornerRadius: 9, style: .continuous))
        }

        // 5. Primary actions: Touch ID-first when Keychain passphrase is stored; manual passphrase collapsed on demand
        VStack(alignment: .leading, spacing: 8) {
            if usingManualMode {
                HStack(spacing: 8) {
                    SecureField("输入 Vault 主口令", text: $passphrase)
                        .textFieldStyle(.plain)
                        .font(.system(size: 12.5))
                        .foregroundStyle(palette.ink)
                        .padding(.horizontal, 10)
                        .frame(height: 34)
                        .background(palette.inputFill, in: RoundedRectangle(cornerRadius: 9, style: .continuous))
                        .overlay(
                            RoundedRectangle(cornerRadius: 9, style: .continuous)
                                .strokeBorder(passphraseFocused ? palette.originPillInk.opacity(0.65) : palette.inputStroke, lineWidth: 1)
                        )
                        .focused($passphraseFocused)
                        .onSubmit {
                            guard canApprove(req, requirePassphrase: true) else { return }
                            Task {
                                await coordinator.approveRequest(
                                    req,
                                    selectedFields: Array(checkedFields),
                                    selectedAttachmentIds: req.isScopedFileMode ? Array(checkedAttachments) : nil,
                                    manualPassphrase: passphrase,
                                    saveToKeychain: saveToKeychain,
                                    useTouchID: false,
                                    trustOrigin: trustOrigin
                                )
                            }
                        }

                    Button {
                        Task {
                            await coordinator.approveRequest(
                                req,
                                selectedFields: Array(checkedFields),
                                selectedAttachmentIds: req.isScopedFileMode ? Array(checkedAttachments) : nil,
                                manualPassphrase: passphrase,
                                saveToKeychain: saveToKeychain,
                                useTouchID: false,
                                trustOrigin: trustOrigin
                            )
                        }
                    } label: {
                        Text(coordinator.isDeciding ? "处理中…" : "口令批准")
                    }
                    .buttonStyle(VaultQuietActionStyle(fill: palette.ctaFill, foreground: palette.ctaInk, height: 34))
                    .frame(width: 96)
                    .keyboardShortcut(.return, modifiers: .command)
                    .disabled(!canApprove(req, requirePassphrase: true))
                    .opacity(canApprove(req, requirePassphrase: true) ? 1.0 : 0.42)
                }

                if !coordinator.hasKeychainPassphrase {
                    quietCheckToggleRow(
                        isOn: $saveToKeychain,
                        title: "存入本机钥匙串以使用 Touch ID，可能需系统授权",
                        trailingText: nil,
                        subtitle: nil,
                        compact: true
                    )
                }

                HStack(spacing: 12) {
                    Button {
                        Task { await coordinator.denyRequest(req, manualPassphrase: passphrase) }
                    } label: {
                        Text("拒绝")
                            .font(.system(size: 12, weight: .semibold))
                            .foregroundStyle(palette.dangerInk)
                    }
                    .buttonStyle(.plain)
                    .keyboardShortcut(.escape, modifiers: [])
                    .disabled(coordinator.isDeciding)

                    Spacer()

                    if coordinator.canUseTouchID {
                        Button("改用 Touch ID") {
                            showManualPassphrase = false
                            passphrase = ""
                        }
                        .buttonStyle(.plain)
                        .font(.system(size: 11.5))
                        .foregroundStyle(palette.inkSecondary)
                    }

                    Button("稍后处理") { coordinator.dismissPanel() }
                        .buttonStyle(.plain)
                        .font(.system(size: 11.5))
                        .foregroundStyle(palette.inkSecondary)
                }
                .padding(.top, 4)
                .overlay(alignment: .top) {
                    Rectangle().fill(palette.divider).frame(height: 1)
                }
            } else {
                HStack(spacing: 8) {
                    Button {
                        Task { await coordinator.denyRequest(req, manualPassphrase: passphrase) }
                    } label: {
                        Text("拒绝")
                    }
                    .buttonStyle(
                        VaultQuietActionStyle(
                            fill: palette.secondaryBtnFill,
                            foreground: palette.ink,
                            stroke: palette.secondaryBtnStroke,
                            height: 36
                        )
                    )
                    .frame(width: 102)
                    .keyboardShortcut(.escape, modifiers: [])
                    .disabled(coordinator.isDeciding)
                    .opacity(coordinator.isDeciding ? 0.5 : 1.0)

                    Button {
                        Task {
                            await coordinator.approveRequest(
                                req,
                                selectedFields: Array(checkedFields),
                                selectedAttachmentIds: req.isScopedFileMode ? Array(checkedAttachments) : nil,
                                manualPassphrase: "",
                                saveToKeychain: false,
                                useTouchID: true,
                                trustOrigin: trustOrigin
                            )
                        }
                    } label: {
                        HStack(spacing: 6) {
                            Image(systemName: "touchid")
                                .font(.system(size: 14, weight: .medium))
                            Text(coordinator.isDeciding ? "验证中…" : "Touch ID 批准")
                        }
                    }
                    .buttonStyle(VaultQuietActionStyle(fill: palette.ctaFill, foreground: palette.ctaInk, height: 36))
                    .keyboardShortcut(.return, modifiers: .command)
                    .disabled(!canApprove(req, requirePassphrase: false))
                    .opacity(canApprove(req, requirePassphrase: false) ? 1.0 : 0.42)
                }

                HStack {
                    Button("改用主口令输入") {
                        showManualPassphrase = true
                        DispatchQueue.main.async {
                            passphraseFocused = true
                        }
                    }
                    .buttonStyle(.plain)
                    .font(.system(size: 11.5))
                    .foregroundStyle(palette.inkSecondary)

                    Spacer()

                    Button("稍后处理") { coordinator.dismissPanel() }
                        .buttonStyle(.plain)
                        .font(.system(size: 11.5))
                        .foregroundStyle(palette.inkSecondary)
                }
                .padding(.top, 6)
                .overlay(alignment: .top) {
                    Rectangle().fill(palette.divider).frame(height: 1)
                }
            }
        }
    }

    @ViewBuilder
    private func unifiedDetailGroup(_ req: VaultPendingRequest) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            // Section A: What website / target + Blind eye icon + Purpose
            VStack(alignment: .leading, spacing: 7) {
                let hasSite = !req.displayOriginHost.isEmpty
                HStack(alignment: .center, spacing: 6) {
                    HStack(spacing: 5) {
                        Image(systemName: hasSite ? "globe" : (req.mode == "blind_exec" ? "terminal" : (req.mode == "blind_copy" ? "doc.on.clipboard" : "folder")))
                            .font(.system(size: 10.5, weight: .medium))
                        Text(req.targetSummaryText)
                            .font(.system(size: 11.5, weight: .medium, design: hasSite ? .monospaced : .default))
                            .lineLimit(1)
                            .truncationMode(.middle)
                    }
                    .foregroundStyle(hasSite ? palette.originPillInk : palette.inkSecondary)
                    .padding(.horizontal, 8)
                    .padding(.vertical, 3)
                    .background(hasSite ? palette.originPillFill : palette.blindPillFill, in: Capsule())
                    .help(req.hasWebsiteOrigin ? req.targetOrigin : (req.mode == "blind_http" && !req.httpUrl.isEmpty ? req.httpUrl : req.targetSummaryText))

                    Spacer(minLength: 4)

                    if req.isBlindMode {
                        Image(systemName: "eye.slash")
                            .font(.system(size: 11, weight: .semibold))
                            .foregroundStyle(palette.blindPillInk)
                            .padding(.horizontal, 7)
                            .padding(.vertical, 3.5)
                            .background(palette.blindPillFill, in: Capsule())
                            .help("隐私保护：明文不会提供给 AI")
                            .accessibilityLabel("隐私保护模式")
                    } else if req.isScopedFileMode {
                        Text("\(req.ttlSeconds)s 擦除")
                            .font(.system(size: 10.5, weight: .semibold))
                            .monospacedDigit()
                            .foregroundStyle(palette.warnInk)
                            .padding(.horizontal, 7)
                            .padding(.vertical, 2.5)
                            .background(palette.warnFill, in: Capsule())
                    }
                }

                Text(req.purpose.isEmpty ? "申请单次使用本地加密资料" : req.purpose)
                    .font(.system(size: 12))
                    .foregroundStyle(palette.ink)
                    .fixedSize(horizontal: false, vertical: true)
                    .lineSpacing(2)

                if req.mode == "blind_exec" && !req.command.isEmpty {
                    Text(req.command.joined(separator: " "))
                        .font(.system(size: 11, design: .monospaced))
                        .foregroundStyle(palette.inkSecondary)
                        .lineLimit(4)
                        .fixedSize(horizontal: false, vertical: true)
                        .padding(.horizontal, 8)
                        .padding(.vertical, 6)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(palette.blindPillFill, in: RoundedRectangle(cornerRadius: 7, style: .continuous))
                } else if req.mode == "blind_http" && !req.httpUrl.isEmpty {
                    Text("\(req.httpMethod.isEmpty ? "GET" : req.httpMethod) \(req.httpUrl)")
                        .font(.system(size: 11, design: .monospaced))
                        .foregroundStyle(palette.inkSecondary)
                        .lineLimit(3)
                        .truncationMode(.middle)
                        .fixedSize(horizontal: false, vertical: true)
                        .padding(.horizontal, 8)
                        .padding(.vertical, 6)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(palette.blindPillFill, in: RoundedRectangle(cornerRadius: 7, style: .continuous))
                }
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 10)

            // Section B: Requested fields (hairline divider inside same Inset Group)
            if !req.requestedFields.isEmpty {
                Rectangle().fill(palette.divider).frame(height: 1)
                VStack(alignment: .leading, spacing: 4) {
                    Text("请求使用的信息")
                        .font(.system(size: 10.5, weight: .semibold))
                        .foregroundStyle(palette.inkMuted)
                        .padding(.bottom, 2)

                    ForEach(req.requestedFields, id: \.self) { fk in
                        let isChecked = checkedFields.contains(fk)
                        Button {
                            if isChecked { checkedFields.remove(fk) } else { checkedFields.insert(fk) }
                        } label: {
                            HStack(spacing: 8) {
                                quietCheckmarkBox(checked: isChecked)
                                Text(req.displayFieldLabel(for: fk))
                                    .font(.system(size: 12.5, weight: .medium))
                                    .foregroundStyle(palette.ink)
                                    .lineLimit(1)
                                Spacer(minLength: 4)
                                if req.isBlindMode {
                                    Image(systemName: "eye.slash")
                                        .font(.system(size: 10.5))
                                        .foregroundStyle(palette.inkMuted)
                                        .help("明文不会提供给 AI")
                                }
                            }
                            .padding(.vertical, 3)
                            .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                    }
                }
                .padding(.horizontal, 12)
                .padding(.vertical, 10)
            }

            // Section C: Requested document/image attachments (text-only: NO image thumbnails or zoom)
            if req.isScopedFileMode || !req.attachmentSummaries.isEmpty {
                Rectangle().fill(palette.divider).frame(height: 1)
                VStack(alignment: .leading, spacing: 5) {
                    HStack(spacing: 6) {
                        Text(req.isScopedFileMode ? "请求使用的证件 / 文件" : "涉及的证件 / 文件")
                            .font(.system(size: 10.5, weight: .semibold))
                            .foregroundStyle(palette.inkMuted)
                        Spacer(minLength: 4)
                        if req.watermark {
                            Text("含水印")
                                .font(.system(size: 10, weight: .semibold))
                                .foregroundStyle(palette.originPillInk)
                                .padding(.horizontal, 6)
                                .padding(.vertical, 1.5)
                                .background(palette.originPillFill, in: Capsule())
                        }
                    }
                    .padding(.bottom, 1)

                    ForEach(req.attachmentSummaries) { att in
                        if req.isScopedFileMode {
                            let isChecked = checkedAttachments.contains(att.attachmentId)
                            Button {
                                if isChecked {
                                    checkedAttachments.remove(att.attachmentId)
                                } else {
                                    checkedAttachments.insert(att.attachmentId)
                                }
                            } label: {
                                HStack(spacing: 8) {
                                    quietCheckmarkBox(checked: isChecked)
                                    attachmentSummaryRow(att)
                                }
                                .padding(.vertical, 2.5)
                                .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                        } else {
                            attachmentSummaryRow(att)
                                .padding(.vertical, 2.5)
                        }
                    }

                    if req.isScopedFileMode {
                        Text("仅生成只读临时副本，\(req.ttlSeconds)s 后或锁定资料库即刻擦除")
                            .font(.system(size: 10.5))
                            .foregroundStyle(palette.inkMuted)
                            .padding(.top, 2)
                    }
                }
                .padding(.horizontal, 12)
                .padding(.vertical, 10)
            }
        }
    }

    @ViewBuilder
    private func quietCheckmarkBox(checked: Bool) -> some View {
        ZStack {
            RoundedRectangle(cornerRadius: 5, style: .continuous)
                .fill(checked ? palette.ctaFill : Color.clear)
                .frame(width: 16, height: 16)
                .overlay(
                    RoundedRectangle(cornerRadius: 5, style: .continuous)
                        .strokeBorder(checked ? palette.ctaFill : palette.inputStroke, lineWidth: 1.2)
                )
            if checked {
                Image(systemName: "checkmark")
                    .font(.system(size: 9.5, weight: .bold))
                    .foregroundStyle(palette.ctaInk)
            }
        }
    }

    @ViewBuilder
    private func quietCheckToggleRow(
        isOn: Binding<Bool>,
        title: String,
        trailingText: String?,
        subtitle: String?,
        compact: Bool = false
    ) -> some View {
        Button {
            isOn.wrappedValue.toggle()
        } label: {
            HStack(alignment: subtitle == nil ? .center : .top, spacing: 8) {
                quietCheckmarkBox(checked: isOn.wrappedValue)
                    .padding(.top, subtitle == nil ? 0 : 1)
                VStack(alignment: .leading, spacing: 1.5) {
                    HStack(spacing: 5) {
                        Text(title)
                            .font(.system(size: compact ? 11.5 : 12, weight: .medium))
                            .foregroundStyle(palette.ink)
                            .lineLimit(trailingText == nil ? 2 : 1)
                            .layoutPriority(1)
                        if let trailingText, !trailingText.isEmpty {
                            Text(trailingText)
                                .font(.system(size: 11, weight: .medium, design: .monospaced))
                                .foregroundStyle(palette.inkSecondary)
                                .lineLimit(1)
                                .truncationMode(.middle)
                        }
                    }
                    if let subtitle, !subtitle.isEmpty {
                        Text(subtitle)
                            .font(.system(size: 10.5))
                            .foregroundStyle(palette.inkMuted)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                Spacer(minLength: 0)
            }
            .padding(.horizontal, compact ? 2 : 10)
            .padding(.vertical, compact ? 2 : 8)
            .background(
                Group {
                    if !compact {
                        RoundedRectangle(cornerRadius: 10, style: .continuous)
                            .fill(palette.groupFill)
                            .overlay(
                                RoundedRectangle(cornerRadius: 10, style: .continuous)
                                    .strokeBorder(isOn.wrappedValue ? palette.ink.opacity(0.22) : palette.groupStroke, lineWidth: 1)
                            )
                    }
                }
            )
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }

    @ViewBuilder
    private func attachmentSummaryRow(_ att: VaultAttachmentSummary) -> some View {
        HStack(spacing: 7) {
            Text(att.displaySlotTitle)
                .font(.system(size: 12.5, weight: .medium))
                .foregroundStyle(palette.ink)
                .lineLimit(1)
            Spacer(minLength: 6)
            Text(att.formattedByteSize.isEmpty ? att.filename : "\(att.filename) · \(att.formattedByteSize)")
                .font(.system(size: 11, design: .monospaced))
                .foregroundStyle(palette.inkMuted)
                .lineLimit(1)
                .truncationMode(.middle)
        }
    }

    private var approvedGrantSuccessView: some View {
        let host = coordinator.approvedGrantHost
        let headerTitle = host.isEmpty ? "已授权，请直接粘贴" : "已授权，请粘贴到 \(host)"
        return VStack(alignment: .leading, spacing: 12) {
            HStack(alignment: .center, spacing: 11) {
                ZStack {
                    RoundedRectangle(cornerRadius: 10, style: .continuous)
                        .fill(palette.okFill)
                        .frame(width: 36, height: 36)
                        .overlay(
                            RoundedRectangle(cornerRadius: 10, style: .continuous)
                                .strokeBorder(palette.okInk.opacity(0.18), lineWidth: 1)
                        )
                    Image(systemName: "checkmark.shield.fill")
                        .font(.system(size: 16, weight: .semibold))
                        .foregroundStyle(palette.okInk)
                }
                VStack(alignment: .leading, spacing: 2) {
                    Text(headerTitle)
                        .font(.system(size: 13.5, weight: .semibold))
                        .foregroundStyle(palette.ink)
                        .lineLimit(1)
                        .truncationMode(.middle)
                    HStack(spacing: 4) {
                        Image(systemName: "eye.slash")
                            .font(.system(size: 10))
                        Text("明文不会提供给 AI · 复制后自动切回")
                            .font(.system(size: 11))
                            .lineLimit(1)
                    }
                    .foregroundStyle(palette.inkSecondary)
                }
                Spacer(minLength: 4)
                Button {
                    coordinator.finishApprovedGrantFallback()
                } label: {
                    Image(systemName: "xmark")
                        .font(.system(size: 10.5, weight: .semibold))
                        .foregroundStyle(palette.inkSecondary)
                        .frame(width: 24, height: 24)
                        .background(palette.closeFill, in: Circle())
                }
                .buttonStyle(.plain)
                .keyboardShortcut(.escape, modifiers: [])
                .help("关闭")
                .accessibilityLabel("关闭")
            }

            VStack(alignment: .leading, spacing: 0) {
                Text("点击复制后直接粘贴即可，20 秒后自动从剪贴板清除（明文不会提供给 AI）")
                    .font(.system(size: 11.5))
                    .foregroundStyle(palette.inkSecondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .lineSpacing(2)
                    .padding(.horizontal, 12)
                    .padding(.vertical, 10)

                Rectangle().fill(palette.divider).frame(height: 1)

                Group {
                    if coordinator.approvedGrantFields.count > 5 {
                        ScrollView(.vertical, showsIndicators: true) {
                            concealedFieldsList
                        }
                        .frame(minHeight: 156, maxHeight: 200)
                    } else {
                        concealedFieldsList
                    }
                }
                .padding(.horizontal, 12)
                .padding(.vertical, 9)
            }
            .background(palette.groupFill, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: 12, style: .continuous)
                    .strokeBorder(palette.groupStroke, lineWidth: 1)
            )

            if coordinator.copyAutoDismissPending {
                HStack(spacing: 8) {
                    Image(systemName: "checkmark.circle.fill")
                        .font(.system(size: 12))
                        .foregroundStyle(palette.okInk)
                    Text(coordinator.pendingRequests.isEmpty ? "已复制，正在切回原应用…" : "已复制，正在切换至下一条请求…")
                        .font(.system(size: 11.5, weight: .medium))
                        .foregroundStyle(palette.okInk)
                    Spacer(minLength: 4)
                    if coordinator.approvedGrantFields.count > 1 {
                        Button("保留窗口") {
                            coordinator.cancelCopyAutoDismiss()
                        }
                        .buttonStyle(.plain)
                        .font(.system(size: 11.5, weight: .medium))
                        .foregroundStyle(palette.inkSecondary)
                    }
                }
                .padding(.horizontal, 10)
                .padding(.vertical, 7)
                .background(palette.okFill, in: RoundedRectangle(cornerRadius: 9, style: .continuous))
            } else if !coordinator.copiedFieldKeys.isEmpty {
                HStack(spacing: 8) {
                    Image(systemName: "checkmark.circle.fill")
                        .font(.system(size: 12))
                        .foregroundStyle(palette.okInk)
                    Text("已复制，粘贴后可继续复制其余字段")
                        .font(.system(size: 11.5, weight: .medium))
                        .foregroundStyle(palette.okInk)
                        .lineLimit(1)
                    Spacer(minLength: 4)
                    Button("关闭") {
                        coordinator.finishApprovedGrantFallback()
                    }
                    .buttonStyle(.plain)
                    .font(.system(size: 11.5, weight: .medium))
                    .foregroundStyle(palette.inkSecondary)
                }
                .padding(.horizontal, 10)
                .padding(.vertical, 7)
                .background(palette.okFill, in: RoundedRectangle(cornerRadius: 9, style: .continuous))
            } else {
                HStack {
                    Text("未检测到浏览器扩展，已切换为快捷粘贴")
                        .font(.system(size: 11))
                        .foregroundStyle(palette.inkMuted)
                        .lineLimit(1)
                    Spacer(minLength: 8)
                    Button("关闭") {
                        coordinator.finishApprovedGrantFallback()
                    }
                    .buttonStyle(.plain)
                    .font(.system(size: 11.5, weight: .medium))
                    .foregroundStyle(palette.inkSecondary)
                }
                .padding(.top, 2)
            }
        }
    }

    private var concealedFieldsList: some View {
        let isSingleField = coordinator.approvedGrantFields.count == 1
        return VStack(spacing: 7) {
            ForEach(coordinator.approvedGrantFields) { f in
                let copied = coordinator.copiedFieldKey == f.key || coordinator.copiedFieldKeys.contains(f.key)
                if isSingleField {
                    Button {
                        coordinator.copyConcealedField(f)
                    } label: {
                        HStack(spacing: 6) {
                            Image(systemName: copied ? "checkmark" : "doc.on.doc")
                                .font(.system(size: 12, weight: .semibold))
                            Text(copied ? "已复制（20 秒后清除）" : f.copyButtonTitle)
                        }
                    }
                    .buttonStyle(
                        VaultQuietActionStyle(
                            fill: copied ? palette.okFill : palette.ctaFill,
                            foreground: copied ? palette.okInk : palette.ctaInk,
                            height: 36
                        )
                    )
                } else {
                    HStack(spacing: 8) {
                        Text(f.semanticLabel)
                            .font(.system(size: 12.5, weight: .medium))
                            .foregroundStyle(palette.ink)
                            .lineLimit(1)
                        Spacer(minLength: 8)
                        Button {
                            coordinator.copyConcealedField(f)
                        } label: {
                            HStack(spacing: 4) {
                                Image(systemName: copied ? "checkmark" : "doc.on.doc")
                                    .font(.system(size: 10.5, weight: .semibold))
                                Text(copied ? "已复制" : f.copyButtonTitle)
                            }
                            .font(.system(size: 11.5, weight: .semibold))
                            .foregroundStyle(copied ? palette.okInk : palette.ink)
                            .padding(.horizontal, 10)
                            .padding(.vertical, 5)
                            .background(
                                RoundedRectangle(cornerRadius: 8, style: .continuous)
                                    .fill(copied ? palette.okFill : palette.secondaryBtnFill)
                            )
                            .overlay(
                                RoundedRectangle(cornerRadius: 8, style: .continuous)
                                    .strokeBorder(copied ? palette.okInk.opacity(0.22) : palette.secondaryBtnStroke, lineWidth: 1)
                            )
                        }
                        .buttonStyle(.plain)
                    }
                    .padding(.vertical, 2)
                }
            }
        }
    }
}

private struct VaultApprovalHudView: View {
    let message: String
    let detail: String
    @Environment(\.colorScheme) private var colorScheme

    private var palette: VaultPanelPalette {
        VaultPanelPalette(isDark: colorScheme == .dark)
    }

    var body: some View {
        HStack(spacing: 9) {
            ZStack {
                Circle()
                    .fill(palette.okFill)
                    .frame(width: 24, height: 24)
                Image(systemName: "checkmark")
                    .font(.system(size: 11, weight: .bold))
                    .foregroundStyle(palette.okInk)
            }
            VStack(alignment: .leading, spacing: 1) {
                Text(message)
                    .font(.system(size: 12.5, weight: .semibold))
                    .foregroundStyle(palette.ink)
                    .lineLimit(1)
                if !detail.isEmpty {
                    Text(detail)
                        .font(.system(size: 10.5))
                        .foregroundStyle(palette.inkSecondary)
                        .lineLimit(1)
                        .truncationMode(.middle)
                }
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 9)
        .background(palette.glassTint, in: Capsule())
        .background(.regularMaterial, in: Capsule())
        .overlay(
            Capsule()
                .strokeBorder(
                    LinearGradient(
                        colors: [palette.topHighlight, palette.outerStroke],
                        startPoint: .top,
                        endPoint: .bottom
                    ),
                    lineWidth: 1
                )
        )
        .frame(maxWidth: 340, alignment: .leading)
        .fixedSize(horizontal: false, vertical: true)
    }
}
