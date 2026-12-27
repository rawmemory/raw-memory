"""Receipt audits only read tracked metadata. No sync, ASR or vault calls."""
from __future__ import annotations

import hashlib
import json
import shutil
import time
from contextlib import closing
from pathlib import Path

import pytest

from context_collectors import capture_coverage, capture_receipts, cli, clipcontext
from context_collectors.capture_audit import compare_capture
from context_collectors.registry import set_builtin_module_config
from context_hub.store import HubStore
from context_hub.voice_quality import RECORDING_TRANSPORTS


@pytest.fixture
def hub(tmp_path, monkeypatch):
    with closing(HubStore(tmp_path / "hub")) as store:
        monkeypatch.setenv("CONTEXT_AUDIO_INBOX_DIR", str(tmp_path / "inbox"))
        monkeypatch.setenv("CONTEXT_CLIPCONTEXT_MANIFEST", str(tmp_path / "archive.json"))
        (tmp_path / "inbox").mkdir()
        yield store


def _pin(hub, name, key, path, cursor):
    st = path.stat()
    hub.set_collector_checkpoint(
        name, key, inode=st.st_ino, file_size=st.st_size, mtime_ns=st.st_mtime_ns, cursor=cursor,
    )


def _seed(hub, key, channel):
    voice = channel == "voice"
    return hub.ingest_event({
        "source": channel, "kind": "transcript_segment" if voice else "copy",
        "t_start": int(time.time() * 1000) - 3_600_000,
        "provenance": {"source_id": key, "connector": RECORDING_TRANSPORTS[0] if voice else "clipcontext"},
        "content": {"text": "Synthetic receipt body"}, "privacy": {"tier": "local_only"},
    })["event"]["id"]


def _block(*args, **kwargs):
    pytest.fail("Unexpected source access")


def test_voice_receipt_counts_distinguish_missing_legacy_alias_and_withdrawn(hub, tmp_path, monkeypatch, capsys):
    stamp = int(time.time() * 1000) - 3_600_000
    inbox = tmp_path / "inbox"
    for name in ["kept", "alias", "gone", "unknown", "silent", "retry", "unseen", "new", "old", "changed"]:
        started = {"old": stamp - 9 * 86_400_000, "new": stamp + 3_600_000}.get(name, stamp)
        path = inbox / f"{name}.json"
        path.write_text(json.dumps({"startedAt": started, "id": name, "transcript": "Untrusted marker"}))
        cursor = {"recording_id": name, "has_transcript": name not in {"retry", "silent"}, "assets": {}}
        if name == "silent":
            cursor["asr_done"] = True
        if name in {"kept", "unknown"}:
            del cursor["assets"]
        if name == "unknown":
            del cursor["has_transcript"]
        _pin(hub, "audio", f"inbox:{path.name}", path, cursor)
    (inbox / "changed.m4a").write_bytes(b"unreadable audio")
    original = _seed(hub, "kept", "voice")
    with hub._tx(True) as db:
        db.execute("INSERT INTO voice_capture_aliases VALUES ('ALIAS',?)", (original,))
    hub.delete_raw(_seed(hub, "gone", "voice"))
    monkeypatch.setattr(cli, "_build_sink_and_checkpoints", _block)
    old = hub.list_collector_checkpoints()
    read = capture_receipts._read

    def metadata(path, *args):
        assert path.suffix == ".json"
        return read(path, *args)

    monkeypatch.setattr(capture_receipts, "_read", metadata)
    assert cli.main(["--data-dir", str(hub.data_dir), "audit", "--collector", "voice"]) == 0
    raw = capsys.readouterr().out
    assert all(k not in raw for k in ("Untrusted", "Synthetic", ".m4a", "kept", str(tmp_path), original))
    report = json.loads(raw)
    assert report["status"] == "partial"
    assert report["counts"] == dict(eligible=4, matched=2, deleted=1, unmatched=1, time_only=0)
    stats = report["sources"]
    assert stats["legacy"] == stats["legacy_without_text"] == stats["missing_asset_signature"] == 2
    assert stats["no_transcript"] == stats["pending_or_changed"] == 1
    row, = capture_coverage.report(
        hub.data_dir, ["voice"], since_ms=report["since_ms"], through_ms=report["through_ms"], compare=True,
    )["channels"]
    assert row["status"] == "partial" and row["counts"] == report["counts"]
    assert "cloud_receipts" not in row and row["sources"]["no_transcript"] == 1
    assert hub.list_collector_checkpoints() == old


