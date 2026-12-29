# Raw Memory Subsystem Reference Index (`docs/subsystems/README.md`)

Authoritative map of Raw Memory's subsystems, source-of-truth files, core invariants, and verification commands. Before modifying a subsystem, inspect its owning files and update this contract if interfaces, state transitions, or failure modes change.

| Subsystem | Owning Files | Core Contract & Invariants | Verification |
| --- | --- | --- | --- |
| **[AI conversation evidence](../../channels/ai-chat/README.md)** | `context_collectors/ai_chat/{collector,parsers,archive,archive_turns,coverage,web_capture,visible_file,local_stores}.py`, `extensions/browser/src/visible-chat/`, `context_eval/workbench_ai_capture.py`, `scripts/benchmark_ai_chat.py` | Recheck incremental file boundaries and reply revisions before advancing checkpoints. Preserve native IDs, explicit time provenance, previous audience restrictions and withdrawals across retries. New opt-in chat imports can be read by connected device agents. Preserve uncertain authorship. Strip structured private memory citations before wire deduplication. For reused user steps, `context_hub/local_turns.py` resolves restricted occurrences in the write transaction. Preserve both native-key tombstones, the tighter expiry and existing references through compaction and cold replay. Count original nodes, normalized messages, unverifiable content and partial sequences separately. Owner comparisons never ingest the reference or follow paths in it. The manual desktop edition requires separate preview and save actions. A selected text file cannot prove independent browser capture or authorship. Pause blocks writes. | `uv run pytest tests/test_ai_local_integrity.py tests/test_conversation_fidelity.py tests/test_ai_web_capture.py tests/test_ai_archive_import.py tests/test_ai_archive_coverage.py tests/test_visible_transcript.py tests/test_ai_desktop_stores.py tests/test_ai_chat_benchmark.py` |
| **[Brief, evidence and coverage](../context-brief.md)** | `context_hub/{context_brief,context_stream,context_exchange,context_commands,conversation_envelopes,live_state,mcp_server,remote_mcp}.py`, `context_collectors/{capture_audit,capture_conversations,capture_receipts,capture_rollouts,capture_voice_history}.py`, `context_eval/workbench_todos.py` | Read through a single snapshot, enforce live scope, version and pause on expansion. Read schedules and decisions separately from unconfirmed owner statements. Return bounded citations and require confirmation for action. Cloud briefs require a read grant and shareable evidence. Keep source comparisons separate from visible inventory. | `uv run pytest tests/test_context_brief.py tests/test_context_stream.py tests/test_context_guards.py tests/test_capture_audit.py tests/test_capture_receipts.py tests/test_work_inventory_trial.py` |
| **[Browser evidence](../browser-context.md)** | `context_collectors/{browser,browser_settle,capture_audit}.py`, `extensions/browser/src/{page_evidence,content_note,reading,feed,feed_*,object_*,observations,navigation}.ts`, `context_hub/browser_ingest.py`, `context_hub/browser_evidence.py`, `context_hub/browser_context.py`, `context_hub/browser_quality.py`, `context_hub/browser_discovery.py` | Derive owner-only browser objects, observed states and paginated evidence history. Hide placeholder visits from default retrieval and preserve explicit evidence access. Separate profile, visit, article snapshot, reading progress, scoped feed exposure, opt-in semantic objects and media progress, observed control changes, explicit Note marks and native bookmark diffs. Manually connected local agents can retrieve eligible new device-bound evidence. Keep aggregates and private statistics in Workbench. Preserve exclusions, prior restrictions, queued permissions and the store edition’s separate consent. Resolve related evidence only by scoped identifiers. | `uv run pytest tests/test_browser*.py`, `python3 scripts/smoke_browser_context.py`, `python3 scripts/bench_browser_attention.py --full` with a reviewed profile, `python3 scripts/smoke_browser_feed.py`, `python3 scripts/smoke_browser_feed_profiles.py` and `python3 scripts/smoke_browser_note.py` with the offline profiles, `python3 scripts/bench_browser_objects.py --output /tmp/objects.json`, `uv run python scripts/bench_browser_context_quality.py` |
| **L0–L3 Storage, FTS & Retrieval** | `packages/hub/src/context_hub/store.py`<br>`packages/hub/src/context_hub/blob_store.py`<br>`packages/hub/src/context_hub/graph.py`<br>`packages/hub/src/context_hub/semantic.py`<br>`packages/hub/src/context_hub/models.py`<br>`packages/hub/src/context_hub/tokenizer.py`<br>`packages/hub/src/context_hub/cli.py`<br>`packages/hub/src/context_hub/atomic_io.py` | Immutable `L0` raw archive, L0.5 blob tiering + `raw_chunks_fts` offset-indexed chunk FTS5, incremental `entity_edges` 2-hop bipartite graph + opt-in local ONNX `semantic_vectors` (all with `local_only` / delete cascade sync), query-centered snippets with drill-down `offset`, SQLite WAL + CJK/EN hybrid BM25 + RRF (FTS-first top-K pre-filter + query-entity phrase coordination), fair Zone-1/Zone-2 token budget reservation, bi-temporal decisions (`supersede`/`retract`), strict `evidence_ids` provenance, atomic config I/O (`fsync` + `os.replace`). | `uv run pytest tests/test_hub*.py tests/test_raw_chunks_fts_and_snippets.py tests/test_incremental_graph_and_semantic_sync.py tests/test_retrieval_budget_and_tokenizer.py tests/test_engineering_guards.py` |
| **[Cross-Channel Relations Governance](cross-channel-relations.md)** | `packages/hub/src/context_hub/entity_registry.py`<br>`packages/hub/src/context_hub/relations.py`<br>`packages/hub/src/context_hub/project_resolver.py`<br>`packages/hub/src/context_hub/anchors.py`<br>`packages/hub/src/context_hub/graph.py`<br>`packages/hub/src/context_hub/store.py`<br>`packages/hub/src/context_hub/mcp_server.py`<br>`packages/hub/src/context_hub/cli.py` | Derivable, L0-rebuildable 6-relation governance layer (Person Identity, Project Mapping, Work-Item Linkage, Temporal Supersession & Validity, Causal Provenance, Execution Linkage). Fail-closed `entity_registry.json` (smoothly compatible with `project_aliases.json`), conservative anti-overmerge person resolution (`confirm`/`split`/`do_not_merge`), strict `ProjectResolver.resolve_scope()` filter integrity, double-gated `evidence_visibility` privacy barrier (write-time exclusion + live read-time checks), and neutral `anchors`/`links`/`context` contract for 01–08 collectors. | `uv run pytest tests/test_cross_channel_relations.py tests/test_memory_scope_integrity.py tests/test_derivative_visibility.py tests/test_incremental_graph_and_semantic_sync.py tests/test_hub_v2_api_mcp.py tests/test_engineering_guards.py` |
| **MCP Server & Agent Connect** | `packages/hub/src/context_hub/mcp_server.py`<br>`packages/vault/src/context_vault/mcp_server.py`<br>`packages/hub/src/context_hub/markdown_sync.py`<br>`packages/eval/src/context_eval/agent_connect.py` | A local client must be connected manually before integration. It can read eligible `shareable` and `redacted` records. Existing restrictions, exclusions and withdrawals stay in effect. `context_hub/delivery.py` narrows remote reads to portable evidence including every citation of a derivative. 4-layer reliability stack: 7-tool `--profile compact` MCP (5 JIT memory tools + `vault_read` T1 zero-prompt + `vault_request` T2/T3 approval broker), Prompt-Cache-stable `<=200`-line `MEMORY.md` hot TOC via `raw-memory hook-context` (`SessionStart` hooks), static Always-On rules, v2.2 AutoDream skills, and surgical atomic config edits preserving existing user keys/hooks. | `uv run pytest tests/test_claude_memory_reliability.py tests/test_hub_v2_api_mcp.py tests/test_vault_tiered_consumption.py` |
| **[Owner capture integrity](../context-integrity.md)** | `context_collectors/capture_integrity.py`, `capture_chain*.py`, `capture_manifest.py`, `context_hub/delivery_witness.py`, `context_eval/plugin_receipts.py` | Separate upstream references, committed HTTP batches, immutable editions, indexed evidence and agent visibility. No automatic sync or repair. | `make check-integrity` |
| **Core Collectors (Browser / Focus / Clip / AI Chat / Audio)** | `packages/collectors/src/context_collectors/`<br>`extensions/browser/` | Lock-free WAL snapshots of local browser DBs; no-echo AI session stripping; zero-dependency macOS focus capture; fail-closed config readers. | `uv run pytest tests/test_browser*.py` & `cd extensions/browser && npm test` |
| **Connector Plugin Protocol v1** | `packages/eval/src/context_eval/plugin_manager.py`<br>`docs/PLUGIN_SDK.md`<br>`docs/community-registry-template.json` | 100% platform-neutral core. External `.rmplugin` / Git / Registry plugins run in isolated OS processes and push exclusively via `POST /api/v2/events/batch`. Zip-Slip rejected on install. | `uv run pytest tests/test_connector_plugins.py tests/test_engineering_guards.py` |
| **Workbench API, Security & Modular UI** | `packages/eval/src/context_eval/workbench.py`<br>`packages/eval/src/context_eval/workbench_channels_vault.py`<br>`packages/eval/src/context_eval/workbench_feed_diffs.py`<br>`packages/eval/src/context_eval/workbench_dream.py`<br>`packages/eval/src/context_eval/workbench_knowledge.py`<br>`packages/eval/src/context_eval/security.py`<br>`packages/eval/src/context_eval/workbench_assets/*` | Loopback-only `LocalhostSecurityMiddleware` (blocks DNS rebinding, `Origin: null`, cross-origin `/api/*`). Static modular CSS/JS checked by `node --check` + JSDOM smoke. Static routes registered above dynamic routes. Calendar-day Main Feed bucketing (`period_distilled` / `evergreen` / `pending_signal`), Opt-out periodic Dream diff cards, `/api/v1/dream/*` scheduled AutoDream control surface, and Three-Pillar (`关于我` / `知识` / `活跃项目`) navigation. | `make test-ui` & `uv run pytest tests/test_engineering_guards.py tests/test_daily_autodream.py tests/test_feed_diffs_and_decay.py tests/test_knowledge_cards_ui.py` |
| **Human-Facing Knowledge Cards & Search Back (`REC-207`–`209`)** | `packages/hub/src/context_hub/knowledge_cards.py`<br>`packages/eval/src/context_eval/workbench_knowledge.py`<br>`packages/eval/src/context_eval/workbench_assets/knowledge_diagram.js`<br>`packages/eval/src/context_eval/workbench_assets/knowledge.js` | Isolated `knowledge_cards.sqlite3` (WAL + FTS5) + independent `knowledge/YYYY/MM/*.md` archive with `wiki_v6` `base_sha256` Obsidian conflict guard & optional Git auto-commit; 20m idle + nightly + manual all-context closing detection (`ai_chat`, `voice`, `browser`, `clipboard`, connectors); persisted checkbox state (`accepted`/`dismissed`/`pending`) with strict zero-noise exclusion from archived Markdown/FTS/links; bounded O(1) 3-view pure-SVG diagrams (Bézier Mind Tree, Causal Infographic, 1-Hop Strong/Weak Ego Evolution) with local 2x PNG/SVG export and opt-in AI Memory promotion bridge. | `uv run pytest tests/test_knowledge_cards_engine.py tests/test_knowledge_cards_ui.py` |
| **Scheduled Headless AutoDream Engine** | `packages/hub/src/context_hub/dream_runner.py`<br>`packages/hub/src/context_hub/voice_fast_path.py`<br>`packages/hub/src/context_hub/wiki_v6.py`<br>`packages/collectors/src/context_collectors/service.py` | Auto selection requires a manually connected CLI (`claude`, `codex`, `gemini`, `agy`) or a configured loopback model. Recheck connections before sending and publishing. Explicit external endpoints exclude device-bound context and use additive history. The engine ships without provider keys and uses environment references for API tokens. It supports a deterministic Stage-1 redacted daily brief + low-signal episode auto-triage, deterministic Phase-5 memory lifecycle sweep (TTL expiry, forgetting-curve decay, conflict detection, strict multi-day/multi-evidence Procedural Memory promotion with fail-closed `local_only` boundary), anti-echo sentinel, atomic PID lock, `dream_runs` audit ledger, macOS `StartCalendarInterval` (`app.rawmemory.dream`) wake catch-up, **Dual-Track Curation** (high-frequency isolated `voice_fast_path` via `raw-memory dream voice-fast` + non-blocking `raw-collectors watch` trigger on 10m post-speech idle / 30m max-wait, plus scheduled Slow-Track 15m active-session idle guard & 30m `stale_inventory` auto-retry). | `uv run pytest tests/test_daily_autodream.py tests/test_voice_fast_path_and_dream_resilience.py tests/test_phase5_lifecycle_and_procedural.py tests/test_wiki_v6_pipeline.py` |
| **Encrypted Vault for Agent** | `packages/vault/src/context_vault/`<br>`native/RawMemoryApp/Sources/RawMemoryApp/VaultApprovalManager.swift` | Per-record AES-256-GCM encryption in isolated SQLite vault; 3-tier local consumption (`agent_readable` T1 projection, `approval_required` T2 owner-authenticated single-use release, `blind_only` T3 hard-blocked from plaintext — consumed strictly via redacted `blind_exec`, `blind_copy` concealed clipboard with TTL auto-clear, `blind_http` strict `allowed_hosts` HTTPS proxy with optional multipart attachment upload, or origin-bound single-use `blind_grant` / MV3 pull); encrypted document/ID image attachments (`JPEG`/`PNG`/`WebP`/`HEIC`/`PDF`, strict magic-bytes validation, 20 MiB cap, semantic slots, atomic `0o600` `.enc` writes, never `agent_readable`, owner-approved `scoped_file` `0o700`/`0o400` TTL delivery with copy-only watermarking & immediate wipe on lock/startup); native macOS Touch ID (`touchIDAuthenticationAllowableReuseDuration = 0`, non-synchronizable Keychain) & concealed clipboard copy (`ConcealedType` / `TransientType`). | `uv run pytest tests/test_new_channels_and_vault.py tests/test_vault_tiered_consumption.py tests/test_vault_delivery_and_http_proxy.py tests/test_vault_attachments_e2e.py` |
| **Native macOS Desktop Shell (`Raw Memory.app`)** | `native/RawMemoryApp/Sources/RawMemoryApp/`<br>`native/RawMemoryApp/scripts/build_app.sh` | Neutral menu-bar shell (`LSUIElement`), 0ms event-driven focus sensor, dual-layer AppKit drag (`TitlebarDragNSView` + `windowDrag` JS bridge), explicit Edit menu & `⌘R` reload, clean ad-hoc signing (`SIGN_IDENTITY="-"`) for public releases. | `make app` |
| **Meta Eval & Benchmarks** | `packages/eval/src/context_eval/fidelity.py`<br>`packages/eval/src/context_eval/frozen_bench.py`<br>`packages/eval/src/context_eval/standard_benchmarks.py` | Reproducible LoCoMo / LongMemEval / RFC-0003 benchmarks and Claim-to-Evidence fidelity checks. (Legacy `/daily-review` and `shadow_compare.py` retired in `REC-307`.) | `uv run pytest tests/test_standard_benchmarks_and_workbench.py` |

