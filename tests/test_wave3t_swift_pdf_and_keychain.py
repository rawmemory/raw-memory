"""Wave 3T-7 Shift-Left Regression Guards: macOS Native Swift App Hardening.

Verifies all 4 Wave 3T-7 fixes (`#582` P1-4, P1-5, P2-5, P2-6):
  1. P1-4 (`WorkbenchWebView.swift`):
     - `isTrustedWorkbenchBlobURL(_ url: URL)` strictly validates same-origin
       `blob:http://127.0.0.1:<port>/<uuid>` or `blob:http://localhost:<port>/<uuid>`
       matching the live trusted main-frame host & port with a canonical 36-char UUID path
       and zero userinfo/query/fragment/extra path segments.
     - `decidePolicyFor navigationAction` allows `blob:` ONLY in a non-main subframe
       (`!targetFrame.isMainFrame`) initiated by the trusted Workbench main frame, never top-level.
     - `decidePolicyFor navigationResponse` allows `blob:` subframe responses ONLY when
       `mimeType == "application/pdf"` and `canShowMIMEType == true` (cancelling HTML/SVG/JS).
  2. P1-5 (`VaultApprovalManager.swift` & `RawMemoryApp.entitlements`):
     - `savePassphrase` is create-only. `saveBlindDelegatePassphrase` tries `SecItemUpdate` first,
       call `SecItemAdd` ONLY on `errSecItemNotFound`, NEVER call `SecItemDelete` beforehand,
       and preserve existing secrets on unexpected `SecItemUpdate` errors.
     - `.userPresence` ACL fallback on file-based login Keychain emits a sanitized diagnostic
       status flag (`acl_fallback=true`, numeric `OSStatus`, zero passphrase logging) and keeps
       `RawMemoryApp.entitlements` strictly limited to `calendars` + `apple-events`.
  3. P2-5 (`CrashAndFeedbackManager.swift`):
     - `tailScrubbed` replaces unbounded `String(contentsOf:)` with `FileHandle` bounded tail-seek
       (`<= 64 KB`), atomic `O_NOFOLLOW | O_NONBLOCK` + `fstat` regular-file checks refusing symlinks.
     - `scrubText` + `redactPrivateKeyBlocks` redact multi-line, single-line, and truncated
       PEM/PGP private/secret key blocks and `(Proxy-)Authorization: Basic <b64>` headers in
       guaranteed linear O(N) time without ReDoS.
  4. P2-6 (`VaultApprovalManager.swift`):
     - `runWatchLoop` performs ZERO synchronous `SecItemCopyMatching` / Keychain queries on `@MainActor`.
     - `stop()` calls `longPollSession?.invalidateAndCancel()` and nils the session; `start()`
       creates a fresh `URLSession` when restarted; `fetchPendingWait` never resurrects a stopped session.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_NATIVE_DIR = _REPO_ROOT / "native" / "RawMemoryApp"
_SWIFT_DIR = _NATIVE_DIR / "Sources" / "RawMemoryApp"
_WEBVIEW_SWIFT = _SWIFT_DIR / "WorkbenchWebView.swift"
_VAULT_SWIFT = _SWIFT_DIR / "VaultApprovalManager.swift"
_CRASH_SWIFT = _SWIFT_DIR / "CrashAndFeedbackManager.swift"
_ENTITLEMENTS = _NATIVE_DIR / "RawMemoryApp.entitlements"


def _extract_brace_block(src: str, open_brace_idx: int) -> str:
    """Return balanced `{ ... }` block starting at `open_brace_idx` (string/comment aware)."""
    assert src[open_brace_idx] == "{"
    depth = 0
    i = open_brace_idx
    n = len(src)
    in_string = False
    in_line_comment = False
    in_block_comment = False
    while i < n:
        ch = src[i]
        nxt = src[i + 1] if i + 1 < n else ""
        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if in_string:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == "/" and nxt == "/":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch == '"':
            in_string = True
            i += 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[open_brace_idx : i + 1]
        i += 1
    raise AssertionError(f"Unbalanced brace block starting at index {open_brace_idx}")


def _extract_swift_func(src: str, signature_prefix: str) -> str:
    idx = src.find(signature_prefix)
    assert idx != -1, f"Missing Swift declaration: {signature_prefix!r}"
    brace_start = src.find("{", idx)
    assert brace_start != -1, f"Missing opening brace for {signature_prefix!r}"
    block = _extract_brace_block(src, brace_start)
    return src[idx : brace_start] + block


# ---------------------------------------------------------------------------
# P1-4: Trusted `blob:` Subframe PDF Preview in WorkbenchWebView.swift
# ---------------------------------------------------------------------------


def test_p1_4_workbench_webview_blob_pdf_subframe_policy_contracts() -> None:
    src = _WEBVIEW_SWIFT.read_text(encoding="utf-8")

    # 1. Strict `isTrustedWorkbenchBlobURL(_ url: URL)` validator
    blob_fn = _extract_swift_func(src, "private func isTrustedWorkbenchBlobURL(_ url: URL) -> Bool")
    assert 'url.scheme?.lowercased() == "blob"' in blob_fn
    assert "URLComponents(string: innerRaw)" in blob_fn
    assert "comps.user == nil" in blob_fn
    assert "comps.password == nil" in blob_fn
    assert "comps.query == nil" in blob_fn
    assert "comps.fragment == nil" in blob_fn
    assert "isTrustedWorkbenchURL(innerURL)" in blob_fn
    assert "guard let mainURL = webView?.url" in blob_fn
    assert "isTrustedWorkbenchURL(mainURL)" in blob_fn
    assert "innerURL.host?.lowercased() == mainURL.host?.lowercased()" in blob_fn
    assert "(innerURL.port ?? 80) == (mainURL.port ?? 80)" in blob_fn
    assert "uuidSegment.count == 36" in blob_fn
    assert '!uuidSegment.contains("/")' in blob_fn
    assert "UUID(uuidString: uuidSegment) != nil" in blob_fn

    # 2. decidePolicyFor navigationAction: NEVER allows blob in top-level/main frame;
    #    allows blob ONLY in subframe initiated by trusted main frame with trusted webView.url
    nav_action_fn = _extract_swift_func(src, "decidePolicyFor navigationAction: WKNavigationAction")
    top_level_if_idx = nav_action_fn.find(
        "if navigationAction.targetFrame?.isMainFrame == true || navigationAction.targetFrame == nil"
    )
    assert top_level_if_idx != -1
    top_level_brace = nav_action_fn.find("{", top_level_if_idx)
    top_level_block = _extract_brace_block(nav_action_fn, top_level_brace)
    assert "isTrustedWorkbenchBlobURL" not in top_level_block, (
        "Top-level / popup navigations MUST NEVER permit blob: URLs"
    )

    subframe_section = nav_action_fn[top_level_brace + len(top_level_block) :]
    assert "!targetFrame.isMainFrame" in subframe_section
    assert "!navigationAction.shouldPerformDownload" in subframe_section
    assert "navigationAction.sourceFrame.isMainFrame" in subframe_section
    assert "isTrustedWorkbenchURL(navigationAction.sourceFrame.request.url)" in subframe_section
    assert "isTrustedWorkbenchURL(webView.url)" in subframe_section
    assert "isTrustedWorkbenchBlobURL(blobURL)" in subframe_section

    # 3. decidePolicyFor navigationResponse: allows blob subframe ONLY for `application/pdf`
    nav_resp_fn = _extract_swift_func(src, "decidePolicyFor navigationResponse: WKNavigationResponse")
    assert "!navigationResponse.isForMainFrame" in nav_resp_fn
    assert "isTrustedWorkbenchBlobURL(blobURL)" in nav_resp_fn
    assert "isTrustedWorkbenchURL(webView.url)" in nav_resp_fn
    assert 'mimeType == "application/pdf"' in nav_resp_fn
    assert "navigationResponse.canShowMIMEType" in nav_resp_fn
    # Download handler must still only permit trusted HTTP workbench URLs, never blob URLs
    dl_fn = _extract_swift_func(src, "decideDestinationUsing response: URLResponse")
    assert "guard isTrustedWorkbenchURL(response.url)" in dl_fn
    assert "isTrustedWorkbenchBlobURL" not in dl_fn


@pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("swiftc") is None,
    reason="Live Swift Foundation URL validation runs on macOS with swiftc",
)
def test_p1_4_live_swift_blob_url_validator_matrix(tmp_path: Path) -> None:
    """Compile and execute the exact `isTrustedWorkbenchURL` + `isTrustedWorkbenchBlobURL` from Swift source."""
    src = _WEBVIEW_SWIFT.read_text(encoding="utf-8")
    trusted_fn = _extract_swift_func(src, "private func isTrustedWorkbenchURL(_ candidate: URL?) -> Bool")
    blob_fn = _extract_swift_func(src, "private func isTrustedWorkbenchBlobURL(_ url: URL) -> Bool")

    harness = f"""