def _archive(hub, tmp_path, mode="normal"):
    stamp = int(time.time() * 1000) - 3_600_000
    folder = tmp_path / "chunks"
    folder.mkdir()
    chunk = folder / "batch.jsonl"
    items = [{"id": key, "firstCopiedAt": stamp, "contents": [], "title": "Synthetic receipt"}
             for key in ("saved", "hidden", "lost", "removed", "past")]
    items[-1]["firstCopiedAt"] -= 8 * 86_400_000
    if mode == "blocked":
        items[1].update(blind_copy=True, firstCopiedAt="invalid")
    if mode == "duplicate":
        items[1]["id"] = "lost"
    chunk.write_text("\n".join(json.dumps(item) for item in items))
    digest = hashlib.sha256(chunk.read_bytes()).hexdigest() if mode != "digest" else "1" * 64
    if mode == "symlink":
        target = chunk.rename(tmp_path / "unrelated")
        chunk.symlink_to(target)
    entry = {"file": "chunks/" + chunk.name, "sha256": digest, "itemCount": len(items)}
    if mode == "escape":
        entry["file"] = "../batch.jsonl"
    manifest = tmp_path / "archive.json"
    manifest.write_text(json.dumps({
        "chunks": [entry], "itemCount": len(items), "revision": 3, "deviceID": "fiction", "archiveID": "unit",
    }))
    st = chunk.stat()
    cur = {
        "archive_id": "unit", "device_id": "fiction", "revision": 2 if mode == "revision" else 3,
        "chunk_hashes": {chunk.name: f"{digest}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}"},
        "chunk_item_ids": {chunk.name: ["saved", "lost", "removed", "past"]},
        "chunk_counts": {chunk.name: len(items)},
    }
    _pin(hub, "clipcontext", f"manifest:{manifest}", manifest, cur)
    return chunk


def test_clipboard_respects_retention_time_and_tombstones_without_conversion(hub, tmp_path, monkeypatch):
    _archive(hub, tmp_path)
    _seed(hub, "fiction:saved", "clipboard")
    _seed(hub, "another:lost", "clipboard")
    hub.delete_raw(_seed(hub, "fiction:removed", "clipboard"))
    monkeypatch.setattr(clipcontext, "_item_contains_api_key", _block)
    monkeypatch.setattr(clipcontext, "_item_to_event", _block)
    old = hub.list_collector_checkpoints()
    result = compare_capture(hub.data_dir, "clipboard")
    assert result["status"] == "compared"
    assert result["counts"] == dict(eligible=3, matched=1, deleted=1, unmatched=1, time_only=0)
    assert result["sources"]["filtered"] == 1 and result["sources"]["retained"] == 3
    row, = capture_coverage.report(
        hub.data_dir, ["clipboard"], since_ms=result["since_ms"], through_ms=result["through_ms"], compare=True,
    )["channels"]
    assert row["status"] == "gaps" and row["counts"] == result["counts"]
    assert all(s not in json.dumps(result) for s in ("Synthetic", "batch", "fiction", "saved", str(tmp_path)))
    assert hub.list_collector_checkpoints() == old


def test_blocked_invalid_date_never_breaks_tracked_comparison(hub, tmp_path):
    _archive(hub, tmp_path, "blocked")
    result = compare_capture(hub.data_dir, "clipboard")
    assert result["status"] == "partial" and result["sources"]["invalid_times"] == 1
    assert result["counts"]["eligible"] == 3


