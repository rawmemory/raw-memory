"""Wave 3W-4 regression & adversarial tests for P1-2 (Audio ASR resilience), P1-3 (Cloud sync security), and P2-2 (Model download hygiene)."""

from __future__ import annotations

import gc
import hashlib
import http.server
import io
import json
import shutil
import socket
import sqlite3
import subprocess
import threading
import urllib.request
import wave
import weakref
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from context_collectors.audio import (
    ASRResult,
    ASRSpan,
    AudioCollector,
    AudioPaths,
    GoogleDriveAudioTransport,
    SenseVoiceASR,
    WebDAVAudioTransport,
    pack_audio_packet,
)
from context_collectors.audio import asr as asr_mod
from context_collectors.audio import cloud_sync as cloud_sync_mod
from context_collectors.runtime import (
    DirectHubSink,
    HubCheckpointStore,
    StandaloneCheckpointStore,
    run_collector,
)
from context_hub.store import HubStore


def _synthetic_token(prefix: str = "tok", suffix: str = "sample") -> str:
    return "-".join([prefix, "wave3w", suffix])


class _SwitchableTranscriber:
    engine_name = "sensevoice-stub"

    def __init__(self, responses: dict[str, ASRResult | Exception] | None = None):
        self.responses: dict[str, ASRResult | Exception] = dict(responses or {})
        self.calls: list[str] = []
        self.idle_unload_calls: list[float] = []
        self.unloaded = False

    def transcribe_file(self, audio_path: Path) -> ASRResult:
        self.calls.append(audio_path.name)
        resp = self.responses.get(audio_path.name)
        if isinstance(resp, Exception):
            raise resp
        if isinstance(resp, ASRResult):
            return resp
        return ASRResult(text="", spans=[], engine=self.engine_name, audio_seconds=60.0)

    def unload_idle_models(self, idle_s: float = 900.0) -> bool:
        self.idle_unload_calls.append(float(idle_s))
        self.unloaded = True
        return True


def _write_segment_pair(
    folder: Path,
    seg_id: str,
    *,
    payload: bytes | None = None,
    transcript: str = "",
    started_at: int = 1_796_970_000_000,
    ended_at: int = 1_796_970_060_000,
    source_device: str = "iphone",
    extra_meta: dict[str, Any] | None = None,
) -> tuple[Path, Path]:
    folder.mkdir(parents=True, exist_ok=True)
    audio_bytes = payload if payload is not None else f"audio-payload-{seg_id}".encode()
    audio_path = folder / f"{seg_id}.m4a"
    audio_path.write_bytes(audio_bytes)
    meta: dict[str, Any] = {
        "id": seg_id,
        "sessionID": f"sess-{seg_id}",
        "sequence": 1,
        "startedAt": started_at,
        "endedAt": ended_at,
        "sourceDevice": source_device,
        "fileName": audio_path.name,
        "sha256": hashlib.sha256(audio_bytes).hexdigest(),
        "byteCount": len(audio_bytes),
        "timeZoneIdentifier": "Asia/Shanghai",
    }
    if transcript:
        meta["transcript"] = transcript
    if extra_meta:
        meta.update(extra_meta)
    meta_path = folder / f"{seg_id}.json"
    meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return meta_path, audio_path


# ---------------------------------------------------------------------------
# P1-2: ASR Failure Exponential Backoff, Terminal Skip & File-Change Recovery
# ---------------------------------------------------------------------------


def test_inbox_corrupt_audio_exponential_backoff_terminal_skip_and_file_change_reset(
    tmp_path: Path,
) -> None:
    with closing(HubStore(tmp_path / "hub")) as store:
        sink, cps = DirectHubSink(store), HubCheckpointStore(store)
        inbox = tmp_path / "inbox"
        meta, audio = _write_segment_pair(inbox, "corrupt-1", payload=b"corrupt-audio-v1")

        now = [1000.0]
        asr = _SwitchableTranscriber({audio.name: RuntimeError("afconvert exit 1 /secret/path")})
        col = AudioCollector(
            AudioPaths(inbox_dir=inbox),
            transcriber=asr,
            time_fn=lambda: now[0],
        )
        retry_key = "asr-retry:inbox:corrupt-1.json"

        # Fail #1 (t=1000): recorded immediately; immediate next-tick retry permitted (0s extra delay)
        r1 = run_collector(col, sink, cps)
        assert r1.skipped_errors == 1 and len(asr.calls) == 1
        assert cps.get("audio", "inbox:corrupt-1.json") is None
        cp1 = cps.get("audio", retry_key)["cursor"]
        assert cp1["asr_fail_count"] == 1
        assert cp1["asr_last_error"] == "RuntimeError"
        assert "/secret/path" not in json.dumps(cp1)
        assert cp1["asr_terminal_skip"] is False
        assert cp1["asr_next_retry_at"] == pytest.approx(1000.0)

        # Fail #2 (t=1060): backs off 5 minutes (300s -> next retry at 1360)
        now[0] = 1060.0
        r2 = run_collector(col, sink, cps)
        assert r2.skipped_errors == 1 and len(asr.calls) == 2
        cp2 = cps.get("audio", retry_key)["cursor"]
        assert cp2["asr_fail_count"] == 2
        assert cp2["asr_next_retry_at"] == pytest.approx(1360.0)

        # Watch ticks during 5m cooldown NEVER invoke transcriber again
        for tick in (1120.0, 1200.0, 1359.0):
            now[0] = tick
            r_skip = run_collector(col, sink, cps)
            assert r_skip.skipped_errors == 0
            assert "asr_backoff_skipped=1" in r_skip.message
        assert len(asr.calls) == 2

        # Fail #3 (t=1360): backs off 30 minutes (1800s -> next retry at 3160)
        now[0] = 1360.0
        assert run_collector(col, sink, cps).skipped_errors == 1
        assert len(asr.calls) == 3
        assert cps.get("audio", retry_key)["cursor"]["asr_next_retry_at"] == pytest.approx(3160.0)

        now[0] = 2500.0
        assert "asr_backoff_skipped=1" in run_collector(col, sink, cps).message
        assert len(asr.calls) == 3

        # Fail #4 (t=3160): backs off 2 hours (7200s -> next retry at 10360)
        now[0] = 3160.0
        assert run_collector(col, sink, cps).skipped_errors == 1
        assert len(asr.calls) == 4
        assert cps.get("audio", retry_key)["cursor"]["asr_next_retry_at"] == pytest.approx(10360.0)

        now[0] = 8000.0
        assert "asr_backoff_skipped=1" in run_collector(col, sink, cps).message
        assert len(asr.calls) == 4

        # Fail #5 (t=10360): reaches terminal skip
        now[0] = 10360.0
        assert run_collector(col, sink, cps).skipped_errors == 1
        assert len(asr.calls) == 5
        cp5 = cps.get("audio", retry_key)["cursor"]
        assert cp5["asr_fail_count"] == 5
        assert cp5["asr_terminal_skip"] is True
        assert cp5["asr_next_retry_at"] is None

        # Even 7 days later, unchanged corrupt file stays terminally skipped
        now[0] = 10360.0 + 7 * 86400.0
        r_term = run_collector(col, sink, cps)
        assert r_term.skipped_errors == 0
        assert "asr_terminal_skipped=1" in r_term.message
        assert len(asr.calls) == 5

        # Replacing audio file (new size/mtime + updated receipt) resets failure backoff immediately
        new_payload = b"repaired-valid-audio-bytes-v2"
        _write_segment_pair(inbox, "corrupt-1", payload=new_payload)
        assert meta.is_file()
        asr.responses[audio.name] = ASRResult(
            text="修复后的录音成功转写。",
            spans=[ASRSpan(start=0.0, end=2.0, text="修复后的录音成功转写。")],
            engine="sensevoice-stub",
            locale="zh",
            audio_seconds=60.0,
            speech_seconds=2.0,
        )
        r_ok = run_collector(col, sink, cps)
        assert r_ok.created == 1 and r_ok.skipped_errors == 0
        assert len(asr.calls) == 6
        assert cps.get("audio", retry_key)["cursor"]["asr_fail_count"] == 0
        assert cps.get("audio", "inbox:corrupt-1.json")["cursor"]["has_transcript"] is True


