"""Wave 3H-2 regression tests: SQLite 503 handlers, AutoDream 1-retry resilience, and mobile_sync status preservation."""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub import dream_runner, mobile_sync
from context_hub.api import create_app
from context_hub.cli import main as hub_cli_main
from context_hub.curation_safety import StaleCurationError
from context_hub.models import now_ms
from context_hub.store import HubStore, HubStoreError


def _sample_batch_payload() -> dict[str, Any]:
    ts = now_ms() - 5_000
    return {
        "events": [
            {
                "source": "browser",
                "kind": "page_visit",
                "t_start": ts,
                "t_end": ts + 500,
                "actor": "self",
                "privacy": {"tier": "shareable"},
                "provenance": {"connector": "test/w3h", "source_id": "w3h-ev-1"},
                "content": {"title": "Test Page", "text": "Testing SQLite lock 503 handling"},
            }
        ]
    }


def _seed_episode_event(
    store: HubStore,
    *,
    ep_id: str,
    src_id: str,
    text: str,
    tier: str = "shareable",
    project: str = "wave3h-proj",
    t_offset_ms: int = 0,
) -> dict[str, Any]:
    ts = now_ms() - 1_800_000 + t_offset_ms
    return store.ingest_event(
        {
            "source": "ai_chat",
            "kind": "chat_turn",
            "t_start": ts,
            "t_end": ts + 1_000,
            "actor": "self",
            "device_id": "test-mac",
            "project": project,
            "episode_id": ep_id,
            "context": {"session_id": ep_id},
            "content": {"title": f"Turn {src_id}", "text": text},
            "provenance": {"connector": "fixture/w3h", "source_id": src_id},
            "privacy": {"tier": tier},
        }
    )


# ---------------------------------------------------------------------------
# 1. HTTP 503 / 500 SQLite OperationalError Handlers (workbench.py + api.py)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "err_msg",
    [
        "database is locked",
        "database table is locked",
        "SQLITE_BUSY: database is busy",
    ],
)
def test_workbench_sqlite_lock_returns_clean_503_with_retry_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, err_msg: str
) -> None:
    hub_dir = tmp_path / "wb_lock"
    app = create_workbench_app(hub_dir)

    def _raise_lock(*_args: Any, **_kwargs: Any) -> Any:
        raise sqlite3.OperationalError(err_msg)

    monkeypatch.setattr(HubStore, "ingest_event", _raise_lock)
    client = TestClient(app)
    resp = client.post("/api/v2/events/batch", json=_sample_batch_payload())
    assert resp.status_code == 503
    assert resp.headers.get("retry-after") == "2"
    assert resp.json() == {"detail": "database_busy", "retryable": True}
    assert "sqlite" not in resp.text.lower()
    assert "locked" not in resp.text.lower()


def test_workbench_sqlite_non_lock_returns_sanitized_500_without_leaking_sql_or_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    hub_dir = tmp_path / "wb_err"
    app = create_workbench_app(hub_dir)

    def _raise_schema(*_args: Any, **_kwargs: Any) -> Any:
        raise sqlite3.OperationalError(
            "no such table: secret_internal_table at /Users/alice/private/hub.sqlite3"
        )

    monkeypatch.setattr(HubStore, "ingest_event", _raise_schema)
    client = TestClient(app)
    with caplog.at_level(logging.ERROR, logger="context_eval.workbench"):
        resp = client.post("/api/v2/events/batch", json=_sample_batch_payload())
    assert resp.status_code == 500
    assert resp.json() == {"detail": "database_error"}
    assert "secret_internal_table" not in resp.text
    assert "/Users/alice" not in resp.text
    assert any("Unhandled sqlite3.OperationalError" in rec.getMessage() for rec in caplog.records)
    assert all("/Users/alice" not in rec.getMessage() for rec in caplog.records)


@pytest.mark.parametrize(
    "err_msg",
    [
        "database is locked",
        "database table is locked",
        "database is busy",
    ],
)
def test_hub_api_sqlite_lock_returns_clean_503_with_retry_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, err_msg: str
) -> None:
    hub_dir = tmp_path / "api_lock"
    app = create_app(hub_dir)

    def _raise_lock(*_args: Any, **_kwargs: Any) -> Any:
        raise sqlite3.OperationalError(err_msg)

    monkeypatch.setattr(HubStore, "ingest_batch", _raise_lock)
    client = TestClient(app)
    resp = client.post("/api/v2/events/batch", json=_sample_batch_payload())
    assert resp.status_code == 503
    assert resp.headers.get("retry-after") == "2"
    assert resp.json() == {"detail": "database_busy", "retryable": True}
    assert "sqlite" not in resp.text.lower()
    assert "locked" not in resp.text.lower()


