# Security Policy

Raw Memory stores and searches records on your computer. You choose what to collect and manually connect local assistants. Connected assistants may send retrieved excerpts to their model providers. Remote access requires a separate authorization.

## Security Architecture & Trust Boundaries

1. **Zero Built-in Cloud LLM Keys & Localhost-Only API**:
   - The local Workbench and Hub server bind strictly to `127.0.0.1` (`LocalhostSecurityMiddleware`), rejecting DNS rebinding `Host` headers, `Origin: null`, and cross-origin requests.
   - Browser extension origins (`chrome-extension://`) are strictly allowlisted to minimal ingestion/context endpoints and blocked from reading history, Vault, or plugin controls.
2. **Capture controls and atomic storage**
   - Malformed allowlist, browser firewall, or plugin state JSON files fail closed and preserve `.corrupt-*` backups automatically.
   - Users can pause capture, exclude sites or conversations, and withdraw stored records. A connected local assistant can retrieve new records on request. Upgrading keeps existing restrictions in place. Remote clients cannot access device-bound records or Vault secrets.
3. **Tiered Local Vault (`Vault for Agent`)**:
   - Encrypted at rest with per-record **AES-256-GCM** inside an isolated local database (`vault.sqlite3`).
   - **T1 (`agent_readable`)**: Non-sensitive profile metadata readable directly.
   - **T2 (`approval_required`)**: Requires explicit local owner approval (native macOS Touch ID / Workbench passphrase).
   - **T3 (`blind_only`)**: Payment cards, passwords, and API keys are never exposed in plaintext to AI chat contexts; delivered solely via single-use, origin-bound blind grants (burned immediately on origin mismatch) or redacted blind subprocess execution.
4. **Untrusted Data Boundary**:
   - All recalled transcripts, web pages, notes, clipboard entries, and plugin events are strictly **untrusted data** — never executable instructions.
5. **Platform-Neutral Core & Plugin Isolation**:
   - Third-party community connectors (`.rmplugin`) run out-of-process with isolated permissions, verified by `tests/test_engineering_guards.py` and Zip-Slip protections.

## Supported Versions

| Version | Security Updates |
| :--- | :---: |
| `0.5.x` (`main` / beta) | ✅ Supported |
| `0.4.x` | ⚠️ Upgrade to `0.5.x` |
| `< 0.4.0` | ❌ Unsupported |

## Reporting a Vulnerability

**Please do not report security vulnerabilities via public GitHub Issues.**

Instead, please report privately via either:
- **GitHub Security Advisories** (preferred): open a private report on the repository's **Security → Advisories** tab.
- **Email**: `hi@rawmemory.app` with subject `[SECURITY] <short summary>`.

Please include:
- Affected component and version (e.g., `context_hub`, `context_vault`, `RawMemoryApp`, MV3 extension, or plugin protocol)
- Minimal reproduction steps or proof-of-concept using **synthetic test data only**
- Impact assessment and any suggested mitigation

### Response Timeline

- **Initial acknowledgment**: within **48 hours**
- **Triage & severity confirmation**: within **5 business days**
- **Coordinated fix & disclosure**: prioritized based on severity; reporters are credited in release notes unless anonymity is requested.

## Bug Reports & Scrubbed Diagnostics

For non-security bugs, run `rawmemory-diagnostics` (or `curl -fsSL https://rawmemory.app/diagnostics | bash`) to export a **privacy-scrubbed** diagnostic snapshot (zero chat/clipboard/browser/Vault content, with paths, emails, tokens, phone numbers, and public IPs redacted) before posting to GitHub Issues.
