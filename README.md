<p align="center">
  <a href="https://rawmemory.app">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="assets/raw-memory-banner-dark.png" />
      <source media="(prefers-color-scheme: light)" srcset="assets/raw-memory-banner-light.png" />
      <img src="assets/raw-memory-banner.png" alt="Raw Memory — Your full context lives outside chat." width="100%" />
    </picture>
  </a>
</p>

<h1 align="center">Raw Memory</h1>

<p align="center">
  <strong>Your full context lives outside chat.</strong><br />
  Collect voice notes, clipboard items, browser activity, app focus and AI chats on your Mac. Search the original sources and reuse Markdown memories with the assistants you connect.
</p>

<p align="center">
  <a href="https://github.com/rawmemory/raw-memory/actions/workflows/ci.yml"><img src="https://github.com/rawmemory/raw-memory/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-brightgreen.svg" alt="MIT License" /></a>
  <a href="https://github.com/rawmemory/raw-memory/releases"><img src="https://img.shields.io/github/v/release/rawmemory/raw-memory?include_prereleases&label=release" alt="Release" /></a>
  <a href="https://rawmemory.app"><img src="https://img.shields.io/badge/website-rawmemory.app-111111.svg" alt="Website" /></a>
  <a href="benchmarks/results/longmemeval_s_e2e.json"><img src="https://img.shields.io/badge/v0.9_LongMemEval--S_E2E-89.6%25-16a34a.svg" alt="v0.9 LongMemEval-S E2E 89.6%" /></a>
  <a href="benchmarks/README.md"><img src="https://img.shields.io/badge/v0.9_LoCoMo_E2E-76.9%25_4--cat-2563eb.svg" alt="v0.9 LoCoMo E2E 76.9% (4 categories, population-weighted)" /></a>
  <a href="benchmarks/results/baseline_v03_bm25_summary.json"><img src="https://img.shields.io/badge/v0.3_BM25%2BRRF-1.93_ms_p50-0f172a.svg" alt="v0.3 LongMemEval-S lexical BM25+RRF retrieval, 1.93 ms p50" /></a>
</p>

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a> · <a href="https://github.com/rawmemory">Raw Memory Org</a> · <a href="https://github.com/rawmemory/raw-memory/releases">macOS App (.dmg)</a> · <a href="https://rawmemory.app/mcp">CLI &amp; MCP</a> · <a href="https://rawmemory.app/benchmarks">Benchmarks</a> · <a href="https://github.com/rawmemory/awesome-personal-context">Awesome Catalog</a> · <a href="docs/PLUGIN_SDK.md">Plugin SDK</a>
</p>

---

## What's Inside This Repository