import Foundation

enum EngineManager {{
    static var isStandalone = false
}}
final class FakeEngine {{
    var port: Int = 8765
    var canContactWorkbench = true
}}
final class FakeState {{
    let engine = FakeEngine()
}}
final class FakeWebView {{
    var url: URL?
}}
final class Harness {{
    let state = FakeState()
    var webView: FakeWebView? = FakeWebView()

    {trusted_fn.replace("private func ", "func ")}

    {blob_fn.replace("private func ", "func ")}
}}

let h = Harness()
let goodUUID = "550e8400-e29b-41d4-a716-446655440000"

// Live main frame on 127.0.0.1:8765
h.webView?.url = URL(string: "http://127.0.0.1:8765/?native=1")
assert(h.isTrustedWorkbenchBlobURL(URL(string: "blob:http://127.0.0.1:8765/\\(goodUUID)")!) == true)
assert(h.isTrustedWorkbenchBlobURL(URL(string: "blob:http://127.0.0.1:8765/\\(goodUUID.uppercased())")!) == true)

// Host mismatch against live main frame (localhost vs 127.0.0.1) MUST fail
assert(h.isTrustedWorkbenchBlobURL(URL(string: "blob:http://localhost:8765/\\(goodUUID)")!) == false)

// Live main frame on localhost:8765 permits localhost blob and rejects 127.0.0.1 blob
h.webView?.url = URL(string: "http://localhost:8765/?native=1")
assert(h.isTrustedWorkbenchBlobURL(URL(string: "blob:http://localhost:8765/\\(goodUUID)")!) == true)
assert(h.isTrustedWorkbenchBlobURL(URL(string: "blob:http://127.0.0.1:8765/\\(goodUUID)")!) == false)

