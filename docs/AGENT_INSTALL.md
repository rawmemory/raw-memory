# Raw Memory — Automated Agent Install, First-Time Memory Generation & Ongoing Maintenance Runbook

> Canonical hosted copy: `https://rawmemory.app/agent-install.md`
> Repository: `https://github.com/rawmemory/context-instrumentality-project` (MIT, local-first)

You are helping the user download, install, initialize, generate their first real memories, and set up ongoing maintenance for **Raw Memory** on their local machine.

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

- The raw logs, SQLite index and curated state, Markdown Knowledge Vault and separate encrypted Vault stay on disk by default. Search runs locally. A folder the user syncs elsewhere follows that service's settings.
- Connected assistants receive retrieved context and may send it to hosted models, even when the CLI or stdio server runs locally. Keep recall output out of the chat unless the user wants it shared.
- Optional AutoDream curation can send a brief to a cloud-lightweight model through a user-configured runner. The [default configuration](../packages/hub/src/context_hub/dream_runner.py) enables scheduling with `auto` runner selection, which can discover an existing cloud-backed CLI. The [macOS installer](../scripts/install-beta.sh) can register the nightly job. Check the settings before syncing and explain the manual-only option in Step 8.
- [Remote MCP](../packages/hub/src/context_hub/remote_mcp.py) is opt-in. Its Hard Cloud Privacy Wall blocks `local_only` records and encrypted Vault secrets. A client with `knowledge:read` can still request Markdown summaries.

The optional [edge bridge](context-brief.md) accepts cited reads only when both endpoints
are compatible and explicitly connected. Confirm the advertised tool schemas before
sending any query. A direct local HTTP connection takes `id` for pinned evidence.
The edge uses `record_id`. Both require the matching `stamp`. Missing or unreachable
bridges must leave the schedule unknown. Never create a tunnel as part of local setup.

## Step 1 · Detect Environment & Install (Idempotent)

Inspect the OS, CPU architecture, and whether Raw Memory is already installed:

```bash
uname -s
uname -m
ls -la "$HOME/.local/share/context-hub-v2/runtime/bin/raw-memory" 2>/dev/null || echo "NOT_INSTALLED"
```

### Path A · macOS Apple Silicon (`Darwin` + `arm64`, Recommended)

Run the official inspectable installer (safe to re-run; installs isolated Python 3.12 runtime under `~/.local/share/context-hub-v2/runtime`, symlinks CLIs into `~/.local/bin`, verifies SHA-256 checksums, stages the `Read for Agent` MV3 extension, installs `Raw Memory.app`, and starts the local Workbench on `http://127.0.0.1:8765`):

```bash
curl -fsSL https://rawmemory.app/install | bash
```

- Set `RM_BIN="$HOME/.local/share/context-hub-v2/runtime/bin"` for all subsequent steps.
- If the user asked to skip the clipboard companion app, append `-s -- --skip-clip`.
- `Raw Memory.app` owns both Workbench (`:8765`) and background collectors automatically — **never ask the user to run a foreground `raw-memory-eval workbench` terminal command**. Remind the user in Step 6 / Step 9 to enable **Launch at Login (开机自动启动)** in Onboarding Step 4 or the top-right Raw Memory menu bar icon so it restarts silently after every reboot.

### Path B · Intel Mac (`Darwin` + `x86_64`), Linux, or Source Install Fallback

- **Prefer Path A on macOS Apple Silicon (`Darwin` + `arm64`)** so the user gets `Raw Memory.app`.
- On **Intel Mac** (`Darwin` + `x86_64`), running `curl -fsSL https://rawmemory.app/install | bash` automatically installs the isolated runtime and registers persistent macOS LaunchAgents (`app.rawmemory.workbench` + `app.rawmemory.collectors`) with `RunAtLoad=true` & `KeepAlive` — no foreground terminal required.
- If using a **source checkout** (or **Linux**):

1. Ensure `uv` is installed (`command -v uv`; if missing, install from `https://docs.astral.sh/uv/`).
2. Clone the repository only if not already present (default target: `$HOME/raw-memory`, or a path specified by the user):
   ```bash
   git clone https://github.com/rawmemory/raw-memory.git "$HOME/raw-memory"
   cd "$HOME/raw-memory"
   uv sync
   ```
