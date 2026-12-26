"""Wave 3K-1 regressions: Mobile Sync Markdown-mode 409 freeze & collector log throttling."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from context_collectors import cli as collectors_cli
from context_hub import mobile_export, mobile_sync
from context_hub.diagnostics_log import read_recent_diagnostics
from context_hub.evidence_visibility import withheld_project_refs
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.md_memory_bridge import is_markdown_memory_active, memory_root_dir
from context_hub.mobile_export import _SnapshotGuard, export_mobile_snapshot
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore, HubStoreError


def _ingest_note(
    store: HubStore,
    source_id: str,
    text: str,
    *,
    project: str | None = None,
    privacy_tier: str = "shareable",
    valid_until: int | None = None,
    t_start: int | None = None,
) -> str:
    ts = now_ms() - 10_000 if t_start is None else t_start
    res = store.ingest_event(
        RawEventIn(
            source="ai_chat",
            kind="chat_turn",
            t_start=ts,
            t_end=ts + 1_000,
            actor="self",
            project=project,
            content={"title": f"Note {source_id}", "text": text},
            context={"role": "user", "session_id": f"sess_{source_id}"},
            provenance=Provenance(connector="ai_chat", source_id=source_id),
            privacy=Privacy(tier=privacy_tier),
        )
    )
    ev_id = str(res["event"]["id"])
    if valid_until is not None:
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET valid_until=? WHERE id=?", (valid_until, ev_id))
    return ev_id


def _ingest_dialogue_voice(store: HubStore, source_id: str, project: str) -> str:
    """Seed a shareable dialogue voice row (rm_voice_allowed == 1, < 2)."""
    ts = now_ms() - 30_000
    body = "A: 今天先同步下接口进展。\nB: 好的，我下午把字段补齐。"
    res = store.ingest_event(
        RawEventIn(
            source="voice",
            kind="transcript_segment",
            t_start=ts,
            t_end=ts + 5_000,
            actor="self",
            project=project,
            content={
                "title": "Dialogue clip",
                "text": body,
                "spans": [
                    {"start": 0.0, "end": 2.0, "speaker": "A", "text": "今天先同步下接口进展。"},
                    {"start": 2.0, "end": 4.5, "speaker": "B", "text": "好的，我下午把字段补齐。"},
                ],
            },
            context={
                "capture_mode": "always_on",
                "speaker_assessment": "dialogue",
                "source_device": "iphone",
                "time_zone": "UTC",
            },
            provenance=Provenance(connector="record-for-agent/icloud-drive", source_id=source_id),
            privacy=Privacy(tier="shareable"),
        )
    )
    return str(res["event"]["id"])


def _init_md_store(data_dir: Path) -> MarkdownMemoryStore:
    ms = MarkdownMemoryStore(memory_root_dir(data_dir))
    ms.reindex_toc()
    assert is_markdown_memory_active(data_dir) is True
    return ms


def test_markdown_mode_mobile_export_ignores_stale_sqlite_project_profile_needs_review_and_expired(
    tmp_path: Path,
) -> None:
    """Reproduce live P1 409 freeze: active Markdown project cards + stale SQLite project_profiles."""
    hub_dir = tmp_path / "hub"
    out_dir = tmp_path / "mobile_out"
    store = HubStore(hub_dir)
    try:
        ev_raw_mem = _ingest_note(
            store, "ev-rm-1", "Raw Memory local-first engine milestones.", project="raw-memory"
        )
        ev_active_2 = _ingest_note(
            store, "ev-gh-live", "Active repo work on github-sync.", project="github-sync"
        )
        ev_expired = _ingest_note(
            store,
            "ev-gh-expired",
            "Old expired GitHub reference.",
            project="github-sync",
        )

        # Legacy SQLite project_profiles rows:
        # 1) raw-memory marked needs_review=1
        # 2) github-sync citing an event whose valid_until subsequently expires
        store.upsert_project_profile(
            {
                "project": "raw-memory",
                "display_name": "Raw Memory (Legacy)",
                "summary": "Legacy SQLite profile waiting review.",
                "evidence_ids": [ev_raw_mem],
                "updated_by": "autodream",
            }
        )
        store.upsert_project_profile(
            {
                "project": "github-sync",
                "display_name": "GitHub Sync (Legacy)",
                "summary": "Legacy SQLite profile with expired evidence.",
                "evidence_ids": [ev_expired],
                "updated_by": "autodream",
            }
        )
        with store._tx(True) as conn:
            conn.execute("UPDATE project_profiles SET needs_review=1 WHERE project='raw-memory'")
            conn.execute(
                "UPDATE raw_events SET valid_until=? WHERE id=?",
                (now_ms() - 60_000, ev_expired),
            )

        # Confirm the exact live condition: check_profiles=True withholds both; check_profiles=False withholds neither
        with store._tx(False) as conn:
            assert withheld_project_refs(conn, {"raw-memory", "github-sync"}, check_profiles=True) == {
                "raw-memory",
                "github-sync",
            }
            assert (
                withheld_project_refs(conn, {"raw-memory", "github-sync"}, check_profiles=False)
                == set()
            )

        # Activate Markdown-First memory with active project cards citing valid shareable evidence
        ms = _init_md_store(hub_dir)
        ms.upsert_card(
            title="Raw Memory",
            body="Local-first personal memory engine.",
            kind="project",
            project="raw-memory",
            evidence_ids=[ev_raw_mem],
            reindex=True,
        )
        ms.upsert_card(
            title="GitHub Sync",
            body="Incremental GitHub connector.",
            kind="project",
            project="github-sync",
            evidence_ids=[ev_active_2],
            reindex=True,
        )

        # Previously raised HubStoreError(409) permanently; now exports cleanly (200 / ok=True)
        res = export_mobile_snapshot(store, out_dir)
        assert res["ok"] is True
        assert (out_dir / "snapshot_manifest.json").is_file()

        mv2 = json.loads((out_dir / "memory_v2.json").read_text(encoding="utf-8"))
        exported_slugs = {p["project"] for p in mv2["active_projects"]}
        assert {"raw-memory", "github-sync"} <= exported_slugs
        md_text = (out_dir / "MEMORY.md").read_text(encoding="utf-8")
        assert "`raw-memory`" in md_text
        assert "`github-sync`" in md_text

        # End-to-end sync_if_enabled also succeeds cleanly
        mobile_sync.configure_mobile_sync(store, out_dir, max_days=30)
        sync_res = mobile_sync.sync_if_enabled(store, force_export=True)
        assert sync_res is not None and sync_res["ok"] is True
    finally:
        store.close()


def test_fail_closed_privacy_preserved_for_private_only_project_in_markdown_and_sqlite_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Private-only projects must be filtered out cleanly AND _SnapshotGuard must still 409 on leak."""
    # --- Mode 1: Markdown-First active (md_active=True) ---
    hub_md = tmp_path / "hub_md"
    out_md = tmp_path / "out_md"
    store_md = HubStore(hub_md)
    try:
        ev_global = _ingest_note(store_md, "ev-md-global", "General shareable note.", project=None)
        ev_pub = _ingest_note(
            store_md, "ev-md-pub", "Public app roadmap.", project="public-app"
        )
        _ingest_note(
            store_md,
            "ev-md-priv",
            "Top secret private project detail.",
            project="secret-lab",
            privacy_tier="local_only",
        )

        ms = _init_md_store(hub_md)
        ms.upsert_card(
            title="Public App",
            body="Shareable public app card.",
            kind="project",
            project="public-app",
            evidence_ids=[ev_pub],
            reindex=False,
        )
        # Card for private-only project citing an unrelated shareable event
        ms.upsert_card(
            title="Secret Lab",
            body="SECRET_LAB_MUST_NOT_EXPORT",
            kind="project",
            project="secret-lab",
            evidence_ids=[ev_global],
            reindex=True,
        )

        res = export_mobile_snapshot(store_md, out_md)
        assert res["ok"] is True
        mv2_raw = (out_md / "memory_v2.json").read_text(encoding="utf-8")
        md_raw = (out_md / "MEMORY.md").read_text(encoding="utf-8")
        assert "public-app" in mv2_raw
        assert "secret-lab" not in mv2_raw
        assert "SECRET_LAB_MUST_NOT_EXPORT" not in mv2_raw
        assert "secret-lab" not in md_raw

        # Fail-closed guard check: if a private-only slug ever slips into _SnapshotGuard, verify() MUST 409
        with store_md._tx(False) as conn:
            curated_fp = mobile_export._curated_table_fingerprints(conn, store_md)
            guard = _SnapshotGuard(
                cited_raw_state={},
                exported_voice_ids=frozenset(),
                curated_fingerprints=curated_fp,
                exported_memory_ids=frozenset(),
                exported_memories_digest="",
                exported_decision_ids=frozenset(),
                exported_commitment_versions={},
                exported_episodes={},
                exported_user_profile_keys=frozenset(),
                exported_profile_project_slugs=frozenset({"secret-lab"}),
                exported_project_slugs_non_withheld=frozenset(),
                watched_file_stats={},
                markdown_memory_active=True,
            )
            with pytest.raises(HubStoreError) as exc_md:
                guard.verify(conn, store_md)
            assert exc_md.value.status == 409

        # Mid-staging downgrade of public-app's only raw event to local_only MUST also 409
        real_render = mobile_export._render_snapshot

        def _downgrade_mid_staging(*args: Any, **kwargs: Any) -> dict[str, Any]:
            rendered = real_render(*args, **kwargs)
            store_md.update_raw_privacy(ev_pub, "local_only")
            return rendered

        monkeypatch.setattr(mobile_export, "_render_snapshot", _downgrade_mid_staging)
        with pytest.raises(HubStoreError) as exc_mid:
            export_mobile_snapshot(store_md, tmp_path / "out_md_mid")
        assert exc_mid.value.status == 409
        monkeypatch.setattr(mobile_export, "_render_snapshot", real_render)
    finally:
        store_md.close()

    # --- Mode 2: SQLite-only mode (md_active=False) ---
    hub_sql = tmp_path / "hub_sql"
    out_sql = tmp_path / "out_sql"
    store_sql = HubStore(hub_sql)
    try:
        assert is_markdown_memory_active(hub_sql) is False
        ev_global_s = _ingest_note(store_sql, "ev-sql-global", "General SQLite note.", project=None)
        ev_pub_s = _ingest_note(
            store_sql, "ev-sql-pub", "Public SQLite project note.", project="public-sql"
        )
        _ingest_note(
            store_sql,
            "ev-sql-priv",
            "Private-only SQLite project event.",
            project="secret-sql",
            privacy_tier="local_only",
        )
        store_sql.upsert_project_profile(
            {
                "project": "public-sql",
                "display_name": "Public SQL",
                "summary": "Public SQLite project summary.",
                "evidence_ids": [ev_pub_s],
                "updated_by": "owner",
            }
        )
        store_sql.upsert_project_profile(
            {
                "project": "secret-sql",
                "display_name": "Secret SQL",
                "summary": "SECRET_SQL_MUST_NOT_EXPORT",
                "evidence_ids": [ev_global_s],
                "updated_by": "owner",
            }
        )

        res_sql = export_mobile_snapshot(store_sql, out_sql)
        assert res_sql["ok"] is True
        mv2_sql = (out_sql / "memory_v2.json").read_text(encoding="utf-8")
        md_sql = (out_sql / "MEMORY.md").read_text(encoding="utf-8")
        assert "public-sql" in mv2_sql
        assert "secret-sql" not in mv2_sql
        assert "SECRET_SQL_MUST_NOT_EXPORT" not in mv2_sql
        assert "secret-sql" not in md_sql

        # Direct guard verification MUST still 409 in SQLite mode if a private-only slug slips through
        with store_sql._tx(False) as conn:
            curated_fp = mobile_export._curated_table_fingerprints(conn, store_sql)
            guard_sql = _SnapshotGuard(
                cited_raw_state={},
                exported_voice_ids=frozenset(),
                curated_fingerprints=curated_fp,
                exported_memory_ids=frozenset(),
                exported_memories_digest="",
                exported_decision_ids=frozenset(),
                exported_commitment_versions={},
                exported_episodes={},
                exported_user_profile_keys=frozenset(),
                exported_profile_project_slugs=frozenset({"secret-sql"}),
                exported_project_slugs_non_withheld=frozenset(),
                watched_file_stats={},
                markdown_memory_active=False,
            )
            with pytest.raises(HubStoreError) as exc_sql:
                guard_sql.verify(conn, store_sql)
            assert exc_sql.value.status == 409
    finally:
        store_sql.close()


