# Cross-Channel Relations Governance (`docs/subsystems/cross-channel-relations.md`)

> Authoritative subsystem contract for Raw Memory's **6 Cross-Channel Relations** layer: Person Identity, Project Mapping, Work-Item Linkage, Temporal Supersession & Validity, Causal Provenance, and Execution Linkage.

## 1. Architecture & Invariants

Owning files:
- `packages/hub/src/context_hub/entity_registry.py` — fail-closed local registry (`entity_registry.json` + smooth compatibility with `project_aliases.json`)
- `packages/hub/src/context_hub/relations.py` — derivable `relation_entities` & `relation_edges` projection + privacy-gated query engine
- `packages/hub/src/context_hub/project_resolver.py` — multi-signal canonical project attribution & scope preservation
- `packages/hub/src/context_hub/anchors.py` — deterministic neutral anchor extraction
- `packages/hub/src/context_hub/store.py` / `mcp_server.py` / `cli.py` — lifecycle sync, rebuild, MCP & CLI query surfaces

Core invariants:
1. **L0 Immutable & 100% Rebuildable**: `relation_entities` and `relation_edges` are purely derived L1.5 SQLite indexes keyed by L0 `raw_events.id` (`ON DELETE CASCADE`). `HubStore.rebuild_from_l0()` and `HubStore.reconcile_relations()` (`raw-memory relations rebuild`) rebuild them deterministically from immutable `raw/` + `raw_events` + `entity_registry.json` without mutating L0.
2. **Double-Gated Privacy (`evidence_visibility`)**:
   - **Write-time exclusion**: `local_only`, `deleted`, Vault (`vault`, `vault.*`), and browser observation-only events write **zero** rows into `relation_entities` / `relation_edges`. Downgrading via `update_raw_privacy(..., "local_only")` or deleting via `delete_raw()` immediately purges all derived relation rows referencing that `raw_id`.
   - **Read-time live gate**: Every `agent=True` query re-checks `raw_events.deleted = 0`, `raw_scope_sql` (`privacy_tier IN ('shareable','redacted')`, non-vault, non-expired `valid_until`), voice eligibility (`rm_voice_allowed >= 1`), `episode_scope_sql`, `evidence_sql`, and double-endpoint visibility on every edge. Withdrawn, expired, or downgraded evidence vanishes immediately from timelines, supersession chains, causal provenance, executions, and person summaries with zero ID/snippet leakage.
3. **Fail-Closed Atomic Config I/O**: `entity_registry.json` and `project_aliases.json` refuse symlinks, read via `atomic_io.read_json_dict_safe` (copying malformed JSON aside to `*.corrupt-<ts>`), and write via `exclusive_file_lock` + `atomic_write_json(..., mode=0o600)`.
4. **100% Platform-Neutral Core**: No third-party IM/social brand names, bundle IDs, or proprietary schemas exist in core Python/Swift code. Core operates purely on namespaced sources (`dev.*`, `email.local`, `calendar.*`, `meetings.*`, `docs.*`, `files.local`, `notes.obsidian`, `im.*`, `tasks.*`, plus built-ins `voice`, `browser`, `clipboard`, `window`, `ai_chat`); platform-specific capture lives strictly in external connector plugins (`docs/PLUGIN_SDK.md`).

---

## 2. The Six Cross-Channel Relations

### 2.1 Person Identity (`person`)
- **Canonical ID**: `person:<slug>` stored in `<data_dir>/entity_registry.json` (`persons`).
- **Conservative anti-overmerge rules**:
  1. Exact `person_id` → resolved (`confidence=1.0`).
  2. Exact normalized email (excluding `noreply@*`) → resolved (`0.98`) if mapped to **exactly 1** person; otherwise scoped `person_ref:email:<addr>`.
  3. Exact platform-scoped handle `(platform, handle)` → resolved (`0.96`) if mapped to **exactly 1** person; otherwise scoped `person_ref:handle:<platform>:<user>`.
  4. Registered display name / alias → resolved (`0.85`) **only** when `confirmed=True`, not in `blocked_aliases`, and matching **exactly 1** person.
  5. **Ambiguity & Conflict Fail-Closed**: Shared aliases across multiple registered persons OR conflicting signals (e.g., email points to Person A while display name points to Person B) return `status="ambiguous"` (`person_id=None`, `person_ambiguous:...`) and **never** merge.
  6. **Unregistered bare names**: Stay strictly channel-scoped (`person_ref:mention:<source>:<name>`, `status="unconfirmed"`) and never auto-merge across channels.
  7. **Human confirmation & split**: Supported via `EntityRegistry.confirm_person_alias()`, `split_person_alias()` (records mutual `do_not_merge` + blocks split aliases on source), and `mark_do_not_merge()`, all with an append-only `audit_log`.

