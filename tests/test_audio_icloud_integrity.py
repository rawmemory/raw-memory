"""Transport identity, residency and privacy checks for REC-61 / REC-87 / REC-219."""

from __future__ import annotations

import datetime
import hashlib
import json
from pathlib import Path

import pytest

from context_collectors.audio import AudioCollector, AudioPaths
from context_collectors.runtime import DirectHubSink, HubCheckpointStore
from context_hub.store import HubStore

SEGMENT = "aaaaaaa1-5e6f-4789-a000-000000000001"
T0 = 1796950000000


def _sidecar(directory, stem="a", **fields):
    directory.mkdir(parents=True, exist_ok=True)
    p = directory / f"{stem}.json"
    p.write_text(
        json.dumps(
            {
                "id": SEGMENT,
                "startedAt": T0,
                "endedAt": T0 + 60000,
                "sourceDevice": "iphone",
                "transcript": "review the amber garden",
                **fields,
            }
        )
    )
    return p


def _rig(tmp_path):
    root = tmp_path / "Recordings"
    paths = AudioPaths(inbox_dir=tmp_path / "inbox", icloud_recordings_dirs=[root])
    store = HubStore(tmp_path / "store")
    return (
        root / datetime.date.today().isoformat(),
        AudioCollector(paths, asr_mode="existing_only"),
        DirectHubSink(store),
        HubCheckpointStore(store),
    )


def _voices(sink):
    with sink.store._tx() as db:
        return [
            dict(r)
            for r in db.execute(
                "SELECT id,source_id,body_text,privacy_tier,event_json FROM raw_events WHERE source='voice' AND deleted=0"
            )
        ]


def test_icloud_dataless_normal_filenames_skipped_before_read(tmp_path, monkeypatch):
    day, collector, sink, cp = _rig(tmp_path)
    sidecar = _sidecar(day)
    audio = day / "a.m4a"
    audio.write_bytes(b"synthetic")
    (day / ".evicted.json.icloud").write_bytes(b"stub")
    original = Path.stat

    class Dataless:
        st_flags = 0x40000060

        def __init__(self, info):
            self.info = info

        def __getattr__(self, name):
            return getattr(self.info, name)

    def stat(path, **kwargs):
        value = original(path, **kwargs)
        return Dataless(value) if path in (sidecar, audio) else value

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", stat)
        summary = collector.doctor()["icloud_recordings"][0]
        assert summary["metadata_pending_download"] == 2
        assert summary["audio_pending_download"] == 1
        result = collector.sync(sink, cp)
        assert result.status == "degraded" and "waiting for iCloud metadata" in result.message
        assert result.created == 0 and "icloud_pending_download=2" in result.message
        assert not cp.get_all("audio")
    recovered = collector.sync(sink, cp)
    assert recovered.created == 1 and recovered.status == "ok"


def test_icloud_same_segment_via_companion_not_reimported_or_declassified(tmp_path):
    day, collector, sink, cp = _rig(tmp_path)
    _sidecar(tmp_path / "inbox", id=SEGMENT.upper(), privacyTier="local_only")
    assert collector.sync(sink, cp).created == 1
    first = _voices(sink)[0]
    _sidecar(day, transcript="another ASR rendering")
    assert collector.sync(sink, cp).created == 0
    assert _voices(sink) == [first]
    assert first["privacy_tier"] == "local_only"


def test_privacy_only_revision_overrides_unchanged_hash_and_cannot_be_relaxed_by_reimport(tmp_path):
    day, collector, sink, cp = _rig(tmp_path)
    _sidecar(day)
    assert collector.sync(sink, cp).created == 1
    _sidecar(day, privacyTier="local_only")
    collector.sync(sink, cp)
    assert _voices(sink)[0]["privacy_tier"] == "local_only"
    _sidecar(day, transcript="later transcript", privacyTier="shareable")
    collector.sync(sink, cp)
    assert _voices(sink)[0]["privacy_tier"] == "local_only"


def test_late_private_overlap_tightens_previous_capture(tmp_path):
    day, collector, sink, cp = _rig(tmp_path)
    _sidecar(day)
    assert collector.sync(sink, cp).created == 1
    _sidecar(day, "b", id="b", sourceDevice="watch", privacyTier="local_only")
    collector.sync(sink, cp)
    assert [v["privacy_tier"] for v in _voices(sink)] == ["local_only"]


