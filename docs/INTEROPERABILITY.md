# Verify a Markdown edit across agents

An existing Obsidian vault or plain Markdown folder can be the **Knowledge Vault**. The files stay where you put them. This check uses a temporary Hub and one test note. It needs no export, import, running Workbench, or model API key.

## 1. Bind an existing folder

Choose a small folder whose notes you are comfortable sharing with the agents you connect. In its root, create a **new** UTF-8 file named `Harbor.md` in your editor. If that name is taken, choose another and substitute it throughout.

```md
# Harbor rehearsal

> IndigoPier meets on Tuesday.
```

Use a shell with Python 3.12+, `uv` and `shasum`. From the repository root, set `vault` to the existing folder and keep this shell open. The [CLI](../packages/hub/src/context_hub/cli.py) opens a fresh `hub.sqlite3` on `status`. The [Vault manager](../packages/hub/src/context_hub/knowledge_vault.py) saves the binding in the temporary Hub's `knowledge_vault_config.json`.

```bash
vault="$HOME/Documents/Review Notes"
note="$vault/Harbor.md"
hub=$(mktemp -d "${TMPDIR:-/tmp}/raw-memory.XXXXXXXX")
uv run raw-memory --data-dir "$hub" status
uv run python -c '
import shutil
import sys
from pathlib import Path
from context_hub.knowledge_vault import KnowledgeVaultManager
config = KnowledgeVaultManager(Path(sys.argv[1])).update_config({
    "vault_path": sys.argv[2], "mcp_recall_enabled": True, "trigger_mode": "manual"
})
print(config["vault_path"])
print(shutil.which("raw-memory"))
print(sys.argv[1])
' "$hub" "$vault"
uv run raw-memory recall IndigoPier --data-dir "$hub" --json
```

The Python step prints the folder, CLI executable and temporary Hub paths, in that order. Confirm that `knowledge_vault.hits` contains `Harbor.md` with **Tuesday**.

If you already use Workbench, its [Knowledge Vault settings](../packages/eval/src/context_eval/workbench_knowledge.py) also support binding an existing directory and enabling recall. The steps here keep your normal binding unchanged.

## 2. Edit the original in Obsidian or a text editor

Change the quote to `> IndigoPier meets on Friday at noon.` and save. Record the SHA-256 **after your edit, before the second recall**.

```bash
shasum -a 256 "$note" > "$hub/edited.sha256"
```

## 3. Ask a second agent

**CLI.** Have the second agent run the same query from this checkout. In a separate shell, replace `$hub` with the temporary Hub path printed in step 1. You can also run the query yourself for a local check.

```bash
uv run raw-memory recall IndigoPier --data-dir "$hub" --json
```

**MCP.** Alternatively, add a [local stdio server](../packages/hub/src/context_hub/mcp_server.py) in the second client's settings using the executable and temporary Hub paths printed in step 1.

```json
{
  "command": "/absolute/path/to/raw-memory",
  "args": ["--data-dir", "/absolute/path/to/temporary-hub", "mcp", "--profile", "compact"]
}
```

Ask the agent to call `recall_memory` with `{"query":"IndigoPier"}`. If you use the `lite` profile instead, call `recall` with the same query.

**Expected result.** In either response, look in `knowledge_vault.hits` for `rel_path` equal to `Harbor.md`. Its `summary` should now say **Friday at noon**.

Recall checks file metadata and refreshes changed note summaries. It searches titles, slugs, summaries, bullets and links. Keep the test phrase near the top. The scan covers up to 2,500 eligible notes and skips folders such as `.obsidian/`, top-level `raw/` and `templates/`.

## 4. Check the bytes on disk

```bash
shasum -a 256 -c "$hub/edited.sha256"
cat "$note"
```

Expect `Harbor.md: OK` and your Friday text. This verifies preservation during recall. Archiving a generated card or running a wiki writer is a separate operation.

## What is stored and shared

| Layer | What reviewers can inspect |
| --- | --- |
| Knowledge Vault | User-owned `.md` files read directly from `vault_path`. The folder remains editable independently of Raw Memory. |
| [Raw event log](../packages/hub/src/context_hub/raw_log.py) | Captured events append as JSONL under `raw/YYYY/MM/DD/<source>.jsonl` by UTC date. See the [event schema](../schema/context-event.schema.json). Replay skips IDs recorded in `raw/_tombstones.jsonl`. |
| [Local SQLite](../packages/hub/src/context_hub/store.py) | `hub.sqlite3` holds FTS5 and optional vector indexes **and** curated memories, decisions and evidence links. In `v0.5.0-beta.8` and later, `raw-memory rebuild` runs in a validated transaction that replays raw events while preserving existing curated relationships and recording aliases in SQLite. JSONL alone cannot restore curated state, so back up `hub.sqlite3` alongside `raw/` and `blobs/` before rebuilding (earlier beta releases could drop links during rebuild). |
| Agent integrations | Local stdio MCP and the CLI share recall. [AGENTS.md](../AGENTS.md) carries project instructions, [SKILL.md](../skills/raw-memory/SKILL.md) describes a reusable agent workflow, and [`.rmplugin`](PLUGIN_SDK.md) packages connectors. |

Storage and search run on-device by default, including the separate **encrypted Vault** for private fields. Plain Markdown is visible to any sync service you choose for its folder. Manually connect a local assistant in **Workbench → Connect Agents** to let it retrieve collected records on request. It may pass retrieved context to a hosted model. Use the CLI directly to run a check without a model. You can pause capture, exclude sites or conversations, and withdraw saved records.

Optional [Remote MCP](../packages/hub/src/context_hub/remote_mcp.py) supports Streamable HTTP with OAuth 2.1 and PKCE. Remote access requires separate authorization. It excludes device-bound records, previously restricted history and encrypted Vault secrets. Clients granted `knowledge:read` can still retrieve note summaries.

[AutoDream](../packages/hub/src/context_hub/dream_runner.py) schedules curation by default. Automatic selection considers manually connected assistants and a configured loopback model. An assistant may use a hosted provider. Direct cloud endpoints require explicit selection and exclude device-bound evidence. The walkthrough starts neither Remote MCP nor AutoDream.