// An embedded Workbench must own the running engine and use its numeric loopback address.
EngineManager.isStandalone = true
assert(!h.isTrustedWorkbenchBlobURL(URL(string: "blob:http://localhost:8765/\\(goodUUID)")!))
h.webView?.url = URL(string: "http://127.0.0.1:8765/?native=1")
assert(h.isTrustedWorkbenchBlobURL(URL(string: "blob:http://127.0.0.1:8765/\\(goodUUID)")!))
h.state.engine.canContactWorkbench = false
assert(!h.isTrustedWorkbenchBlobURL(URL(string: "blob:http://127.0.0.1:8765/\\(goodUUID)")!))
h.state.engine.canContactWorkbench = true
EngineManager.isStandalone = false

// Adversarial / malformed blob URLs MUST ALL fail
h.webView?.url = URL(string: "http://127.0.0.1:8765/?native=1")
let rejected: [String] = [
    "blob:null/\\(goodUUID)",
    "blob:https://127.0.0.1:8765/\\(goodUUID)",
    "blob:http://127.0.0.1:9999/\\(goodUUID)",
    "blob:http://evil.example.com:8765/\\(goodUUID)",
    "blob:http://127.0.0.1:8765@evil.example.com/\\(goodUUID)",
    "blob:http://user:pass@127.0.0.1:8765/\\(goodUUID)",
    "blob:http://127.0.0.1:8765/not-a-uuid",
    "blob:http://127.0.0.1:8765/\\(goodUUID)/extra",
    "blob:http://127.0.0.1:8765/\\(goodUUID)?x=1",
    "blob:http://127.0.0.1:8765/\\(goodUUID)#frag",
    "blob:http://127.0.0.1:8765/",
    "http://127.0.0.1:8765/\\(goodUUID)",
    "data:application/pdf;base64,JVBERi0=",
]
for raw in rejected {{
    if let u = URL(string: raw) {{
        assert(h.isTrustedWorkbenchBlobURL(u) == false, "Should reject: \\(raw)")
    }}
}}