def test_metadata_checkpoint_does_not_hide_late_text_or_partial_audio(tmp_path):
    day, collector, sink, cp = _rig(tmp_path)
    sidecar = _sidecar(day, transcript=None, speechRatio=0.01)
    assert collector.sync(sink, cp).created == 0
    sidecar.with_suffix(".txt").write_text("an authorized correction after a silent detector")
    assert collector.sync(sink, cp).created == 1
    payload = b"complete-asset"
    _sidecar(day, "b", id="b", sha256=hashlib.sha256(payload).hexdigest(), byteCount=len(payload))
    (day / "b.m4a").write_bytes(b"partial")
    assert collector.sync(sink, cp).created == 0
    (day / "b.m4a").write_bytes(b"x" * len(payload))
    assert collector.sync(sink, cp).created == 0
    (day / "b.m4a").write_bytes(payload)
    assert collector.sync(sink, cp).created == 1


def test_failed_emit_preserves_retry_for_both_transports(tmp_path, monkeypatch):
    day, collector, sink, cp = _rig(tmp_path)
    _sidecar(tmp_path / "inbox")
    _sidecar(day, "b", id="b")
    _sidecar(day, "c", id="c", sourceDevice="watch")

    def fail(*args):
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(sink, "emit_batch", fail)
        with pytest.raises(OSError):
            collector.sync(sink, cp)
    assert cp.get_all("audio") == {}
    assert collector.sync(sink, cp).created == 2
    assert collector.sync(sink, cp).created == 0


def test_workbench_audio_upload_creates_a_real_retryable_private_receipt(tmp_path, monkeypatch):
    import base64

    from fastapi.testclient import TestClient

    from context_collectors.audio import ASRResult
    from context_eval.workbench import create_workbench_app

    monkeypatch.delenv("CONTEXT_AUDIO_INBOX_DIR", raising=False)
    monkeypatch.setattr(AudioCollector, "_get_transcriber", lambda _: None)
    app = create_workbench_app(tmp_path)
    client = TestClient(app)
    body = {
        "filename": "sample.wav",
        "privacy_tier": "local_only",
        "content_b64": base64.b64encode(b"mock audio").decode(),
    }
    res = client.post("/api/channels/voice/upload", json=body)
    assert res.status_code == 200
    assert "skipped_no_asr=1" in res.json()["report"]["message"]
    (receipt,) = (tmp_path / "inbox" / "audio").glob("*.json")
    assert json.loads(receipt.read_text())["privacyTier"] == "local_only"

    class Offline:
        engine_name = "test-stub"

        def transcribe_file(self, path):
            assert path.read_bytes() == b"mock audio"
            return ASRResult(text="tomorrow we meet in the garden", audio_seconds=4)

    monkeypatch.setattr(AudioCollector, "_get_transcriber", lambda _: Offline())
    res = client.post("/api/channels/voice/upload", json={**body, "privacy_tier": "shareable"})
    assert res.json()["report"]["created"] == 1
    store = HubStore(tmp_path)
    voices = _voices(DirectHubSink(store))
    assert len(voices) == 1 and voices[0]["privacy_tier"] == "local_only"
    assert json.loads(voices[0]["event_json"])["context"]["duration_seconds"] == 4
    assert client.post("/api/channels/voice/upload", json=body).json()["report"]["created"] == 0
    store.close()


def test_short_overlap_cannot_discard_longer_unique_audio():
    from context_collectors.audio.collector import deduplicate_overlapping_device_segments

    captures = [
        dict(
            recording_id="a",
            t_start=T0,
            t_end=T0 + 60_000,
            score=11000,
            source_device="apple_watch",
        ),
        dict(recording_id="b", t_start=T0, t_end=T0 + 600_000, score=90, source_device="iphone"),
    ]
    winners, _, _ = deduplicate_overlapping_device_segments(captures)
    assert {w["recording_id"] for w in winners} == {"a", "b"}