3. **Register persistent background services (CRITICAL — do NOT tell users to manually run foreground `workbench` every day!)**:
   - **macOS (Intel Mac or source checkout)**: Run `service install` once to install and start persistent `launchd` LaunchAgents (`app.rawmemory.workbench` + `app.rawmemory.collectors` + `app.rawmemory.dream`) that survive closing Terminal and macOS reboots (automatically skips conflicting LaunchAgents if `Raw Memory.app` is already running in `app-owned` mode):
     ```bash
     uv run --directory "$HOME/raw-memory" raw-collectors service install --port 8765
     ```
   - **Linux (`systemd --user` persistent background service)**: Install user-level systemd units so `:8765` and collectors auto-start on login without an open terminal:
     ```bash
     mkdir -p "$HOME/.config/systemd/user"
     cat > "$HOME/.config/systemd/user/raw-memory-workbench.service" <<EOF
     [Unit]
     Description=Raw Memory Local Workbench
     After=network.target

     [Service]
     ExecStart="$HOME/raw-memory/.venv/bin/raw-memory-eval" workbench --host 127.0.0.1 --port 8765
     Restart=on-failure
     RestartSec=5

     [Install]
     WantedBy=default.target
     EOF
     cat > "$HOME/.config/systemd/user/raw-memory-collectors.service" <<EOF
     [Unit]
     Description=Raw Memory Background Collectors
     After=raw-memory-workbench.service

     [Service]
     Environment=RAW_MEMORY_WORKBENCH_URL=http://127.0.0.1:8765
     ExecStart="$HOME/raw-memory/.venv/bin/raw-collectors" watch --collector ai_chat,browser,clipcontext,audio --interval 60
     Restart=on-failure
     RestartSec=10

     [Install]
     WantedBy=default.target
     EOF
     systemctl --user daemon-reload && systemctl --user enable --now raw-memory-workbench.service raw-memory-collectors.service
     ```
     *(If `systemd --user` is unavailable, e.g. inside a container, start it detached or continue with the headless CLI; never make a blocking foreground terminal command the daily workflow.)*
4. In source-checkout Path B, replace `"$RM_BIN/raw-memory"` and the other runtime paths below with `uv run --directory "$HOME/raw-memory" raw-memory`, `uv run --directory "$HOME/raw-memory" raw-collectors` or `uv run --directory "$HOME/raw-memory" python` as appropriate.

---

## Step 2 · Verify Engine & Local Workbench Health

Run read-only status checks:

```bash
RM_BIN="$HOME/.local/share/context-hub-v2/runtime/bin"
"$RM_BIN/raw-memory" status
"$RM_BIN/raw-collectors" doctor --collector all --since-days 7
```

Check whether the local Workbench is reachable (confirm `"status": "ok"`):

```bash
curl --noproxy '*' -fsS --max-time 3 http://127.0.0.1:8765/api/v2/health
```

- **macOS Apple Silicon (`Darwin arm64`)**: If `:8765` is not up yet, wait 3 seconds or run `open -a "Raw Memory" --args --open-workbench` and re-check `http://127.0.0.1:8765/api/v2/health` (up to ~15 seconds on first cold start).
- **Intel Mac / macOS source install**: If `:8765` is not up yet, run `"$RM_BIN/raw-collectors" service install --port 8765` (or `uv run --directory "$HOME/raw-memory" raw-collectors service install --port 8765`) and re-check `http://127.0.0.1:8765/api/v2/health` — verify it is running via background LaunchAgent so closing Terminal or rebooting never stops Workbench.
- **Linux**: If `:8765` is not up yet, start the `systemd --user` service above (or check `systemctl --user status raw-memory-workbench.service`), and continue via the headless CLI & Python helpers if running in a headless container without systemd.

---

## Step 3 · Safe Initial Incremental Sync

If `"$RM_BIN/raw-memory" dream --help` succeeds, inspect `"$RM_BIN/raw-memory" dream config` and `"$RM_BIN/raw-memory" dream detect`. Check `config.enabled`, `runner_mode` and `active_runner`. If the user wants manual-only maintenance, apply that option in Step 8 before collecting history.

The [AI chat collector](../channels/ai-chat/README.md) supports 9 incremental providers. ChatGPT and Claude Web require separate file imports. Run the sync commands for the sources the user chose.

```bash
RM_BIN="$HOME/.local/share/context-hub-v2/runtime/bin"
"$RM_BIN/raw-collectors" sync --collector ai_chat --since-days 30
"$RM_BIN/raw-collectors" sync --collector browser --since-days 7 || true
"$RM_BIN/raw-memory" status
```

- **Smart history widening**: If `ai_chat` emitted `0` events with `--since-days 30` **and** Step 2's `doctor` showed any local AI provider with `total_files > 0` (for example on a secondary laptop whose recent sessions are older than 30 days), run once with a wider window:
  ```bash
  "$RM_BIN/raw-collectors" sync --collector ai_chat --since-days 180
  "$RM_BIN/raw-memory" status
  ```
- `browser` gracefully skips any browser database gated by macOS Full Disk Access without failing.

---

