# Lessons from Merged Work (`LESSONS.md`)

> Modeled after `yetone/magpie`'s institutional memory practice: every real bug, regression, or deployment trap encountered in Raw Memory is recorded here as **Rule → Why → Real Evidence**. Read before editing code. Rules seen repeatedly graduate into [docs/code-standards.md](docs/code-standards.md).

---

## L1. `WKWebView` + `.windowStyle(.hiddenTitleBar)` Swallows All Window Drags
- **Rule**: Any macOS desktop window using `.windowStyle(.hiddenTitleBar)` with a full-bleed `WKWebView` MUST ship **both** a native AppKit `NSView` drag strip (`mouseDownCanMoveWindow = true` + `window.performDrag(with:)`) in the top titlebar band AND a `WKScriptMessageHandler` bridge for empty header space — never rely on CSS `-webkit-app-region: drag` or `isMovableByWindowBackground` alone.
- **Why**: Unlike Electron, macOS `WKWebView` ignores `-webkit-app-region: drag` and intercepts `mouseDown` across its entire bounds. Without an explicit AppKit drag strip and handler, the window has zero draggable pixels.
- **Evidence**: `RawMemoryApp` became completely undraggable after full-bleed `.ignoresSafeArea()` layout; fixed in `ebc6dd1` via `TitlebarDragNSView` + `windowDrag` JS bridge + top clearance padding under `body.native-macos`.

## L2. `LSUIElement` Accessory Apps Need an Explicit Standard Edit Menu for `WKWebView`
- **Rule**: Menu-bar-first macOS apps (`LSUIElement = true`) opening a `WKWebView` window must explicitly ensure standard `Edit` responder menu items (`Undo/Redo/Cut/Copy/Paste/Select All`) and `⌘R` reload exist.
- **Why**: Accessory apps do not always register the default AppKit Edit menu chain, causing `⌘C`/`⌘V`/`⌘A` inside HTML inputs to silently fail.
- **Evidence**: Hardened in `native/RawMemoryApp/Sources/RawMemoryApp/App.swift` (`installStandardEditMenuIfNeeded`).

## L3. Never Put Static FastAPI Routes Below Parameterized Routes Sharing a Prefix
- **Rule**: Register every static path (e.g., `/api/plugins/registries`, `/api/channels/chat/sessions/known`) strictly **above** parameterized routes (`/api/plugins/{plugin_id}`, `/api/channels/chat/session/{session_id:path}`).
- **Why**: Starlette matches routes in registration order; a parameterized route declared earlier hijacks static paths and produces spurious `404` or `405` errors.
- **Evidence**: `DELETE /api/plugins/registries` returned `404` because `DELETE /api/plugins/{plugin_id}` had been registered above it.

## L4. Never Perform Disk/Process Probes Inside Per-Row Serialization Loops
- **Rule**: Hot timeline/list endpoints (`/api/timeline/memory`, `/api/channels/chat/sessions/known`) must never call process status checks (`daemon_status`, `collector.doctor()`) per item or inside a loop. Cache manifest-only metadata (`source_label_map`) and expose fast read-only endpoints for background daemons.
- **Why**: Per-item plugin listing caused an N+1 disk/process storm that pushed `/api/timeline/memory` to **54 seconds**; calling `/api/channels/status` (5.4s cold) timed out Swift daemon startup refreshes.
- **Evidence**: Manifest-only 2s TTL cache dropped `/api/timeline/memory` from `54s → 91ms`; dedicated `GET /api/channels/chat/sessions/known` eliminated startup timeout.

## L5. Localhost HTTP Services Must Enforce Server-Side `Host` and `Origin` Guards
- **Rule**: Never rely on `CORSMiddleware` alone for a localhost API (`127.0.0.1:8765`). Always pair it with server-side `LocalhostSecurityMiddleware` rejecting non-loopback `Host` headers (DNS rebinding) and rejecting `Origin: null` or external origins on `/api/*`. Restrict browser extension origins strictly to capture endpoints (`/api/v2/*`, `/api/channels/browser/*`).
- **Why**: Browsers allow preflightless cross-site `POST` requests and sandboxed-iframe `Origin: null` calls, and DNS rebinding bypasses SOP completely.
- **Evidence**: Guarded in `packages/eval/src/context_eval/security.py` + `tests/test_engineering_guards.py`.

## L6. A Failed Config Read Means "Unknown" — Never Silently Overwrite With Empty
- **Rule**: Every local JSON state/config file (`chat_allowlist.json`, `browser_config.json`, `plugins/state.json`, plugin `config.json`) must use `context_hub.atomic_io` (`atomic_write_json` via temp file + `fsync` + `os.replace`, and `read_json_dict_safe` which copies malformed files to `*.corrupt-<ts>` before returning fail-closed defaults).
- **Why**: Background Swift daemons and collectors read config files concurrently; non-atomic `write_text` exposes half-written JSON, and silent fallbacks can wipe user privacy allowlists on the next save.
- **Evidence**: Unified across all sibling config writers in `chat.py`, `browser.py`, and `plugin_manager.py`.

## L7. Always Rebuild the Python Wheel Before `service install`
- **Rule**: `raw-collectors service install` deploys the isolated runtime at `~/.local/share/context-hub-v2/runtime` from `dist/deliverables/python/*.whl` when present. Always run `uv build --wheel --out-dir dist/deliverables/python` immediately before `service install` (or use `make deploy-local`).
- **Why**: Running `service install` without rebuilding the wheel silently reinstalls stale code into the live LaunchAgent.
- **Evidence**: Automated into `Makefile` (`deploy-local` depends on `wheel`).

