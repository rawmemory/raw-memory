"""Receipt audits only read tracked metadata. No sync, ASR or vault calls."""
from __future__ import annotations

import hashlib
import json
import time
from contextlib import closing
from pathlib import Path

import pytest

from context_collectors import capture_receipts, cli, clipcontext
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
