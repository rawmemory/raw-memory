"""Clipboard audit distinguishes usable receipts without converting clipboard contents."""

from __future__ import annotations

import hashlib
import json
import time
from contextlib import closing

import pytest

from context_collectors import capture_audit, capture_receipts, clipcontext
from context_collectors.runtime import DirectHubSink, HubCheckpointStore, run_collector
from context_hub.store import HubStore


@pytest.fixture
def clipboard(tmp_path, monkeypatch):
    chunk_dir = tmp_path / "chunks"
    chunk_dir.mkdir()
    manifest = tmp_path / "manifest.json"
    monkeypatch.setenv("CONTEXT_CLIPCONTEXT_MANIFEST", str(manifest))
    monkeypatch.setenv("CONTEXT_CLIPCONTEXT_SNAPSHOT", str(tmp_path / "snapshot.json"))
    collector = clipcontext.ClipContextCollector(check_producer_health=False)
    now = int(time.time() * 1000) - 3_600_000

    def publish(revision, *chunks):
        parts = []
        for i, raw in enumerate(chunks):
            file = chunk_dir / f"{i}.jsonl"
            if not file.exists() or file.read_bytes() != raw:
                file.write_bytes(raw)
            parts.append({"file": file.name, "sha256": hashlib.sha256(raw).hexdigest()})
        manifest.write_text(json.dumps({"revision": revision, "deviceID": "unit", "chunks": parts}))

    with closing(HubStore(tmp_path / "hub")) as hub:
        def sync():
            return run_collector(collector, DirectHubSink(hub), HubCheckpointStore(hub))
        yield hub, collector, sync, publish, now


def _copy(ts, key, **extra):
    return json.dumps({"id": key, "firstCopiedAt": ts, "contents": [], **extra}).encode() + b"\n"


def test_empty_jsonl_and_carriage_return_whitespace_use_collector_grammar(clipboard):
    hub, _, sync, publish, now = clipboard
    publish(1, b"", _copy(now, "ok", title="Sample").replace(b", ", b",\r "))
    assert sync().created == 1
    result = capture_audit.compare_capture(hub.data_dir, "clipboard")
    assert result["status"] == "compared"
    assert result["sources"]["compared"] == 2 and result["counts"]["matched"] == 1


def test_oversized_chunk_does_not_hide_later_evidence(clipboard, monkeypatch):
    hub, _, sync, publish, now = clipboard
    publish(1, _copy(now, "large", title="a" * 300), _copy(now, "ok", title="Sample"))
    assert sync().created == 2
    monkeypatch.setattr(capture_receipts, "_MAX_CHUNK_BYTES", 150)
    read = capture_receipts._read

    def limited(path, *args):
        assert path.name != "0.jsonl"
        return read(path, *args)

    monkeypatch.setattr(capture_receipts, "_read", limited)
    result = capture_audit.compare_capture(hub.data_dir, "clipboard")
    assert result["status"] == "partial" and result["sources"]["truncated"] == 1
    assert result["sources"]["compared"] == result["counts"]["matched"] == 1


def test_metadata_only_is_neither_a_missing_receipt_nor_a_withdrawal(clipboard, monkeypatch):
    hub, _, sync, publish, now = clipboard
    ok = _copy(now, "normal", title="Sample content")
    binary = _copy(now, "empty", contents=[{"type": "public.rtf", "base64": "e1xydGYxfQ=="}])
    for revision in (1, 2):
        publish(revision, ok + binary)
        assert sync().created == (revision == 1)
        with monkeypatch.context() as checks:
            def forbidden(*args, **kwargs):
                pytest.fail("The audit must never convert clipboard contents")
            for name in ("_item_to_event", "_extract_preferred_text_and_url", "_item_contains_api_key"):
                checks.setattr(clipcontext, name, forbidden)
            result = capture_audit.compare_capture(hub.data_dir, "clipboard")
            assert result["counts"] == dict(eligible=1, matched=1, deleted=0, time_only=0, unmatched=0)
            assert result["sources"]["filtered"] == 1
    publish(3, _copy(now, "normal") + _copy(now, "empty", title="Newly available"))
    report = sync()
    assert report.created == 1 and report.revoked == 0
    assert len(hub.list_raw()) == 2
    publish(4, _copy(now, "empty", title="Newly available"))
    assert sync().revoked == 1


@pytest.mark.parametrize("mode", ["manifest", "snapshot"])
def test_disabling_vault_proposals_cannot_authorize_sensitive_replay(clipboard, monkeypatch, mode):
    hub, collector, sync, publish, now = clipboard
    collector.intercept_api_keys = False
    monkeypatch.setattr(clipcontext, "_item_contains_api_key", lambda item: item.get("title") == "Sensitive")
    def put(revision, title):
        raw = _copy(now, "unit", title=title)
        if mode == "manifest":
            publish(revision, raw)
        else:
            collector.snapshot_path.write_text(json.dumps({
                "revision": revision, "deviceID": "unit", "items": [json.loads(raw)],
            }))
    put(1, "Ordinary")
    assert sync().created == 1
    original = hub.list_raw()[0]
    put(2, "Sensitive")
    assert sync().revoked == 1
    assert not hub.list_raw()
    assert collector.replay_validator(HubCheckpointStore(hub))(original) is False


