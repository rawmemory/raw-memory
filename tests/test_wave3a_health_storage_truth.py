"""Wave 3A Core Storage, WAL Stability, Truthful Health, 200-Line MEMORY.md & Vault Polish tests."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from context_hub import curation_rules, mcp_server
from context_hub.blob_store import chunk_text
from context_hub.md_memory import (
    MEMORY_TOC_MAX_LINES,
    MarkdownMemoryStore,
    _find_unclosed_backtick_run,
    _one_line,
    _toc_safe_text,
)
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.project_search import current_anchors
from context_hub.store import HubStore, HubStoreError
from context_hub.tokenizer import index_tokens
from context_vault.entities import (
    extract_record_fields_with_tiers,
    flatten_autofill_bundle_fields,
    mask_field_preview,
    mask_value,
    merge_autofill_bundle,
)

DAY_MS = 86_400_000
REPO_ROOT = Path(__file__).resolve().parents[1]

_BANNED_UI_JARGON = (
    "LaunchAgent",
    "程序性规则",
    "L0 原文",
    "AutoDream",
    "反查衍生",
    "raw_events",
    "content_hash",
    "upsert",
    "local_only",
    "shareable",
)


def _ingest(
    store: HubStore,
    *,
    source: str,
    source_id: str,
    text: str,
    t_start: int,
    created_at_override: int | None = None,
    title: str = "Test Event",
    kind: str = "note",
    privacy_tier: str = "shareable",
) -> str:
    res = store.ingest_event(
        RawEventIn(
            source=source,
            kind=kind,
            t_start=t_start,
            t_end=t_start + 1000,
            actor="self",
            content={"title": title, "text": text},
            provenance=Provenance(connector="test-conn", source_id=source_id),
            privacy=Privacy(tier=privacy_tier),
        ),
        write_l0=False,
        sync_md=False,
    )
    ev_id = str(res["event"]["id"])
    if created_at_override is not None:
        with store._tx(True) as conn:
            conn.execute(
                "UPDATE raw_events SET created_at=? WHERE id=?",
                (int(created_at_override), ev_id),
            )
    return ev_id


# ===========================================================================
# 1. SQLite WAL Stability, Non-Blocking Passive Checkpointing & Runbook (C2)
# ===========================================================================


def test_sqlite_wal_pragmas_passive_checkpoint_and_retry_hygiene(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_wal"
    store = HubStore(hub_dir)
    try:
        # Write transactions must apply WAL-safe pragmas on every connection
        with store._tx(True) as conn:
            journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            synchronous = int(conn.execute("PRAGMA synchronous").fetchone()[0])
            autocheckpoint = int(conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0])
            journal_limit = int(conn.execute("PRAGMA journal_size_limit").fetchone()[0])
            foreign_keys = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
            busy_timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])

        assert journal_mode == "wal"
        assert synchronous == 1  # NORMAL
        assert autocheckpoint == HubStore.SQLITE_WAL_AUTOCHECKPOINT_PAGES
        assert journal_limit == HubStore.SQLITE_JOURNAL_SIZE_LIMIT_BYTES
        assert foreign_keys == 1
        assert busy_timeout == 30_000

        # Ingest events to populate WAL, then run explicit non-blocking PASSIVE checkpoint
        now = now_ms()
        for i in range(5):
            _ingest(
                store,
                source="ai_chat",
                source_id=f"wal-{i}",
                text=f"WAL stability test payload {i} " + ("x" * 256),
                t_start=now - i * 1000,
            )

        res = store.checkpoint_wal(mode="PASSIVE")
        assert res["mode"] == "PASSIVE"
        assert res["busy"] == 0
        assert res["ok"] is True

        # Non-blocking PASSIVE checkpoint succeeds without deadlocking even while a read_snapshot is open
        with store.read_snapshot():
            res_with_reader = store.checkpoint_wal(mode="PASSIVE")
            assert res_with_reader["mode"] == "PASSIVE"
            assert res_with_reader["busy"] in (0, 1)

        # Invalid checkpoint mode fails closed (400)
        with pytest.raises(HubStoreError) as exc_bad:
            store.checkpoint_wal(mode="INVALID; DROP TABLE raw_events")
        assert exc_bad.value.status == 400

        # Opportunistic automatic passive checkpoint triggers when WAL threshold is crossed & respects cooldown
        store.SQLITE_WAL_PASSIVE_CHECKPOINT_BYTES = 1  # type: ignore[misc]
        store.SQLITE_WAL_PASSIVE_CHECKPOINT_COOLDOWN_S = 0.0  # type: ignore[misc]
        store._last_wal_checkpoint_mono = 0.0
        _ingest(store, source="ai_chat", source_id="wal-trigger", text="trigger passive", t_start=now)
        first_cp = store._last_wal_checkpoint_mono
        assert first_cp > 0.0

        store.SQLITE_WAL_PASSIVE_CHECKPOINT_COOLDOWN_S = 3600.0  # type: ignore[misc]
        _ingest(store, source="ai_chat", source_id="wal-cooldown", text="within cooldown", t_start=now + 1)
        assert store._last_wal_checkpoint_mono == first_cp

        # Read-only HubStore rejects checkpoint_wal (403)
        ro = HubStore(hub_dir, read_only=True)
        try:
            with pytest.raises(HubStoreError) as exc_ro:
                ro.checkpoint_wal(mode="PASSIVE")
            assert exc_ro.value.status == 403
        finally:
            ro.close()
    finally:
        store.close()


def test_begin_with_retry_recovers_from_transient_lock_and_fails_fast_on_other_errors() -> None:
    class _FakeConn:
        def __init__(self, failures: list[Exception]) -> None:
            self.failures = list(failures)
            self.calls = 0

        def execute(self, sql: str) -> None:
            assert sql == "BEGIN IMMEDIATE"
            self.calls += 1
            if self.failures:
                raise self.failures.pop(0)

    conn_ok = _FakeConn(
        [
            sqlite3.OperationalError("database is locked"),
            sqlite3.OperationalError("database table is busy"),
        ]
    )
    HubStore._begin_with_retry(conn_ok, budget_s=5.0, max_attempts=5)  # type: ignore[arg-type]
    assert conn_ok.calls == 3

    conn_syntax = _FakeConn([sqlite3.OperationalError("near 'BAD': syntax error")])
    with pytest.raises(sqlite3.OperationalError, match="syntax error"):
        HubStore._begin_with_retry(conn_syntax, budget_s=5.0, max_attempts=5)  # type: ignore[arg-type]
    assert conn_syntax.calls == 1


def test_fts_recovery_runbook_exists_and_procedure_repairs_duplicates_cleanly(tmp_path: Path) -> None:
    runbook = REPO_ROOT / "docs/runbooks/live-fts-vacuum-recovery.md"
    assert runbook.is_file()
    text = runbook.read_text(encoding="utf-8")
    for required in (
        "PRAGMA quick_check(1)",
        "PRAGMA wal_checkpoint(TRUNCATE)",
        "VACUUM",
        "raw_fts_rowids",
        "launchctl bootout",
        "lsof",
        ".backup",
        "local_only",
    ):
        assert required in text, f"Runbook missing required safety section/command: {required}"

    # Simulate live duplicate raw_fts + missing raw_fts_rowids + local_only chunk leak, then run runbook repair
    hub_dir = tmp_path / "hub_fts_repair"
    store = HubStore(hub_dir)
    try:
        now = now_ms()
        ev1 = _ingest(
            store,
            source="ai_chat",
            source_id="fts-1",
            text="QuantumWalStabilityToken alpha payload",
            t_start=now - 2000,
            privacy_tier="shareable",
        )
        ev2 = _ingest(
            store,
            source="browser",
            source_id="fts-2",
            text="PrivateLocalOnlySecretChunk beta payload",
            t_start=now - 1000,
            privacy_tier="local_only",
        )
        # Inject duplicate raw_fts rows + clear raw_fts_rowids to mimic +42,439 dup corruption
        with store._tx(True) as conn:
            conn.execute("INSERT INTO raw_fts(raw_id, tokens) VALUES (?, ?)", (ev1, "quantumwalstabilitytoken dup"))
            conn.execute("INSERT INTO raw_fts(raw_id, tokens) VALUES (?, ?)", (ev1, "quantumwalstabilitytoken dup2"))
            conn.execute("DELETE FROM raw_fts_rowids WHERE raw_id=?", (ev1,))
            if store._has_raw_chunks_fts(conn):
                conn.execute(
                    "INSERT INTO raw_chunks_fts(raw_id, chunk_offset, chunk_len, tokens) VALUES (?, ?, ?, ?)",
                    (ev2, 0, 10, "leaked local_only chunk"),
                )
            dup_before = conn.execute(
                "SELECT COUNT(*) FROM (SELECT raw_id FROM raw_fts GROUP BY raw_id HAVING COUNT(*) > 1)"
            ).fetchone()[0]
            assert dup_before == 1

            # Execute exact Step 4A repair logic from runbook
            has_chunks = store._has_raw_chunks_fts(conn)
            conn.execute("DELETE FROM raw_fts")
            if has_chunks:
                conn.execute("DELETE FROM raw_chunks_fts")
            conn.execute("DELETE FROM raw_fts_rowids")
            for row in conn.execute(
                "SELECT id, title, body_text, body_blob_sha256, project, privacy_tier, event_json "
                "FROM raw_events WHERE deleted=0 ORDER BY rowid"
            ):
                rid = str(row["id"])
                digest = row["body_blob_sha256"]
                full_body = str(store.blobs.get_text(digest)["text"]) if digest else str(row["body_text"] or "")
                title = str(row["title"] or "")
                project = row["project"]
                tier = str(row["privacy_tier"] or "local_only")
                ev_obj = json.loads(row["event_json"] or "{}")
                anchors = current_anchors(ev_obj.get("anchors"), project)
                header = f"{title}\n{project or ''}\n{' '.join(anchors)}"
                fts_rows = [
                    (rid, index_tokens(f"{header}\n{chunk}" if idx == 0 else chunk))
                    for idx, chunk in enumerate(chunk_text(full_body) if full_body else [""])
                ]
                chunk_rows = (
                    store._build_raw_chunk_fts_rows(
                        rid,
                        full_body,
                        title=title,
                        project=project,
                        privacy_tier=tier,
                        has_blob=bool(digest),
                    )
                    if has_chunks
                    else []
                )
                store._insert_raw_fts_rows(conn, rid, fts_rows, chunk_rows)
            conn.execute("INSERT INTO raw_fts(raw_fts) VALUES('optimize')")

            # Verify Section 5 post-repair invariants
            assert conn.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok"
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM (SELECT raw_id FROM raw_fts GROUP BY raw_id HAVING COUNT(*) > 1)"
                ).fetchone()[0]
                == 0
            )
            assert (
                conn.execute(
                    """SELECT COUNT(*) FROM raw_events r
                       WHERE r.deleted = 0
                         AND NOT EXISTS (
                           SELECT 1 FROM raw_fts_rowids m WHERE m.raw_id = r.id AND m.tbl = 'raw_fts'
                         )"""
                ).fetchone()[0]
                == 0
            )
            if has_chunks:
                assert (
                    conn.execute(
                        """SELECT COUNT(*) FROM raw_chunks_fts f
                           JOIN raw_events r ON r.id = f.raw_id
                           WHERE r.deleted != 0 OR r.privacy_tier = 'local_only'"""
                    ).fetchone()[0]
                    == 0
                )
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM raw_fts WHERE raw_fts MATCH 'quantumwalstabilitytoken'"
                ).fetchone()[0]
                == 1
            )
    finally:
        store.close()


# ===========================================================================
# 2. Truthful `/api/v2/context/health` — Stale Builtins, Silent-OK Stalls & Degraded Daemons (C5)
# ===========================================================================


def test_context_health_detects_stale_builtin_clipboard_and_silent_ok_obsidian(tmp_path: Path) -> None:
    """Verify 3d high-freq staleness, 7d silent-OK stall on continuous narrative channels, and P1-1 idle KB freshness."""
    hub_dir = tmp_path / "hub_health_stale"
    store = HubStore(hub_dir)
    try:
        now = now_ms()
        # 1. Builtin `clipboard` (no plugin) frozen 3.4 days -> MUST report stale (>3d)
        _ingest(
            store,
            source="clipboard",
            source_id="clip-1",
            text="Copied snippet from 3.4 days ago",
            t_start=now - int(3.4 * DAY_MS),
            created_at_override=now - int(3.4 * DAY_MS),
        )
        # 2. Builtin `ai_chat` active 1 hour ago -> fresh
        _ingest(
            store,
            source="ai_chat",
            source_id="chat-1",
            text="Fresh coding conversation",
            t_start=now - 3_600_000,
            created_at_override=now - 3_600_000,
        )
        # 3. Continuous narrative plugin `im.demo` frozen 11 days even though last_run says ok=True 5 min ago -> MUST report stale (>7d)
        _ingest(
            store,
            source="im.demo",
            source_id="im-1",
            text="Old IM message from 11 days ago",
            t_start=now - 11 * DAY_MS,
            created_at_override=now - 11 * DAY_MS,
        )
        # 4. Low-cadence personal knowledge base `notes.obsidian` untouched 11 days with healthy sync 5 min ago -> fresh under P1-1
        _ingest(
            store,
            source="notes.obsidian",
            source_id="obs-1",
            text="Idle Obsidian note from 11 days ago",
            t_start=now - 11 * DAY_MS,
            created_at_override=now - 11 * DAY_MS,
        )
        # 5. Hybrid tracker `dev.github` with 16d-old event but successful sync 5 min ago -> NOT stale (live_state/hybrid contract)
        _ingest(
            store,
            source="dev.github",
            source_id="gh-1",
            text="GitHub issue",
            t_start=now - 16 * DAY_MS,
            created_at_override=now - 16 * DAY_MS,
        )

        plugins = [
            {
                "id": "rawmemory-connector-demo-im",
                "name": "社区聊天",
                "source_namespace": "im.demo",
                "consumption_mode": "narrative",
                "enabled": True,
                "last_run": {"at_ms": now - 300_000, "ok": True},
            },
            {
                "id": "rawmemory-connector-obsidian",
                "name": "Obsidian 笔记",
                "source_namespace": "notes.obsidian",
                "consumption_mode": "narrative",
                "enabled": True,
                "last_run": {"at_ms": now - 300_000, "ok": True},
            },
            {
                "id": "rawmemory-connector-github",
                "name": "GitHub",
                "source_namespace": "dev.github",
                "consumption_mode": "hybrid",
                "enabled": True,
                "last_run": {"at_ms": now - 300_000, "ok": True},
            },
        ]

        health = store.get_context_health(plugins=plugins, now_ms=now)
        stale = health["dimensions"]["freshness"]["metrics"]["stale_sources"]
        assert "clipboard" in stale
        assert "im.demo" in stale
        assert "notes.obsidian" not in stale
        assert "ai_chat" not in stale
        assert "dev.github" not in stale
        assert health["by_source"]["clipboard"]["stale"] is True
        assert health["by_source"]["im.demo"]["stale"] is True
        assert health["by_source"]["notes.obsidian"]["stale"] is False
        assert health["by_source"]["ai_chat"]["stale"] is False
        assert health["dimensions"]["freshness"]["score"] == 70  # 100 - 2 * 15
        assert any(a["id"] == "stale:clipboard" for a in health["alerts"])
        assert any(a["id"] == "stale:im.demo" for a in health["alerts"])
        assert not any(a["id"] == "stale:notes.obsidian" for a in health["alerts"])

        # Zero banned jargon in any summary or alert
        texts = [d["summary"] for d in health["dimensions"].values()] + [
            f"{a['title']} {a['detail']} {a['action_label']}" for a in health["alerts"]
        ]
        joined = "\n".join(texts)
        for banned in _BANNED_UI_JARGON:
            assert banned not in joined
    finally:
        store.close()


def test_context_health_surfaces_degraded_daemon_health_in_failing_plugins(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_health_daemon"
    store = HubStore(hub_dir)
    try:
        now = now_ms()
        _ingest(
            store,
            source="wechat",
            source_id="wc-1",
            text="Recent OCR WeChat message",
            t_start=now - 60_000,
            created_at_override=now - 60_000,
        )

        # Write persistent plugin_state/rawmemory-connector-wechat/daemon_health.json
        wechat_state = hub_dir / "plugin_state" / "rawmemory-connector-wechat"
        wechat_state.mkdir(parents=True, exist_ok=True)
        (wechat_state / "daemon_health.json").write_text(
            json.dumps(
                {
                    "status": "degraded",
                    "screen_capture_granted": True,
                    "accessibility_trusted": False,
                    "paused": False,
                    "notif_attached": False,
                    "last_error_code": "tcc_accessibility_denied",
                }
            ),
            encoding="utf-8",
        )

        # Also plant an orphaned degraded daemon_health.json for an UNINSTALLED plugin -> must NOT false-positive!
        orphan_state = hub_dir / "plugin_state" / "rawmemory-connector-lark"
        orphan_state.mkdir(parents=True, exist_ok=True)
        (orphan_state / "daemon_health.json").write_text(
            json.dumps({"status": "error", "last_error_code": "auth_required"}),
            encoding="utf-8",
        )

        plugins = [
            {
                "id": "rawmemory-connector-wechat",
                "name": "微信记录",
                "source_namespace": "wechat",
                "consumption_mode": "narrative",
                "enabled": True,
                "last_run": None,  # Daemon plugin has no failing sync last_run
            }
        ]
        health = store.get_context_health(plugins=plugins, now_ms=now)
        ing = health["dimensions"]["ingestion"]
        assert ing["score"] == 75  # Truthfully lowered from 100!
        assert ing["status"] == "warn"
        assert ing["metrics"]["failing_plugins"] == 1
        assert ing["metrics"]["degraded_daemons"] == ["wechat"]
        wc = health["by_source"]["wechat"]
        assert wc["daemon_degraded"] is True
        assert wc["daemon_status"] == "degraded"
        assert wc["daemon_error_code"] == "tcc_accessibility_denied"
        wc_alerts = [a for a in health["alerts"] if a.get("source") == "wechat"]
        assert len(wc_alerts) == 1
        assert "辅助功能" in wc_alerts[0]["detail"]

        # Disabled plugin must NOT lower ingestion score
        disabled_plugins = [{**plugins[0], "enabled": False}]
        health_disabled = store.get_context_health(plugins=disabled_plugins, now_ms=now)
        assert health_disabled["dimensions"]["ingestion"]["score"] == 100
        assert health_disabled["dimensions"]["ingestion"]["metrics"]["failing_plugins"] == 0

        # Paused daemon must NOT lower ingestion score
        (wechat_state / "daemon_health.json").write_text(
            json.dumps({"status": "paused", "paused": True, "last_error_code": ""}),
            encoding="utf-8",
        )
        health_paused = store.get_context_health(plugins=plugins, now_ms=now)
        assert health_paused["dimensions"]["ingestion"]["score"] == 100
        assert health_paused["by_source"]["wechat"]["daemon_degraded"] is False

        # Direct call with plugins=None discovers installed+enabled manifest + daemon_health (ignoring uninstalled orphan)
        (wechat_state / "daemon_health.json").write_text(
            json.dumps({"status": "error", "last_error_code": "tcc_screen_capture_denied"}),
            encoding="utf-8",
        )
        pdir = hub_dir / "plugins" / "rawmemory-connector-wechat"
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "manifest.json").write_text(
            json.dumps(
                {
                    "id": "rawmemory-connector-wechat",
                    "name": "微信记录",
                    "source_namespace": "wechat",
                    "schema_version": 2,
                    "consumption_mode": "narrative",
                }
            ),
            encoding="utf-8",
        )
        (hub_dir / "plugins_state.json").write_text(
            json.dumps({"enabled": {"rawmemory-connector-wechat": True}}),
            encoding="utf-8",
        )
        health_auto = store.get_context_health(now_ms=now)
        assert health_auto["dimensions"]["ingestion"]["metrics"]["failing_plugins"] == 1
        assert health_auto["dimensions"]["ingestion"]["metrics"]["degraded_daemons"] == ["wechat"]
        assert health_auto["dimensions"]["ingestion"]["score"] == 75

        # Preserve f42cca4c memory_index_lines accuracy with 200-line Markdown-First memory/MEMORY.md
        ms = MarkdownMemoryStore(hub_dir / "memory")
        for i in range(60):
            ms.upsert_card(
                title=f"Active Preference {i:02d}",
                body=f"Detailed active preference rule {i}.",
                kind="preference",
                reindex=False,
            )
        ms.reindex_toc()
        health_md = store.get_context_health(plugins=plugins, now_ms=now)
        ret_metrics = health_md["dimensions"]["retrieval_efficiency"]["metrics"]
        assert 60 <= ret_metrics["memory_index_lines"] <= 200
        assert ret_metrics["memory_index_within_cap"] is True
    finally:
        store.close()


# ===========================================================================
# 3. MEMORY.md 200-Line Cap & Safe Inline-Code Truncation (UI-P1-4)
# ===========================================================================


def test_memory_md_200_line_cap_unhides_active_cards_and_enforces_hard_cap(tmp_path: Path) -> None:
    assert MEMORY_TOC_MAX_LINES == 200
    mem_dir = tmp_path / "memory"
    ms = MarkdownMemoryStore(mem_dir)

    # 70 active cards (similar to live 51+ cards) must ALL appear cleanly without hiding +21 cards!
    for i in range(25):
        ms.upsert_project_readme(
            project=f"proj-{i:02d}",
            display_name=f"Project {i:02d}",
            summary=f"Canonical summary for project {i:02d}.",
            reindex=False,
        )
    for i in range(30):
        ms.upsert_card(
            title=f"User Rule {i:02d}",
            body=f"Durable personal workflow rule {i}.",
            kind="workflow",
            summary=f"Workflow summary {i}",
            reindex=False,
        )
    for i in range(15):
        ms.upsert_card(
            title=f"Global Decision {i:02d}",
            body=f"Strategic decision statement {i}.",
            kind="decision",
            summary=f"Decision summary {i}",
            reindex=False,
        )
    toc_70 = ms.reindex_toc()
    lines_70 = toc_70.splitlines()
    assert 70 < len(lines_70) <= 200
    assert "more active cards" not in toc_70
    assert ms.lint()["ok"] is True

    # Adding 180 more cards (250 total) must still strictly stay <= 200 lines with overflow footer
    for i in range(180):
        ms.upsert_card(
            title=f"Extra Rule {i:03d}",
            body=f"Extra operational rule {i}.",
            kind="fact",
            summary=f"Extra summary {i}",
            reindex=False,
        )
    toc_250 = ms.reindex_toc()
    lines_250 = toc_250.splitlines()
    assert len(lines_250) <= 200
    assert "more active cards" in toc_250
    assert ms.lint()["ok"] is True


def test_one_line_and_toc_safe_text_never_emit_unbalanced_backticks(tmp_path: Path) -> None:
    # Exact live regression from wb-desktop-memory.png / SessionStart hook!
    live_summary = (
        "macOS 剪贴板采集工具（原名 ClipContext），遵循 X for Agent 端侧工具家族命名公式，"
        "兼容原 `com.benzema.ClipContext` Bundle ID 与历史数据"
    )
    truncated = _toc_safe_text(live_summary, 76)
    assert len(truncated) <= 76
    assert truncated.endswith("…")
    assert _find_unclosed_backtick_run(truncated) is None
    assert truncated.count("`") % 2 == 0
    assert "`com.benzema.C`…" in truncated

    # Edge cases: slice right after opening backtick, double backticks, triple fences, unbalanced input, tiny cap
    samples = [
        ("prefix `very_long_identifier_name` suffix", 9),
        ("prefix `very_long_identifier_name` suffix", 10),
        ("prefix `a` and `very_long_identifier_name`", 20),
        ("Use ``double `nested` backticks`` cleanly", 22),
        ("```python\ndef foo(): pass\n```", 18),
        ("already unbalanced `orphan backtick", 100),
        ("`onlycodeidentifier`", 4),
        ("`onlycodeidentifier`", 2),
    ]
    for raw, cap in samples:
        out_one = _one_line(raw, cap)
        out_toc = _toc_safe_text(raw, cap)
        assert len(out_one) <= cap
        assert len(out_toc) <= cap
        assert _find_unclosed_backtick_run(out_one) is None, f"Unbalanced _one_line({raw!r}, {cap}) -> {out_one!r}"
        assert _find_unclosed_backtick_run(out_toc) is None, f"Unbalanced _toc_safe_text({raw!r}, {cap}) -> {out_toc!r}"

    # End-to-end MEMORY.md render check
    ms = MarkdownMemoryStore(tmp_path / "mem_bt")
    ms.upsert_project_readme(
        project="clip-for-agent",
        display_name="Clip for Agent",
        summary=live_summary,
    )
    toc = (tmp_path / "mem_bt" / "MEMORY.md").read_text(encoding="utf-8")
    for line in toc.splitlines():
        if line.startswith("- ["):
            assert _find_unclosed_backtick_run(line) is None, f"Broken TOC line: {line!r}"


def test_memory_md_200_line_spec_consistency_across_owned_prompts_and_skills() -> None:
    assert "<= 200 lines" in mcp_server.MCP_INSTRUCTIONS
    assert "<= 50 lines" not in mcp_server.MCP_INSTRUCTIONS
    assert "≤ 200 lines" in curation_rules.ALWAYS_ON_MEMORY_RULE
    assert "≤ 50 lines" not in curation_rules.ALWAYS_ON_MEMORY_RULE
    assert "200 行" in curation_rules._FALLBACK_RULES
    assert "50 行" not in curation_rules._FALLBACK_RULES
    assert "≤200 行" in curation_rules.build_curator_prompt()
    assert "≤50 行" not in curation_rules.build_curator_prompt()
    assert "≤200 行" in curation_rules.build_dream_prompt()
    assert "≤50 行" not in curation_rules.build_dream_prompt()

    repo_skill = (REPO_ROOT / "skills/context-curator/SKILL.md").read_text(encoding="utf-8")
    bundled_skill = (
        REPO_ROOT / "packages/hub/src/context_hub/bundled_skills/context-curator/SKILL.md"
    ).read_text(encoding="utf-8")
    assert repo_skill == bundled_skill
    assert "硬上限 `<= 200` 行" in repo_skill
    assert "`<= 50` 行" not in repo_skill


# ===========================================================================
# 4. Vault Short-Value Masking & Self-Profile `birth_date` Dedup (UI-P2)
# ===========================================================================


def test_vault_masking_never_leaks_single_char_or_short_plaintext() -> None:
    # 1-char values must NEVER render as `男***` or expose the single character
    for kind in ("name", "text", "short", "generic"):
        masked = mask_value(kind, "男")
        assert masked == "***", f"mask_value({kind!r}, '男') returned {masked!r}"
        assert "男" not in masked

    assert mask_field_preview("gender", "男") == "***"
    assert mask_field_preview("birth_date", "1992-05-18") == "1992-**-**"
    assert mask_value("text", "中国") == "***"
    assert mask_value("text", "小张同学") == "小***学"
    assert mask_value("email", "a@example.com") == "***@example.com"
    assert mask_value("email", "alice@example.com") == "al***@example.com"
    assert mask_value("phone", "1234567") == "****"
    assert mask_value("phone", "13800138000") == "138****8000"

    # 7- and 8-char generic secrets must NEVER leak unmasked plaintext
    for val in ("1234567", "12345678"):
        m = mask_value("generic", val)
        assert "*" in m
        assert m != val


def test_vault_self_profile_deduplicates_birth_date_and_masks_cleanly() -> None:
    records: list[dict[str, Any]] = [
        {
            "id": "rec_profile",
            "kind": "person_profile",
            "label": "本人基础资料",
            "secret": {
                "full_name": "张三",
                "birth_date": "1992-05-18",
                "gender": "男",
                "custom_fields": {
                    "出生日期": "1992-05-18",
                    "birth_date": "1992-05-18",
                    "birthday": "1992-05-18",
                    "性别": "男",
                    "GitHub Handle": "benzema",
                },
            },
        },
        {
            "id": "rec_id_card",
            "kind": "identity_doc",
            "label": "居民身份证",
            "secret": {
                "doc_type": "cn_id_card",
                "holder_name": "张三",
                "doc_number": "31010119920518123X",
            },
        },
    ]

    plain = merge_autofill_bundle("self", records, masked=False)
    assert plain["basic_fields"]["birth_date"] == "1992-05-18"
    assert plain["basic_fields"]["gender"] == "男"
    assert "出生日期" not in plain["custom_fields"]
    assert "birth_date" not in plain["custom_fields"]
    assert "birthday" not in plain["custom_fields"]
    assert "性别" not in plain["custom_fields"]
    assert plain["custom_fields"] == {"GitHub Handle": "benzema"}

    masked = merge_autofill_bundle("self", records, masked=True)
    assert masked["basic_fields"]["birth_date"] == "1992-**-**"
    assert masked["basic_fields"]["gender"] == "***"
    assert "男" not in masked["basic_fields"]["gender"]
    assert "出生日期" not in masked["custom_fields"]

    # When only custom_fields holds `出生日期`, promote cleanly to basic_fields without duplicating
    only_custom = merge_autofill_bundle(
        "self",
        [
            {
                "id": "rec_custom_only",
                "kind": "person_profile",
                "label": "本人",
                "secret": {
                    "full_name": "李四",
                    "custom_fields": {"出生日期": "1995-08-20", "团队": "Core"},
                },
            }
        ],
        masked=False,
    )
    assert only_custom["basic_fields"]["birth_date"] == "1995-08-20"
    assert "出生日期" not in only_custom["custom_fields"]
    assert only_custom["custom_fields"] == {"团队": "Core"}

    # extract_record_fields_with_tiers deduplicates alias keys & redundant custom_fields
    entries = extract_record_fields_with_tiers(
        "person_profile",
        {
            "birth_date": "1992-05-18",
            "birthday": "1992-05-18",
            "dob": "1992-05-18",
            "custom_fields": {"出生日期": "1992-05-18", "备注代号": "alpha"},
        },
    )
    birth_entries = [e for e in entries if e["field_key"] == "birth_date" or e["field_label"] == "出生日期"]
    assert len(birth_entries) == 1
    cf_entry = next(e for e in entries if e["field_key"] == "custom_fields")
    assert cf_entry["value"] == {"备注代号": "alpha"}

    # flatten_autofill_bundle_fields also refuses duplicate birth_date custom_fields
    flat = flatten_autofill_bundle_fields(
        {
            "basic_fields": {"birth_date": "1992-05-18"},
            "custom_fields": {"出生日期": "1992-05-18", "birthday": "1992-05-18", "team": "Raw"},
        }
    )
    assert flat == {"birth_date": "1992-05-18", "team": "Raw"}