@pytest.mark.parametrize(
    "bad_mark", [{"offsetSeconds": True}, {"offset": -1}, {"offsetSeconds": 62.0}, {"data": 1}]
)
def test_invalid_marker_does_not_bypass_silence_filter(tmp_path, bad_mark):
    day, collector, sink, cp = _rig(tmp_path)
    _sidecar(day, transcript=None, speechRatio=0.01, markers=[bad_mark])
    result = collector.sync(sink, cp)
    assert result.created == 0 and "silence_skipped=1" in str(result)


@pytest.mark.parametrize("replayed", [SEGMENT.lower(), SEGMENT.upper()])
def test_mixed_case_recording_has_one_identity_across_transports(tmp_path, replayed):
    day, collector, sink, cp = _rig(tmp_path)
    mixed = "A" + SEGMENT[1:]
    _sidecar(tmp_path / "inbox", id=mixed, privacyTier="local_only")
    assert collector.sync(sink, cp).created == 1
    (first,) = _voices(sink)
    _sidecar(day, id=replayed, transcript="different transcription")
    assert collector.sync(sink, cp).created == 0
    assert _voices(sink) == [first]
    assert sink.store.delete_raw_by_source("voice", "record-for-agent/icloud-drive", replayed)[
        "deleted"
    ]
    assert not _voices(sink)
    _sidecar(day, id=SEGMENT.swapcase(), transcript="retry once more")
    collector.sync(sink, cp)
    assert not _voices(sink)


def test_mixed_case_tombstone_blocks_replay_even_if_dates_change(tmp_path):
    day, collector, sink, cp = _rig(tmp_path)
    _sidecar(day, id="A" + SEGMENT[1:])
    assert collector.sync(sink, cp).created == 1
    sink.store.delete_raw(_voices(sink)[0]["id"])
    _sidecar(day, startedAt=T0 + 120000, endedAt=T0 + 180000)
    collector.sync(sink, cp)
    assert not _voices(sink)


def test_withdrawal_by_other_transport_applies_to_same_recording_only(tmp_path):
    day, collector, sink, cp = _rig(tmp_path)
    _sidecar(day)
    _sidecar(day, "b", id="unrelated")
    assert collector.sync(sink, cp).created == 2
    assert not sink.store.delete_raw_by_source("voice", "unrelated", SEGMENT)["deleted"]
    assert sink.store.delete_raw_by_source("voice", "record-for-agent/library", SEGMENT)["deleted"]
    assert [r["source_id"] for r in _voices(sink)] == ["unrelated"]


def test_legacy_case_duplicates_are_withdrawn_together(tmp_path):
    day, collector, sink, cp = _rig(tmp_path)
    _sidecar(day, id=SEGMENT)
    _sidecar(day, "b", id="legacy-copy")
    assert collector.sync(sink, cp).created == 2
    ids = [v["id"] for v in _voices(sink)]
    with sink.store._tx(True) as db:
        db.execute(
            """UPDATE raw_events SET source_id=?, event_json=json_set(event_json, '$.provenance.source_id', ?)
               WHERE source='voice' AND source_id='legacy-copy'""",
            (SEGMENT.upper(), SEGMENT.upper()),
        )
    for key in ids:
        sink.store.remember_from_agent(
            title="Synthetic review",
            body="review the amber garden",
            kind="fact",
            evidence_ids=[key],
        )
    assert sink.store.list_memories(agent=True)
    assert sink.store.delete_raw_by_source("voice", "record-for-agent/library", SEGMENT)["deleted"]
    assert not _voices(sink) and not sink.store.list_memories(agent=True)
    assert not sink.store.delete_raw_by_source("voice", "record-for-agent/library", SEGMENT)[
        "deleted"
    ]


