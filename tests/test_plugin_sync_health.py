"""A successful settings action is neither a sync nor a cure for a failed sync."""

import json
import subprocess
import sys

import pytest

from context_eval.plugin_manager import PluginManager
from context_hub.models import now_ms
from context_hub.store import HubStore

PLUGIN = "rawmemory-connector-check"
SRC = "tasks.example"
DAY = 86_400_000


@pytest.fixture
def manager(tmp_path):
    manager = PluginManager(tmp_path / "hub")
    source = tmp_path / "plugin"
    source.mkdir()
    (source / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "id": PLUGIN,
                "name": "Example calendar",
                "version": "0.2.0",
                "source_namespace": SRC,
                "default_privacy": "local_only",
                "consumption_mode": "live_state",
                "actions": [
                    {
                        "id": k,
                        "label": k,
                        "command": [sys.executable, "-c", 'print(\'{"status":"ok"}\')'],
                    }
                    for k in ("sync", "diagnose")
                ],
            }
        )
    )
    manager.install_from_local_dir(source)
    manager.set_enabled(PLUGIN, True)
    return manager


def test_unconfigured_source_is_not_a_successful_sync(manager, monkeypatch):
    # A missing workspace path or a signed-out meeting client is a normal
    # connector exit. Neither one has actually checked the requested source.
    previous = now_ms() - DAY
    manager._record_last_run(PLUGIN, {"action": "sync", "ok": True, "at_ms": previous})
    report = {"status": "not_configured", "notes": ["Select a folder"], "ingest": {"created": 0}}
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 0, json.dumps(report), ""
        ))
        result = manager.run_action(PLUGIN, "sync")
    assert result["ok"] is False and result["status"] == "not_configured"
    assert result["notes"] == report["notes"]
    last = manager.list_plugins_health_summary()[0]["last_run"]
    assert not last["ok"] and last["last_success_at_ms"] == previous
    assert last["consecutive_failures"] == 1
    assert manager.run_action(PLUGIN, "sync")["ok"]
    assert manager.list_plugins_health_summary()[0]["last_run"]["consecutive_failures"] == 0


@pytest.mark.parametrize("separate_sync_history", [False, True])
def test_previous_version_unconfigured_receipts_do_not_refresh_health(manager, separate_sync_history):
    now = now_ms()
    old = {"action": "sync", "at_ms": now, "ok": True, "status": "not_configured",
           "consecutive_failures": 0, "last_success_at_ms": now}
    state = manager._load_state()
    state["last_runs"][PLUGIN] = old
    if separate_sync_history:
        state["last_syncs"][PLUGIN] = old
    manager._save_state(state)
    before = manager.state_path.read_bytes()
    for summary in (manager.list_plugins_health_summary()[0], manager.get_plugin(PLUGIN)):
        last = summary["last_run"]
        assert last["ok"] is False and last["status"] == "not_configured"
        assert not last.get("last_success_at_ms")
        assert last["consecutive_failures"] == 1
    assert manager.state_path.read_bytes() == before


def test_diagnostics_cannot_delay_delivery_or_mask_a_failed_sync(manager):
    assert manager.run_action(PLUGIN, "diagnose")["ok"]
    result = manager.run_scheduled_sync_cycle(default_cooldown_s=300)
    assert len(result["ran"]) == 1
    now = now_ms()
    failure = {"action": "sync", "at_ms": now, "ok": False, "status": "degraded"}
    manager._record_last_run(PLUGIN, failure)
    assert manager.run_action(PLUGIN, "diagnose")["ok"]
    assert manager.get_plugin(PLUGIN)["last_run"]["action"] == "diagnose"
    record = manager.list_plugins_health_summary()[0]["last_run"]
    assert record["status"] == "degraded"
    assert record["ok"] is False
    assert manager.run_scheduled_sync_cycle(default_cooldown_s=300)["ran"] == []
    manager.uninstall_plugin(PLUGIN)
    assert PLUGIN not in manager._load_state().get("last_syncs", {})


def test_freshness_remembers_previous_success_but_exposes_degraded_attempt(manager, tmp_path):
    hub = HubStore(tmp_path / "hub")
    now = now_ms()
    hub.ingest_event(
        dict(
            source=SRC,
            actor="owner",
            kind="task",
            t_start=now - 21 * DAY,
            provenance={"connector": PLUGIN, "source_id": "task"},
            content={"text": "An open item"},
        ),
        write_l0=False,
        sync_md=False,
    )
    with hub._tx(True) as db:
        db.execute("UPDATE raw_events SET created_at=?", (now - 21 * DAY,))
    # Simulate an upgrade from one last_run record per plugin.
    state = manager._load_state()
    state["last_runs"][PLUGIN] = {"action": "sync_now", "ok": True, "at_ms": now - DAY}
    manager._save_state(state)
    manager._record_last_run(PLUGIN, {"action": "diagnose", "at_ms": now - 500, "ok": True})
    manager._record_last_run(PLUGIN, {"action": "sync_once", "at_ms": now - 10, "ok": False})
    health = hub.get_context_health(now_ms=now, plugins=manager.list_plugins_health_summary())
    hub.close()
    source = health["by_source"][SRC]
    assert source["last_sync_ok"] is False
    assert source["last_sync_at_ms"] == now - 10
    assert source["last_successful_sync_at_ms"] == now - DAY
    assert health["dimensions"]["ingestion"]["score"] < 100
    assert health["dimensions"]["freshness"]["metrics"]["stale_sources"] == []