def test_icloud_and_library_corrupt_audio_backoff_terminal_skip_and_recovery(
    tmp_path: Path,
) -> None:
    with closing(HubStore(tmp_path / "hub")) as store:
        sink, cps = DirectHubSink(store), HubCheckpointStore(store)
        now = [2000.0]

        # iCloud segment (distinct wall-clock window from library segment)
        rec_root = tmp_path / "Recordings"
        day_dir = rec_root / "2026-12-26"
        t0 = 1_796_970_000_000
        _, ic_audio = _write_segment_pair(
            day_dir,
            "ic-bad",
            payload=b"ic-corrupt-1",
            started_at=t0 + 120_000,
            ended_at=t0 + 180_000,
        )

        # Library segment
        lib_dir = tmp_path / "Library"
        obj_dir = lib_dir / "objects" / "lib-bad"
        obj_dir.mkdir(parents=True)
        lib_audio = obj_dir / "lib-bad.caf"
        lib_audio.write_bytes(b"lib-corrupt-1")
        with closing(sqlite3.connect(lib_dir / "library.sqlite3")) as conn:
            conn.executescript(
                """
                CREATE TABLE recordings (
                    id TEXT PRIMARY KEY, session_id TEXT, sequence INTEGER,
                    started_at INTEGER, ended_at INTEGER, manifest_json TEXT
                );
                CREATE TABLE transcripts (
                    recording_id TEXT PRIMARY KEY, transcript_json TEXT, search_text TEXT
                );
                """
            )
            t0 = 1_796_970_000_000
            conn.execute(
                "INSERT INTO recordings VALUES (?, ?, ?, ?, ?, ?)",
                (
                    "lib-bad",
                    "sess-lib",
                    1,
                    t0,
                    t0 + 60_000,
                    json.dumps({"id": "lib-bad", "startedAt": t0, "endedAt": t0 + 60_000}),
                ),
            )
            conn.commit()

        asr = _SwitchableTranscriber(
            {
                ic_audio.name: subprocess.TimeoutExpired(["afconvert"], 60),
                lib_audio.name: subprocess.TimeoutExpired(["afconvert"], 60),
            }
        )
        col = AudioCollector(
            AudioPaths(library_dir=lib_dir, icloud_recordings_dirs=[rec_root]),
            transcriber=asr,
            auto_download_icloud=False,
            asr_retry_backoff_seconds=(300.0, 1800.0),
            time_fn=lambda: now[0],
        )

        # Fail #1 -> 300s backoff on both transports
        r1 = run_collector(col, sink, cps)
        assert r1.skipped_errors == 2
        assert asr.calls == ["lib-bad.caf", "ic-bad.m4a"]

        # Within 300s -> both skipped without running ASR
        now[0] = 2120.0
        r_wait = run_collector(col, sink, cps)
        assert r_wait.skipped_errors == 0
        assert "asr_backoff_skipped=2" in r_wait.message
        assert len(asr.calls) == 2

        # Fail #2 at t=2300 -> 1800s backoff; Fail #3 at t=4100 -> terminal skip
        now[0] = 2300.0
        assert run_collector(col, sink, cps).skipped_errors == 2
        now[0] = 4100.0
        assert run_collector(col, sink, cps).skipped_errors == 2
        assert len(asr.calls) == 6

        now[0] = 4100.0 + 86400.0
        r_term = run_collector(col, sink, cps)
        assert "asr_terminal_skipped=2" in r_term.message
        assert len(asr.calls) == 6

        # Mutate both audio files (size changes) -> resets backoff and recovers cleanly
        _write_segment_pair(
            day_dir,
            "ic-bad",
            payload=b"ic-repaired-audio-payload-v2",
            started_at=t0 + 120_000,
            ended_at=t0 + 180_000,
        )
        lib_audio.write_bytes(b"lib-repaired-audio-payload-v2")
        asr.responses[ic_audio.name] = ASRResult(text="iCloud 恢复转写", engine="sensevoice-stub")
        asr.responses[lib_audio.name] = ASRResult(text="Library 恢复转写", engine="sensevoice-stub")

        r_rec = run_collector(col, sink, cps)
        assert r_rec.created == 2 and r_rec.skipped_errors == 0
        assert len(asr.calls) == 8


