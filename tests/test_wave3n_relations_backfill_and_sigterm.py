"""Wave 3N-4 regression tests:
1. Voice relation extraction (`recording_group_id`/`session_id`, named speaker, project, strict generic & privacy filtering).
2. Bounded incremental cross-channel relations backfill maintenance ticker (`_RelationsBackfillTicker` + `watch` wiring,
   pause/read-only/SQLite-lock yield, `tool_trace` exclusion, `NOT INDEXED` primary-key plan).
3. Graceful `SIGTERM` (`rc=-15` / `143`) resilience in `PluginManager` (no spurious `-25` health hit on shutdown).
"""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import pytest

from context_collectors import cli as collectors_cli
from context_eval.plugin_manager import PluginManager
from context_hub import mobile_sync
from context_hub.agent_pause import PAUSE_SNAPSHOT_FILENAME
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.relations import backfill_relations_incremental, extract_event_relations
from context_hub.store import HubStore


def _ingest_event(
    store: HubStore,
    event_id: str,
    *,
    source: str,
    kind: str,
    t_start: int,
    actor: str = "self",
    project: str | None = None,
    title: str = "Event",
    text: str = "Sample body text.",
    context: dict[str, Any] | None = None,
    content_extra: dict[str, Any] | None = None,
    tier: str = "shareable",
    curation_tier: str | None = None,
) -> dict[str, Any]:
    content: dict[str, Any] = {"title": title, "text": text}
    if content_extra:
        content.update(content_extra)
    ev = RawEventIn(
        id=event_id,
        source=source,
        kind=kind,
        t_start=t_start,
        t_end=t_start + 5_000,
        actor=actor,
        project=project,
        content=content,
        context=context or {},
        provenance=Provenance(connector=f"test/{source}", source_id=event_id),
        privacy=Privacy(tier=tier),  # type: ignore[arg-type]
    )
    res = store.ingest_event(ev, write_l0=False, sync_md=False)
    if curation_tier is not None:
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET curation_tier=? WHERE id=?", (curation_tier, event_id))
    return res