## Step 4 · Auto-Connect Your Current AI Agent (Lightweight CLI Skill Default ~50 tok / Lite MCP ≤500 tok)

On `main`, the [11 agent integration presets](../packages/eval/src/context_eval/agent_connect.py) default to **9 CLI Skill** and **2 Lite MCP** installs. **9 support automatic MCP configuration**. DeepSeek Harness and WorkBuddy support automatic Skill installation and manual MCP configuration. Check the installed version's client list before choosing a `client_id`, as older packages may offer fewer presets.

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
curl -fsS http://127.0.0.1:8765/api/agents/status
curl -fsS -X POST http://127.0.0.1:8765/api/agents/install \
  -H "Content-Type: application/json" \
  -d '{"client_id":"<CLIENT_ID>","profile":"auto","install_rule":false,"install_skills":true,"install_hook":false}'
```

For clients with automatic MCP configuration, use `"profile":"compact"` only if requested. Record the actual `mode`, `profile` and `installed_layers` returned by Option 4A or 4B for verification.

### Option 4B · Headless / No Workbench Running

Invoke the exact same atomic installer directly from the isolated runtime (defaults to lightweight `mode="auto"`):

```bash
"$HOME/.local/share/context-hub-v2/runtime/bin/python" -c '
from pathlib import Path
from context_eval.agent_connect import install_agent_mcp
res = install_agent_mcp(
    "<CLIENT_ID>",
    data_dir=Path.home() / ".local/share/context-hub-v2",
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
For a one-off read use `raw-memory brief --budget 1000`. See the [brief guide](context-brief.md).

### Option 4D · On-Demand CLI Consumption & Transparent Audit / Clean-Room Pause

Agents and users can consume memory directly via CLI and audit or pause all injections at any time:

```bash
RM_BIN="$HOME/.local/share/context-hub-v2/runtime/bin"
# On-demand CLI memory loop (privacy-filtered + outbound secret redaction):
"$RM_BIN/raw-memory" recall "<query>" --budget 600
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

Check the audit against the selected client's installed layers. Keep any personal record text local. For CLI Skill, verify the Skill is installed and the CLI can run recall. Skip the MCP handshake for this mode.

```bash
RM_BIN="$HOME/.local/share/context-hub-v2/runtime/bin"
"$RM_BIN/raw-memory" agent audit
"$RM_BIN/raw-memory" recall --scope recent --budget 400 > /dev/null  # CLI Skill only
"$RM_BIN/raw-memory" dream-status
if "$RM_BIN/raw-memory" dream --help >/dev/null 2>&1; then
  "$RM_BIN/raw-memory" dream detect
else
  echo "HEADLESS_DREAM_CLI=unavailable"
fi
```

For an MCP install, test the actual profile. Replace `lite` with `compact` in the applicable example if that is what was installed.

```bash
curl -fsS -X POST http://127.0.0.1:8765/api/agents/test \
  -H "Content-Type: application/json" \
  -d '{"profile":"lite","include_pack":false}'
```

If Workbench is unavailable, run the handshake directly.

```bash
"$HOME/.local/share/context-hub-v2/runtime/bin/python" -c '
from pathlib import Path
from context_eval.agent_connect import test_mcp_stdio_handshake
print(test_mcp_stdio_handshake(Path.home() / ".local/share/context-hub-v2", profile="lite"))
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
   - Otherwise: *"Going forward, whenever you want to organize recent sessions, just tell me '整理一下我的记忆 / organize my memory' — or tell me '记住 / remember' anytime in chat."*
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
RM_BIN="$HOME/.local/share/context-hub-v2/runtime/bin"
# Optional quick preview without invoking the model:
"$RM_BIN/raw-memory" dream run --dry-run
# Run the first real curation pass (idempotent, grounded in real evidence_ids):
"$RM_BIN/raw-memory" dream run --force
```

If the runner fails, report that outcome. Use Path 7B only if the user also agreed to share context with the current assistant.

### Path 7B · Interactive Agent Curation

- **Save onboarding preferences immediately (even before MCP reload)**:
  - Use the user's verbatim words with `raw-memory remember "<title>" --body "<fact>" --quote "<user words>"` (CLI Skill), `remember` with `quote` (Lite MCP), or `remember` with `source_quote` (Compact MCP).
  - If MCP tools require a window reload first and Workbench `:8765` is running, you can save the user's confirmed preferences immediately via the local Workbench API and rebuild `MEMORY.md`:
    ```bash
    curl -fsS -X POST http://127.0.0.1:8765/api/timeline/memory/create \
      -H "Content-Type: application/json" \
      -d '{"target_type":"fact","title":"<short title>","body":"<user confirmed preference>","scope":"global","privacy_tier":"shareable","tags":["onboarding"]}'
    curl -fsS -X POST http://127.0.0.1:8765/api/agents/dream/reindex
    ```
- **Distill synced raw episodes via 4-Phase AutoDream**:
  - Run `"$RM_BIN/raw-memory" dream-prompt --agent "<CLIENT_ID>" --limit 15` to view the curation workflow (`status` → `rules` → `queue` → `commit` → `finish_dream`).
  - Use `consolidate_memory` only when the client exposes it, such as with Compact MCP. CLI Skill and Lite MCP do not provide this tool. If unavailable, offer Path 7A or leave consolidation pending.

Check `"$RM_BIN/raw-memory" status` afterward to confirm the new memory & decision counts, and invite the user to inspect them in **`http://127.0.0.1:8765/#today`** and **`http://127.0.0.1:8765/#memory`**.

---

## Step 8 · Configure Ongoing Memory Maintenance (AutoDream + Everyday Habits)

### If Headless `raw-memory dream` CLI Is Available (`$RM_BIN/raw-memory dream --help` succeeds)

Apply the user's preference from Step 6:

- **Nightly AutoDream with automatic runner selection** (replace `auto` with the chosen runner if the user wants to restrict provider selection)
  ```bash
  "$HOME/.local/share/context-hub-v2/runtime/bin/raw-memory" dream config --enable --hour 23 --minute 30 --runner auto
  ```
- **Or use a local Ollama / LM Studio OpenAI-compatible model (optional)**:
  ```bash
  "$HOME/.local/share/context-hub-v2/runtime/bin/raw-memory" dream config --enable --runner openai_compat --openai-base-url http://127.0.0.1:11434/v1 --openai-model "<MODEL_NAME>"
  ```
- **Or keep manual-only maintenance**:
  ```bash
  "$HOME/.local/share/context-hub-v2/runtime/bin/raw-memory" dream config --disable --runner manual
  ```

### On All Versions (Always Available)

Check consolidation health anytime via `"$RM_BIN/raw-memory" dream-status`, and explain the **3 effortless ongoing habits** to the user in plain language:

1. **In everyday chats**: Just say *"remember this / 记住"* for lasting habits or decisions, or *"what did we decide last time / 上次我们怎么定的"* — your Agent recalls and updates memory automatically.
2. **30-second daily review (`Today` / `今天`)**: Glance at newly remembered items in `Raw Memory.app` (`http://127.0.0.1:8765/`), approve with 1 click, or edit/forget anything inline.
3. **Zero clutter over time**: Newer decisions cleanly supersede outdated ones, and you can say **"整理一下我的记忆 / consolidate my memory"** anytime to prune duplicates and keep `MEMORY.md` under 200 lines.

---

## Step 9 · Invite the First "Aha!" Test & Friendly Handoff

Finish with a crisp, welcoming handoff in the user's language:

1. **Confirm the installed mode.** For CLI Skill, refresh skills or open a new session if needed. For Lite MCP (3 tools) or Compact MCP (7 tools), reload the client if necessary and confirm the expected tools are visible. Report any pending check.
2. **2 Fun First Questions to Try Immediately**:
   - *"What projects have I been focusing on recently, and what habits should you keep in mind?"* / *"我最近主要在忙哪些项目？你平时和我协作要注意哪些习惯？"*
   - *"Remember that I prefer concise replies and always verify changes with tests."* / *"记住：以后回复尽量简洁直接，改完代码前都要先跑测试验证。"*
3. **Workbench Quick Links & Auto-Start**:
   - Daily overview & review: `http://127.0.0.1:8765/#today`
   - Personal & project memory: `http://127.0.0.1:8765/#memory`
   - **macOS Apple Silicon**: open from the top-right **Raw Memory** menu bar icon anytime, and turn on **Launch at Login (开机自动启动)** in Onboarding Step 4 or the menu bar so it restarts automatically after reboot (no terminal needed).
   - **Intel Mac / Source Install**: `app.rawmemory.workbench` + `app.rawmemory.collectors` LaunchAgents keep `:8765` running silently in the background across terminal closes and reboots.
4. **Only For Optional Extras They Picked in Step 6** (keep brief):
   - **macOS Permissions**: Accessibility (window focus / clipboard), Full Disk Access (Safari / local Mail), Calendar & Reminders.
   - **Browser Reader (`Read for Agent` MV3)**: Load unpacked from `~/.local/share/context-hub-v2/extensions/browser/dist` in Chrome / Arc / Edge / Brave.
   - **Diagnostics**: Run `"$HOME/.local/bin/rawmemory-diagnostics"` anytime for a privacy-scrubbed diagnostic snapshot.