@pytest.mark.parametrize("cause", ["disk", "model", "decoder", "initialization", "library", "invalid_config"])
def test_audio_environment_retries_survive_restart_without_file_edits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cause: str,
) -> None:
    inbox = tmp_path / "inbox"
    _, audio = _write_segment_pair(inbox, "recover")
    key = "asr-retry:inbox:recover.json"
    paths = AudioPaths(inbox_dir=inbox, models_dir=tmp_path / "missing-models")
    now = [1000.0]
    original = audio.stat()

    if cause == "model":
        fault = FileNotFoundError("Synthetic missing model")
    elif cause in {"initialization", "library", "invalid_config"}:
        engine = SenseVoiceASR(tmp_path / "missing-models")

        def _fail() -> None:
            engine._recognizer = object()
            if cause == "library":
                raise OSError(5, "Synthetic model read failure")
            if cause == "invalid_config":
                raise KeyError("Synthetic model setting")
            raise RuntimeError("Synthetic model initialization error")

        monkeypatch.setattr(engine, "_ensure_loaded", _fail)
        with pytest.raises(asr_mod.ASRDependencyError) as failed:
            engine.transcribe_file(audio)
        assert not engine.is_loaded
        fault = failed.value
    else:
        pytest.importorskip("numpy")
        with monkeypatch.context() as m:
            m.setattr(asr_mod, "ensure_valid_tempdir", lambda: str(tmp_path))
            m.setattr(asr_mod.shutil, "which", lambda _name: None)
            m.setattr(
                asr_mod.shutil, "disk_usage", lambda _path: shutil._ntuple_diskusage(200, 190, 10)
            )
            with pytest.raises((OSError, RuntimeError)) as failed:
                asr_mod.decode_audio_to_pcm16k(
                    audio, min_free_disk_bytes=100 if cause == "disk" else 0
                )
            fault = failed.value

    stub = _SwitchableTranscriber({audio.name: fault})

    def sync():
        # New collector, store and SQLite connection on every pass.
        with closing(HubStore(tmp_path / "hub")) as store:
            cps = HubCheckpointStore(store)
            col = AudioCollector(
                paths,
                transcriber=stub,
                time_fn=lambda: now[0],
                asr_retry_backoff_seconds=(0.0,),
            )
            report = run_collector(col, DirectHubSink(store), cps)
            return report, cps.get("audio", key)["cursor"]

    for count in (1, 2, 3):
        report, state = sync()
        assert report.skipped_errors == 1 and report.created == 0
        assert state["asr_fail_count"] == count and state["asr_terminal_skip"] is False
        assert "Synthetic" not in json.dumps(state)
        assert state["asr_next_retry_at"] >= now[0] + 300.0
        now[0] = state["asr_next_retry_at"] - 1.0
        assert "asr_backoff_skipped=1" in sync()[0].message
        assert len(stub.calls) == count
        now[0] += 1.0

    stub.responses[audio.name] = ASRResult(
        text="Synthetic recovered transcript", engine=stub.engine_name
    )
    report, state = sync()
    assert report.created == 1 and state["asr_fail_count"] == 0
    assert sync()[0].created == 0 and len(stub.calls) == 4
    assert audio.stat().st_mtime_ns == original.st_mtime_ns


def test_audio_legacy_environment_failure_and_mixed_media_budget(tmp_path: Path) -> None:
    col = AudioCollector(AudioPaths(inbox_dir=tmp_path), asr_retry_backoff_seconds=(0.0,))
    sig = [100, 200, 300]
    old = {
        "audio_sig": sig,
        "asr_last_error": "OSError",
        "asr_fail_count": 5,
        "asr_terminal_skip": True,
        "asr_next_retry_at": None,
    }
    retry = col._normalize_retry_entry(old, sig)
    assert col._is_asr_retry_blocked(retry, 1.0) == (False, False)
    for error in ("RuntimeError", "TimeoutExpired"):
        blocked = col._normalize_retry_entry({**old, "asr_last_error": error}, sig)
        assert col._is_asr_retry_blocked(blocked, 1.0) == (True, True)

    # A resource outage cannot spend or restore an invalid file's retry budget.
    retry = col._compute_next_asr_failure_state(retry, "sample", sig, RuntimeError(), 1.0)
    assert retry["asr_terminal_skip"] is False
    retry = col._compute_next_asr_failure_state(retry, "sample", sig, MemoryError(), 2.0)
    assert retry["asr_terminal_skip"] is False
    retry = col._compute_next_asr_failure_state(retry, "sample", sig, OSError("bad data"), 500.0)
    assert retry["asr_terminal_skip"] is True
    assert col._is_asr_retry_blocked(col._normalize_retry_entry(retry, sig), 1000.0) == (True, True)


def test_corrupt_file_burst_bounded_by_max_transcribe_per_sync(tmp_path: Path) -> None:
    with closing(HubStore(tmp_path / "hub")) as store:
        sink, cps = DirectHubSink(store), HubCheckpointStore(store)
        inbox = tmp_path / "inbox"
        errs: dict[str, ASRResult | Exception] = {}
        for idx in range(5):
            _, af = _write_segment_pair(inbox, f"burst-{idx:02d}")
            errs[af.name] = RuntimeError("decode fail")
        asr = _SwitchableTranscriber(errs)
        col = AudioCollector(
            AudioPaths(inbox_dir=inbox),
            transcriber=asr,
            max_transcribe_per_sync=2,
        )
        r = run_collector(col, sink, cps)
        assert len(asr.calls) == 2
        assert r.skipped_errors == 2
        assert "asr_deferred=3" in r.message


