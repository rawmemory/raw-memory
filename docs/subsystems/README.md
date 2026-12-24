# Raw Memory Subsystem Reference Index (`docs/subsystems/README.md`)

Authoritative map of Raw Memory's subsystems, source-of-truth files, core invariants, and verification commands. Before modifying a subsystem, inspect its owning files and update this contract if interfaces, state transitions, or failure modes change.

| Subsystem | Owning Files | Core Contract & Invariants | Verification |
| --- | --- | --- | --- |
| **[Browser evidence](../browser-context.md)** | `context_collectors/browser.py`, `extensions/browser/src/{page_evidence,content_note,reading,feed,feed_*,object_*,observations,navigation}.ts`, `context_hub/browser_ingest.py`, `context_hub/browser_evidence.py`, `context_hub/browser_context.py`, `context_hub/browser_quality.py`, `context_hub/browser_discovery.py` | Derive owner-only browser objects, observed states and paginated evidence history. Hide placeholder visits from default retrieval and preserve explicit evidence access. Separate profile, visit, article snapshot, private progress, scoped feed exposure, opt-in semantic objects and media progress, observed control changes, explicit local Note marks and native bookmark diffs. Resolve related evidence only by scoped identifiers. | `uv run pytest tests/test_browser*.py`, `python3 scripts/smoke_browser_context.py`, `python3 scripts/bench_browser_attention.py --full` with a reviewed profile, `python3 scripts/smoke_browser_feed.py`, `python3 scripts/smoke_browser_feed_profiles.py` and `python3 scripts/smoke_browser_note.py` with the offline profiles, `python3 scripts/bench_browser_objects.py --output /tmp/objects.json`, `uv run python scripts/bench_browser_context_quality.py` |
| **L0–L3 Storage, FTS & Retrieval** | `packages/hub/src/context_hub/store.py`<br>`packages/hub/src/context_hub/blob_store.py`<br>`packages/hub/src/context_hub/graph.py`<br>`packages/hub/src/context_hub/semantic.py`<br>`packages/hub/src/context_hub/models.py`<br>`packages/hub/src/context_hub/tokenizer.py`<br>`packages/hub/src/context_hub/cli.py`<br>`packages/hub/src/context_hub/atomic_io.py` | Immutable `L0` raw archive, L0.5 blob tiering + `raw_chunks_fts` offset-indexed chunk FTS5, incremental `entity_edges` 2-hop bipartite graph + opt-in local ONNX `semantic_vectors` (all with `local_only` / delete cascade sync), query-centered snippets with drill-down `offset`, SQLite WAL + CJK/EN hybrid BM25 + RRF (FTS-first top-K pre-filter + query-entity phrase coordination), fair Zone-1/Zone-2 token budget reservation, bi-temporal decisions (`supersede`/`retract`), strict `evidence_ids` provenance, atomic config I/O (`fsync` + `os.replace`). | `uv run pytest tests/test_hub*.py tests/test_raw_chunks_fts_and_snippets.py tests/test_incremental_graph_and_semantic_sync.py tests/test_retrieval_budget_and_tokenizer.py tests/test_engineering_guards.py` |
| **MCP Server & Agent Connect** | `packages/hub/src/context_hub/mcp_server.py`<br>`packages/vault/src/context_vault/mcp_server.py`<br>`packages/hub/src/context_hub/markdown_sync.py`<br>`packages/eval/src/context_eval/agent_connect.py` | Agents only read `shareable`/`redacted` items (`local_only` strictly blocked). 4-layer reliability stack: 7-tool `--profile compact` MCP (5 JIT memory tools + `vault_read` T1 zero-prompt + `vault_request` T2/T3 approval broker), Prompt-Cache-stable `<=200`-line `MEMORY.md` hot TOC via `raw-memory hook-context` (`SessionStart` hooks), static Always-On rules, v2.2 AutoDream skills, and surgical atomic config edits preserving existing user keys/hooks. | `uv run pytest tests/test_claude_memory_reliability.py tests/test_hub_v2_api_mcp.py tests/test_vault_tiered_consumption.py` |
| **Core Collectors (Browser / Focus / Clip / AI Chat / Audio)** | `packages/collectors/src/context_collectors/`<br>`extensions/browser/` | Lock-free WAL snapshots of local browser DBs; no-echo AI session stripping; zero-dependency macOS focus capture; fail-closed config readers. | `uv run pytest tests/test_browser*.py` & `cd extensions/browser && npm test` |
| **Connector Plugin Protocol v1** | `packages/eval/src/context_eval/plugin_manager.py`<br>`docs/PLUGIN_SDK.md`<br>`docs/community-registry-template.json` | 100% platform-neutral core. External `.rmplugin` / Git / Registry plugins run in isolated OS processes and push exclusively via `POST /api/v2/events/batch`. Zip-Slip rejected on install. | `uv run pytest tests/test_connector_plugins.py tests/test_engineering_guards.py` |
| **Workbench API, Security & Modular UI** | `packages/eval/src/context_eval/workbench.py`<br>`packages/eval/src/context_eval/workbench_channels_vault.py`<br>`packages/eval/src/context_eval/workbench_feed_diffs.py`<br>`packages/eval/src/context_eval/workbench_dream.py`<br>`packages/eval/src/context_eval/workbench_knowledge.py`<br>`packages/eval/src/context_eval/security.py`<br>`packages/eval/src/context_eval/workbench_assets/*` | Loopback-only `LocalhostSecurityMiddleware` (blocks DNS rebinding, `Origin: null`, cross-origin `/api/*`). Static modular CSS/JS checked by `node --check` + JSDOM smoke. Static routes registered above dynamic routes. Calendar-day Main Feed bucketing (`period_distilled` / `evergreen` / `pending_signal`), Opt-out periodic Dream diff cards, `/api/v1/dream/*` scheduled AutoDream control surface, and Three-Pillar (`关于我` / `知识` / `活跃项目`) navigation. | `make test-ui` & `uv run pytest tests/test_engineering_guards.py tests/test_daily_autodream.py tests/test_feed_diffs_and_decay.py tests/test_knowledge_cards_ui.py` |
| **Human-Facing Knowledge Cards & Search Back (`REC-207`–`209`)** | `packages/hub/src/context_hub/knowledge_cards.py`<br>`packages/eval/src/context_eval/workbench_knowledge.py`<br>`packages/eval/src/context_eval/workbench_assets/knowledge_diagram.js`<br>`packages/eval/src/context_eval/workbench_assets/knowledge.js` | Isolated `knowledge_cards.sqlite3` (WAL + FTS5) + independent `knowledge/YYYY/MM/*.md` archive with `wiki_v6` `base_sha256` Obsidian conflict guard & optional Git auto-commit; 20m idle + nightly + manual all-context closing detection (`ai_chat`, `voice`, `browser`, `clipboard`, connectors); persisted checkbox state (`accepted`/`dismissed`/`pending`) with strict zero-noise exclusion from archived Markdown/FTS/links; bounded O(1) 3-view pure-SVG diagrams (Bézier Mind Tree, Causal Infographic, 1-Hop Strong/Weak Ego Evolution) with local 2x PNG/SVG export and opt-in AI Memory promotion bridge. | `uv run pytest tests/test_knowledge_cards_engine.py tests/test_knowledge_cards_ui.py` |
| **Scheduled Headless AutoDream Engine** | `packages/hub/src/context_hub/dream_runner.py`<br>`packages/hub/src/context_hub/voice_fast_path.py`<br>`packages/hub/src/context_hub/wiki_v6.py`<br>`packages/collectors/src/context_collectors/service.py` | Zero bundled paid LLM keys: pluggable local Agent CLI sandboxes (`claude`, `codex`, `gemini`, `agy`) + optional user-configured local/OpenAI-compatible endpoint (env-var key ref only), deterministic Stage-1 redacted daily brief + low-signal episode auto-triage, deterministic Phase-5 memory lifecycle sweep (TTL expiry, forgetting-curve decay, conflict detection, strict multi-day/multi-evidence Procedural Memory promotion with fail-closed `local_only` boundary), anti-echo sentinel, atomic PID lock, `dream_runs` audit ledger, macOS `StartCalendarInterval` (`app.rawmemory.dream`) wake catch-up, **Dual-Track Curation** (high-frequency isolated `voice_fast_path` via `raw-memory dream voice-fast` + non-blocking `raw-collectors watch` trigger on 10m post-speech idle / 30m max-wait, plus scheduled Slow-Track 15m active-session idle guard & 30m `stale_inventory` auto-retry). | `uv run pytest tests/test_daily_autodream.py tests/test_voice_fast_path_and_dream_resilience.py tests/test_phase5_lifecycle_and_procedural.py tests/test_wiki_v6_pipeline.py` |
| **Encrypted Vault for Agent** | `packages/vault/src/context_vault/`<br>`native/RawMemoryApp/Sources/RawMemoryApp/VaultApprovalManager.swift` | Per-record AES-256-GCM encryption in isolated SQLite vault; 3-tier local consumption (`agent_readable` T1 projection, `approval_required` T2 owner-authenticated single-use release, `blind_only` T3 hard-blocked from plaintext — consumed strictly via redacted `blind_exec`, `blind_copy` concealed clipboard with TTL auto-clear, `blind_http` strict `allowed_hosts` HTTPS proxy with optional multipart attachment upload, or origin-bound single-use `blind_grant` / MV3 pull); encrypted document/ID image attachments (`JPEG`/`PNG`/`WebP`/`HEIC`/`PDF`, strict magic-bytes validation, 20 MiB cap, semantic slots, atomic `0o600` `.enc` writes, never `agent_readable`, owner-approved `scoped_file` `0o700`/`0o400` TTL delivery with copy-only watermarking & immediate wipe on lock/startup); native macOS Touch ID (`touchIDAuthenticationAllowableReuseDuration = 0`, non-synchronizable Keychain) & concealed clipboard copy (`ConcealedType` / `TransientType`). | `uv run pytest tests/test_new_channels_and_vault.py tests/test_vault_tiered_consumption.py tests/test_vault_delivery_and_http_proxy.py tests/test_vault_attachments_e2e.py` |
| **Native macOS Desktop Shell (`Raw Memory.app`)** | `native/RawMemoryApp/Sources/RawMemoryApp/`<br>`native/RawMemoryApp/scripts/build_app.sh` | Neutral menu-bar shell (`LSUIElement`), 0ms event-driven focus sensor, dual-layer AppKit drag (`TitlebarDragNSView` + `windowDrag` JS bridge), explicit Edit menu & `⌘R` reload, clean ad-hoc signing (`SIGN_IDENTITY="-"`) for public releases. | `make app` |
| **Meta Eval & Benchmarks** | `packages/eval/src/context_eval/fidelity.py`<br>`packages/eval/src/context_eval/frozen_bench.py`<br>`packages/eval/src/context_eval/standard_benchmarks.py` | Reproducible LoCoMo / LongMemEval / RFC-0003 benchmarks and Claim-to-Evidence fidelity checks. (Legacy `/daily-review` and `shadow_compare.py` retired in `REC-307`.) | `uv run pytest tests/test_standard_benchmarks_and_workbench.py` |

