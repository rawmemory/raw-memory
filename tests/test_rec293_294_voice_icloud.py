"""Comprehensive tests for REC-293 & REC-294: Voice iCloud pending detection, wait semantics,
atomic policy config, two-phase download, safe post-L0/checkpoint eviction, controlled historical
backfill APIs, and JSDOM Workbench Voice modal UX.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from context_collectors.audio import AudioCollector, AudioPaths
from context_collectors.audio.icloud import (
    DEFAULT_AUDIO_ICLOUD_CONFIG,
    default_audio_icloud_config_path,
    evict_ingested_icloud_audio,
    load_audio_icloud_config,
    save_audio_icloud_config,
)
from context_collectors.runtime import DirectHubSink, HubCheckpointStore
from context_eval.workbench import create_workbench_app
from context_hub.store import HubStore

_REPO_ROOT = Path(__file__).resolve().parents[1]
T0 = 1_796_950_000_000


class _DatalessStat:
    st_flags = 0x40000060

    def __init__(self, info: os.stat_result) -> None:
        self._info = info

    def __getattr__(self, name: str) -> Any:
        return getattr(self._info, name)


def _write_sidecar(
    day_dir: Path,
    stem: str,
    *,
    rec_id: str,
    transcript: str = "我们在花园里讨论了明天的计划",
    audio_bytes: bytes | None = None,
    **extra: Any,
) -> tuple[Path, Path | None]:
    day_dir.mkdir(parents=True, exist_ok=True)
    audio_path: Path | None = None
    manifest: dict[str, Any] = {
        "id": rec_id,
        "startedAt": T0,
        "endedAt": T0 + 60_000,
        "sourceDevice": "iphone",
        "transcript": transcript,
        **extra,
    }
    if audio_bytes is not None:
        audio_path = day_dir / f"{stem}.m4a"
        audio_path.write_bytes(audio_bytes)
        manifest["fileName"] = audio_path.name
        manifest["sha256"] = hashlib.sha256(audio_bytes).hexdigest()
        manifest["byteCount"] = len(audio_bytes)
    meta_path = day_dir / f"{stem}.json"
    meta_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return meta_path, audio_path


# ---------------------------------------------------------------------------
# REC-293: Pending Detection, Structured voice_icloud Summary & Wait Semantics
# ---------------------------------------------------------------------------


def test_rec293_no_stale_icloud_stub_count_and_mixed_local_pending_surfaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REC-293 #1: Remove nonexistent icloud_stub_count; surface pending counts even when metadata_local > 0."""
    src_text = (
        _REPO_ROOT / "packages/eval/src/context_eval/workbench_channels_vault.py"
    ).read_text(encoding="utf-8")
    assert "icloud_stub_count" not in src_text

    HubStore(tmp_path)
    today = datetime.date.today()
    rec_root = tmp_path / "Recordings"
    day_today = rec_root / today.isoformat()
    day_yest = rec_root / (today - datetime.timedelta(days=1)).isoformat()
    day_old = rec_root / (today - datetime.timedelta(days=20)).isoformat()

    # 2 local segments yesterday, 3 dataless segments today, 4 dataless historical segments 20d ago
    for idx in range(2):
        _write_sidecar(day_yest, f"09-0{idx}-00_loc", rec_id=f"loc-{idx}", audio_bytes=b"local-audio")

    dataless_paths: set[Path] = set()
    for idx in range(3):
        m, a = _write_sidecar(day_today, f"10-0{idx}-00_new", rec_id=f"new-{idx}", audio_bytes=b"new-audio")
        dataless_paths.add(m)
        assert a is not None
        dataless_paths.add(a)
    for idx in range(4):
        m, a = _write_sidecar(day_old, f"08-0{idx}-00_old", rec_id=f"old-{idx}", audio_bytes=b"old-audio")
        dataless_paths.add(m)
        assert a is not None
        dataless_paths.add(a)

    monkeypatch.setenv("CONTEXT_AUDIO_ICLOUD_DIR", str(rec_root))
    orig_stat = Path.stat

    def _fake_stat(path: Path, **kwargs: Any) -> Any:
        val = orig_stat(path, **kwargs)
        return _DatalessStat(val) if path in dataless_paths else val

    monkeypatch.setattr(Path, "stat", _fake_stat)

    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
    with TestClient(app) as client:
        payload = client.get("/api/channels/warehouse-summary?refresh=true").json()

    top_ic = payload["voice_icloud"]
    voice_row = next(s for s in payload["sources"] if s["source"] == "voice")
    row_ic = voice_row["voice_icloud"]
    assert top_ic == row_ic
    assert row_ic["has_icloud_dir"] is True
    assert row_ic["metadata_local"] == 2
    assert row_ic["audio_local"] == 2
    assert row_ic["metadata_pending_download"] == 7
    assert row_ic["audio_pending_download"] == 7
    assert row_ic["recent_pending_download"] == 3
    assert row_ic["historical_pending_download"] == 4
    assert row_ic["pending_count"] == 7

    # CRITICAL REC-293 FIX: Even though metadata_local == 2 > 0, Voice MUST report 待下载 (never silent ok)
    assert voice_row["health_state"] == "warn"
    assert voice_row["health_kind"] == "icloud_waiting"
    assert voice_row["health_label"] == "待下载"
    disp = voice_row["health_display_message"]
    assert "7" in disp and "3" in disp and "4" in disp and "访达" in disp
    assert "created=" not in disp and "icloud_pending_download" not in disp

    # Also verify audio-only pending (metadata_local > 0, metadata_pending == 0, audio_pending > 0)
    dataless_paths.clear()
    for idx in range(3):
        dataless_paths.add(day_today / f"10-0{idx}-00_new.m4a")
    with TestClient(app) as client:
        payload_audio_only = client.get("/api/channels/warehouse-summary?refresh=true").json()
    v_audio = next(s for s in payload_audio_only["sources"] if s["source"] == "voice")
    assert v_audio["voice_icloud"]["metadata_local"] == 9
    assert v_audio["voice_icloud"]["metadata_pending_download"] == 0
    assert v_audio["voice_icloud"]["audio_pending_download"] == 3
    assert v_audio["voice_icloud"]["pending_count"] == 3
    assert v_audio["health_state"] == "warn"
    assert v_audio["health_kind"] == "icloud_waiting"
    assert v_audio["health_label"] == "待下载"
    assert "3" in v_audio["health_display_message"]