def test_hub_api_sqlite_non_lock_returns_sanitized_500_without_leaking_sql_or_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    hub_dir = tmp_path / "api_err"
    app = create_app(hub_dir)

    def _raise_corrupt(*_args: Any, **_kwargs: Any) -> Any:
        raise sqlite3.OperationalError(
            "malformed database schema SELECT secret FROM /Users/bob/hub.sqlite3"
        )

    monkeypatch.setattr(HubStore, "stats", _raise_corrupt)
    client = TestClient(app)
    with caplog.at_level(logging.ERROR, logger="context_hub.api"):
        resp = client.get("/api/v2/stats")
    assert resp.status_code == 500
    assert resp.json() == {"detail": "database_error"}
    assert "SELECT secret" not in resp.text
    assert "/Users/bob" not in resp.text
    assert any("Unhandled sqlite3.OperationalError" in rec.getMessage() for rec in caplog.records)
    assert all("/Users/bob" not in rec.getMessage() for rec in caplog.records)


# ---------------------------------------------------------------------------
# 2. AutoDream StaleCurationError 1-Retry Resilience (dream_runner / cli / api)
# ---------------------------------------------------------------------------


def test_autodream_retries_once_with_fresh_brief_on_live_append_race_and_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, connect_test_agents
) -> None:
    store = HubStore(tmp_path / "hub_retry_ok")
    connect_test_agents(store.data_dir, "antigravity")
    try:
        ev1 = _seed_episode_event(
            store,
            ep_id="ep_live_1",
            src_id="turn_1",
            text="We decided to keep all local HTTP handlers returning structured 503 responses on lock.",
        )

        prepare_calls: list[list[str]] = []
        real_prepare = dream_runner.prepare_daily_dream_brief

        def _spy_prepare(*args: Any, **kwargs: Any) -> dict[str, Any]:
            brief = real_prepare(*args, **kwargs)
            prepare_calls.append(sorted(brief["valid_evidence_ids"]))
            return brief

        monkeypatch.setattr(dream_runner, "prepare_daily_dream_brief", _spy_prepare)
        monkeypatch.setattr(
            dream_runner, "_which_cli", lambda name: "/fake/agy" if name == "agy" else None
        )
        monkeypatch.setattr(
            dream_runner, "resolve_cli_model_for_stage", lambda *a, **kw: ("fixture", None)
        )

        cli_calls = 0
        appended_ev_id: list[str] = []

        def _fake_cli(*_args: Any, **_kwargs: Any) -> tuple[int, str, str, bool, str, dict[str, int]]:
            nonlocal cli_calls
            cli_calls += 1
            if cli_calls == 1:
                # Collector appends a new shareable event to the ONLY episode mid-inference!
                ev2 = _seed_episode_event(
                    store,
                    ep_id="ep_live_1",
                    src_id="turn_2_live",
                    text="Confirmed follow-up: also include Retry-After header.",
                    t_offset_ms=5_000,
                )
                appended_ev_id.append(ev2["event"]["id"])
            ev_ids = [ev1["event"]["id"], *appended_ev_id] if cli_calls > 1 else [ev1["event"]["id"]]
            payload = {
                "summary": "Daily synthesis complete",
                "episodes": [
                    {
                        "episode_id": "ep_live_1",
                        "title": "SQLite 503 design",
                        "summary": "Return 503 with Retry-After on SQLite locks.",
                        "evidence_ids": ev_ids,
                    }
                ],
                "memories": [
                    {
                        "kind": "workflow",
                        "confidence": "confirmed",
                        "title": "SQLite 503 lock handling",
                        "body": "Return HTTP 503 with Retry-After: 2 on transient SQLite locks.",
                        "project": "wave3h-proj",
                        "scope": "project",
                        "evidence_ids": ev_ids,
                    }
                ],
                "decisions": [],
            }
            return 0, json.dumps(payload), "", False, "fixture", {}

        monkeypatch.setattr(dream_runner, "_run_cli_with_model_fallback", _fake_cli)
        res = dream_runner.run_daily_dream(
            store,
            trigger="manual",
            force=True,
            config_override={"runner_mode": "agy", "model_tier": "standard"},
            max_stale_retries=1,
        )

        assert res["ok"] is True
        assert res["status"] == "succeeded"
        assert res["stale_retries"] == 1
        assert cli_calls == 2
        assert len(prepare_calls) == 2
        assert len(prepare_calls[0]) == 1
        assert len(prepare_calls[1]) == 2
        assert appended_ev_id[0] in prepare_calls[1]
        assert store.get_episode("ep_live_1")["status"] == "curated"
        runs = store.list_dream_runs(limit=10)
        assert len(runs) == 1
        assert runs[0]["status"] == "succeeded"
        assert not (store.data_dir / "dream.lock").exists()
    finally:
        store.close()