### Local retrieval benchmarks

For `bench run` and `bench-e2e-academic prepare`, `--cache-dir` controls both the embedding database and
the self-curation cache, even with an explicit dataset path. Direct calls to `evaluate_locomo`
only persist self-curation artifacts with an explicit `self_curate_cache_dir`. Deterministic curation
keys derive from the raw conversation and extractor version. Only oracle modes may access supplied
summaries and observations. Profile cards are reader context and do not count as retrieved turns.
Verify with `uv run pytest tests/test_conversation_retrieval.py tests/test_v10_leaderboard_optimizations.py`.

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

- `context_collectors/clipcontext.py` validates snapshot shape and checks the entire manifest,
  declared counts, unique IDs and chunk digests before delivery. A missing or inconsistent
  chunk leaves the previous checkpoint intact. A later scan can retry the same manifest.
  An item marked concealed withdraws its earlier copy.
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

- `project_resolver.py` preserves explicit filters. A project miss cannot substitute global
  recent activity. Session indexes, portable briefs and local and remote context packs
  filter dynamic focus by project. Global preferences remain available.
- `context_pack.py` budgets the rendered Markdown, including headings and verification labels.
  Profile excerpts share at most half of that budget. Structured results expose the same
  excerpts. The estimate excludes transport metadata and optional supplemental lookups.