### 2.2 Project Mapping (`project`)
- **Registry (`entity_registry.json` → `projects`)** smoothly layers over legacy `project_aliases.json` (`aliases`, `patterns`, `hierarchy`):
  - Maps brand names / codenames (`aliases`), Git repos (`repos`: `owner/repo` and unambiguous bare repo name), domains (`domains`: exact host + unambiguous subdomain), issue tracker prefixes (`issue_prefixes`: e.g. `COB` / `COB-`), local workspace / knowledge vault prefixes (`paths`: longest prefix wins), regex `patterns`, and cycle-safe `parent_project` hierarchy → canonical `project_id`.
  - Ambiguous mappings claimed by 2+ projects are ignored rather than guessed.
- **Explicit Filter Scope Integrity**: `ProjectResolver.resolve_scope(project)` resolves registered aliases/repos/domains/issue-prefixes to canonical `project_id`, and **preserves** unmapped/generic explicit filters verbatim so an explicit miss never falls back to global recent activity.

### 2.3 Work-Item Linkage (`work_item`)
- **Canonical keys**: `work_item:<KEY-NUM>` (e.g. `work_item:COB-42`), `work_item:pr:<owner>/<repo>#<num>`, `work_item:issue:<owner>/<repo>#<num>`, `work_item:release:<ref>`, or `work_item:<custom-slug>`.
- **Lifecycle stages** (`WORK_ITEM_STAGES`):
  `proposed` → `committed` → `changed` → `in_progress` → `released` → `verified` (plus `blocked`, `cancelled`, `closed`).
- Unifies discussions, tickets, commits, PRs, releases, commitments, and meeting conclusions onto one timeline with `stage_history` and `latest_stage`.
- Before showing a release or deployment, re-evaluate its current receipt. Failure, cancellation, draft and pending review override a stale success label. A deployment needs a successful result and a production destination to count as shipped. An explicitly published release also qualifies. Distribution readiness alone leaves availability unknown. A deployment of a versioned tag can establish historical release linkage without proving production availability.
- The brief, project summary and work-item timeline use the same delivery checks. Live work drops terminal or expired receipts. An authorized historical deployment can support stage history after its live lease ends. A change to private scope removes it from Agent reads. Verify with `uv run pytest tests/test_delivery_evidence.py`.

### 2.4 Temporal Supersession & Validity (`temporal`)
- **Normalized temporal relations**: `supersedes`, `reschedules`, `cancels`, `amends`, `replaces`, `expires`.
- Tracked across both bi-temporal `decisions` (`active` / `superseded` / `retracted`, `valid_at`, `invalid_at`, `superseded_by`) and event-level `links` / `context` fields + `valid_until`.
- Timeline entries compute `effective_status` (`active` | `superseded` | `cancelled` | `rescheduled` | `expired`) and cycle-safe `latest_successor` strictly over **currently visible** records. If a successor is downgraded to `local_only` or deleted, it disappears completely without leaking existence or ID.

### 2.5 Causal Provenance (`causal`)
- **Normalized causal relations**: `caused_by`, `motivated_by`, `triggered_by`, `fixes`, `resolves`, `implements`, `addresses`, `blocked_by`, `depends_on`, `derived_from`.
- Derived from explicit `event.links`, structured `context.<relation>` fields, curated links, and deterministic text references (`Fixes COB-42`, `Closes owner/repo#12`, `Implements ...`, `Blocked by ...`).
- Multi-hop traversal (bounded depth `<= 4`, cycle-safe, double-endpoint privacy gated) returns `edges`, `root_causes`, `downstream_effects`, and verified L0 `evidence_ids`.

### 2.6 Execution Linkage (`execution`)
- **Normalized execution relations**: `assigned_to`, `executed_by`, `executed_in`, `produced`, `handed_off_to`, `blocked_by`.
- **Canonical execution statuses**: `queued`, `in_progress`, `paused`, `blocked`, `completed`, `failed`, `abandoned`.
- Captures who owns or executes work (`assignee` / `owner` / `executor`), which session (`session:<provider>:<id>` or `run:<id>`), where it stopped (`checkpoint` / `stopped_at` / `next_step`), handoffs (`handed_off_to`), and produced artifacts (`outputs` / `artifacts` / commits / PRs / releases / docs).

---

## 3. Collector Alignment Contract (Collectors 01–08)