## L8. Public Release Binaries Must Use Clean Ad-Hoc Signing (`SIGN_IDENTITY="-"`)
- **Rule**: Never publish GitHub Release `.app`, `.dmg`, or `.rmplugin` binaries signed with a personal Apple Development certificate containing personal email/TeamID. Pass `SIGN_IDENTITY="-"` / `CODESIGN_IDENTITY="-"` and verify `TeamIdentifier=not set` with `codesign -dvv`.
- **Why**: Personal dev certificates embed personal identity strings directly into the Mach-O signature blob.
- **Evidence**: Enforced in `native/RawMemoryApp/scripts/build_app.sh` and external connector build scripts.

## L9. Keep Workbench UI in Modular Static Files Checked by `node --check`
- **Rule**: Never stuff thousands of lines of HTML/CSS/JS back into Python string literals. Keep UI files under `packages/eval/src/context_eval/workbench_assets/` and run `node --check` + JSDOM smoke tests on every change.
- **Why**: Monolithic inline strings break IDE linting, inflate diffs, and hide JS syntax errors until runtime.
- **Evidence**: Extracted 5,400+ lines out of `workbench.py` into `workbench_assets/` (`workbench.py` reduced from 5,808 to ~412 lines).

## L10. Distinguish Pre-Snapshot `evidence_withdrawn` State From Concurrent Inference Withdrawals
- **Rule**: In `curation_safety._only_appended()`, never reject live-append deferral solely because `episodes.boundary_reason == 'evidence_withdrawn'` was already present before the run began. Instead, bind `boundary_reason`, all stable episode fields, pre-snapshot members (`rowid <= through`), and the episode's `raw_events` high-water mark (`max(ep_rowid, raw_rowid)`) at snapshot time, then prove post-snapshot deltas (`rowid > through`) are strictly non-deleted, unexpired, `shareable`/`redacted` appends belonging to the same episode with mandatory `episodes.revision` conservation (`actual_rev - expected_rev == count`) and zero tainted post-snapshot rows in `raw_events` (do not require `raw_events.revision == 1` on post-snapshot rows, because REC-184 session project inheritance legitimately updates a newly inserted row's project within `ingest_event`).
- **Why**: Both `delete_raw()` and in-place collector updates (`correct_evidence()` → `reset_episode()`) leave `boundary_reason = 'evidence_withdrawn'` on `pending_curation` episodes indefinitely. Checking that flag unconditionally caused scheduled evening AutoDream runs to abort entire 25-episode batches with `stale_inventory` whenever any active session received normal new turns during inference.
- **Evidence**: Tracked in GitHub Issue #62 after a live scheduled daily run failed with `stale_inventory` despite zero mutations to referenced evidence, memories, or decisions; guarded by pre-snapshot, REC-184 project-inheritance, mixed-tier, and adversarial concurrent mutation tests in `tests/test_context_flow_integrity.py`.

## L11. Long-Lived Daemons Must Self-Heal Stale `TMPDIR` and Bound-Materialize Recent iCloud `dataless` Recordings
- **Rule**:
  1. Never trust inherited `TMPDIR`/`TEMP`/`TMP` in long-running daemons (`RawMemoryApp` child processes, macOS `launchctl`, `raw-collectors`, `raw-memory-eval`): scrub ephemeral session temp vars when launching children and call `ensure_valid_tempdir()` before `tempfile` operations (`browser` SQLite snapshots, `audio` PCM decode/packing) so a deleted parent-session temp dir never causes permanent `FileNotFoundError`.
  2. Never rely on macOS "Optimize Mac Storage" users manually downloading `dataless` iCloud Drive recording folders in Finder, and never report `audio:ok` while resident transcript-less sidecars are blocked on `dataless` audio. Keep `doctor()` / `recording_inventory()` 100% read-only, and have `AudioCollector.sync()` asynchronously schedule bounded, newest-first, checkpoint-aware `brctl download` batches for recent uncompleted segments.
- **Why**: Launching `RawMemoryApp` or `service install` from a temporary shell leaked an ephemeral `TMPDIR` that vanished after the shell exited, silently breaking both `browser` history snapshots and `SenseVoice` `.m4a -> .wav` decoding on every tick. Simultaneously, all 68 new iPhone recordings in `iCloud Drive/Documents/Recordings/` stayed `compressed,dataless` on macOS, stalling voice ingestion at 0 rows while flipping to false-green `audio:ok` once any single `.json` sidecar materialized.
- **Evidence**: Diagnosed on a real full-day iPhone capture (`2026-12-17`/`2026-12-18`); guarded by `tests/test_audio_icloud_integrity.py` and `tests/test_audio_watch_and_collector_health.py`.

## L12. Separate Vault Unlock From Keychain Storage and Legacy Access
- **Rule** Unlock with the master password without saving by default. Require an explicit action before reading a previous Keychain secret when the build receipt is missing or stale. Offer a password fallback after cancellation.
- **Why** An existing item can require a separate macOS login password prompt even after owner authentication. Item presence alone cannot establish access for the current build.
- **Evidence** REC-346 covers legacy items, changed signing identity, declined access and separate opt-ins in `VaultUnlockTests.swift` and `tests/test_m3_sidebar_today_vault_ui.py`. Native tests use a simulated Keychain.