// Untrusted or nil main frame MUST fail closed
h.webView?.url = nil
assert(h.isTrustedWorkbenchBlobURL(URL(string: "blob:http://127.0.0.1:8765/\\(goodUUID)")!) == false)
h.webView?.url = URL(string: "https://evil.example.com/")
assert(h.isTrustedWorkbenchBlobURL(URL(string: "blob:http://127.0.0.1:8765/\\(goodUUID)")!) == false)

print("BLOB_VALIDATOR_OK")
"""
    swift_file = tmp_path / "blob_harness.swift"
    bin_file = tmp_path / "blob_harness"
    swift_file.write_text(harness, encoding="utf-8")
    subprocess.run(["swiftc", str(swift_file), "-o", str(bin_file)], check=True, capture_output=True, text=True)
    res = subprocess.run([str(bin_file)], check=True, capture_output=True, text=True, timeout=15)
    assert "BLOB_VALIDATOR_OK" in res.stdout


# ---------------------------------------------------------------------------
# P1-5: Atomic Keychain Writes, Explicit Fallback Diagnostics & Entitlements
# ---------------------------------------------------------------------------


def test_p1_5_keychain_atomic_upsert_explicit_fallback_logging_and_entitlements() -> None:
    src = _VAULT_SWIFT.read_text(encoding="utf-8")

    # 1. Never delete before add. Only the separate blind delegate permits updates (REC-346).
    save_master = _extract_swift_func(src, "static func savePassphrase(")
    assert "deletePassphrase" not in save_master
    assert "SecItemDelete" not in save_master
    assert "upsertKeychainItem(" not in save_master
    assert "updateExistingKeychainItem(" not in save_master
    assert "addKeychainItem(" in save_master

    save_delegate = _extract_swift_func(src, "static func saveBlindDelegatePassphrase(")
    assert "deleteBlindDelegatePassphrase" not in save_delegate
    assert "SecItemDelete" not in save_delegate
    assert "upsertKeychainItem(" in save_delegate

    # 2. upsertKeychainItem tries SecItemUpdate first and calls addKeychainItem ONLY on errSecItemNotFound
    update_fn = _extract_swift_func(src, "private static func updateExistingKeychainItem(")
    assert "SecItemUpdate(" in update_fn
    assert "SecItemDelete" not in update_fn

    upsert_fn = _extract_swift_func(src, "private static func upsertKeychainItem(")
    assert "updateExistingKeychainItem(" in upsert_fn
    assert "if updateStatus == errSecSuccess" in upsert_fn
    assert "if updateStatus == errSecItemNotFound" in upsert_fn
    assert "addKeychainItem(" in upsert_fn
    assert upsert_fn.index("updateExistingKeychainItem(") < upsert_fn.index("addKeychainItem(")
    assert "SecItemDelete" not in upsert_fn
    assert "passphrase" not in upsert_fn.lower()

    # 3. addKeychainItem releases CFError, handles errSecDuplicateItem safely, and logs sanitized ACL fallback
    add_fn = _extract_swift_func(src, "private static func addKeychainItem(")
    assert "var accessErr: Unmanaged<CFError>?" in add_fn
    assert "defer { _ = accessErr?.takeRetainedValue() }" in add_fn
    assert "errSecDuplicateItem" in add_fn
    assert "updateExistingKeychainItem(" not in add_fn
    assert "SecItemUpdate(" not in add_fn
    assert "acl_fallback=true" in add_fn
    assert "recordProtectionMode(.loginKeychainFallback" in add_fn
    assert "recordProtectionMode(.accessControl" in add_fn
    # Sanitized logging invariant: never interpolate secret `data` or `passphrase` into logger lines
    for line in add_fn.splitlines():
        if "logger." in line or "acl_fallback" in line:
            assert "data" not in line.lower()
            assert "passphrase" not in line.lower()

    # 4. Coordinator logs sanitized ACL fallback diagnostic flag when active
    coord_save = _extract_swift_func(src, "func saveMasterPassphraseToKeychain(")
    assert "VaultKeychainHelper.usedAccessControlFallback" in coord_save
    assert "master_keychain_acl_fallback=true" in coord_save

    # 5. Entitlements remain strictly calendars + apple-events (no provisioning-profile-only keychain entitlements)
    entitlements_xml = _ENTITLEMENTS.read_text(encoding="utf-8")
    assert "com.apple.security.personal-information.calendars" in entitlements_xml
    assert "com.apple.security.automation.apple-events" in entitlements_xml
    assert "keychain-access-groups" not in entitlements_xml


# ---------------------------------------------------------------------------
# P2-6: No MainActor Keychain Polling & URLSession Shutdown/Recreation
# ---------------------------------------------------------------------------


def test_p2_6_no_mainactor_keychain_polling_and_long_poll_session_shutdown() -> None:
    src = _VAULT_SWIFT.read_text(encoding="utf-8")

    # 1. runWatchLoop MUST NOT invoke synchronous Keychain reads on @MainActor
    watch_fn = _extract_swift_func(src, "private func runWatchLoop(")
    assert "hasStoredPassphrase" not in watch_fn
    assert "isBlindDelegateEnabled" not in watch_fn
    assert "SecItemCopyMatching" not in watch_fn

    # 2. Off-MainActor Keychain refresh helper exists and is called from start() and showApprovalPanel()
    refresh_kc_fn = _extract_swift_func(src, "private func refreshKeychainStateOffMainActor() async")
    assert "Task.detached(" in refresh_kc_fn
    assert "VaultKeychainHelper.hasStoredPassphrase(" in refresh_kc_fn
    assert "VaultKeychainHelper.isBlindDelegateEnabled(" in refresh_kc_fn

    start_fn = _extract_swift_func(src, "func start()")
    assert "if longPollSession == nil" in start_fn
    assert "Self.makeLongPollSession()" in start_fn
    assert "await self.refreshKeychainStateOffMainActor()" in start_fn

    show_panel_fn = _extract_swift_func(src, "func showApprovalPanel()")
    assert "VaultKeychainHelper.hasStoredPassphrase" not in show_panel_fn
    assert "refreshKeychainStateOffMainActor()" in show_panel_fn

    auto_arm_fn = _extract_swift_func(src, "func autoArmBlindDelegateIfConfigured(")
    assert "Task.detached(" in auto_arm_fn
    assert "VaultKeychainHelper.readBlindDelegatePassphraseSilently(" in auto_arm_fn

    # 3. stop() and setSleeping(true) invalidate & nil longPollSession; fetchPendingWait does not resurrect it
    stop_fn = _extract_swift_func(src, "func stop()")
    assert "longPollSession?.invalidateAndCancel()" in stop_fn
    assert "longPollSession = nil" in stop_fn

    sleep_fn = _extract_swift_func(src, "func setSleeping(")
    assert "longPollSession?.invalidateAndCancel()" in sleep_fn
    assert "longPollSession = nil" in sleep_fn

    wait_fn = _extract_swift_func(src, "private func fetchPendingWait(")
    assert "let session = longPollSession" in wait_fn
    assert "activeLongPollSession()" not in wait_fn


# ---------------------------------------------------------------------------
# P2-5: Bounded Diagnostics Tail-Seek (64 KB, Symlink-Safe) & PEM/Basic Scrubbing
# ---------------------------------------------------------------------------


def test_p2_5_diagnostics_bounded_tail_seek_symlink_refusal_and_scrub_contracts() -> None:
    src = _CRASH_SWIFT.read_text(encoding="utf-8")

    # 1. tailScrubbed uses bounded 64 KB FileHandle readTailBounded (never full-file String(contentsOf:))
    assert "static let maxDiagnosticTailBytes: UInt64 = 64 * 1024" in src
    tail_fn = _extract_swift_func(src, "func tailScrubbed(")
    assert "String(contentsOf:" not in tail_fn
    assert "Self.readTailBounded(" in tail_fn
    assert "Self.maxDiagnosticTailBytes" in tail_fn
    assert "Self.isSymbolicLink(" in tail_fn
    assert "Self.isRegularNonSymlinkFile(" in tail_fn
    assert "Self.redactPrivateKeyBlocks(raw)" in tail_fn
    assert tail_fn.index("Self.redactPrivateKeyBlocks(raw)") < tail_fn.index(".split(whereSeparator:")

    # 2. readTailBounded atomically refuses symlinks & FIFOs via O_NOFOLLOW | O_NONBLOCK + fstat S_IFREG
    read_tail_fn = _extract_swift_func(src, "static func readTailBounded(")
    assert "O_RDONLY | O_NOFOLLOW | O_NONBLOCK" in read_tail_fn
    assert "fstat(fd, &st)" in read_tail_fn
    assert "S_IFREG" in read_tail_fn
    assert "FileHandle(fileDescriptor: fd" in read_tail_fn
    assert "try fh.seek(toOffset: startOffset)" in read_tail_fn
    assert "try fh.read(upToCount: readCount)" in read_tail_fn

    # 3. scrubText runs linear redactPrivateKeyBlocks and redacts (Proxy-)Authorization: Basic
    scrub_fn = _extract_swift_func(src, "static func scrubText(")
    assert "redactPrivateKeyBlocks(s)" in scrub_fn
    assert "scrubRegexes" in scrub_fn
    assert "proxy[-_])?authorization" in src.lower()
    assert "basic[ \\t]+" in src.lower()


@pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("swiftc") is None,
    reason="Live Swift CrashAndFeedbackManager execution runs on macOS with swiftc",
)
def test_p2_5_live_swift_tail_seek_symlinks_pem_basic_and_redos(tmp_path: Path) -> None:
    """Compile the verbatim `CrashAndFeedbackManager` class from Swift source and test live behavior."""
    src = _CRASH_SWIFT.read_text(encoding="utf-8")
    view_idx = src.find("struct OfflineFeedbackWindowView:")
    assert view_idx != -1
    manager_src = src[:view_idx]

    # Set up test data_dir with:
    #  1) >180 KB log file containing early sentinel + multi-line PEM private key + Basic auth + recent lines
    #  2) Symlink log file pointing at a secret outside file (MUST be refused!)
    #  3) Normal log file with truncated PEM key and Proxy-Authorization: Basic
    hub_dir = tmp_path / "hub"
    logs_dir = hub_dir / "logs"
    logs_dir.mkdir(parents=True)

    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("TOP_SECRET_SYMLINK_TARGET_DO_NOT_READ\n", encoding="utf-8")
    os.symlink(outside_secret, logs_dir / "collectors.err.log")

    pem_dash = "-----"
    rsa_begin = pem_dash + "BEGIN RSA " + "PRIVATE KEY" + pem_dash
    rsa_end = pem_dash + "END RSA " + "PRIVATE KEY" + pem_dash
    openssh_begin = pem_dash + "BEGIN OPENSSH " + "PRIVATE KEY" + pem_dash

    early_sentinel = "EARLY_SENTINEL_MUST_BE_BEYOND_64KB_WINDOW"
    padding_line = "2026-12-26 INFO padding_line_中文_0123456789abcdef0123456789abcdef\n"
    big_log = (
        f"2026-12-26 ERROR {early_sentinel}\n"
        + (padding_line * 2600)
        + "2026-12-26 ERROR loading cert key:\n"
        + f"{rsa_begin}\n"
        + "MIIEowIBAAKCAQEA_SUPER_SECRET_PEM_LINE_1\n"
        + "MIIEowIBAAKCAQEA_SUPER_SECRET_PEM_LINE_2\n"
        + f"{rsa_end}\n"
        + "2026-12-26 ERROR upstream Authorization: Basic dXNlcjpzdXBlcnNlY3JldA==\n"
        + "2026-12-26 ERROR proxy Proxy-Authorization: Basic cHJveHk6c2VjcmV0MTIz\n"
        + "2026-12-26 INFO tail_ok_after_key_中文\n"
    )
    assert len(big_log.encode("utf-8")) > 150 * 1024
    (logs_dir / "workbench.err.log").write_text(big_log, encoding="utf-8")

    (logs_dir / "dream.err.log").write_text(
        "2026-12-26 ERROR truncated key:\n"
        f"{openssh_begin}\n"
        "b3BlbnNzaC1rZXktdjE_TRUNCATED_SECRET_BODY\n",
        encoding="utf-8",
    )

    harness = (
        manager_src
        + """