The [Raw Memory](https://github.com/rawmemory) project develops the local memory engine and native desktop client here. Features on `main` may differ from packaged [releases](https://github.com/rawmemory/raw-memory/releases).

| Component | Path | What it ships |
| :--- | :--- | :--- |
| **`Raw Memory.app` (macOS 14+)** | [`native/RawMemoryApp/`](native/RawMemoryApp/README.md) | Native SwiftUI menu bar shell, embedded Workbench, Focus capture & signed `.dmg` in [Releases](https://github.com/rawmemory/raw-memory/releases) |
| **Core Engine &amp; CLI / MCP** | [`packages/hub/`](packages/hub/) · [`packages/collectors/`](packages/collectors/) | `L0–L4` SQLite FTS5 Hybrid BM25+RRF engine, Wiki Vault, `~47-token` CLI &amp; 7-Tool Compact MCP |
| **Tiered Local Vault** | [`packages/vault/`](packages/vault/README.md) | Per-record AES-256-GCM encrypted vault with Touch ID approval &amp; origin-bound Blind Fill |
| **Web Workbench &amp; Evals** | [`packages/eval/`](packages/eval/) · [`benchmarks/`](benchmarks/README.md) | Local `:8765` Workbench UI, Connect Agents Studio &amp; LoCoMo / LongMemEval harness |
| **`Read for Agent` Extension** | [`extensions/browser/`](extensions/browser/README.md) | MV3 browser extension with Defuddle extraction, dwell gating &amp; Vault Blind Fill |

---

## Why Raw Memory?

[Try the interoperability walkthrough](docs/INTEROPERABILITY.md) to bind an existing Obsidian or Markdown folder, edit a note, recall it in another agent and check its SHA-256 on disk.

1. **Keep your files on disk.** Raw event logs and the SQLite search index stay on your device. Once a library switches to Markdown, its files are the only source of curated memories and decisions. Older libraries keep their existing format until migrated. Private fields live in a separate encrypted Vault. Storage and retrieval require no vendor cloud.
2. **Trace a memory to its sources.** Memories and decisions link to `evidence_ids`. Inspect the surrounding conversation and see which decisions superseded earlier ones.
3. **Choose your sources and assistants.** Open **Workbench → Connect Agents** and manually connect each local assistant you want to use. Assistants can search eligible records, including [imported AI conversations](channels/ai-chat/README.md), before you create a memory card. Try a [cited brief](docs/context-brief.md) for upcoming events, blockers and confirmed decisions.
4. **Control access to private fields.** The local Vault encrypts each record with AES-256-GCM. Agents can read T1 fields. T2 fields require approval. T3 credentials support operations such as origin-bound Blind Fill without returning the plaintext to the agent.
5. **Add a source.** The app includes 13 optional connectors for files, calendars, mail, project tools and more. Choose a source and its scope to start collecting. [Community plugins](docs/PLUGIN_SDK.md) run in separate processes. WeChat is an optional, separately distributed extension. It is off by default and is excluded from both installers. You can [import an authorized chat export](channels/chat/README.md) without a plugin.

You can pause capture or exclude sites and conversations from future collection. Withdraw a saved record separately to stop it appearing in recall. Upgrading keeps previously restricted records protected. Installing Raw Memory and enabling a source do not connect an assistant or upload that history.

### When context can leave the device

- **Agent inference.** An assistant you connect receives the context it requests. If it uses a hosted model, that provider can receive the snippets even when the CLI or MCP server runs locally.
- **Optional curation.** Check the AutoDream schedule in Today. A fresh standalone Mac install requires you to turn scheduling on. Other setups may already run daily. In `auto` mode it can use an assistant you connected or a loopback model you configured. A connected assistant may use a hosted model. Direct cloud endpoints require explicit selection and exclude device-bound evidence. See the [install guide](docs/AGENT_INSTALL.md) to switch to manual maintenance.
- **Remote access.** [Remote MCP](packages/hub/src/context_hub/remote_mcp.py) requires separate authorization. Device-bound records, restricted history and Vault secrets are excluded. Clients with `knowledge:read` can request Markdown summaries. Folder sync follows your own storage settings.

### Historical answer accuracy

These are project-reported **v0.9 end-to-end (E2E)** results. The reader answered questions using retrieved context. A separate model judged the answers.

| Suite | Accuracy | Reader | Judge |
| --- | --- | --- | --- |
| [LongMemEval-S](benchmarks/results/longmemeval_s_e2e.json) | **89.6%** (448/500, including 30 abstention questions) | Gemini Flash | GPT-4o |
| [LoCoMo Curated](benchmarks/README.md) | **76.9%** (76.94% population-weighted across 4 categories, [392 sampled questions](benchmarks/results/locomo10_curated_e2e_gemini25_gpt4o_judge.json), excluding adversarial questions) | Gemini 2.5 Flash | GPT-4o |

See the [methodology and category weights](benchmarks/README.md). The published reports include summaries and sample errors. Retrieval timing is measured separately below.

---

## Quick Install

### Install the Mac app

On Apple silicon with macOS 14 or later, download [Raw Memory Standalone](https://rawmemory.app/beta) when available. Drag **Raw Memory Standalone.app** to Applications, eject the disk image and open the app. The engine is included. Start with the sample, then select sources and connect an assistant when ready.

Upgrading or moving to another Mac? Quit the earlier app and stop the engine and scheduled writers before backing up the whole library. Keep the Markdown files, hidden `memory/.raw-memory-manifest.json` and source records in the same backup. You can read a copied `.md` file on its own. An assistant needs the original evidence to use a cited card. Restore the complete backup together and keep it separate from any newer library.

If you used both Markdown and the old timeline, check **Memory index → Review earlier notes**. Some of these originals may have been removed on purpose. Only the notes you confirm become new Markdown cards.

### CLI option 1 · Paste 1 Prompt to Your AI Agent

Paste this prompt into **Claude Code, Cursor, Codex, Antigravity, or Windsurf** to verify the installation and choose whether to connect this assistant.

```text
Use https://rawmemory.app/agent-install.md or docs/AGENT_INSTALL.md in https://github.com/rawmemory/raw-memory. Verify the installer and reuse my existing Raw Memory setup if present. Test recall and its source with an isolated sample and report what you verified. Show me where to connect this assistant manually. Ask me about sources and dates before importing private history. Before you generate my first memories or schedule curation, explain what each model receives and wait for my choice. Show me how to open the local Workbench.
```

> Inspect the exact non-destructive step-by-step runbook: **[`docs/AGENT_INSTALL.md`](docs/AGENT_INSTALL.md)** · **[`rawmemory.app/agent-install.md`](https://rawmemory.app/agent-install.md)**

### CLI option 2 · Verified terminal setup (macOS 14+)

Follow [Step 1 of the install guide](docs/AGENT_INSTALL.md). On a fresh Mac, it checks the installer SHA-256 before installing an isolated Python 3.12 runtime and the browser extension. Apple silicon Macs also receive the menu bar app in `~/Applications`. This path skips the clipboard companion, recording skill and background registration.

For an existing CLI, check releases with `raw-memory upgrade --check`. For Raw Memory Standalone, check for a signed standalone release on the [Mac download page](https://rawmemory.app/beta).

### From Source (macOS / Linux / Contributors)

```bash
# 1. Install Python 3.12 + dev dependencies via uv
uv sync --extra dev

# 2. Check available local collectors (read-only)
uv run raw-collectors doctor --collector all --since-days 7

# 3. Run incremental sync for the sources you choose (AI sessions or browser history)
uv run raw-collectors sync --collector ai_chat --since-days 30
uv run raw-collectors sync --collector browser --since-days 7

# 4. Launch the local Human-in-the-Loop Workbench & Connect Agents Studio
uv run raw-memory-eval workbench --port 8765

# 5. Run all lints, JS syntax checks, security/neutrality guards & tests
make check-all
```

---

## Architecture Overview

See **[RFC-0002: Raw Memory & Agent-as-Curator](docs/rfc/0002-hub-v2-agent-curator.md)** and **[RFC-0003: Reflexive Meta Memory Benchmark](docs/rfc/0003-meta-memory-benchmark.md)** for full design specs.

```text
Multi-Channel Capture Matrix + Open Community Connector Bus (.rmplugin)
  ├─ AI Sessions (10 incremental, 4 imports)  ├─ Record for Agent (iOS/Watch + local SenseVoice skill)
  ├─ Clip for Agent (macOS lossless PNG)     ├─ Read for Agent (Chrome/Arc/Safari + MV3 Defuddle + Blind Fill)
  ├─ Focus for Agent (macOS active windows)  ├─ Vault for Agent (AES-256-GCM T1/T2/T3 + Touch ID Broker)
  └─ Community Connectors (.rmplugin isolated daemons -> local bus POST /api/v2/events/batch)
                       │
                       ▼
Raw Memory Engine:
  L0 raw/ (immutable archive) + L0.5 blobs/
  ──► hub.sqlite3 (full-text search, optional vectors, episodes and evidence links)
  ──► memory/ (editable Markdown memories, project profiles and decisions)
  ──► memory/MEMORY.md (up to 200 lines linking to current cards)
  ──► Source checks (current citations, withdrawn records, superseded decisions)
  ──► Workbench (:8765), CLI and manually connected assistants via MCP or Skill
```

---

## Core Modules & Product Family

| Layer / Module | Path / Entry | Status | Core Capabilities |
| :--- | :--- | :---: | :--- |
| **Raw Memory Hub** | [`packages/hub/`](packages/hub/README.md) · `raw-memory` | ✅ Active | L0–L4 storage, Hybrid BM25+RRF, Project Profiles, Wiki v6, bi-temporal decisions, 7-tool Compact MCP |
| **Raw Memory.app** | [`native/RawMemoryApp/`](native/RawMemoryApp/README.md) | ✅ Active | Lightweight native macOS menu bar guardian, app-owned engine lifecycle (TCC attribution), EventKit Calendar/Reminders, Touch ID Vault approvals, CPU/RSS/Low Power Mode monitor |
| **Eval & Workbench** | [`packages/eval/`](packages/eval/) · `raw-memory-eval` | ✅ Active | Local HITL Workbench (`:8765`), Connect Agents Studio, Today Timeline, Feed Diffs, LoCoMo / LongMemEval / RFC-0003 Meta Benchmarks |
| **Vault for Agent** | [`packages/vault/`](packages/vault/README.md) · `raw-vault` | ✅ Active | Isolated per-record AES-256-GCM SQLite vault, T1/T2/T3 broker, native Touch ID approval, origin-bound Blind Fill & redacted `raw-vault run` |
| **Read for Agent** | [`extensions/browser/`](extensions/browser/README.md) + `browser.py` | ✅ Active | WAL lock-free browser history + MV3 v0.5.0 Defuddle reader, 3-layer dwell tracker, banking/incognito firewall & origin-bound Blind Fill |
| **AI Sessions & Focus** | [AI chat sources](channels/ai-chat/README.md) · [collectors](packages/collectors/src/context_collectors/) | ✅ Active | 10 incremental AI chat providers (No-Echo), 4 web archive file imports, macOS focus, clipboard and audio |
| **Connector Plugins** | [`docs/PLUGIN_SDK.md`](docs/PLUGIN_SDK.md) | ✅ Active | Open `.rmplugin` protocol, Zip-Slip hardened installer, optional community `registry.json` catalogs, `scaffold`/`validate`/`pack` CLI |
| **Companion Apps** | [`Record for Agent`](https://apps.apple.com/us/app/record-for-agent/id6831018336) · [`record-for-agent-skill`](https://github.com/rawmemory/record-for-agent-skill) | ✅ Live (`v1.1.3`) | Free Apple Watch/iPhone voice capture (native iCloud Drive sync + Watch-side AAC) + MIT zero-API SenseVoice-Small & 3D-Speaker diarization skill |

---

## Historical retrieval benchmarks

LongMemEval-S retrieval latency depends on the engine configuration. These measurements exclude agent inference and MCP connection time.

- The **v0.3 lexical BM25+RRF** baseline recorded [1.929 ms p50 (≈1.93 ms)](benchmarks/results/baseline_v03_bm25_summary.json).
- The **v0.8 semantic retrieval and reranking** run recorded [2,796.24 ms p50](benchmarks/results/longmemeval_s.md).

| Retrieval suite | Scored questions | [v0.2 baseline](benchmarks/results/baseline_v02_summary.json) | [v0.3 lexical BM25+RRF](benchmarks/results/baseline_v03_bm25_summary.json) | v0.3 p50 |
| :--- | ---: | ---: | ---: | ---: |
| LongMemEval-S | 470 | Session R@5 3.2% | Session R@5 96.6% · Turn R@5 77.0% | [1.93 ms](benchmarks/results/baseline_v03_bm25_summary.json) |
| LongMemEval-Oracle | 470 | Session R@5 3.2% | Session R@1 100% · Turn R@5 84.3% | 0.64 ms |
| LoCoMo Curated | 1,982 | R@5 0.1% | R@5 61.25% · R@10 72.5% | 2.04 ms |

The [Reflexive Meta scorecard](benchmarks/results/reflexive_meta.md) separately measures stale decisions and recall on 18 synthetic cases. To run the current LongMemEval-S retrieval harness without the E2E reader or judge, use the following commands.

```bash
uv run raw-memory-eval bench download --suite longmemeval-s
uv run raw-memory-eval bench run --suite longmemeval-s
```

---

## Connect Your AI Agent (1-Click Studio or Standard MCP)

Open **Workbench → Connect Agents** at `http://127.0.0.1:8765/`. Choose one client, review the settings and connect it. Start a new conversation to verify recall. On `main`, the [11 agent integration presets](docs/AGENT_INSTALL.md) default to **9 CLI Skill** and **2 Lite MCP** installations. Nine support automatic MCP configuration. DeepSeek Harness and WorkBuddy require manual MCP setup.

For builds with `raw-memory agent verify`, see [connecting and verifying individual clients](docs/agent-connections.md) to test Codex and a second assistant against the same library.

For an optional Compact MCP connection in a client that uses `mcpServers`, replace `<HOME>` with your absolute home directory in this macOS installer example.

```json
{
  "mcpServers": {
    "raw-memory": {
      "command": "<HOME>/.local/share/context-hub-v2/runtime/bin/raw-memory",
      "args": ["mcp", "--profile", "compact"]
    }
  }
}
```

Compact profile exposes **7 high-signal tools** designed to prevent context rot ([full MCP guide & client configs](https://rawmemory.app/mcp)):
`recall_memory` · `remember` · `expand_evidence` · `find_related` · `consolidate_memory` · `vault_read` · `vault_request`

### Glama MCP Server Listing

Browse Raw Memory's MCP metadata and quality score on **[Glama](https://glama.ai/mcp/servers/rawmemory/raw-memory)**, or test the server tools with [MCP Inspector](https://glama.ai/mcp/inspector):

[![Raw Memory MCP server – quality and maintenance score on Glama](https://glama.ai/mcp/servers/rawmemory/raw-memory/badges/card.svg)](https://glama.ai/mcp/servers/rawmemory/raw-memory)

---

## Documentation, Community & Security

- **RFCs & Specs**: [RFC-0002 (Hub & Agent-as-Curator)](docs/rfc/0002-hub-v2-agent-curator.md) · [RFC-0003 (Reflexive Meta Benchmark)](docs/rfc/0003-meta-memory-benchmark.md) · [Event Schema](schema/context-event.schema.json) · [Connector Plugin SDK](docs/PLUGIN_SDK.md) · [Roadmap](ROADMAP.md)
- [Rehearse a historical rebuild on an isolated snapshot](docs/HISTORICAL_DREAM.md) and review the evidence before applying changes.
- **Research Library**: [Research Index](docs/research/README.md) · [28 Open-Source Projects Digest](docs/research/projects-digest.md) · [22 Papers & Blogs Digest](docs/research/papers-blogs-digest.md)
- **Community & Governance**: [Contributing Guide](CONTRIBUTING.md) · [Security Policy](SECURITY.md) · [Code of Conduct](CODE_OF_CONDUCT.md) · [GitHub Discussions](https://github.com/rawmemory/raw-memory/discussions)

---

## Raw Memory Ecosystem

| Repository | Scope | Description |
| :--- | :---: | :--- |
| **[rawmemory/raw-memory](https://github.com/rawmemory/raw-memory)** | Core + App | Flagship local-first memory engine, `Raw Memory.app`, `Read for Agent`, CLI/MCP &amp; Touch ID Vault *(you are here)* |
| **[rawmemory/awesome-personal-context](https://github.com/rawmemory/awesome-personal-context)** | Open Research | Strictly curated, human-reviewed catalog of 73+ Personal Context systems across the 4-stage loop |
| **[rawmemory/record-for-agent-skill](https://github.com/rawmemory/record-for-agent-skill)** | Official Skill | Zero-API SenseVoice transcription &amp; 3D-Speaker diarization skill for [Record for Agent (iOS/Watch)](https://apps.apple.com/us/app/record-for-agent/id6831018336) |
| **[BENZEMA216/rawmemory-connectors](https://github.com/BENZEMA216/rawmemory-connectors)** · **[Registry](https://github.com/BENZEMA216/rawmemory-connectors-registry)** | Community | Independent `.rmplugin` connectors &amp; SHA-256 verified directory (isolated outside core for neutrality) |

## License

Released under the **[MIT License](LICENSE)**. Copyright © 2026 Raw Memory Contributors (Shenzhen Shuxing Technology Co., Ltd.).