def test_rec293_wait_state_semantics_vs_real_collector_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REC-293 #3: Pure iCloud wait emits structured icloud_wait_state without masking real errors."""
    today = datetime.date.today()
    rec_root = tmp_path / "Recordings"
    day_yest = rec_root / (today - datetime.timedelta(days=1)).isoformat()
    day_today = rec_root / today.isoformat()

    _write_sidecar(day_yest, "09-00-00_done", rec_id="done-1", audio_bytes=b"ok-audio")
    new_meta, new_audio = _write_sidecar(day_today, "11-00-00_new", rec_id="new-1", audio_bytes=b"new-audio")
    assert new_audio is not None

    store = HubStore(tmp_path)
    sink = DirectHubSink(store)
    cp = HubCheckpointStore(store)
    col = AudioCollector(
        AudioPaths(inbox_dir=tmp_path / "inbox", icloud_recordings_dirs=[rec_root]),
        asr_mode="existing_only",
        auto_download_icloud=False,
    )

    # First sync ingests yesterday's local recording
    orig_stat = Path.stat
    dataless = {new_meta, new_audio}

    def _fake_stat(path: Path, **kwargs: Any) -> Any:
        val = orig_stat(path, **kwargs)
        return _DatalessStat(val) if path in dataless else val

    with monkeypatch.context() as mp:
        mp.setattr(Path, "stat", _fake_stat)
        r1 = col.sync(sink, cp)
        assert r1.created == 1
        # Second sync: created=0, yesterday is local & checkpointed, today's recent meta is still dataless
        r2 = col.sync(sink, cp)
        assert r2.created == 0
        assert r2.skipped_errors == 0
        assert r2.status == "degraded"
        assert "waiting for iCloud metadata" in r2.message
        assert r2.watermark is not None and "icloud_wait_state=waiting_download" in r2.watermark

    # Verify Workbench distinguishes pure icloud_waiting vs real collector failure
    now_t = int(time.time() * 1000)
    conn = sqlite3.connect(str(tmp_path / "hub.sqlite3"))
    conn.execute(
        "INSERT OR REPLACE INTO collector_status (collector, source, status, watermark, message, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        (
            "audio",
            "voice",
            "degraded",
            "icloud_wait_state=syncing icloud_pending_download=4 icloud_downloads_requested=4",
            "Audio waiting for iCloud metadata (sensevoice-small): created=0, existing=0, skipped_errors=0, icloud_pending_download=4",
            now_t,
        ),
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("CONTEXT_AUDIO_ICLOUD_DIR", str(tmp_path / "empty_ic"))
    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
    with TestClient(app) as client:
        p_wait = client.get("/api/channels/warehouse-summary?refresh=true").json()
    v_wait = next(s for s in p_wait["sources"] if s["source"] == "voice")
    assert v_wait["health_kind"] == "icloud_waiting"
    assert v_wait["health_label"] == "待下载"

    # Real error with non-zero skipped_errors must stay classified as health_kind="error"
    conn = sqlite3.connect(str(tmp_path / "hub.sqlite3"))
    conn.execute(
        "INSERT OR REPLACE INTO collector_status (collector, source, status, watermark, message, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        (
            "audio",
            "voice",
            "degraded",
            "icloud_unverified=2",
            "Audio synced (sensevoice-small): created=0, existing=0, skipped_errors=2, icloud_unverified=2",
            now_t + 1000,
        ),
    )
    conn.commit()
    conn.close()
    with TestClient(app) as client:
        p_err = client.get("/api/channels/warehouse-summary?refresh=true").json()
    v_err = next(s for s in p_err["sources"] if s["source"] == "voice")
    assert v_err["health_kind"] == "error"
    assert v_err["health_label"] == "同步异常"


# ---------------------------------------------------------------------------
# REC-294: Atomic Policy Config, Two-Phase Download & Byte Budget
# ---------------------------------------------------------------------------