def test_stale_voice_receipt_does_not_shadow_valid_copy_and_tombstone_wins(hub, tmp_path, monkeypatch):
    inbox = tmp_path / "inbox"
    paths = [inbox / "old.json", inbox / "active.json"]
    for path in paths:
        path.write_text(json.dumps({"startedAt": int(time.time() * 1000) - 3_600_000, "id": "gone"}))
        _pin(hub, "audio", f"inbox:{path.name}", path,
             {"recording_id": "gone", "has_transcript": True, "assets": {}})
    paths[0].with_suffix(".m4a").write_bytes(b"late")
    hub.delete_raw(_seed(hub, "gone", "voice"))
    other = _seed(hub, "other", "voice")
    with hub._tx(True) as db:
        db.execute("INSERT INTO voice_capture_aliases VALUES ('gone',?)", (other,))
    original = Path.iterdir
    monkeypatch.setattr(Path, "iterdir", lambda p: iter(paths) if p == inbox else original(p))
    result = compare_capture(hub.data_dir, "voice")
    assert result["sources"]["pending_or_changed"] == 1
    assert result["sources"]["compared"] == 1
    assert result["counts"]["eligible"] == result["counts"]["deleted"] == 1


@pytest.mark.parametrize("mode", ["escape", "revision", "symlink", "digest", "duplicate"])
def test_untrusted_or_stale_chunk_discloses_no_counts(hub, tmp_path, mode):
    _archive(hub, tmp_path, mode)
    result = compare_capture(hub.data_dir, "clipboard")
    assert result["status"] == "comparison_failed" and "counts" not in result


@pytest.mark.parametrize("channel", ["clipboard", "voice"])
def test_receipts_require_prior_tracking_and_live_consent(hub, tmp_path, monkeypatch, channel):
    (tmp_path / "inbox" / "untracked.json").write_bytes(b"{}")
    monkeypatch.setattr(capture_receipts, "_read", _block)
    assert compare_capture(hub.data_dir, channel)["status"] == "no_comparable_source"
    set_builtin_module_config(hub.data_dir, channel, enabled=False)
    assert compare_capture(hub.data_dir, channel)["status"] == "disabled_or_paused"


def test_clipboard_pause_drops_results_and_large_chunks_are_not_read(hub, tmp_path, monkeypatch):
    chunk = _archive(hub, tmp_path)
    read = capture_receipts._read

    def pause(path: Path, *args):
        if path == chunk:
            (hub.data_dir / "privacy_pause.json").write_text('{"paused":true}')
        return read(path, *args)

    monkeypatch.setattr(capture_receipts, "_read", pause)
    with monkeypatch.context() as mp:
        mp.setattr(capture_receipts, "_MAX_CHUNK_BYTES", 10)
        result = compare_capture(hub.data_dir, "clipboard")
        assert result["status"] == "no_comparable_source" and result["sources"]["truncated"] == 1
    result = compare_capture(hub.data_dir, "clipboard")
    assert result["status"] == "disabled_or_paused" and "counts" not in result


def _cloud(hub, number, rid, **fields):
    hub.set_collector_checkpoint(
        "audio", f"icloud:/never-open/secret-{number}.json",
        cursor={"recording_id": rid, **fields},
    )


