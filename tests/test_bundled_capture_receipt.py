"""Test the SDK that actually ships in each approved bundle."""
import io
import json
import os
import runpy
import zipfile
from unittest.mock import patch

import pytest

from context_collectors import capture_manifest
from context_eval import bundled_connectors as bundles
from context_hub.context_changes import digest


@pytest.fixture()
def sdk(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("RAW_MEMORY_DATA_DIR", str(tmp_path / "hub"))
    raw, _ = bundles._archive("obsidian", bundles._lock())
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        for name in ("manifest.json", "scripts/rm_plugin_sdk.py"):
            archive.extract(name, tmp_path)
    monkeypatch.setenv("RAW_MEMORY_PLUGIN_DIR", str(tmp_path))
    return runpy.run_path(str(tmp_path / "scripts" / "rm_plugin_sdk.py"))


def test_local_audit_accepts_an_independent_sdk_inventory(sdk, tmp_path):
    source = "notes.obsidian"
    connector = "rawmemory-connector-obsidian"
    items = [
        {"source_id": "native-样本", "kind": "note", "t_start": 12, "body": "Example body."},
        {"source_id": "absent", "state": "withdrawn"},
    ]
    reference = sdk["build_capture_reference"](
        source=source, connector=connector, since_ms=10, through_ms=20, snapshot_ms=21, total=2, items=items,
    )
    output = json.dumps(reference, ensure_ascii=False)
    assert all(item["source_id"] not in output for item in items)
    assert "Example body." not in output and reference["complete"] is False
    assert reference["items"][0]["key"] == digest(source, connector, items[0]["source_id"])
    path = tmp_path / "reference.json"
    path.write_text(output)
    assert capture_manifest._load(path.resolve(), 30)[0] == reference


def test_run_marker_stays_on_local_delivery_and_never_reaches_the_probe(sdk, monkeypatch, capsys):
    marker = "a1" * 16
    calls = []

    def receive(request, timeout):
        headers = {k.lower(): v for k, v in request.header_items()}
        calls.append((request.get_method(), headers.get("x-raw-memory-run")))
        if request.data:
            assert marker.encode() not in request.data
            result = {"deleted_skipped": 1}
        else:
            result = {"device_bound_supported": True}
        response = io.BytesIO(json.dumps(result).encode())
        response.status = 200
        return response

    with patch("urllib.request.OpenerDirector.open", side_effect=receive):
        for token in (marker, marker + "\n", marker.upper(), ""):
            monkeypatch.setenv("RAW_MEMORY_CAPTURE_RUN", token)
            runtime = sdk["PluginRuntime"]("rawmemory-connector-obsidian", "notes.obsidian", "shareable")
            assert runtime.device_bound and "RAW_MEMORY_CAPTURE_RUN" not in os.environ
            event = runtime.make_event(kind="note", t_start=12, title="Synthetic", text="Example", source_id="item")
            runtime.emit_summary(ingest=runtime.post_events([event]))
            report = capsys.readouterr().out
            assert marker not in report
            assert json.loads(report)["capture_receipt"]["deleted_skipped"] == 1
        runtime.workbench_url = "https://not-loopback.invalid"
        with pytest.raises(RuntimeError, match="loopback"):
            runtime.post_events([event])
    assert calls == [("GET", None), ("POST", marker)] + [("GET", None), ("POST", None)] * 3