def test_rec294_atomic_policy_config_and_fail_closed_corrupt_backup(tmp_path: Path) -> None:
    """REC-294: audio_icloud_config.json uses atomic 0o600 writes and fails closed with .corrupt-* backup."""
    cfg_path = default_audio_icloud_config_path(tmp_path)
    assert load_audio_icloud_config(cfg_path) == DEFAULT_AUDIO_ICLOUD_CONFIG
    assert DEFAULT_AUDIO_ICLOUD_CONFIG["auto_evict_after_ingest"] is False
    assert DEFAULT_AUDIO_ICLOUD_CONFIG["auto_download_recent"] is True
    assert DEFAULT_AUDIO_ICLOUD_CONFIG["recent_window_days"] == 7

    saved = save_audio_icloud_config(
        cfg_path,
        {
            "auto_download_recent": True,
            "recent_window_days": 999,  # clamped to 30
            "max_downloads_per_sync": 5,
            "max_download_bytes_per_sync": 10_485_760,
            "auto_evict_after_ingest": True,
            "keep_local_days": 5,
        },
    )
    assert saved["recent_window_days"] == 30
    assert saved["max_downloads_per_sync"] == 5
    assert saved["auto_evict_after_ingest"] is True
    assert saved["keep_local_days"] == 5
    assert (cfg_path.stat().st_mode & 0o777) == 0o600
    assert not list(tmp_path.glob("*.tmp"))

    # AudioCollector wired with data_dir reads the saved config, while explicit args override
    col_cfg = AudioCollector(data_dir=tmp_path)
    assert col_cfg.icloud_auto_download_days == 30
    assert col_cfg.max_icloud_downloads_per_sync == 5
    assert col_cfg.auto_evict_after_ingest is True
    assert col_cfg.keep_local_days == 5

    col_override = AudioCollector(
        data_dir=tmp_path,
        icloud_auto_download_days=3,
        auto_evict_after_ingest=False,
        keep_local_days=14,
    )
    assert col_override.icloud_auto_download_days == 3
    assert col_override.auto_evict_after_ingest is False
    assert col_override.keep_local_days == 14

    # Corrupt JSON fails closed (both auto_download_recent & auto_evict_after_ingest False) + creates backup
    cfg_path.write_text("{broken json!!!", encoding="utf-8")
    corrupt_loaded = load_audio_icloud_config(cfg_path)
    assert corrupt_loaded["auto_download_recent"] is False
    assert corrupt_loaded["auto_evict_after_ingest"] is False
    backups = list(tmp_path.glob("audio_icloud_config.json.corrupt-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "{broken json!!!"


def test_rec294_two_phase_metadata_first_byte_budget_and_historical_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REC-294: Metadata-first fetches ~1KB JSON before audio, skips silence/done, honors byte budget, never pulls historical."""
    today = datetime.date.today()
    rec_root = tmp_path / "Recordings"
    day_now = rec_root / today.isoformat()
    day_old = rec_root / (today - datetime.timedelta(days=25)).isoformat()

    # Segment 1: both meta & audio dataless, speechRatio=0.01 (pure silence!)
    m_sil, a_sil = _write_sidecar(
        day_now, "10-00-00_sil", rec_id="sil-1", transcript="", speechRatio=0.01, audio_bytes=b"x" * 2000
    )
    # Segment 2: both meta & audio dataless, needs ASR
    m_need, a_need = _write_sidecar(
        day_now, "11-00-00_need", rec_id="need-1", transcript="", speechRatio=0.5, audio_bytes=b"y" * 2000
    )
    # Segment 3: local meta, huge audio exceeding byte budget
    _m_big, a_big = _write_sidecar(
        day_now, "12-00-00_big", rec_id="big-1", transcript="", speechRatio=0.5, audio_bytes=b"z" * 50_000
    )
    # Historical segment (25 days ago) — MUST NOT be downloaded by regular sync
    m_hist, a_hist = _write_sidecar(
        day_old, "08-00-00_hist", rec_id="hist-1", transcript="", speechRatio=0.5, audio_bytes=b"h" * 1000
    )
    assert a_sil and a_need and a_big and a_hist

    dataless: set[Path] = {m_sil, a_sil, m_need, a_need, a_big, m_hist, a_hist}
    orig_stat = Path.stat

    def _fake_stat(path: Path, **kwargs: Any) -> Any:
        val = orig_stat(path, **kwargs)
        return _DatalessStat(val) if path in dataless else val

    requested: list[Path] = []

    def _fake_dl(paths: list[Path], base: Path) -> int:
        assert base == rec_root
        requested.extend(paths)
        return len(paths)

    store = HubStore(tmp_path / "hub")
    sink = DirectHubSink(store)
    cp = HubCheckpointStore(store)
    col = AudioCollector(
        AudioPaths(inbox_dir=tmp_path / "inbox", icloud_recordings_dirs=[rec_root]),
        asr_mode="existing_only",
        auto_download_icloud=True,
        icloud_auto_download_days=7,
        max_icloud_downloads_per_sync=10,
        max_icloud_download_bytes_per_sync=5_000,
        icloud_metadata_first=True,
        download_requester=_fake_dl,
    )

    with monkeypatch.context() as mp:
        mp.setattr(Path, "stat", _fake_stat)
        # doctor() & recording_inventory() MUST remain strictly read-only
        doc = col.doctor()
        assert requested == []
        inv_entry = doc["icloud_recordings"][0]
        assert inv_entry["recent_pending_download"] == 3
        assert inv_entry["historical_pending_download"] == 1

        # Phase 1: metadata_first requests ONLY .json placeholders for m_sil & m_need;
        # a_big (50KB > 5KB budget) is skipped; m_hist/a_hist (25d old) are NEVER requested!
        col.sync(sink, cp)
        assert set(requested) == {m_need, m_sil}
        assert a_sil not in requested
        assert a_need not in requested
        assert a_big not in requested
        assert m_hist not in requested and a_hist not in requested

        # Phase 2: simulate metadata materialized -> pure-silence a_sil is SKIPPED, ONLY a_need (2KB <= 5KB) requested!
        dataless.discard(m_sil)
        dataless.discard(m_need)
        requested.clear()
        col.sync(sink, cp)
        assert set(requested) == {a_need}
        assert a_sil not in requested
        assert a_big not in requested
        assert m_hist not in requested


# ---------------------------------------------------------------------------
# REC-294: Safe Post-Ingest Local Space Eviction & Hard Red Lines
# ---------------------------------------------------------------------------


def test_rec294_evict_path_safety_and_non_icloud_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """evict_ingested_icloud_audio enforces safe_directory, non-symlink, YYYY-MM-DD/*.{m4a,caf}, and macOS iCloud root."""
    # Non-iCloud local folder MUST be refused when require_icloud_root=True
    local_root = tmp_path / "PlainLocalRecordings"
    local_day = local_root / "2026-12-10"
    local_day.mkdir(parents=True)
    local_audio = local_day / "clip.m4a"
    local_audio.write_bytes(b"local-only-audio")

    cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("context_collectors.audio.icloud.shutil.which", lambda _: "/usr/bin/brctl")
    monkeypatch.setattr("context_collectors.audio.icloud.subprocess.run", _fake_run)
    monkeypatch.setattr("context_collectors.audio.icloud.sys.platform", "darwin")

    assert evict_ingested_icloud_audio([local_audio], local_root, require_icloud_root=True) == 0
    assert cmds == []
    assert local_audio.exists()

    # Valid macOS iCloud path structure: Library/Mobile Documents/.../Recordings/YYYY-MM-DD/*.m4a
    ic_root = (
        tmp_path / "Library" / "Mobile Documents" / "iCloud~app~RecordForAgent" / "Documents" / "Recordings"
    )
    day_ok = ic_root / "2026-12-10"
    day_ok.mkdir(parents=True)
    good_m4a = day_ok / "ok.m4a"
    good_m4a.write_bytes(b"verified-audio")
    good_json = day_ok / "ok.json"
    good_json.write_text("{}", encoding="utf-8")
    good_txt = day_ok / "ok.txt"
    good_txt.write_text("hello", encoding="utf-8")

    outside = tmp_path / "outside.m4a"
    outside.write_bytes(b"secret")
    sym_audio = day_ok / "sym.m4a"
    sym_audio.symlink_to(outside)

    bad_dir = ic_root / "archive"
    bad_dir.mkdir()
    arch_audio = bad_dir / "old.m4a"
    arch_audio.write_bytes(b"arch")

    sym_day = ic_root / "2026-12-09"
    real_other = tmp_path / "other"
    real_other.mkdir()
    (real_other / "evil.m4a").write_bytes(b"evil")
    sym_day.symlink_to(real_other)

    cnt = evict_ingested_icloud_audio(
        [
            good_m4a,
            good_json,  # metadata MUST NEVER be evicted
            good_txt,  # transcript MUST NEVER be evicted
            sym_audio,  # symlink MUST be rejected
            outside,  # outside root MUST be rejected
            ic_root / ".." / "outside.m4a",  # traversal MUST be rejected
            arch_audio,  # non-date folder MUST be rejected
            sym_day / "evil.m4a",  # symlinked day dir MUST be rejected
        ],
        ic_root,
        require_icloud_root=True,
    )
    assert cnt == 1
    assert cmds == [["/usr/bin/brctl", "evict", "--", str(good_m4a.resolve())]]
    # Must NEVER unlink files directly
    assert good_m4a.exists()
    assert good_json.exists()


def test_rec294_eviction_hard_red_line_ordering_and_keep_local_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HARD RED LINE: Eviction runs ONLY AFTER SHA-256 verification + durable L0 commit (0 spool) + checkpoint persistence."""
    today = datetime.date.today()
    rec_root = tmp_path / "Recordings"
    day_old = rec_root / (today - datetime.timedelta(days=5)).isoformat()
    day_recent = rec_root / today.isoformat()

    # 1. Verified old segment (5d ago -> older than keep_local_days=3)
    m_old, a_old = _write_sidecar(day_old, "09-00-00_old", rec_id="old-verified", audio_bytes=b"old-verified-bytes")
    # 2. Verified recent segment (today -> protected by keep_local_days=3)
    _m_rec, a_rec = _write_sidecar(day_recent, "10-00-00_rec", rec_id="rec-verified", audio_bytes=b"rec-verified-bytes")
    # 3. Unverified old segment (no sha256 -> MUST NOT be evicted)
    m_unv, _ = _write_sidecar(day_old, "08-00-00_unv", rec_id="old-unverified", audio_bytes=None)
    a_unv = day_old / "08-00-00_unv.m4a"
    a_unv.write_bytes(b"unhashed-audio")
    assert a_old and a_rec and m_old and m_unv

    store = HubStore(tmp_path / "hub")
    sink = DirectHubSink(store)
    cp = HubCheckpointStore(store)

    # Guard A: Default auto_evict_after_ingest=False NEVER evicts
    evicted_calls: list[list[Path]] = []
    col_default = AudioCollector(
        AudioPaths(inbox_dir=tmp_path / "inbox", icloud_recordings_dirs=[rec_root]),
        asr_mode="existing_only",
        auto_download_icloud=False,
        evict_requester=lambda paths, _: (evicted_calls.append(list(paths)), len(paths))[1],
    )
    assert col_default.auto_evict_after_ingest is False
    r_def = col_default.sync(sink, cp)
    assert r_def.created == 3
    assert evicted_calls == []

    # Guard B: Offline spool (spooled > 0, L0 not committed) MUST NOT evict
    store2 = HubStore(tmp_path / "hub2")
    sink2 = DirectHubSink(store2)
    cp2 = HubCheckpointStore(store2)
    evicted_calls.clear()

    def _spooled_emit(collector_name: str, events: list[Any]) -> dict[str, int]:
        return {"created": 0, "existing": 0, "updated": 0, "spooled": len(events)}

    monkeypatch.setattr(sink2, "emit_batch", _spooled_emit)
    col_evict = AudioCollector(
        AudioPaths(inbox_dir=tmp_path / "inbox", icloud_recordings_dirs=[rec_root]),
        asr_mode="existing_only",
        auto_download_icloud=False,
        auto_evict_after_ingest=True,
        keep_local_days=3,
        evict_requester=lambda paths, _: (evicted_calls.append(list(paths)), len(paths))[1],
    )
    col_evict.sync(sink2, cp2)
    assert evicted_calls == []
    spooled_cp = cp2.get("audio", f"icloud:{rec_root}/{day_old.name}/{m_old.name}")
    assert spooled_cp is not None and spooled_cp["cursor"].get("l0_committed") is False
    # 2nd sync pass while still spooled MUST NOT bypass L0 red line via deferred_evict_items!
    col_evict.sync(sink2, cp2)
    assert evicted_calls == []

    # Guard C: Checkpoint persistence failure MUST prevent eviction
    store3 = HubStore(tmp_path / "hub3")
    sink3 = DirectHubSink(store3)
    cp3 = HubCheckpointStore(store3)
    evicted_calls.clear()

    def _fail_cp(*args: Any, **kwargs: Any) -> Any:
        raise OSError("disk full during checkpoint")

    monkeypatch.setattr(cp3, "put", _fail_cp)
    with pytest.raises(OSError, match="disk full"):
        col_evict.sync(sink3, cp3)
    assert evicted_calls == []

    # Guard D: Full success enforces EXACT sequence: emit_batch -> checkpoints.put -> evict_requester,
    # evicting ONLY a_old (verified & older than keep_local_days=3), preserving a_rec & a_unv!
    store4 = HubStore(tmp_path / "hub4")
    sink4 = DirectHubSink(store4)
    cp4 = HubCheckpointStore(store4)
    timeline: list[str] = []
    orig_emit = sink4.emit_batch
    orig_put = cp4.put

    def _traced_emit(collector_name: str, events: list[Any]) -> dict[str, int]:
        timeline.append("emit_batch")
        return orig_emit(collector_name, events)

    def _traced_put(collector_name: str, source_key: str, **kwargs: Any) -> dict[str, Any]:
        timeline.append(f"checkpoint:{source_key}")
        return orig_put(collector_name, source_key, **kwargs)

    evicted_paths: list[Path] = []

    def _traced_evict(paths: list[Path], base: Path) -> int:
        assert base == rec_root
        timeline.append("evict")
        evicted_paths.extend(paths)
        return len(paths)

    monkeypatch.setattr(sink4, "emit_batch", _traced_emit)
    monkeypatch.setattr(cp4, "put", _traced_put)
    col_traced = AudioCollector(
        AudioPaths(inbox_dir=tmp_path / "inbox", icloud_recordings_dirs=[rec_root]),
        asr_mode="existing_only",
        auto_download_icloud=False,
        auto_evict_after_ingest=True,
        keep_local_days=3,
        evict_requester=_traced_evict,
    )
    rep = col_traced.sync(sink4, cp4)
    assert rep.created == 3
    assert "icloud_audio_evicted=1" in rep.message
    assert evicted_paths == [a_old]
    assert a_rec not in evicted_paths
    assert a_unv not in evicted_paths

    # Verify strict ordering: emit_batch AND winner+dedup checkpoints all occurred BEFORE evict!
    evict_idx = timeline.index("evict")
    emit_idx = timeline.index("emit_batch")
    old_cp_key = f"checkpoint:icloud:{rec_root}/{day_old.name}/{m_old.name}"
    old_cp_idx = timeline.index(old_cp_key)
    dedup_cp_idx = timeline.index(f"checkpoint:icloud-dedup:{rec_root}")
    assert emit_idx < old_cp_idx < dedup_cp_idx < evict_idx

    # Post-evict checkpoint marks evicted_after_ingest=True; subsequent sync NEVER re-downloads a_old!
    saved_cp = cp4.get("audio", f"icloud:{rec_root}/{day_old.name}/{m_old.name}")
    assert saved_cp is not None and saved_cp["cursor"].get("evicted_after_ingest") is True
    dl_calls: list[Path] = []
    col_next = AudioCollector(
        AudioPaths(inbox_dir=tmp_path / "inbox", icloud_recordings_dirs=[rec_root]),
        asr_mode="existing_only",
        auto_download_icloud=True,
        icloud_auto_download_days=30,
        download_requester=lambda paths, _: (dl_calls.extend(paths), len(paths))[1],
    )
    orig_stat = Path.stat

    def _stat_old_evicted(path: Path, **kwargs: Any) -> Any:
        val = orig_stat(path, **kwargs)
        return _DatalessStat(val) if path == a_old else val

    with monkeypatch.context() as mp:
        mp.setattr(Path, "stat", _stat_old_evicted)
        r_next = col_next.sync(sink4, cp4)
        assert r_next.status == "ok"
        assert dl_calls == []


# ---------------------------------------------------------------------------
# REC-294: Workbench Local-Only Policy & Controlled Historical Backfill APIs
# ---------------------------------------------------------------------------


def test_rec294_workbench_policy_and_controlled_historical_backfill_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REC-294: Policy GET/POST, bounded historical backfill start/pause/cancel, L3 routing & localhost security."""
    today = datetime.date.today()
    rec_root = tmp_path / "Recordings"
    day_now = rec_root / today.isoformat()
    day_hist = rec_root / (today - datetime.timedelta(days=15)).isoformat()

    dataless: set[Path] = set()
    for i in range(2):
        m, a = _write_sidecar(day_now, f"10-0{i}-00_rec", rec_id=f"r-{i}", audio_bytes=b"rec-audio")
        dataless.add(m)
        assert a
        dataless.add(a)
    for i in range(5):
        m, a = _write_sidecar(day_hist, f"08-0{i}-00_hist", rec_id=f"h-{i}", audio_bytes=b"hist-audio")
        dataless.add(m)
        assert a
        dataless.add(a)

    monkeypatch.setenv("CONTEXT_AUDIO_ICLOUD_DIR", str(rec_root))
    orig_stat = Path.stat

    def _fake_stat(path: Path, **kwargs: Any) -> Any:
        val = orig_stat(path, **kwargs)
        return _DatalessStat(val) if path in dataless else val

    dl_requested: list[Path] = []

    def _fake_request_downloads(paths: list[Path], base: Path, **_kwargs: Any) -> int:
        dl_requested.extend(paths)
        return len(paths)

    monkeypatch.setattr(Path, "stat", _fake_stat)
    monkeypatch.setattr("context_collectors.audio.collector.request_icloud_downloads", _fake_request_downloads)

    HubStore(tmp_path)
    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)

    with TestClient(app) as client:
        # Localhost security: cross-origin, Origin: null, and browser extension MUST be blocked (403)
        ext_origin = "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        for ep in ("/api/channels/voice/icloud-policy", "/api/channels/voice/icloud-backfill"):
            assert client.get(ep, headers={"Origin": "https://evil.example"}).status_code == 403
            assert client.get(ep, headers={"Origin": "null"}).status_code == 403
            assert client.get(ep, headers={"Origin": ext_origin}).status_code == 403

        # GET policy is strictly read-only (triggers ZERO downloads)
        r_pol = client.get("/api/channels/voice/icloud-policy")
        assert r_pol.status_code == 200
        d_pol = r_pol.json()
        assert d_pol["ok"] is True
        assert d_pol["policy"]["recent_window_days"] == 7
        assert d_pol["policy"]["auto_evict_after_ingest"] is False
        assert d_pol["voice_icloud"]["recent_pending_download"] == 2
        assert d_pol["voice_icloud"]["historical_pending_download"] == 5
        assert dl_requested == []

        # POST policy persists atomically with mode 0o600
        r_upd = client.post(
            "/api/channels/voice/icloud-policy",
            json={
                "auto_download_recent": True,
                "recent_window_days": 10,
                "max_downloads_per_sync": 6,
                "auto_evict_after_ingest": True,
                "keep_local_days": 5,
            },
        )
        assert r_upd.status_code == 200
        assert r_upd.json()["policy"]["recent_window_days"] == 10
        assert r_upd.json()["policy"]["auto_evict_after_ingest"] is True
        assert r_upd.json()["policy"]["keep_local_days"] == 5
        cfg_file = tmp_path / "audio_icloud_config.json"
        assert cfg_file.is_file() and (cfg_file.stat().st_mode & 0o777) == 0o600

        # Trigger bounded historical batch (batch_size=2 -> strictly <= 2 historical metadata files, NEVER recent!)
        r_bf = client.post(
            "/api/channels/voice/icloud-backfill",
            json={"action": "start_historical_batch", "batch_size": 2},
        )
        assert r_bf.status_code == 200
        assert r_bf.json()["ok"] is True

        # Wait briefly for background batch thread to complete
        deadline = time.monotonic() + 5.0
        snap: dict[str, Any] = {}
        while time.monotonic() < deadline:
            snap = client.get("/api/channels/voice/icloud-backfill").json()
            if not snap.get("running") and snap.get("updated_at_ms", 0) > 0:
                break
            time.sleep(0.03)
        assert snap["running"] is False
        assert snap["requested"] == 2
        assert snap["remaining_historical"] == 5
        # Strictly metadata-first & historical-only (never pulled today's files or all 5 historical files!)
        assert len(dl_requested) == 2
        assert all(p.parent == day_hist and p.suffix == ".json" for p in dl_requested)

        # Pause & cancel endpoints respond cleanly
        r_pause = client.post("/api/channels/voice/icloud-backfill", json={"action": "pause"})
        assert r_pause.status_code == 200 and r_pause.json()["paused"] is True
        r_cancel = client.post("/api/channels/voice/icloud-backfill", json={"action": "cancel"})
        assert r_cancel.status_code == 200 and r_cancel.json()["mode"] == "idle" and r_cancel.json()["paused"] is False


def test_rec294_evicted_ingested_segments_not_false_pending_or_stuck_backfill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Evicted terminal-checkpointed audio must NOT trigger permanent false-yellow 待下载 or stuck remaining_historical."""
    today = datetime.date.today()
    rec_root = tmp_path / "Recordings"
    day_hist = rec_root / (today - datetime.timedelta(days=20)).isoformat()

    m_done, a_done = _write_sidecar(
        day_hist, "09-00-00_done", rec_id="hist-done-1", audio_bytes=b"ingested-and-evicted"
    )
    assert a_done is not None

    store = HubStore(tmp_path)
    sink = DirectHubSink(store)
    cp = HubCheckpointStore(store)
    col = AudioCollector(
        AudioPaths(inbox_dir=tmp_path / "inbox", icloud_recordings_dirs=[rec_root]),
        asr_mode="existing_only",
        auto_download_icloud=False,
        auto_evict_after_ingest=True,
        keep_local_days=3,
        evict_requester=lambda paths, _: len(paths),
    )
    rep = col.sync(sink, cp)
    assert rep.created == 1 and "icloud_audio_evicted=1" in rep.message

    # Simulate a_done now being dataless on disk after brctl evict (m_done stays local)
    monkeypatch.setenv("CONTEXT_AUDIO_ICLOUD_DIR", str(rec_root))
    dataless: set[Path] = {a_done}
    orig_stat = Path.stat

    def _fake_stat(path: Path, **kwargs: Any) -> Any:
        val = orig_stat(path, **kwargs)
        return _DatalessStat(val) if path in dataless else val

    monkeypatch.setattr(Path, "stat", _fake_stat)

    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
    with TestClient(app) as client:
        wh = client.get("/api/channels/warehouse-summary?refresh=true").json()
        voice_row = next(s for s in wh["sources"] if s["source"] == "voice")
        ic = voice_row["voice_icloud"]
        assert ic["audio_evicted_ingested"] == 1
        assert ic["audio_pending_download"] == 0
        assert ic["historical_pending_download"] == 0
        assert ic["pending_count"] == 0
        assert voice_row["health_state"] != "warn"
        assert voice_row["health_label"] != "待下载"

        bf = client.get("/api/channels/voice/icloud-backfill").json()
        assert bf["remaining_historical"] == 0
        assert bf["remaining_recent"] == 0

        # Now add a genuinely un-checkpointed segment (local .json + dataless .m4a) -> MUST surface 待下载=1
        _m_new, a_new = _write_sidecar(
            day_hist, "10-00-00_pending", rec_id="hist-pending-2", transcript="", audio_bytes=b"waiting-bytes"
        )
        assert a_new is not None
        dataless.add(a_new)

        wh2 = client.get("/api/channels/warehouse-summary?refresh=true").json()
        v2 = next(s for s in wh2["sources"] if s["source"] == "voice")
        assert v2["voice_icloud"]["audio_evicted_ingested"] == 1
        assert v2["voice_icloud"]["audio_pending_download"] == 1
        assert v2["voice_icloud"]["historical_pending_download"] == 1
        assert v2["voice_icloud"]["pending_count"] == 1
        assert v2["health_state"] == "warn"
        assert v2["health_label"] == "待下载"
        bf2 = client.get("/api/channels/voice/icloud-backfill").json()
        assert bf2["remaining_historical"] == 1


def test_rec294_cli_and_hub_checkpoint_store_resolve_saved_policy(tmp_path: Path) -> None:
    """CLI _build_collectors('audio', data_dir=...) and HubCheckpointStore checkpoints both honor audio_icloud_config.json."""
    from context_collectors.cli import _build_collectors

    cfg_path = default_audio_icloud_config_path(tmp_path)
    save_audio_icloud_config(
        cfg_path,
        {
            "auto_download_recent": True,
            "recent_window_days": 14,
            "max_downloads_per_sync": 4,
            "auto_evict_after_ingest": True,
            "keep_local_days": 9,
        },
    )

    cols = _build_collectors("audio", data_dir=tmp_path)
    assert len(cols) == 1
    cli_audio = cols[0]
    assert isinstance(cli_audio, AudioCollector)
    assert cli_audio.icloud_auto_download_days == 14
    assert cli_audio.max_icloud_downloads_per_sync == 4
    assert cli_audio.auto_evict_after_ingest is True
    assert cli_audio.keep_local_days == 9
    doc = cli_audio.doctor()
    assert doc["icloud_policy"]["recent_window_days"] == 14
    assert doc["icloud_policy"]["auto_evict_after_ingest"] is True

    # Also verify AudioCollector constructed without data_dir resolves config from HubCheckpointStore
    store = HubStore(tmp_path)
    cp = HubCheckpointStore(store)
    bare_audio = AudioCollector()
    pol = bare_audio._effective_icloud_policy(checkpoints=cp)
    assert pol["recent_window_days"] == 14
    assert pol["max_downloads_per_sync"] == 4
    assert pol["auto_evict_after_ingest"] is True
    assert pol["keep_local_days"] == 9


def test_rec294_rapid_pause_restart_prevents_overlapping_backfill_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rapid pause -> start while previous worker is still busy must never spawn overlapping AudioCollector runs."""
    import threading

    entered = threading.Event()
    release = threading.Event()
    active_workers = 0
    max_concurrent = 0
    lock = threading.Lock()

    def _slow_batch(self: AudioCollector, checkpoints: Any, **_kwargs: Any) -> dict[str, int]:
        nonlocal active_workers, max_concurrent
        with lock:
            active_workers += 1
            max_concurrent = max(max_concurrent, active_workers)
        entered.set()
        release.wait(timeout=3.0)
        with lock:
            active_workers -= 1
        return {"files_requested": 0, "segments_requested": 0}

    monkeypatch.setattr(AudioCollector, "request_icloud_download_batch", _slow_batch)
    monkeypatch.setenv("CONTEXT_AUDIO_ICLOUD_DIR", str(tmp_path / "empty_ic"))
    HubStore(tmp_path)
    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)

    try:
        with TestClient(app) as client:
            r1 = client.post("/api/channels/voice/icloud-backfill", json={"action": "start_historical_batch"})
            assert r1.status_code == 200 and r1.json()["already_running"] is False
            assert entered.wait(timeout=2.0)

            # Pause while worker 1 is still inside _slow_batch, then immediately try to restart
            rp = client.post("/api/channels/voice/icloud-backfill", json={"action": "pause"})
            assert rp.status_code == 200 and rp.json()["paused"] is True

            r2 = client.post("/api/channels/voice/icloud-backfill", json={"action": "start_historical_batch"})
            assert r2.status_code == 200
            assert r2.json()["already_running"] is True
            assert r2.json().get("busy") is True
            assert max_concurrent == 1
    finally:
        release.set()


# ---------------------------------------------------------------------------
# REC-293 + REC-294: JSDOM Workbench Voice Modal & Cross-View Status Tests
# ---------------------------------------------------------------------------


def test_rec293_294_voice_modal_finder_policy_backfill_and_plugin_status_jsdom(
    tmp_path: Path,
) -> None:
    """JSDOM E2E: Voice modal displays counts, Finder button + Keep Downloaded tip, policy toggles, backfill controls & non-alarming plugin wait label."""
    HubStore(tmp_path)
    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
    html = TestClient(app).get("/").text
    data_file = tmp_path / "payload_rec293_294.json"
    data_file.write_text(json.dumps({"html": html}), encoding="utf-8")

    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const data = JSON.parse(fs.readFileSync(process.argv[2], 'utf-8'));

let policyState = {
  auto_download_recent: true,
  recent_window_days: 7,
  max_downloads_per_sync: 12,
  auto_evict_after_ingest: false,
  keep_local_days: 3,
};
let backfillState = {
  running: false,
  paused: false,
  mode: 'idle',
  processed: 0,
  requested: 0,
  remaining_historical: 18,
  remaining_recent: 4,
  last_error: '',
};
function currentVoiceICloud() {
  return {
    has_icloud_dir: true,
    metadata_local: 12,
    metadata_pending_download: 22,
    audio_local: 12,
    audio_pending_download: 22,
    recent_pending_download: 4,
    historical_pending_download: 18,
    pending_count: 22,
    ...policyState,
    backfill: { ...backfillState },
  };
}

const calls = { reveal: [], policyPost: [], backfillPost: [] };

const embeddedChannels = {
  channels: [
    { source: 'voice', product_name: '语音记录', enabled: true, toggleable: true, is_plugin: false, builtin_official: true, collector_name: 'audio', ui_views: ['raw_stream'], counts: { total: 12, shareable: 10, local_only: 2 } },
  ],
  builtin_modules: [],
  plugins: [],
  doctors: {
    audio: {
      icloud_recordings: [{
        available: true,
        metadata_local: 12,
        metadata_pending_download: 22,
        audio_local: 12,
        audio_pending_download: 22,
        recent_pending_download: 4,
        historical_pending_download: 18,
      }],
    },
  },
  chat_allowlist: { allow_sessions: [], project_map: {} },
  im_sessions: [],
};

function buildWarehouse() {
  const ic = currentVoiceICloud();
  return {
    total_events: 12,
    effective_events: 10,
    effective_rate: 0.83,
    local_only_events: 2,
    total_chars: 12000,
    effective_chars: 10000,
    streak_days: 3,
    week_new_events: 5,
    distilled_memories: 2,
    cache_state: 'fresh',
    revalidating: false,
    voice_icloud: ic,
    channels_status: embeddedChannels,
    sources: [
      {
        source: 'voice', product_name: '语音记录', icon: 'voice',
        is_plugin: false, builtin_official: true, enabled: true, category: 'core', ui_views: ['raw_stream'],
        total: 12, effective: 10, effective_rate: 0.83, local_only: 2, expired: 0, filtered_short: 0,
        total_chars: 12000, effective_chars: 10000,
        health_state: 'warn', health_kind: 'icloud_waiting', health_label: '待下载',
        health_message: '',
        health_display_message: '有 22 段待下载的 iCloud 录音（近期 4 段自动同步中，另有 18 段历史云端录音），可在弹窗管理或在访达下载',
        voice_icloud: ic,
        active_days_30: 5,
        days_30: Array.from({length: 30}, (_, i) => ({date: `2026-12-${String(i+1).padStart(2,'0')}`, count: 1, level: 1})),
        im_summary: null,
      },
    ],
  };
}

const dom = new JSDOM(data.html, {
  url: 'http://127.0.0.1:8765/#warehouse',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.fetch = async (url, init) => {
      const u = String(url);
      const method = (init && init.method) || 'GET';
      const body = (init && init.body) ? JSON.parse(String(init.body)) : {};
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj, text: async () => JSON.stringify(obj) });
      if (u.includes('/api/channels/warehouse-summary')) return ok(buildWarehouse());
      if (u.includes('/api/channels/status')) return ok(embeddedChannels);
      if (u.includes('/api/channels/reveal-path')) {
        calls.reveal.push(body);
        return ok({ ok: true, target: body.target, path: '/mock/Recordings' });
      }
      if (u.includes('/api/channels/voice/icloud-policy')) {
        if (method === 'POST') {
          calls.policyPost.push(body);
          policyState = { ...policyState, ...body };
        }
        return ok({ ok: true, policy: { ...policyState }, voice_icloud: currentVoiceICloud(), backfill: { ...backfillState } });
      }
      if (u.includes('/api/channels/voice/icloud-backfill')) {
        if (method === 'POST') {
          calls.backfillPost.push(body);
          if (body.action === 'start_recent') {
            backfillState = { ...backfillState, running: true, paused: false, mode: 'recent', requested: 4 };
          } else if (body.action === 'start_historical_batch') {
            backfillState = { ...backfillState, running: true, paused: false, mode: 'historical_batch', requested: 12 };
          } else if (body.action === 'pause') {
            backfillState = { ...backfillState, running: false, paused: true };
          }
        }
        return ok({ ok: true, ...backfillState });
      }
      if (u.includes('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.includes('/api/memory/atlas')) return ok({ memories: [], decisions: [], summary: {}, user_profile: {}, project_profiles: {} });
      if (u.includes('/api/plugins')) return ok({ ok: true, plugins: [], registries: [] });
      if (u.includes('/api/agents/status')) return ok({ clients: [] });
      if (u.includes('/api/vault/status')) return ok({ initialized: true, unlocked: false, pending_requests: [], pending_requests_count: 0 });
      return ok({ ok: true });
    };
  },
});

async function run() {
  const w = dom.window;
  const doc = w.document;
  await new Promise(r => setTimeout(r, 240));

  // Verify warehouse row shows 待下载 even with local=12 > 0
  const whText = doc.getElementById('tab-warehouse')?.textContent || '';
  const hasWaitingLabel = whText.includes('待下载') && whText.includes('22');

  // Open Voice config modal
  w.openWarehouseConfig('voice');
  await new Promise(r => setTimeout(r, 120));
  const modalBody = doc.getElementById('whConfigModalBody');
  const modalText = modalBody?.textContent || '';

  const hasDualState = modalText.includes('近期录音自动同步中')
    && modalText.includes('另有 18 段历史录音仅保存在 iCloud 云端')
    && modalText.includes('本机已落盘 12 段音频')
    && modalText.includes('保持下载')
    && modalText.includes('在访达中打开录音目录');

  // Click Finder reveal button
  modalBody.querySelector('[data-wh-cfg-action="reveal-path"][data-target="audio_icloud"]')?.click();
  await new Promise(r => setTimeout(r, 60));

  // Toggle auto-evict switch ON & change window select
  modalBody.querySelector('[data-wh-cfg-action="voice-toggle-auto-evict"]')?.click();
  await new Promise(r => setTimeout(r, 80));
  const winSel = modalBody.querySelector('[data-wh-voice-policy="recent_window_days"]');
  if (winSel) {
    winSel.value = '14';
    winSel.dispatchEvent(new w.Event('change', { bubbles: true }));
  }
  await new Promise(r => setTimeout(r, 80));
  const keepSelVisible = Boolean(modalBody.querySelector('[data-wh-voice-policy="keep_local_days"]'));

  // Trigger historical batch backfill -> running state shows 暂停 button -> click 暂停
  modalBody.querySelector('[data-wh-cfg-action="voice-backfill-historical"]')?.click();
  await new Promise(r => setTimeout(r, 80));
  const pauseBtn = modalBody.querySelector('[data-wh-cfg-action="voice-backfill-pause"]');
  const pauseBtnVisibleWhileRunning = Boolean(pauseBtn);
  pauseBtn?.click();
  await new Promise(r => setTimeout(r, 80));

  // Trigger recent sync
  modalBody.querySelector('[data-wh-cfg-action="voice-backfill-recent"]')?.click();
  await new Promise(r => setTimeout(r, 60));
  w.closeWarehouseConfig();

  // Cross-view status mapping in agents_plugins.js: pure iCloud wait MUST NOT show 部分异常
  const lblWait = w._pluginRunStatusLabel('degraded', false, ['Audio waiting for iCloud metadata: icloud_pending_download=5, skipped_errors=0']);
  const lblSync = w._pluginRunStatusLabel('degraded', false, ['icloud_wait_state=syncing icloud_downloads_requested=4']);
  const lblExplicit = w._pluginRunStatusLabel('waiting_download', false, []);
  const lblRealErr = w._pluginRunStatusLabel('degraded', false, ['Audio synced: skipped_errors=2, icloud_unverified=2']);

  // Also check _channelReadinessInfo with mixed local > 0 and pending > 0
  const readiness = w._channelReadinessInfo({ source: 'voice' });

  console.log(JSON.stringify({
    errs: w.__errs,
    hasWaitingLabel,
    hasDualState,
    keepSelVisible,
    pauseBtnVisibleWhileRunning,
    calls,
    lblWait,
    lblSync,
    lblExplicit,
    lblRealErr,
    readiness,
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""

    def _find_jsdom_node_modules() -> Path:
        direct = _REPO_ROOT / "extensions" / "browser" / "node_modules"
        if (direct / "jsdom").exists():
            return direct
        res = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            common_git = Path(res.stdout.strip())
            if not common_git.is_absolute():
                common_git = (_REPO_ROOT / common_git).resolve()
            cand = common_git.parent / "extensions" / "browser" / "node_modules"
            if (cand / "jsdom").exists():
                return cand
        raise AssertionError("jsdom package required under extensions/browser/node_modules")

    script_file = tmp_path / "run_rec293_294.js"
    script_file.write_text(script, encoding="utf-8")
    env = dict(os.environ)
    env["NODE_PATH"] = str(_find_jsdom_node_modules())
    proc = subprocess.run(
        ["node", str(script_file), str(data_file)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"JSDOM failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["hasWaitingLabel"] is True
    assert out["hasDualState"] is True
    assert out["keepSelVisible"] is True
    assert out["pauseBtnVisibleWhileRunning"] is True
    assert out["calls"]["reveal"] == [{"target": "audio_icloud"}]
    assert {"auto_evict_after_ingest": True} in out["calls"]["policyPost"]
    assert {"recent_window_days": 14} in out["calls"]["policyPost"]
    actions = [c["action"] for c in out["calls"]["backfillPost"]]
    assert actions == ["start_historical_batch", "pause", "start_recent"]
    assert out["lblWait"] == "待下载"
    assert out["lblSync"] == "同步中"
    assert out["lblExplicit"] == "待下载"
    assert out["lblRealErr"] == "部分异常"
    assert out["readiness"]["waiting"] is True
    assert out["readiness"]["statusLabel"] == "待下载"
    assert "22 份录音清单待下载" in out["readiness"]["hint"]


def test_rec294_historical_only_pending_never_degrades_audio_sync_and_debug_kv_sanitized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Historical-only stubs keep AudioCollector status='ok' with informational counter, sanitized in UI."""
    from context_eval.workbench_channels_vault import _WH_DEBUG_KV_RE, _humanize_warehouse_alert

    today = datetime.date.today()
    rec_root = tmp_path / "Recordings"
    day_old = rec_root / (today - datetime.timedelta(days=15)).isoformat()
    m_old, a_old = _write_sidecar(
        day_old, "08-00-00_old", rec_id="old-only-1", transcript="", audio_bytes=b"old-bytes"
    )
    assert a_old is not None

    store = HubStore(tmp_path)
    sink = DirectHubSink(store)
    cp = HubCheckpointStore(store)
    dataless = {m_old, a_old}
    orig_stat = Path.stat

    def _fake_stat(path: Path, **kwargs: Any) -> Any:
        val = orig_stat(path, **kwargs)
        return _DatalessStat(val) if path in dataless else val

    col = AudioCollector(
        AudioPaths(inbox_dir=tmp_path / "inbox", icloud_recordings_dirs=[rec_root]),
        asr_mode="existing_only",
        auto_download_icloud=True,
        icloud_auto_download_days=7,
    )
    with monkeypatch.context() as mp:
        mp.setattr(Path, "stat", _fake_stat)
        rep = col.sync(sink, cp)
        assert rep.status == "ok"
        assert "icloud_historical_pending=1" in rep.message
        assert "icloud_pending_download=" not in rep.message
        assert rep.watermark is not None and "icloud_wait_state=" not in rep.watermark

    assert _WH_DEBUG_KV_RE.search("icloud_historical_pending=18") is not None
    _lbl, humanized = _humanize_warehouse_alert(
        "voice",
        "同步异常",
        "Audio synced (sensevoice-small): created=0, existing=0, skipped_errors=0, icloud_historical_pending=18",
    )
    assert "icloud_historical_pending" not in humanized