### Automatic organization settings (REC-350)

* Today’s schedule shortcut, backlog action and Settings open the same
  `#organize` editor in `workbench_assets/today.js`. Opening it must not
  save preferences or run a job. Return to the originating view. Preserve
  unsaved preferences and the schedule revision across in-session refreshes.
  Exercise with `uv run pytest tests/test_standalone_dream_ui.py tests/test_m3_sidebar_today_vault_ui.py`.

### Agent setup and Skills (REC-353, REC-354, REC-355, REC-362)

* Onboarding step 3 explains on-demand reads, model disclosure and disconnection.
  The Agent help dialog opens only on request and restores focus without
  replacing a draft or persisting an expanded page.
* In `agents_plugins.js`, stopped mode `none` is a local debug default.
  Offer a detected public option by name until the user chooses a mode.
  Opening the page cannot start a service or issue a grant. Require explicit
  actions, show key scopes beside issuance and preserve the distinction
  between a running endpoint, an active grant and a recorded call.
  Unknown status never establishes that publishing is possible.
* `skills_center.js` pins edits to the original skill while the list reloads.
  `PUT /api/v1/skills/{skill_id}` accepts optional `expected_markdown`.
  A missing or different file at the pre-write check returns 409 and
  leaves the draft in the editor. This is an optimistic check for stale
  drafts and does not lock external editors.
* Verify with `uv run pytest tests/test_connect_hub_ui.py tests/test_skills_and_onboarding.py tests/test_m3_atlas_channels_agents_ui.py tests/test_agent_client_verify_ui.py`.

### Local Agent connections and Vault unlock (REC-345, REC-346)

* `workbench_assets/agents_plugins.js` groups local clients by connection
  state. Keep unrecognized clients collapsed and restore keyboard focus
  when a client changes groups. Discovery leaves configuration untouched.
  A denied application metadata probe in `agent_connect.py` is inconclusive.
  Keep scanning other paths and use “未检测到” for undetected clients.
  Explicit setup, verification and disconnection are separate actions.
  A local configuration check and an isolated read do not establish that
  the host has loaded the tools. Pausing access preserves configuration.
  Explicitly disconnected clients stay disconnected on resume.
  See `tests/test_agent_client_verify_ui.py`.
* `VaultApprovalManager.swift`, `WorkbenchWebView.swift` and
  `workbench_assets/vault.js` must ship together. Password unlock defaults
  to no storage. A missing or mismatched build receipt requires an explicit
  owner action to read a previous item. Keep one-time access separate from
  opting into future shortcuts. Store only an account-scoped build identity
  after successful verification. Each shortcut still requires authentication.
  Background use has separate consent. Preserve Keychain access controls.
  See `tests/test_m3_sidebar_today_vault_ui.py` and
  `native/RawMemoryApp/Tests/RawMemoryAppTests/VaultUnlockTests.swift`.

### Raw Context (REC-311, REC-312)

`context_hub/context_stream.py` reads the current L0 projection, including authorized
voice evidence, without a dependency on generated Memory. `context_changes.py` owns
the disposable change index. `replay_guards.py` and `evidence_withdrawal.py` publish
body-free restrictions through the existing committed withdrawal queue. Include
`raw/` (including `_tombstones.jsonl` and `_privacy_overrides.jsonl`) and `blobs/` in
archive recovery. REC-308 owner grants and restrictions are replayed in order
with later source revisions and the current privacy policy. Legacy restrictions
without a lock bit default to locked. Recovery groups alternate historical IDs by
connector identity. Preserve a live ID or require a unique newest observation.
Do not translate an old citation. Withhold ambiguous, deleted or restricted
siblings. A malformed override log blocks replay. Do not discard a live database with pending withdrawal
jobs. The first writable open queues earlier SQLite restrictions. Replay migration
2 also queues legacy deletions at every tier and revision, even if the row retained
its original payload. The durable queue deduplicates and retries these appends.
Read-only audit reports archived IDs missing these markers as
`unlogged_deletions`. Retain the authoritative database until migration and
verification succeed. A file-only backup cannot reconstruct unrecorded deletions.

On live delivery, `HubStore.ingest_event` locks a device-bound record as soon as
its effective tier becomes `local_only`. Repeating the same capture must leave its
revision unchanged. Rebuilds enforce this ceiling for older device-bound archives
without changing the files. Explicit per-record receipts still replay afterward.
See `tests/test_capture_audience.py` (REC-339).

Source replay defers generated links until the final pass, after applying
revisions and privacy overrides. That pass bounds one clipboard search by
freshly tracked FTS rowids in the time window, then checks timestamps again
to exclude interleaved records from other times. Live ingestion
keeps supporting legacy indexes with missing rowid mappings. Check both
the owner graph and permission-filtered links. For long conversations,
session matching checks distinct candidate episodes against the same
privacy and voice exclusions, including the legacy session layout.
Exercise the actual query plan with `tests/test_sqlite_lock_and_session_index.py`.

- Authenticated Hub reads use `GET /api/v2/context/{coverage,timeline,evidence/{raw_id}}`.
  Check filters before reading. Reject repeated or unsupported keys and
  check agent pause again after a read. Workbench POST filters live in
  the body. A failed brief refresh retires both text aliases and raw pins.
  Verify with `tests/test_context_read_boundaries.py`.
  The coverage endpoint accepts a single optional `days` parameter. For
  scoped counts, use `context coverage` or the full MCP profile. Intersect
  project (explicit assignments), source and session before aggregation.
  Compact reads count distinct UTC days across connectors for each source.
  Only the unfiltered owner inventory includes collector health. Workbench
  posts the selected project in the body and fetches the device inventory
  only on an explicit switch. See `tests/test_context_coverage_scope.py`.
  Validate `raw_context` filters against the selected action before
  FastMCP supplies defaults or drops unknown keys. Never echo a rejected
  filter value. In particular, use `since_ms` and `until_ms` for windows
  on timeline and snapshot, and reserve `days` for coverage.
  The full MCP profile exposes `raw_context` with `coverage`, `timeline`, `expand`,
  `exchange` and `around`. Use `GET /api/v2/context/around/{raw_id}?stamp=...`
  to read nearby turns, observing the returned before and after boundaries.
  Keep device and connector separate even for identical native session IDs.
  Never use a storage ID to break a conversational tie. See `tests/test_exchange_order.py`.
  The local CLI hook, agent recall and expansion, stdio memory readers and
  memory resources share the `agent_pause.py` check. Recheck before delivery,
  including on already-open sessions. Local admin operations, collection and
  independent Vault controls have their own authorization. Cloud briefs and
  pinned expansion also honor the local pause. No cloud grant is revoked by it.
  A damaged restore point must block injection and automatic reconfiguration.
  Preserve the original. The Workbench reports the need for recovery.
  The brief handshake checks the two declared read-only tools and zero resources.
  The manual MCP templates and displayed tool list must match that test profile.
  A handshake alone should never display an unrelated context pack.
  [Per-client verification](../agent-connections.md) in `context_eval/agent_probe.py`
  checks the selected profile before and after reading a temporary, synthetic
  library. Never execute commands from client config or infer a host request
  from a local probe. Bind Skill launches and pause snapshots to the selected profile.
  Test with `uv run pytest tests/test_agent_client_connection.py tests/test_agent_client_verify_ui.py tests/test_cli_skill_library.py`.
  Verify with `uv run pytest tests/test_agent_pause_reads.py tests/test_rec214_lightweight_agent_channel.py`.
  The opt-in local `brief` profile in `brief_mcp.py` opens the existing store read-only.
  Expose only `get_brief` and `expand_evidence`, with no Vault, resources or diagnostic writes.
  Keep full pins in structuredContent. Give text-only clients a fresh per-row pair
  in the same wire budget. Discard aliases at refresh and keep them in memory only.
  Never accept a pin absent from this client's latest brief. Recheck its visibility, edition,
  current membership and pause on every page. The Workbench shares this read contract.
  In cloud briefs and pinned pages, retain server-generated edition and reference
  digests as typed values. Restrict overlap links to the same visible timed items.
  Never exempt arbitrary fields named stamp or overlaps from outbound redaction.
  In the 24-hour brief, bound each of work, deadlines, all-day, informational and occupied
  entries to 48 candidates. Prioritize the nearest occupied slot, the first overlapping pair
  and the earliest due item only after project, visibility and query filtering. A collision
  requires both citations on the same page. Availability always remains unknown.
  Preserve sub-minute interval precision. Keep the next slot, one matching
  work item, the first collision and the earliest deadline ahead of optional
  decisions and owner quotes under a tight transport budget.
  In `packages/remote-mcp-edge/src/{mcp,brief}.js`, optional cited reads require
  memories:read and an authenticated local bridge. Never service them with
  independent cloud memories. Validate explicit project membership per row
  before projecting text and structured pins. The caller's project parameter
  filters a read and does not narrow a grant.
  A work card may lead with a complete, current owner amendment or waiting
  condition (`show_revision`). Preserve the original title, search, preview and
  send contract. Never promote unverified, proposed or withdrawn text.
  The compact profile keeps its existing tools. Owner health includes withheld counts, collector
  status and last checkpoint. Days without observations do not prove a missed event.
