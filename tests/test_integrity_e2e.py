"""Upgrade regression. Run a real child and HTTP receiver with no access to a live provider."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

from context_collectors import capture_integrity
from context_eval.bundled_connectors import connect_bundled
from context_eval.plugin_conformance import _SandboxIngestServer
from context_eval.plugin_manager import PluginManager
from context_hub.delivery import external_delivery
from context_hub.mcp_server import build_mcp_server
from context_hub.models import now_ms

PID = "rawmemory-connector-obsidian"
SOURCE = "notes.obsidian"
CANARY = "LindenQuasar"
TITLE = "Meadow"
BODY = f"# {TITLE}\n\nA synthetic page about {CANARY} and a lemon tree."
SIBLING = "CypressSaffron"


@pytest.fixture()
def server(tmp_path, monkeypatch):
    home = tmp_path.resolve()
    for key in ("HOME", "CFFIXED_USER_HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / "codex"))
    monkeypatch.setenv("RAW_MEMORY_DATA_DIR", str(home / "sample"))
    (home / "bin").mkdir()
    monkeypatch.setenv("PATH", str(home / "bin"))
    receiver = _SandboxIngestServer(home / "sample")
    receiver.start()
    try:
        yield receiver
    finally:
        receiver.stop()


def _fingerprint(s):
    return hashlib.sha256(s.encode()).hexdigest()


def _setup(server):
    hub = server.store.data_dir
    manager = PluginManager(hub)
    folder = Path.home() / "Fixture"
    folder.mkdir()
    note = folder / "Example.md"
    secret = folder / "Omit"
    secret.mkdir()
    (secret / "other.md").write_text("A scarlet daydream")
    note.write_text(BODY)
    at = (now_ms() // 1000 - 60) * 1000
    os.utime(note, (at // 1000, at // 1000))
    config = {"vault_paths": [str(folder)], "exclude_folders": ["Omit"]}
    connect_bundled(manager, PID, config)
    sdk = runpy.run_path(str(manager._plugin_dir(PID) / "scripts" / "rm_plugin_sdk.py"))
    # Reference comes from the fixture BEFORE sync. Neither the parser nor the database is the oracle.
    sid = "obsidian:" + _fingerprint("Fixture:Example.md")[:32]
    opts = dict(source=SOURCE, connector=PID, since_ms=at-1, through_ms=at+1)
    path = Path.home() / "local-reference.json"
    doc = sdk["build_capture_reference"](
        **opts, snapshot_ms=now_ms(), complete=True, total=1,
        items=[dict(source_id=sid, kind="note", t_start=at, title=TITLE, body=note.read_text())],
    )
    assert CANARY not in json.dumps(doc) and sid not in json.dumps(doc)
    path.write_text(json.dumps(doc))
    return manager, dict(**opts, reference=path), sid


def _run(server):
    return PluginManager(server.store.data_dir).run_action(PID, "sync", workbench_url=server.base_url)


def _check(root, opts):
    response = capture_integrity.report(root, **opts)
    rendered = json.dumps(response)
    for forbidden in (CANARY, TITLE, "daydream", "Example.md", str(root), PID, SIBLING):
        assert forbidden not in rendered
    return response


def test_sdk_delivery_archive_fts_and_agent_revocation(server):
    hub = server.store
    root = hub.data_dir
    manager, opts, sid = _setup(server)
    at = opts["since_ms"] + 1
    # Deliberately reuse the source ID in another channel.
    other = hub.ingest_event({
        "source": "sample.other", "kind": "note", "actor": "owner", "t_start": at, "t_end": at,
        "provenance": {"source_id": sid, "connector": "another-reader"},
        "content": {"text": SIBLING}, "privacy": {"tier": "shareable"},
    })["event"]["id"]
    assert _run(server)["created"] == 1
    response = _check(root, opts)
    assert response["status"] == "observed_match", response
    assert response["source_comparison"]["counts"]["matched"] == 1
    assert response["latest_action"]["delivery_verification"] == "matched"
    assert response["storage"]["counts"]["fts_checked"] == 1
    assert _run(server)["created"] == 0
    again = _check(root, opts)
    assert again["latest_action"]["capture_receipt"]["existing"] == 1, again
    assert again["storage"]["counts"]["matched"] == 1
    assert not server.validation_errors
    assert "daydream" not in str(server.ingested_events)
    row, = hub.list_raw(sources=[SOURCE], agent=True)
    rid = row["id"]
    assert CANARY in str(hub.search_context(CANARY, agent=True)["raw_matches"])
    with external_delivery():
        assert CANARY not in str(hub.list_raw(sources=[SOURCE], agent=True))

    async def exercise():
        mcp = build_mcp_server(hub, profile="full")
        _, before = await mcp.call_tool("raw_context", {"action": "timeline"})
        assert CANARY in str(before) and SIBLING in str(before)
        hub.delete_raw(rid)
        assert _run(server)["created"] == 0
        _, after = await mcp.call_tool("raw_context", {"cursor": before["cursor"]})
        assert CANARY not in str(after) and after["withdrawn_refs"]
        _, current = await mcp.call_tool("raw_context", {"action": "timeline"})
        assert CANARY not in str(current) and SIBLING in str(current)

    asyncio.run(exercise())
    assert CANARY not in str(hub.search_context(CANARY, agent=True)["raw_matches"])
    assert hub.get_raw(other, agent=True)["body_text"] == SIBLING
    assert SIBLING in str(hub.search_context(SIBLING, agent=True)["raw_matches"])
    result = _check(root, opts)
    assert result["status"] == "review", result
    assert result["source_comparison"]["counts"]["unexpected_withdrawal"] == 1
    assert result["latest_action"]["capture_receipt"]["deleted_skipped"] == 1
    manager.set_enabled(PID, False)
    assert _check(root, opts) == {"status": "disabled_or_paused"}


def test_reference_binding_missing_and_cli_exit_codes(server):
    manager, opts, _ = _setup(server)
    root = manager.root
    assert _run(server)["ok"]
    path = opts["reference"]
    doc = json.loads(path.read_bytes())
    cmd = [str(Path(sys.executable).parent / "raw-collectors"), "--data-dir", str(root), "integrity",
           "--source", SOURCE, "--connector", PID, "--since-ms", str(opts["since_ms"]),
           "--through-ms", str(opts["through_ms"]), "--reference", str(path)]

    def run(code):
        result = subprocess.run(cmd, timeout=30, capture_output=True, text=True)
        assert result.returncode == code, (result.stdout, result.stderr)
        assert not result.stderr and CANARY not in result.stdout
        return json.loads(result.stdout)

    assert run(0)["basis"] == "external_list"
    # Equal totals with a different identity. A healthy delivery must not mask the missing item.
    doc["items"][0]["key"] = _fingerprint("different")
    path.write_text(json.dumps(doc))
    result = run(1)
    assert result["source_comparison"]["counts"]["index_only"] == 1
    assert result["source_comparison"]["counts"]["missing"] == 1
    assert result["source_comparison"]["first_missing_event_ms"] == opts["since_ms"] + 1
    assert result["latest_action"]["delivery_verification"] == "matched"
    path.write_text(json.dumps(dict(doc, complete=False)))
    assert run(1)["basis"] == "partial_list"
    path.write_text(json.dumps(dict(doc, connector="unrelated")))
    assert run(2) == {"status": "reference_scope_mismatch"}
    path.write_text(json.dumps(dict(doc, since_ms=1+opts["since_ms"])))
    assert _check(root, opts)["status"] == "reference_scope_mismatch"
    path.write_text("invalid")
    assert _check(root, opts)["status"] == "invalid_reference"
    assert _check(root, dict(opts, reference=None))["basis"] == "process"


def test_legacy_upgrade_lost_ack_and_fabricated_delivery(server):
    """An old run may not certify a new build, even if event IDs stay stable."""
    manager = PluginManager(server.store.data_dir)
    pid, src = "rawmemory-connector-probe", "sample.probe"
    folder = Path.home() / "probe"
    folder.mkdir()
    event = {
        "source": src, "kind": "note", "actor": "owner", "t_start": now_ms()-10_000,
        "content": {"text": CANARY}, "privacy": {"tier": "local_only"},
        "provenance": {"source_id": "fixed", "connector": pid},
    }
    script = """
