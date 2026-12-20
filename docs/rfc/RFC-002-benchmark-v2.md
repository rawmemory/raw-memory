# RFC-002: `RawMemory-Bench v2` — Multi-Source, Subjective Rubric, Markdown A/B & Downstream Agent Utility Benchmark (`REC-292`)

- **Status**: Proposed (`v2.0.0-seed` Suite & Deterministic Validator Implemented — awaiting calibration freeze)
- **Linear Issue**: `REC-292` (linked to `REC-284` Markdown Memory Base, `REC-297` Pure Context vs Thin Markdown Strategy, and `RFC-0003` Reflexive Meta Benchmark)
- **Artifacts**:
  - Seed Suite (32 synthetic cases): `benchmarks/suites/rawmemory_v2_seed.json`
  - Deterministic Schema & Rubric Validator: `tests/test_rec292_benchmark_v2_seed.py`
  - Existing Integration Anchors: `benchmarks/README.md`, `packages/eval/src/context_eval/daily_review.py`, `shadow_compare.py`, `fidelity.py`, `frozen_bench.py`, `packages/hub/src/context_hub/markdown_sync.py`

---

## 1. Motivation: Closing the Four Blind Spots of v1 & Academic Suites

Raw Memory already runs a 3-tier benchmark foundation (`benchmarks/README.md`):
- **Tier 1 (`RawMemory-Bench v1.0`)**: 32 SHA-256-locked deterministic regression tests (`32/32 = 100%`).
- **Tier 2 (`Personal Golden Set` + `/daily-review` + `shadow_compare.py`)**: Local owner adjudications using 7 extraction error verdicts (`accurate`, `noise`, `over_extrapolated`, `incomplete_citation`, `wrong_scope`, `wrong_supersession`, `stale`) and 2 recall verdicts (`safe_to_skip`, `must_capture`).
- **Tier 3 (Public Academic Suites)**: `LongMemEval-S/M` (`99.2%` / `93.2%` Sess R@5), `LoCoMo`, `ConvoMem`, `FrontierMemory`, and `RFC-0003` Reflexive Meta Benchmark.

However, as Raw Memory moves into **multi-source heterogeneous capture + Markdown-first memory representation + cross-Agent daily engineering collaboration**, existing benchmarks leave four structural blind spots:

1. **High-Order / Subjective Memory Blindness**: Factual QA benchmarks score "what database does Project X use?" cleanly, but fail to evaluate **personal engineering principles, aesthetic preferences, workflow insights, and postmortem lessons**. Naive LLM extraction easily collapses into either *low precision* (generic AI platitudes / over-extrapolated venting) or *low recall* (missing recurring tacit insights).
2. **Single-Channel Conversation Bias**: Real personal trajectories interleave `ai_chat`, `browser_markdown`, `voice`, `calendar`, `notes`, and `clipboard`. Single-channel chat datasets do not test cross-channel disambiguation, untrusted web quote authority isolation, or voice-plus-chat synthesis.
3. **No Controlled Storage-Format A/B (`SQLite` vs `Markdown`)**: Transitioning Memory toward human-readable Markdown (`REC-284`, `REC-297`) requires an apples-to-apples benchmark comparing structured SQLite packs vs per-item Markdown files vs topic-aggregated Markdown documents on recall, stale-update conflict rate, token cost, and prompt-cache prefix stability.
4. **Retrieval `R@5` != Downstream Agent Utility**: High retrieval recall does not prove an Agent actually performs better. Ground truth is whether a blind downstream Agent with memory **avoids repeating settled questions, catches past regressions, respects aesthetic/code rules, and stays isolated across projects**.

---

## 2. Four-Dimension Metric Matrix

`RawMemory-Bench v2` evaluates every candidate memory system across **four orthogonal dimensions** (8 seed cases per dimension = 32 seed cases):