All collectors emit standard `RawEventIn` envelopes (`POST /api/v2/events/batch`). No schema migration is required; populate the neutral fields below whenever known:

### 3.1 Canonical Anchor Prefixes (`anchors: list[str]`)
| Prefix | Example | Auto-Extracted From |
| --- | --- | --- |
| `project:<slug>` | `project:cobalt-engine` | `project`, `context.project`, `ProjectResolver` |
| `repo:<owner>/<name>` | `repo:acme/cobalt-engine` | GitHub/GitLab URLs, `context.repo` / `context.repository` |
| `domain:<host>` | `domain:cobalt.example.com` | URLs (`content.url`, `content.url_norm`, `context.source_url`) |
| `path:<abs_path>` | `path:/work/cobalt-engine/src/app.py` | Local absolute paths in text / `context.cwd` / `context.file_path` |
| `issue:<KEY-NUM>` / `issue:<owner/repo#n>` | `issue:COB-42` | Text regex, GitHub/GitLab issue URLs, `context.{issue_key,ticket_id,linked_issue,identifier}` |
| `pr:<owner>/<repo>#<num>` | `pr:acme/cobalt-engine#108` | GitHub/GitLab PR/MR URLs, `context.pr` / `context.pr_key` |
| `commit:<sha12>` | `commit:a1b2c3d4e5f6` | Commit URLs, `context.{commit_sha,commit,head_sha,sha}` |
| `release:<repo>@<tag>` (fallback `release:<tag>`) | `release:acme/cobalt-engine@v1.4.0` | Release URLs, `context.{release_tag,release}` (auto-prefixed with `repo@` when `repo` is known) |
| `work_item:<key>` | `work_item:COB-42` | `context.{work_item_key,work_item_id,issue_key,ticket_id,linked_issue,identifier}` |
| `thread:<source>:<id>` | `thread:email.local:msg-991` | `context.thread_id` |
| `meeting:<id>` | `meeting:sync-2026-12-24` | `context.meeting_id` |
| `calendar_event:<id>` | `calendar_event:cal-ev-901` | `context.calendar_event_id` (included in `HIGH_SPECIFICITY_ANCHOR_PREFIXES`) |
| `doc:<id_or_path>` | `doc:specs/auth-v2.md` | `context.{doc_id,doc_path,document_name,source_document}` or relative `context.file_path` |
| `session:<provider>:<id>` | `session:codex:sess-88` | `context.agent_session_id` (or `context.session_id` with `execution_status`) |
| `run:<id>` | `run:ci-9941` | `context.run_id` |
| `person:<slug>` / `email:<addr>` / `handle:<plat>:<user>` | `handle:github:alice-c` | Explicit `anchors` or `context` person fields (including RFC-2822 `context.from`) |

### 3.2 Connector Namespace & Field Guide (Collectors 03–08)

> Core Hub remains 100% platform-neutral; platform-specific connectors below are external plugins emitting into the unified `RawEventIn` contract.

| Collector Track | Connector Source Namespaces / `kind` | Key `context` Fields | Key `links` Relations |
| --- | --- | --- | --- |
| **03 Projects / Code / Release** | `dev.github`, `dev.git`, `dev.linear`, `dev.releases` / `issue`, `pull_request`, `commit`, `release` | `repo`, `issue_key`, `linked_issue`, `identifier`, `work_item_key`, `pr`, `commit_sha` / `head_sha` / `sha`, `release_tag`, `branch`, `work_item_stage` / `work_lifecycle` / `state` (`requested`/`ticketed`/`submitted_review`/`merged`/`tested`/`deployed`/`released`/`completed`/`closed`/`canceled`), `actor_handle`, `actor_email`, `platform`, `assignee`, `reviewer`, `execution_status`, `checkpoint`, `outputs` | `fixes`, `resolves`, `implements`, `caused_by`, `blocked_by`, `depends_on`, `supersedes`, `produced` |
| **04 IM / Mail** | `im.lark`, `wechat`, `email.local` / `message`, `email`, `commitment` | `thread_id`, `platform`, `from` / `sender_email` / `from_email`, `sender_handle`, `participants`, `recipients`, `to`, `cc`, `work_item_key`, `commitment_stage` (`request`/`promise`/`change`/`reschedule_or_cancel`), `due_at` / `deadline_hints`, `supersedes`, `reschedules`, `cancels`, `amends` | `supersedes`, `reschedules`, `cancels`, `amends`, `motivated_by` |
| **05 Meetings / Voice** | `voice`, `meetings.lark` / `transcript_segment`, `meeting_note` | `meeting_id`, `calendar_event_id`, `participants`, `attendees`, `work_item_key`, `work_item_stage`, `assignee`, `due_at` / `deadline_hints`, `supersedes`, `reschedules` | `motivated_by`, `supersedes`, `reschedules` |
| **06 Calendar / Reminders** | `calendar.local`, `calendar.lark`, `tasks.things` / `calendar_event`, `reminder`, `task` | `calendar_event_id`, `meeting_id`, `attendees`, `due_at` / `scheduled_at` / `deadline_hints`, `state` / `status`, `reschedules`, `cancels`, `work_item_key` | `reschedules`, `cancels` |
| **07 Files / Knowledge** | `notes.obsidian`, `files.local`, `docs.lark` / `note`, `doc_edit` | `vault_path`, `file_path`, `doc_path`, `doc_id`, `document_name`, `source_document`, `work_item_key`, `work_item_stage`, `derived_from`, `implements` | `derived_from`, `supersedes`, `amends` |
| **08 Clipboard / App Ops** | `clipboard`, `window`, `ai_chat` / `copy`, `window_focus`, `chat_turn` | `cwd`, `repo_root`, `source_url`, `file_path`, `document_name`, `source_document`, `agent_session_id`, `provider`, `execution_status`, `checkpoint`, `stopped_at`, `next_step`, `outputs`, `handed_off_to` | `copy_of`, `during`, `copied_from_window`, `switched_to_window`, `executed_in`, `produced`, `handed_off_to` |