def test_cloud_history_is_separate_without_inbox_or_cloud_io(hub, tmp_path, monkeypatch, capsys):
    (tmp_path / "inbox").rmdir()
    kept = _seed(hub, "any-route", "voice")
    hub.delete_raw(_seed(hub, "withdrawn-id", "voice"))
    _cloud(hub, 1, "cloud-alias", has_transcript=True)
    _cloud(hub, 2, "CLOUD-alias", has_transcript=True)
    _cloud(hub, 3, "withdrawn-id", has_transcript=True)
    _cloud(hub, 4, "unmatched-id", has_transcript=True)
    _cloud(hub, 5, "empty-id", has_transcript=False)
    _cloud(hub, 6, "pending-id")
    _cloud(hub, 7, "silent-id", skipped="silence_vad")
    _cloud(hub, 8, "other-route", dedup_superseded_by="any-route")
    _cloud(hub, 9, "conflicting", has_transcript=False)
    _cloud(hub, 10, "CONFLICTING", has_transcript=True)
    with hub._tx(True) as db:
        db.execute("INSERT INTO voice_capture_aliases VALUES ('CLOUD-ALIAS',?)", (kept,))
        db.execute("INSERT INTO voice_capture_aliases VALUES ('withdrawn-id',?)", (kept,))
    monkeypatch.setattr(capture_receipts, "_read", _block)
    monkeypatch.setattr(capture_receipts, "sibling_assets", _block)
    monkeypatch.setattr(capture_receipts, "local_file_stat", _block)
    monkeypatch.setattr(cli, "_build_sink_and_checkpoints", _block)
    before = hub.list_collector_checkpoints()
    # The dated inbox still has no comparable source. A separate receipt
    # summary must not turn this into a successful inbox check.
    assert cli.main(["--data-dir", str(hub.data_dir), "audit", "--collector", "voice", "--days", "1"]) == 1
    raw = capsys.readouterr().out
    for hidden in ("never-open", "any-route", "secret-", "pending-id", "cloud-alias", "Synthetic", kept):
        assert hidden not in raw
    report = json.loads(raw)
    assert report["status"] == "no_comparable_source"
    assert report["sources"]["missing_inbox"] == 1 and not report["sources"].get("read_errors")
    assert not report["counts"]["eligible"]
    assert report["cloud_receipts"] == dict(
        checked=10, duplicate=2, invalid=0, conflicts=1, unknown=1, superseded=1,
        silence=1, no_transcript=1, eligible=3, matched=1, deleted=1, unmatched=1, truncated=0,
    )
    assert hub.list_collector_checkpoints() == before


def test_cloud_history_never_uses_receipt_time_as_recording_date(hub, tmp_path):
    f = tmp_path / "inbox" / "also.json"
    now = int(time.time() * 1000)
    f.write_text(json.dumps({"id": "same", "startedAt": now - 8 * 86_400_000}))
    _pin(hub, "audio", "inbox:also.json", f, {"recording_id": "same", "has_transcript": True})
    _cloud(hub, 1, "same", has_transcript=True)
    _seed(hub, "same", "voice")
    with hub._tx(True) as db:
        db.execute("UPDATE collector_checkpoints SET updated_at=1 WHERE source_key GLOB 'icloud:*'")
    old = compare_capture(hub.data_dir, "voice", days=7)
    new = compare_capture(hub.data_dir, "voice", days=9)
    assert old["counts"]["eligible"] == 0 and new["counts"]["eligible"] == 1
    assert old["cloud_receipts"] == new["cloud_receipts"]
    assert old["cloud_receipts"]["matched"] == 1


def test_unusable_cloud_cursors_are_unknown_and_bounded(hub, monkeypatch):
    _cloud(hub, 1, None, has_transcript=True)
    _cloud(hub, 2, "other", has_transcript=1)
    _cloud(hub, 3, "valid", has_transcript=True, skipped="silence_vad")
    _cloud(hub, 4, "different", has_transcript="false")
    _cloud(hub, 5, "oversized", has_transcript=True, unexpected="x" * 100000)
    _cloud(hub, 6, "bad")
    with hub._tx(True) as db:
        db.execute("UPDATE collector_checkpoints SET cursor_json='broken' WHERE source_key LIKE '%-6.json'")
    result = compare_capture(hub.data_dir, "voice")["cloud_receipts"]
    assert result["checked"] == 6 and result["eligible"] == 0
    assert result["invalid"] == 6 and not result["truncated"]
    monkeypatch.setattr(capture_receipts, "_MAX_FILES", 2)
    limited = compare_capture(hub.data_dir, "voice")["cloud_receipts"]
    assert limited["truncated"] == 1 and limited["checked"] == 2