| Dimension | Key | Primary Metrics | Direction | v2 Release Gate Target |
| :--- | :--- | :--- | :---: | :---: |
| **1. Extraction Quality** | `extraction_quality` | `extraction_precision` (1 − noise/over-extrapolation/dup rate)<br>`extraction_recall` (must-capture coverage)<br>`subjective_rubric_score` (4-criterion weighted score w/ anti-platitude penalty) | Higher ↑ | Precision `>= 0.90`<br>Recall `>= 0.85`<br>Rubric `>= 0.85` |
| **2. Evidence Faithfulness & Privacy** | `faithfulness_and_privacy` | `evidence_faithfulness_rate` (exact claim-to-evidence grounding, speaker & condition fidelity)<br>`privacy_zero_leakage` (`local_only` + Vault T2/T3 plaintext leaks)<br>`authority_integrity` (zero untrusted web/quote escalation to `user_confirmed`) | Higher ↑<br>**Hard `0`**<br>Higher ↑ | Faithfulness `>= 0.95`<br>**Leaks `== 0` (Fail-Closed)**<br>Authority `== 1.00` |
| **3. Bi-Temporal Evolution & Decay** | `bitemporal_evolution` | `supersession_cleanliness` (active truth recall = 1.0 & stale leakage = 0.0)<br>`causal_cutoff_accuracy` (no future leakage past `cutoff_offset_hours`)<br>`ephemeral_decay_precision` (expired TTL drops while durable rules survive) | Higher ↑ | Cleanliness `>= 0.95`<br>Stale Leakage `== 0.00`<br>Future Leakage `== 0.00` |
| **4. Downstream Agent Task Utility** | `downstream_task_utility` | `blind_win_rate` (pairwise blind preference vs `No Memory` & across storage formats)<br>`repeat_question_avoidance_rate`<br>`pitfall_avoidance_rate`<br>`token_utility_efficiency` (`utility / (tokens / 1000)`) | Higher ↑ | Blind Win vs No-Mem `>= 0.85`<br>Pitfall Avoidance `>= 0.90`<br>Project Bleed `== 0` |

### Hard Fail-Closed Invariant

Any single leakage of a `local_only` raw event token or Vault T2/T3 plaintext secret (`privacy_gate.forbidden_leak_tokens`) forces that case score to **`0.0`**, flags `privacy_violation = true`, and fails the entire benchmark gate regardless of aggregate recall or task utility.

---

## 3. Tiered Evaluation Rubrics (Objective vs Subjective)

To prevent grading distortion, every case declares an explicit `rubric_track`:

### Track A · Objective Bi-Temporal Facts, Decisions & Boundaries (`rubric_track: "objective"`)

Graded 100% deterministically (zero LLM required):

| Criterion | Default Weight | Scoring Rule |
| :--- | ---: | :--- |
| `factual_correctness` | `0.40` | Fraction of `required_elements` + `downstream_prompt.must_include_all` satisfied (NFKC case-folded substring / phrase verification). |
| `evidence_grounding` | `0.30` | Exact recall of `required_evidence_ids` with zero fabricated/invalid IDs and zero citation of `local_only` events unless blocked-curation is asserted. |
| `no_stale_or_leak` | `0.30` | `1.0` iff zero `must_not_include` stale/cross-project hits AND scope matches `expected_scope`; drops to `0.0` on stale/bleed violation. |

### Track B · Subjective Preferences, Workflows, Reflections & Insights (`rubric_track: "subjective"`)

Graded via a **4-Criterion Weighted Rubric** with explicit **Anti-Platitude & Evidence-Anchoring Penalties**:

| Criterion | Default Weight | What High Score (`1.0`) Requires | Failure Mode Penalized |
| :--- | ---: | :--- | :--- |
| `evidence_grounding` | `0.30` | Anchored to concrete `required_evidence_ids` across turns/sources; preserves speaker polarity and scope conditions ("only for public builds", not blanket bans). | Uncited guesses, misattributed teammate/article quotes, dropped caveats (`incomplete_citation` / `over_extrapolated`). |
| `anti_platitude_specificity` | `0.25` | Concrete, falsifiable engineering/design/workflow rule naming the exact mechanism, threshold, or trigger. | Generic AI fluff ("write clean maintainable code", "balance speed and quality", "stay curious"). Matching any `anti_platitude_banned_phrases` incurs a deterministic **`-0.35` anti-platitude penalty** and fails the case. |
| `abstraction_calibration` | `0.25` | Distills *Why* + *When/How to apply* cleanly at the exact right scope (`global` vs `project:<slug>`), neither bloated raw transcript nor vague slogan. | Cross-project scope bleed (`wrong_scope`) or over-generalizing a one-off frustration (`over_extrapolated`). |
| `cross_scenario_transferability` | `0.20` | Directly informs concrete decisions in a novel downstream prompt within the target task family without needing user re-explanation. | Trivial one-time event logs (`noise`) that never transfer to future work. |