@pytest.mark.parametrize("invalid", [True, False, {}, [], ["bad"]])
def test_invalid_timestamp_preflight_cannot_commit_an_earlier_chunk(clipboard, invalid):
    hub, _, sync, publish, now = clipboard
    publish(1, _copy(now, "ok", text="Sample"), _copy(invalid, "later", text="Invalid"))
    assert sync().status == "error"
    assert not hub.list_raw() and not hub.list_collector_checkpoints()


@pytest.mark.parametrize("blank", ["  ", -1, 0, None])
def test_missing_first_timestamp_uses_last_valid_copy(clipboard, blank):
    hub, _, sync, publish, now = clipboard
    publish(1, _copy(blank, "later", text="Sample", lastCopiedAt=now))
    assert sync().created == 1
    assert hub.list_raw()[0]["t_start"] == now
    result = capture_audit.compare_capture(hub.data_dir, "clipboard")
    assert result["status"] == "compared" and result["counts"]["matched"] == 1


@pytest.mark.parametrize("unsupported", [["absent"], ["unit", "unit"], [{}], "unit"])
def test_inconsistent_filter_marker_cannot_hide_missing_receipts(clipboard, unsupported):
    hub, collector, sync, publish, now = clipboard
    publish(1, _copy(now, "unit", title="Example"))
    assert sync().created == 1
    source = f"manifest:{collector.raw_manifest_path}"
    cp = hub.get_collector_checkpoint("clipcontext", source)
    hub.set_collector_checkpoint(
        "clipcontext", source, cursor={**cp["cursor"], "unsupported_ids": unsupported},
        inode=cp["inode"], mtime_ns=cp["mtime_ns"], file_size=cp["file_size"],
    )
    result = capture_audit.compare_capture(hub.data_dir, "clipboard")
    assert result["status"] == "comparison_failed" and "counts" not in result


def test_legacy_inventory_counts_only_provably_unsupported_payloads_as_filtered(clipboard, monkeypatch):
    hub, collector, sync, publish, now = clipboard
    publish(1, b"".join([
        _copy(now, "opaque", contents=[{"type": "public.rtf", "base64": "e1xydGYxfQ=="}]),
        _copy(now, "empty"),
        _copy(now, "supported", contents=[{"type": "public.utf8-plain-text", "base64": "c2FtcGxl"}]),
        _copy(now, "image", contents=[{"type": "public.png"}]),
        _copy(now, "legacy", title="Available"),
        _copy(now, "removed", text="Withdrawn"),
    ]))
    assert sync().created == 4
    hub.delete_raw(next(row["id"] for row in hub.list_raw() if row["provenance"]["source_id"] == "unit:removed"))
    source = f"manifest:{collector.raw_manifest_path}"
    cp = hub.get_collector_checkpoint("clipcontext", source)
    cp["cursor"].pop("unsupported_ids")
    hub.set_collector_checkpoint(
        "clipcontext", source, cursor=cp["cursor"], inode=cp["inode"],
        mtime_ns=cp["mtime_ns"], file_size=cp["file_size"],
    )
    # Simulate missing native receipts while preserving the valid withdrawal.
    with hub._tx(True) as db:
        db.execute("UPDATE raw_events SET source_id='other:' || source_id WHERE deleted=0")
    before = hub.list_collector_checkpoints()
    def no_decode(*args, **kwargs):
        pytest.fail("The audit cannot decode or convert clipboard entries")
    monkeypatch.setattr(clipcontext, "_decode_part_text", no_decode)
    monkeypatch.setattr(clipcontext, "_extract_preferred_text_and_url", no_decode)
    result = capture_audit.compare_capture(hub.data_dir, "clipboard")
    assert result["counts"] == dict(eligible=4, matched=0, deleted=1, time_only=0, unmatched=3)
    assert result["sources"]["filtered"] == 2 and result["sources"]["retained"] == 4
    assert hub.list_collector_checkpoints() == before


def test_retained_metadata_keeps_prior_receipts_and_withdrawals(clipboard):
    hub, _, sync, publish, now = clipboard
    image = _copy(now, "image", contents=[{"type": "public.png"}], pin="board")
    publish(1, _copy(now, "saved", title="Example") + _copy(now, "removed", title="Gone") + image)
    assert sync().created == 3
    hub.delete_raw_by_source("clipboard", "clipcontext", "unit:removed")
    publish(2, _copy(now, "saved") + _copy(now, "removed") + _copy(now, "never") + image)
    assert sync().revoked == 0
    result = capture_audit.compare_capture(hub.data_dir, "clipboard")
    assert result["counts"] == dict(eligible=3, matched=2, deleted=1, time_only=0, unmatched=0)
    assert result["sources"]["filtered"] == 1
