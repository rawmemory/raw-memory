"""Untrusted connector stdout is never a source-coverage guarantee."""

from __future__ import annotations

import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from context_eval import plugin_manager, plugin_receipts
from context_eval.plugin_manager import PluginManager
from context_hub.delivery_witness import record_batch
from context_hub.models import now_ms

PLUGIN, SOURCE = "rawmemory-connector-fixture", "tasks.fixture"
COUNTS = {"submitted": 1, "created": 1, "updated": 0, "existing": 0, "deleted_skipped": 0}
SECRET = "synthetic-private-value"


@pytest.fixture
def manager(tmp_path):
    manager = PluginManager(tmp_path / "hub")
    source = tmp_path / "plugin"
    source.mkdir()
    command = [sys.executable, "-c", "print(open('summary.json').read())"]
    (source / "manifest.json").write_text(json.dumps({
        "schema_version": 2, "version": "0.2.0",
        "id": PLUGIN, "source_namespace": SOURCE, "name": "Fixture",
        "actions": [
            {"id": key, "label": key, "command": command} for key in ("sync", "diagnose", "sync_inbox")
        ],
    }))
    manager.install_from_local_dir(source)
    return manager


def _summary(**fields):
    return {
        "status": "ok", "ingest": dict(COUNTS), "source_namespace": SOURCE, "plugin_id": PLUGIN,
        "capture_receipt": {
            "schema": "capture-receipt-v1", "scope": "incremental", **COUNTS, **fields,
        },
    }


def _run(manager, report, action="sync"):
    payload = report if isinstance(report, str) else json.dumps(report)
    (manager.plugins_dir / PLUGIN / "summary.json").write_text(payload)
    return manager.run_action(PLUGIN, action)


def _read(manager, **options):
    return manager.read_capture_receipt(PLUGIN, source=SOURCE, **options)


@pytest.mark.parametrize("secret", [True, False])
def test_subprocess_receipt_is_owner_only_across_reload_and_checks(manager, secret):
    if secret:
        manager.save_config(PLUGIN, {"access_token": SECRET})
    report = _summary(discovered=9, read=8, parsed=6, filtered=2, excluded=1)
    report["delivery_verification"] = "matched"  # A plugin cannot certify itself.
    if secret:
        report["notes"] = [SECRET]
        report["ingest"]["message"] = SECRET
    result = _run(manager, report)
    assert result["ok"] and result["created"] == 1
    assert not result["stdout"]
    owner = _read(PluginManager(manager.root))
    assert owner == {
        "status": "reported", "at_ms": result["last_run"]["at_ms"],
        "delivery_verification": "unobserved", "capture_receipt": report["capture_receipt"],
    }
    assert "capture_receipt" not in str(result)
    assert "capture_receipt" not in str(manager.list_plugins_health_summary())
    assert "capture_revision" not in str(manager.get_plugin(PLUGIN))
    state = manager._load_state()
    assert state["last_syncs"][PLUGIN]["capture_receipt"] == report["capture_receipt"]
    assert "capture_receipt" not in state["last_runs"][PLUGIN]
    assert SECRET not in str((state, owner, result, manager._log_file(PLUGIN).read_text()))
    _run(manager, _summary(pending=2), "diagnose")
    assert _read(manager) == owner


@pytest.mark.parametrize("mutation", [
    {"scope": "complete"}, {"schema": "capture-receipt-v2"}, {"body": SECRET},
    {"limits": ["source_cap", "source_cap"]}, {"limits": [SECRET]}, {"limits": [[]]},
    {"limits": "partial"}, {"pending": True}, {"read": 0.5}, {"failed": -1},
    {"discovered": 1, "parsed": 2}, {"read": 2, "parsed": 5}, {"filtered": 2**53},
    {"existing": False}, {"deleted_skipped": "0"}, {"submitted": 2}, {"updated": 1},
    {"delivery_verification": "matched"},
])
def test_invalid_receipt_is_dropped_in_full(manager, mutation):
    result = _run(manager, _summary(**mutation))
    assert _read(manager)["status"] == "invalid"
    state = manager._load_state()
    assert "capture_receipt" not in state["last_syncs"][PLUGIN]
    assert SECRET not in str((state, result, manager._log_file(PLUGIN).read_text()))