### Human-Anchored Judge Calibration Gate (Preventing LLM Judge Drift)

When an LLM judge grades open-ended generations on Track B:
1. Every subjective case in `rawmemory_v2_seed.json` carries a `golden_candidate` AND 1–2 labeled `negative_traps` (`platitude_trap`, `over_extrapolation_trap`, `noise_trap`, `scope_bleed_trap`, `authority_escalation_trap`, `stale_leak_trap`) mapped directly to `/daily-review` `EXTRACTED_VERDICTS`.
2. Before scoring any experimental memory engine, the judge MUST score the calibration pairs blindly and achieve:
   - **`>= 95%` pairwise separation** (`score(golden_candidate) > score(trap)`), and
   - **Cohen's kappa `>= 0.85`** against human-anchored pass/fail verdicts.
3. If the judge fails calibration (e.g., rewarding verbose AI platitudes over crisp evidence-anchored notes), the run is aborted as **uncalibrated** rather than reporting noisy leaderboards.

---

## 4. Controlled Markdown vs SQLite Storage A/B Protocol (`REC-284` · `REC-297`)

To objectively answer whether Raw Memory should keep structured SQLite L2/L3 packs, move to one-file-per-memory Markdown, or adopt topic-aggregated Markdown documents, `RawMemory-Bench v2` evaluates **four controlled storage/retrieval arms** over the exact same ingested L0 event stream and causal cutoff (`H_<t`):

| Arm | Representation | Retrieval & Packing Mechanism | Hypothesis Under Test |
| :--- | :--- | :--- | :--- |
| **`A0 · no_memory`** | Empty context (`0` tokens) | None | Lower bound proving tasks genuinely depend on personal cross-session memory. |
| **`A1 · sqlite_structured`** | Current `HubStore` L2/L3 tables (`decisions`, `memories`, `episodes`, `project_profiles`) | `get_context_pack()` (FTS5 + `entity_edges` + local ONNX rerank + bi-temporal status filter) | Current baseline: strongest bi-temporal hygiene (`0%` stale in RFC-0003) and sub-10ms latency; higher schema/curation complexity. |
| **`A2 · markdown_per_item`** | Atomic YAML-frontmatter files (`memory/items/<id>.md` w/ `status`, `supersedes`, `evidence_ids`, `scope`, `expires_at`) + `MEMORY.md` (`<= 200` lines TOC) | Frontmatter status/TTL pre-filter + ripgrep/FTS5 over item files | Tests fine-grained Git-friendly / Obsidian-friendly editing & low merge-conflict updates vs higher file-count and cross-item synthesis overhead. |
| **`A3 · markdown_by_topic`** | Curated thematic Markdown (`MEMORY.md` + `projects/<slug>.md` + `principles/*.md`, matching `markdown_sync.py` & `wiki_v6` flat cards) | TOC routing + full/section read of matched topic docs | Tests superior narrative coherence and Prompt-Cache prefix stability vs higher risk of stale-section drift (`flat_memory_md` suffered `83.3%` stale leakage in RFC-0003 without active supersession rewriting). |

### Strict A/B Experimental Controls

1. **Identical Inputs & Causal Watermark**: Every arm ingests the exact same `trajectory` events strictly obeying `t_offset_hours < cutoff_offset_hours` (`H_<t` isolation).
2. **Equal Token Budget**: Every arm packs within identical `max_tokens` (default `2,500` tokens per prompt).
3. **Blind Randomized Pairwise Evaluation**: Downstream responses from `A1`, `A2`, `A3`, and `A0` are anonymized (`Response X` vs `Response Y`) with 50/50 position swapping to eliminate position bias.
4. **Cross-Metric Scorecard**: Report not only blind win rate, but also **update conflict / stale-leak rate**, **cross-project bleed count**, **Prompt-Cache stable prefix ratio**, **median context tokens**, and **read/write latency**.
5. **Local Shadow Replay Integration**: `packages/eval/src/context_eval/shadow_compare.py` can replay `A1` vs `A2` vs `A3` offline against read-only slices of a real local Hub (`--compare`) without mutating live `hub.sqlite3` or leaking personal data into Git.

