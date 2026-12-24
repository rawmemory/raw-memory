"""Regression tests for SQLite lock-retry resilience, session index query path, and mobile_sync lock retries."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from context_hub import mobile_sync
from context_hub.models import RawEventIn, now_ms
from context_hub.store import HubStore


def test_begin_with_retry_recovers_from_transient_sqlite_lock() -> None:
    attempts = 0

    class _FlakyConn:
        def execute(self, sql: str) -> None:
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise sqlite3.OperationalError("database is locked")

    with patch("context_hub.store.time.sleep") as mock_sleep:
        HubStore._begin_with_retry(_FlakyConn(), budget_s=10.0, max_attempts=5)  # type: ignore[arg-type]

    assert attempts == 3
    assert mock_sleep.call_count == 2


def test_begin_with_retry_enforces_wall_clock_budget() -> None:
    attempts = 0
    clock = [100.0]

    class _AlwaysLockedConn:
        def execute(self, sql: str) -> None:
            nonlocal attempts
            attempts += 1
            clock[0] += 5.0  # Simulate 5s busy_timeout per failed attempt
            raise sqlite3.OperationalError("database is locked")

    with (
        patch("context_hub.store.time.monotonic", side_effect=lambda: clock[0]),
        patch("context_hub.store.time.sleep"),
        pytest.raises(sqlite3.OperationalError),
    ):
        HubStore._begin_with_retry(_AlwaysLockedConn(), budget_s=12.0, max_attempts=12)  # type: ignore[arg-type]

    # Stops once elapsed >= 12.0s (3 attempts × 5s = 15s) instead of running all 12 attempts
    assert attempts == 3


def test_begin_with_retry_fails_fast_on_non_lock_operational_error() -> None:
    attempts = 0

    class _BrokenConn:
        def execute(self, sql: str) -> None:
            nonlocal attempts
            attempts += 1
            raise sqlite3.OperationalError("no such table: raw_events")

    with patch("context_hub.store.time.sleep") as mock_sleep, pytest.raises(sqlite3.OperationalError):
        HubStore._begin_with_retry(_BrokenConn(), budget_s=10.0, max_attempts=5)  # type: ignore[arg-type]

    assert attempts == 1
    assert mock_sleep.call_count == 0


def test_session_candidate_uses_indexed_context_session_id_and_preserves_legacy_fallback(
    tmp_path: Path,
) -> None:
    store = HubStore(tmp_path / "hub")
    try:
        t0 = now_ms() - 60_000
        # 1. Context session_id match across None -> concrete project transition
        e1 = store.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="chat_turn",
                t_start=t0,
                t_end=t0 + 2_000,
                actor="self",
                project=None,
                privacy={"tier": "shareable"},
                provenance={"connector": "test/ai_chat", "source_id": "s1"},
                context={"session_id": "sess-fast-idx-1"},
                content={"title": "first turn", "text": "first turn"},
            )
        )
        e2 = store.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="chat_turn",
                t_start=t0 + 10_000,
                t_end=t0 + 12_000,
                actor="self",
                project="proj-a",
                privacy={"tier": "shareable"},
                provenance={"connector": "test/ai_chat", "source_id": "s2"},
                context={"session_id": "sess-fast-idx-1"},
                content={"title": "second turn", "text": "second turn"},
            )
        )
        assert e2["episode_id"] == e1["episode_id"]

        # Inspect the real lookup, including the voice isolation predicate.
        with store._tx(False) as conn:
            traced: list[str] = []
            conn.set_trace_callback(traced.append)
            try:
                matched = store._assign_episode(
                    conn,
                    event={
                        "source": "ai_chat",
                        "context": {"session_id": "sess-fast-idx-1"},
                        "t_start": t0 + 12_000,
                        "t_end": t0 + 13_000,
                    },
                    title="next",
                    project="proj-a",
                    tier="shareable",
                    now=t0 + 13_000,
                )
            finally:
                conn.set_trace_callback(None)
            assert matched == e1["episode_id"]
            # Check the production query so changes in filtering and index
            # choice cannot leave this test exercising an obsolete SQL copy.
            [sql] = [s for s in traced if "$.context.session_id" in s]
            assert "SELECT DISTINCT r.episode_id" in sql
            plan_rows = conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall()
            plan_text = " ".join(str(r[3]) for r in plan_rows)
            assert "idx_raw_source_session" in plan_text
            assert any("idx_raw_source_session" in row[3] and "t_end>?" in row[3] for row in plan_rows)

        # 3. Verify legacy `meta.session_id` fallback still groups matching episodes
        leg_ep = e1["episode_id"]
        with store._tx(True) as conn:
            # Rewrite stored event_json on s1 to simulate legacy meta.session_id layout
            row = conn.execute(
                "SELECT event_json FROM raw_events WHERE id=?", (e1["event"]["id"],)
            ).fetchone()
            ev_obj = json.loads(row[0])
            ev_obj.setdefault("context", {}).pop("session_id", None)
            ev_obj["meta"] = {"session_id": "legacy-meta-sess-42"}
            conn.execute(
                "UPDATE raw_events SET event_json=? WHERE id=?",
                (json.dumps(ev_obj, ensure_ascii=False), e1["event"]["id"]),
            )
        # Call _assign_episode directly with legacy meta.session_id event
        with store._tx(True) as conn:
            matched_ep = store._assign_episode(
                conn,
                event={
                    "source": "ai_chat",
                    "t_start": t0 + 15_000,
                    "t_end": t0 + 16_000,
                    "meta": {"session_id": "legacy-meta-sess-42"},
                    "context": {},
                },
                project="proj-a",
                tier="shareable",
                title="legacy follow-up",
                now=now_ms(),
            )
        assert matched_ep == leg_ep
    finally:
        store.close()


@pytest.mark.parametrize("legacy", [False, True])
def test_session_checks_voice_isolation_once_per_episode(tmp_path: Path, legacy: bool) -> None:
    """A long-running session must not repeat the same privacy scan for every turn."""
    store = HubStore(tmp_path / "hub")
    try:
        t0 = now_ms() - 60_000
        ep_id = "ep_shared"
        for i in range(9):
            voice = i == 0
            store.ingest_event(
                RawEventIn(
                    source="voice" if voice else "ai_chat",
                    kind="transcript_segment" if voice else "chat_turn",
                    t_start=t0 + i, t_end=t0 + i + 1, actor="self",
                    project="demo", episode_id=ep_id,
                    privacy={"tier": "shareable"},
                    provenance={"connector": "test/session", "source_id": f"entry-{i}"},
                    context={"capture_mode": "manual"} if voice else {"session_id": "long"},
                    content={"title": "example", "text": "synthetic example"},
                )
            )
        with store._tx(True) as conn:
            if legacy:
                conn.execute(
                    """UPDATE raw_events SET event_json=json_set(
                        json_remove(event_json,'$.context.session_id'),'$.meta.session_id','long')
                        WHERE source='ai_chat'"""
                )
            modes: list[str] = []

            def count_mode(value: str) -> str:
                modes.append(value)
                return value.lower()

            conn.create_function("lower", 1, count_mode, deterministic=True)
            event = {
                "source": "ai_chat", "t_start": t0 + 500, "t_end": t0 + 600,
                "meta" if legacy else "context": {"session_id": "long"},
            }
            assert store._assign_episode(
                conn, event=event, project="demo", tier="shareable", title="next", now=now_ms(),
            ) == ep_id
            assert modes.count("manual") == 1

            # An episode with automatic audio is still ineligible even for a session match.
            conn.execute(
                """UPDATE raw_events SET event_json=json_set(
                    event_json,'$.context.capture_mode','always_on') WHERE source='voice'"""
            )
            assert store._assign_episode(
                conn, event=event, project="demo", tier="shareable", title="next", now=now_ms(),
            ) != ep_id
    finally:
        store.close()


def test_v2_ingest_batch_prevalidates_and_invalidates_caches_across_chunks(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from context_eval.workbench import create_workbench_app

    hub_dir = tmp_path / "hub"
    store = HubStore(hub_dir)
    try:
        app = create_workbench_app(hub_dir)
        client = TestClient(app)
        t0 = now_ms() - 120_000

        # 1. Invalid event in chunk 2 (index 26) MUST fail BEFORE chunk 1 (0..24) commits!
        bad_events = [
            {
                "source": "browser",
                "kind": "page_visit",
                "t_start": t0 + i * 1_000,
                "t_end": (t0 + i * 1_000 - 500) if i == 26 else (t0 + i * 1_000 + 500),
                "actor": "self",
                "privacy": {"tier": "shareable"},
                "provenance": {"connector": "test/chunk", "source_id": f"bad-{i}"},
                "content": {"title": f"p{i}", "text": f"body {i}"},
            }
            for i in range(28)
        ]
        resp_bad = client.post("/api/v2/events/batch", json={"events": bad_events})
        assert resp_bad.status_code == 400
        with store._tx(False) as conn:
            assert conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0] == 0

        # 2. Valid 30-event batch spans 2 chunks (>25) and commits all 30 events cleanly
        good_events = [
            {
                "source": "browser",
                "kind": "page_visit",
                "t_start": t0 + i * 1_000,
                "t_end": t0 + i * 1_000 + 500,
                "actor": "self",
                "privacy": {"tier": "shareable"},
                "provenance": {"connector": "test/chunk", "source_id": f"ok-{i}"},
                "content": {"title": f"ok {i}", "text": f"body ok {i}"},
            }
            for i in range(30)
        ]
        resp_ok = client.post("/api/v2/events/batch", json={"events": good_events})
        assert resp_ok.status_code == 201
        assert resp_ok.json()["created"] == 30
    finally:
        store.close()


def test_export_mobile_snapshot_with_retry_handles_transient_sqlite_lock(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    out_dir = tmp_path / "mobile_out"
    calls = 0

    def _fake_export(_store: HubStore, _out: Path, *, max_days: int = 30) -> dict[str, object]:
        nonlocal calls
        calls += 1
        if calls < 2:
            raise sqlite3.OperationalError("database is locked")
        return {"ok": True, "files_exported": 1}

    try:
        with (
            patch.object(mobile_sync, "export_mobile_snapshot", side_effect=_fake_export),
            patch("context_hub.mobile_sync.time.sleep"),
        ):
            res = mobile_sync.export_mobile_snapshot_with_retry(
                store, out_dir, max_attempts=3, retry_delay_s=0.01
            )
        assert res == {"ok": True, "files_exported": 1}
        assert calls == 2
    finally:
        store.close()