### 3.3 Minimal Event Payload Example
```json
{
  "source": "dev.github",
  "kind": "pull_request",
  "t_start": 1766570000000,
  "actor": "alice-c",
  "content": {
    "title": "PR #108: Implement token refresh",
    "text": "Fixes COB-42 with atomic refresh lock.",
    "url": "https://github.com/acme/cobalt-engine/pull/108"
  },
  "context": {
    "platform": "github",
    "actor_handle": "@alice-c",
    "actor_email": "alice@example.com",
    "repo": "acme/cobalt-engine",
    "linked_issue": "COB-42",
    "head_sha": "a1b2c3d4e5f67890",
    "state": "merged",
    "agent_session_id": "sess-42",
    "provider": "codex",
    "execution_status": "completed",
    "checkpoint": "PR #108 merged cleanly",
    "outputs": [{"kind": "pr", "id": "pr:acme/cobalt-engine#108"}]
  },
  "links": [
    {"target_id": "ev_design_decision_01", "relation": "motivated_by", "confidence": 0.95}
  ],
  "provenance": {"connector": "dev-github", "source_id": "acme/cobalt-engine#108"},
  "privacy": {"tier": "shareable"}
}
```

---

## 4. Query Surfaces & Verification

- **HubStore API**:
  - `store.query_relations(project=..., person=..., work_item=..., anchor=..., session=..., item_id=..., include_superseded=True, limit=50, agent=True)`
  - `store.related(..., project=..., person=..., work_item=..., anchor=..., session=..., include_relations=True, agent=True)`
  - `store.reconcile_relations()`
  - `store.entity_registry.{upsert_project, upsert_person, confirm_person_alias, split_person_alias, mark_do_not_merge, resolve_person}`
- **MCP (`compact` 7-tool & `full` 18-tool profiles preserved with zero tool bloat)**:
  - `find_related` / `related`: accepts optional `project`, `person`, `work_item`, `anchor`, `session`, `include_timeline` to return unified cross-channel timelines, `latest_effective_state`, `causal_provenance`, `temporal_supersessions`, and `executions` (strictly `agent=True` + outbound redacted).
  - `recall_memory(scope="project", project=...)`: attaches bounded `cross_channel_relations` summary alongside active decisions & project profile.
- **CLI (`raw-memory relations ...`)**:
  - `raw-memory relations query [--project ...] [--person ...] [--work-item ...] [--anchor ...] [--session ...] [--id ...] [--active-only]`
  - `raw-memory relations rebuild`
  - `raw-memory relations registry [--include-audit]`
  - `raw-memory relations project-upsert <project_id> [--alias ...] [--repo ...] [--domain ...] [--issue-prefix ...] [--path ...] [--pattern ...]`
  - `raw-memory relations person-upsert|person-confirm|person-split ...`
- **Verification**:
  ```bash
  uv run ruff check .
  uv run pytest tests/test_cross_channel_relations.py tests/test_memory_scope_integrity.py tests/test_derivative_visibility.py tests/test_incremental_graph_and_semantic_sync.py tests/test_hub_v2_api_mcp.py tests/test_engineering_guards.py
  ```