def test_icloud_bounded_newest_first_auto_download_and_checkpoint_skip(tmp_path, monkeypatch):
    """Recent dataless iCloud recordings trigger bounded newest-first downloads without re-fetching old or done files."""
    import datetime

    root = tmp_path / "Recordings"
    today = datetime.date.today()
    day_new = root / today.isoformat()
    day_prev = root / (today - datetime.timedelta(days=1)).isoformat()
    day_old = root / (today - datetime.timedelta(days=30)).isoformat()

    # 2 segments today, 1 yesterday (already done in checkpoint), 1 from 30 days ago (outside 7d window)
    new_s1 = _sidecar(day_new, "10-00-00_001_new1", id="new-1", transcript="")
    new_a1 = day_new / "10-00-00_001_new1.m4a"
    new_a1.write_bytes(b"new1-audio")
    new_s2 = _sidecar(day_new, "11-00-00_002_new2", id="new-2", transcript="")
    new_a2 = day_new / "11-00-00_002_new2.m4a"
    new_a2.write_bytes(b"new2-audio")

    done_s = _sidecar(day_prev, "09-00-00_001_done", id="done-1", transcript="")
    done_a = day_prev / "09-00-00_001_done.m4a"
    done_a.write_bytes(b"done-audio")

    old_s = _sidecar(day_old, "08-00-00_001_old", id="old-1", transcript="")
    old_a = day_old / "08-00-00_001_old.m4a"
    old_a.write_bytes(b"old-audio")

    store = HubStore(tmp_path / "store")
    sink = DirectHubSink(store)
    cp = HubCheckpointStore(store)
    # Mark yesterday's segment as already transcribed in checkpoints (simulate later iCloud eviction)
    cp.put(
        "audio",
        f"icloud:{root}/{day_prev.name}/{done_s.name}",
        inode=1,
        file_size=10,
        mtime_ns=1,
        cursor={"recording_id": "done-1", "has_transcript": True, "assets": {}},
    )

    dataless_set = {new_s1, new_a1, new_s2, new_a2, done_s, done_a, old_s, old_a}
    original_stat = Path.stat

    class Dataless:
        st_flags = 0x40000060

        def __init__(self, info):
            self.info = info

        def __getattr__(self, name):
            return getattr(self.info, name)

    def fake_stat(path, **kwargs):
        val = original_stat(path, **kwargs)
        return Dataless(val) if path in dataless_set else val

    requested_batches: list[list[Path]] = []

    def fake_requester(paths: list[Path], base_root: Path) -> int:
        assert base_root == root
        requested_batches.append(list(paths))
        return len(paths)

    collector = AudioCollector(
        AudioPaths(inbox_dir=tmp_path / "inbox", icloud_recordings_dirs=[root]),
        asr_mode="existing_only",
        auto_download_icloud=True,
        icloud_auto_download_days=7,
        max_icloud_downloads_per_sync=1,
        download_requester=fake_requester,
    )

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", fake_stat)
        # doctor() MUST remain strictly non-materializing
        _ = collector.doctor()
        assert requested_batches == []

        # sync() requests newest 1 segment pair (11-00-00_002_new2) only, skipping 30d-old and already-done segments
        report = collector.sync(sink, cp)
        assert report.status == "degraded"
        assert "icloud_downloads_requested=2" in report.message
        assert len(requested_batches) == 1
        assert set(requested_batches[0]) == {new_s2, new_a2}

        # Confirm done_s/done_a and old_s/old_a are NEVER requested even with a higher cap
        requested_batches.clear()
        collector_wide = AudioCollector(
            AudioPaths(inbox_dir=tmp_path / "inbox", icloud_recordings_dirs=[root]),
            asr_mode="existing_only",
            auto_download_icloud=True,
            icloud_auto_download_days=7,
            max_icloud_downloads_per_sync=10,
            download_requester=fake_requester,
        )
        collector_wide.sync(sink, cp)
        assert len(requested_batches) == 1
        assert set(requested_batches[0]) == {new_s2, new_a2, new_s1, new_a1}


def test_icloud_local_metadata_waiting_on_dataless_audio_reports_degraded(tmp_path, monkeypatch):
    """When local sidecar has no transcript and its sibling audio is still dataless, status must be degraded (not ok)."""
    day, collector, sink, cp = _rig(tmp_path)
    _sidecar(day, "a", transcript="", speechRatio=0.25)
    audio = day / "a.m4a"
    audio.write_bytes(b"synthetic-audio")

    original_stat = Path.stat

    class Dataless:
        st_flags = 0x40000060

        def __init__(self, info):
            self.info = info

        def __getattr__(self, name):
            return getattr(self.info, name)

    def fake_stat(path, **kwargs):
        val = original_stat(path, **kwargs)
        return Dataless(val) if path == audio else val

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", fake_stat)
        res = collector.sync(sink, cp)
        assert res.created == 0
        assert res.status == "degraded"
        assert "waiting for iCloud audio" in res.message
        assert "icloud_audio_waiting=1" in res.message


