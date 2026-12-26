# Raw Memory — Automated Agent Install, First-Time Memory Generation & Ongoing Maintenance Runbook

> Canonical hosted copy: `https://rawmemory.app/agent-install.md`
> Repository: `https://github.com/rawmemory/raw-memory` (MIT, local-first)

Help the user install or reuse **Raw Memory** on their computer. Start with a sample. Importing history and maintaining it over time are optional.

## How to Talk to the User (Friendly Guide Rules)

- **Act like a warm, thoughtful product guide — not a noisy install script**: Reply in the user's language, keep status updates concise, and avoid internal engineering jargon (`L0/L1/L3`, `SQLite WAL`, `FTS5`, `BM25`, `TCC`).
- **Ask, don't overwhelm**: At Step 6, ask **at most 3 short, easy, skippable questions** to personalize their first memory generation and ongoing maintenance rhythm instead of dumping a wall of manual steps.
- **Safety & Non-Destructive Guardrails**:
  - **Never delete or overwrite** existing user data in `~/.local/share/context-hub-v2` (Hub SQLite, raw archives, or encrypted Vault).
  - **Never ask for cloud LLM API keys during setup.** Local storage and retrieval require no vendor cloud. Hosted inference may use a subscription, quota or paid API.
  - **Never hang on OS permission prompts or `sudo`** — if macOS permissions (Accessibility, Full Disk Access, Calendar) are needed, skip cleanly and mention them only as optional later steps.
  - **Never blindly edit `~/.zshrc` or `~/.bashrc`** unless the user explicitly asks; use absolute binary paths during setup.

---

## Explain data flow before installation