- `store.py` and the CLI use the same target for a replacement and its preview. An omitted
  project inherits the previous scope. The original expiry is preserved. An unresolvable
  project on a new write fails before recording a global quote.

Verify with `uv run pytest tests/test_memory_scope_integrity.py tests/test_scoped_evidence_retrieval.py tests/test_retrieval_budget_and_tokenizer.py tests/test_remote_mcp_and_connect_hub.py`.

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
  `memory/MEMORY.md` (hot TOC hard-capped `<= 50` lines, zero raw `ev_...` IDs),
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
- `migrate_sqlite_to_markdown_memory` reads `hub.sqlite3` read-only, excludes all `local_only`,
  deleted, expired, and evidence-withdrawn items, deduplicates cross-project identical decisions,
  builds in a private staging directory, enforces strict `lint(l0_db_path=...)`, and backs up any
  existing non-empty `memory/` directory before `--force` replacement.
- Verify with `uv run pytest tests/test_md_memory_core.py tests/test_engineering_guards.py`.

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
    propagate `withdraw_evidence()` into `<data_dir>/memory/` in real time.
- `context_eval/workbench_md_memory.py` exposes `/api/v2/md-memory/*` (`status`, `index`, `cards`,
  `card` GET/PUT/DELETE, `cards` POST, `card/archive`, `reindex`, `reveal`) and `memory_atlas.js`
  provides the `Markdown` lens for browsing/editing `.md` files with `expected_sha256` `409` guards
  and one-click Finder / external-editor launch.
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