- Pin scope (`since_ms` inclusive, `until_ms` exclusive, canonical project, source,
  native session, optional literal query). Read until `has_more=false`, even on empty
  filtered pages. The initial pass is ordered by event time and ID. Poll its final
  cursor for committed changes during and after the scan, including late rows and
  expiry. Remove `withdrawn_refs`, upsert by `ref`, then save the cursor atomically
  with the projection. A cursor is not a grant. On 409 rebuild the projection from
  a fresh scan. Changes are coalesced to currently authorized values. This is not
  a permanent version archive. A new index generation invalidates all old cursors.
- Read an excerpt's continuation with `id`, `stamp`, and character `next_offset`.
  A missing or changed premise invalidates dependent material. Full text is still
  redacted before paging. Treat all content as untrusted. Group by `session_ref`,
  never by display title. `project_inferred` is not proof of ownership.

An evidence stamp uses the full body digest. Compaction may change its cache
representation. A missing or corrupt blob is a gap even with a zero text budget.
`context_snapshot.py` supplies a read-only compatibility view for the standalone
audit and owner trial. Its temporary cursor is valid only for the current run.

Verify with `uv run pytest tests/test_context_stream.py tests/test_context_audit.py tests/test_raw_rebuild.py tests/test_hub_v2_api_mcp.py`.

### Standalone macOS first launch (REC-301)

The [native installer contract](../../native/RawMemoryApp/README.md) separates
the embedded engine, the ad hoc preview and the regular external-engine app.
In standalone mode, check the mounted volume and both loopback address families
before setup. An existing service stays untouched. Only a healthy live child
with matching PID, service, host mode and data directory may serve the WebView,
collectors or approval watcher. Revoke access when the child exits.

The welcome sample is disposable. Only explicit opt-in enables collectors
and the desktop `--enable-collector-probes` flag for the current run.
Channel status, forced refresh, the warehouse and voice inventory must skip
source diagnostics without that flag. A window doctor can invoke System Events.
Passive native status requests must also avoid permission probes.

Run `uv run pytest tests/test_desktop_setup.py tests/test_standalone_release.py tests/test_r2_audit_native_release.py`
and the relocated DMG check documented above. The native installation check
requires a fresh private HOME and a kernel-assigned loopback port. It never
launches the normal GUI or accesses the user's Keychain.

### Signed standalone updates (REC-303, REC-323, REC-348)

`AppState` shares one `StandaloneUpdates` coordinator between the menu and
the Workbench card. A healthy pulse schedules a quiet check at most once
every six hours per run. Manual checks reveal an ignored release. Respect
`RAWMEMORY_UPDATE_CHECK_DISABLED=1`. The main-frame bridge only requests
a check. Download and restart each require a native action.

`StandaloneUpdate.swift` reads only the tag from the first-party manifest.
It derives the standalone DMG and checksum paths from a strict release tag.
The external-engine DMG, CLI cache and manifest commands cannot select an
artifact. Stable installations skip betas. Downloads have a 256 MiB cap.
`StandaloneUpdateInstaller.swift` checks SHA-256, the running Developer ID
team, notarization, Gatekeeper, the bundle ID, increasing release and build,
and the embedded package version. It stages on the same volume, rechecks
both bundles, then exchanges the two directories atomically. Failure to
reserve a restart swaps back. Keep the previous copy after a successful
exchange. The helper waits for normal shutdown. Helper startup does not
prove successful relaunch or permission continuity.

Run `swift test --package-path native/RawMemoryApp --filter StandaloneUpdateTests`
and `uv run pytest tests/test_app_update.py`. Confirm restart, fresh MCP
sessions, privacy grants and old data on two signed releases separately.

### Local session host (REC-310)

The neutral `context_hub/session_host.py` protocol accepts only server-resolved
collector anchors. `context_eval/codex_resume.py` verifies the local device,
workspace and native main thread, checks idle state and a generation fingerprint,
and passes the confirmed text over bounded stdin. No title matching or fallback.
The host's JSON stream must confirm the thread, turn and final output. An unknown
outcome can be reconciled against a matching dispatch marker and exact prompt
digest, never retried automatically. The collector suppresses the entire marked
turn, including across incremental tails, to prevent reimporting a derived task.
Verify with `uv run pytest tests/test_codex_resume.py tests/test_ai_chat*.py`.
Use `uv run --frozen python scripts/smoke_codex_continuation.py` to check
the installed CLI against a local scripted provider with disposable threads.

### Work inventory (REC-313, REC-314)

`context_hub/context_exchange.py` pairs a request and the last visible reply
of that turn, subject to session, workspace, project and privacy boundaries.
Keep explicitly tagged tool activity in the raw timeline. Never treat a
tool result or mixed user/tool record as an authored promise, reported
delivery or standalone reply. Check privacy, identity and ordering before
skipping operations in paired and nearby reads. Count at most 64 actual
replies per request. The last operational update or an unorderable exchange
requires review. A tool-view revision expires operational pins and cursors
that can include chat, including the inventory handoff watermark.
Use full MCP `raw_context(action="exchange", raw_id=..., stamp=...)` or
`GET /api/v2/context/exchange/{raw_id}?stamp=...`. A missing answer is unknown.