def test_request_icloud_downloads_rejects_symlinks_and_outside_paths(tmp_path, monkeypatch):
    """request_icloud_downloads must only pass verified non-symlink root/<day>/<file> paths to brctl."""
    import subprocess

    from context_collectors.audio.icloud import request_icloud_downloads

    root = tmp_path / "Recordings"
    day = root / "2026-12-18"
    day.mkdir(parents=True)
    outside = tmp_path / "secret.txt"
    outside.write_text("do-not-touch")

    good = day / "ok.m4a"
    good.write_bytes(b"audio")
    sym_file = day / "sym.m4a"
    sym_file.symlink_to(outside)

    sym_day = root / "2026-12-17"
    real_other = tmp_path / "other_day"
    real_other.mkdir()
    (real_other / "evil.m4a").write_bytes(b"audio")
    sym_day.symlink_to(real_other)

    seen_cmds: list[list[str]] = []

    def _fake_run(cmd, **_kwargs):
        seen_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("context_collectors.audio.icloud.shutil.which", lambda _: "/usr/bin/brctl")
    monkeypatch.setattr("context_collectors.audio.icloud.subprocess.run", _fake_run)

    cnt = request_icloud_downloads(
        [
            good,
            sym_file,
            outside,
            root / ".." / "secret.txt",
            sym_day / "evil.m4a",
            root / "top.m4a",
        ],
        root,
    )
    assert cnt == 1
    assert seen_cmds == [["/usr/bin/brctl", "download", "--", str(good.resolve())]]

    # Batch failure falls back per-path so one vanished file does not stall siblings
    good2 = day / "ok2.m4a"
    good2.write_bytes(b"audio2")
    seen_cmds.clear()

    def _flaky_run(cmd, **_kwargs):
        seen_cmds.append(list(cmd))
        # Fail batch (>1 paths) and fail good, succeed good2
        targets = cmd[3:]
        if len(targets) > 1 or targets[0].endswith("ok.m4a"):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="transient")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("context_collectors.audio.icloud.subprocess.run", _flaky_run)
    cnt2 = request_icloud_downloads([good, good2], root)
    assert cnt2 == 1
    assert len(seen_cmds) == 3 and seen_cmds[0][:3] == ["/usr/bin/brctl", "download", "--"]