- Keep raw logs and the SQLite search index on disk. Once a library switches to Markdown, its files are the only source of curated memories and decisions. Leave older libraries in their existing format unless migration is requested. Credentials use the separate encrypted Vault. Search runs on the computer. Folder sync follows the user’s storage settings.
- The user selects sources, then manually connects each local assistant. Enabling capture never connects an assistant or uploads the archive. After connection, the assistant can retrieve eligible raw records even before a memory card exists. A hosted model may receive retrieved excerpts. Explain how to pause capture, exclude a site or conversation, and withdraw stored records. Previously restricted history remains protected. Keep recall output out of chat unless the user wants it shared.
- The app includes 13 optional connectors. Select each source and its scope with the user before starting it. Separately distributed desktop chat extensions stay out of both installers.
- The [default AutoDream configuration](https://github.com/rawmemory/raw-memory/blob/main/packages/hub/src/context_hub/dream_runner.py) enables scheduling, but a fresh standalone Mac install has no nightly job until the user enables one in Today. In `auto` mode only a manually connected, supported CLI or an explicitly configured loopback model is eligible. When neither is ready, curation waits. A connected CLI may send a brief to its provider. Direct cloud endpoints need explicit selection and exclude device-bound records. The [macOS installer](https://github.com/rawmemory/raw-memory/blob/main/scripts/install-beta.sh) can register a nightly job when scheduling is requested. Step 1A skips new schedules and preserves existing ones. Check the settings before syncing and explain the manual option in Step 8.
- [Remote MCP](https://github.com/rawmemory/raw-memory/blob/main/packages/hub/src/context_hub/remote_mcp.py) requires separate authorization. Device-bound records, restricted history and encrypted Vault secrets stay out of Remote MCP. A client with `knowledge:read` can still request Markdown summaries.

The optional [edge bridge](https://github.com/rawmemory/raw-memory/blob/main/docs/context-brief.md) accepts cited reads only when both endpoints
are compatible and explicitly connected. Confirm the advertised tool schemas before
sending any query. A direct local HTTP connection takes `id` for pinned evidence.
The edge uses `record_id`. Both require the matching `stamp`. Missing or unreachable
bridges must leave the schedule unknown. Never create a tunnel as part of local setup.

## Step 1 · Reuse a working installation or verify a first install

Work on the intended computer. Installing the engine, connecting this assistant, importing private history, scheduling background work and upgrading are separate choices. A verified sample is a useful stopping point. Request only the network and destination access needed for the selected step. If access is denied, leave existing files alone and show [Terminal setup](https://rawmemory.app/beta#terminal) or [中文终端安装](https://rawmemory.app/zh/beta#terminal). Do not create a wrapper, retry through another process, or request blanket access. Describe the failed step without personal paths, message text or tokens.

Check `uname -s`, `uname -m` and the installation the user actually uses. An app named **Raw Memory Standalone** includes its own engine. Use its sample and check the [Mac release page](https://rawmemory.app/beta) for a signed standalone update. Leave its bundle intact. An installed CLI runtime or a trusted source checkout follows the separate paths below.

If the user runs **Raw Memory Standalone.app**, stay in its Workbench. A missing external CLI is expected. Do not install a second engine. The standalone app has no Launch at Login switch. Capture stops on quit and must be selected again on the next launch.

**Standalone route.** Try the built-in sample, follow one citation to its source, and remove the sample when finished. Use **Today** for review and scheduling, and **Connect Agents** only if the user wants a connection. Skip the terminal commands and external runtime paths in Steps 1–8. Continue with Step 9 and report only the checks you completed in Workbench.

Before switching versions, quit the previous app, stop the engine and scheduled writers, then back up the entire library. When moving between machines, preserve the source records, Markdown files and hidden `memory/.raw-memory-manifest.json` together. If references are unavailable, keep the original files and ask the owner to locate the complete backup. Never overwrite a newer library with an older manifest or remove citations to make a card appear active.

If an older timeline and a Markdown folder were used together, the owner can choose **Memory index → Review earlier notes** (记忆目录 → 核对旧版手记). This step is optional. Only the owner can distinguish a missing card from a deliberately removed file. Never approve or dismiss those notes on the owner's behalf.

### Path A · Apple silicon or Intel Mac

The installer writes an isolated Python runtime, local CLI links and the browser extension. On Apple silicon it also places the menu bar app under `~/Applications`. It may need GitHub or the release mirror, PyPI and a Python runtime download. This first-install command leaves the app closed and skips the clipboard companion, recording skill and new schedules. Keep any existing connections or schedules intact.

Review the installer and the expected digest from the trusted release before proceeding. The digest below binds this guide to specific installer bytes. A hash from the same server alone does not authenticate a publisher. If the release and guide disagree, stop before running **any** downloaded code, including `--help`. Do not replace the expected hash with one obtained from the download. Use a trusted, matching release or wait for publication to finish.

```bash
RM_DATA="${CONTEXT_HUB_DATA_DIR:-$HOME/.local/share/context-hub-v2}"
RM_BIN="$RM_DATA/runtime/bin"
(
  set -eu
  umask 077
  [ "$(uname -s)" = Darwin ] || exit 1
  case "$(uname -m)" in arm64|x86_64) ;; *) exit 1 ;; esac
  case "$RM_DATA" in /*) ;; *) exit 1 ;; esac
  if [ -L "$RM_DATA/runtime" ]; then echo "Check the runtime link first" >&2; exit 1; fi
  if [ -e "$RM_DATA/runtime" ]; then
    "$RM_BIN/raw-memory" --version
    exit 0
  fi
  unset BASH_ENV ENV RAWMEMORY_BASE_URL RAWMEMORY_FALLBACK_BASE_URL RAWMEMORY_RELEASE_TAG
  unset RAWMEMORY_RELEASE_REPO RAWMEMORY_MV3_FILE RAWMEMORY_BIN_DIR
  setup="$(mktemp -d)" || exit 1
  trap 'rm -rf "$setup"' EXIT
  installer="$setup/install-beta.sh"
  expected_sha256="4857da99757fd2a01a2afaabb775646404c8194b12a578d9f5bc5d86d4be380b"
  curl -q --proto '=https' --proto-redir '=https' -fsSL --max-time 90 \
    -o "$installer" https://rawmemory.app/install || exit 1
  actual="$(shasum -a 256 < "$installer")" || exit 1
  if [ "${actual%% *}" != "$expected_sha256" ]; then
    echo "Installer SHA-256 mismatch. Check the release and guide." >&2
    exit 1
  fi
  bash "$installer" --no-launch --skip-clip --skip-skill \
    --data-dir "$RM_DATA" --apps-dir "$HOME/Applications" || exit 1
  "$RM_BIN/raw-memory" --version
)
```

Treat a failed version check or an inaccessible runtime as a repair issue. Never overwrite a broken installation or treat a denial as a missing directory. Keep `RM_BIN` and `RM_DATA` for subsequent commands. To check an **existing CLI** for updates, use `"$RM_BIN/raw-memory" upgrade --check`. Preview the plan with `"$RM_BIN/raw-memory" upgrade --dry-run --skip-app`. Apply only after the user has approved the release and destinations. The `--skip-app` option keeps desktop bundles untouched.

### Path B · Linux or a requested source installation

Use an existing reviewed checkout and a trusted local [uv](https://docs.astral.sh/uv/getting-started/installation/). For a new checkout, obtain the expected full commit ID independently from the chosen release and set `EXPECTED_COMMIT` first. Never switch to a source build to bypass a denied install. Stop if the checkout exists, the commit differs, or the lock is stale.

```bash
RM_DATA="${CONTEXT_HUB_DATA_DIR:-$HOME/.local/share/context-hub-v2}"
RM_BIN="$HOME/raw-memory/.venv/bin"
(
  set -eu
  : "${EXPECTED_COMMIT:?Set the reviewed release commit first}"
  [ ! -e "$HOME/raw-memory" ] && [ ! -L "$HOME/raw-memory" ] || exit 1
  git clone https://github.com/rawmemory/raw-memory.git --no-checkout "$HOME/raw-memory"
  cd "$HOME/raw-memory"
  [ "$(git rev-parse --verify --end-of-options "$EXPECTED_COMMIT^{commit}")" = "$EXPECTED_COMMIT" ] || exit 1
  git checkout --detach "$EXPECTED_COMMIT"
  uv sync --locked
)
```

## Step 2 · Verify retrieval and its source in a disposable sample

Run this check before reading, discovering or importing personal records. It uses an empty home and a separate Hub. A successful command with zero hits does not count. Stop on failure and keep the user's own Hub untouched.

```bash
(
  set -eu
  sample="$(mktemp -d)"
  trap 'rm -rf "$sample"' EXIT
  export HOME="$sample" CONTEXT_HUB_DATA_DIR="$sample/hub"
  export RAW_MEMORY_DISABLE_WARMUP=1 RAWMEMORY_UPDATE_CHECK_DISABLED=1 RAWMEMORY_TELEMETRY_DISABLED=1
  "$RM_BIN/raw-memory" --data-dir "$sample/hub" seed-demo >/dev/null
  "$RM_BIN/raw-memory" --data-dir "$sample/hub" recall Defuddle --json >"$sample/hit.json"
  "$RM_BIN/raw-memory" --data-dir "$sample/hub" expand ev_demo_browser_01 \
    --level raw --budget 400 --json >"$sample/source.json"
  "$RM_BIN/python" - "$sample" <<'CHECK_PY'
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
hits = json.loads((root / "hit.json").read_text()).get("raw_evidence", [])
source = json.loads((root / "source.json").read_text()).get("record") or {}
match = any(hit.get("id") == "ev_demo_browser_01" == source.get("id") for hit in hits)
if not match or "url:https://github.com/kepano/defuddle" not in source.get("anchors", []):
    sys.exit("Sample evidence missing")
print("Sample verified: Defuddle → ev_demo_browser_01 → github.com/kepano/defuddle")
CHECK_PY
)
```

If the user wants to connect this assistant without importing private history, skip to Step 4. Check an already-running local Workbench with `curl -q --noproxy '*' -fsS --max-time 3 http://127.0.0.1:8765/api/v2/health`. Use its API only when you know the server belongs to this installation. A response from this port alone does not verify a client connection. For a manual local Workbench, run `RAW_MEMORY_DISABLE_WARMUP=1 "$RM_BIN/raw-memory-eval" workbench --host 127.0.0.1 --port 8765` only if requested. Keep the terminal open while using it.

### Optional background operation

Opening the menu bar app or starting collectors can read multiple sources. Explain the scope before enabling automatic collection. For a user who requests it, the Apple silicon menu bar app supports **Launch at Login**. On Intel Mac or a macOS source installation, review `raw-collectors service install --port 8765` and the installed version's schedule settings first. On Linux, use a reviewed `systemd --user` service only if explicitly requested. Never overwrite an existing service file. Keep the CLI usable when background operation is declined.

## Step 3 · Optional import with agreed sources and dates

Confirm the source and date range **before** running a collector or inspecting private history. Use the installed collector's help to check filters. If a requested provider cannot be isolated from other providers, stop and offer a narrower file import. For a one-time import, keep background collection off.

Check `"$RM_BIN/raw-memory" dream-status` first. If `"$RM_BIN/raw-memory" dream --help` succeeds, inspect `"$RM_BIN/raw-memory" dream config` and `"$RM_BIN/raw-memory" dream detect`. Explain which connected assistant or endpoint could receive excerpts under the current schedule. Paused assistants are excluded. If the user prefers manual maintenance, apply that choice in Step 8 before collecting history.

The [AI chat collector](https://github.com/rawmemory/raw-memory/blob/main/channels/ai-chat/README.md) supports incremental local providers and separate file imports. Choose only the authorized example and replace the lookback with the agreed range. Keep the resulting record counts local unless the user wants them shared.

This 30-day example reads **all enabled local AI conversation providers**. Use it only if the user picked that full scope. For a single provider, check its supported filters or import only the selected file.

```bash
"$RM_BIN/raw-collectors" sync --collector ai_chat --since-days 30
```

Browser history has its own scope. Use this separate example only for an approved seven-day browser import.

```bash
"$RM_BIN/raw-collectors" sync --collector browser --since-days 7
```

Run `"$RM_BIN/raw-memory" status` to check the result.

If a sync yields zero records, report that result. Widening the range to `--since-days 180` needs specific approval. Leave unavailable permissions alone.

---

## Step 4 · Connect the Selected Assistant (Lightweight CLI Skill Default ~50 tok / Lite MCP ≤500 tok)

Show the user **Workbench → Connect Agents**. Ask them to select the local assistant they want to connect and confirm that change. If the user prefers to do this in the app, skip the installation commands below. Do not connect every detected client. Only use the commands for the client and setup method the user explicitly chose.

Check `"$RM_BIN/raw-memory" agent audit` first. Preserve an existing connection, its profile and any paused state. Ask before changing client files or enabling Compact MCP. On `main`, the [11 agent integration presets](https://github.com/rawmemory/raw-memory/blob/main/packages/eval/src/context_eval/agent_connect.py) default to **9 CLI Skill** and **2 Lite MCP** installs. **9 support automatic MCP configuration**. DeepSeek Harness and WorkBuddy support automatic Skill installation and manual MCP configuration. Check the installed version's client list before choosing a `client_id`, as older packages may offer fewer presets.

| Host AI Client | `client_id` | Default Channel Mode |
| :--- | :--- | :--- |
| Antigravity | `antigravity` | `cli` — Single `raw-memory` Skill (~50 tok, 0 MCP) |
| Claude Code | `claude_code` | `cli` — Single `raw-memory` Skill (~50 tok, 0 MCP) |
| Codex | `codex` | `cli` — Single `raw-memory` Skill (~50 tok, 0 MCP) |
| Cursor | `cursor` | `cli` — Single `raw-memory` Skill (~50 tok, 0 MCP) |
| Windsurf | `windsurf` | `cli` — Single `raw-memory` Skill (~50 tok, 0 MCP) |
| Claude Desktop | `claude_desktop` | `lite` — 3-tool Lite MCP (≤500 tok) |
| Gemini CLI | `gemini_cli` | `cli` — Single `raw-memory` Skill (~50 tok, 0 MCP) |
| OpenCode | `opencode` | `cli` — Single `raw-memory` Skill (~50 tok, 0 MCP) |
| DeepSeek Harness | `deepseek_harness` | `cli` in `~/.dsh/skills`. Optional Cordis patch for the chosen profile. |
| WorkBuddy | `workbuddy` | `cli` in `~/.workbuddy/skills`. Optional `lite` stdio connector template. |
| Zed | `zed` | `lite` — 3-tool Lite MCP (≤500 tok) |

- **CLI Skill** installs one `raw-memory` Skill. It calls `raw-memory recall`, `raw-memory expand` and `raw-memory remember` on demand without a persistent MCP server.
- **Lite MCP** exposes `recall`, `expand` and `remember`.
- **Compact MCP** is optional and exposes `recall_memory`, `remember`, `expand_evidence`, `find_related`, `consolidate_memory`, `vault_read` and `vault_request`.

### Option 4A · Workbench `:8765` Is Running (Preferred)

Connect with the lightweight default (`profile: "auto"` installs `cli` single skill for coding agents or `lite` 3-tool MCP for non-skill clients):

```bash
curl -q --noproxy '*' -fsS http://127.0.0.1:8765/api/agents/status
curl -q --noproxy '*' -fsS -X POST http://127.0.0.1:8765/api/agents/install \
  -H "Content-Type: application/json" \
  -d '{"client_id":"<CLIENT_ID>","profile":"auto","install_rule":false,"install_skills":true,"install_hook":false}'
```

For clients with automatic MCP configuration, use `"profile":"compact"` only if requested. Record the actual `mode`, `profile` and `installed_layers` returned by Option 4A or 4B for verification.

### Option 4B · Headless / No Workbench Running

Invoke the exact same atomic installer directly from the isolated runtime (defaults to lightweight `mode="auto"`):

```bash
CONTEXT_HUB_DATA_DIR="$RM_DATA" "$RM_BIN/python" -c '
import os
from pathlib import Path
from context_eval.agent_connect import install_agent_mcp
res = install_agent_mcp(
    "<CLIENT_ID>",
    data_dir=Path(os.environ["CONTEXT_HUB_DATA_DIR"]),
)
print(res)
'
```

### Option 4C · Manual Lite MCP Entry (Gemini CLI, OpenCode, or Other MCP-Compatible Clients)

- **Gemini CLI**: If opting into MCP manually, read `~/.gemini/settings.json` and **merge** (never overwrite existing keys such as `security`) the `raw-memory` entry under `mcpServers`.
- **OpenCode** uses its own `mcp` format. Use Option 4A with `"profile":"lite"` or `"profile":"compact"` if requested. The following example is for clients using `mcpServers`. Replace `<HOME>` with the absolute home directory.

```json
{
  "mcpServers": {
    "raw-memory": {
      "command": "<HOME>/.local/share/context-hub-v2/runtime/bin/raw-memory",
      "args": ["mcp", "--profile", "lite"]
    }
  }
}
```

For a client that only needs a daily brief, open the local client's details in
the Workbench and select **启用只读简报** or **切换到只读简报**. This changes the MCP
layer for that client. Inspect CLI skills, startup hooks, rules and any separate
connections individually. Restart the client and confirm that its Raw Memory MCP
lists only `get_brief` and `expand_evidence`. An existing client process may
retain its original tools until restarted.

In **连接测试与上下文预览**, choose **只读简报** to verify the local server's two read-only tools
and empty resource list. This test lists capabilities without retrieving a brief. The profile
choice updates the MCP JSON and TOML examples, leaving installed clients alone.
A preview under the separate lite option simulates a memory query and stays in the local UI.
A successful handshake only checks the local server. Confirm the reopened client's tools too.
To configure it manually, set the stdio arguments to
`["mcp", "--profile", "brief"]` after verifying that the installed command lists this option.
This opens an existing local index read-only. Call `get_brief(project="sample", budget=1000)`
or omit the project for an overview. Use the `id` and `stamp` from the same item in
`structuredContent` with `expand_evidence(id=..., stamp=..., offset=0)`. If a client only
passes tool text to the model, copy the short `id` and `stamp` at the start of the same
line. They are temporary aliases for this stdio response. Do not mix the pairs, save
them in a task or pass them to the CLI. Every new brief replaces this session's
citations. Refresh after a refusal. This profile exposes neither
mutation tools nor resources. Keep the default installation mode unless asked to change it.
Treat `availability: unknown` as a reminder to verify the original calendar before scheduling.
For a one-off read use `raw-memory brief --budget 1000`. See the [brief guide](https://github.com/rawmemory/raw-memory/blob/main/docs/context-brief.md).

### Option 4D · On-Demand CLI Consumption & Transparent Audit / Clean-Room Pause

For a read-only check, use `recall` and expand a matching ID from `raw_evidence` before quoting it. If nothing matches, check the selected source and sync status. No memory write is needed.

These are independent reference examples. A sample-only setup ends without reading private history, changing existing connections, or running any pause, resume or slim command. Run only an operation the user requested.

```bash
# On-demand CLI memory loop (privacy-filtered + outbound secret redaction):
"$RM_BIN/raw-memory" recall "<query>" --budget 600 --json
"$RM_BIN/raw-memory" expand "<record_id>" --level raw --budget 800
"$RM_BIN/raw-memory" remember "<title>" --body "<durable fact>" --quote "<user verbatim>" --dry-run

# Transparent token bill audit, 1-click slim-down, and Clean-Room Pause / Resume:
"$RM_BIN/raw-memory" agent audit
"$RM_BIN/raw-memory" agent slim --all
"$RM_BIN/raw-memory" agent pause   # strips all injections; collectors & AutoDream keep running
"$RM_BIN/raw-memory" agent resume  # restores exact pre-pause layers
```

Local pause stops fresh hook injection and memory reads in supported CLI and
stdio clients, including processes still running this version. It does not
erase earlier messages or stop collectors. It does not revoke independent
remote grants. Review those separately under remote connections. Start a new
client conversation if prior material must stay out of its prompt.

If the Workbench flags a damaged pause configuration, do not enable another
layer or delete the pause file. Check access to `agent_pause_snapshot.json` in the
Hub data directory. Restore only a verified, intact version from the same
installation. A `.corrupt-*` file preserves damaged input for diagnosis.
The only legacy flag that explicitly enables reads is the bare `{"paused":false}`.
A false flag bundled with restore settings is ambiguous and blocks delivery.
Bulk repair and pause leave explicitly disabled MCP entries untouched.
Run `raw-memory agent audit` to check the state before resuming. If no verified
version is available, leave access paused until the client settings can be reviewed.

---

## Step 5 · Verify the Installed Mode and Check AutoDream

Check the audit against the selected client's installed layers. Keep any personal record text local. For CLI Skill, verify the Skill and repeat the isolated recall in Step 2. Skip the MCP handshake for this mode.

```bash
"$RM_BIN/raw-memory" agent audit
```

For a sample-only test, skip the following maintenance checks and Steps 6–8. Continue to the handoff in Step 9 after any requested MCP handshake.

```bash
"$RM_BIN/raw-memory" dream-status
if "$RM_BIN/raw-memory" dream --help >/dev/null 2>&1; then
  "$RM_BIN/raw-memory" dream detect
else
  echo "HEADLESS_DREAM_CLI=unavailable"
fi
```

For an MCP install, test the actual profile. Replace `lite` with `compact` in the applicable example if that is what was installed.

```bash
curl -q --noproxy '*' -fsS -X POST http://127.0.0.1:8765/api/agents/test \
  -H "Content-Type: application/json" \
  -d '{"profile":"lite","include_pack":false}'
```

If Workbench is unavailable, run the handshake directly.

```bash
CONTEXT_HUB_DATA_DIR="$RM_DATA" "$RM_BIN/python" -c '
import os
from pathlib import Path
from context_eval.agent_connect import test_mcp_stdio_handshake
print(test_mcp_stdio_handshake(Path(os.environ["CONTEXT_HUB_DATA_DIR"]), profile="lite"))
'
```

Inspect `handshake` in the HTTP response, or the headless result directly. Check `ok`, `profile` and `tool_count` (3 for Lite, 7 for Compact). This checks the server. Report client activation separately if the host still needs a reload.

---

## Step 6 · Friendly Guided Onboarding Check-In (Ask Before Curating!)

**Pause and talk warmly to the user** before running heavy curation or changing schedules. Share a clean 4-line status summary first:

- Local engine and Workbench status from Step 2, including any unavailable component
- Synced `<N>` local records & `<E>` pending episodes (mention top detected sources/projects naturally)
- `<current Agent>` · `<actual mode>` · `<check result>` (CLI Skill and recall, Lite MCP and 3 tools, or Compact MCP and 7 tools). Say if configuration, verification or reload is pending.
- Current memory count (e.g., `0` memories yet on a fresh install, or `<M>` existing memories)

Then ask **at most 3 short, low-pressure, skippable questions** in the user's language:

1. **Generate your first memories now?**
   - *"I found `<E>` recent episodes. To organize them, `<runner or assistant>` would send `<brief or excerpts>` to `<local model or hosted provider>`. Would you like to proceed, start with a few preferences or skip this?"*
   - *(If they already have existing memories, ask whether they'd like a quick refresh of recent sessions instead.)*
2. **How should we keep your memory updated going forward?**
   - If an automated runner is ready, explain the current schedule and whether automatic selection may switch providers. Ask whether the user wants nightly AutoDream (default `23:30`), a specific runner or manual maintenance.
   - If no runner is ready, offer to save a confirmed preference using `remember`. Offer interactive consolidation only when the connected profile exposes `consolidate_memory`, as Compact MCP does.
3. **Any optional extra sources you'd like to explore later? (pick 0 or more — totally optional)**
   - Browser reading (`Read for Agent` Chrome/Arc/Edge extension)
   - Mac clipboard archive (`Clip for Agent`)
   - Apple Watch / iPhone voice memos (`Record for Agent`)
   - Local encrypted profile & autofill (`Vault for Agent`)

Follow the user’s choices in Steps 7–8. Skip unrequested curation or schedule changes.

---

## Step 7 · First-Time Memory Generation (Raw History → First Real Memories)

Turn synced raw history and/or onboarding answers into grounded memories so the user's Workbench (`Today` & `Memory`) immediately feels alive and useful.

### Path 7A · Headless Runner Ready (`has_automated_runner: true`)

Use the runner the user agreed to. If they chose a specific runner, append `--runner "<runner>"` to both commands. The `--force` flag bypasses scheduling checks, including a disabled schedule.

```bash
# Optional quick preview without invoking the model:
"$RM_BIN/raw-memory" dream run --dry-run
# Run the first real curation pass (idempotent, grounded in real evidence_ids):
"$RM_BIN/raw-memory" dream run --force
```

If the runner fails, report that outcome. Use Path 7B only if the user also agreed to share context with the current assistant.

### Path 7B · Interactive Agent Curation

- **Save onboarding preferences immediately (even before MCP reload)**:
  - Use the user's verbatim words with `raw-memory remember "<title>" --body "<fact>" --quote "<user words>"` (CLI Skill), `remember` with `quote` (Lite MCP), or `remember` with `source_quote` (Compact MCP).
  - If MCP needs a reload, use the local CLI above with the user's exact quote or wait for the client. Preserve the evidence link. Check the resulting card and `$RM_DATA/memory/MEMORY.md` in a Markdown library. For an older library, offer the Workbench migration preview before changing storage.
- **Distill synced raw episodes via 4-Phase AutoDream**:
  - Run `"$RM_BIN/raw-memory" dream-prompt --agent "<CLIENT_ID>" --limit 15` to view the curation workflow (`status` → `rules` → `queue` → `commit` → `finish_dream`).
  - Use `consolidate_memory` only when the client exposes it, such as with Compact MCP. CLI Skill and Lite MCP do not provide this tool. If unavailable, offer Path 7A or leave consolidation pending.

Check `"$RM_BIN/raw-memory" status` afterward to confirm the new memory & decision counts, and invite the user to inspect them in **`http://127.0.0.1:8765/#today`** and **`http://127.0.0.1:8765/#memory`**.

---

## Step 8 · Configure Ongoing Memory Maintenance (AutoDream + Everyday Habits)

For the standalone Mac app, set the schedule in Workbench → Today (今天) and verify its status there. A CLI preference alone does not register a nightly job. Path A skips schedule registration. If the user wants background operation on Intel Mac, follow Step 2 and check the resulting schedule. Otherwise, use a manual run.

### If Headless `raw-memory dream` CLI Is Available (`$RM_BIN/raw-memory dream --help` succeeds)

Apply the user's preference from Step 6:

- **Nightly AutoDream with a chosen runner.** Replace `<runner>` with the connected runner. Use `auto` only if the user accepts switching between eligible assistants and a configured loopback model.
  ```bash
  "$RM_BIN/raw-memory" dream config --enable --hour 23 --minute 30 --runner "<runner>"
  ```
- **Or use a local Ollama / LM Studio OpenAI-compatible model (optional)**:
  ```bash
  "$RM_BIN/raw-memory" dream config --enable --runner openai_compat --openai-base-url http://127.0.0.1:11434/v1 --openai-model "<MODEL_NAME>"
  ```
- **Or keep manual-only maintenance**:
  ```bash
  "$RM_BIN/raw-memory" dream config --disable --runner manual
  ```

### On All Versions (Always Available)

Check consolidation status in **Workbench → Today**. On CLI or source installations you can also run `"$RM_BIN/raw-memory" dream-status`. Explain these habits in plain language.

1. **In everyday chats**, ask *"what did we decide last time / 上次我们怎么定的"* to look something up. To save a real preference or decision, explicitly ask a write-enabled agent to *"remember this / 记住"*.
2. **30-second daily review (`Today` / `今天`)**: Open Workbench and review new notes. Follow a citation before accepting a suggestion, or edit or forget it.
3. **Revisit older notes.** Ask a connected assistant with write access to reconcile outdated decisions. You can say **"整理一下我的记忆 / consolidate my memory"** anytime to prune duplicates and keep `MEMORY.md` under 200 lines.

---

## Step 9 · Report what was verified

For a sample-only setup, report the sample and source check, the selected client, any required reload, and whether the Workbench is running. State that private imports and scheduling were skipped. Stop there. For a requested personal setup, include only completed steps below.

Finish with a crisp, welcoming handoff in the user's language:

1. **Confirm the installed mode.** For CLI Skill, refresh skills or open a new session if needed. For Lite MCP (3 tools) or Compact MCP (7 tools), reload the client if necessary and confirm the expected tools are visible. Report any pending check.
2. **Offer one optional read-only question in the user's language.** Let the user paste it into a new chat with the agent they connected. Never send it for them or invent a preference to save.
   - *"请只读查询 Raw Memory。我最近明确做了什么决定？请核对原文，只举一例，附上日期、来源和一句原话。没有可核对的记录就直说，提醒我检查数据源和同步状态。无法连接时，请提示我检查助手接入。不要写入或修改记忆。"*
   - *"Search Raw Memory in read-only mode. What decision did I explicitly make recently? Verify one example against the original and include its date, source and a short quote. If nothing can be verified, say so and suggest checking my sources and sync status. If you cannot connect, ask me to check the agent connection. Do not write or change any memories."*
   - The copy button does not submit the question. To save a real preference yourself, open Workbench → 记忆 (Memory) → 记一条.
3. **Workbench Quick Links & Auto-Start**:
   - Daily overview & review: `http://127.0.0.1:8765/#today`
   - Personal & project memory: `http://127.0.0.1:8765/#memory`
   - **macOS Apple Silicon with the separate engine** — explain **Launch at Login (开机自动启动)** only if the user has chosen ongoing collection. The standalone app uses session capture.
   - **Intel Mac / Source Install** — mention login services only when requested and verified. Report a CLI-only setup accurately.
4. **Only For Optional Extras They Picked in Step 6** (keep brief):
   - **macOS Permissions**: Accessibility (window focus / clipboard), Full Disk Access (Safari / local Mail), Calendar & Reminders.
   - **Browser Reader (`Read for Agent` MV3)**: Load the folder containing `manifest.json` from the unzipped download or the installer’s `~/.local/share/context-hub-v2/extensions/browser/dist`. New clips and Notes can be undone in the original extension. Use Workbench → Browser for older records. The optional desktop sidebar requires pairing and a separate switch. Connecting an agent requires neither.
   - **Diagnostics**. In Standalone, open Workbench → Feedback → Preview (反馈 → 预览脱敏全文). For a CLI install with the helper in its default location, use `"$HOME/.local/bin/rawmemory-diagnostics" --no-copy`. Review the report locally and remove sensitive details before sharing anything.