let hubURL = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
let mode = CommandLine.arguments.count > 2 ? CommandLine.arguments[2] : "full"
CrashAndFeedbackManager.shared.install(dataDir: hubURL, port: 8765)

if mode == "full" {
    let d5 = "-----"
    func pem(_ verb: String, _ label: String) -> String { d5 + verb + " " + label + d5 }

    // 1. Direct scrubText checks: multi-line, single-line, JSON-escaped, truncated PEM/PGP, Basic, benign text
    let multiPem = "before\\n" + pem("BEGIN", "EC " + "PRIVATE KEY") + "\\nMHcCAQEE_SECRET_EC\\n" + pem("END", "EC " + "PRIVATE KEY") + "\\nafter"
    let rMulti = CrashAndFeedbackManager.scrubText(multiPem, maxLen: 500)
    assert(rMulti == "before\\n<REDACTED_PRIVATE_KEY>\\nafter", "multiPem: \\(rMulti)")

    let singlePem = "err " + pem("BEGIN", "PRIVATE" + " KEY") + " MIIE_SINGLE_LINE_SECRET " + pem("END", "PRIVATE" + " KEY") + " ok"
    let rSingle = CrashAndFeedbackManager.scrubText(singlePem, maxLen: 500)
    assert(rSingle == "err <REDACTED_PRIVATE_KEY> ok", "singlePem: \\(rSingle)")

    let jsonEscPem = "{\\"k\\":\\"" + pem("BEGIN", "PGP " + "PRIVATE KEY BLOCK") + "\\\\nlQOY_PGP_SECRET\\\\n" + pem("END", "PGP " + "PRIVATE KEY BLOCK") + "\\"}"
    let rJsonPem = CrashAndFeedbackManager.scrubText(jsonEscPem, maxLen: 500)
    assert(!rJsonPem.contains("lQOY_PGP_SECRET") && rJsonPem.contains("<REDACTED_PRIVATE_KEY>"), "jsonEscPem: \\(rJsonPem)")

    let truncSecret = "boom " + pem("BEGIN", "AGE " + "SECRET KEY") + "\\nAGE-SECRET-KEY-1QQQQQQQQQQ"
    let rTrunc = CrashAndFeedbackManager.scrubText(truncSecret, maxLen: 500)
    assert(!rTrunc.contains("AGE-SECRET-KEY") && rTrunc == "boom <REDACTED_PRIVATE_KEY>", "truncSecret: \\(rTrunc)")

    let pubCert = pem("BEGIN", "CERTIFICATE") + "\\nMIIB_PUBLIC_CERT_OK\\n" + pem("END", "CERTIFICATE")
    let rPub = CrashAndFeedbackManager.scrubText(pubCert, maxLen: 500)
    assert(rPub.contains("MIIB_PUBLIC_CERT_OK"), "public cert should not be falsely redacted: \\(rPub)")

    let basicHeaders = #"Authorization: Basic dXNlcjpwYXNz | Proxy-Authorization: Basic cHJveHk6cHdk | "Authorization": "Basic YTpi" | proxy-authorization=basic ZGVm"#
    let rBasic = CrashAndFeedbackManager.scrubText(basicHeaders, maxLen: 500)
    for secret in ["dXNlcjpwYXNz", "cHJveHk6cHdk", "YTpi", "ZGVm"] {
        assert(!rBasic.contains(secret), "Basic auth leaked \\(secret) in: \\(rBasic)")
    }
    assert(rBasic.contains("<REDACTED_TOKEN>"), "Expected REDACTED_TOKEN in: \\(rBasic)")

    let benignBasic = "Basic authentication failed for upstream endpoint"
    assert(CrashAndFeedbackManager.scrubText(benignBasic, maxLen: 500) == benignBasic)

    // 2. Linear O(N) / anti-ReDoS timing checks on adversarial inputs
    let adv1 = String(repeating: d5 + "BEGIN ", count: 20_000)
    let adv2 = pem("BEGIN", "RSA " + "PRIVATE KEY") + String(repeating: "A", count: 100_000)
    let adv3 = "Proxy-Authorization:" + String(repeating: " ", count: 20_000) + "Basic " + String(repeating: "a", count: 50_000)
    let t0 = Date()
    let _ = CrashAndFeedbackManager.redactPrivateKeyBlocks(adv1)
    let outAdv2 = CrashAndFeedbackManager.redactPrivateKeyBlocks(adv2)
    let outAdv3 = CrashAndFeedbackManager.scrubText(adv3, maxLen: 200)
    let elapsed = Date().timeIntervalSince(t0)
    assert(outAdv2 == "<REDACTED_PRIVATE_KEY>")
    assert(!outAdv3.contains("aaaaaaaaaa"))
    assert(elapsed < 2.0, "Scrubbing took too long (possible ReDoS): \\(elapsed)s")

    // 3. Bounded tail-seek + symlink refusal via readTailBounded & buildOfflineDiagnosticsText
    let wbTail = CrashAndFeedbackManager.readTailBounded(at: hubURL.appendingPathComponent("logs/workbench.err.log"))
    assert(wbTail != nil)
    assert(wbTail!.utf8.count <= Int(CrashAndFeedbackManager.maxDiagnosticTailBytes))
    assert(!wbTail!.contains("EARLY_SENTINEL_MUST_BE_BEYOND_64KB_WINDOW"))
    assert(wbTail!.contains("tail_ok_after_key_中文"))

    let symTail = CrashAndFeedbackManager.readTailBounded(at: hubURL.appendingPathComponent("logs/collectors.err.log"))
    assert(symTail == nil, "Symlink log file MUST be refused")
}

