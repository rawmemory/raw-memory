# Runbook: Paused-Service Live `raw_fts` Duplicate Repair & SQLite `VACUUM`

> **Scope**: Safe offline maintenance for `~/.local/share/context-hub-v2/hub.sqlite3` when `raw_fts` has accumulated duplicate/orphan rows (e.g. `+42,439` duplicate rows, `537,952` `raw_fts` rows vs `495,513` active `raw_events`, and `166,581` active events untracked in `raw_fts_rowids`) or when `hub.sqlite3` / `hub.sqlite3-wal` requires full compaction and `VACUUM`.
>
> **Safety Rule**: **NEVER** run `VACUUM`, `PRAGMA wal_checkpoint(TRUNCATE)`, or bulk `raw_fts` rebuilds while Raw Memory Workbench, collectors, AutoDream, or `/Applications/Raw Memory.app` are running. Always pause all writers first and verify zero open file handles before mutating the database.

---

## 1. Preconditions & Disk Space Check

1. Confirm free disk space on the volume hosting `~/.local/share/context-hub-v2` is **at least `2.5 × (hub.sqlite3 + hub.sqlite3-wal)`** (for a `~4.0 GB` DB + WAL, require **`>= 10 GB` free** to hold both a point-in-time backup and SQLite's `VACUUM` temporary file).
2. Run **strictly read-only** pre-checks before stopping services:

```bash
DATA_DIR="$HOME/.local/share/context-hub-v2"
DB="$DATA_DIR/hub.sqlite3"

# 1. Disk & file sizes
df -h "$DATA_DIR"
ls -lh "$DB" "$DB-wal" "$DB-shm" 2>/dev/null || true

# 2. Read-only FTS duplicate, rowid-tracking & integrity diagnostics
sqlite3 "file:$DB?mode=ro" <<'SQL'
.headers on
.mode column
PRAGMA quick_check(1);
SELECT
  (SELECT COUNT(*) FROM raw_events WHERE deleted = 0) AS active_raw_events,
  (SELECT COUNT(*) FROM raw_events WHERE deleted = 0 AND COALESCE(curation_tier, '') = 'tool_trace') AS tool_trace_events,
  (SELECT COUNT(*) FROM raw_events WHERE deleted != 0) AS deleted_raw_events,
  (SELECT COUNT(*) FROM raw_fts) AS raw_fts_rows,
  (SELECT COUNT(*) FROM raw_fts) - (SELECT COUNT(*) FROM raw_events WHERE deleted = 0 AND COALESCE(curation_tier, '') != 'tool_trace') AS raw_fts_delta,
  (SELECT COUNT(*) FROM (SELECT raw_id FROM raw_fts GROUP BY raw_id HAVING COUNT(*) > 1)) AS dup_raw_ids,
  (SELECT COUNT(*) FROM raw_fts_rowids WHERE tbl = 'raw_fts') AS tracked_raw_fts_rows,
  (SELECT COUNT(*) FROM raw_events r
     WHERE r.deleted = 0
       AND COALESCE(r.curation_tier, '') != 'tool_trace'
       AND NOT EXISTS (
         SELECT 1 FROM raw_fts_rowids m WHERE m.raw_id = r.id AND m.tbl = 'raw_fts'
       )) AS untracked_active_events,
  (SELECT COUNT(*) FROM raw_chunks_fts f
     JOIN raw_events r ON r.id = f.raw_id
     WHERE r.deleted != 0 OR r.privacy_tier = 'local_only' OR COALESCE(r.curation_tier, '') = 'tool_trace') AS local_only_chunk_leaks;
SQL
```

Record the pre-check counts (`active_raw_events`, `deleted_raw_events`, `raw_fts_rows`, `dup_raw_ids`, `untracked_active_events`, `local_only_chunk_leaks`).

---

## 2. Pause All Live Services & Verify Zero Writers

Stop the native app and all Raw Memory LaunchAgents so no process holds `hub.sqlite3` or `hub.sqlite3-wal`:

```bash
UID_NUM="$(id -u)"

# 1. Quit the macOS menu bar / desktop app cleanly if running
osascript -e 'tell application "Raw Memory" to quit' 2>/dev/null || true

# 2. Unload LaunchAgents cleanly
for label in app.rawmemory.workbench app.rawmemory.collectors app.rawmemory.dream; do
  launchctl bootout "gui/$UID_NUM/$label" 2>/dev/null || true
done

# 3. Wait briefly and verify ZERO processes still hold hub.sqlite3*
sleep 2
lsof "$HOME/.local/share/context-hub-v2/hub.sqlite3"* 2>/dev/null || echo "OK: no open handles on hub.sqlite3*"
pgrep -fl "raw-memory|context_eval.workbench|context_collectors|RawMemoryApp" || echo "OK: no running Raw Memory daemons"
```

> **STOP HERE** if `lsof` still reports any open process (e.g., an active MCP stdio server spawned by an IDE/editor or a running connector helper). Close or pause that process before continuing.

---

## 3. Mandatory Verified Backup Before Mutation

Create a timestamped point-in-time SQLite backup and verify its integrity before touching the live DB:

```bash
DATA_DIR="$HOME/.local/share/context-hub-v2"
DB="$DATA_DIR/hub.sqlite3"
STAMP="$(date +%Y%m%d-%H%M%S)"
BACKUP_DIR="$DATA_DIR/backups/pre-fts-vacuum-$STAMP"
mkdir -p "$BACKUP_DIR"

# Consistent SQLite online-backup snapshot (absorbs any pending WAL frames safely)
sqlite3 "$DB" ".timeout 30000" ".backup '$BACKUP_DIR/hub.sqlite3'"
sqlite3 "file:$BACKUP_DIR/hub.sqlite3?mode=ro" "PRAGMA quick_check(1);"
ls -lh "$BACKUP_DIR/hub.sqlite3"
```

Do **not** proceed unless `PRAGMA quick_check(1)` prints `ok` on the backup file.

---

## 4. Repair `raw_fts` Duplicates, Rebuild `raw_fts_rowids` & `VACUUM`

### Step 4A — Deduplicate `raw_fts` & Rebuild `raw_fts` / `raw_chunks_fts` / `raw_fts_rowids`

Use the repository's own `HubStore` canonical single-row FTS builder (`_build_canonical_raw_fts_rows`), graceful blob hydration (`_resolve_full_body`), and privacy/SNR gates so `raw_fts` has **exactly 1 clean canonical row per non-`tool_trace` active `raw_events` row**, pruned mechanical tool rows (`curation_tier = 'tool_trace'`) are NOT re-indexed, `raw_chunks_fts` excludes all `deleted` / `local_only` / `tool_trace` rows, and `raw_fts_rowids` tracks **100%** of indexed FTS rowids:

```bash
RUNTIME_PY="$HOME/.local/share/context-hub-v2/runtime/bin/python3"
DATA_DIR="$HOME/.local/share/context-hub-v2"

"$RUNTIME_PY" - "$DATA_DIR" <<'PY'
import json
import sys
from pathlib import Path
from context_hub.project_search import current_anchors
from context_hub.store import HubStore

data_dir = Path(sys.argv[1])
store = HubStore(data_dir)
try:
    with store._tx(True) as conn:
        before_active = conn.execute("SELECT COUNT(*) FROM raw_events WHERE deleted=0").fetchone()[0]
        skipped_tool_trace = conn.execute(
            "SELECT COUNT(*) FROM raw_events WHERE deleted=0 AND COALESCE(curation_tier, '') = 'tool_trace'"
        ).fetchone()[0]
        before_fts = conn.execute("SELECT COUNT(*) FROM raw_fts").fetchone()[0]
        has_chunks = store._has_raw_chunks_fts(conn)

        conn.execute("DELETE FROM raw_fts")
        if has_chunks:
            conn.execute("DELETE FROM raw_chunks_fts")
        conn.execute("DELETE FROM raw_fts_rowids")

        reindexed = 0
        for row in conn.execute(
            "SELECT id, title, body_text, body_blob_sha256, project, privacy_tier, curation_tier, event_json "
            "FROM raw_events "
            "WHERE deleted=0 AND COALESCE(curation_tier, '') != 'tool_trace' "
            "ORDER BY rowid"
        ):
            raw_id = str(row["id"])
            digest = row["body_blob_sha256"]
            full_body = store._resolve_full_body(row)
            title = str(row["title"] or "")
            project = row["project"]
            tier = str(row["privacy_tier"] or "local_only")
            try:
                ev_obj = json.loads(row["event_json"] or "{}")
            except ValueError:
                ev_obj = {}
            anchors = current_anchors(ev_obj.get("anchors") if isinstance(ev_obj, dict) else None, project)
            header = f"{title}\n{project or ''}\n{' '.join(anchors)}"
            fts_rows = store._build_canonical_raw_fts_rows(raw_id, full_body, header=header)
            chunk_rows = (
                store._build_raw_chunk_fts_rows(
                    raw_id,
                    full_body,
                    title=title,
                    project=project,
                    privacy_tier=tier,
                    has_blob=bool(digest),
                )
                if has_chunks
                else []
            )
            store._insert_raw_fts_rows(conn, raw_id, fts_rows, chunk_rows)
            reindexed += 1

        conn.execute("INSERT INTO raw_fts(raw_fts) VALUES('optimize')")
        if has_chunks:
            conn.execute("INSERT INTO raw_chunks_fts(raw_chunks_fts) VALUES('optimize')")

        after_fts = conn.execute("SELECT COUNT(*) FROM raw_fts").fetchone()[0]
        after_tracked = conn.execute(
            "SELECT COUNT(*) FROM raw_fts_rowids WHERE tbl='raw_fts'"
        ).fetchone()[0]
        print(
            json.dumps(
                {
                    "ok": True,
                    "before_active_raw": before_active,
                    "skipped_tool_trace": skipped_tool_trace,
                    "before_raw_fts": before_fts,
                    "reindexed_active_raw": reindexed,
                    "after_raw_fts": after_fts,
                    "after_tracked_raw_fts": after_tracked,
                },
                indent=2,
            )
        )
finally:
    store.close()
PY
```

### Step 4B — WAL Truncate Checkpoint, `VACUUM` & Optional L1 Compaction

Now checkpoint the WAL cleanly and run `VACUUM` to reclaim freed pages (or run `raw-memory slim-index --yes` if you also want inline blob tiering & `entity_edges` raw-edge pruning):

```bash
DB="$HOME/.local/share/context-hub-v2/hub.sqlite3"

sqlite3 "$DB" <<'SQL'
PRAGMA busy_timeout = 30000;
PRAGMA wal_checkpoint(TRUNCATE);
VACUUM;
PRAGMA wal_checkpoint(TRUNCATE);
PRAGMA quick_check(1);
SQL
```

*(Alternative all-in-one L1 compaction after Step 4A if desired: `raw-memory slim-index --yes` performs blob tiering, stale `raw_chunks_fts` purge, FTS5 `'optimize'`, `wal_checkpoint(TRUNCATE)`, `VACUUM`, and `PRAGMA quick_check(1)` with built-in non-destructive invariant checks.)*

---

## 5. Post-Repair Verification Queries

Verify **every invariant** strictly read-only before restarting services:

```bash
DB="$HOME/.local/share/context-hub-v2/hub.sqlite3"

ls -lh "$DB" "$DB-wal" "$DB-shm" 2>/dev/null || true

sqlite3 "file:$DB?mode=ro" <<'SQL'
.headers on
.mode column
PRAGMA quick_check(1);
SELECT
  (SELECT COUNT(*) FROM raw_events WHERE deleted = 0) AS active_raw_events,
  (SELECT COUNT(*) FROM raw_events WHERE deleted != 0) AS deleted_raw_events,
  (SELECT COUNT(*) FROM raw_fts) AS raw_fts_rows,
  (SELECT COUNT(*) FROM (SELECT raw_id FROM raw_fts GROUP BY raw_id HAVING COUNT(*) > 1)) AS dup_raw_ids,
  (SELECT COUNT(*) FROM raw_fts f
     LEFT JOIN raw_events r ON r.id = f.raw_id
     WHERE r.id IS NULL OR r.deleted != 0 OR COALESCE(r.curation_tier, '') = 'tool_trace') AS orphan_raw_fts_rows,
  (SELECT COUNT(*) FROM raw_events r
     WHERE r.deleted = 0
       AND COALESCE(r.curation_tier, '') != 'tool_trace'
       AND NOT EXISTS (
         SELECT 1 FROM raw_fts_rowids m WHERE m.raw_id = r.id AND m.tbl = 'raw_fts'
       )) AS untracked_active_events,
  (SELECT COUNT(*) FROM raw_chunks_fts f
     JOIN raw_events r ON r.id = f.raw_id
     WHERE r.deleted != 0 OR r.privacy_tier = 'local_only' OR COALESCE(r.curation_tier, '') = 'tool_trace') AS local_only_chunk_leaks;

-- Smoke-test FTS5 query execution
SELECT COUNT(*) AS fts_smoke_hits FROM raw_fts WHERE raw_fts MATCH 'memory' LIMIT 5;
SQL
```

**Required Pass Criteria**:
- `PRAGMA quick_check(1)` == `ok`
- `active_raw_events` and `deleted_raw_events` match Section 1 pre-check **exactly** (zero event loss)
- `dup_raw_ids == 0`
- `orphan_raw_fts_rows == 0`
- `untracked_active_events == 0`
- `local_only_chunk_leaks == 0`
- `hub.sqlite3-wal` is `0` bytes (or absent) and `hub.sqlite3` shrunk substantially

---

## 6. Restart Services & Post-Restart Health Check

```bash
UID_NUM="$(id -u)"
LA_DIR="$HOME/Library/LaunchAgents"

# 1. Re-bootstrap LaunchAgents (only those with existing plists)
for label in app.rawmemory.workbench app.rawmemory.collectors app.rawmemory.dream; do
  if [ -f "$LA_DIR/$label.plist" ]; then
    launchctl bootstrap "gui/$UID_NUM" "$LA_DIR/$label.plist"
  fi
done

# 2. Relaunch Raw Memory.app if installed
if [ -d "/Applications/Raw Memory.app" ]; then
  open -g "/Applications/Raw Memory.app"
fi

# 3. Verify Workbench health & zero new write-lock errors
sleep 3
curl -fsS "http://127.0.0.1:8765/api/v2/health" && echo ""
curl -fsS "http://127.0.0.1:8765/api/v2/context/health?refresh=true" | python3 -m json.tool | head -n 40
```

---

## 7. Rollback Procedure

If any verification invariant fails before restart:

```bash
DATA_DIR="$HOME/.local/share/context-hub-v2"
DB="$DATA_DIR/hub.sqlite3"
# Replace BACKUP_DIR with the exact timestamped directory from Section 3
rm -f "$DB-wal" "$DB-shm"
cp -p "$BACKUP_DIR/hub.sqlite3" "$DB"
sqlite3 "file:$DB?mode=ro" "PRAGMA quick_check(1);"
```

Once verified `ok`, restart services using Section 6. Remove `$BACKUP_DIR` only after confirming 24+ hours of healthy operation with zero `database is locked` errors in `~/.local/share/context-hub-v2/logs/ai_diagnostics.jsonl`.
