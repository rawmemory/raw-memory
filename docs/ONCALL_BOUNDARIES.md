# Autonomous Patrol & Nightly On-Call Boundaries (`docs/ONCALL_BOUNDARIES.md`)

> Governing rules for 24/7 or scheduled AI patrol agents monitoring Raw Memory logs, beta installer failures, and user feedback reports. Read alongside [AGENTS.md](../AGENTS.md), [docs/code-standards.md](code-standards.md), and [LESSONS.md](../LESSONS.md).

---

## 1. AI-First Observability Contract

All automated patrol loops read **structured, privacy-scrubbed JSONL** first before opening source files:

| Surface | Primary Signal Source | Patrol Query |
| --- | --- | --- |
| Local Workbench & UI | `<data_dir>/logs/ai_diagnostics.jsonl` | `GET http://127.0.0.1:8765/api/diagnostics/recent?minutes=15` or `raw-memory-eval diagnostics-tail --minutes 15 --json` |
| Background Collectors | `<data_dir>/logs/ai_diagnostics.jsonl` + `<data_dir>/logs/collectors.err.log` | `raw-memory-eval diagnostics-tail --minutes 15 --component collectors --json` |
| Beta User Reports | `rawmemory.app/api/beta-feedback` → Linear (`User Feedback`) & GitHub Issues | Linear `list_issues(team="Record", label="User Feedback")` |
| Opt-In Experience Program (`REC-269` / `REC-295`) | `rawmemory.app/api/telemetry/daily` (`rm-telemetry/v1`) & `rawmemory.app/api/telemetry/errors` (`rm-telemetry-error/v1`, 90-day retention) | Authenticated `GET https://rawmemory.app/api/telemetry/report?days=14` (grouped `top_errors` by `app_version` + `signature`) |
| Edge Installer (`rawmemory.app/install`) | Cloudflare Worker logs (`rawmemory-installer-edge`) | Non-PII stage failure codes / HTTP 5xx |

### Required Log Invariants
- **High-density single-line JSONL**: every line carries `ts`, `ts_ms`, `ver`, `comp`, `ev`, `sev`, `sig`, plus `dur_ms`, normalized `path`, `status`, `detail`, and compact repo stack frames (`file:line:func`) where applicable.
- **Signal-only & deduplicated**: suppress healthy fast 2xx chatter and identical idle collector heartbeats; persistent environment errors emit once with full detail and roll up `suppressed_repeats` on cooldown.
- **Two-tier privacy policy (fail-closed by default)**:
  - **Default for all users (`local_verbose: false`)**: every diagnostic line passes `context_hub.diagnostics_log.scrub_diagnostic_text` before hitting disk. Zero raw L0 content, memories, chat transcripts, browser URLs, resource IDs, query parameter values, request bodies, usernames, emails, IPs, or Vault secrets are written.
  - **Explicit owner opt-in on this device (`<data_dir>/diagnostics_config.json` with `{"local_verbose": true}`, mode `0o600`, or `RAWMEMORY_DIAGNOSTICS_FULL=1`)**: allows richer **on-device** forensic context (`raw_path`, non-secret `q_params`, exact local paths & full non-secret details) strictly on that machine's `0o600` log file. Malformed config fails closed to `false` with a `.corrupt-*` backup.
  - **Unconditional invariants even under `local_verbose: true`**: hard secrets (tokens, Bearer headers, passwords) and `/api/vault/*` routes are ALWAYS strictly redacted; all outbound diagnostics exports (`/api/feedback/diagnostics`, `scripts/diagnostics.sh`) and opt-in auto error reports (`rm-telemetry-error/v1` via `/api/telemetry/errors`) ALWAYS strip `raw_path`/`q_params`, home paths, usernames, emails, tokens/KV secrets, non-loopback IPs, external URLs, memory/chat prose, Vault data, and third-party connector/plugin names (normalized to `connector`) before leaving the machine.
  - **Opt-in Experience Improvement Program (`REC-269` / `REC-295`)**: strictly disabled by default (`enabled: false`, **0 outbound requests** on fresh install or under `DO_NOT_TRACK=1`, `RAWMEMORY_TELEMETRY_DISABLED=1`, or `PYTEST_CURRENT_TEST`). Only after explicit user opt-in may the desktop client transmit (1) at most 1 daily `rm-telemetry/v1` anonymous usage count heartbeat (`usage_stats`) and (2) deduplicated (per `signature` per 24h), rate-limited (`<= 10` per batch, `<= 20` unique signatures/day, `<= 16 KiB` payload), strictly scrubbed `rm-telemetry-error/v1` bug/crash stacks (`auto_error_reports`), with independent sub-toggles and one-click random UUIDv4 rotation.

---

## 2. Hard Red Lines (NEVER Violate During Nightly / Autonomous Fixes)