def test_icloud_evicted_done_audio_malformed_ts_empty_txt_and_non_date_folders(tmp_path, monkeypatch):
    """Guard review findings: evicted done/ASR-silent audio stays ok & unrequested; malformed ts, empty txt & archive/ safe."""
    import datetime

    from context_eval.workbench_channels_vault import _humanize_warehouse_alert

    root = tmp_path / "Recordings"
    today = datetime.date.today()
    day_today = root / today.isoformat()
    archive = root / "archive"  # non-YYYY-MM-DD folder sorting after digits alphabetically

    # 1. Already transcribed segment whose .m4a was later evicted by macOS
    done_s = _sidecar(day_today, "09-00-00_001_done", id="done-1", transcript="", speechRatio=0.3)
    done_a = day_today / "09-00-00_001_done.m4a"
    done_a.write_bytes(b"evicted-done")

    # 2. Already ASR-silent segment (has_transcript=False) whose .m4a was later evicted
    silent_s = _sidecar(day_today, "09-10-00_002_sil", id="sil-1", transcript="", speechRatio=0.2)
    silent_a = day_today / "09-10-00_002_sil.m4a"
    silent_a.write_bytes(b"evicted-silent")

    # 3. Local sidecar with malformed timestamp + dataless audio -> must not crash sync
    bad_ts_s = _sidecar(day_today, "09-20-00_003_bad", id="bad-1", transcript="", startedAt="not-a-date", speechRatio=0.3)
    bad_ts_a = day_today / "09-20-00_003_bad.m4a"
    bad_ts_a.write_bytes(b"bad-ts-audio")

    # 4. Local sidecar with whitespace-only .txt sibling + dataless audio -> MUST still request audio
    empty_txt_s = _sidecar(day_today, "09-30-00_004_etxt", id="etxt-1", transcript="", speechRatio=0.3)
    (day_today / "09-30-00_004_etxt.txt").write_text("   \n\t ", encoding="utf-8")
    empty_txt_a = day_today / "09-30-00_004_etxt.m4a"
    empty_txt_a.write_bytes(b"etxt-audio")

    # 5. Non-date folder archive/ must be excluded by max_day_age_days=7
    arch_s = _sidecar(archive, "99-00-00_001_arch", id="arch-1", transcript="")
    arch_a = archive / "99-00-00_001_arch.m4a"
    arch_a.write_bytes(b"arch-audio")

    store = HubStore(tmp_path / "store")
    sink = DirectHubSink(store)
    cp = HubCheckpointStore(store)
    for meta_p, rec_id, has_tr in ((done_s, "done-1", True), (silent_s, "sil-1", False)):
        st = meta_p.stat()
        cp.put(
            "audio",
            f"icloud:{root}/{day_today.name}/{meta_p.name}",
            inode=st.st_ino,
            file_size=st.st_size,
            mtime_ns=st.st_mtime_ns,
            cursor={"recording_id": rec_id, "has_transcript": has_tr, "assets": {".m4a": [1, 1, 1]}},
        )

    dataless_set = {done_a, silent_a, bad_ts_a, empty_txt_a, arch_s, arch_a}
    original_stat = Path.stat

    class Dataless:
        st_flags = 0x40000060

        def __init__(self, info):
            self.info = info

        def __getattr__(self, name):
            return getattr(self.info, name)

    def fake_stat(path, **kwargs):
        val = original_stat(path, **kwargs)
        return Dataless(val) if path in dataless_set else val

    requested: list[Path] = []
    collector = AudioCollector(
        AudioPaths(inbox_dir=tmp_path / "inbox", icloud_recordings_dirs=[root]),
        asr_mode="existing_only",
        auto_download_icloud=True,
        icloud_auto_download_days=7,
        max_icloud_downloads_per_sync=10,
        download_requester=lambda paths, _: (requested.extend(paths), len(paths))[1],
    )

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", fake_stat)
        res = collector.sync(sink, cp)
        # Only empty_txt_a and bad_ts_a requested; done_a, silent_a, and archive/* excluded
        assert set(requested) == {empty_txt_a, bad_ts_a}
        # Only empty_txt_s is waiting on audio (bad_ts_s fails validation cleanly, done/silent are unchanged)
        assert res.status == "degraded"
        assert "icloud_audio_waiting=1" in res.message

        # Remove empty_txt & bad_ts -> evicted done & ASR-silent segments MUST report status="ok"
        for p in (empty_txt_s, empty_txt_a, bad_ts_s, bad_ts_a, day_today / "09-30-00_004_etxt.txt"):
            p.unlink()
        requested.clear()
        res_ok = collector.sync(sink, cp)
        assert requested == []
        assert res_ok.status == "ok"
        assert "icloud_audio_waiting=" not in res_ok.message

    # Alert humanizer prioritizes icloud_audio_waiting over earlier icloud_audio_pending
    lbl, msg = _humanize_warehouse_alert(
        "voice",
        "同步异常",
        "Audio waiting for iCloud audio (sensevoice-small): created=0, icloud_pending_download=500, icloud_audio_pending=501, icloud_audio_waiting=2",
    )
    assert lbl == "待下载" and "2" in msg and "501" not in msg and "音频" in msg