def test_autodream_two_consecutive_stale_errors_fail_closed_without_infinite_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, connect_test_agents
) -> None:
    store = HubStore(tmp_path / "hub_retry_fail")
    connect_test_agents(store.data_dir, "antigravity")
    try:
        ev1 = _seed_episode_event(
            store,
            ep_id="ep_racy",
            src_id="turn_0",
            text="Continuous live activity session under test.",
        )
        monkeypatch.setattr(
            dream_runner, "_which_cli", lambda name: "/fake/agy" if name == "agy" else None
        )
        monkeypatch.setattr(
            dream_runner, "resolve_cli_model_for_stage", lambda *a, **kw: ("fixture", None)
        )

        cli_calls = 0

        def _always_race(*_args: Any, **_kwargs: Any) -> tuple[int, str, str, bool, str, dict[str, int]]:
            nonlocal cli_calls
            cli_calls += 1
            _seed_episode_event(
                store,
                ep_id="ep_racy",
                src_id=f"turn_live_{cli_calls}",
                text=f"Live collector append #{cli_calls} mid-inference.",
                t_offset_ms=cli_calls * 5_000,
            )
            payload = {
                "summary": "Attempt summary",
                "episodes": [
                    {
                        "episode_id": "ep_racy",
                        "title": "Racy episode",
                        "summary": "Summary",
                        "evidence_ids": [ev1["event"]["id"]],
                    }
                ],
                "memories": [
                    {
                        "kind": "fact",
                        "confidence": "confirmed",
                        "title": "Must not commit stale",
                        "body": "Must never be written on consecutive stale races.",
                        "project": "wave3h-proj",
                        "evidence_ids": [ev1["event"]["id"]],
                    }
                ],
                "decisions": [],
            }
            return 0, json.dumps(payload), "", False, "fixture", {}

        monkeypatch.setattr(dream_runner, "_run_cli_with_model_fallback", _always_race)
        # Even if caller passes max_stale_retries=5, retry budget MUST stay clamped to 1 (2 attempts total).
        res = dream_runner.run_daily_dream(
            store,
            trigger="manual",
            force=True,
            config_override={"runner_mode": "agy", "model_tier": "standard"},
            max_stale_retries=5,
        )

        assert res["ok"] is False
        assert res["status"] == "failed"
        assert res["run"]["error_code"] == "stale_inventory"
        assert res["run"]["finished_at"]
        assert cli_calls == 2
        assert store.get_episode("ep_racy")["status"] == "pending_curation"
        assert store.list_memories(limit=10, agent=False) == []
        runs = store.list_dream_runs(limit=10)
        assert len(runs) == 1
        assert runs[0]["status"] == "failed"
        assert not (store.data_dir / "dream.lock").exists()
    finally:
        store.close()