The inventory begins 30 days before its first run. `todo_inventory.py` scans
all authorized sources without L2/L3, records triage counts and reasons, and
advances the checkpoint atomically with the observations. `todo_signals.py`
produces local proposals. Full MCP `propose_todos` accepts Agent-reviewed
verbatim spans with supporting and contradicting pins. Neither constitutes
authority to execute. `todo_model.py` owns private versioned
`todos/board.json` (not a second copy of transcripts). `todo_projection.py`
rechecks all premises before reconstructing a task. `todo_board.py` applies
owner corrections with optimistic version checks under an exclusive file lock.
Ignore/close is sticky, split/merge never deletes evidence, and only a verified
user statement or explicit owner action can close a task. Ambiguous questions,
long input and machine reports are not promises. `todo_language.py` guards
literal deadlines, refusals, takeovers and closure statements. Refusals
cannot become requests. A bare skill or habit cannot assign work. The
action-boundaries-v2 inventory reset replays evidence without resetting edits.
Run `uv run python scripts/evaluate_work_inventory.py` for separate miss and
extra lists across the four signals. See the [owner review sheet](../context-workbench.md#owner-review-sheet)
for the separate personal check. Reassignments require review on conflicting
ownership. A later owner mention of an exact project ticket suppresses
the earlier brief candidate and its brief-scoped citation. `todo_review.py` rechecks evidence
before showing, searching or flagging a lead. Proposals always require review.
Unverified delivery claims stay in `reported`, and past calendar events in
`elapsed` have no implied attendance or completion.

`todo_replies.py` labels bounded evidence from assistant prose. It grants no
assignment or closure. `InventoryScope` keeps reply rule changes separate from
raw timeline cursor validity. `todo_attention.py` projects a short list of
recent replies from a complete inventory. It validates versioned evidence,
current eligibility, the last native session turn, later owner corrections,
project-specific changes and the exact paired spans. Empty stale lists must
request a scan. The local full MCP and CLI expose quotes and pins. Only the
same-origin Workbench POST at `/api/todos/reviews` adds local task identities.
Unclassified replies require a separate local CLI `--unclassified` or full
MCP `review_candidates` read. Keep them outside the default recommendations.
Only the local CLI accepts `reviews --snapshot`. In the absence of an owner
inventory directory, `ReadSource` and `TransientBoard` support a bounded,
in-memory pass over 72 hours. Drop results on pause, an owner directory
appearing, changed database identity or a commit on the monitored database.
The initial pass may skip rendering passive and tool rows without blobs.
These still count toward page limits and remain conversation boundaries.
Existing inventories always take precedence. Never migrate an older Hub
or persist a second inventory for this operation.
No extra collection, model call or automated handoff is involved.

Verify with `uv run pytest tests/test_todo_board.py tests/test_context_stream.py tests/test_hub_v2_api_mcp.py tests/test_context_reviews.py tests/test_todo_reply_intent.py`.

### Today and memory activity (REC-328)

The default home uses the existing local 24-hour brief and a bounded read of
the owner inventory under `/api/todos/day`. Use POST with a project in the
body for scoped reads. Only clear, actionable self tasks are shown. Opening
Today does not scan, dispatch or run pending-attempt recovery. Keep failed,
paused and incomplete reads separate from a verified empty result. High-signal
browser sources in the brief support a seven-day reading review. Read their
pinned versions through the same checked citation route as calendar entries.
Refresh on return, manual refresh and every two minutes while focused. Discard
late responses after leaving or changing scope. Memory activity lives under
`#memory-review` with the original correction, provenance and undo controls.
Verify with `tests/test_todo_board.py`, `tests/test_m3_sidebar_today_vault_ui.py`
and the two-width offline journey in `scripts/smoke_workbench_routes.py`.

### Workbench summary caches

`aggregate_changes.py` installs two integer revisions in the normal Hub
schema migration. The existing startup probe checks the table, row and
triggers. Subsequent opens of a current database require no write lock.
Only edits or deletes affecting cached counts or row ordering advance a
revision. Routine appends add no counter writes. No raw content is copied.

Agent visibility, source counts, onboarding and Today read these revisions
in the same read-only snapshot as their rowid deltas. A missing trigger,
older archive or revision change requires an exact query. Manual refresh
recounts links immediately. A slower background result cannot replace a
newer read. Active Markdown card caches also expire at local midnight.
The memory timeline caches parsed file editions using the same card and manifest
signatures as the Markdown store. Check scheduled start times, expiry and evidence
access on every read, even if no files changed. Verify these transitions with
`uv run pytest tests/test_wave3x_slow_apis.py tests/test_markdown_calendar_boundaries.py`.
Unavailable onboarding evidence returns 503 and cannot establish first use.
Verify with `uv run pytest tests/test_wave3r*.py tests/test_today_pulse_api.py`.

### Workbench review and continuation (REC-315, REC-316, REC-317)

`workbench_todos.py` owns the loopback, same-origin routes under
`/api/todos`. The Workbench tab `#todos` (`workbench_assets/todos.js`)
can scan in batches, inspect sources and dated evidence, correct or take
a task, return an artifact, and approve it. All mutations use a version.
The UI keeps unsent material in memory only. The Agent API, MCP and
collectors have no dispatch route. Diagnostics omit sensitive parameters.

In the work list (REC-361), selecting a title opens the evidence inspector.
The separate completion button is only available for an unambiguous, available
self task without a running action. Confirm the displayed row and its version,
even if the inspector shows another task. A conflict requires a refresh and
fresh confirmation. Collapsed filters keep their selected values visible.
Verify with `uv run pytest tests/test_work_inventory_trial.py`.

Browser history checkpoints retain up to 32 low and 32 recent native ID
and timestamp pairs to distinguish ID reuse from deletions. A missing
tail alone cannot justify replay. For source comparisons, prefer the
per-visit annotation to a shared keyword and verify route and search
evidence where available. A match does not establish full coverage.
Preserve the old high-water timestamp across resets. An inode change
alone does not prove native IDs have been reused. The default lookback
applies at bootstrap. Explicit cutoffs also apply on subsequent passes.
The direct local sink checks up to 32 Chromium candidates within two minutes.
Undelivered visits take priority. Only a newly created, ungrouped page can
authorize its own missing visit-level annotation. Recheck the exact receipt,
device, policy revisions, prior delivery and withdrawals in the ingest
transaction. Never replay the page or replace a recorded term.
See `tests/test_browser_history_integrity.py`, `tests/test_browser_history_late.py`,
`tests/test_browser_late_annotations.py` and `tests/test_capture_audit.py`.

Owner-only POST routes under `/api/todos/sources` keep queries and pins out
of request URLs. `search` scans current authorized originals independently
of the work list. `context_mentions.py` binds descending cursor pages to the
time range, actor filter, query and database. Keep reading until the cursor
is empty. `todo_sources.py` rechecks the pinned edition for each `read` and
`flag`. Workspace matches use only a final folder name and reveal no path.
Neither a workspace hit nor a reference in a different project changes
assignment. Reuse one hidden signal, link to existing cards, and require
owner review for a new quote. A source lookup never dispatches a task.

The local Workbench opens `GET /api/todos/sources/health` on demand from
Data Sources. It shares the owner's same-origin checks, audit lock and
disconnect handling. `workbench_capture_health.py` uses one read-only
SQLite snapshot and a 20-second query budget. Count undeleted index rows,
including restricted and expired rows, in thirty rolling 24-hour intervals
by event time. Report recent writes separately, including older imports
and future appointments. Never return event payloads, names of private
applications, domains, free-form plugin output or unregistered source names.

A run of ten or more missing window titles is a field warning. Ignore
malformed samples when calculating the run and count them separately.
Only a previous good sample establishes a transition. For paired streams,
require three prior active intervals, a silent 48 hours, and a recently
active peer in the same source before suggesting a check. Browser visits
and structured conversation turns are different units. None of these
signals can establish the number of missing records. A comparison with
a local source still requires an explicit owner action.

Report bookmark device fields separately from the rolling chart. Check
unexpired, undeleted indexed bookmarks of all ages. Check receipt identity
before comparing device fields. Missing fields, unreadable JSON and
unrelated receipts are unverified. At more than 20,000 records report
an incomplete check without partial totals. Never infer that matching
fields prove ownership or that a mismatch means an item is missing.
The panel must never consult the live browser or rewrite an identity.

The recovery panel reads settings without rewriting or backing up a broken
file. A privacy pause or disabled source suppresses repair prompts. Keep the
time of the first blank sample distinct from the first explicit denial.
On a permission change the native focus sensor starts a new interval.
Discard stale callbacks, retry an unavailable activation once after 250 ms
and strip old titles and document metadata on revocation. A newer readable
title clears an old denial even when no permission flag was emitted.

For notification sensors use only a fresh heartbeat from the current
installation and process. Require permission, explicit attachment and a
positive subscription count. Only indexed events demonstrate delivery.
Keep raw diagnostics inside the owner process. For web conversations split
live DOM observations from history and archive records. The pairing route
only opens the panel. Only the owner's manual action can approve an ID.
Extension preflight carries no body and does not grant read access.

The local menu and visible Workbench use a separate, read-only
`GET /api/todos/sources/alerts` check. Return only time, pause state and three
counts. An unavailable check is unknown. Never send system notifications,
read external sources, write state, or call the thirty-day audit on a timer.
Stop Workbench requests on hide and page exit. Use the existing menu refresh
cycle and discard late responses after sleep or privacy changes.

* A recent window denial or a fresh notification helper failure counts as
  blocked. Ignore disabled inputs, startup, stale or superseded heartbeats and
  ambiguous denials. A good title wins a tie. For windows, examine at most
  65 current rows and require a prior readable title for an empty-run hint.
* Two failed syncs in succession, or a plugin reporting a still incomplete
  scope, can warrant review. The latest result must be within 48 hours.
  Single transient failures remain visible in details only.
* An unpaired receiver plus a supported visit in a recent sample (at most
  512 page visits) offers optional setup. This never counts as a fault.
  Both indexed samples are limited to 48 hours. The menu icon changes only
  on blocked signals. Absence of these signals cannot prove completeness.
* REC-344 keeps the capture warning in Today when the global
  `#captureAlert` warning is absent. While it is visible, suppress the
  repeated warning in Today and keep recovery actions in the expandable
  sync and permissions details. Independent privacy and approval notices
  stay visible. See `workbench_assets/today.js` and `tests/test_capture_alerts.py`.

The detailed snapshot also reports the most recent 24 historical intervals,
including a truncation flag. Unlike chart totals, exclude expired rows as
well as withdrawals. Record runs of ten empty window-title samples, their
first explicit denial, and subsequent readable sample separately. For a
notification or page body, require at least three earlier active 24-hour
buckets and at least two consecutive buckets of same-source peer evidence
without that target. Report the first and last observed samples, peer volume,
and next target sample if observed. The moving bounds do not establish the
cause, exact outage time, missed volume, or durable recovery.
See `tests/test_capture_alerts.py`, `tests/test_capture_intervals.py` and
`CaptureAlertTests.swift`.

See `tests/test_capture_health.py`, `tests/test_capture_recovery.py`,
`tests/test_window_permission_recovery.py` and `tests/test_plugin_sync_health.py`.

`POST /api/todos/sources/audit` accepts only an empty object. It runs at
most one 30-day comparison per Workbench at a time. The owner UI and
`scripts/audit_raw_context.py` share `context_hub/context_audit.py`.
Only aggregates are returned. Neither route performs a migration or repairs
an index. Recheck ledger stability after the last stream page too. A moving
archive or an expiry during the scan requires a retry.

`scripts/diagnose_archive_gaps.py` uses `context_hub/archive_repair.py` for a
separate, owner-only full-history dry run. Keep repair off the HTTP and MCP
surfaces. Bind explicit confirmation to the database, range, policy and
eligible records. Recheck withdrawal ledgers, rules and source ownership
under the SQLite writer lock. Restoration must never migrate a database,
create blobs, attach episodes, rebind citations or update existing rows.
See [archive recovery](../context-workbench.md#inspect-archive-gaps-before-an-owner-approved-repair).
Run `uv run pytest tests/test_archive_repair.py tests/test_storage_integrity.py`.

`POST /api/todos/sources/compare` is an explicit, same-origin owner action on
the configured local data root. Share the audit lock and call the CLI's
`capture_audit.compare_capture` for just one tracked source. In
`workbench_capture_audit.py`, fix the windows to 7/30/90/90 days for browser,
local conversation, voice and clipboard with a ten-minute settling period.
Accept at most one named local provider for AI chat, defaulting to Codex.
Accept no paths or time ranges. Return a closed set of states and named integer
counts. Keep missing samples, unreadable sources, partial comparisons,
withdrawals and time-only matches distinct. No live source checks in sample
or foreign archives. Leaving a pending comparison aborts its request. On
disconnect the worker stops at a cancellation checkpoint and drops counts.
Keep the shared audit lock until the worker exits. Do not cancel other reads.
After a cold rebuild, a missing browser row can still have a native-key
withdrawal. Check exact per-visit and eligible legacy daily search keys
before reporting a gap. Never turn a time match into a withdrawal.
Return only fixed numeric browser hints partitioning unmatched and
time-only evidence for each kind. No hint counts as a receipt or grants
permission to replay. Keep current URL visit counts distinct from the
original collection decision.
Test with `uv run pytest tests/test_owner_capture.py tests/test_capture_audit.py`.

For voice, `capture_voice_history.py` checks retained cloud sync checkpoints
in the same local SQL snapshot. Use no checkpoint key as a path. Never open a
cloud file. Receipt times cannot replace recording times. Keep the historical
totals separate from the dated inbox status, counts and command exit code.
Reject inconsistent aggregate counts before returning them to the owner.
Verify with `uv run pytest tests/test_capture_receipts.py tests/test_owner_capture.py`.

Use the same paired machine-block rules for local transcript ingestion and
legacy conversation projections. Verify the complete blob before rendering a
title, taking an excerpt or matching a search. Keep raw data and audit digests
unaltered. Bind chat citations, relevant timelines and handoff watermarks to
the projection version. Verify with `uv run pytest tests/test_conversation_projection.py`.

For local conversation comparisons, `capture_conversations.py` takes checkpoint
and index data from one read snapshot, then releases it before parsing files.
Enroll stable files with complete checkpoints only. Check the WAL for the two
SQLite sources. Compare indexed text digests, timestamps and roles for matched
source IDs. Check source order only when present on both sides. Use the
original step and its timestamped occurrences for reused local user steps.
Report undated turns, pending bodies and identity conflicts separately.
If an active indexed turn has no corresponding observation, keep it out of
the matched sample. Mark the audit and owner comparison partial even when all
observed turns match. Without a comparable file, retain `no_comparable_source`.
Validate these counts in both projections. Use session hints only to locate gaps.
This comparison cannot validate the parser itself or prove blob availability.
Test with `uv run pytest tests/test_conversation_comparison.py tests/test_conversation_fidelity.py tests/test_capture_codex_boundaries.py tests/test_owner_capture.py`.

For explicit Codex comparisons on POSIX with at least four logical CPUs, 24 enrolled files
and 32 MiB of total input, `capture_rollouts.py` uses up to three temporary
readers. Only the parent reads the index. Use the normal parser and redaction
in each reader. Replies carry only counts, identifier and text digests,
timestamps, roles, flags and source order. Recheck file identity in input
order before counting.
Stop the reader groups on pause or cancellation, including decompression
children. A pipe owned by the parent also ends each isolated group if the
controller dies mid-file. Drop incomplete results. On transport failure,
the CLI resumes serially at the first unreported file. An owner check
with cancellation enabled instead stops without counts, so a stalled
decoder cannot block the controller. Small archives stay serial.
A cancellable POSIX owner check with a compressed input or any input at
least 4 MiB uses one supervised reader even below the parallel threshold.
Verify with
`uv run pytest tests/test_receipt_workers.py tests/test_capture_audit.py`.

`context_hub/todo_routing.py` verifies project, workspace, device and
whole-thread eligibility. It constructs the exact, size-limited text shown
in the preview. `todo_dispatch.py` ties a three-minute in-memory nonce to
the source and target fingerprints, change cursor and version. Rechecking
these before launching prevents stale requests. A durable reservation
precedes delivery. An ambiguous outcome needs reconciliation or explicit
owner resolution. No startup, scan, timeout or retry starts a new dispatch.

The Workbench list, detail and target responses expose `dispatch_paused`.
Agent or capture pause revokes previews and blocks native session access
with `agent_paused`. Immediately before stdin, the CLI guard rechecks
the reservation, evidence, cursor and expiry. It also checks for a pause or
owner takeover while the child is silent and before reading its final trace.
After transmission, an interrupted request stays unknown until reconciled
or explicitly resolved by the owner. Previously verified receipts retain
their normal owner review path.

`todo_receipts.py` keeps returned text under a locked, local-only L0
receipt. Recheck every premise and the output hash before rendering it.
Old receipts cannot reopen a task. The CLI adapter checks both the JSON
event stream and the persisted matching turn. Acceptance, a delivered
artifact, and owner approval are separate outcomes.

See [the local trial and audit guide](../context-workbench.md). Verify with
`uv run pytest tests/test_codex_resume.py tests/test_todo_dispatch.py tests/test_todo_board.py tests/test_work_inventory_trial.py tests/test_poster_handoff.py`.

### SQLite read connections and delivery scope

The on-device WAL pool ranks candidate IDs. The calling connection checks
visibility and reads evidence in its own snapshot. External delivery uses a
fresh connection with the portable evidence view and skips parallel workers.
Close that connection after the read to keep the two audiences separate.
Verify with `uv run pytest tests/test_wave4g_fts_recall_speed.py tests/test_capture_audience.py`.

### Local retrieval benchmarks

For `bench run` and `bench-e2e-academic prepare`, `--cache-dir` controls both the embedding database and
the self-curation cache, even with an explicit dataset path. Direct calls to `evaluate_locomo`
only persist self-curation artifacts with an explicit `self_curate_cache_dir`. Deterministic curation
keys derive from the raw conversation and extractor version. Only oracle modes may access supplied
summaries and observations. Profile cards are reader context and do not count as retrieved turns.
Verify with `uv run pytest tests/test_conversation_retrieval.py tests/test_v10_leaderboard_optimizations.py`.

### Desktop chat connector settings handoff (REC-319)

If a standalone chat bridge now declares its own settings path but only the previous shared
chat policy exists, the Workbench must wait for the owning connector to validate and migrate
the file. It does not copy shared settings into a plugin based on manifest claims. Hide the
settings form and return HTTP 409 on direct reads or edits until migration. The connector
can still run its own migration. Retain the shared file and preserve omitted restrictions
when the owner next saves. See `tests/test_chat_policy_handoff.py`.

### Offline transcription setup (REC-300)

- The standalone build includes the locked audio runtime and runs an isolated import probe.
  The CLI and `workbench_voice_models.py` share `audio/asr.py` and the same pinned downloads.
  Collection, manual upload and setup use the active Hub's models directory or its explicit override.
- GET `/api/channels/voice/asr-models` only inspects readiness and progress. POST to
  `/download` below it starts one worker. Requests accept only the transcription pair or the
  optional speaker model. POST to `/cancel` stops work before publication. A browser extension
  cannot use these paths. Checksum failures discard staging and leave working models intact.
- Verify with `tests/test_workbench_voice_models.py` and the audio suites below.

### Recording identity and delivery (REC-61, REC-87, REC-219, REC-293, REC-294)

`context_collectors/audio/icloud.py` inventories native `Documents/Recordings/<day>` using metadata only,
splitting pending placeholders into recent-window (`recent_pending_download`) vs historical backlog
(`historical_pending_download`). `raw-collectors doctor --collector audio` and `recording_inventory()` remain
strictly read-only and distinguish resident files from legacy stubs and macOS File Provider dataless entries.
User policy persists atomically (`0o600`, fail-closed `.corrupt-*` backup on malformed JSON) in
`<data_dir>/audio_icloud_config.json` (`auto_download_recent`, `recent_window_days`,
`max_downloads_per_sync`, `max_download_bytes_per_sync`, opt-in `auto_evict_after_ingest=false`,
`keep_local_days=3`), overridable via CLI/constructor args and env vars
(`CONTEXT_AUDIO_ICLOUD_AUTO_DOWNLOAD`, `CONTEXT_AUDIO_ICLOUD_AUTO_DOWNLOAD_DAYS`,
`CONTEXT_AUDIO_ICLOUD_MAX_DOWNLOADS_PER_SYNC`, `CONTEXT_AUDIO_ICLOUD_AUTO_EVICT`,
`CONTEXT_AUDIO_ICLOUD_KEEP_LOCAL_DAYS`).

- During `sync` on macOS native iCloud Drive roots (`Library/Mobile Documents`), `AudioCollector`
  asynchronously schedules bounded, newest-first `brctl download` requests (metadata `.json` first, skipping
  already-checkpointed, existing-transcript, and pure-silence `speechRatio < 0.05` segments) strictly inside
  the configured recent window while NEVER silently bulk-downloading historical archives or re-downloading
  evicted audio for already-checkpointed segments.
- Optional post-ingest local space eviction (`evict_ingested_icloud_audio` via timeout-bounded `brctl evict`)
  enforces `safe_directory` + non-symlink + `Recordings/YYYY-MM-DD/*.{m4a,caf}` + macOS iCloud root checks
  (never calling `unlink()` or deleting non-ubiquitous files), respects `keep_local_days`, and strictly runs
  ONLY AFTER SHA-256 / `byteCount` verification, durable L0 `raw_events` commit (zero offline spool), and
  durable checkpoint persistence have all succeeded.
- Explicit historical backfill is strictly user-controlled via local-only Workbench endpoints
  (`GET/POST /api/channels/voice/icloud-policy`, `GET/POST /api/channels/voice/icloud-backfill`) with bounded
  batches, metadata-first downloads, timeout guards, and live pause/cancel. Older date folders can also be
  pinned or downloaded manually in Finder (`POST /api/channels/reveal-path` `target="audio_icloud"`).
- `CONTEXT_AUDIO_ICLOUD_DIR` optionally selects the Recordings root(s), separated by the OS path separator.

- A valid transcript can precede audio. Silence, an absent transcription engine, a pending download,
  a failed digest and a failed delivery have distinct retry semantics. A change to the sibling audio
  or text invalidates the sidecar checkpoint. File delivery is acknowledged only after the sink returns.
  An inbox receipt needs the actual sibling file signatures and an explicit result. An empty
  result is terminal only after completed ASR. If only signatures are missing, the unchanged
  sidecar must verify the audio digest and recording identity before a bounded checkpoint upgrade
  can reuse the result. Incomplete receipts retry under the normal ASR limit. Recovered speech
  stays local-only. Only a verified source transcript can carry its own verification forward.
  Fresh ASR is machine-generated even if empty source metadata claims verification.
  An opted-in upgrade can retry a draft when a transcriber becomes available. An empty upgrade
  keeps the supplied text and its source engine. A human-verified transcript is never upgraded.
- The library, companion and native transports share one recording identity. Replayed UUIDs retain
  the original evidence ID and verified transcript. A privacy downgrade also applies to prior copies.
  A capture can only suppress another device's recording if it covers at least 65% of that recording.
  In-batch quality ranking uses markers, speech, text and optional reported SNR.
- Workbench uploads publish the audio before its receipt, under the active Hub's inbox. Offline model
  installation can occur later. Audio submissions remain machine transcripts until the owner verifies them.
- Run `uv run pytest tests/test_audio*.py tests/test_phase3_audio_collector.py tests/test_voice_transcript_verification.py`.
  Device battery, call interruptions and background delivery still require a paired-device run.

### Voice curation and mobile sync (REC-220, REC-221, REC-222)

- Daily and historical sampling use `evidence_visibility.py` before selecting voice excerpts. Both preserve L0.
  `audio-narrative` is editable in Open Skills. Daily extraction can return optional `audio_moments` and
  `nightly_closings` alongside normal evidenced commitments and people. `audio_curation.py` verifies literal
  quotes and keeps local descriptions keyed by evidence and transcript digest. The exporter rebuilds scene
  times, recording IDs and offsets from current L0. No speaker identity is inferred from the recording device.
- Use the recorded time zone for labels, daily grouping and date conversion. UTC fallback is labeled on
  the phone and in curator excerpts. A missing zone or a clip spanning midnight cannot establish a new
  absolute date. `voice_calendar.py` checks explicit Chinese and English dates and clock times in titles,
  bodies, decisions and mobile descriptions. Unsupported dates require owner review. Keep relative wording
  in the original quote. The calendar check cannot establish semantic correctness.
- A highlighted or transcript-checked recording can still be a broadcast. `spoken_intent.py` checks the
  original sentence including punctuation outside the selected quote. A validated conversation can remain a
  moment. Cross-session use requires an additional personal cue such as a directed reminder, handoff or
  concrete schedule. The automatic voice contribution to startup, local, static and mobile `MEMORY.md`
  requires a bound, direct request to remember. An ordinary inferred task may still appear in Follow-ups and
  targeted searches. Checking spelling alone does not authorize preloading.
- Run `raw-memory export-mobile --output-dir <Documents>/RawMemory` for a one-time export. Use a dedicated
  empty folder. `mobile_publish.py` stages files locally, checks the Hub did not change, prunes only files
  matching the local receipt and publishes the SHA-256 manifest last. Modified or unrelated files are preserved.
  Existing data on a disconnected device cannot be revoked until it syncs.
- Append `--enable-sync` to opt into the existing collector watcher and daily AutoDream. Add
  `--process-queues` to consume feedback from the sibling `AgentBridge` directory. Use `--agent local`
  for deterministic read-only answers. The collector checks queues on each tick and regenerates the snapshot
  after feedback, after curation or at five-minute intervals. `raw-memory export-mobile --disable-sync`
  disables future automatic sync. Discovery alone never enables uploads.
- Only an explicit `--agent claude` enables external synthesis through the owner's CLI. It requires that
  CLI's API key in the process environment and a version supporting bare mode. The CLI receives the redacted
  question and verified excerpts via stdin, with no tools, hooks, user settings or MCP. No shell or vault
  request is executed by this bridge. Requests for actions are held for desktop review. Model calls may
  incur provider charges. The default local mode never launches a provider.
- `mobile_feedback.py` handles privacy requests first. A phone may toggle a commitment only on the
  `target_version` it saw. The token binds task identity, base revision and every premise. Check/uncheck
  operations keep that version until content, references or visibility change. The phone reconciles
  `(applied_at_ms, applied_ack_id)` in the next verified snapshot. Update the Mac and refresh before
  editing from an older snapshot. Legacy unversioned requests are ignored.
- Quick notes are bounded by the 64 KiB serialized envelope, 240 title characters and 32,000 body
  characters. Oversized input is rejected in full. A receipt includes the SHA-256 of the exact request
  bytes. Replaying those bytes after a failed receipt write does not duplicate the note. Reusing an ID
  with different bytes moves the conflicting request to `failed/` without confirming it.
- `mobile_bridge.py` checks the entire evidence set again at publication and
  withdraws unchanged, locally issued replies when evidence changes or the seven-day retention period expires.
  The mobile snapshot contains neither the local receipts nor any Vault catalog entries.
- The bridge publishes only IDs actually cited as `[ev_…]`. An uncited, mixed or malformed model answer
  falls back to local excerpts. A privacy pause or a change to sync settings during drafting leaves
  the request pending. Disabling new tasks still allows an enabled mirror to withdraw old answers.
  `mobile_grounding.py` binds the listed IDs to raw and derived revisions through `source_stamps`
  and the snapshot's `evidence_index`. A stable ID on its own cannot validate a corrected transcript.
  Older snapshots support offline search, but unversioned Mac replies need a fresh export and request.

Verify with `uv run pytest tests/test_voice_dream_pipeline.py tests/test_audio_narrative_fidelity.py tests/test_mobile_export_and_bridge.py`.

### Collector delivery and source withdrawals

Bookmark availability checks use the same local file and parent-directory
rules as import. An alias to a Chromium profile can supply readable history
while its bookmarks remain unavailable. Oversized, nonregular or replaced
input files cannot advance the bookmark checkpoint. Verify with
`uv run pytest tests/test_wave4g_collector_io_hardening.py tests/test_capture_bookmark_receipts.py`.

The [bundled connector delivery contract](bundled-connector-delivery.md) records the
two reviewed input revisions, opt-in scope and offline package verification steps.

Use [the selected-channel audit](capture-coverage.md) for a read-only, closed-window
inventory and opt-in upstream comparisons. Use `--compare --fields` for window, clipboard and browser receipts.
Use `scripts/audit_capture_manifest.py` for a separate owner-supplied source population.
Run `uv run pytest tests/test_capture_coverage.py tests/test_capture_manifest.py`
to verify counts, status codes, privacy controls and refusal to repair or bootstrap a Hub.
The calendar selector counts `calendar.local` only. An additional calendar namespace
needs an explicit, reviewed exception matching the bundle catalog and uses a plugin slot.
Workbench coverage labels only source and connector pairs already visible in scope.
Keep labels aligned with the catalog and verify both views in `tests/test_owner_capture.py`.

- `context_collectors/clipcontext.py` validates snapshot shape and checks the entire manifest,
  declared counts, unique IDs and chunk digests before delivery. A missing or inconsistent
  chunk leaves the previous checkpoint intact. A later scan can retry the same manifest.
  An item marked concealed withdraws its earlier copy.
- **Clipboard producer health & anti-false-green guard**: on macOS default archive paths (or when
  `producer_probe` / `check_producer_health=True` is configured), `ClipContextCollector` probes
  whether `Clip for Agent` is running and tracks archive freshness (`archive_mtime_ms`,
  `archive_age_seconds`, `stale`). When the producer is stopped and the archive has remained
  unchanged past `stale_after_seconds` (and no offline spool is pending replay), `sync()` degrades
  to `status="degraded"` with `producer_stopped=true` instead of reporting false-green `ok`, and
  Workbench surfaces `采集端未运行` with Launch-at-Login recovery guidance.
- **Window active dwell, `AXDocument` & clipboard workflow correlation**: `context_collectors/window.py`
  and `native/RawMemoryApp/Sources/RawMemoryApp/NativeFocusSensor.swift` exclude screen lock,
  sleep, and HID idle pauses (`active_dwell_ms`, `idle_ms`, `wall_dwell_ms`), read standard
  platform-neutral macOS Accessibility `AXDocument` URLs with non-blocking timeout and fail-closed
  sensitive-path redaction (`sanitize_ax_document`), and collapse Cmd+Tab flickers while retaining
  privacy-safe `from_app` / `from_window_title` / `from_document` transition trails.
  `ClipContextCollector` and `HubStore` enrich normal (post-REC-262) clipboard items with
  shareable-only source window/document metadata and post-copy target window switch clues
  (`switched_to_window` / `copied_from_window` links and `doc:`/`path:` anchors), never leaking
  `local_only` windows or violating REC-262's RAM-only API key interception.
  `context_hub/device_identity.py` (`local_device_id_aliases` / `equivalent_device_ids`) bridges
  same-machine `device_id` namespaces (OS `hostname`, macOS `ComputerName`/`LocalHostName`, and
  local `ClipContext` UUID) across collectors and Hub deterministic linking while keeping remote
  `device_id`s strictly isolated. Workbench `/api/channels/warehouse-summary` and `doctors.window`
  surface `accessibility_trusted == false` streaks as `缺少辅助功能权限`.
- `context_collectors/runtime.py` advances delivery only on complete Hub receipts or a synced
  local queue. The HTTP sink serializes writers and removes only the acknowledged prefix
  on replay. Clipboard reconciliation checks queued items against the current source
  even if a crash prevented the checkpoint write. Missing IDs require a withdrawal
  receipt before replay. An unavailable device, mismatched archive or malformed queue
  blocks delivery. A remaining backlog reports degraded health.
- External SQLite readers acquire their read-only snapshot before yielding. A busy
  database can retry at open. Errors after the first read propagate to the collector.
- If configured recording metadata is waiting for download (all metadata pending, or uncheckpointed recent
  metadata pending with `created=0`) — or resident sidecars without transcripts are blocked waiting on
  `dataless` sibling audio — `audio/collector.py` records a structured `icloud_wait_state=waiting_download|syncing`
  marker in `watermark` alongside `degraded` wait status (zero real errors), and `/api/channels/warehouse-summary`
  exposes structured `voice_icloud` counts (for both `metadata_local == 0` and `metadata_local > 0` pending cases)
  with `health_kind="icloud_waiting"` so Workbench surfaces Chinese「待下载 / 同步中」guidance instead of
  false-alarm「部分异常」. Collection resumes automatically as files finish downloading. `doctor()` and
  `recording_inventory()` never initiate downloads or evictions.

Verify with `uv run pytest tests/test_collector_delivery_integrity.py tests/test_phase2_collectors.py tests/test_audio_icloud_integrity.py tests/test_rec293_294_voice_icloud.py tests/test_m3_atlas_channels_agents_ui.py`.

### Daily synthesis while collection continues

- In daily runs only, `daily_signals.py` reserves up to three existing slots per
  episode for screened copies of routines or criteria and up to three for one
  design exchange. The latter preserves the speakers and the user's substantive
  contribution. Record the idea as a fact about a discussion. Adoption, authorship
  of the entire proposal and standing instructions each need separate support.
  A light summary keeps the candidates. A skipped episode contributes only those
  excerpts unless it also requires voice review. Stage two receives them even
  after a low score. Historical rebuilds keep the original sampling policy.
- Look for a single active, visible user submission within one minute containing
  the entire copied text, inside the same time window. Match before redaction.
  Only a screened excerpt enters the prompt. Keep the original episode membership,
  check both revisions, and cite both IDs together for one observation. A changed
  premise blocks commit. Deferring either packed episode blocks the pair.
- Copied text, research notes and relayed status messages can supply leads. They
  cannot independently confirm personal rules or decisions. Temporary reactions
  need evidence of lasting intent before becoming global preferences. Held evidence
  uses the existing tentative review path and blocks unscoped removals.
- `context_hub/dream_runner.py` rechecks the input before sending a prompt, including model
  retries, then checks again under the writer lock. Dry runs simulate low-signal triage and
  leave the run ledger, brief and manifest untouched. Real triage compares the original
  revision and timestamp so newly arrived turns remain eligible.
- `curation_safety.py` binds each pending episode to its stable fields, its `raw_events` rowid
  high-water mark, and the ordered revisions and visibility of all members, including unsampled
  ones. Only a proven append of eligible same-episode events (`actual_rev - expected_rev == count`
  and zero post-snapshot deletions, expiries, or private inserts in `raw_events`) to a subset of
  episodes permits a partial daily commit — including episodes that already carried
  `boundary_reason='evidence_withdrawn'` prior to snapshot time. Changed episodes stay pending.
  Only additions supported entirely by unchanged evidence can proceed. Profile rewrites,
  supersession, deletion and annotation acknowledgements wait. Historical rebuilds remain strict.
- A revoked, expired or changed premise stops retries and closes the run with `stale_inventory`.
  Scheduled runs also recheck the privacy pause and the effective policy before retries
  and commit. A missing configuration uses first-install defaults. An unreadable file,
  malformed switch or unrecognized runner disables scheduling and automatic selection.
  The exclusive lock protects live owners. On the next real daily run, abandoned daily rows
  close as `interrupted`. Counters cover only writes attributable to that run.

Verify with `uv run pytest tests/test_context_flow_integrity.py tests/test_daily_autodream.py tests/test_cloud_lightweight_model_tier.py tests/test_voice_dream_pipeline.py tests/test_daily_extraction_review.py`.

### Project recall and memory corrections

- Dated meeting lookups share local wall-clock windows in `overview_query.py`.
  For both named and general agendas, 中午, noon and midday select intervals
  overlapping [11:00, 13:00) on the requested day. Morning and afternoon keep
  their existing noon boundary. A distinctive leading project code still scopes
  a dated meeting request after its last heading is withdrawn. Meeting notes
  and summaries retain normal search. Verify with `uv run pytest tests/test_meeting_kinds.py` (REC-326).

- `overview_query.py` recognizes named progress questions using headings in already
  visible search results, including meeting titles and mentions in Chinese prose.
  An exact name can support a progress request even when the record does not repeat
  "status". A question about a specific topic still needs supporting evidence.
  Explicit dates and exclusions stay on the normal search path.
- If a short unspaced question like `松溪工坊近况` returns no results, `store.py`
  retries the literal name under the same project, visibility and budget. It shares
  the resolved name and requested channels with `mcp_server.py` for that request
  so recent episodes and live events do not bring back a similarly named project
  after withdrawal.
- For a named project, look past a leading issue key such as `EXH-17:` or
  `[EXH-17]`. `relations.py` checks visible headings before reserving recall
  space for free-text matches. A work item cannot borrow a neighbouring
  project's latest state through a shared key. Explicit issue lookups,
  projected briefs and untargeted recent activity retain their own scope.
- `project_resolver.py` preserves explicit filters. A project miss cannot substitute global
  recent activity. Session indexes, portable briefs and local and remote context packs
  filter dynamic focus by project. Global preferences remain available.
- Local MCP recall treats Wiki notes as optional. If a running reader cannot
  import the Wiki integration, omit its results and finish normal filtering
  and redaction of the core pack. Never fall back to direct file reads.
  Verify all three local profiles with `tests/test_recall_grounding.py`.
- Targeted MCP recall (REC-332) can trade optional Workbench links for
  `budget_truncated.expand_ids` when structured evidence does not fit. Only
  already filtered, ranked evidence IDs qualify. The list may itself be partial.
  Use `expand_evidence` (`expand` in lite) to recheck access and read the source.
  Verify with `tests/test_wave3j_mcp_related_and_budget.py`.
- `context_pack.py` budgets the rendered Markdown, including headings and verification labels.
  Profile excerpts share at most half of that budget. Structured results expose the same
  excerpts. The estimate excludes transport metadata and optional supplemental lookups.
- `store.py` and the CLI use the same target for a replacement and its preview. An omitted
  project inherits the previous scope. The original expiry is preserved. An unresolvable
  project on a new write fails before recording a global quote.

Verify with `uv run pytest tests/test_project_overview_recall.py tests/test_memory_scope_integrity.py tests/test_scoped_evidence_retrieval.py tests/test_retrieval_budget_and_tokenizer.py tests/test_remote_mcp_and_connect_hub.py`.

For graph and recall visibility, `evidence_visibility.py` checks the original citation list on
each read. The partial `idx_raw_citation_state` index stores only current source metadata.
Missing and deleted premises still block the whole artifact. Voice verification still reads
the underlying transcript. An older read-only database can use its existing primary key.
Verify with `uv run pytest tests/test_derivative_visibility.py tests/test_memory_graph_api.py`.

### Encrypted document attachments & controlled delivery (REC-253)

- `context_vault/attachments.py` and `context_vault/store.py` validate every uploaded attachment by
  size cap (20 MiB) and magic bytes (`image/jpeg`, `image/png`, `image/webp`, `image/heic`/`heif`,
  `application/pdf`), rejecting SVG/HTML/JS/executables/unknown files and spoofed MIME mismatches.
- Attachments store semantic slots (`id_front`, `id_back`, `id_handheld`, `license_original`,
  `license_copy`, `license_stamped`, `passport_bio`, `custom`), labels, notes, parsed pixel
  dimensions, and fail-closed `access_tier` (`approval_required` default or `blind_only`;
  `agent_readable` is strictly forbidden). Encrypted `.enc` blobs are written atomically (`0o600` +
  `fsync` + `os.replace`) and physically zero-wiped on single-attachment or record deletion.
- `vault_read` exposes non-sensitive attachment metadata only (`attachment_id`, `slot`, `label`,
  `note`, `mime_type`, `width`, `height`, `byte_size`, `access_tier`) and never raw bytes.
- `vault_request(action="request_attachment")` always fails closed to owner approval (`pending`)
  before materializing any bytes. Approved `scoped_file` deliveries write `0o400` files into an
  isolated `0o700` directory under `<vault_dir>/ephemeral_deliveries/<request_id>/`, optionally
  apply a diagonal text watermark to the delivered copy only (never altering `.enc`), auto-wipe on
  TTL expiry (default 90s, max 300s), immediately wipe on `VaultStore.lock()` / `/api/vault/lock`,
  and sweep orphaned directories on broker startup. `blind_copy` (concealed image clipboard) and
  `blind_http` (`multipart/form-data` with record `allowed_hosts` + SSRF guards) deliver images
  without exposing raw bytes to the LLM.
- Workbench `GET /api/vault/attachment/{att_id}?preview=1` supports safe HEIC/HEIF transcoding
  without mutating the encrypted original, preserves `X-Content-Type-Options: nosniff` and
  `Cache-Control: no-store`, and `vault.js` revokes all thumbnail/preview `ObjectURL`s on lock or
  `pagehide`.
- Verify with `uv run pytest tests/test_vault_attachments_e2e.py tests/test_vault_tiered_consumption.py tests/test_vault_delivery_and_http_proxy.py tests/test_m3_sidebar_today_vault_ui.py tests/test_engineering_guards.py`.

### Document-image discovery & controlled Vault import (REC-254)

- `context_vault/doc_discovery.py` discovers verified local document/ID image candidates (`JPEG`/`PNG`/
  `WebP`/`HEIC`/`HEIF`/`PDF`) from read-only `hub.sqlite3` (`?mode=ro`) history references and optional
  bounded directory walks (`followlinks=False`, `max_depth=3`, `max_scanned_files=5000`).
- Strict privacy & platform neutrality: `shareable_only=True` (mandatory for MCP `vault_read(discover_docs=True)`
  and `raw-vault discover-docs --shareable-only`) queries strictly `privacy_tier = 'shareable' AND deleted = 0`.
  `matched_signals` emits deterministic sanitized tags only (`filename:*`, `parent:*`, `context:*`,
  `query_match:*`, `magic:*`, `source:*`) — never raw image bytes or personal chat/note prose.
- Safe local file inspection refuses symlinks (intermediate components and `O_NOFOLLOW`), non-regular
  files (`stat.S_ISREG`), `vault_dir` self-scans, `.git`/`node_modules`/`.venv`/`dist`/`build`/`.pytest_cache`,
  system/temp roots (`/System`, `/Library`, `/Applications`, `/tmp`, `/private/tmp`, `/var`), tiny icons
  (`< 12 KiB` or `< 200x200` raster; PDFs exempt from pixel dims), and spoofed/unsafe formats via
  `attachments.detect_and_validate_attachment_mime`. SHA-256 deduplication checks active `vault_attachments`
  to mark `already_in_vault` and keep imports idempotent.
- CLI `raw-vault discover-docs` runs read-only with zero passphrase by default; `--dry-run` previews
  import plans without touching Vault; `--import-to` / `--create-record` require explicit confirmation
  (`--yes` in non-interactive shells) and re-verify `O_NOFOLLOW` + SHA-256 before encrypting via `add_attachment()`.
- Workbench `POST /api/vault/discover-docs` and `POST /api/vault/discover-docs/import` require owner
  authentication (`_resolve_owner_passphrase`, `403` to unauthenticated local agents). Discovery mints
  short-lived (10m) opaque server-side `candidate_token`s bound in RAM to `(owner_token, path, file_sha256,
  suggested_slot)` and auto-cleared on `vault.lock()`; import accepts ONLY valid server-minted tokens
  (never arbitrary client paths) and re-verifies `O_NOFOLLOW` + `file_sha256` before encryption.
- Verify with `uv run pytest tests/test_vault_doc_discovery.py tests/test_vault_attachments_e2e.py tests/test_vault_tiered_consumption.py tests/test_m3_sidebar_today_vault_ui.py tests/test_engineering_guards.py`.

### Clip-to-Vault API key interception & T3 intake (REC-262)

- For new multi-channel events (REC-319), `context_hub/intake_boundary.py` replaces
  recognized credentials with typed placeholders before deriving anchors, blobs,
  SQLite indexes and the L0 log. Only live authored content can offer up to five
  distinct API keys to the in-memory broker. No hook, a hidden source or an offline
  collector retains the redacted context without queuing secrets. A replay never
  proposes a key. Existing historical archives are not rewritten by this change.
  Coverage lives in `tests/test_intake_boundary.py` and
  `tests/test_wave3j_rec319_secret_intake.py`.

- `context_hub/privacy.py` (`API_KEY_PATTERNS`, `extract_high_confidence_api_keys`) and
  `context_collectors/clipcontext.py` intercept high-confidence API keys (`sk-`, `sk-proj-`,
  `sk-ant-`, `ghp_`, `github_pat_`, `AKIA`, `AIza`, `lin_api_`, `sbp_`, Stripe `sk_live_`/`rk_live_`,
  etc.) strictly in memory BEFORE creating `RawEventIn` rows or writing to `hub.sqlite3`, normal
  snapshots, disk spools, or logs. Password managers (1Password, Apple Keychain/Passwords, Bitwarden,
  KeePassXC), concealed/transient/auto-generated pasteboard UTIs, and Vault's own `blind_copy`
  (`app.rawmemory.vault.blind-copy` UTI + ephemeral RAM HMAC ring) are strictly excluded so zero
  feedback loops occur.
- Source correlation (`context_vault/api_key_intake.py`) resolves `service_name`, `login_url`, and
  `allowed_hosts` (for `blind_http`) in strict priority: (1) native `org.chromium.source-url`;
  (2) MV3 extension Active Tab RAM ring buffer (`POST /api/v2/browser/active-tab`, requiring paired
  `X-RawMemory-Extension-Token` for extension origins, clamping `observed_at_ms <= now`, and
  stripping query strings, fragments, userinfo, non-global IPs, and inline secrets) within a
  configurable `±1..3s` window (default `3000ms`); (3) key prefix + foreground window title
  (`NativeFocusSensor` / latest `window` event). `allowed_hosts` derivation is strictly fail-closed:
  unambiguous provider prefixes always bind canonical `https://` provider hosts, and unknown domains
  default to `allowed_hosts=[]` (keeping `source_origin` for provenance until owner confirmation).
- Collector services (`service.py`, `EngineManager.swift`) inject `RAW_MEMORY_WORKBENCH_URL` so
  production `raw-collectors watch` delivers diverted proposals to local Workbench; malformed Vault
  requests return sanitized HTTP 422s without `input`/`ctx`, and `WorkbenchDiagnosticsMiddleware`
  never peeks Vault error response bodies.
- `ApiKeyProposalBroker` holds candidate secrets strictly in RAM (`bytearray`, TTL default `45s`,
  clamped `30..60s`) with zero disk persistence or retry queues; expiry, dismiss, confirm, Vault
  lock, or any auth/write failure immediately zeroizes memory in `finally`. Confirmed keys are stored
  exclusively as T3 `blind_only` (`kind="api_key"`), deduplicated via keyed HKDF-derived
  `HMAC-SHA256(vault_subkey, normalized_secret)` (`secret_fingerprint`), and surface same-service
  `rotation_available` conflicts (`action="rotate"` vs `action="create_new"`). All proposal APIs and
  Vault Workbench UI banners expose masked previews only (e.g. `sk-p...9x2a`).
- Verify with `uv run pytest tests/test_rec262_apikey_vault.py tests/test_vault*.py tests/test_new_channels_and_vault.py tests/test_phase2_collectors.py tests/test_collector_delivery_integrity.py tests/test_engineering_guards.py` and `cd extensions/browser && npm test && npm run build`.

### Markdown-First Memory Engine (`plan-d-shallow` · REC-304 / REC-305)

- `context_hub/md_memory.py` (`MarkdownMemoryStore`, `migrate_sqlite_to_markdown_memory`) and
  CLI commands `raw-memory migrate-markdown-first` / `raw-memory memory-lint` implement a
  zero-SQLite pure-Markdown memory engine using the `plan-d-shallow` directory layout:
  `memory/MEMORY.md` (hot TOC hard-capped `<= 200` lines, zero raw `ev_...` IDs),
  `memory/user/`, `memory/projects/<slug>/README.md` (1-hop canonical project hub),
  `memory/decisions/`, `memory/archive/` (physically isolated superseded/retracted/archived cards),
  `.raw-memory-manifest.json` (externalized `evidence_ids`, SHA-256, privacy metadata, fail-closed
  `.corrupt-*` backup on malformed JSON), and `.md_memory.lock` (advisory `fcntl` writer lock).
- Fail-closed privacy & security: `local_only` writes and unredacted secrets (`detect_outbound_sensitive`)
  are rejected; path traversal (`..`, absolute paths) and symlinks anywhere under `memory/` are blocked;
  `withdraw_evidence(raw_ids)` moves affected active cards to `archive/` (`status=retracted`), strips
  withdrawn raw IDs from the manifest, and removes them from `MEMORY.md`.
- External-edit friendly: plain Markdown files written directly by external editors or agents
  (with or without frontmatter) are discovered intact by `list_cards`/`search`/`reindex_toc` without
  overwriting content; programmatic updates support `expected_sha256` optimistic concurrency (`409`
  `MarkdownConflictError`).
- The Workbench and `raw-memory migrate-markdown-first` preserve individual card IDs and
  expiry times during cutover. They read legacy rows without modifying them, exclude restricted,
  deleted, expired and withdrawn evidence, lint a private stage, then recheck the snapshot under a
  writer lock before publishing. Use `--dry-run --aggregate-only` to preview.
- Before cutover, a separate export can fold related project cards and deduplicate identical
  decisions. Only that independent export accepts `--force`, with a same-volume backup.
  After cutover the retired database cannot be imported again, including into a separate export.
- `.raw-memory-markdown-v1` beside the library records ownership. Keep it with the library when
  moving or backing up the Hub. If storage disappears, restore the original `memory/` directory
  and manifest. A writable restart can recognize an interrupted, unpublished stage by its
  original directory identity and linked claim. It never replays an already published migration.
- Verify with `uv run pytest tests/test_md_memory_core.py tests/test_markdown_remigration_safety.py tests/test_markdown_owner_unavailable.py tests/test_markdown_withdraw_offline.py`.

### Markdown-First Consumer Rewiring (`REC-306`)

- `context_hub/md_memory_bridge.py` connects all consumers directly to `<data_dir>/memory/`
  (`plan-d-shallow`) whenever initialized:
  - `raw-memory hook-context` reads `<data_dir>/memory/MEMORY.md` directly with **zero SQLite open**,
    redacts outbound text, enforces `max_lines`/`max_bytes`/`max_tokens`, and appends bounded active
    project context when `--project` or `--cwd` matches `memory/projects/<slug>/README.md`.
  - MCP (`recall_memory`, `remember`, `expand_evidence`, `consolidate_memory` actions `status`/`lint`/
    `reindex`/`delete_memory`/`retract_decision`/`finish_dream`, resource `context://memory-index`)
    and CLI (`raw-memory recall`, `raw-memory remember`) read/write `<data_dir>/memory/` directly
    while archiving verbatim `source_quote` to immutable L0 and enforcing `has_private_evidence`.
  - `HubStore.update_raw_privacy(..., "local_only")`, `delete_raw`, and `delete_raw_batch` automatically
    propagate `withdraw_evidence()` into `<data_dir>/memory/`. When files are offline, the
    durable withdrawal ticket and a content-free `.raw-memory-withdrawing-v1` flag keep cached
    summaries out of hooks and readers. Reconnecting the Workbench or reopening a writable Hub
    completes pending work before the library becomes available again. SessionStart never writes.
- The Atlas and channel badges use active, unambiguous cards and their eligible direct evidence.
  They omit inferred edges, adjacent turns and audio that needs full transcript verification.
  During an outage the editor keeps its draft in the open window and checks file identity and
  version before offering to resume. The user can copy an unsaved draft before closing.
- `context_eval/workbench_md_memory.py` exposes `/api/v2/md-memory/*` (`status`, `index`, `cards`,
  `card` GET/PUT/DELETE, `cards` POST, `card/archive`, `reindex`, `reveal`) and `memory_atlas.js`
  provides the `Markdown` lens for browsing/editing `.md` files with `expected_sha256` `409` guards
  and one-click Finder / external-editor launch.
- In the Markdown lens, clicking a writable title or body, or pressing Enter on
  it, opens the draft. Preview resumes the same draft. Text selection and links
  remain usable. Source inspection lives in More. Opening a draft never writes
  to disk. Save still checks the original file hash, and a missing evidence
  manifest keeps the card read-only. Covered by `tests/test_md_memory_consumers.py`,
  `tests/test_portable_memory_ui.py` and `tests/test_markdown_offline_ui.py` (REC-357/360).
- The Markdown toolbar keeps project selection visible. Project profiles,
  Finder and index refresh share a tools menu. Opening the menu or reading a
  pending card never approves that memory for connected agents. The approval
  action must explain who can use it and keep the existing eligibility and hash
  checks (REC-363/364, `tests/test_wave3a_workbench_ui.py`).
- Verify with `uv run pytest tests/test_md_memory_consumers.py tests/test_md_memory_core.py tests/test_claude_memory_reliability.py tests/test_hub_v2_api_mcp.py tests/test_engineering_guards.py`.

### Legacy Dual-Projection Cutover & Cleanup (`REC-307`)

- Once `<data_dir>/memory/` (`plan-d-shallow`) is active, `HubStore.sync_markdown_*` and
  `evidence_withdrawal` stop emitting legacy `markdown/` dual-projection writes and maintain
  `memory/MEMORY.md` directly.
- Retired legacy `/daily-review` & `shadow_compare` studio (~7,500 LOC removed).
- `raw-memory cleanup-legacy [--yes]` verifies `memory/` passes strict `memory-lint` before
  backing up and removing deprecated `markdown/` and empty `knowledge_cards.sqlite3` into
  `<data_dir>/backups/legacy-cleanup-<timestamp>/`.
- Verify with `uv run pytest tests/test_md_memory_phase3_cleanup.py tests/test_engineering_guards.py`.

### L0 File Authority & Disposable Slim L1 Index (`REC-308`)

- `context_hub/raw_log.py` adds an append-only `raw/_privacy_overrides.jsonl` ledger (`0o600`,
  `O_NOFOLLOW`, `fchmod`, `fsync`, fail-closed on malformed JSON or symlinked root/log files)
  alongside `_tombstones.jsonl`.
- `evidence_withdrawal.plan_privacy_override` + `flush_updates` record privacy tier & lock mutations
  (`update_raw_privacy`, `ingest_event` update/re-delivery privacy transitions, sibling voice privacy
  locks, secret-triggered transcript downgrades) into `withdrawal_jobs` inside the same SQLite
  transaction so rolled-back `batch_write()` transactions never append to `_privacy_overrides.jsonl`,
  while committed updates replay durably on crash recovery.
- `HubStore.rebuild_from_l0()` validates and replays both `_tombstones.jsonl` and
  `_privacy_overrides.jsonl` before rebuilding derived FTS/graph/anchor indexes (guarding against
  older overrides downgrading/promoting newer L0 `t_observed` revisions), guaranteeing that deleting
  and rebuilding `hub.sqlite3` from `raw/` never reverts `local_only` or `redacted` mutations.
- `HubStore.compact_l1_index()` and `raw-memory slim-index [--yes] [--keep-graph] [--blob-threshold 1024]
  [--preview-chars 512] [--no-vacuum]` shrink the disposable L1 SQLite cache safely:
  - Streams candidate rows via keyset `rowid` pagination with optimistic `AND revision = ?` guards;
    persists inline bodies (`> blob_threshold`) into `blobs/` and verifies non-symlink SHA-256 blob
    integrity before trimming `body_text` and matching duplicated `event_json` text fields to
    `preview_chars` (preserving `revision`, `updated_at`, and failing closed when a blob is missing
    or corrupted).
  - Guarantees full-body `raw_chunks_fts` coverage for shareable/redacted blob-backed records (never
    `local_only`), purges stale `local_only`/deleted chunks by `rowid`, drops
    `entity_edges WHERE item_kind='raw'` by default, runs FTS5 `'optimize'`, checkpoints WAL, runs
    `VACUUM` (when `>= 2x` free disk space permits), and verifies row/privacy invariants +
    `PRAGMA quick_check(1)`.
- Verify with `uv run pytest tests/test_l0_authority_and_slim_index.py tests/test_derivative_visibility.py tests/test_engineering_guards.py`.

### Workbench navigation and startup (REC-322, REC-324, REC-347, REC-349, REC-351, REC-352)

* Settings retains feedback and update checks. Memory owns the project picker and
  profile link. Keep a selected global scope visible. The profile page reads
  `GET /api/memory/project-profiles` using the same owner view as the debug
  overview. Opening project files does not run the compression audit. Pending,
  unavailable and empty results have separate UI states. Cancel a pending request
  when leaving the page.
* Data Sources, capture warnings and native deep links share `#capture-health`.
  Abort ongoing comparisons on exit. Keep diagnostics separate from source edits.
  Automatic organization and capture health can interrupt each other. Back
  restores the previous view and its own return destination, including Settings.
  Preserve unsaved edits. Ordinary navigation starts a new return path.
* Local Agent setup, verification of an isolated sample and actual use in a new
  session are separate. The startup screen waits for the local service.
  The onboarding state decides whether to show the guide. Recheck dismissal
  after an asynchronous load and allow the user to reopen the guide in Settings.
* Run `uv run --with playwright python scripts/smoke_workbench_routes.py` with
  Playwright Chromium installed or supply `--browser PATH`. Optional
  `--screenshots DIR` captures the synthetic journeys. This offline smoke test
  complements the signed application and real permission checks (REC-343).

### Presentation of corrected memories (REC-359)

* On a successful Workbench edit of an active card, the Markdown manifest
  records one fixed description of the change (list, prose, shortened,
  retitled or revised). Do not store a second copy of the text. A first-line
  summary follows the body. Preserve independently supplied summaries.
* Both daily synthesis prompts show a fixed hint beside the same eligible
  inventory entry. Limit the example to its subject, project and kind. An edit
  supplies neither fresh evidence nor instructions. A moved scope, external
  file change or missing evidence cannot carry an old hint into a new context.
* Recheck `md_edit_shas` on dispatch, retry and commit. Never add these IDs to
  the writable inventory. Run `uv run pytest tests/test_workbench_edit_feedback.py
  tests/test_daily_receipt_privacy.py tests/test_file_native_curation.py`.

### One-time context handoff (REC-356)

Open the one-time brief from Local Agent → More actions. With no active project,
choose the scope before previewing. Project filters can still include profile
information. Rendering a preview never writes the clipboard. Check the export
again on Copy, show changed text for review, and discard pending results when
the scope, format, length or page changes. Preserve the preview for manual copy
if the clipboard rejects the request. The external delivery rules also apply
to preview. Verify with `tests/test_connect_hub_ui.py` and the offline route smoke.

### Checking what a connected client can see (REC-366)

The connection check reads an isolated sample. A local preview shows the
returned sections, including raw-only matches, and escapes the selected text.
Neither result is an invocation receipt. The sample question asks the client
to retrieve a specific recent task, cite the time and original source and say
if retrieval did not run or returned no verifiable evidence. Keep this separate
from collector coverage and from the agent's optional follow-up reads.
Verify with `tests/test_agent_client_verify_ui.py` and `tests/test_agent_pause_reads.py`.

### Short evidence excerpts

For multi-source recall, rank the full text first and keep the existing
visibility and deduplication checks. At the fourth display slot a repeated
source may yield to a stronger visible excerpt from the remaining two
candidates. Keep the leading three, protected results and newly represented
sources. Never query additional records for this step. Compare the first
answer and evidence IDs separately when checking the two retrieval surfaces.