# ---------------------------------------------------------------------------
# P1-2: Partial-Ack Checkpoint Loss Prevention
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "partial_receipt",
    [
        {"created": 1, "updated": 0, "existing": 0, "deleted_skipped": 0, "spooled": 0},
        {"created": 2, "updated": 0, "existing": 0, "deleted_skipped": 0, "spooled": 0, "failed": 1},
        {"created": 2, "ok": False, "spooled": 0},
        {"created": 2, "rejected": 1, "spooled": 0},
    ],
)
def test_partial_ack_never_marks_terminal_checkpoint_or_evicts_audio(
    tmp_path: Path, partial_receipt: dict[str, Any]
) -> None:
    with closing(HubStore(tmp_path / "hub")) as store:
        real_sink = DirectHubSink(store)
        cps = HubCheckpointStore(store)

        inbox = tmp_path / "inbox"
        t0 = 1_796_970_000_000
        _write_segment_pair(
            inbox, "in-1", started_at=t0, ended_at=t0 + 60_000, transcript="收件箱第一段"
        )
        _write_segment_pair(
            inbox, "in-2", started_at=t0 + 60_000, ended_at=t0 + 120_000, transcript="收件箱第二段"
        )

        rec_root = tmp_path / "Recordings"
        day_dir = rec_root / "2026-12-20"
        _write_segment_pair(
            day_dir,
            "ic-1",
            started_at=t0 + 240_000,
            ended_at=t0 + 300_000,
            transcript="云端第一段语音内容较长",
        )
        _write_segment_pair(
            day_dir,
            "ic-2",
            started_at=t0 + 360_000,
            ended_at=t0 + 420_000,
            transcript="云端第二段语音内容较长",
        )

        lib_dir = tmp_path / "Library"
        for rid in ("lib-1", "lib-2"):
            obj = lib_dir / "objects" / rid
            obj.mkdir(parents=True)
            (obj / f"{rid}.caf").write_bytes(f"caf-{rid}".encode())
        with closing(sqlite3.connect(lib_dir / "library.sqlite3")) as conn:
            conn.executescript(
                """
                CREATE TABLE recordings (
                    id TEXT PRIMARY KEY, session_id TEXT, sequence INTEGER,
                    started_at INTEGER, ended_at INTEGER, manifest_json TEXT
                );
                CREATE TABLE transcripts (
                    recording_id TEXT PRIMARY KEY, transcript_json TEXT, search_text TEXT
                );
                """
            )
            for idx, rid in enumerate(("lib-1", "lib-2")):
                s_ms = t0 + (8 + idx) * 60_000
                e_ms = s_ms + 60_000
                conn.execute(
                    "INSERT INTO recordings VALUES (?, ?, ?, ?, ?, ?)",
                    (rid, "sess-lib", idx + 1, s_ms, e_ms, json.dumps({"id": rid, "startedAt": s_ms, "endedAt": e_ms})),
                )
                conn.execute(
                    "INSERT INTO transcripts VALUES (?, ?, ?)",
                    (rid, json.dumps({"text": f"本地库语音 {rid}", "engine": "apple-speech"}), f"本地库语音 {rid}"),
                )
            conn.commit()

        class _PartialSink(DirectHubSink):
            def emit_batch(self, collector: str, events: list[Any]) -> dict[str, int]:
                return dict(partial_receipt)

        evicted: list[Path] = []
        col = AudioCollector(
            AudioPaths(library_dir=lib_dir, inbox_dir=inbox, icloud_recordings_dirs=[rec_root]),
            asr_mode="existing_only",
            auto_download_icloud=False,
            auto_evict_after_ingest=True,
            keep_local_days=1,
            evict_requester=lambda paths, _: (evicted.extend(paths), len(paths))[1],
        )

        r_partial = col.sync(_PartialSink(store), cps)
        assert r_partial.status == "degraded"
        assert r_partial.skipped_errors >= 3
        assert evicted == []
        # ZERO terminal has_transcript=True checkpoints written on partial ack!
        for cp in cps.get_all("audio").values():
            cur = cp.get("cursor", {})
            assert cur.get("has_transcript") is not True
            assert cur.get("processed", {}) == {}

        # Retry with healthy sink delivers ALL 6 recordings cleanly
        r_ok = col.sync(real_sink, cps)
        assert r_ok.created == 6
        assert r_ok.status == "ok"
        assert len(evicted) == 2
        for name in ("inbox:in-1.json", "inbox:in-2.json"):
            assert cps.get("audio", name)["cursor"]["has_transcript"] is True
        lib_cp = cps.get("audio", f"library:{lib_dir / 'library.sqlite3'}")
        assert lib_cp is not None and set(lib_cp["cursor"]["processed"]) == {"lib-1", "lib-2"}


# ---------------------------------------------------------------------------
# P1-2: decode_audio_to_pcm16k Guards, Temp Cleanup, Buffer Release & Idle Unload
# ---------------------------------------------------------------------------


def _write_pcm_wav(path: Path, *, nframes: int, sample_rate: int = 16000) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x01\x00" * nframes)