import json, os, sys, time, urllib.request
mode = sys.argv[1]
counts = dict(submitted=1, created=1, updated=0, existing=0, deleted_skipped=0)
if mode != 'fabricated':
    headers = {'Content-Type': 'application/json'}
    if mode != 'legacy':
        headers['X-Raw-Memory-Run'] = os.environ.pop('RAW_MEMORY_CAPTURE_RUN')
    req = urllib.request.Request(os.environ['RAW_MEMORY_WORKBENCH_URL']+'/api/v2/events/batch',
        data=json.dumps({'events': [event]}).encode(), headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=5) as response:
        out = json.load(response)
    if mode == 'lost':
        time.sleep(10)
    if mode != 'incorrect':
        counts.update({k: out[k] for k in counts if k != 'submitted'})
result = dict(status='ok', ingest=counts, source_namespace=event['source'],
              plugin_id=event['provenance']['connector'])
if mode != 'legacy':
    result['capture_receipt'] = dict(schema='capture-receipt-v1', scope='incremental', **counts)
print(json.dumps(result))
"""
    (folder / "child.py").write_text("event = " + repr(event) + "\n" + script)

    def read():
        return manager.read_capture_receipt(pid, source=src)

    def upgrade(version, mode):
        manifest = {
            "schema_version": 2, "id": pid, "name": "Fixture", "version": version,
            "source_namespace": src, "default_privacy": "local_only", "consumption_mode": "live_state",
            "actions": [{"id": "sync", "label": "Sync", "command": [sys.executable, "child.py", mode]}],
        }
        (folder / "manifest.json").write_text(json.dumps(manifest))
        manager.install_from_local_dir(folder)
        if mode == "legacy":
            manager.set_enabled(pid, True)
        else:
            assert read()["status"] in {"no_run", "stale"}
        return manager.run_action(pid, "sync", workbench_url=server.base_url, timeout_s=2 if mode == "lost" else 10)

    assert upgrade("1.0.0", "legacy")["created"] == 1
    assert read()["status"] == "legacy"
    checkpoint = manager.resolve_state_dir(pid) / "checkpoint"
    checkpoint.write_text("retained")
    assert not upgrade("2.0.0", "lost")["ok"]
    assert read()["status"] in {"interrupted", "failed"}
    assert upgrade("2.0.1", "fabricated")["created"] == 1
    assert read()["delivery_verification"] == "unobserved"
    upgrade("2.0.2", "incorrect")
    assert read()["delivery_verification"] == "mismatch"
    assert read()["status"] == "invalid"
    assert upgrade("2.0.3", "retry")["created"] == 0
    assert read()["delivery_verification"] == "matched"
    assert read()["capture_receipt"]["existing"] == 1
    assert checkpoint.read_text() == "retained"
    assert len(server.store.list_raw(sources=[src])) == 1
    assert len(server.ingested_events) == 4