let diagJson = CrashAndFeedbackManager.shared.buildOfflineDiagnosticsText(engineHostMode: "app-owned", statusNote: "offline")
print(diagJson)
"""
    )

    swift_file = tmp_path / "crash_harness.swift"
    bin_file = tmp_path / "crash_harness"
    swift_file.write_text(harness, encoding="utf-8")
    subprocess.run(["swiftc", str(swift_file), "-o", str(bin_file)], check=True, capture_output=True, text=True)

    t0 = time.monotonic()
    res = subprocess.run([str(bin_file), str(hub_dir)], check=True, capture_output=True, text=True, timeout=15)
    assert time.monotonic() - t0 < 5.0

    diag = json.loads(res.stdout)
    err_logs = diag["error_logs_scrubbed"]
    # Symlink log refused cleanly -> empty list, never reads target
    assert err_logs["collectors.err.log"] == []
    assert "TOP_SECRET_SYMLINK_TARGET_DO_NOT_READ" not in res.stdout

    # Workbench log tail-bounded + multi-line PEM & Basic scrubbed cleanly
    wb_lines = err_logs["workbench.err.log"]
    wb_joined = "\n".join(wb_lines)
    assert "EARLY_SENTINEL_MUST_BE_BEYOND_64KB_WINDOW" not in wb_joined
    assert "MIIEowIBAAKCAQEA_SUPER_SECRET_PEM_LINE_1" not in wb_joined
    assert "MIIEowIBAAKCAQEA_SUPER_SECRET_PEM_LINE_2" not in wb_joined
    assert "dXNlcjpzdXBlcnNlY3JldA==" not in wb_joined
    assert "cHJveHk6c2VjcmV0MTIz" not in wb_joined
    assert "<REDACTED_PRIVATE_KEY>" in wb_joined
    assert "<REDACTED_TOKEN>" in wb_joined
    assert "tail_ok_after_key_中文" in wb_joined

    # Dream log truncated PEM completely scrubbed
    dream_joined = "\n".join(err_logs["dream.err.log"])
    assert "TRUNCATED_SECRET_BODY" not in dream_joined
    assert "<REDACTED_PRIVATE_KEY>" in dream_joined

    # Also verify symlinked `logs/` directory itself is refused even if target dir holds a matching filename
    sym_target_dir = tmp_path / "outside_logs_dir"
    sym_target_dir.mkdir()
    (sym_target_dir / "workbench.err.log").write_text("SYMLINK_DIR_SECRET_MUST_NOT_LEAK\n", encoding="utf-8")
    sym_hub = tmp_path / "sym_hub"
    sym_hub.mkdir()
    os.symlink(sym_target_dir, sym_hub / "logs")
    res_sym = subprocess.run(
        [str(bin_file), str(sym_hub), "diag_only"],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert "SYMLINK_DIR_SECRET_MUST_NOT_LEAK" not in res_sym.stdout
    sym_diag = json.loads(res_sym.stdout)
    assert sym_diag["error_logs_scrubbed"]["workbench.err.log"] == []