def test_decode_audio_enforces_size_duration_disk_precheck_and_cleans_temp_wav(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("numpy")

    # 1. Empty file rejected
    empty = tmp_path / "empty.m4a"
    empty.write_bytes(b"")
    with pytest.raises(ValueError, match="empty"):
        asr_mod.decode_audio_to_pcm16k(empty)

    # 2. Input file size cap enforced before decode subprocess runs
    big_in = tmp_path / "big.m4a"
    big_in.write_bytes(b"x" * 2048)
    called_subproc = False

    def _boom_run(*_a: Any, **_kw: Any) -> Any:
        nonlocal called_subproc
        called_subproc = True
        raise AssertionError("subprocess must not run")

    monkeypatch.setattr(asr_mod.subprocess, "run", _boom_run)
    with pytest.raises(ValueError, match="exceeds cap"):
        asr_mod.decode_audio_to_pcm16k(big_in, max_input_bytes=1024)
    assert not called_subproc

    # 3. Direct 16kHz WAV fast-path enforces duration & byte caps
    long_wav = tmp_path / "long.wav"
    _write_pcm_wav(long_wav, nframes=16000 * 5)
    with pytest.raises(ValueError, match="duration"):
        asr_mod.decode_audio_to_pcm16k(long_wav, max_duration_seconds=2.0)
    with pytest.raises(ValueError, match="Decoded audio size"):
        asr_mod.decode_audio_to_pcm16k(long_wav, max_decoded_wav_bytes=1000)

    # 4. Low free disk precheck refuses BEFORE creating temp WAV or calling afconvert
    sample_m4a = tmp_path / "clip.m4a"
    sample_m4a.write_bytes(b"fake-m4a-content")
    fake_tmp = tmp_path / "decode-tmp"
    fake_tmp.mkdir()
    monkeypatch.setattr(asr_mod, "ensure_valid_tempdir", lambda: str(fake_tmp))
    monkeypatch.setattr(
        asr_mod.shutil,
        "disk_usage",
        lambda _p: shutil._ntuple_diskusage(total=10**10, used=10**10 - 100 * 1024 * 1024, free=100 * 1024 * 1024),
    )
    with pytest.raises(OSError, match="Insufficient free disk space"):
        asr_mod.decode_audio_to_pcm16k(sample_m4a)
    assert not called_subproc
    assert list(fake_tmp.glob("ctx-pcm-*.wav")) == []

    # 5. Sufficient free disk: temp WAV is ALWAYS unlinked on timeout or decoded-size overflow
    monkeypatch.setattr(
        asr_mod.shutil,
        "disk_usage",
        lambda _p: shutil._ntuple_diskusage(total=10**11, used=10**10, free=90 * 10**9),
    )
    monkeypatch.setattr(
        asr_mod.shutil,
        "which",
        lambda name: "/usr/bin/afconvert" if name == "afconvert" else None,
    )

    def _timeout_run(cmd: list[str], **_kw: Any) -> Any:
        Path(cmd[-1]).write_bytes(b"partial-temp-wav")
        raise subprocess.TimeoutExpired(cmd, 60)

    monkeypatch.setattr(asr_mod.subprocess, "run", _timeout_run)
    with pytest.raises(subprocess.TimeoutExpired):
        asr_mod.decode_audio_to_pcm16k(sample_m4a)
    assert list(fake_tmp.glob("ctx-pcm-*.wav")) == []

    def _oversized_wav_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        _write_pcm_wav(Path(cmd[-1]), nframes=16000 * 10)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(asr_mod.subprocess, "run", _oversized_wav_run)
    with pytest.raises(ValueError, match="exceeds cap"):
        asr_mod.decode_audio_to_pcm16k(sample_m4a, max_decoded_wav_bytes=8000)
    assert list(fake_tmp.glob("ctx-pcm-*.wav")) == []


def test_sensevoice_releases_raw_pcm_early_and_idle_unloads_onnx_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    np = pytest.importorskip("numpy")

    now_mono = [100.0]
    engine = SenseVoiceASR(tmp_path / "models", monotonic_fn=lambda: now_mono[0])

    # Track weakref to full raw PCM buffer to prove it is freed BEFORE recognizer decode runs
    raw_ref_holder: list[weakref.ref[Any]] = []
    alive_during_decode: list[bool] = []

    class _RawWaveformBox:
        """Minimal array wrapper supporting weakref + numpy operations used by transcribe_file."""

        def __init__(self, arr: Any):
            self._arr = arr

        def __len__(self) -> int:
            return len(self._arr)

        def min(self) -> float:
            return float(self._arr.min())

        def max(self) -> float:
            return float(self._arr.max())

        def __getitem__(self, item: Any) -> Any:
            return self._arr[item]

    class _FakeStream:
        def __init__(self) -> None:
            self.result = type("R", (), {"text": "测试释放波形", "lang": "<|zh|>"})()

        def accept_waveform(self, sr: int, samples: Any) -> None:
            assert sr == 16000 and len(samples) > 0

    class _FakeRecognizer:
        def create_stream(self) -> _FakeStream:
            return _FakeStream()

        def decode_stream(self, _stream: _FakeStream) -> None:
            gc.collect()
            alive_during_decode.append(raw_ref_holder[0]() is not None)

    def _fake_decode(_path: Path) -> tuple[Any, int]:
        arr = np.full(16000 * 2, 0.25, dtype=np.float32)
        box = _RawWaveformBox(arr)
        raw_ref_holder.append(weakref.ref(box))
        return box, 16000

    monkeypatch.setattr(asr_mod, "decode_audio_to_pcm16k", _fake_decode)
    engine._recognizer = _FakeRecognizer()
    engine._vad_config = object()
    engine._speaker_extractor = object()
    engine._last_used_monotonic = now_mono[0]
    monkeypatch.setattr(
        engine,
        "_segment_with_vad",
        lambda _samples, _sr: [(0.2, 1.2, np.full(16000, 0.25, dtype=np.float32))],
    )

    dummy_audio = tmp_path / "seg.m4a"
    dummy_audio.write_bytes(b"ok")
    res = engine.transcribe_file(dummy_audio)
    assert res.text == "测试释放波形"
    assert alive_during_decode == [False]  # Full raw PCM box already released before ONNX decode!
    assert engine.is_loaded is True

    # Before idle threshold (899s elapsed) -> models remain loaded
    now_mono[0] = 999.0
    assert engine.unload_idle_models(idle_s=900.0) is False
    assert engine.is_loaded is True

    # At idle threshold (900s elapsed) -> ONNX recognizer, VAD, and speaker extractor unloaded
    now_mono[0] = 1000.0
    assert engine.unload_idle_models(idle_s=900.0) is True
    assert engine.is_loaded is False
    assert engine._recognizer is None
    assert engine._vad_config is None
    assert engine._speaker_extractor is None

    # Collector idle watch tick invokes transcriber.unload_idle_models cleanly
    with closing(HubStore(tmp_path / "hub")) as store:
        sink, cps = DirectHubSink(store), HubCheckpointStore(store)
        inbox = tmp_path / "empty-inbox"
        inbox.mkdir()
        stub = _SwitchableTranscriber({})
        col = AudioCollector(
            AudioPaths(inbox_dir=inbox),
            transcriber=stub,
            asr_idle_unload_seconds=600.0,
        )
        col.sync(sink, cps)
        assert stub.idle_unload_calls == [600.0]
        assert stub.unloaded is True


# ---------------------------------------------------------------------------
# P1-3: WebDAV & Google Drive Security (SSRF, Redirects, Streaming, XML Bomb, Query Injection, LRU)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://dav.example.com/dav/",
        "http://dav.jianguoyun.com/dav/",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.5/dav/",
        "https://172.16.0.10/dav/",
        "https://192.168.1.20/dav/",
        "https://100.64.0.1/dav/",
        "https://100.100.100.200/latest/",
        "https://0.0.0.0/dav/",
        "https://[::ffff:169.254.169.254]/dav/",
        "https://[fe80::1]/dav/",
        "https://[fc00::1]/dav/",
        "https://metadata.google.internal/computeMetadata/v1/",
        "https://dav.jianguoyun.com@evil.example/dav/",
        "https://user:pass@dav.jianguoyun.com/dav/",
        "https://dav.jianguoyun.com/dav/\r\nX-Injected: 1",
    ],
)
def test_webdav_rejects_ssrf_insecure_schemes_userinfo_and_control_chars(bad_url: str) -> None:
    with pytest.raises(ValueError):
        WebDAVAudioTransport(bad_url, username="u", password=_synthetic_token("wd", "pwd"))


def test_webdav_allows_explicit_loopback_only_when_enabled() -> None:
    ok_wd = WebDAVAudioTransport(
        "http://127.0.0.1:8080/dav/",
        username="u",
        password=_synthetic_token("wd", "local"),
    )
    assert ok_wd.base_url == "http://127.0.0.1:8080/dav/"
    with pytest.raises(ValueError, match="Loopback"):
        WebDAVAudioTransport(
            "http://127.0.0.1:8080/dav/",
            username="u",
            password=_synthetic_token("wd", "local"),
            allow_loopback=False,
        )