@pytest.mark.parametrize(
    "cause",
    [
        "privacy_pause",
        "policy_disable",
        "evidence_delete",
        "privacy_downgrade",
        "local_only_append",
        "manual_episode_edit",
    ],
)
def test_autodream_never_retries_on_privacy_pause_policy_change_or_withdrawal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cause: str, connect_test_agents
) -> None:
    store = HubStore(tmp_path / f"hub_no_retry_{cause}")
    connect_test_agents(store.data_dir, "antigravity")
    try:
        ev1 = _seed_episode_event(
            store,
            ep_id="ep_guard",
            src_id="guard_1",
            text="Sensitive boundary session that must strictly fail closed.",
        )
        dream_runner.save_dream_config(
            store.data_dir,
            {"enabled": True, "runner_mode": "agy", "model_tier": "standard"},
        )
        monkeypatch.setattr(
            dream_runner, "_which_cli", lambda name: "/fake/agy" if name == "agy" else None
        )
        monkeypatch.setattr(
            dream_runner, "resolve_cli_model_for_stage", lambda *a, **kw: ("fixture", None)
        )

        cli_calls = 0

        def _trigger_non_retryable(
            *_args: Any, **_kwargs: Any
        ) -> tuple[int, str, str, bool, str, dict[str, int]]:
            nonlocal cli_calls
            cli_calls += 1
            if cause == "privacy_pause":
                (store.data_dir / "privacy_pause.json").write_text('{"paused": true}', encoding="utf-8")
            elif cause == "policy_disable":
                dream_runner.save_dream_config(store.data_dir, {"enabled": False})
            elif cause == "evidence_delete":
                store.delete_raw(ev1["event"]["id"])
            elif cause == "privacy_downgrade":
                store.update_raw_privacy(ev1["event"]["id"], "local_only")
            elif cause == "local_only_append":
                _seed_episode_event(
                    store,
                    ep_id="ep_guard",
                    src_id="guard_priv_append",
                    text="Private turn appended mid-inference.",
                    tier="local_only",
                    t_offset_ms=5_000,
                )
            elif cause == "manual_episode_edit":
                with store._tx(True) as conn:
                    conn.execute(
                        "UPDATE episodes SET title = 'owner edited', revision = revision + 1 WHERE id = 'ep_guard'"
                    )
            payload = {
                "summary": "Should fail closed",
                "episodes": [
                    {
                        "episode_id": "ep_guard",
                        "title": "Guard",
                        "summary": "Guard summary",
                        "evidence_ids": [ev1["event"]["id"]],
                    }
                ],
                "memories": [],
                "decisions": [],
            }
            return 0, json.dumps(payload), "", False, "fixture", {}

        monkeypatch.setattr(dream_runner, "_run_cli_with_model_fallback", _trigger_non_retryable)
        res = dream_runner.run_daily_dream(
            store,
            trigger="scheduled",
            if_due=True,
            force=False,
            max_stale_retries=1,
        )

        assert res["ok"] is False
        assert res["status"] == "failed"
        assert res["run"]["error_code"] == "stale_inventory"
        assert cli_calls == 1, f"Must strictly never retry on {cause}"
        assert store.list_memories(limit=10, agent=False) == []
    finally:
        store.close()