An on-call or scheduled patrol agent **MUST NEVER**:

1. **Fix a bug by introducing a breaking feature or changing UX defaults.**
   - Do not redesign workflows, rename public CLI flags/API contracts, or alter user-visible defaults while mitigating an incident.
2. **Relax any privacy, security, or platform-neutrality boundary.**
   - Never weaken `LocalhostSecurityMiddleware`, MV3 extension endpoint allowlists, device-bound access controls and previously restricted records, Vault T1–T3 encryption/approval gates, diagnostics scrubbing, or core platform neutrality.
   - Never add silent background telemetry or unconsented remote error uploads from local desktop clients. Both anonymous usage stats (`rm-telemetry/v1`) and automatic scrubbed bug/crash stack uploads (`rm-telemetry-error/v1`) MUST remain strictly fail-closed (`enabled: false` by default, 0 outbound requests when disabled or under `DO_NOT_TRACK=1` / `RAWMEMORY_TELEMETRY_DISABLED=1`) and explicitly user opted-in.
3. **Modify L0 immutable data or run destructive SQLite migrations.**
   - Never delete/mutate `raw/` files, rewrite `raw_events` history, or drop/recreate SQLite tables in an automated fix.
4. **Push directly to `main`, force-push, or publish desktop releases automatically.**
   - Never tag/publish `.dmg`/`.app`/PyPI/GitHub Releases autonomously; public builds require explicit human sign-off and clean ad-hoc signing (`SIGN_IDENTITY="-"`).
5. **Leak personal literals into issues, PRs, commits, or tests.**
   - All tests MUST isolate state under `tmp_path` and touch zero live `~/.local/share/context-hub-v2` data or network.

---

## 3. Allowed Autonomous Fix Scope

When a patrol loop detects a verified recurring error or latency regression, it may act autonomously **only** within this minimal defensive envelope:

- **Idempotency & state guards**: short-circuit duplicate writes/reverts, tolerate already-deleted targets, prevent stuck UI cards.
- **Concurrency & UI click guards**: disable in-flight buttons, add request sequence guards, prevent duplicate concurrent POSTs.
- **Defensive parsing & environment fallbacks**: handle missing OS permissions, varied browser profile paths, different AI client config layouts, corrupt/truncated JSON (fail-closed + `.corrupt-<ts>` backup).
- **Performance & timeout hotfixes**: eliminate redundant synchronous disk/DB rebuilds on hot endpoints, enforce bounded retries/timeouts, prevent log bloat.

Every autonomous fix **MUST**:
1. Add a targeted regression test reproducing the exact signature;
2. Pass full verification at the exact commit head (`make check-all`: `uv run ruff check .`, `uv run pytest -q`, `node --check packages/eval/src/context_eval/workbench_assets/*.js`);
3. Record a concise root-cause + verification note on the corresponding Linear issue.

---

## 4. Tiered Rollout Policy

| Tier | Surfaces | Autonomous Action Allowed | Human Gate |
| --- | --- | --- | --- |
| **Tier 1 · Edge & Static Web** | `rawmemory-installer-edge`, `rawmemory-web` static/feedback bridge | Minimal defensive fix + smoke test → canary/preview deploy | Required before schema/auth changes |
| **Tier 2 · Local Engine & Workbench** | `packages/hub`, `packages/eval`, `packages/collectors` | Triage → deduplicated Linear Bug issue → isolated fix branch + Draft PR with passing `make check-all` | Required before merging to `main` or rebuilding local runtime/releases |
| **Tier 3 · Native Shell & Vault Crypto** | `native/RawMemoryApp/`, `packages/vault/`, `security.py` | **Read-only triage & Linear issue only** (no autonomous merge or hot-roll) | Explicit human engineering review required |

---

## 5. Incident Triage Classification

Before creating a ticket or writing a patch, classify every incident signature into one of three buckets:

1. **Code Regression (Actionable — File Bug / Draft PR)**
   - HTTP `5xx`, unhandled `http_exception`, `window_error`, `unhandled_rejection`, non-idempotent `404` on valid UI actions (e.g. `REC-120`), or API latency `> 2000ms`.
2. **Expected Host Environment Constraint (Do Not Spam Bug Tickets)**
   - Example: `browser` collector reporting `safari:Default: [Errno 1] Operation not permitted: '/Users/<USER>/Library/Safari/History.db'` when macOS Full Disk Access has not been granted to the background collector.
   - Action: ensure it is cleanly deduplicated in `ai_diagnostics.jsonl` and surfaced gracefully in UI permission guidance; do NOT file duplicate bug tickets every cycle.
3. **Transient External/Network Error (Monitor Rate)**
   - Single-occurrence upstream timeout or offline spooling; escalate only if error rate persists across >= 3 consecutive patrol windows or spool backlog grows monotonically.