def test_webdav_and_gdrive_redirect_handler_blocks_downgrade_ssrf_and_strips_cross_origin_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wd_handler = cloud_sync_mod._SafeCloudRedirectHandler(allow_loopback=False)
    auth_val = "Basic " + _synthetic_token("auth", "hdr")
    cookie_val = "sid=" + _synthetic_token("ck", "val")
    base_req = urllib.request.Request(
        "https://dav.jianguoyun.com/dav/seg.ctxaudio.zip",
        headers={"Authorization": auth_val, "Cookie": cookie_val},
        method="GET",
    )

    # 1. HTTPS -> HTTP downgrade blocked
    with pytest.raises(ValueError, match="downgrade"):
        wd_handler.redirect_request(
            base_req, None, 302, "Found", {}, "http://dav.jianguoyun.com/dav/seg.ctxaudio.zip"
        )

    # 2. Untrusted schemes & private/link-local/loopback targets blocked
    for evil_target in (
        "file:///etc/passwd",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.1/internal",
        "http://127.0.0.1:8765/api/vault/status",
        "https://127.0.0.1:8765/api/vault/status",
        "https://metadata.google.internal/computeMetadata/v1/",
    ):
        with pytest.raises(ValueError):
            wd_handler.redirect_request(base_req, None, 302, "Found", {}, evil_target)

    # 3. DNS rebinding to link-local metadata IP blocked
    monkeypatch.setattr(
        cloud_sync_mod.socket,
        "getaddrinfo",
        lambda host, *_a, **_kw: (
            [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))]
            if host == "rebind.example"
            else []
        ),
    )
    with pytest.raises(ValueError, match="private/loopback"):
        wd_handler.redirect_request(
            base_req, None, 302, "Found", {}, "https://rebind.example/steal"
        )

    # 4. Cross-origin HTTPS GET strips Authorization and Cookie headers
    redirected = wd_handler.redirect_request(
        base_req, None, 302, "Found", {}, "https://cdn.example.org/signed/seg.ctxaudio.zip"
    )
    assert redirected is not None
    all_hdrs = {k.lower() for k in {**redirected.headers, **redirected.unredirected_hdrs}}
    assert "authorization" not in all_hdrs
    assert "cookie" not in all_hdrs

    # 5. Cross-origin PROPFIND/PUT/MKCOL refused outright
    for method in ("PROPFIND", "PUT", "MKCOL"):
        m_req = urllib.request.Request(
            "https://dav.jianguoyun.com/dav/",
            headers={"Authorization": auth_val},
            method=method,
        )
        with pytest.raises(ValueError, match="cross-origin"):
            wd_handler.redirect_request(
                m_req, None, 301, "Moved", {}, "https://other.example.org/dav/"
            )

    # 6. Google Drive redirect handler blocks non-Google hosts and strips auth on googleusercontent
    gd = GoogleDriveAudioTransport(_synthetic_token("gd", "bearer"), "folder_123-ABC")
    gd_handler = next(
        h for h in gd._opener.handlers if isinstance(h, cloud_sync_mod._SafeCloudRedirectHandler)
    )
    gd_req = urllib.request.Request(
        "https://www.googleapis.com/drive/v3/files/file123?alt=media",
        headers={"Authorization": "Bearer " + _synthetic_token("gd", "bearer"), "Cookie": cookie_val},
        method="GET",
    )
    with pytest.raises(ValueError, match="Untrusted cloud host"):
        gd_handler.redirect_request(
            gd_req, None, 302, "Found", {}, "https://attacker.example/exfil"
        )
    gd_cdn = gd_handler.redirect_request(
        gd_req, None, 302, "Found", {}, "https://doc-01.googleusercontent.com/download/signed"
    )
    assert gd_cdn is not None
    gd_hdrs = {k.lower() for k in {**gd_cdn.headers, **gd_cdn.unredirected_hdrs}}
    assert "authorization" not in gd_hdrs
    assert "cookie" not in gd_hdrs


def test_webdav_live_cross_origin_redirect_strips_auth_and_caps_response_bytes() -> None:
    received_on_b: list[dict[str, str]] = []
    received_on_a_same: list[dict[str, str]] = []

    class _ServerBHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            received_on_b.append({k.lower(): v for k, v in self.headers.items()})
            payload = b"A" * 16384 if self.path == "/huge" else b"ok-from-b"
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args: Any) -> None:
            pass

    srv_b = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ServerBHandler)
    port_b = srv_b.server_address[1]

    class _ServerAHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/dav/cross":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{port_b}/target")
                self.end_headers()
                return
            if self.path == "/dav/same":
                self.send_response(302)
                self.send_header("Location", "/dav/final")
                self.end_headers()
                return
            if self.path == "/dav/final":
                received_on_a_same.append({k.lower(): v for k, v in self.headers.items()})
                self.send_response(200)
                self.send_header("Content-Length", "7")
                self.end_headers()
                self.wfile.write(b"same-ok")
                return
            if self.path == "/dav/huge":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{port_b}/huge")
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

        def do_MKCOL(self) -> None:  # noqa: N802
            self.send_response(301)
            self.send_header("Location", f"http://127.0.0.1:{port_b}/evil")
            self.end_headers()

        def log_message(self, *_args: Any) -> None:
            pass

    srv_a = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ServerAHandler)
    port_a = srv_a.server_address[1]
    t_a = threading.Thread(target=srv_a.serve_forever, daemon=True)
    t_b = threading.Thread(target=srv_b.serve_forever, daemon=True)
    t_a.start()
    t_b.start()
    try:
        wd = WebDAVAudioTransport(
            f"http://127.0.0.1:{port_a}/dav/",
            username="alice",
            password=_synthetic_token("wd", "pass"),
            max_download_bytes=4096,
        )
        # Cross-origin redirect (different port): succeeds for GET, strips Authorization & Cookie
        status, body, _ = wd._request(
            "GET",
            f"http://127.0.0.1:{port_a}/dav/cross",
            headers={"Cookie": "session=" + _synthetic_token("sess", "1")},
        )
        assert status == 200 and body == b"ok-from-b"
        assert len(received_on_b) == 1
        assert "authorization" not in received_on_b[0]
        assert "cookie" not in received_on_b[0]

        # Same-origin redirect preserves Authorization
        status2, body2, _ = wd._request("GET", f"http://127.0.0.1:{port_a}/dav/same")
        assert status2 == 200 and body2 == b"same-ok"
        assert "authorization" in received_on_a_same[0]

        # Oversized body rejected cleanly before allocating unbounded RAM
        with pytest.raises(ValueError, match="exceeds maximum allowed size"):
            wd._request("GET", f"http://127.0.0.1:{port_a}/dav/huge")

        # Cross-origin 301 on MKCOL is NOT swallowed by ensure_collection
        with pytest.raises(ValueError, match="cross-origin"):
            wd.ensure_collection()
    finally:
        srv_a.shutdown()
        srv_b.shutdown()
        srv_a.server_close()
        srv_b.server_close()


