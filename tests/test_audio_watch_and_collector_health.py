"""Regression tests for REC-189: Audio watch wiring, ASR checkpoint safety, soak report health & native macOS sync."""

from __future__ import annotations

import datetime
import hashlib
import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from context_collectors import service as service_mod
from context_collectors.audio import (
    ASRResult,
    ASRSpan,
    AudioCollector,
    AudioPaths,
    build_audio_soak_report,
)
from context_collectors.runtime import DirectHubSink, HubCheckpointStore, run_collector
from context_hub.store import HubStore

_REPO_ROOT = Path(__file__).resolve().parents[1]


class _FlakyOrStubTranscriber:
    engine_name = "sensevoice-test"

    def __init__(self, responses: dict[str, ASRResult | Exception]):
        self.responses = responses
        self.calls: list[str] = []

    def transcribe_file(self, audio_path: Path) -> ASRResult:
        self.calls.append(audio_path.name)
        resp = self.responses.get(audio_path.name)
        if isinstance(resp, Exception):
            raise resp
        if isinstance(resp, ASRResult):
            return resp
        return ASRResult(text="", spans=[], engine=self.engine_name, audio_seconds=60.0)


def _write_inbox_pair(
    inbox: Path,
    seg_id: str,
    *,
    transcript: str = "",
    started_at: str = "2026-12-07T01:00:00Z",
    ended_at: str = "2026-12-07T01:01:00Z",
    session_id: str = "sess-inbox",
    sequence: int = 1,
    write_audio: bool = True,
) -> tuple[Path, Path]:
    audio_path = inbox / f"{seg_id}.m4a"
    payload = f"audio-bytes-{seg_id}".encode()
    if write_audio:
        audio_path.write_bytes(payload)
    meta: dict[str, Any] = {
        "id": seg_id,
        "sessionID": session_id,
        "sequence": sequence,
        "startedAt": started_at,
        "endedAt": ended_at,
        "fileName": audio_path.name,
        "sha256": hashlib.sha256(payload).hexdigest(),
        "byteCount": len(payload),
        "originalByteCount": len(payload) * 20,
        "timeZoneIdentifier": "Asia/Shanghai",
    }
    if transcript:
        meta["transcript"] = transcript
    meta_path = inbox / f"{seg_id}.json"
    meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return meta_path, audio_path