def _install_sigterm_test_plugin(
    manager: PluginManager,
    source_dir: Path,
    *,
    plugin_id: str,
    source_namespace: str,
    mode_file: Path,
) -> None:
    source_dir.mkdir(parents=True, exist_ok=True)
    script = source_dir / "sync.py"
    script.write_text(
        "import json, os, pathlib, signal, sys, time\n"
        f"mode = pathlib.Path({str(mode_file)!r}).read_text(encoding='utf-8').strip()\n"
        "if mode == 'ok':\n"
        "    print(json.dumps({'status': 'ok', 'created': 1, 'existing': 0}))\n"
        "elif mode == 'sigterm_neg15':\n"
        "    os.kill(os.getpid(), signal.SIGTERM)\n"
        "elif mode == 'sigterm_143':\n"
        "    sys.exit(143)\n"
        "elif mode == 'degraded':\n"
        "    print(json.dumps({'status': 'degraded', 'notes': ['transient_rate_limit']}))\n"
        "elif mode == 'error':\n"
        "    print(json.dumps({'status': 'error', 'error': 'upstream_500'}))\n"
        "    sys.exit(1)\n"
        "elif mode == 'timeout':\n"
        "    time.sleep(5)\n",
        encoding="utf-8",
    )
    (source_dir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "id": plugin_id,
                "name": "GitHub Sync",
                "version": "0.3.1",
                "source_namespace": source_namespace,
                "default_privacy": "shareable",
                "consumption_mode": "hybrid",
                "actions": [
                    {
                        "id": "sync",
                        "label": "Sync",
                        "command": [sys.executable, "{plugin_dir}/sync.py"],
                    },
                    {
                        "id": "diagnose",
                        "label": "Diagnose",
                        "command": [sys.executable, "{plugin_dir}/sync.py"],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    manager.install_from_local_dir(source_dir)
    manager.set_enabled(plugin_id, True)


# ===========================================================================
# 1. Voice Relation Extraction & Privacy Invariants
# ===========================================================================


def test_voice_relations_extract_session_named_speaker_and_project_while_filtering_generics(
    tmp_path: Path,
) -> None:
    with closing(HubStore(tmp_path / "hub_voice_rel")) as hub:
        hub.entity_registry.upsert_person(
            "person:alice-chen",
            display_name="Alice Chen",
            emails=["alice@example.com"],
            confirmed=True,
        )
        t0 = now_ms() - 60_000

        # 1a. Direct extraction with recording_group_id + session_id + named speakers + generic noise + project
        ev_rich = {
            "id": "ev_voice_rich",
            "source": "voice",
            "kind": "transcript_segment",
            "t_start": t0,
            "actor": "unknown",
            "project": "cobalt-engine",
            "content": {
                "title": "Architecture voice sync",
                "text": "Alice Chen and Carol Wu reviewed the rollout.",
                "spans": [
                    {"start": 0.0, "end": 1.5, "speaker": "speaker_0", "text": "Intro"},
                    {"start": 1.5, "end": 3.0, "speaker": "A", "text": "Okay"},
                    {"start": 3.0, "end": 5.0, "speaker": "Carol Wu", "text": "Ship next week"},
                ],
            },
            "context": {
                "recording_group_id": "grp-arch-42",
                "session_id": "sess-raw-42",
                "source_device": "iphone",
                "capture_mode": "always_on",
                "speaker": "Alice Chen",
                "speakers": ["Bob Lin", "speaker_0", "Speaker 2", "unknown", "self", "user", "speaker", "说话人1"],
                "participants": ["speaker_1", "unknown"],
            },
        }
        ent_rows, edge_rows = extract_event_relations(ev_rich, hub.entity_registry)
        entities = {(r[1], r[2], r[3]): json.loads(r[6]) for r in ent_rows}

        assert ("session", "session:voice:grp-arch-42", "recording") in entities
        sess_meta = entities[("session", "session:voice:grp-arch-42", "recording")]
        assert sess_meta["channel"] == "voice"
        assert sess_meta["recording_group_id"] == "grp-arch-42"
        assert sess_meta["session_id"] == "sess-raw-42"
        assert sess_meta["source_device"] == "iphone"

        assert ("project", "project:cobalt-engine", "primary") in entities
        assert ("person", "person:alice-chen", "speaker") in entities
        assert ("person", "person_ref:mention:voice:bob lin", "speaker") in entities
        assert ("person", "person_ref:mention:voice:carol wu", "speaker") in entities

        # Generic placeholders MUST NEVER produce person entities!
        person_keys = {ek for (et, ek, _role) in entities if et == "person"}
        assert person_keys == {
            "person:alice-chen",
            "person_ref:mention:voice:bob lin",
            "person_ref:mention:voice:carol wu",
        }
        # Resolved speaker gets person -> project edge, and voice recording creates zero fake execution edges
        assert any(
            g[1] == "person" and g[3] == "person:alice-chen" and g[4] == "active_in_project"
            and g[6] == "project:cobalt-engine"
            for g in edge_rows
        )
        assert not any(g[1] == "execution" for g in edge_rows)

        # 1b. Bare voice event with ONLY session_id + generic speaker_0/unknown/self -> session entity only, 0 people
        ev_bare = {
            "id": "ev_voice_bare",
            "source": "voice",
            "kind": "transcript_segment",
            "t_start": t0 + 1_000,
            "actor": "self",
            "project": None,
            "content": {
                "title": "Quick voice memo",
                "text": "Remember to check telemetry tomorrow.",
                "spans": [
                    {"start": 0.0, "end": 1.0, "speaker": "speaker_0", "text": "Hi"},
                    {"start": 1.0, "end": 2.0, "speaker": "B", "text": "Hello"},
                ],
            },
            "context": {
                "session_id": "sess-solo-99",
                "speaker": "speaker_0",
                "speakers": ["unknown", "self", "user", "speaker", "SPEAKER_01"],
            },
        }
        bare_ents, bare_edges = extract_event_relations(ev_bare, hub.entity_registry)
        assert [(r[1], r[2], r[3]) for r in bare_ents] == [
            ("session", "session:voice:sess-solo-99", "recording")
        ]
        assert bare_edges == []

        # 1c. End-to-end Hub ingest & query_relations grouping across segments of the same recording_group_id
        for idx in (1, 2):
            _ingest_event(
                hub,
                f"ev_v_seg_{idx}",
                source="voice",
                kind="transcript_segment",
                t_start=t0 + idx * 10_000,
                actor="unknown",
                title=f"Standup segment {idx}",
                text=f"I personally confirmed milestone {idx} with Alice Chen.",
                context={
                    "recording_group_id": "grp-standup-77",
                    "session_id": f"sess-chunk-{idx}",
                    "speaker": "Alice Chen" if idx == 1 else "speaker_0",
                    "speaker_assessment": "personal_note",
                    "assessment_source": "manual",
                },
            )

        q_sess = hub.query_relations(session="session:voice:grp-standup-77", agent=True)
        assert {it["id"] for it in q_sess["timeline"]} == {"ev_v_seg_1", "ev_v_seg_2"}

        q_anc = hub.query_relations(anchor="session:voice:grp-standup-77", agent=True)
        assert {it["id"] for it in q_anc["timeline"]} == {"ev_v_seg_1", "ev_v_seg_2"}

        q_alice = hub.query_relations(person="alice@example.com", agent=True)
        assert {it["id"] for it in q_alice["timeline"]} == {"ev_v_seg_1"}


def test_voice_relations_preserve_privacy_invariants_local_only_deleted_vault_and_ambient(
    tmp_path: Path,
) -> None:
    with closing(HubStore(tmp_path / "hub_voice_priv")) as hub:
        hub.entity_registry.upsert_person(
            "person:alice-chen",
            display_name="Alice Chen",
            emails=["alice@example.com"],
            confirmed=True,
        )
        t0 = now_ms() - 60_000

        # Eligible approved voice event
        _ingest_event(
            hub,
            "ev_v_visible",
            source="voice",
            kind="transcript_segment",
            t_start=t0,
            actor="unknown",
            project="cobalt-engine",
            title="Approved voice clip",
            text="I personally recorded this approved update.",
            context={
                "recording_group_id": "grp-priv-check",
                "speaker": "Alice Chen",
                "speaker_assessment": "personal_note",
                "assessment_source": "manual",
            },
            tier="shareable",
        )
        # Ineligible 1: local_only voice event
        _ingest_event(
            hub,
            "ev_v_local_only",
            source="voice",
            kind="transcript_segment",
            t_start=t0 + 1_000,
            actor="unknown",
            project="cobalt-engine",
            title="Private local_only voice clip",
            text="Private local_only note.",
            context={
                "recording_group_id": "grp-priv-check",
                "speaker": "Alice Chen",
                "speaker_assessment": "personal_note",
                "assessment_source": "manual",
            },
            tier="local_only",
        )
        # Ineligible 2: deleted voice event
        _ingest_event(
            hub,
            "ev_v_deleted",
            source="voice",
            kind="transcript_segment",
            t_start=t0 + 2_000,
            actor="unknown",
            project="cobalt-engine",
            title="Deleted voice clip",
            text="To be deleted.",
            context={
                "recording_group_id": "grp-priv-check",
                "speaker": "Alice Chen",
                "speaker_assessment": "personal_note",
                "assessment_source": "manual",
            },
            tier="shareable",
        )
        hub.delete_raw("ev_v_deleted")
        # Ineligible 3: vault source
        _ingest_event(
            hub,
            "ev_v_vault",
            source="vault.voice",
            kind="transcript_segment",
            t_start=t0 + 3_000,
            actor="unknown",
            project="cobalt-engine",
            title="Vault secret clip",
            text="Secret vault transcript.",
            context={"recording_group_id": "grp-priv-check", "speaker": "Alice Chen"},
            tier="shareable",
        )
        # Ineligible 4: ambient_media voice (`ambient_media=True`, rm_voice_allowed == 0)
        _ingest_event(
            hub,
            "ev_v_ambient",
            source="voice",
            kind="transcript_segment",
            t_start=t0 + 4_000,
            actor="unknown",
            project="cobalt-engine",
            title="Background TV audio",
            text="Welcome back to the podcast episode today.",
            context={
                "recording_group_id": "grp-priv-check",
                "speaker": "Alice Chen",
                "ambient_media": True,
                "speaker_classification": "ambient_media",
            },
            tier="shareable",
        )
        # Ineligible 5: unattributed always-on voice clip (`rm_voice_allowed == 0`)
        _ingest_event(
            hub,
            "ev_v_unattr_always_on",
            source="voice",
            kind="transcript_segment",
            t_start=t0 + 5_000,
            actor="unknown",
            project="cobalt-engine",
            title="Unattributed room audio",
            text="Unreviewed always-on recording clip.",
            context={
                "recording_group_id": "grp-priv-check",
                "speaker": "Alice Chen",
                "capture_mode": "always_on",
                "source_device": "iphone",
            },
            tier="shareable",
        )

        # Confirm both ineligible voice rows genuinely evaluate to rm_voice_allowed == 0
        with hub._tx(False) as conn:
            for vid in ("ev_v_ambient", "ev_v_unattr_always_on"):
                va = conn.execute(
                    "SELECT rm_voice_allowed(event_json, body_text, privacy_tier, body_blob_sha256) "
                    "FROM raw_events WHERE id = ?",
                    (vid,),
                ).fetchone()[0]
                assert int(va) == 0, f"Expected rm_voice_allowed == 0 for {vid}, got {va}"

        # Wipe relation tables & run incremental backfill
        with hub._tx(True) as conn:
            conn.execute("DELETE FROM relation_entities")
            conn.execute("DELETE FROM relation_edges")
            conn.execute("DELETE FROM relation_backfill_state")

        res = backfill_relations_incremental(hub, limit=50, time_budget_s=5.0)
        assert res["ok"] is True
        assert res["completed"] is True

        with hub._tx(False) as conn:
            indexed_ids = {
                str(r[0]) for r in conn.execute("SELECT DISTINCT event_id FROM relation_entities").fetchall()
            }
        assert indexed_ids == {"ev_v_visible"}

        q = hub.query_relations(session="session:voice:grp-priv-check", agent=True)
        assert [it["id"] for it in q["timeline"]] == ["ev_v_visible"]


# ===========================================================================
# 2. Bounded Backfill Maintenance Ticker + Pause / Lock / Watch Wiring
# ===========================================================================


def test_relations_backfill_ticker_drains_across_ticks_until_completed_and_skips_tool_traces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_dir = tmp_path / "hub_ticker"
    with closing(HubStore(hub_dir)) as hub:
        t0 = now_ms() - 300_000

        # Seed stranded historical events across diverse channels
        _ingest_event(
            hub,
            "ev_hist_cal",
            source="calendar.local",
            kind="calendar_event",
            t_start=t0,
            project="cobalt-engine",
            title="Design Review",
            text="Weekly architecture sync.",
            context={"calendar_event_id": "cal-w3n-1", "attendees": ["Alice Chen"]},
        )
        _ingest_event(
            hub,
            "ev_hist_note",
            source="notes.manual",
            kind="note",
            t_start=t0 + 1_000,
            project="cobalt-engine",
            title="Manual architecture note",
            text="Implements COB-801 cleanly.",
            context={"work_item_key": "COB-801"},
        )
        _ingest_event(
            hub,
            "ev_hist_voice",
            source="voice",
            kind="transcript_segment",
            t_start=t0 + 2_000,
            actor="unknown",
            title="Approved voice clip",
            text="I personally reviewed COB-801.",
            context={
                "recording_group_id": "grp-hist-801",
                "speaker": "Alice Chen",
                "speaker_assessment": "personal_note",
                "assessment_source": "manual",
            },
        )
        _ingest_event(
            hub,
            "ev_hist_browser",
            source="browser",
            kind="page_visit",
            t_start=t0 + 3_000,
            project="cobalt-engine",
            title="SQLite Query Planner",
            text="Reading INTEGER PRIMARY KEY scan rules.",
        )
        _ingest_event(
            hub,
            "ev_hist_aichat_prose",
            source="ai_chat",
            kind="chat_turn",
            t_start=t0 + 4_000,
            project="cobalt-engine",
            title="Prose AI turn",
            text="Let us fix the stalled relations backfill.",
            context={"provider": "codex", "session_id": "sess-hist-prose", "role": "assistant"},
        )
        # Mechanical tool_trace rows MUST be skipped (Wave 3H invariant)
        for i in range(3):
            _ingest_event(
                hub,
                f"ev_hist_tool_{i}",
                source="ai_chat",
                kind="chat_turn",
                t_start=t0 + 5_000 + i * 100,
                actor="codex",
                project="cobalt-engine",
                title=f"[codex] [tool_call: shell] step {i}",
                text=f"[tool_call: shell] pytest -q {i}",
                context={"provider": "codex", "session_id": "sess-hist-prose", "role": "tool", "origin": "tool"},
                curation_tier="tool_trace",
            )
        # local_only trap MUST NOT be indexed
        _ingest_event(
            hub,
            "ev_hist_private",
            source="notes.manual",
            kind="note",
            t_start=t0 + 6_000,
            project="cobalt-engine",
            title="Private secret note",
            text="Local only.",
            tier="local_only",
        )

        # Simulate stalled historical backfill state (completed=0, cursor above all stranded rows)
        with hub._tx(True) as conn:
            max_rid = int(conn.execute("SELECT MAX(rowid) FROM raw_events").fetchone()[0])
            conn.execute("DELETE FROM relation_entities")
            conn.execute("DELETE FROM relation_edges")
            conn.execute(
                """INSERT OR REPLACE INTO relation_backfill_state
                   (id, cursor_rowid, high_water_rowid, completed, processed_total, updated_at)
                   VALUES (1, ?, ?, 0, 0, ?)""",
                (max_rid + 1, max_rid, now_ms()),
            )

        # Confirm NOT INDEXED candidate query uses INTEGER PRIMARY KEY with zero TEMP B-TREE sort
        with hub._tx(False) as conn:
            plan_rows = conn.execute(
                """EXPLAIN QUERY PLAN
                   SELECT r.rowid AS _rid, r.id
                   FROM raw_events r NOT INDEXED
                   WHERE r.rowid < ? AND r.deleted = 0
                     AND r.privacy_tier IN ('shareable', 'redacted')
                   ORDER BY r.rowid DESC
                   LIMIT 10""",
                (max_rid + 1,),
            ).fetchall()
            plan_text = " ".join(str(r[3]) for r in plan_rows)
            assert "INTEGER PRIMARY KEY" in plan_text
            assert "TEMP B-TREE" not in plan_text

        # Drive bounded ticker across multiple ticks (limit=2) until completed=1
        call_count = 0
        real_bf = backfill_relations_incremental

        def _counting_bf(store: HubStore, **kw: Any) -> dict[str, Any]:
            nonlocal call_count
            call_count += 1
            return real_bf(store, **kw)

        ticker = collectors_cli._RelationsBackfillTicker(
            hub, limit=2, time_budget_s=2.0, backfill_fn=_counting_bf
        )
        cursors: list[int] = []
        steps: list[dict[str, Any]] = []
        for _ in range(12):
            step = ticker.maybe_step()
            steps.append(step)
            if step.get("cursor_rowid") is not None:
                cursors.append(int(step["cursor_rowid"]))
            if step.get("completed"):
                break

        assert steps[-1]["ok"] is True
        assert steps[-1]["completed"] is True
        assert cursors[-1] == 0
        assert len(cursors) >= 3
        # Cursors must strictly decrease across ticks down to 0
        assert all(b < a for a, b in zip(cursors, cursors[1:], strict=False))
        calls_to_complete = call_count

        # Subsequent ticks MUST hit in-memory cache (0 backfill calls, 0 SQLite queries!)
        noop = ticker.maybe_step()
        assert noop["ok"] is True
        assert noop["skipped"] == "completed"
        assert noop["completed"] is True
        assert call_count == calls_to_complete

        # A brand-new ticker on an already-completed DB reads completed=1 once and skips backfill
        fresh_ticker = collectors_cli._RelationsBackfillTicker(
            hub, limit=400, time_budget_s=0.4, backfill_fn=_counting_bf
        )
        fresh_res = fresh_ticker.maybe_step()
        assert fresh_res["ok"] is True
        assert fresh_res["skipped"] == "completed"
        assert fresh_res["completed"] is True
        assert call_count == calls_to_complete

        # Verify ALL eligible stranded channels were indexed and ZERO tool_trace / local_only rows leaked!
        with hub._tx(False) as conn:
            indexed_ids = {
                str(r[0]) for r in conn.execute("SELECT DISTINCT event_id FROM relation_entities").fetchall()
            }
            st = conn.execute(
                "SELECT cursor_rowid, completed FROM relation_backfill_state WHERE id = 1"
            ).fetchone()
        assert indexed_ids == {
            "ev_hist_cal",
            "ev_hist_note",
            "ev_hist_voice",
            "ev_hist_browser",
            "ev_hist_aichat_prose",
        }
        for forbidden in ("ev_hist_tool_0", "ev_hist_tool_1", "ev_hist_tool_2", "ev_hist_private"):
            assert forbidden not in indexed_ids
        assert int(st["completed"]) == 1
        assert int(st["cursor_rowid"]) == 0

        # Reset to stalled state and prove `collectors_cli.main(["watch", "--max-ticks", "2"])` drives it to completed=1!
        with hub._tx(True) as conn:
            conn.execute("DELETE FROM relation_entities")
            conn.execute("DELETE FROM relation_edges")
            conn.execute("UPDATE relation_backfill_state SET cursor_rowid=?, completed=0 WHERE id=1", (max_rid + 1,))

    monkeypatch.setattr(collectors_cli, "_build_collectors", lambda *a, **kw: [])
    monkeypatch.setattr(mobile_sync, "sync_if_enabled", lambda _store: None)

    def _fake_watch(_cols: Any, _sink: Any, _cp: Any, *, on_tick: Any, **_kw: Any) -> None:
        on_tick([])
        on_tick([])

    monkeypatch.setattr(collectors_cli, "watch_collectors", _fake_watch)
    rc = collectors_cli.main(
        ["--data-dir", str(hub_dir), "watch", "--collector", "window", "--max-ticks", "2"]
    )
    assert rc == 0

    with closing(HubStore(hub_dir)) as verify_hub, verify_hub._tx(False) as conn:
        st_watch = conn.execute("SELECT cursor_rowid, completed FROM relation_backfill_state WHERE id=1").fetchone()
        ent_cnt = int(conn.execute("SELECT COUNT(DISTINCT event_id) FROM relation_entities").fetchone()[0])
    assert int(st_watch["completed"]) == 1
    assert int(st_watch["cursor_rowid"]) == 0
    assert ent_cnt == 5


def test_relations_backfill_ticker_respects_pause_read_only_cursor_zero_and_sqlite_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_dir = tmp_path / "hub_guards"
    with closing(HubStore(hub_dir)) as hub:
        _ingest_event(
            hub,
            "ev_guard_1",
            source="notes.manual",
            kind="note",
            t_start=now_ms() - 10_000,
            project="cobalt-engine",
            title="Guard test note",
            text="Work on COB-802.",
            context={"work_item_key": "COB-802"},
        )
        with hub._tx(True) as conn:
            conn.execute("DELETE FROM relation_entities")
            conn.execute("DELETE FROM relation_edges")
            conn.execute("DELETE FROM relation_backfill_state")

        # 1. agent_pause active -> MUST skip cleanly without indexing or marking completed
        pause_file = hub_dir / PAUSE_SNAPSHOT_FILENAME
        pause_file.write_text(json.dumps({"paused": True}), encoding="utf-8")
        ticker = collectors_cli._RelationsBackfillTicker(hub, limit=400, time_budget_s=0.4)
        res_agent_paused = ticker.maybe_step()
        assert res_agent_paused["ok"] is True
        assert res_agent_paused["skipped"] == "paused"
        assert res_agent_paused["completed"] is False
        with hub._tx(False) as conn:
            assert int(conn.execute("SELECT COUNT(*) FROM relation_entities").fetchone()[0]) == 0
        pause_file.unlink()

        # 2. privacy_pause active -> MUST also skip cleanly
        priv_pause = hub_dir / "privacy_pause.json"
        priv_pause.write_text(json.dumps({"paused_until_ms": now_ms() + 600_000}), encoding="utf-8")
        res_priv_paused = ticker.maybe_step()
        assert res_priv_paused["ok"] is True
        assert res_priv_paused["skipped"] == "paused"
        priv_pause.unlink()

        # 3. Concurrent SQLite lock (`OperationalError`) -> MUST yield cleanly on BOTH backfill & ticker
        @contextmanager
        def _locked_tx(_write: bool = False):
            raise sqlite3.OperationalError("database is locked")
            yield  # pragma: no cover

        with monkeypatch.context() as mp:
            mp.setattr(hub, "_tx", _locked_tx)
            bf_locked = backfill_relations_incremental(hub, limit=100, time_budget_s=0.4)
            assert bf_locked["ok"] is False
            assert bf_locked["skipped"] == "locked"

            tk_locked = ticker.maybe_step()
            assert tk_locked["ok"] is False
            assert tk_locked["skipped"] == "locked"

        # 4. Once unpaused and unlocked, ticker finishes cleanly
        res_ok = ticker.maybe_step()
        assert res_ok["ok"] is True
        assert res_ok["completed"] is True
        assert res_ok["processed"] == 1

        # 5. Edge case: cursor_rowid == 0 with completed == 0 immediately flips to completed == 1
        with hub._tx(True) as conn:
            conn.execute("UPDATE relation_backfill_state SET cursor_rowid=0, completed=0 WHERE id=1")
        res_c0 = backfill_relations_incremental(hub, limit=100, time_budget_s=1.0)
        assert res_c0["ok"] is True
        assert res_c0["completed"] is True
        assert res_c0["cursor_rowid"] == 0
        with hub._tx(False) as conn:
            assert int(conn.execute("SELECT completed FROM relation_backfill_state WHERE id=1").fetchone()[0]) == 1

    # 6. read_only store guard
    before_bytes = (hub_dir / "hub.sqlite3").read_bytes()
    with closing(HubStore(hub_dir, read_only=True)) as ro_hub:
        ro_ticker = collectors_cli._RelationsBackfillTicker(ro_hub, limit=100, time_budget_s=0.4)
        ro_res = ro_ticker.maybe_step()
        assert ro_res["ok"] is False
        assert ro_res["skipped"] == "read_only"
    assert (hub_dir / "hub.sqlite3").read_bytes() == before_bytes


# ===========================================================================
# 3. Graceful SIGTERM (`rc=-15` / `143`) Resilience in PluginManager
# ===========================================================================


def test_plugin_manager_graceful_sigterm_preserves_health_while_real_errors_and_timeouts_penalize(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub_sigterm"
    mode_file = tmp_path / "gh_mode.txt"
    mode_file.write_text("ok", encoding="utf-8")
    pid = "rawmemory-connector-github"
    src_ns = "dev.github"

    with closing(HubStore(hub_dir)) as store:
        pm = PluginManager(hub_dir)
        _ingest_event(
            store,
            "ev_gh_pr_1",
            source=src_ns,
            kind="pull_request",
            t_start=now_ms() - 60_000,
            title="PR #125",
            text="Open pull request.",
        )
        _install_sigterm_test_plugin(
            pm,
            tmp_path / "gh_plugin",
            plugin_id=pid,
            source_namespace=src_ns,
            mode_file=mode_file,
        )

        # 1. Baseline healthy sync
        r_ok = pm.run_action(pid, "sync")
        assert r_ok["ok"] is True
        assert r_ok["status"] == "ok"
        assert r_ok["interrupted"] is False
        baseline_at_ms = r_ok["last_run"]["at_ms"]
        assert r_ok["last_run"]["consecutive_failures"] == 0

        # 2. Real OS SIGTERM (`rc == -15`) mid-sync -> preserves prior `status="ok"` & ZERO `-25` health hit!
        mode_file.write_text("sigterm_neg15", encoding="utf-8")
        r_term15 = pm.run_action(pid, "sync")
        assert r_term15["ok"] is False
        assert r_term15["status"] == "interrupted"
        assert r_term15["interrupted"] is True
        assert r_term15["returncode"] == -15
        assert r_term15["last_run"]["ok"] is True
        assert r_term15["last_run"]["status"] == "ok"
        assert r_term15["last_run"]["at_ms"] == baseline_at_ms
        assert r_term15["last_run"]["last_success_at_ms"] == baseline_at_ms
        assert r_term15["last_run"]["consecutive_failures"] == 0
        assert r_term15["last_run"]["consecutive_degraded"] == 0
        assert isinstance(r_term15["last_run"]["last_interrupted_at_ms"], int)
        assert r_term15["last_run"]["last_interrupted_returncode"] == -15

        health_15 = store.get_context_health(plugins=pm.list_plugins_health_summary())
        assert health_15["dimensions"]["ingestion"]["score"] == 100
        assert health_15["dimensions"]["ingestion"]["metrics"]["failing_plugins"] == 0
        assert health_15["by_source"][src_ns]["last_sync_ok"] is True
        assert health_15["by_source"][src_ns]["consecutive_failures"] == 0
        # Auto-discovery path (`plugins=None`) also stays 100% healthy
        assert store.get_context_health()["dimensions"]["ingestion"]["score"] == 100

        # 3. Shell-convention SIGTERM (`rc == 143`) -> also preserves prior healthy state!
        mode_file.write_text("sigterm_143", encoding="utf-8")
        r_term143 = pm.run_action(pid, "sync")
        assert r_term143["ok"] is False
        assert r_term143["status"] == "interrupted"
        assert r_term143["interrupted"] is True
        assert r_term143["returncode"] == 143
        assert r_term143["last_run"]["ok"] is True
        assert r_term143["last_run"]["status"] == "ok"
        assert r_term143["last_run"]["consecutive_failures"] == 0
        assert r_term143["last_run"]["last_interrupted_returncode"] == 143
        assert store.get_context_health(plugins=pm.list_plugins_health_summary())["dimensions"]["ingestion"]["score"] == 100

        # Reloaded manager sees preserved healthy state on disk
        pm_reloaded = PluginManager(hub_dir)
        reloaded_lr = pm_reloaded.list_plugins_health_summary()[0]["last_run"]
        assert reloaded_lr["ok"] is True
        assert reloaded_lr["status"] == "ok"
        assert reloaded_lr["consecutive_failures"] == 0
        assert reloaded_lr["last_interrupted_returncode"] == 143

        # Cooldown is NOT artificially pushed forward by SIGTERM: overdue sync retries immediately on next cycle
        mode_file.write_text("ok", encoding="utf-8")
        cycle = pm_reloaded.run_scheduled_sync_cycle(
            default_cooldown_s=60.0,
            now_ts_ms=baseline_at_ms + 120_000,
        )
        assert len(cycle["ran"]) == 1 and cycle["ran"][0]["ok"] is True

        # 4. Prior single transient degraded (`consecutive_degraded=1`) + SIGTERM does NOT escalate to failing (`2`)!
        mode_file.write_text("degraded", encoding="utf-8")
        r_deg = pm.run_action(pid, "sync")
        assert r_deg["last_run"]["consecutive_degraded"] == 1
        assert r_deg["last_run"]["consecutive_failures"] == 1

        mode_file.write_text("sigterm_neg15", encoding="utf-8")
        r_deg_term = pm.run_action(pid, "sync")
        assert r_deg_term["status"] == "interrupted"
        assert r_deg_term["last_run"]["status"] == "degraded"
        assert r_deg_term["last_run"]["ok"] is False
        assert r_deg_term["last_run"]["consecutive_degraded"] == 1
        assert r_deg_term["last_run"]["consecutive_failures"] == 1
        h_deg_term = store.get_context_health(plugins=pm.list_plugins_health_summary())
        assert h_deg_term["dimensions"]["ingestion"]["score"] == 100
        assert h_deg_term["transient_degraded_plugins"] == [src_ns]

        # 5. Real non-zero error (`rc == 1`) STILL immediately records `status="error"` & `-25` penalty!
        mode_file.write_text("ok", encoding="utf-8")
        assert pm.run_action(pid, "sync")["ok"] is True

        mode_file.write_text("error", encoding="utf-8")
        r_err = pm.run_action(pid, "sync")
        assert r_err["ok"] is False
        assert r_err["status"] == "error"
        assert r_err["interrupted"] is False
        assert r_err["returncode"] == 1
        assert r_err["last_run"]["status"] == "error"
        assert r_err["last_run"]["consecutive_failures"] == 1
        h_err = store.get_context_health(plugins=pm.list_plugins_health_summary())
        assert h_err["dimensions"]["ingestion"]["score"] == 75
        assert h_err["dimensions"]["ingestion"]["metrics"]["failing_plugins"] == 1

        # 6. Real timeout STILL immediately records `status="timeout"` & `-25` penalty!
        mode_file.write_text("ok", encoding="utf-8")
        assert pm.run_action(pid, "sync")["ok"] is True

        mode_file.write_text("timeout", encoding="utf-8")
        r_to = pm.run_action(pid, "sync", timeout_s=0.2)
        assert r_to["ok"] is False
        assert r_to["status"] == "timeout"
        assert r_to["returncode"] == 124
        assert r_to["last_run"]["status"] == "timeout"
        assert r_to["last_run"]["consecutive_failures"] == 1
        h_to = store.get_context_health(plugins=pm.list_plugins_health_summary())
        assert h_to["dimensions"]["ingestion"]["score"] == 75
        assert h_to["dimensions"]["ingestion"]["metrics"]["failing_plugins"] == 1

        # 7. Explicit `timed_out=True` record with `returncode=-15` MUST NEVER be masked as graceful SIGTERM!
        mode_file.write_text("ok", encoding="utf-8")
        assert pm.run_action(pid, "sync")["ok"] is True
        rec_to_flag = pm._record_last_run(
            pid,
            {
                "action": "sync",
                "at_ms": now_ms(),
                "ok": False,
                "status": "error",
                "returncode": -15,
                "timed_out": True,
            },
        )
        assert rec_to_flag["ok"] is False
        assert rec_to_flag["consecutive_failures"] == 1

        # 8. First-ever sync interrupted by SIGTERM (no prior `last_syncs` entry) does NOT poison health!
        pid_new = "rawmemory-connector-fresh"
        mode_new = tmp_path / "fresh_mode.txt"
        mode_new.write_text("sigterm_neg15", encoding="utf-8")
        _install_sigterm_test_plugin(
            pm,
            tmp_path / "fresh_plugin",
            plugin_id=pid_new,
            source_namespace="notes.fresh",
            mode_file=mode_new,
        )
        r_first = pm.run_action(pid_new, "sync")
        assert r_first["ok"] is False
        assert r_first["status"] == "interrupted"
        assert r_first["interrupted"] is True
        assert pm.get_plugin(pid_new)["last_run"] is None
        fresh_summary = next(p for p in pm.list_plugins_health_summary() if p["id"] == pid_new)
        assert fresh_summary["last_run"] is None
        h_fresh = store.get_context_health(plugins=[fresh_summary])
        assert h_fresh["dimensions"]["ingestion"]["score"] == 100
        assert h_fresh["dimensions"]["ingestion"]["metrics"]["failing_plugins"] == 0