def test_bounded_stream_reader_aborts_early_without_reading_full_body() -> None:
    class _InfiniteStream:
        headers: dict[str, str] = {}

        def __init__(self) -> None:
            self.bytes_read = 0

        def read(self, n: int = -1) -> bytes:
            step = 65536 if n < 0 else n
            self.bytes_read += step
            return b"x" * step

    stream = _InfiniteStream()
    with pytest.raises(ValueError, match="exceeded maximum allowed size"):
        cloud_sync_mod._read_response_bounded(stream, max_bytes=100_000)
    # Stopped right after crossing 100,000 + 1 bytes instead of looping forever
    assert stream.bytes_read <= 100_001

    class _HugeHeaderStream:
        headers = {"Content-Length": "999999999"}

        def __init__(self) -> None:
            self.bytes_read = 0

        def read(self, n: int = -1) -> bytes:
            self.bytes_read += 1
            return b"x"

    hdr_stream = _HugeHeaderStream()
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        cloud_sync_mod._read_response_bounded(hdr_stream, max_bytes=1024)
    assert hdr_stream.bytes_read == 0


def test_webdav_xml_bomb_doctype_entity_and_oversized_xml_rejected() -> None:
    billion_laughs = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;">]>'
        b'<d:multistatus xmlns:d="DAV:"><d:response><d:href>&lol2;</d:href></d:response></d:multistatus>'
    )
    xxe_payload = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b'<d:multistatus xmlns:d="DAV:"><d:response><d:href>&xxe;</d:href></d:response></d:multistatus>'
    )
    utf16_doctype = (
        '<?xml version="1.0" encoding="utf-16"?>'
        '<!DOCTYPE evil [<!ENTITY x "y">]>'
        '<d:multistatus xmlns:d="DAV:"/>'
    ).encode("utf-16")

    for bad_xml in (billion_laughs, xxe_payload, utf16_doctype):
        with pytest.raises(ValueError, match="DOCTYPE|ENTITY|DTD"):
            cloud_sync_mod._parse_webdav_xml_safe(bad_xml)

    # Oversized XML rejected before parsing
    oversized = b"<d:multistatus xmlns:d='DAV:'>" + (b" " * (2 * 1024 * 1024 + 10)) + b"</d:multistatus>"
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        cloud_sync_mod._parse_webdav_xml_safe(oversized)

    # End-to-end via WebDAVAudioTransport.list_remote_packets
    wd = WebDAVAudioTransport(
        "https://dav.jianguoyun.com/dav/RecordForAgent/",
        username="u",
        password=_synthetic_token("wd", "xml"),
    )
    wd._request = lambda *_a, **_kw: (207, billion_laughs, {})  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="DOCTYPE|ENTITY|DTD"):
        wd.list_remote_packets()


@pytest.mark.parametrize(
    "bad_folder_id",
    [
        "",
        "   ",
        "folder' or '1'='1",
        "folder' and trashed=true or 'x'='x",
        "../parent",
        "folder/sub",
        "folder with space",
        "folder\ninjected",
        "a" * 129,
    ],
)
def test_google_drive_rejects_folder_id_query_injection(bad_folder_id: str) -> None:
    with pytest.raises(ValueError, match="Invalid Google Drive folder_id"):
        GoogleDriveAudioTransport(_synthetic_token("gd", "tok"), bad_folder_id)


def test_google_drive_rejects_header_injection_and_malicious_file_id(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="access_token"):
        GoogleDriveAudioTransport(_synthetic_token("gd", "tok") + "\r\nX-Bad: 1", "valid_folder_1")

    gd = GoogleDriveAudioTransport(_synthetic_token("gd", "tok"), "valid_folder_1")
    # Post-init mutation of folder_id is still blocked before query interpolation
    gd.folder_id = "bad' or '1'='1"
    with pytest.raises(ValueError, match="Invalid Google Drive folder_id"):
        gd._list_folder_files()

    # Malicious file_id returned by API cannot traverse paths
    gd.folder_id = "valid_folder_1"
    gd._get_start_page_token = lambda: "tok-1"  # type: ignore[method-assign]
    gd._list_folder_files = lambda: [  # type: ignore[method-assign]
        {"id": "../../other?fields=*", "name": "evil.ctxaudio.zip", "parents": ["valid_folder_1"]}
    ]
    rep = gd.pull_to_inbox(tmp_path / "inbox")
    assert rep.downloaded == 0
    assert len(rep.errors) == 1
    assert "Invalid Google Drive file_id" in rep.errors[0]