def test_inbox_without_asr_does_not_checkpoint_and_recovers_when_asr_ready(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    _write_inbox_pair(inbox, "seg-a", transcript="", sequence=1)
    _write_inbox_pair(inbox, "seg-b", transcript="", sequence=2)
    _write_inbox_pair(inbox, "seg-c", transcript="已附带转写文本的片段", sequence=3)

    # Pass 1: No ASR available (existing_only) -> ingest seg-c, NEVER permanently checkpoint seg-a/seg-b
    col_no_asr = AudioCollector(AudioPaths(inbox_dir=inbox), asr_mode="existing_only")
    r1 = run_collector(col_no_asr, sink, cps)
    assert r1.status == "ok"
    assert r1.created == 1
    assert "skipped_no_asr=2" in r1.message
    assert cps.get("audio", "inbox:seg-c.json") is not None
    assert cps.get("audio", "inbox:seg-a.json") is None
    assert cps.get("audio", "inbox:seg-b.json") is None

    # Pass 2: ASR becomes available -> automatically picks up seg-a & seg-b without losing data!
    stub = _FlakyOrStubTranscriber(
        {
            "seg-a.m4a": ASRResult(
                text="第一段云端录音离线转写恢复成功。",
                spans=[ASRSpan(start=0.2, end=2.5, text="第一段云端录音离线转写恢复成功。")],
                engine="sensevoice-test",
                locale="zh",
                audio_seconds=60.0,
                speech_seconds=2.3,
            ),
            "seg-b.m4a": ASRResult(
                text="第二段云端录音也完整保留。",
                spans=[ASRSpan(start=0.5, end=2.1, text="第二段云端录音也完整保留。")],
                engine="sensevoice-test",
                locale="zh",
                audio_seconds=60.0,
                speech_seconds=1.6,
            ),
        }
    )
    col_with_asr = AudioCollector(AudioPaths(inbox_dir=inbox), transcriber=stub, asr_mode="auto")
    r2 = run_collector(col_with_asr, sink, cps)
    assert r2.status == "ok"
    assert r2.created == 2
    assert stub.calls == ["seg-a.m4a", "seg-b.m4a"]
    assert len(store.list_raw(sources=["voice"], limit=10)) == 3

    # Pass 3: Fully checkpointed -> zero redundant ASR calls
    stub.calls.clear()
    r3 = run_collector(col_with_asr, sink, cps)
    assert r3.created == 0
    assert stub.calls == []


def test_inbox_and_library_asr_error_does_not_checkpoint_empty_and_retries(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)

    # Setup inbox segment + library segment both missing pre-existing transcripts
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    _write_inbox_pair(inbox, "inbox-err-1", transcript="")

    lib_dir = tmp_path / "Library"
    (lib_dir / "objects" / "lib-err-1").mkdir(parents=True)
    (lib_dir / "objects" / "lib-err-1" / "lib-err-1.caf").write_bytes(b"fake-caf")
    conn = sqlite3.connect(lib_dir / "library.sqlite3")
    conn.execute(
        """CREATE TABLE recordings (
            id TEXT PRIMARY KEY, session_id TEXT, sequence INTEGER,
            started_at INTEGER, ended_at INTEGER, manifest_json TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE transcripts (
            recording_id TEXT PRIMARY KEY, transcript_json TEXT, search_text TEXT
        )"""
    )
    t0 = 1_765_000_000_000
    conn.execute(
        "INSERT INTO recordings VALUES (?, ?, ?, ?, ?, ?)",
        (
            "lib-err-1",
            "sess-lib",
            1,
            t0,
            t0 + 60_000,
            json.dumps({"id": "lib-err-1", "startedAt": t0, "endedAt": t0 + 60_000, "humanVerified": True}),
        ),
    )
    conn.commit()
    conn.close()

    # Pass 1: Transient ASR failure -> neither inbox nor library segment is checkpointed
    failing = _FlakyOrStubTranscriber(
        {
            "inbox-err-1.m4a": RuntimeError("transient onnx error"),
            "lib-err-1.caf": RuntimeError("transient decoder error"),
        }
    )
    col_fail = AudioCollector(AudioPaths(library_dir=lib_dir, inbox_dir=inbox), transcriber=failing)
    r1 = run_collector(col_fail, sink, cps)
    assert r1.created == 0
    assert r1.skipped_errors == 2
    assert all(s not in str(r1.errors) for s in ("transient", "inbox-err", "lib-err"))
    assert cps.get("audio", "inbox:inbox-err-1.json") is None

    # Pass 2: ASR recovers -> both segments are retried and ingested cleanly
    ok_asr = _FlakyOrStubTranscriber(
        {
            "inbox-err-1.m4a": ASRResult(text="重试后的收件箱转写。", spans=[], engine="sensevoice-test"),
            "lib-err-1.caf": ASRResult(text="重试后的本地库转写。", spans=[], engine="sensevoice-test"),
        }
    )
    col_ok = AudioCollector(AudioPaths(library_dir=lib_dir, inbox_dir=inbox), transcriber=ok_asr)
    r2 = run_collector(col_ok, sink, cps)
    assert r2.created == 2
    assert r2.skipped_errors == 0
    rows = store.list_raw(sources=["voice"], limit=10)
    assert len(rows) == 2
    for item in rows:
        assert store.get_raw(item["id"])["context"]["transcript_status"] == "machine_asr"


def _legacy_receipt(cps, meta, **cursor):
    st = meta.stat()
    cps.put(
        "audio", f"inbox:{meta.name}", inode=st.st_ino, file_size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        cursor={"recording_id": meta.stem, "engine": "inbox-metadata", **cursor},
    )


def test_legacy_receipt_requires_audio_evidence_and_a_terminal_result(tmp_path: Path) -> None:
    with closing(HubStore(tmp_path / "hub")) as store:
        sink, cps = DirectHubSink(store), HubCheckpointStore(store)
        inbox = tmp_path / "inbox"
        inbox.mkdir()
        meta, audio = _write_inbox_pair(inbox, "lag", write_audio=False)
        _legacy_receipt(cps, meta)
        asr = _FlakyOrStubTranscriber({audio.name: RuntimeError("retry")})
        col = AudioCollector(AudioPaths(inbox_dir=inbox), transcriber=asr)
        assert run_collector(col, sink, cps).events_emitted == 0
        audio.write_bytes(b"audio-bytes-lag")
        assert run_collector(col, sink, cps).skipped_errors == 1
        assert "assets" not in cps.get("audio", "inbox:lag.json")["cursor"]
        asr.responses[audio.name] = ASRResult(text="Recovered speech", spans=[], engine=asr.engine_name)
        assert run_collector(col, sink, cps).created == 1
        cp = cps.get("audio", "inbox:lag.json")["cursor"]
        assert cp["assets"] and cp["asr_done"] and cp["has_transcript"]
        assert run_collector(col, sink, cps).events_emitted == 0
        assert asr.calls == [audio.name, audio.name]
        assert not store.list_raw(sources=["voice"], agent=True)
        rows = store.list_raw(sources=["voice"], agent=False)
        assert len(rows) == 1
        privacy = store.get_raw(rows[0]["id"])["privacy"]
        assert privacy["tier"] == "local_only" and privacy["locked"]


def test_legacy_receipts_obey_limit_and_silence_is_terminal(tmp_path: Path) -> None:
    with closing(HubStore(tmp_path / "hub")) as store:
        sink, cps = DirectHubSink(store), HubCheckpointStore(store)
        inbox = tmp_path / "inbox"
        inbox.mkdir()
        for seg in ("one", "two", "three"):
            meta, _ = _write_inbox_pair(inbox, seg)
            _legacy_receipt(cps, meta)
        asr = _FlakyOrStubTranscriber({})
        col = AudioCollector(AudioPaths(inbox_dir=inbox), transcriber=asr, max_transcribe_per_sync=1)
        for n in [1, 2, 3, 3]:
            assert run_collector(col, sink, cps).events_emitted == 0
            assert len(asr.calls) == n
        assert len(set(asr.calls)) == 3
        assert all(c["cursor"]["has_transcript"] is False for c in cps.get_all("audio").values())


@pytest.mark.parametrize("outcome,asr_done,text", [
    (True, True, ""),
    (False, True, ""),
    (True, False, "Metadata transcript"),
])
def test_legacy_terminal_receipt_upgrades_evidence_without_retranscription(
    tmp_path: Path, outcome: bool, asr_done: bool, text: str,
) -> None:
    with closing(HubStore(tmp_path / "hub")) as store:
        sink, cps = DirectHubSink(store), HubCheckpointStore(store)
        inbox = tmp_path / "inbox"
        inbox.mkdir()
        for name in ("a", "b"):
            meta, _ = _write_inbox_pair(inbox, name, transcript=text)
            _legacy_receipt(cps, meta, has_transcript=outcome, asr_done=asr_done)
        # Fingerprint upgrades have their own budget. New audio must not wait.
        _write_inbox_pair(inbox, "new")
        asr = _FlakyOrStubTranscriber({})
        col = AudioCollector(AudioPaths(inbox_dir=inbox), transcriber=asr, max_segments_per_sync=1)
        assert run_collector(col, sink, cps).events_emitted == 0
        assert asr.calls == ["new.m4a"]
        first = cps.get("audio", "inbox:a.json")["cursor"]
        assert first["assets"] and first["has_transcript"] is outcome and first["asr_done"] is asr_done
        assert "assets" not in cps.get("audio", "inbox:b.json")["cursor"]
        assert run_collector(col, sink, cps).events_emitted == 0
        assert cps.get("audio", "inbox:b.json")["cursor"]["assets"]
        assert run_collector(col, sink, cps).sources_unchanged == 3
        assert asr.calls == ["new.m4a"]


@pytest.mark.parametrize("mode", ["bad_digest", "no_digest", "wrong_id", "incomplete", "invalid_bool"])
def test_legacy_upgrade_requires_verified_identity_and_explicit_result(tmp_path: Path, mode: str) -> None:
    with closing(HubStore(tmp_path / "hub")) as store:
        sink, cps = DirectHubSink(store), HubCheckpointStore(store)
        inbox = tmp_path / "inbox"
        inbox.mkdir()
        meta, audio = _write_inbox_pair(inbox, "candidate")
        if mode == "bad_digest":
            audio.write_bytes(b"x" * audio.stat().st_size)
        if mode == "no_digest":
            payload = json.loads(meta.read_bytes())
            del payload["sha256"]
            meta.write_text(json.dumps(payload))
        _legacy_receipt(
            cps, meta, recording_id="other" if mode == "wrong_id" else meta.stem,
            has_transcript=0 if mode == "invalid_bool" else False, asr_done=mode != "incomplete",
        )
        asr = _FlakyOrStubTranscriber({})
        col = AudioCollector(AudioPaths(inbox_dir=inbox), transcriber=asr)
        receipt = run_collector(col, sink, cps)
        if mode == "bad_digest":
            assert receipt.skipped_errors == 1 and not asr.calls
            assert "assets" not in cps.get("audio", "inbox:candidate.json")["cursor"]
        else:
            assert asr.calls == [audio.name]
            assert cps.get("audio", "inbox:candidate.json")["cursor"]["asr_done"] is True


def test_legacy_audio_never_restores_deletions_or_replaces_verified_text(tmp_path: Path) -> None:
    with closing(HubStore(tmp_path / "hub")) as store:
        sink, cps = DirectHubSink(store), HubCheckpointStore(store)
        inbox = tmp_path / "inbox"
        inbox.mkdir()
        first, _ = _write_inbox_pair(inbox, "first")
        second, _ = _write_inbox_pair(inbox, "second")
        asr = _FlakyOrStubTranscriber({
            name: ASRResult(text="Original", spans=[], engine="stub")
            for name in ("first.m4a", "second.m4a")
        })
        col = AudioCollector(AudioPaths(inbox_dir=inbox), transcriber=asr)
        assert run_collector(col, sink, cps).created == 2
        rows = store.list_raw(sources=["voice"], agent=False)
        keep = next(r["id"] for r in rows if r["locator"].endswith("/first"))
        store.verify_voice_transcript(keep, verified_text="Owner correction")
        store.delete_raw_by_source("voice", "record-for-agent/cloudkit-inbox", "second")
        for meta in (first, second):
            _legacy_receipt(cps, meta)
            asr.responses[meta.stem + ".m4a"] = ASRResult(text="Retry", spans=[], engine="stub")
        assert run_collector(col, sink, cps).created == 0
        assert run_collector(col, sink, cps).events_emitted == 0
        left = store.list_raw(sources=["voice"], agent=False)
        assert len(left) == 1 and left[0]["id"] == keep
        assert store.get_raw(keep)["body_text"] == "Owner correction"


@pytest.mark.parametrize("transport", ["inbox", "icloud"])
def test_empty_metadata_never_certifies_fresh_asr(tmp_path: Path, transport: str) -> None:
    with closing(HubStore(tmp_path / "hub")) as store:
        folder = tmp_path / "recordings"
        inbox = folder if transport == "inbox" else folder / datetime.date.today().isoformat()
        inbox.mkdir(parents=True)
        paths = (AudioPaths(inbox_dir=inbox) if transport == "inbox"
                 else AudioPaths(icloud_recordings_dirs=[folder]))
        meta, audio = _write_inbox_pair(inbox, "blank")
        meta.write_text(json.dumps(dict(json.loads(meta.read_bytes()), humanVerified=True)))
        asr = _FlakyOrStubTranscriber({audio.name: ASRResult(text="From ASR", spans=[], engine="stub")})
        col = AudioCollector(paths, transcriber=asr, auto_download_icloud=False)
        assert run_collector(col, DirectHubSink(store), HubCheckpointStore(store)).created == 1
        row = store.list_raw(sources=["voice"], agent=False)[0]
        assert store.get_raw(row["id"])["context"]["transcript_status"] == "machine_asr"


@pytest.mark.parametrize("transport", ["library", "inbox", "icloud"])
def test_empty_upgrade_preserves_the_existing_transcript_and_origin(tmp_path: Path, transport: str) -> None:
    with closing(HubStore(tmp_path / "hub")) as store:
        sink, cps = DirectHubSink(store), HubCheckpointStore(store)
        folder = tmp_path / "recordings"
        if transport == "library":
            obj = folder / "objects" / "draft"
            obj.mkdir(parents=True)
            (obj / "draft.caf").write_bytes(b"synthetic audio")
            with closing(sqlite3.connect(folder / "library.sqlite3")) as db:
                db.executescript("""
                    CREATE TABLE recordings (id, session_id, sequence, started_at, ended_at, manifest_json);
                    CREATE TABLE transcripts (recording_id, transcript_json, search_text);
                    INSERT INTO recordings VALUES ('draft','sample',1,1765000000000,1765000060000,'{}');
                    INSERT INTO transcripts VALUES ('draft','{"text":"Keep draft","engine":"first"}','Keep draft');
                """)
            paths = AudioPaths(library_dir=folder)
        else:
            inbox = folder if transport == "inbox" else folder / datetime.date.today().isoformat()
            inbox.mkdir(parents=True)
            paths = (AudioPaths(inbox_dir=inbox) if transport == "inbox"
                     else AudioPaths(icloud_recordings_dirs=[folder]))
            meta, _ = _write_inbox_pair(inbox, "draft", transcript="Keep draft")
            meta.write_text(json.dumps(dict(json.loads(meta.read_bytes()), asr_engine="first")))
        asr = _FlakyOrStubTranscriber({})
        col = AudioCollector(paths, transcriber=asr, upgrade_apple_transcripts=True, auto_download_icloud=False)
        assert run_collector(col, sink, cps).created == 1
        row, = store.list_raw(sources=["voice"], agent=False)
        raw = store.get_raw(row["id"])
        assert raw["body_text"] == "Keep draft" and raw["context"]["asr_engine"] == "first"
        assert run_collector(col, sink, cps).events_emitted == 0
        assert len(asr.calls) == 1


@pytest.mark.parametrize("human", [True, False])
def test_legacy_transcript_upgrade_obeys_explicit_setting_and_owner_verification(tmp_path: Path, human: bool):
    with closing(HubStore(tmp_path / "hub")) as store:
        sink, cps = DirectHubSink(store), HubCheckpointStore(store)
        inbox = tmp_path / "inbox"
        inbox.mkdir()
        meta, audio = _write_inbox_pair(inbox, "prior", transcript="First draft")
        meta.write_text(json.dumps(dict(json.loads(meta.read_bytes()), humanVerified=human)))
        _legacy_receipt(cps, meta, has_transcript=True, asr_done=False)
        asr = _FlakyOrStubTranscriber({audio.name: ASRResult(text="Second draft", engine="new")})
        col = AudioCollector(AudioPaths(inbox_dir=inbox), transcriber=asr, upgrade_apple_transcripts=True)
        assert run_collector(col, sink, cps).events_emitted == int(not human)
        assert run_collector(col, sink, cps).events_emitted == 0
        assert asr.calls == ([] if human else [audio.name])
        if not human:
            raw = store.get_raw(store.list_raw(sources=["voice"], agent=False)[0]["id"])
            assert raw["body_text"] == "Second draft"
            assert raw["context"]["original_apple_transcript"] == "First draft"


@pytest.mark.parametrize("transport", ["inbox", "icloud"])
def test_later_upgrade_of_draft_retries_failure_then_stops(tmp_path: Path, transport: str) -> None:
    with closing(HubStore(tmp_path / "hub")) as store:
        sink, cps = DirectHubSink(store), HubCheckpointStore(store)
        folder = tmp_path / "recordings"
        inbox = folder if transport == "inbox" else folder / datetime.date.today().isoformat()
        inbox.mkdir(parents=True)
        paths = (AudioPaths(inbox_dir=inbox) if transport == "inbox"
                 else AudioPaths(icloud_recordings_dirs=[folder]))
        _, audio = _write_inbox_pair(inbox, "retry-optional", transcript="First draft")
        asr = _FlakyOrStubTranscriber({audio.name: RuntimeError("private input")})
        col = AudioCollector(paths, transcriber=asr, auto_download_icloud=False, auto_evict_after_ingest=False)
        assert run_collector(col, sink, cps).created == 1 and not asr.calls
        col.upgrade_apple_transcripts = True
        report = run_collector(col, sink, cps)
        assert report.skipped_errors == 1 and asr.calls == [audio.name]
        assert all(s not in str(report.errors) for s in ("private input", "retry-optional"))
        asr.responses[audio.name] = ASRResult(text="Better draft", engine="new")
        assert run_collector(col, sink, cps).updated == 1
        assert run_collector(col, sink, cps).events_emitted == 0
        assert asr.calls == [audio.name, audio.name]
        raw, = store.list_raw(sources=["voice"], agent=False)
        assert store.get_raw(raw["id"])["body_text"] == "Better draft"


def test_inbox_pure_silence_after_asr_is_checkpointed_once(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    _write_inbox_pair(inbox, "silent-1", transcript="")

    silence_asr = _FlakyOrStubTranscriber(
        {"silent-1.m4a": ASRResult(text="", spans=[], engine="sensevoice-test", audio_seconds=60.0)}
    )
    col = AudioCollector(AudioPaths(inbox_dir=inbox), transcriber=silence_asr)
    r1 = run_collector(col, sink, cps)
    assert r1.created == 0
    assert silence_asr.calls == ["silent-1.m4a"]
    cp = cps.get("audio", "inbox:silent-1.json")
    assert cp is not None and cp["cursor"]["asr_done"] is True

    # Pass 2: pure silence stays skipped without burning CPU again
    silence_asr.calls.clear()
    r2 = run_collector(col, sink, cps)
    assert r2.created == 0
    assert silence_asr.calls == []


def test_bounded_max_transcribe_per_sync_and_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CONTEXT_AUDIO_MAX_TRANSCRIBE_PER_SYNC", raising=False)
    assert AudioCollector().max_transcribe_per_sync == AudioCollector.DEFAULT_MAX_TRANSCRIBE_PER_SYNC

    monkeypatch.setenv("CONTEXT_AUDIO_MAX_TRANSCRIBE_PER_SYNC", "3")
    assert AudioCollector().max_transcribe_per_sync == 3

    monkeypatch.setenv("CONTEXT_AUDIO_MAX_TRANSCRIBE_PER_SYNC", "0")
    assert AudioCollector().max_transcribe_per_sync is None

    monkeypatch.delenv("CONTEXT_AUDIO_MAX_TRANSCRIBE_PER_SYNC", raising=False)

    store = HubStore(tmp_path / "hub")
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    responses: dict[str, ASRResult | Exception] = {}
    for idx in range(1, 6):
        sid = f"cap-{idx:02d}"
        _write_inbox_pair(inbox, sid, sequence=idx)
        responses[f"{sid}.m4a"] = ASRResult(text=f"第 {idx} 段内容", spans=[], engine="sensevoice-test")

    stub = _FlakyOrStubTranscriber(responses)
    col = AudioCollector(AudioPaths(inbox_dir=inbox), transcriber=stub, max_transcribe_per_sync=2)

    r1 = run_collector(col, sink, cps)
    assert r1.created == 2
    assert "asr_deferred=3" in r1.message

    r2 = run_collector(col, sink, cps)
    assert r2.created == 2
    assert "asr_deferred=1" in r2.message

    r3 = run_collector(col, sink, cps)
    assert r3.created == 1
    assert "asr_deferred=" not in r3.message
    assert len(store.list_raw(sources=["voice"], limit=10)) == 5


def test_audio_soak_report_iso_ended_at_gaps_and_status_json_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Simulate running companion process deterministically
    def _fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout="12345\n", stderr="")

    monkeypatch.setattr("context_collectors.audio.cloud_sync.subprocess.run", _fake_run)

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    comp_dir = tmp_path / "companion"
    comp_dir.mkdir()
    (comp_dir / "ck-engine-state.bin").write_bytes(b"engine-state")
    (comp_dir / "synced-ids.json").write_text('["iso-1", "iso-2"]', encoding="utf-8")

    now_dt = datetime.datetime.now(datetime.UTC)
    ended_iso = (now_dt - datetime.timedelta(seconds=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    started_iso = (now_dt - datetime.timedelta(seconds=80)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. Healthy baseline with ISO-8601 endedAt & clean status.json
    _write_inbox_pair(inbox, "iso-1", started_at=started_iso, ended_at=ended_iso, sequence=1)
    _write_inbox_pair(inbox, "iso-2", started_at=started_iso, ended_at=ended_iso, sequence=2)
    (comp_dir / "status.json").write_text(
        json.dumps(
            {
                "is_online": True,
                "last_error": "",
                "synced_count": 2,
                "updated_at": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        ),
        encoding="utf-8",
    )
    rep_ok = build_audio_soak_report(
        inbox_dir=inbox,
        companion_state_dir=comp_dir,
        since_hours=24.0,
        verify_sha256=True,
        probe_cloud=False,
    )
    assert rep_ok["healthy"] is True
    assert rep_ok["issues"] == []
    assert rep_ok["inbox"]["segments_recorded_in_window"] == 2
    assert rep_ok["inbox"]["delivery_latency_seconds"]["samples"] == 2
    assert rep_ok["inbox"]["delivery_latency_seconds"]["p50"] >= 15.0

    # 2. Recent CloudKit error in status.json -> healthy=False + cloudkit_error issue
    (comp_dir / "status.json").write_text(
        json.dumps(
            {
                "is_online": True,
                "last_error": "CKErrorDomain#4 | NSURLErrorDomain: -1001: The request timed out.",
                "synced_count": 2,
                "updated_at": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        ),
        encoding="utf-8",
    )
    rep_err = build_audio_soak_report(
        inbox_dir=inbox,
        companion_state_dir=comp_dir,
        since_hours=24.0,
        verify_sha256=True,
        probe_cloud=False,
    )
    assert rep_err["healthy"] is False
    assert any(item.startswith("cloudkit_error:") for item in rep_err["issues"])

    # 3. Clear status error, introduce sequence gap (sequence 1, 2, 5 -> missing 3, 4) -> healthy=False
    (comp_dir / "status.json").write_text(
        json.dumps(
            {
                "is_online": True,
                "last_error": "",
                "synced_count": 3,
                "updated_at": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        ),
        encoding="utf-8",
    )
    _write_inbox_pair(inbox, "iso-5", started_at=started_iso, ended_at=ended_iso, sequence=5)
    rep_gap = build_audio_soak_report(
        inbox_dir=inbox,
        companion_state_dir=comp_dir,
        since_hours=24.0,
        verify_sha256=True,
        probe_cloud=False,
    )
    assert rep_gap["healthy"] is False
    assert rep_gap["inbox"]["sequence_gap_sessions"] == 1
    assert any(item == "sequence_gaps:1_sessions_2_chunks" for item in rep_gap["issues"])


def test_default_watch_collectors_and_isolated_runtime_asr_provisioning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert service_mod.DEFAULT_WATCH_COLLECTORS == "ai_chat,browser,clipcontext,audio"

    data_dir = tmp_path / "data"
    (data_dir / "models" / "sensevoice").mkdir(parents=True)
    (data_dir / "models" / "sensevoice" / "model.onnx").write_bytes(b"onnx")
    assert service_mod._should_install_audio_asr(data_dir) is True

    fake_repo = tmp_path / "repo"
    (fake_repo / "dist" / "deliverables" / "python").mkdir(parents=True)
    fake_whl = fake_repo / "dist" / "deliverables" / "python" / "context_instrumentality-0.5.0b4-py3-none-any.whl"
    fake_whl.write_bytes(b"whl")

    # Case 1: Core install succeeds + [audio] extra succeeds
    calls: list[list[str]] = []

    def _fake_ok_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        if cmd[1] == "venv":
            py = Path(cmd[-1]) / "bin" / "python"
            py.parent.mkdir(parents=True, exist_ok=True)
            py.write_text("#!/bin/sh\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(service_mod.shutil, "which", lambda name: "/usr/bin/uv" if name == "uv" else None)
    monkeypatch.setattr(service_mod.subprocess, "run", _fake_ok_run)

    res_ok = service_mod.install_isolated_runtime(data_dir=data_dir, repo_root=fake_repo)
    assert res_ok["asr_requested"] is True
    assert res_ok["asr_installed"] is True
    assert res_ok["asr_install_error"] is None
    assert any(str(fake_whl) + "[audio]" in c for c in calls)

    # Case 2: [audio] extra fails offline -> non-fatal warning, core runtime still succeeds
    def _fake_offline_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if any(str(arg).endswith("[audio]") for arg in cmd):
            raise subprocess.CalledProcessError(1, cmd, stderr="offline: cannot resolve sherpa-onnx")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(service_mod.subprocess, "run", _fake_offline_run)
    res_offline = service_mod.install_isolated_runtime(data_dir=data_dir, repo_root=fake_repo)
    assert res_offline["asr_requested"] is True
    assert res_offline["asr_installed"] is False
    assert "offline" in (res_offline["asr_install_error"] or "")


def test_native_macos_swift_guards_audio_watch_voice_counts_and_periodic_calendar() -> None:
    eng_swift = (_REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp/EngineManager.swift").read_text(
        encoding="utf-8"
    )
    state_swift = (_REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp/AppState.swift").read_text(
        encoding="utf-8"
    )

    assert 'static let defaultWatchCollectors = "ai_chat,browser,clipcontext,audio"' in eng_swift
    assert "syncSession" in eng_swift

    assert 'case "voice": c.voice = ch.total' in state_swift
    assert 'triggerCollectorSync("ai_chat")' in state_swift
    assert 'triggerCollectorSync("audio")' in state_swift
    assert "periodicCalendarSyncInterval" in state_swift
    assert "maybeRunPeriodicCalendarSync()" in state_swift
    assert 'isConnectorEnabled("calendar.local")' in state_swift
    assert "defaultPrivacyTier" not in state_swift
    assert "promptIfNeeded: false" in state_swift


def test_stale_deleted_tmpdir_self_heals_for_browser_asr_and_launchctl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deleted inherited TMPDIR must never break browser snapshots, audio PCM decoding, or launchctl calls."""
    import tempfile

    from context_collectors import browser as browser_mod
    from context_collectors.audio import asr as asr_mod

    ghost_dir = tmp_path / "vanished-session-tmp"
    ghost_dir.mkdir()
    monkeypatch.setenv("TMPDIR", str(ghost_dir))
    monkeypatch.setenv("TEMP", str(ghost_dir))
    monkeypatch.setenv("TMP", str(ghost_dir))
    # Simulate Python having already cached the ephemeral TMPDIR before it was deleted
    monkeypatch.setattr(tempfile, "tempdir", str(ghost_dir))
    ghost_dir.rmdir()

    # 1. Browser SQLite snapshot must self-heal and succeed
    src_db = tmp_path / "History"
    conn = sqlite3.connect(src_db)
    conn.execute("CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT)")
    conn.execute("INSERT INTO urls VALUES (1, 'https://example.com')")
    conn.commit()
    conn.close()

    rows = browser_mod._snapshot_sqlite_run(
        src_db,
        lambda c: [r["url"] for r in c.execute("SELECT url FROM urls").fetchall()],
    )
    assert rows == ["https://example.com"]

    # 2. Audio PCM decode temp path must self-heal even if TMPDIR vanishes again mid-process
    # (decode_audio_to_pcm16k requires optional [audio] extra numpy; verify core self-heal unconditionally
    # and full PCM decode when numpy is installed).
    import importlib.util

    from context_hub.atomic_io import ensure_valid_tempdir

    ghost_dir2 = tmp_path / "vanished-session-tmp-2"
    monkeypatch.setenv("TMPDIR", str(ghost_dir2))
    monkeypatch.setattr(tempfile, "tempdir", str(ghost_dir2))
    healed = ensure_valid_tempdir()
    assert Path(healed).is_dir() and str(healed) != str(ghost_dir2)

    if importlib.util.find_spec("numpy") is not None:
        monkeypatch.setenv("TMPDIR", str(ghost_dir2))
        monkeypatch.setattr(tempfile, "tempdir", str(ghost_dir2))
        fake_m4a = tmp_path / "clip.m4a"
        fake_m4a.write_bytes(b"not-a-real-m4a")

        def _fake_decode(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            import wave

            out_wav = Path(cmd[-1])
            with wave.open(str(out_wav), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(b"\x00\x00" * 160)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        monkeypatch.setattr(asr_mod.shutil, "which", lambda name: "/usr/bin/afconvert" if name == "afconvert" else None)
        monkeypatch.setattr(asr_mod.subprocess, "run", _fake_decode)
        samples, sr = asr_mod.decode_audio_to_pcm16k(fake_m4a)
        assert sr == 16000 and len(samples) == 160

    # 3. launchctl invocation must strip ephemeral TMPDIR/TEMP/TMP so LaunchAgents never inherit dead session paths
    captured_env: dict[str, str] = {}

    def _fake_launchctl(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_env.update(kwargs.get("env") or {})
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setenv("TMPDIR", str(ghost_dir2))
    monkeypatch.setattr(service_mod.subprocess, "run", _fake_launchctl)
    rc, _, _ = service_mod._run_launchctl(["print", "gui/501/app.rawmemory.collectors"])
    assert rc == 0
    assert "TMPDIR" not in captured_env and "TEMP" not in captured_env and "TMP" not in captured_env

    # 4. Plugin environment builder must also scrub vanished TMPDIR/TEMP/TMP
    from context_eval.plugin_manager import build_sanitized_plugin_env

    p_env = build_sanitized_plugin_env(
        data_dir=tmp_path,
        workbench_url="http://127.0.0.1:8765",
        plugin_dir=tmp_path,
        config_path=tmp_path / "cfg.json",
        source_env={"PATH": "/usr/bin", "TMPDIR": str(ghost_dir2), "TEMP": str(ghost_dir2)},
    )
    assert "TMPDIR" not in p_env and "TEMP" not in p_env