@pytest.mark.parametrize("change", [
    {"plugin_id": "other"}, {"source_namespace": "other"}, {"mode": "fixture"},
    {"status": "degraded"}, {"status": "unknown"}, {"error": SECRET}, {"created": 2},
    {"ingest": None}, {"ingest": {"created": 1}}, {"ingest": {**COUNTS, "updated": False}},
    {"ingest": {**COUNTS, "existing": {}}}, {"ingest": {**COUNTS, "accepted": 2}},
    {"ingest": {**COUNTS, "ok": False}}, {"ingest": {**COUNTS, "spooled": 1}},
    {"ingest": {**COUNTS, "errors": [SECRET]}},
])
def test_summary_must_agree_with_the_run(manager, change):
    _run(manager, {**_summary(), **change})
    assert _read(manager)["status"] == "invalid"
    assert "capture_receipt" not in manager._load_state()["last_syncs"][PLUGIN]


def test_ambiguous_or_inconsistent_summary_cannot_mask_the_latest_attempt(manager):
    clean = json.dumps(_summary())
    for raw in (
        clean.replace('"created": 1', '"created": 9, "created": 1'),
        clean + "\n" + clean, " " * 65537 + clean,
    ):
        _run(manager, raw)
        assert _read(manager)["status"] == "invalid"
    report = _summary(submitted=3)
    report["ingest"]["submitted"] = 3
    _run(manager, report)
    assert _read(manager)["status"] == "invalid"
    _run(manager, _summary())
    legacy = _run(manager, {"status": "ok", "ingest": {"created": 2}, "notes": ["old"]})
    assert legacy["ok"] and legacy["notes"] == ["old"] and legacy["created"] == 2
    assert _read(manager) == {"status": "legacy", "at_ms": legacy["last_run"]["at_ms"]}


@pytest.mark.parametrize("witness", ["matched", "mismatch"])
def test_cross_check_uses_the_actual_host_observation(manager, monkeypatch, witness):
    def run(cmd, **options):
        event = SimpleNamespace(source=SOURCE, provenance=SimpleNamespace(connector=PLUGIN))
        counts = COUNTS if witness == "matched" else {**COUNTS, "created": 0, "existing": 1}
        record_batch(options["env"]["RAW_MEMORY_CAPTURE_RUN"], manager.root, [event], counts)
        return subprocess.CompletedProcess(cmd, 0, json.dumps(_summary()), "")

    monkeypatch.setattr(subprocess, "run", run)
    manager.run_action(PLUGIN, "sync")
    result = _read(manager)
    assert result["delivery_verification"] == witness
    assert result["status"] == ("reported" if witness == "matched" else "invalid")
    assert ("capture_receipt" in result) is (witness == "matched")


def test_observed_gaps_are_bounded_and_comparable(manager, monkeypatch):
    now = now_ms() + 10
    monkeypatch.setattr(plugin_manager, "now_ms", lambda: now)
    partial = {**_summary(limits=["partial", "cloud_placeholder"], unavailable=4), "status": "degraded"}
    assert not _run(manager, partial)["ok"]
    first = _read(manager)
    assert first["gap_since_ms"] == now and first["status"] == "limited"
    now += 1
    _run(manager, partial)
    assert _read(manager)["gap_since_ms"] == first["at_ms"]
    now += 1
    _run(manager, _summary(pending=3))
    assert _read(manager)["gap_since_ms"] == now
    now += 1
    _run(manager, _summary(pending=3, scope="snapshot"))
    assert _read(manager)["gap_since_ms"] == now
    now += 1
    _run(manager, _summary(pending=3, scope="snapshot"), "sync_inbox")
    assert _read(manager)["gap_since_ms"] == now
    now += 1
    _run(manager, _summary(scope="sample"))
    assert _read(manager)["gap_since_ms"] == now
    now += plugin_receipts.MAX_AGE_MS + 1
    assert _read(manager)["status"] == "stale"
    _run(manager, _summary(scope="sample"))
    assert _read(manager)["gap_since_ms"] == now
    now += 1
    _run(manager, _summary())
    assert "gap_since_ms" not in _read(manager)
    assert _read(manager, now=now - 1)["status"] == "invalid"


@pytest.mark.parametrize("failure", ["error", "timeout", "interrupted", "exec_error"])
def test_failure_invalidates_receipt_without_forging_success(manager, monkeypatch, failure):
    _run(manager, _summary())

    def run(cmd, **options):
        report = json.dumps(_summary(text=SECRET))
        if failure == "timeout":
            raise subprocess.TimeoutExpired(cmd, 30, output=report)
        if failure == "exec_error":
            raise OSError("synthetic launch failure")
        return subprocess.CompletedProcess(cmd, -15 if failure == "interrupted" else 1, report, "")

    monkeypatch.setattr(subprocess, "run", run)
    result = manager.run_action(PLUGIN, "sync")
    assert not result["ok"]
    owner = _read(manager)
    assert owner["status"] == ("interrupted" if failure == "interrupted" else "failed")
    if failure != "interrupted":
        assert owner["gap_since_ms"] == owner["at_ms"]
    assert "capture_receipt" not in owner
    assert SECRET not in str((manager._load_state(), result))