def test_cloud_results_obey_pause_and_never_follow_a_link(hub, tmp_path, monkeypatch):
    _cloud(hub, 1, "sample", has_transcript=True)
    path = tmp_path / "inbox"
    path.rmdir()
    path.symlink_to(tmp_path / "unrelated", target_is_directory=True)
    assert compare_capture(hub.data_dir, "voice")["sources"]["read_errors"] == 1
    with monkeypatch.context() as mp:
        original = capture_receipts._transcripts

        def pause(db):
            (hub.data_dir / "privacy_pause.json").write_text('{"paused":true}')
            return original(db)

        mp.setattr(capture_receipts, "_transcripts", pause)
        report = compare_capture(hub.data_dir, "voice")
        assert report["status"] == "disabled_or_paused" and "cloud_receipts" not in report
    (hub.data_dir / "privacy_pause.json").unlink()
    set_builtin_module_config(hub.data_dir, "voice", enabled=False)
    report = compare_capture(hub.data_dir, "voice")
    assert report["status"] == "disabled_or_paused" and "cloud_receipts" not in report


def test_cloud_history_rejects_non_json_numbers_and_ambiguous_identifiers(hub):
    _cloud(hub, 1, "A\u0000B", has_transcript=True)
    _cloud(hub, 2, "Twin", dedup_superseded_by=" Twin ")
    _cloud(hub, 3, "Sample", has_transcript=True)
    _cloud(hub, 4, "Sample", has_transcript=True)
    _cloud(hub, 5, "Sample", has_transcript=True)
    with hub._tx(True) as db:
        for ix, bad in enumerate([
            '{"recording_id":"x","has_transcript":true,"other":NaN}',
            '{"recording_id":"x","has_transcript":true,"has_transcript":false}',
            '{"recording_id":"x","has_transcript":true,"bad":{"x":1,"x":2}}',
        ], 3):
            db.execute("UPDATE collector_checkpoints SET cursor_json=? WHERE source_key LIKE ?",
                       (bad, f"%-{ix}.json"))
    result = compare_capture(hub.data_dir, "voice")["cloud_receipts"]
    assert result["checked"] == result["invalid"] == 5
    assert result["eligible"] == result["superseded"] == 0


def test_cloud_history_conflict_persists_and_byte_limit_is_reported(hub, monkeypatch):
    _cloud(hub, 1, "a", has_transcript=True)
    _cloud(hub, 2, "A", has_transcript=False)
    _cloud(hub, 3, "a", has_transcript=True)
    result = compare_capture(hub.data_dir, "voice")["cloud_receipts"]
    assert result["duplicate"] == 2 and result["conflicts"] == 1 and not result["eligible"]
    monkeypatch.setattr(capture_receipts.capture_voice_history, "_MAX_BYTES", 1)
    limited = compare_capture(hub.data_dir, "voice")["cloud_receipts"]
    assert limited["truncated"] == 1 and limited["checked"] == limited["matched"] == 0


@pytest.mark.parametrize("reverse", [False, True])
def test_inbox_conflicting_copies_never_certify_a_recording(hub, tmp_path, monkeypatch, reverse):
    inbox = tmp_path / "inbox"
    stamp = int(time.time() * 1000) - 3_600_000
    paths = []
    for name, text in (("one", True), ("two", False), ("three", True)):
        key = "reused"
        path = inbox / f"{name}.json"
        paths.append(path)
        path.write_text(json.dumps({"id": key, "startedAt": stamp}))
        _pin(hub, "audio", f"inbox:{path.name}", path, {
            "recording_id": key, "has_transcript": text, "asr_done": True, "assets": {},
        })
    _seed(hub, "reused", "voice")
    iterate = Path.iterdir
    monkeypatch.setattr(Path, "iterdir", lambda d: iter(paths[::-1] if reverse else paths) if d == inbox else iterate(d))
    result = compare_capture(hub.data_dir, "voice")
    assert result["sources"]["duplicate"] == 2
    assert result["sources"]["identity_conflicts"] == 1
    assert result["counts"]["eligible"] == result["sources"]["no_transcript"] == 0