def test_manual_inbox_reports_health_without_enabling_auto_sync(manager):
    from context_eval.plugin_manager import ConnectorManifest

    manager._record_last_run(
        PLUGIN, {"action": "sync_inbox", "ok": False, "status": "degraded", "at_ms": now_ms()}
    )
    assert manager.list_plugins_health_summary()[0]["last_run"]["ok"] is False
    plugin = ConnectorManifest.model_validate(
        {
            "schema_version": 2,
            "id": PLUGIN,
            "name": "Manual import",
            "version": "0.2.0",
            "source_namespace": SRC,
            "default_privacy": "local_only",
            "actions": [{"id": "sync_inbox", "label": "Import", "command": ["python3"]}],
        }
    )
    assert PluginManager.find_sync_action(plugin) is None


def test_update_and_deleted_receipts_survive_local_and_http_delivery(tmp_path, monkeypatch):
    from context_collectors.runtime import DirectHubSink, HttpHubSink, SyncReport
    from context_hub.models import RawEventIn

    event = RawEventIn.model_validate(
        dict(
            source=SRC,
            kind="note",
            actor="self",
            t_start=now_ms(),
            provenance={"connector": PLUGIN, "source_id": "v1"},
            privacy={"tier": "local_only"},
            content={"text": "original content"},
        )
    )
    hub = HubStore(tmp_path)
    local = DirectHubSink(hub)
    first = local.emit_batch("fixture", [event])
    event.content["text"] = "corrected words"
    second = local.emit_batch("fixture", [event])
    same = local.emit_batch("fixture", [event])
    assert local.revoke(SRC, PLUGIN, "v1")
    gone = local.emit_batch("fixture", [event])
    hub.close()
    report = SyncReport("fixture", SRC)
    http = HttpHubSink("http://127.0.0.1:1", batch_size=1)
    receipts = iter([first, second, same, gone])
    monkeypatch.setattr(http, "_request_json", lambda *args: next(receipts))
    report.add_receipt(http.emit_batch("fixture", [event] * 4))
    totals = report.to_dict()
    assert [
        totals[k] for k in ("created", "updated", "existing", "deleted_skipped", "spooled")
    ] == [1, 1, 1, 1, 0]


def test_owner_sync_streak_counts_and_recovery(manager):
    from context_eval.plugin_manager import NON_OK_ACTION_STATUSES, capture_counters
    from context_eval.workbench_capture_health import _syncs

    assert {"not_configured", "needs_permission", "permission_required"} <= NON_OK_ACTION_STATUSES
    now = now_ms()
    failure = {"action": "sync", "ok": False, "status": "not_configured"}
    counters = {
        "fetched": 4,
        "limited": 1,
        "first_incomplete_ms": now,
        "name": "SECRET",
        "eligible": True,
        "last_complete_ms": -1,
    }
    assert capture_counters(counters) == {"fetched": 4, "limited": 1, "first_incomplete_ms": now}
    manager._record_last_run(PLUGIN, {**failure, "at_ms": now})
    manager._record_last_run(PLUGIN, {**failure, "at_ms": now + 1, "capture_health": counters})
    manager._record_last_run(PLUGIN, {"action": "diagnose", "ok": True, "at_ms": now + 2})
    (row,) = _syncs(manager.list_plugins_health_summary())
    assert row["first_failure_at_ms"] == now and row["at_ms"] == now + 1
    assert row["scan"] == capture_counters(counters) and "SECRET" not in json.dumps(row)
    manager._record_last_run(PLUGIN, {"action": "sync", "ok": True, "at_ms": now + 3})
    (row,) = _syncs(manager.list_plugins_health_summary())
    assert row["last_success_at_ms"] == now + 3 and "first_failure_at_ms" not in row
    assert not row["scan"]


def test_plugin_capture_projection_survives_real_sync_action(manager):
    manifest_path = manager.plugins_dir / PLUGIN / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    payload = {
        "status": "degraded",
        "capture_health": {
            "eligible": 8,
            "fetched": 3,
            "limited": 1,
            "first_incomplete_ms": now_ms(),
            "anything_else": "DROP",
        },
    }
    action = next(row for row in manifest["actions"] if row["id"] == "sync")
    action["command"] = [sys.executable, "-c", "print(" + repr(json.dumps(payload)) + ")"]
    manifest_path.write_text(json.dumps(manifest))
    result = manager.run_action(PLUGIN, "sync")
    assert result["ok"] is False
    row = manager.list_plugins_health_summary()[0]["last_run"]
    assert row["first_failure_at_ms"] == row["at_ms"]
    assert row["capture_health"] == {
        k: v for k, v in payload["capture_health"].items() if k != "anything_else"
    }