def test_sqlite_mode_dynamic_focus_and_profiles_prefilter_withheld_refs_without_409(
    tmp_path: Path,
) -> None:
    """In md_active=False, dynamic_focus and project_profiles must pre-filter withheld_project_refs."""
    hub_dir = tmp_path / "hub_focus"
    out_dir = tmp_path / "out_focus"
    store = HubStore(hub_dir)
    try:
        assert is_markdown_memory_active(hub_dir) is False
        ev_global = _ingest_note(store, "ev-f-global", "Global shareable context.", project=None)
        ev_pub = _ingest_note(store, "ev-f-pub", "Public project work.", project="public-proj")
        ev_rev = _ingest_note(store, "ev-f-rev", "Project with pending review.", project="review-proj")
        _ingest_dialogue_voice(store, "ev-f-dialogue", project="dialogue-proj")

        store.upsert_project_profile(
            {
                "project": "public-proj",
                "display_name": "Public Project",
                "summary": "Visible project summary.",
                "evidence_ids": [ev_pub],
                "updated_by": "owner",
            }
        )
        store.upsert_project_profile(
            {
                "project": "review-proj",
                "display_name": "Review Project",
                "summary": "Needs review profile.",
                "evidence_ids": [ev_rev],
                "updated_by": "autodream",
            }
        )
        store.upsert_project_profile(
            {
                "project": "dialogue-proj",
                "display_name": "Dialogue Project",
                "summary": "DIALOGUE_ONLY_PROFILE_MUST_NOT_409_OR_LEAK",
                "evidence_ids": [ev_global],
                "updated_by": "owner",
            }
        )
        store.upsert_user_profile(
            {
                "profile_key": "self",
                "static_traits": ["Prefers crisp engineering specs"],
                "dynamic_focus": [
                    {"project": "public-proj", "text": "Ship public milestone"},
                    {"project": "review-proj", "text": "WITHHELD_REVIEW_FOCUS"},
                    {"project": "dialogue-proj", "text": "WITHHELD_DIALOGUE_FOCUS"},
                ],
                "evidence_ids": [ev_pub],
                "updated_by": "owner",
            }
        )
        # Mark review-proj needs_review=1 AND inject whitespace-padded focus slug directly in SQLite
        # so store.get_user_profile(agent=True)'s unstripped check misses it while _render_snapshot catches it!
        with store._tx(True) as conn:
            conn.execute("UPDATE project_profiles SET needs_review=1 WHERE project='review-proj'")
            conn.execute(
                "UPDATE user_profiles SET dynamic_focus_json=? WHERE profile_key='self'",
                (
                    json.dumps(
                        [
                            {"project": "public-proj", "text": "Ship public milestone"},
                            {"project": " review-proj ", "text": "WITHHELD_REVIEW_FOCUS"},
                            {"project": " dialogue-proj ", "text": "WITHHELD_DIALOGUE_FOCUS"},
                        ]
                    ),
                ),
            )

        # Confirm both review-proj and dialogue-proj are withheld in SQLite mode even though
        # list_projects(agent=True) includes dialogue-proj and list_project_profiles(agent=True) returns it!
        with store._tx(False) as conn:
            assert withheld_project_refs(
                conn, {"public-proj", "review-proj", "dialogue-proj"}, check_profiles=True
            ) == {"review-proj", "dialogue-proj"}

        res = export_mobile_snapshot(store, out_dir)
        assert res["ok"] is True

        mv2 = json.loads((out_dir / "memory_v2.json").read_text(encoding="utf-8"))
        mv2_dump = json.dumps(mv2, ensure_ascii=False)
        md_dump = (out_dir / "MEMORY.md").read_text(encoding="utf-8")

        # Public project & focus are exported cleanly
        assert "Ship public milestone" in mv2_dump
        assert {p["project"] for p in mv2["active_projects"]} == {"public-proj"}
        # Both withheld projects (needs_review and dialogue-only voice) are cleanly filtered out without 409
        assert "WITHHELD_REVIEW_FOCUS" not in mv2_dump
        assert "WITHHELD_DIALOGUE_FOCUS" not in mv2_dump
        assert "DIALOGUE_ONLY_PROFILE_MUST_NOT_409_OR_LEAK" not in mv2_dump
        assert "review-proj" not in md_dump
        assert "dialogue-proj" not in md_dump
    finally:
        store.close()