def test_reload_rechecks_source_installation_control_and_scope(manager, tmp_path):
    assert _read(manager)["status"] == "no_run"
    _run(manager, _summary())
    assert manager.read_capture_receipt(PLUGIN, source="wrong") == {"status": "unknown"}
    manager.save_config(PLUGIN, {"scope": SECRET})
    assert _read(manager) == {"status": "stale"}
    _run(manager, _summary())
    state = manager._load_state()
    state["meta"][PLUGIN]["installed_at_ms"] += 1
    manager._save_state(state)
    assert _read(manager) == {"status": "stale"}
    manager.install_from_local_dir(tmp_path / "plugin")
    assert _read(manager) == {"status": "no_run"}
    _run(manager, _summary())
    manifest = manager.plugins_dir / PLUGIN / "manifest.json"
    manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "version": "0.3.0"}))
    assert _read(manager) == {"status": "stale"}
    _run(manager, _summary())
    manager.set_enabled(PLUGIN, False)
    assert _read(manager) == {"status": "disabled"}
    manager.set_enabled(PLUGIN, True)
    assert _read(manager) == {"status": "stale"}
    _run(manager, _summary())
    pause = manager.root / "privacy_pause.json"
    pause.write_text('{"paused": true}')
    assert _read(manager) == {"status": "paused"}
    pause.write_text("broken")
    assert _read(manager) == {"status": "paused"}
    assert not list(manager.root.rglob("*.corrupt-*"))
    pause.write_text('{"paused": false}')
    assert _read(manager) == {"status": "stale"}
    manager.state_path.write_text("broken")
    assert _read(manager) == {"status": "unknown"}
    assert not list(manager.root.rglob("*.corrupt-*"))


@pytest.mark.parametrize("mutation", [
    {"created": False}, {"returncode": 1}, {"status": "error"}, {"timed_out": True},
    {"capture_receipt": {**_summary()["capture_receipt"], "path": SECRET}},
    {"delivery_verification": SECRET}, {"at_ms": True},
])
def test_tampered_history_cannot_be_projected(manager, mutation):
    _run(manager, _summary())
    state = manager._load_state()
    state["last_syncs"][PLUGIN].update(mutation)
    manager._save_state(state)
    owner = _read(manager)
    assert owner["status"] == "invalid" and "capture_receipt" not in owner
    assert SECRET not in str(owner)


def test_old_delivery_without_install_time_can_only_be_legacy(manager):
    _run(manager, _summary())
    state = manager._load_state()
    del state["meta"][PLUGIN]
    manager._save_state(state)
    assert _read(manager) == {"status": "stale"}
    state["last_runs"] = state["last_syncs"]
    state["last_syncs"] = {}
    manager._save_state(state)
    assert _read(manager) == {"status": "legacy", "at_ms": state["last_runs"][PLUGIN]["at_ms"]}
    _run(manager, {"status": "ok"}, action="diagnose")
    assert _read(manager)["status"] == "legacy"
    assert "capture_receipt" not in _read(manager)


def test_scope_replaced_during_delivery_discards_observation(manager, monkeypatch):
    def run(cmd, **options):
        manager.save_config(PLUGIN, {"scope": SECRET})
        return subprocess.CompletedProcess(cmd, 0, json.dumps(_summary()), "")

    monkeypatch.setattr(subprocess, "run", run)
    manager.run_action(PLUGIN, "sync")
    assert _read(manager) == {"status": "stale"}
    state = manager._load_state()
    assert "capture_receipt" not in state["last_syncs"][PLUGIN]
    assert SECRET not in str(state)


def test_legacy_degraded_exit_is_limited_not_a_process_failure(manager):
    result = _run(manager, {"status": "degraded", "ingest": COUNTS, "notes": ["partial"]})
    assert not result["ok"]
    assert _read(manager) == {
        "status": "legacy", "limited": True, "at_ms": result["last_run"]["at_ms"],
    }
    state = manager._load_state()
    state["last_syncs"][PLUGIN]["returncode"] = 1
    manager._save_state(state)
    assert _read(manager)["status"] == "failed"


def test_echoed_run_tag_is_not_a_loggable_plugin_diagnostic(manager, monkeypatch):
    tags = []

    def run(cmd, **options):
        tag = options["env"]["RAW_MEMORY_CAPTURE_RUN"]
        tags.append(tag)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"status": "ok", "notes": [tag]}), tag)

    monkeypatch.setattr(subprocess, "run", run)
    result = manager.run_action(PLUGIN, "sync")
    assert tags[0] not in str((manager._load_state(), manager._log_file(PLUGIN).read_text(), result))