def test_icloud_historical_evicted_stubs_stay_ok_and_skip_download_scan(tmp_path, monkeypatch):
    """Task 3: Historical (>recent_window_days) stubs & evicted audio MUST NOT degrade audio collector."""
    from context_collectors.audio.icloud import recording_inventory

    root = tmp_path / "Recordings"
    today = datetime.date.today()
    day_old = root / (today - datetime.timedelta(days=20)).isoformat()
    day_archive = root / "archive"

    # 1. Historical dataless metadata + audio
    hist_meta = _sidecar(day_old, "08-00-00_001_hist", id="hist-1", transcript="")
    hist_audio = day_old / "08-00-00_001_hist.m4a"
    hist_audio.write_bytes(b"hist-audio-1")
    # 2. Historical local sidecar (no transcript) with evicted dataless audio
    _sidecar(day_old, "08-10-00_002_hist_local", id="hist-2", transcript="", speechRatio=0.35)
    hist_audio2 = day_old / "08-10-00_002_hist_local.m4a"
    hist_audio2.write_bytes(b"hist-audio-2")
    # 3. Non-date folder
    arch_meta = _sidecar(day_archive, "01-00-00_arch", id="arch-1", transcript="")

    dataless_set = {hist_meta, hist_audio, hist_audio2, arch_meta}
    orig_stat = Path.stat

    class Dataless:
        st_flags = 0x40000060

        def __init__(self, info):
            self.info = info

        def __getattr__(self, name):
            return getattr(self.info, name)

    def fake_stat(path, **kwargs):
        val = orig_stat(path, **kwargs)
        return Dataless(val) if path in dataless_set else val

    download_calls: list[list[Path]] = []
    store = HubStore(tmp_path / "store")
    sink = DirectHubSink(store)
    cp = HubCheckpointStore(store)
    collector = AudioCollector(
        AudioPaths(inbox_dir=tmp_path / "inbox", icloud_recordings_dirs=[root]),
        asr_mode="existing_only",
        auto_download_icloud=True,
        icloud_auto_download_days=7,
        download_requester=lambda paths, _: (download_calls.append(list(paths)), len(paths))[1],
    )

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", fake_stat)
        # Verify recording_inventory recent_window_days=None vs <=0 vs >0
        _, inv_all = recording_inventory(root, recent_window_days=None, today=today)
        assert inv_all["recent_pending_download"] == 2
        assert inv_all["historical_pending_download"] == 1  # archive/ is non-date

        _, inv_zero = recording_inventory(root, recent_window_days=0, today=today)
        assert inv_zero["recent_pending_download"] == 0
        assert inv_zero["historical_pending_download"] == 3

        # Collector sync with ONLY historical stubs MUST stay status="ok" and NOT call download requester
        res = collector.sync(sink, cp)
        assert res.status == "ok"
        assert "Audio synced" in res.message
        assert "icloud_historical_pending=3" in res.message
        assert "icloud_pending_download=" not in res.message
        assert "icloud_audio_waiting=" not in res.message
        assert res.watermark is not None and "icloud_wait_state=" not in res.watermark
        assert download_calls == []


def test_icloud_terminal_checkpoint_evicted_audio_survives_sidecar_stat_drift(tmp_path, monkeypatch):
    """Task 3: Already-checkpointed segment with evicted audio stays ok even if sidecar stat drifts."""
    root = tmp_path / "Recordings"
    today = datetime.date.today()
    day_today = root / today.isoformat()

    sidecar = _sidecar(day_today, "10-00-00_001_done", id="done-drift-1", transcript="", speechRatio=0.4)
    audio = day_today / "10-00-00_001_done.m4a"
    audio.write_bytes(b"already-ingested")

    store = HubStore(tmp_path / "store")
    sink = DirectHubSink(store)
    cp = HubCheckpointStore(store)
    # Seed terminal checkpoint with a DIFFERENT inode/size/mtime (simulating iCloud sidecar resync drift)
    cp.put(
        "audio",
        f"icloud:{root}/{day_today.name}/{sidecar.name}",
        inode=999999999,
        file_size=12,
        mtime_ns=12345,
        cursor={"recording_id": "done-drift-1", "has_transcript": True, "assets": {".m4a": [1, 1, 1]}},
    )

    orig_stat = Path.stat

    class Dataless:
        st_flags = 0x40000060

        def __init__(self, info):
            self.info = info

        def __getattr__(self, name):
            return getattr(self.info, name)

    def fake_stat(path, **kwargs):
        val = orig_stat(path, **kwargs)
        return Dataless(val) if path == audio else val

    dl_calls: list[list[Path]] = []
    collector = AudioCollector(
        AudioPaths(inbox_dir=tmp_path / "inbox", icloud_recordings_dirs=[root]),
        asr_mode="existing_only",
        auto_download_icloud=True,
        icloud_auto_download_days=7,
        download_requester=lambda paths, _: (dl_calls.append(list(paths)), len(paths))[1],
    )

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", fake_stat)
        res = collector.sync(sink, cp)
        assert res.status == "ok"
        assert "icloud_audio_waiting=" not in res.message
        assert "icloud_pending_download=" not in res.message
        assert dl_calls == []