def test_markdown_mode_mid_staging_non_profile_project_withholding_still_raises_409(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In md_active=True, initial_withheld_projects must use check_profiles=False so mid-staging withholding still 409s."""
    hub_dir = tmp_path / "hub_md_nonwithheld"
    out_dir = tmp_path / "out_md_nonwithheld"
    store = HubStore(hub_dir)
    try:
        ev_global = _ingest_note(store, "ev-nw-global", "Unassigned shareable note.", project=None)
        ev_proj = _ingest_note(
            store, "ev-nw-proj", "Watched project shareable event.", project="watched-proj"
        )
        # Legacy stale SQLite project_profile with needs_review=1
        store.upsert_project_profile(
            {
                "project": "watched-proj",
                "display_name": "Watched",
                "summary": "Legacy profile",
                "evidence_ids": [ev_proj],
                "updated_by": "autodream",
            }
        )
        with store._tx(True) as conn:
            conn.execute("UPDATE project_profiles SET needs_review=1 WHERE project='watched-proj'")

        # Markdown-First active with a memory card tagged project="watched-proj" citing ev_global
        ms = _init_md_store(hub_dir)
        ms.upsert_card(
            title="Watched Project Fact",
            body="Memory referencing watched-proj.",
            kind="fact",
            project="watched-proj",
            evidence_ids=[ev_global],
            reindex=True,
        )

        # Downgrade ev_proj (the only raw event for watched-proj) mid-staging -> MUST trigger 409!
        real_render = mobile_export._render_snapshot

        def _taint_watched_project(*args: Any, **kwargs: Any) -> dict[str, Any]:
            rendered = real_render(*args, **kwargs)
            guard = rendered["_snapshot_guard"]
            assert "watched-proj" in guard.exported_project_slugs_non_withheld
            store.update_raw_privacy(ev_proj, "local_only")
            return rendered

        monkeypatch.setattr(mobile_export, "_render_snapshot", _taint_watched_project)
        with pytest.raises(HubStoreError) as exc_info:
            export_mobile_snapshot(store, out_dir)
        assert exc_info.value.status == 409
        assert not (out_dir / "snapshot_manifest.json").exists()
    finally:
        store.close()


def test_collectors_mobile_sync_tick_logger_sanitizes_throttles_and_logs_recovery(
    tmp_path: Path,
) -> None:
    """collectors/cli.py mobile sync logger must sanitize metadata, throttle repeats, and log recovery."""
    buf = io.StringIO()
    log_mobile = collectors_cli.make_mobile_sync_tick_logger(
        tmp_path,
        stream=buf,
        summary_every=5,
        diagnostics_cooldown_seconds=600.0,
    )

    # 1. Healthy & disabled ticks produce zero output
    log_mobile(None)
    log_mobile({"ok": True})
    log_mobile({"ok": True, "files_exported": 5})
    assert buf.getvalue() == ""

    # 2. First failure logs immediately with sanitized error + status
    err_409 = {"ok": False, "error": "HubStoreError", "status": 409}
    log_mobile(err_409)
    lines = buf.getvalue().splitlines()
    assert len(lines) == 1
    assert "Mobile sync incomplete" in lines[0]
    assert "error=HubStoreError, status=409" in lines[0]

    # 3. Ticks 2..5 with identical error are throttled (zero extra stderr lines)
    for _ in range(4):
        log_mobile(err_409)
    assert len(buf.getvalue().splitlines()) == 1

    # 4. Tick 6 hits periodic summary (summary_every=5) with consecutive & suppressed counts
    log_mobile(err_409)
    lines = buf.getvalue().splitlines()
    assert len(lines) == 2
    assert "error=HubStoreError, status=409" in lines[1]
    assert "consecutive=6" in lines[1]
    assert "suppressed=4" in lines[1]

    # Verify ai_diagnostics.jsonl recorded a single deduped sanitized incident
    diag_events = read_recent_diagnostics(tmp_path, since_minutes=15, component="collectors")
    mobile_diags = [e for e in diag_events if e.get("ev") == "mobile_sync_error"]
    assert len(mobile_diags) == 1
    assert mobile_diags[0]["error"] == "HubStoreError"
    assert mobile_diags[0]["status"] == 409

    # 5. Identical tick suppressed, then error code change logs immediately with prev_suppressed
    log_mobile(err_409)
    log_mobile(err_409)
    assert len(buf.getvalue().splitlines()) == 2
    log_mobile({"ok": False, "error": "OSError"})
    lines = buf.getvalue().splitlines()
    assert len(lines) == 3
    assert "error=OSError" in lines[2]
    assert "status=" not in lines[2]
    assert "prev_suppressed=2" in lines[2]

    # 6. Untrusted / path / secret error fields are strictly sanitized (never leaked)
    fake_stripe_prefix = "sk_" + "live_"
    log_mobile(
        {
            "ok": False,
            "error": "Permission denied: /Users/alice/private.db",
            "status": f"{fake_stripe_prefix}InjectedLeak999",
        }
    )
    log_mobile({"ok": False, "error": f"{fake_stripe_prefix}TopSecretToken1234567890"})
    log_mobile({"ok": False, "feedback": {"ok": False}})
    log_mobile({"ok": False, "tasks": {"ok": False, "error": "HubStoreError", "status": 503}})
    output_text = buf.getvalue()
    assert "/Users/alice" not in output_text
    assert fake_stripe_prefix not in output_text
    assert "InjectedLeak999" not in output_text
    lines = output_text.splitlines()
    assert "error=unknown" in lines[3]
    assert "error=feedback_failed" in lines[4]
    assert "error=HubStoreError, status=503" in lines[5]

    # 7. Skipped tick during active failure does NOT falsely log recovery
    log_mobile({"ok": True, "skipped": "busy"})
    assert len(buf.getvalue().splitlines()) == 6

    # 8. Real success logs ONE recovery line with failed tick count & last error/status, then resets
    log_mobile({"ok": True, "files_exported": 7})
    lines = buf.getvalue().splitlines()
    assert len(lines) == 7
    assert "Mobile sync recovered after 13 failed tick(s)" in lines[6]
    assert "last_error=HubStoreError, last_status=503" in lines[6]

    # 9. Subsequent healthy ticks remain silent; a fresh failure logs immediately again
    log_mobile({"ok": True})
    assert len(buf.getvalue().splitlines()) == 7
    log_mobile({"ok": False, "error": "HubStoreError", "status": 409})
    lines = buf.getvalue().splitlines()
    assert len(lines) == 8
    assert "error=HubStoreError, status=409" in lines[7]
    assert "consecutive=" not in lines[7]


def test_collectors_watch_wires_sanitized_throttled_mobile_sync_logger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`context-collectors watch` must throttle repeated mobile sync failures and log recovery."""
    hub_dir = tmp_path / "hub_watch"
    HubStore(hub_dir).close()

    monkeypatch.setattr(collectors_cli, "_build_collectors", lambda *a, **kw: [])
    results = iter(
        [
            {"ok": False, "error": "HubStoreError", "status": 409},
            {"ok": False, "error": "HubStoreError", "status": 409},
            {"ok": False, "error": "HubStoreError", "status": 409},
            {"ok": True, "files_exported": 4},
            {"ok": True},
        ]
    )
    monkeypatch.setattr(mobile_sync, "sync_if_enabled", lambda _store: next(results))

    def _fake_watch(_cols, _sink, _cp, *, on_tick, **_kw):
        for _ in range(5):
            on_tick([])

    monkeypatch.setattr(collectors_cli, "watch_collectors", _fake_watch)

    rc = collectors_cli.main(
        ["--data-dir", str(hub_dir), "watch", "--collector", "window", "--max-ticks", "5"]
    )
    assert rc == 0

    err_lines = [ln for ln in capsys.readouterr().err.splitlines() if "Mobile sync" in ln]
    # 3 identical 409 failures collapsed to 1 warning + 1 recovery line (healthy tick 5 silent)
    assert len(err_lines) == 2
    assert "Mobile sync incomplete (error=HubStoreError, status=409)" in err_lines[0]
    assert "Mobile sync recovered after 3 failed tick(s)" in err_lines[1]
    assert "last_error=HubStoreError, last_status=409, suppressed=2" in err_lines[1]