def test_cloud_sync_seen_etags_and_seen_ids_enforce_lru_cap(tmp_path: Path) -> None:
    assert cloud_sync_mod._MAX_SEEN_ENTRIES == 5_000
    cps = StandaloneCheckpointStore(tmp_path / "cp.sqlite3")

    # Prepare one valid packet
    raw_m4a = tmp_path / "fresh.m4a"
    raw_m4a.write_bytes(b"fresh-audio-bytes")
    pkt_path = tmp_path / "fresh.ctxaudio.zip"
    pack_audio_packet(raw_m4a, {"id": "fresh"}, pkt_path, compress=False)
    pkt_bytes = pkt_path.read_bytes()
    pkt_sha = hashlib.sha256(pkt_bytes).hexdigest()

    # 1. WebDAV LRU cap: seed 5,020 entries -> bounded to <= 5,000, preserving newest + touched
    wd = WebDAVAudioTransport(
        "https://dav.jianguoyun.com/dav/RecordForAgent/",
        username="u",
        password=_synthetic_token("wd", "lru"),
    )
    seeded_etags = {f"old-{i:05d}.ctxaudio.zip": f"e-{i}" for i in range(5_020)}
    cps.put("audio_cloud", f"webdav:{wd.base_url}", cursor={"etags": seeded_etags})
    propfind = b"""<?xml version="1.0" encoding="utf-8"?>
    <d:multistatus xmlns:d="DAV:">
      <d:response>
        <d:href>/dav/RecordForAgent/fresh.ctxaudio.zip</d:href>
        <d:propstat><d:prop><d:getetag>"e-fresh"</d:getetag><d:getcontentlength>100</d:getcontentlength></d:prop></d:propstat>
      </d:response>
    </d:multistatus>"""
    wd._request = lambda m, u, **kw: (207, propfind, {}) if m == "PROPFIND" else (200, pkt_bytes, {})  # type: ignore[method-assign]
    rep_wd = wd.pull_to_inbox(tmp_path / "inbox-wd", cps)
    assert rep_wd.downloaded == 1
    saved_etags = cps.get("audio_cloud", f"webdav:{wd.base_url}")["cursor"]["etags"]
    assert len(saved_etags) == 5_000
    assert "fresh.ctxaudio.zip" in saved_etags
    assert "old-00000.ctxaudio.zip" not in saved_etags
    assert "old-05019.ctxaudio.zip" in saved_etags

    # 2. Google Drive LRU cap: seed 5,020 entries -> bounded to <= 5,000, preserving newest + touched
    gd = GoogleDriveAudioTransport(_synthetic_token("gd", "lru"), "folder_lru_1")
    seeded_ids = {f"id_{i:05d}": f"sha-{i}" for i in range(5_020)}
    cps.put(
        "audio_cloud",
        "gdrive:folder_lru_1",
        cursor={"change_token": "tok-1", "seen_ids": seeded_ids},
    )
    gd._list_changes = lambda _t: (  # type: ignore[method-assign]
        [{"id": "id_fresh", "name": "fresh.ctxaudio.zip", "sha256Checksum": pkt_sha}],
        "tok-2",
    )
    gd._request = lambda *_a, **_kw: pkt_bytes  # type: ignore[method-assign]
    rep_gd = gd.pull_to_inbox(tmp_path / "inbox-gd", cps)
    assert rep_gd.downloaded == 1
    saved_ids = cps.get("audio_cloud", "gdrive:folder_lru_1")["cursor"]["seen_ids"]
    assert len(saved_ids) == 5_000
    assert "id_fresh" in saved_ids
    assert "id_00000" not in saved_ids
    assert "id_05019" in saved_ids


# ---------------------------------------------------------------------------
# P2-2: audio/asr.py _download_file Hygiene
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx",
        "file:///etc/passwd",
        "ftp://github.com/model.onnx",
        "https://169.254.169.254/latest/meta-data/",
        "https://127.0.0.1/model.onnx",
        "https://localhost/model.onnx",
        "https://10.0.0.1/model.onnx",
        "https://192.168.1.5/model.onnx",
        "https://[::1]/model.onnx",
        "https://[::ffff:169.254.169.254]/model.onnx",
        "https://user:pass@github.com/model.onnx",
        "https://github.com/model.onnx\r\nX-Inject: 1",
    ],
)
def test_asr_download_file_rejects_non_https_and_private_ip_urls(
    tmp_path: Path, bad_url: str
) -> None:
    dest = tmp_path / "model.onnx"
    with pytest.raises(ValueError):
        asr_mod._download_file(bad_url, dest, sha256="0" * 64)
    assert not dest.exists()
    assert list(tmp_path.glob(".dl-*")) == []


def test_asr_download_file_redirect_handler_and_streamed_max_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Redirect handler blocks HTTP downgrade, file://, loopback & private IPs, and strips auth
    handler = asr_mod._ModelDownloadRedirectHandler()
    req = urllib.request.Request(
        "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx",
        headers={
            "Authorization": "Bearer " + _synthetic_token("dl", "tok"),
            "Cookie": "s=" + _synthetic_token("dl", "ck"),
        },
    )
    for bad_redir in (
        "http://github.com/model.onnx",
        "file:///etc/passwd",
        "https://169.254.169.254/model.onnx",
        "https://127.0.0.1/model.onnx",
        "https://10.1.2.3/model.onnx",
        "https://metadata.google.internal/model.onnx",
    ):
        with pytest.raises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, bad_redir)

    ok_redir = handler.redirect_request(
        req, None, 302, "Found", {}, "https://objects.githubusercontent.com/release/silero_vad.onnx"
    )
    assert ok_redir is not None
    hdrs = {k.lower() for k in {**ok_redir.headers, **ok_redir.unredirected_hdrs}}
    assert "authorization" not in hdrs and "cookie" not in hdrs

    # 2. Streamed max_bytes stops oversized download BEFORE SHA-256 or replacing target
    dest = tmp_path / "silero_vad.onnx"
    dest.write_bytes(b"existing-good-model")

    class _OversizedDownloadResp:
        headers: dict[str, str] = {}

        def __init__(self) -> None:
            self.bytes_read = 0

        def geturl(self) -> str:
            return "https://objects.githubusercontent.com/release/silero_vad.onnx"

        def read(self, n: int = -1) -> bytes:
            step = 4096 if n < 0 else n
            self.bytes_read += step
            return b"Z" * step

        def __enter__(self) -> _OversizedDownloadResp:
            return self

        def __exit__(self, *_a: Any) -> None:
            pass

    oversized_resp = _OversizedDownloadResp()

    class _FakeOpener:
        def open(self, *_a: Any, **_kw: Any) -> _OversizedDownloadResp:
            return oversized_resp

    monkeypatch.setattr(asr_mod, "_build_model_download_opener", lambda: _FakeOpener())
    with pytest.raises(ValueError, match="exceeded maximum allowed size"):
        asr_mod._download_file(
            "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx",
            dest,
            sha256="0" * 64,
            max_bytes=10_000,
        )
    assert oversized_resp.bytes_read <= 10_001
    assert dest.read_bytes() == b"existing-good-model"
    assert list(tmp_path.glob(".dl-*")) == []

    # 3. Valid HTTPS download within max_bytes and matching SHA-256 replaces target atomically
    good_payload = b"valid-onnx-bytes-wave3w"
    good_sha = hashlib.sha256(good_payload).hexdigest()

    class _GoodOpener:
        def open(self, *_a: Any, **_kw: Any) -> io.BytesIO:
            return io.BytesIO(good_payload)

    monkeypatch.setattr(asr_mod, "_build_model_download_opener", lambda: _GoodOpener())
    asr_mod._download_file(
        "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx",
        dest,
        sha256=good_sha,
        max_bytes=10_000,
    )
    assert dest.read_bytes() == good_payload
    assert list(tmp_path.glob(".dl-*")) == []