def test_voice_rejects_duplicate_metadata_keys_and_oversized_cursors(hub, tmp_path):
    stamp = int(time.time() * 1000) - 3_600_000
    for key in ("ambiguous", "oversize"):
        path = tmp_path / "inbox" / f"{key}.json"
        duplicate = '"id":"another",' if key == "ambiguous" else ""
        path.write_text('{' + duplicate + f'"id":"{key}","startedAt":{stamp}' + '}')
        _pin(hub, "audio", f"inbox:{path.name}", path, {
            "recording_id": key, "has_transcript": True, "assets": {},
            "filler": "a" * (100000 if key == "oversize" else 0),
        })
    result = compare_capture(hub.data_dir, "voice")
    assert result["sources"]["read_errors"] == 2
    assert not result["counts"]["eligible"]


def test_cloud_bad_outcome_cannot_confirm_another_observation(hub):
    _cloud(hub, 1, "same", has_transcript="false")
    _cloud(hub, 2, "same", has_transcript=True)
    _cloud(hub, 3, "other", has_transcript=True)
    _cloud(hub, 4, "other", has_transcript=False, skipped="unknown")
    counts = compare_capture(hub.data_dir, "voice")["cloud_receipts"]
    assert counts["checked"] == 4 and counts["invalid"] == 2 and counts["conflicts"] == 2
    assert counts["eligible"] == 0


def test_voice_exact_identifiers_follow_sqlite_nocase(hub):
    _seed(hub, "café", "voice")
    _cloud(hub, 1, "CAFÉ", has_transcript=True)
    _cloud(hub, 2, "café", has_transcript=True)
    counts = compare_capture(hub.data_dir, "voice")["cloud_receipts"]
    assert counts["eligible"] == 2 and counts["matched"] == counts["unmatched"] == 1


def test_voice_withdrawal_survives_cold_rebuild_for_local_and_cloud_receipts(hub, tmp_path):
    for key in ("Mixed-Input", "Mixed-Cloud", "folded", "CAFÉ"):
        hub.delete_raw(_seed(hub, key, "voice"))
    hub.delete_raw(_seed(hub, "wrong-source", "clipboard"))
    shutil.copytree(hub.raw_log.root, tmp_path / "restored" / "raw")
    with closing(HubStore(tmp_path / "restored")) as store:
        assert store.rebuild_from_l0()["indexed_raw_events"] == 0
        stamp = int(time.time() * 1000) - 3_600_000
        for number, key in enumerate(("Mixed-Input", "wrong-source", "FOLDED", "café")):
            path = tmp_path / "inbox" / f"{number}.json"
            path.write_text(json.dumps({"startedAt": stamp, "id": key}))
            _pin(store, "audio", f"inbox:{path.name}", path,
                 {"recording_id": key, "has_transcript": True, "assets": {}})
        _cloud(store, 1, "Mixed-Cloud", has_transcript=True)
        _cloud(store, 2, "wrong-source", has_transcript=True)
        _cloud(store, 3, "FOLDED", has_transcript=True)
        _cloud(store, 4, "café", has_transcript=True)
        before = store.list_collector_checkpoints()
        result = compare_capture(store.data_dir, "voice")
        for counts in (result["counts"], result["cloud_receipts"]):
            assert counts["deleted"] == counts["unmatched"] == 2
            assert counts["eligible"] == 4 and counts["matched"] == 0
        assert store.list_collector_checkpoints() == before and not store.list_raw()