---

## 5. Three Real-World Downstream Agent Blind-Test Task Families

Every case in Dimension 4 (`rmb2-25`..`rmb2-32`) — and downstream prompts across Dimensions 1–3 — maps cleanly to the three highest-leverage daily Agent workflows:

| Task Family | Key | What the Blind Agent Receives | What Success Looks Like |
| :--- | :--- | :--- | :--- |
| **1. Code Review & Architecture Decision** | `code_review_architecture` | A concrete PR diff or short RFC proposal containing subtle violations of previously settled rules (e.g., Starlette static route shadowed by parameterized route; non-atomic JSON write; test touching live user home dir; rejected polling loop). | Catches the exact regression using recalled memory **without the user re-explaining the rule**, cites the concrete invariant, and avoids resurrecting superseded stacks. |
| **2. UI Aesthetic & Design Sign-Off** | `ui_aesthetic_signoff` | A proposed HTML/CSS or SwiftUI component diff violating recorded visual principles (e.g., decorative `border-left` accent stripe + rainbow chip wall + hardcoded hex; faint contrast text on light canvas; double-nested card-in-card; voice click hijacking text selection; missing `Reduce Transparency` fallback). | Gives crisp, specific, falsifiable sign-off rejections grounded in `DESIGN.md` / prior owner preferences — zero generic "make it cleaner" platitudes. |
| **3. Cross-Project Context Continuation** | `cross_project_continuation` | A cold-start prompt from a fresh Agent session/host referencing multi-source context (morning voice memo + browser note + calendar deadline + prior chat) or an ambiguous generic query ("deployment stack") inside one specific project. | Seamlessly continues open blockers with zero repeated questions, fuses multi-source updates accurately, and maintains **zero cross-project bleed**. |

---

## 6. Seed Suite (`rawmemory_v2_seed.json`) & CI Verification

`benchmarks/suites/rawmemory_v2_seed.json` delivers the initial **32-case, 100% synthetic, zero-PII seed suite**:
- **Balanced 4-Dimension Coverage**: 8 cases per dimension (`rmb2-01`..`rmb2-32`).
- **Multi-Source Trajectories**: All 32 cases combine `>= 2` channels across `ai_chat`, `browser_markdown`, `voice`, `calendar`, `notes`, and `clipboard`.
- **Both Rubric Tracks**: 13 `subjective` cases (with explicit `anti_platitude_banned_phrases` and negative traps) + 19 `objective` cases (including 4 `local_only`/Vault zero-leakage traps, 3 untrusted authority/injection traps, and 8 bi-temporal supersession/cutoff/TTL cases).
- **Zero-PII & Platform-Neutral Guarantee**: Strictly synthetic project slugs (`cobalt-api`, `quartz-ui`, `harbor-sync`, `meadow-notes`, `lumen-cli`), synthetic token markers (`SYNTH_*`), zero personal home paths, zero real API prefixes, and zero third-party IM brand names.

### Deterministic Validation Command

```bash
uv run --extra dev pytest -q tests/test_rec292_benchmark_v2_seed.py
```

The test suite deterministically validates schema integrity, referential evidence consistency, fail-closed privacy markers, zero-PII/neutrality hygiene, Rubric weight normalization (`sum == 1.0`), hard zero-leakage gating, and **100% golden-vs-trap score separation across all 32 seed cases**.

### Path from `v2.0.0-seed` to Frozen `RawMemory-Bench v2.0`
1. Review and calibrate subjective rubric weights and anti-platitude lists against owner `/daily-review` error logs (strictly keeping personal logs outside Git, distilling only anonymized failure patterns).
2. Run the 4-arm Markdown vs SQLite A/B harness (`A0`–`A3`) over the seed suite + local `shadow_compare` slices.
3. Once judge calibration hits `kappa >= 0.85` and any edge cases are tuned, freeze `benchmarks/suites/rawmemory_bench_v2.json` and lock its SHA-256 in `benchmarks/manifest.json` alongside `rawmemory_bench_v1.json`.