def test_cli_and_hub_api_wire_bounded_stale_retry_for_dream_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], connect_test_agents
) -> None:
    # 1. CLI `raw-memory dream run` retries once on transient StaleCurationError and exits 0
    hub_cli = tmp_path / "hub_cli_retry"
    store = HubStore(hub_cli)
    connect_test_agents(store.data_dir, "antigravity")
    try:
        ev1 = _seed_episode_event(
            store,
            ep_id="ep_cli_1",
            src_id="cli_turn_1",
            text="Nightly scheduled CLI AutoDream retry check.",
        )
        dream_runner.save_dream_config(
            hub_cli,
            {"enabled": True, "runner_mode": "agy", "model_tier": "standard"},
        )
    finally:
        store.close()

    monkeypatch.setattr(
        dream_runner, "_which_cli", lambda name: "/fake/agy" if name == "agy" else None
    )
    monkeypatch.setattr(
        dream_runner, "resolve_cli_model_for_stage", lambda *a, **kw: ("fixture", None)
    )

    real_apply = dream_runner._apply_structured_dream_payload
    apply_calls = 0

    def _stale_once_apply(*args: Any, **kwargs: Any) -> str:
        nonlocal apply_calls
        apply_calls += 1
        if apply_calls == 1:
            raise StaleCurationError("Curation inventory changed during inference. Prepare a fresh run.")
        return real_apply(*args, **kwargs)

    monkeypatch.setattr(dream_runner, "_apply_structured_dream_payload", _stale_once_apply)
    monkeypatch.setattr(
        dream_runner,
        "_run_cli_with_model_fallback",
        lambda *_a, **_kw: (
            0,
            json.dumps(
                {
                    "summary": "CLI retry succeeded",
                    "episodes": [
                        {
                            "episode_id": "ep_cli_1",
                            "title": "CLI episode",
                            "summary": "Curated on retry.",
                            "evidence_ids": [ev1["event"]["id"]],
                        }
                    ],
                    "memories": [],
                    "decisions": [],
                }
            ),
            "",
            False,
            "fixture",
            {},
        ),
    )

    rc = hub_cli_main(["--data-dir", str(hub_cli), "dream", "run", "--force"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["ok"] is True
    assert out["stale_retries"] == 1
    assert apply_calls == 2

    # 2. Hub API `POST /api/v1/dream/run-now` forwards max_stale_retries=1
    hub_api = tmp_path / "hub_api_retry"
    seen_kwargs: dict[str, Any] = {}

    def _fake_run_daily_dream(_store: HubStore, **kwargs: Any) -> dict[str, Any]:
        seen_kwargs.update(kwargs)
        return {"ok": True, "status": "succeeded"}

    monkeypatch.setattr("context_hub.api.run_daily_dream", _fake_run_daily_dream)
    client = TestClient(create_app(hub_api))
    resp = client.post("/api/v1/dream/run-now", json={"force": True})
    assert resp.status_code == 200
    assert seen_kwargs.get("max_stale_retries") == 1


# ---------------------------------------------------------------------------
# 3. mobile_sync.py Safe HubStoreError.status Preservation
# ---------------------------------------------------------------------------


def test_mobile_sync_preserves_safe_hub_store_error_status_without_leaking_payloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = tmp_path / "hub_mobile"
    out = tmp_path / "mobile_out"
    store = HubStore(hub)
    try:
        mobile_sync.configure_mobile_sync(store, out, max_days=30)
        monkeypatch.setattr(mobile_sync.time, "sleep", lambda _: None)

        # Case 1: Exhausted 409 conflict preserves status=409 and never leaks sensitive message/path
        def _raise_409(*_a: Any, **_kw: Any) -> dict[str, Any]:
            raise HubStoreError(
                "Raw Memory changed while preparing mobile snapshot at /Users/alice/secret sk_live_TopSecretToken123456",
                409,
            )

        monkeypatch.setattr(mobile_sync, "export_mobile_snapshot", _raise_409)
        res_409 = mobile_sync.sync_if_enabled(store, force_export=True)
        assert res_409 == {"ok": False, "error": "HubStoreError", "status": 409}
        assert "sk_live" not in json.dumps(res_409)
        assert "/Users/alice" not in json.dumps(res_409)

        # Case 2: Non-int / spoofed status attribute is sanitized to None (never leaks raw strings)
        def _raise_bad_status(*_a: Any, **_kw: Any) -> dict[str, Any]:
            err = HubStoreError("secret detail /Users/bob/vault.db", 500)
            err.status = "sk_live_InjectedStatusLeak"  # type: ignore[assignment]
            raise err

        monkeypatch.setattr(mobile_sync, "export_mobile_snapshot", _raise_bad_status)
        res_bad = mobile_sync.sync_if_enabled(store, force_export=True)
        assert res_bad == {"ok": False, "error": "HubStoreError", "status": None}
        assert "InjectedStatusLeak" not in json.dumps(res_bad)

        # Case 3: Out-of-range integer status is sanitized to None
        def _raise_oob_status(*_a: Any, **_kw: Any) -> dict[str, Any]:
            raise HubStoreError("out of range", 9999)

        monkeypatch.setattr(mobile_sync, "export_mobile_snapshot", _raise_oob_status)
        res_oob = mobile_sync.sync_if_enabled(store, force_export=True)
        assert res_oob == {"ok": False, "error": "HubStoreError", "status": None}

        # Case 4: Non-HubStoreError retains compact error envelope without leaking paths
        def _raise_os(*_a: Any, **_kw: Any) -> dict[str, Any]:
            raise OSError("Permission denied: /Users/alice/private.db")

        monkeypatch.setattr(mobile_sync, "export_mobile_snapshot", _raise_os)
        res_os = mobile_sync.sync_if_enabled(store, force_export=True)
        assert res_os == {"ok": False, "error": "OSError"}
        assert "/Users/alice" not in json.dumps(res_os)
    finally:
        store.close()
