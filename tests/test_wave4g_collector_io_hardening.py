"""Wave 4G-5 (P1-4) regression & adversarial tests: Collector daemon file-I/O hardening.

Covers all 4 collector modules running continuously inside `raw-collectors watch`:
  1. `context_collectors.audio.collector`:
     - `_read_local_sidecar_bytes` / `_read_local_sidecar_text` / `_read_local_sidecar_json`
     - `_check_sidecar`, `_request_pending_icloud_downloads`, `_sync_inbox_dir`,
       `_sync_icloud_recordings_dir` (including coverage-upgrade path & sibling `.txt`)
     - Symlinks, dangling symlinks, POSIX FIFOs (< 1s non-blocking!), directories,
       `SF_DATALESS` / `.icloud` cloud placeholders (zero `os.open` materialization!),
       TOCTOU swaps, and byte caps (exact boundary passes, +1 sentinel rejects).
  2. `context_collectors.clipcontext`:
     - `_read_inventory`, `_verified_chunk`, `_read_collections_sidecar`,
       `_sync_snapshot_json`, `_sync_raw_manifest`, `doctor`, `replay_validator`
     - Leaf & parent symlinks, FIFOs (< 1s), directories, `SF_DATALESS` placeholders,
       oversized files, absent vs invalid `collections.json`, and happy-path sync.
  3. `context_collectors.window`:
     - `_read_window_sample_log` & `WindowFocusCollector.sync` (`_sample_log_path`)
     - Symlinks, FIFOs (< 1s), directories, `SF_DATALESS` placeholders, oversized logs,
       absent log fallback, and happy-path coalescing.
  4. `context_collectors.browser`:
     - `_parse_chromium_bookmarks`, `_sync_bookmarks`, `BrowserHistoryCollector.doctor`,
       `_db_freshness_signature`, `_snapshot_sqlite_run`, `discover_browser_sources`
     - Symlinks, FIFOs (< 1s), directories, oversized `Bookmarks` JSON, TOCTOU swaps,
       AND legitimate symlinked profile-directory compatibility.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import sqlite3
import stat
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from context_collectors import browser as browser_mod
from context_collectors import clipcontext as clip_mod
from context_collectors import window as window_mod
from context_collectors.audio import collector as audio_mod
from context_collectors.audio.collector import AudioCollector, AudioPaths
from context_collectors.browser import (
    BrowserHistoryCollector,
    BrowserProfileSource,
    _db_freshness_signature,
    _parse_chromium_bookmarks,
    _snapshot_sqlite_run,
    discover_browser_sources,
)
from context_collectors.clipcontext import (
    ClipContextCollector,
    _read_collections_sidecar,
    _read_inventory,
    _verified_chunk,
)
from context_collectors.runtime import (
    DirectHubSink,
    HubCheckpointStore,
    SyncReport,
    run_collector,
)
from context_collectors.window import WindowFocusCollector, _read_window_sample_log
from context_hub.store import HubStore

_SF_DATALESS = getattr(stat, "SF_DATALESS", 0x40000000)


class _FakeDatalessStat:
    """Wrap an `os.stat_result` to set macOS `SF_DATALESS` without requiring iCloud Drive."""

    def __init__(self, inner: os.stat_result) -> None:
        self._inner = inner
        self.st_flags = getattr(inner, "st_flags", 0) | _SF_DATALESS

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _make_chromium_history_db(db_path: Path, url: str = "https://docs.example.org/w4g") -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, title TEXT, "
            "visit_count INTEGER, last_visit_time INTEGER)"
        )
        conn.execute(
            "CREATE TABLE visits (id INTEGER PRIMARY KEY, url INTEGER, visit_time INTEGER, "
            "visit_duration INTEGER, transition INTEGER)"
        )
        now_us = (int(time.time() * 1000) + 11_644_473_600_000) * 1000
        conn.execute(
            "INSERT INTO urls VALUES (1, ?, 'Wave 4G Browser Doc', 1, ?)",
            (url, now_us),
        )
        conn.execute("INSERT INTO visits VALUES (1, 1, ?, 35000000, 0)", (now_us,))
        conn.commit()
    finally:
        conn.close()


def _sample_bookmarks_json(
    *,
    url: str = "https://docs.example.org/bm-w4g",
    name: str = "Wave 4G Bookmark",
    date_added: str = "0",
) -> bytes:
    payload = {
        "roots": {
            "bookmark_bar": {
                "name": "Bookmarks Bar",
                "type": "folder",
                "children": [
                    {
                        "id": "1",
                        "guid": "bm-w4g-1",
                        "name": name,
                        "type": "url",
                        "url": url,
                        "date_added": date_added,
                    }
                ],
            }
        }
    }
    return json.dumps(payload).encode("utf-8")


# ===========================================================================
# 1. audio/collector.py — iCloud / Inbox sidecar I/O hardening
# ===========================================================================


def test_audio_read_local_sidecar_blocks_symlinks_fifos_dirs_placeholders_and_oversized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_json = tmp_path / "seg.json"
    payload = json.dumps({"id": "seg-1", "transcript": "hello world"}).encode("utf-8")
    real_json.write_bytes(payload)

    # 1. Exact cap passes; cap - 1 rejects (+1 sentinel)
    raw, st = audio_mod._read_local_sidecar_bytes(real_json, max_bytes=len(payload))
    assert raw == payload and stat.S_ISREG(st.st_mode)
    assert audio_mod._read_local_sidecar_json(real_json, max_bytes=len(payload))["id"] == "seg-1"
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        audio_mod._read_local_sidecar_bytes(real_json, max_bytes=len(payload) - 1)

    # 2. Leaf symlink & dangling symlink -> ELOOP
    sym = tmp_path / "sym.json"
    sym.symlink_to(real_json)
    with pytest.raises(OSError) as sym_exc:
        audio_mod._read_local_sidecar_bytes(sym, max_bytes=4096)
    assert sym_exc.value.errno == errno.ELOOP

    dangling = tmp_path / "dangling.json"
    dangling.symlink_to(tmp_path / "missing-target.json")
    with pytest.raises(OSError) as dang_exc:
        audio_mod._read_local_sidecar_bytes(dangling, max_bytes=4096)
    assert dang_exc.value.errno == errno.ELOOP

    # 3. Directory -> EINVAL
    sub_dir = tmp_path / "dir.json"
    sub_dir.mkdir()
    with pytest.raises(OSError) as dir_exc:
        audio_mod._read_local_sidecar_bytes(sub_dir, max_bytes=4096)
    assert dir_exc.value.errno == errno.EINVAL

    # 4. POSIX FIFO -> EINVAL in < 1s (both direct and TOCTOU bypassing pre-check!)
    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "hang.json"
        os.mkfifo(fifo)
        t0 = time.monotonic()
        with pytest.raises(OSError) as fifo_exc:
            audio_mod._read_local_sidecar_bytes(fifo, max_bytes=4096)
        assert time.monotonic() - t0 < 1.0
        assert fifo_exc.value.errno == errno.EINVAL

        # TOCTOU: pretend lstat saw a regular file so os.open(O_NONBLOCK) + fstat(S_ISREG) MUST guard!
        real_stat = real_json.stat(follow_symlinks=False)
        orig_path_stat = Path.stat
        with monkeypatch.context() as mp:
            mp.setattr(
                Path,
                "stat",
                lambda self, *, follow_symlinks=True: (
                    real_stat if self == fifo else orig_path_stat(self, follow_symlinks=follow_symlinks)
                ),
            )
            t1 = time.monotonic()
            with pytest.raises(OSError) as toctou_fifo_exc:
                audio_mod._read_local_sidecar_bytes(fifo, max_bytes=4096)
            assert time.monotonic() - t1 < 1.0
            assert toctou_fifo_exc.value.errno == errno.EINVAL

            # Same TOCTOU for symlink -> O_NOFOLLOW catches it with ELOOP
            mp.setattr(
                Path,
                "stat",
                lambda self, *, follow_symlinks=True: (
                    real_stat if self == sym else orig_path_stat(self, follow_symlinks=follow_symlinks)
                ),
            )
            with pytest.raises(OSError) as toctou_sym_exc:
                audio_mod._read_local_sidecar_bytes(sym, max_bytes=4096)
            assert toctou_sym_exc.value.errno == errno.ELOOP

    # 5. SF_DATALESS & `.icloud` placeholders MUST fail with EAGAIN without calling os.open()!
    open_calls: list[Path] = []
    orig_os_open = os.open

    def _spy_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        open_calls.append(Path(path))
        return orig_os_open(path, flags, *args, **kwargs)

    orig_path_stat = Path.stat
    with monkeypatch.context() as mp:
        mp.setattr(os, "open", _spy_open)
        mp.setattr(
            Path,
            "stat",
            lambda self, *, follow_symlinks=True: (
                _FakeDatalessStat(orig_path_stat(self, follow_symlinks=follow_symlinks))
                if self == real_json
                else orig_path_stat(self, follow_symlinks=follow_symlinks)
            ),
        )
        with pytest.raises(OSError) as dl_exc:
            audio_mod._read_local_sidecar_bytes(real_json, max_bytes=4096)
        assert dl_exc.value.errno == errno.EAGAIN
        assert open_calls == [], "SF_DATALESS placeholder must NEVER be passed to os.open()"

    icloud_stub = tmp_path / ".seg.json.icloud"
    icloud_stub.write_bytes(b"stub")
    with monkeypatch.context() as mp:
        open_calls.clear()
        mp.setattr(os, "open", _spy_open)
        with pytest.raises(OSError) as stub_exc:
            audio_mod._read_local_sidecar_bytes(icloud_stub, max_bytes=4096)
        assert stub_exc.value.errno == errno.EAGAIN
        assert open_calls == []

    # 6. TOCTOU re-eviction to SF_DATALESS between lstat and fstat -> caught on fstat!
    orig_fstat = os.fstat
    with monkeypatch.context() as mp:
        mp.setattr(os, "fstat", lambda fd: _FakeDatalessStat(orig_fstat(fd)))
        with pytest.raises(OSError) as fstat_dl_exc:
            audio_mod._read_local_sidecar_bytes(real_json, max_bytes=4096)
        assert fstat_dl_exc.value.errno == errno.EAGAIN

    # 7. Growing file whose stat claims small size while read yields > cap -> bounded stop at cap+1
    big_file = tmp_path / "growing.txt"
    big_file.write_bytes(b"A" * 2048)
    tiny_stat = real_json.stat(follow_symlinks=False)
    with monkeypatch.context() as mp:
        mp.setattr(
            Path,
            "stat",
            lambda self, *, follow_symlinks=True: (
                tiny_stat if self == big_file else orig_path_stat(self, follow_symlinks=follow_symlinks)
            ),
        )
        mp.setattr(os, "fstat", lambda _fd: tiny_stat)
        with pytest.raises(ValueError, match="exceeds maximum allowed size"):
            audio_mod._read_local_sidecar_bytes(big_file, max_bytes=256)


def test_audio_collector_inbox_icloud_check_sidecar_and_preflight_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A. `_check_sidecar` TOCTOU FIFO & oversized safety
    hub_dir = tmp_path / "hub_audio"
    with closing(HubStore(hub_dir)) as store:
        sink = DirectHubSink(store)
        cps = HubCheckpointStore(store)
        report = SyncReport(collector="audio", source="voice")

        prev_file = tmp_path / "prev.json"
        prev_file.write_text('{"id": "x"}', encoding="utf-8")
        prev_st = prev_file.stat(follow_symlinks=False)

        if hasattr(os, "mkfifo"):
            fifo_sc = tmp_path / "check_fifo.json"
            os.mkfifo(fifo_sc)
            with monkeypatch.context() as mp:
                # Force local_file_stat to look valid so `_check_sidecar` reaches `_read_local_sidecar_json`
                mp.setattr(audio_mod, "local_file_stat", lambda _p: prev_st)
                mp.setattr(audio_mod, "same_revision", lambda _p, _prev: False)
                t0 = time.monotonic()
                assert audio_mod._check_sidecar(fifo_sc, prev_st, sink, report, "icloud-drive") is False
                assert time.monotonic() - t0 < 1.0

        # B. Inbox happy path + symlink/FIFO/dir/oversized isolation
        inbox = tmp_path / "inbox"
        inbox.mkdir()
        now_iso = "2026-12-26T10:00:00Z"
        end_iso = "2026-12-26T10:00:30Z"
        (inbox / "good.json").write_text(
            json.dumps(
                {
                    "id": "inbox-good-1",
                    "startedAt": now_iso,
                    "endedAt": end_iso,
                    "transcript": "Good inbox transcript",
                }
            ),
            encoding="utf-8",
        )
        outside_secret = tmp_path / "outside_audio.json"
        outside_secret.write_text(
            json.dumps(
                {
                    "id": "leaked-sym",
                    "startedAt": now_iso,
                    "endedAt": end_iso,
                    "transcript": "SECRET SHOULD NEVER BE READ",
                }
            ),
            encoding="utf-8",
        )
        (inbox / "sym.json").symlink_to(outside_secret)
        (inbox / "dir.json").mkdir()
        if hasattr(os, "mkfifo"):
            os.mkfifo(inbox / "fifo.json")
        (inbox / "oversized.json").write_text(
            json.dumps(
                {
                    "id": "inbox-big",
                    "startedAt": now_iso,
                    "endedAt": end_iso,
                    "transcript": "X" * 4096,
                }
            ),
            encoding="utf-8",
        )

        # C. iCloud Recordings happy path (.json + .txt) + oversized .json + oversized .txt
        icloud_dir = tmp_path / "icloud_rec"
        day_dir = icloud_dir / "2026-12-26"
        day_dir.mkdir(parents=True)
        (day_dir / "good_ic.json").write_text(
            json.dumps(
                {
                    "id": "ic-good-1",
                    "startedAt": now_iso,
                    "endedAt": end_iso,
                }
            ),
            encoding="utf-8",
        )
        (day_dir / "good_ic.txt").write_text("Clean iCloud transcript text", encoding="utf-8")
        (day_dir / "big_ic.json").write_text(
            json.dumps(
                {
                    "id": "ic-big-1",
                    "startedAt": now_iso,
                    "endedAt": end_iso,
                    "transcript": "Y" * 4096,
                }
            ),
            encoding="utf-8",
        )
        (day_dir / "big_txt.json").write_text(
            json.dumps({"id": "ic-big-txt", "startedAt": now_iso, "endedAt": end_iso}),
            encoding="utf-8",
        )
        (day_dir / "big_txt.txt").write_text("Z" * 4096, encoding="utf-8")
        (day_dir / "sym_ic.json").symlink_to(outside_secret)
        if hasattr(os, "mkfifo"):
            os.mkfifo(day_dir / "fifo_ic.json")

        collector = AudioCollector(
            paths=AudioPaths(
                library_dir=tmp_path / "no_lib",
                inbox_dir=inbox,
                icloud_recordings_dirs=[icloud_dir],
            ),
            asr_mode="existing_only",
            auto_download_icloud=False,
        )

        # Doctor excludes symlink/FIFO/dir inbox sidecars cleanly
        doc_info = collector.doctor()
        assert doc_info["inbox"]["pending_sidecars"] == 2  # good.json + oversized.json only

        with monkeypatch.context() as mp:
            mp.setattr(audio_mod, "MAX_AUDIO_SIDECAR_JSON_BYTES", 512)
            mp.setattr(audio_mod, "MAX_AUDIO_TRANSCRIPT_TXT_BYTES", 512)
            t0 = time.monotonic()
            rep = run_collector(collector, sink, cps)
            assert time.monotonic() - t0 < 2.0

        assert rep.created == 2
        assert rep.skipped_errors >= 3  # inbox oversized + icloud big_ic.json + icloud big_txt.txt
        stored_ids = {r["provenance"]["source_id"] for r in store.list_raw(sources=["voice"])}
        assert stored_ids == {"inbox-good-1", "ic-good-1"}

        # D. Coverage-upgrade path (audio/collector.py L2166) bounds oversized & FIFO sidecars!
        cov_json = day_dir / "cov_seg.json"
        cov_json.write_text(
            json.dumps(
                {
                    "id": "cov-seg-1",
                    "startedAt": now_iso,
                    "endedAt": end_iso,
                    "transcript": "B" * 2048,
                }
            ),
            encoding="utf-8",
        )
        cov_st = cov_json.stat(follow_symlinks=False)
        cov_key = f"icloud:{icloud_dir}/2026-12-26/cov_seg.json"
        cps.put(
            "audio",
            cov_key,
            inode=cov_st.st_ino,
            file_size=cov_st.st_size,
            mtime_ns=cov_st.st_mtime_ns,
            cursor={
                "assets": {},
                "recording_id": "cov-seg-1",
                "skipped": "silence_vad",
                "privacy_checked": True,
                "coverage_checked": False,
            },
        )
        with monkeypatch.context() as mp:
            mp.setattr(audio_mod, "MAX_AUDIO_SIDECAR_JSON_BYTES", 512)
            rep_cov = run_collector(collector, sink, cps)
        assert rep_cov.skipped_errors >= 1
        cov_cp = cps.get("audio", cov_key)
        assert cov_cp is not None and cov_cp["cursor"].get("coverage_checked") is False

        # E. `_request_pending_icloud_downloads` preflight handles oversized / FIFO `.txt` & `.json` safely
        preflight_dir = tmp_path / "icloud_preflight"
        pf_day = preflight_dir / "2026-12-26"
        pf_day.mkdir(parents=True)
        (pf_day / "pf1.json").write_text(
            json.dumps({"id": "pf-1", "startedAt": now_iso, "endedAt": end_iso, "pad": "P" * 2048}),
            encoding="utf-8",
        )
        (pf_day / "pf1.txt").write_text("T" * 2048, encoding="utf-8")
        (pf_day / ".pf1.m4a.icloud").write_bytes(b"placeholder")
        requested_paths: list[Path] = []
        pf_collector = AudioCollector(
            paths=AudioPaths(icloud_recordings_dirs=[preflight_dir]),
            asr_mode="existing_only",
            auto_download_icloud=True,
            icloud_auto_download_days=-1,
            download_requester=lambda batch, _root: requested_paths.extend(batch) or len(batch),
        )
        with monkeypatch.context() as mp:
            mp.setattr(audio_mod, "MAX_AUDIO_SIDECAR_JSON_BYTES", 256)
            mp.setattr(audio_mod, "MAX_AUDIO_TRANSCRIPT_TXT_BYTES", 256)
            t0 = time.monotonic()
            files_req, segs_req = pf_collector._request_pending_icloud_downloads(
                preflight_dir, None, cps, None, use_configured_window=False, max_segments=5
            )
            assert time.monotonic() - t0 < 1.0
        assert files_req == 1 and segs_req == 1


# ===========================================================================
# 2. clipcontext.py — Inventory, chunks & collections.json hardening
# ===========================================================================


def test_clipcontext_read_inventory_blocks_symlinks_fifos_dirs_placeholders_and_oversized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inv = tmp_path / "clipboard.json"
    payload = json.dumps({"deviceID": "mac-1", "revision": 3, "items": []}).encode("utf-8")
    inv.write_bytes(payload)

    # Exact cap passes; cap - 1 rejects
    parsed = _read_inventory(inv, max_bytes=len(payload))
    assert parsed["revision"] == 3
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        _read_inventory(inv, max_bytes=len(payload) - 1)

    # Symlink & dangling symlink -> ELOOP
    sym = tmp_path / "sym.json"
    sym.symlink_to(inv)
    with pytest.raises(OSError) as sym_exc:
        _read_inventory(sym)
    assert sym_exc.value.errno == errno.ELOOP

    dang = tmp_path / "dang.json"
    dang.symlink_to(tmp_path / "absent.json")
    with pytest.raises(OSError) as dang_exc:
        _read_inventory(dang)
    assert dang_exc.value.errno == errno.ELOOP

    # Directory -> EINVAL
    d = tmp_path / "dir.json"
    d.mkdir()
    with pytest.raises(OSError) as dir_exc:
        _read_inventory(d)
    assert dir_exc.value.errno == errno.EINVAL

    # POSIX FIFO -> EINVAL in < 1s (direct + TOCTOU bypassing pre-check)
    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "fifo.json"
        os.mkfifo(fifo)
        t0 = time.monotonic()
        with pytest.raises(OSError) as fifo_exc:
            _read_inventory(fifo)
        assert time.monotonic() - t0 < 1.0
        assert fifo_exc.value.errno == errno.EINVAL

        real_st = inv.stat(follow_symlinks=False)
        with monkeypatch.context() as mp:
            mp.setattr(clip_mod, "_stat_local_regular_file", lambda _p: real_st)
            t1 = time.monotonic()
            with pytest.raises(OSError) as toctou_exc:
                _read_inventory(fifo)
            assert time.monotonic() - t1 < 1.0
            assert toctou_exc.value.errno == errno.EINVAL

    # SF_DATALESS placeholder -> EAGAIN without os.open()
    open_calls: list[Any] = []
    orig_open = os.open
    orig_stat = Path.stat
    with monkeypatch.context() as mp:
        mp.setattr(os, "open", lambda p, *a, **kw: open_calls.append(p) or orig_open(p, *a, **kw))
        mp.setattr(
            Path,
            "stat",
            lambda self, *, follow_symlinks=True: (
                _FakeDatalessStat(orig_stat(self, follow_symlinks=follow_symlinks))
                if self == inv
                else orig_stat(self, follow_symlinks=follow_symlinks)
            ),
        )
        with pytest.raises(OSError) as dl_exc:
            _read_inventory(inv)
        assert dl_exc.value.errno == errno.EAGAIN
        assert open_calls == []


def test_clipcontext_verified_chunk_and_collections_sidecar_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_dir = tmp_path / "Raw"
    chunks_dir = raw_dir / "chunks"
    chunks_dir.mkdir(parents=True)
    manifest_path = raw_dir / "manifest.json"

    chunk_bytes = (
        json.dumps(
            {
                "id": "clip-1",
                "firstCopiedAt": "2026-12-26T10:00:00Z",
                "contents": [{"type": "public.utf8-plain-text", "text": "hello"}],
            }
        ).encode("utf-8")
        + b"\n"
    )
    chunk_sha = hashlib.sha256(chunk_bytes).hexdigest()
    good_chunk = chunks_dir / "c0.jsonl"
    good_chunk.write_bytes(chunk_bytes)

    # 1. `_verified_chunk` happy path + exact cap + oversized
    items, digest = _verified_chunk(good_chunk, chunk_sha, max_bytes=len(chunk_bytes))
    assert len(items) == 1 and digest == chunk_sha
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        _verified_chunk(good_chunk, chunk_sha, max_bytes=len(chunk_bytes) - 1)

    # 2. `_verified_chunk` rejects leaf symlink, parent symlink, dir, and FIFO (< 1s)
    sym_chunk = chunks_dir / "sym.jsonl"
    sym_chunk.symlink_to(good_chunk)
    with pytest.raises(ValueError, match="Clipboard chunk unavailable"):
        _verified_chunk(sym_chunk, None)

    sym_chunks_dir = raw_dir / "chunks_sym"
    sym_chunks_dir.symlink_to(chunks_dir, target_is_directory=True)
    with pytest.raises(ValueError, match="Clipboard chunk unavailable"):
        _verified_chunk(sym_chunks_dir / "c0.jsonl", None)

    dir_chunk = chunks_dir / "dir.jsonl"
    dir_chunk.mkdir()
    with pytest.raises(ValueError, match="Clipboard chunk unavailable"):
        _verified_chunk(dir_chunk, None)

    if hasattr(os, "mkfifo"):
        fifo_chunk = chunks_dir / "fifo.jsonl"
        os.mkfifo(fifo_chunk)
        t0 = time.monotonic()
        with pytest.raises(ValueError, match="Clipboard chunk unavailable"):
            _verified_chunk(fifo_chunk, None)
        assert time.monotonic() - t0 < 1.0

    # 3. `_read_collections_sidecar` distinguishes genuinely absent vs symlink/FIFO/dir/oversized
    # Absent -> (set(), {}, "")
    assert _read_collections_sidecar(manifest_path) == (set(), {}, "")

    sidecar = raw_dir / "collections.json"
    valid_col = json.dumps(
        {
            "pinnedItemIDs": ["clip-1"],
            "boards": [{"name": "Research", "itemIDs": ["clip-1"]}],
        }
    ).encode("utf-8")
    sidecar.write_bytes(valid_col)
    res_ok = _read_collections_sidecar(manifest_path)
    assert res_ok is not None
    assert res_ok[0] == {"clip-1"}
    assert res_ok[1] == {"clip-1": ["Research"]}

    # Oversized -> None (fail closed)
    with monkeypatch.context() as mp:
        mp.setattr(clip_mod, "_MAX_COLLECTIONS_SIDECAR_BYTES", len(valid_col) - 1)
        assert _read_collections_sidecar(manifest_path) is None

    # Symlink & dangling symlink -> None
    outside_col = tmp_path / "outside_collections.json"
    outside_col.write_bytes(valid_col)
    sidecar.unlink()
    sidecar.symlink_to(outside_col)
    assert _read_collections_sidecar(manifest_path) is None

    sidecar.unlink()
    sidecar.symlink_to(tmp_path / "does_not_exist.json")
    assert _read_collections_sidecar(manifest_path) is None

    # Directory -> None
    sidecar.unlink()
    sidecar.mkdir()
    assert _read_collections_sidecar(manifest_path) is None
    sidecar.rmdir()

    # POSIX FIFO -> None in < 1s
    if hasattr(os, "mkfifo"):
        os.mkfifo(sidecar)
        t0 = time.monotonic()
        assert _read_collections_sidecar(manifest_path) is None
        assert time.monotonic() - t0 < 1.0
        sidecar.unlink()

    # Symlinked parent dir -> None
    raw_link = tmp_path / "RawLink"
    raw_link.symlink_to(raw_dir, target_is_directory=True)
    sidecar.write_bytes(valid_col)
    assert _read_collections_sidecar(raw_link / "manifest.json") is None


def test_clipcontext_collector_sync_and_doctor_reject_hostile_archives_and_keep_happy_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snap_path = tmp_path / "clipboard.json"
    snap_payload = {
        "deviceID": "mac-clip-w4g",
        "revision": 1,
        "items": [
            {
                "id": "snap-1",
                "firstCopiedAt": "2026-12-26T10:00:00Z",
                "contents": [{"type": "public.utf8-plain-text", "text": "Clip happy path"}],
            }
        ],
    }
    snap_path.write_text(json.dumps(snap_payload), encoding="utf-8")

    with closing(HubStore(tmp_path / "hub_clip")) as store:
        sink = DirectHubSink(store)
        cps = HubCheckpointStore(store)
        col = ClipContextCollector(
            snapshot_path=snap_path,
            raw_manifest_path=tmp_path / "missing_manifest.json",
            check_producer_health=False,
        )
        rep = run_collector(col, sink, cps)
        assert rep.status == "ok" and rep.created == 1

        # Symlinked snapshot -> doctor reports error & available=False; sync fails closed
        outside = tmp_path / "outside_snap.json"
        outside.write_text(json.dumps(snap_payload), encoding="utf-8")
        sym_snap = tmp_path / "sym_snap.json"
        sym_snap.symlink_to(outside)
        col_sym = ClipContextCollector(
            snapshot_path=sym_snap,
            raw_manifest_path=tmp_path / "missing_manifest.json",
            check_producer_health=False,
        )
        doc_sym = col_sym.doctor()
        assert doc_sym["snapshot"]["available"] is False
        assert "error" in doc_sym["snapshot"]
        rep_sym = run_collector(col_sym, sink, cps)
        assert rep_sym.status == "error"

        # FIFO snapshot -> fails closed in < 1s without hanging
        if hasattr(os, "mkfifo"):
            fifo_snap = tmp_path / "fifo_snap.json"
            os.mkfifo(fifo_snap)
            col_fifo = ClipContextCollector(
                snapshot_path=fifo_snap,
                raw_manifest_path=tmp_path / "missing_manifest.json",
                check_producer_health=False,
            )
            t0 = time.monotonic()
            doc_fifo = col_fifo.doctor()
            rep_fifo = run_collector(col_fifo, sink, cps)
            assert time.monotonic() - t0 < 1.0
            assert doc_fifo["snapshot"]["available"] is False
            assert rep_fifo.status == "error"

        # Oversized snapshot (fresh / modified file) -> fails closed
        big_snap = tmp_path / "big_clipboard.json"
        big_snap.write_text(json.dumps(snap_payload), encoding="utf-8")
        col_big = ClipContextCollector(
            snapshot_path=big_snap,
            raw_manifest_path=tmp_path / "missing_manifest.json",
            check_producer_health=False,
        )
        with monkeypatch.context() as mp:
            mp.setattr(clip_mod, "MAX_CLIPBOARD_INVENTORY_BYTES", 32)
            rep_big = run_collector(col_big, sink, cps)
            assert rep_big.status == "error"
            doc_big = col_big.doctor()
            assert "error" in doc_big["snapshot"]

        # `replay_validator` refuses symlinked snapshot archive (never follows symlink!)
        stored_ev = store.list_raw(sources=["clipboard"])[0]
        assert col.replay_validator(cps)(stored_ev) is True
        snap_backup = tmp_path / "snap_moved.json"
        snap_path.rename(snap_backup)
        snap_path.symlink_to(snap_backup)
        with pytest.raises(ValueError, match="Offline clipboard source unavailable"):
            col.replay_validator(cps)(stored_ev)

        # Raw manifest sync rejects oversized chunk & FIFO chunk cleanly
        raw_dir = tmp_path / "RawSync"
        chunks_dir = raw_dir / "chunks"
        chunks_dir.mkdir(parents=True)
        c0 = chunks_dir / "c0.jsonl"
        c0_raw = (
            json.dumps(
                {
                    "id": "raw-1",
                    "firstCopiedAt": "2026-12-26T10:00:00Z",
                    "contents": [{"type": "public.utf8-plain-text", "text": "Raw happy path"}],
                }
            ).encode("utf-8")
            + b"\n"
        )
        c0.write_bytes(c0_raw)
        man_path = raw_dir / "manifest.json"
        man_path.write_text(
            json.dumps(
                {
                    "deviceID": "mac-raw-w4g",
                    "revision": 1,
                    "chunks": [{"file": "c0.jsonl", "sha256": hashlib.sha256(c0_raw).hexdigest()}],
                }
            ),
            encoding="utf-8",
        )
        col_raw = ClipContextCollector(
            snapshot_path=tmp_path / "missing_snap.json",
            raw_manifest_path=man_path,
            check_producer_health=False,
        )
        with monkeypatch.context() as mp:
            mp.setattr(clip_mod, "MAX_CLIPBOARD_CHUNK_BYTES", 32)
            rep_big_chunk = run_collector(col_raw, sink, cps)
            assert rep_big_chunk.status == "error"
        # Normal cap succeeds cleanly
        rep_raw_ok = run_collector(col_raw, sink, cps)
        assert rep_raw_ok.status == "ok" and rep_raw_ok.created == 1


# ===========================================================================
# 3. window.py — Sample log I/O hardening
# ===========================================================================


def test_window_sample_log_blocks_symlinks_fifos_dirs_placeholders_and_oversized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_ms = 1_766_700_000_000
    line = json.dumps(
        {
            "app_name": "Cursor",
            "app_bundle": "com.todesktop.cursor",
            "window_title": "collector.py",
            "t_start": base_ms,
            "t_end": base_ms + 30_000,
        }
    ) + "\n"
    log_path = tmp_path / "samples.jsonl"
    log_bytes = line.encode("utf-8")
    log_path.write_bytes(log_bytes)

    # 1. Direct helper: exact cap passes; cap - 1 rejects
    assert _read_window_sample_log(log_path, max_bytes=len(log_bytes)) == line
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        _read_window_sample_log(log_path, max_bytes=len(log_bytes) - 1)

    # 2. Direct helper: symlink, dangling symlink, dir, FIFO (< 1s), TOCTOU FIFO, SF_DATALESS
    sym = tmp_path / "sym.jsonl"
    sym.symlink_to(log_path)
    with pytest.raises(OSError) as sym_exc:
        _read_window_sample_log(sym)
    assert sym_exc.value.errno == errno.ELOOP

    dang = tmp_path / "dang.jsonl"
    dang.symlink_to(tmp_path / "nope.jsonl")
    with pytest.raises(OSError) as dang_exc:
        _read_window_sample_log(dang)
    assert dang_exc.value.errno == errno.ELOOP

    d = tmp_path / "dir.jsonl"
    d.mkdir()
    with pytest.raises(OSError) as dir_exc:
        _read_window_sample_log(d)
    assert dir_exc.value.errno == errno.EINVAL

    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "fifo.jsonl"
        os.mkfifo(fifo)
        t0 = time.monotonic()
        with pytest.raises(OSError) as fifo_exc:
            _read_window_sample_log(fifo)
        assert time.monotonic() - t0 < 1.0
        assert fifo_exc.value.errno == errno.EINVAL

        # TOCTOU: bypass lstat pre-check so O_NONBLOCK + fstat(S_ISREG) enforces it
        real_st = log_path.stat(follow_symlinks=False)
        orig_stat = Path.stat
        with monkeypatch.context() as mp:
            mp.setattr(
                Path,
                "stat",
                lambda self, *, follow_symlinks=True: (
                    real_st if self == fifo else orig_stat(self, follow_symlinks=follow_symlinks)
                ),
            )
            t1 = time.monotonic()
            with pytest.raises(OSError) as toctou_exc:
                _read_window_sample_log(fifo)
            assert time.monotonic() - t1 < 1.0
            assert toctou_exc.value.errno == errno.EINVAL

    # SF_DATALESS placeholder fails without calling os.open()
    open_calls: list[Any] = []
    orig_open = os.open
    orig_stat = Path.stat
    with monkeypatch.context() as mp:
        mp.setattr(os, "open", lambda p, *a, **kw: open_calls.append(p) or orig_open(p, *a, **kw))
        mp.setattr(
            Path,
            "stat",
            lambda self, *, follow_symlinks=True: (
                _FakeDatalessStat(orig_stat(self, follow_symlinks=follow_symlinks))
                if self == log_path
                else orig_stat(self, follow_symlinks=follow_symlinks)
            ),
        )
        with pytest.raises(OSError) as dl_exc:
            _read_window_sample_log(log_path)
        assert dl_exc.value.errno == errno.EAGAIN
        assert open_calls == []

    # 3. End-to-end `WindowFocusCollector.sync`: happy path + fail closed without native fallback
    with closing(HubStore(tmp_path / "hub_win")) as store:
        sink = DirectHubSink(store)
        cps = HubCheckpointStore(store)
        native_called = {"count": 0}

        def _fake_native() -> None:
            native_called["count"] += 1
            return None

        # Happy path
        col_ok = WindowFocusCollector(
            activitywatch_url="http://127.0.0.1:1",
            sample_log_path=log_path,
            native_sampler=_fake_native,
            screen_lock_checker=lambda: False,
        )
        rep_ok = run_collector(col_ok, sink, cps)
        assert rep_ok.created == 1 and rep_ok.skipped_errors == 0
        assert native_called["count"] == 0

        # Hostile targets (symlink, dir, FIFO, oversized) record skipped_errors, emit 0, no native fallback
        hostile_paths: list[Path] = [sym, d]
        if hasattr(os, "mkfifo"):
            hostile_paths.append(tmp_path / "fifo.jsonl")
        for bad_path in hostile_paths:
            col_bad = WindowFocusCollector(
                activitywatch_url="http://127.0.0.1:1",
                sample_log_path=bad_path,
                native_sampler=_fake_native,
                screen_lock_checker=lambda: False,
            )
            t0 = time.monotonic()
            rep_bad = run_collector(col_bad, sink, cps)
            assert time.monotonic() - t0 < 1.0
            assert rep_bad.created == 0
            assert rep_bad.skipped_errors == 1
            assert any(e.startswith("sample_log:") for e in rep_bad.errors)
            assert native_called["count"] == 0

        # Oversized log fails closed cleanly
        with monkeypatch.context() as mp:
            mp.setattr(window_mod, "MAX_WINDOW_SAMPLE_LOG_BYTES", 32)
            rep_big = run_collector(col_ok, sink, cps)
            assert rep_big.created == 0
            assert rep_big.skipped_errors == 1
            assert any(e.startswith("sample_log:") for e in rep_big.errors)
            assert native_called["count"] == 0


# ===========================================================================
# 4. browser.py — Bookmarks & DB read/doctor/snapshot hardening
# ===========================================================================


def test_browser_parse_bookmarks_blocks_symlinks_fifos_dirs_and_oversized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bm_path = tmp_path / "Bookmarks"
    bm_bytes = _sample_bookmarks_json(date_added="0")
    bm_path.write_bytes(bm_bytes)

    common_kw: dict[str, Any] = {
        "browser": "chrome",
        "profile": "Default",
        "device_id": "mac-w4g",
        "blocked_domains": [],
        "local_only_domains": [],
        "profile_ref": "prof-w4g",
    }

    # 1. Exact cap passes (and date_added=0 uses fstat mtime cleanly without extra stat); cap - 1 fails
    evs = _parse_chromium_bookmarks(bm_path, max_bytes=len(bm_bytes), **common_kw)
    assert len(evs) == 1 and evs[0].kind == "bookmark" and evs[0].t_start > 0
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        _parse_chromium_bookmarks(bm_path, max_bytes=len(bm_bytes) - 1, **common_kw)

    # 2. Symlink & dangling symlink -> ELOOP
    sym_bm = tmp_path / "Bookmarks_sym"
    sym_bm.symlink_to(bm_path)
    with pytest.raises(OSError) as sym_exc:
        _parse_chromium_bookmarks(sym_bm, **common_kw)
    assert sym_exc.value.errno == errno.ELOOP

    dang_bm = tmp_path / "Bookmarks_dang"
    dang_bm.symlink_to(tmp_path / "missing_bm")
    with pytest.raises(OSError) as dang_exc:
        _parse_chromium_bookmarks(dang_bm, **common_kw)
    assert dang_exc.value.errno == errno.ELOOP

    # 3. Directory -> EINVAL
    dir_bm = tmp_path / "Bookmarks_dir"
    dir_bm.mkdir()
    with pytest.raises(OSError) as dir_exc:
        _parse_chromium_bookmarks(dir_bm, **common_kw)
    assert dir_exc.value.errno == errno.EINVAL

    # 4. POSIX FIFO -> EINVAL in < 1s (direct + TOCTOU bypassing os.lstat pre-check)
    if hasattr(os, "mkfifo"):
        fifo_bm = tmp_path / "Bookmarks_fifo"
        os.mkfifo(fifo_bm)
        t0 = time.monotonic()
        with pytest.raises(OSError) as fifo_exc:
            _parse_chromium_bookmarks(fifo_bm, **common_kw)
        assert time.monotonic() - t0 < 1.0
        assert fifo_exc.value.errno == errno.EINVAL

        real_st = os.lstat(bm_path)
        orig_lstat = os.lstat
        with monkeypatch.context() as mp:
            mp.setattr(
                os,
                "lstat",
                lambda p, *a, **kw: real_st if Path(p) == fifo_bm else orig_lstat(p, *a, **kw),
            )
            t1 = time.monotonic()
            with pytest.raises(OSError) as toctou_exc:
                _parse_chromium_bookmarks(fifo_bm, **common_kw)
            assert time.monotonic() - t1 < 1.0
            assert toctou_exc.value.errno == errno.EINVAL


def test_browser_doctor_sync_and_snapshot_guard_hostile_files_while_preserving_profile_compat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A. History aliases are supported, but bookmark imports require safe parent directories.
    profile_dir = tmp_path / "ChromeProfile" / "Default"
    profile_dir.mkdir(parents=True)
    db_path = profile_dir / "History"
    bm_path = profile_dir / "Bookmarks"
    _make_chromium_history_db(db_path)
    bm_path.write_bytes(_sample_bookmarks_json())

    # History remains readable independently of bookmark eligibility.
    alias_root = tmp_path / "ChromeAlias"
    alias_root.symlink_to(profile_dir.parent, target_is_directory=True)
    discovered = discover_browser_sources(tmp_path / "empty_home", extra_paths=[alias_root])
    assert len(discovered) == 1
    assert discovered[0].bookmarks_path is not None

    with closing(HubStore(tmp_path / "hub_browser_alias")) as store:
        alias = BrowserHistoryCollector(sources=discovered, data_dir=tmp_path / "cfg_alias")
        assert alias.doctor()["profiles"][0]["bookmarks_available"] is False
        alias_report = run_collector(alias, DirectHubSink(store), HubCheckpointStore(store))
        assert alias_report.created == 1
        assert any(":bookmarks:" in error for error in alias_report.errors)

    discovered = discover_browser_sources(tmp_path / "empty_home", extra_paths=[profile_dir.parent])
    assert len(discovered) == 1
    with closing(HubStore(tmp_path / "hub_browser_ok")) as store:
        col_ok = BrowserHistoryCollector(sources=discovered, data_dir=tmp_path / "cfg_ok")
        doc_ok = col_ok.doctor()
        assert doc_ok["readable_profiles"] == 1
        assert doc_ok["profiles"][0]["readable"] is True
        assert doc_ok["profiles"][0]["bookmarks_available"] is True
        rep_ok = run_collector(col_ok, DirectHubSink(store), HubCheckpointStore(store))
        assert rep_ok.created == 2  # 1 page_visit + 1 bookmark

    # B. Hostile leaf `db_path`: symlink, directory, POSIX FIFO (< 1s)
    sym_db = tmp_path / "History_sym"
    sym_db.symlink_to(db_path)
    dir_db = tmp_path / "History_dir"
    dir_db.mkdir()
    hostile_dbs: list[tuple[Path, int]] = [(sym_db, errno.ELOOP), (dir_db, errno.EINVAL)]
    if hasattr(os, "mkfifo"):
        fifo_db = tmp_path / "History_fifo"
        os.mkfifo(fifo_db)
        hostile_dbs.append((fifo_db, errno.EINVAL))

    for bad_db, expected_errno in hostile_dbs:
        with pytest.raises(OSError) as sig_exc:
            _db_freshness_signature(bad_db)
        assert sig_exc.value.errno == expected_errno

        t0 = time.monotonic()
        with pytest.raises(OSError) as snap_exc:
            _snapshot_sqlite_run(bad_db, lambda _c: None)
        assert time.monotonic() - t0 < 1.0
        assert snap_exc.value.errno == expected_errno

        src_bad = BrowserProfileSource(
            browser="chrome", engine="chromium", profile="Bad", db_path=bad_db
        )
        col_bad = BrowserHistoryCollector(sources=[src_bad], data_dir=tmp_path / "cfg_bad")
        t1 = time.monotonic()
        doc_bad = col_bad.doctor()
        assert time.monotonic() - t1 < 1.0
        assert doc_bad["readable_profiles"] == 0
        assert doc_bad["profiles"][0]["readable"] is False
        assert doc_bad["profiles"][0]["error"]

        with closing(HubStore(tmp_path / f"hub_{bad_db.name}")) as store:
            t2 = time.monotonic()
            rep_bad = run_collector(col_bad, DirectHubSink(store), HubCheckpointStore(store))
            assert time.monotonic() - t2 < 1.0
            assert rep_bad.created == 0
            assert rep_bad.skipped_errors == 1

    # C. Hostile leaf `bookmarks_path` (symlink, FIFO < 1s, dir, oversized):
    #    History still syncs, bookmarks fail closed cleanly!
    bm_cases: list[Path] = []
    sym_bm = profile_dir / "Bookmarks_sym"
    sym_bm.symlink_to(bm_path)
    bm_cases.append(sym_bm)
    dir_bm = profile_dir / "Bookmarks_dir"
    dir_bm.mkdir()
    bm_cases.append(dir_bm)
    if hasattr(os, "mkfifo"):
        fifo_bm = profile_dir / "Bookmarks_fifo"
        os.mkfifo(fifo_bm)
        bm_cases.append(fifo_bm)

    for bad_bm in bm_cases:
        src_bm = BrowserProfileSource(
            browser="chrome",
            engine="chromium",
            profile="BadBM",
            db_path=db_path,
            bookmarks_path=bad_bm,
        )
        col_bm = BrowserHistoryCollector(sources=[src_bm], data_dir=tmp_path / f"cfg_{bad_bm.name}")
        doc_bm = col_bm.doctor()
        assert doc_bm["profiles"][0]["bookmarks_available"] is False
        with closing(HubStore(tmp_path / f"hub_{bad_bm.name}")) as store:
            t0 = time.monotonic()
            rep_bm = run_collector(col_bm, DirectHubSink(store), HubCheckpointStore(store))
            assert time.monotonic() - t0 < 1.0
            assert rep_bm.created == 1  # History page_visit synced; hostile bookmarks rejected!
            assert rep_bm.skipped_errors == 1
            assert any(":bookmarks:" in e for e in rep_bm.errors)

    # Oversized Bookmarks JSON fails closed without crashing history sync
    src_big_bm = BrowserProfileSource(
        browser="chrome",
        engine="chromium",
        profile="BigBM",
        db_path=db_path,
        bookmarks_path=bm_path,
    )
    col_big_bm = BrowserHistoryCollector(sources=[src_big_bm], data_dir=tmp_path / "cfg_big_bm")
    with monkeypatch.context() as mp, closing(HubStore(tmp_path / "hub_big_bm")) as store:
        mp.setattr(browser_mod, "MAX_BROWSER_BOOKMARKS_BYTES", 32)
        rep_big_bm = run_collector(col_big_bm, DirectHubSink(store), HubCheckpointStore(store))
        assert rep_big_bm.created == 1  # History synced; oversized Bookmarks rejected
        assert rep_big_bm.skipped_errors == 1
        assert any(":bookmarks:" in e for e in rep_big_bm.errors)

    # D. `discover_browser_sources` skips symlinked leaf `History` / `Bookmarks`
    sym_prof = tmp_path / "SymLeafProfile" / "Default"
    sym_prof.mkdir(parents=True)
    (sym_prof / "History").symlink_to(db_path)
    (sym_prof / "Bookmarks").symlink_to(bm_path)
    assert discover_browser_sources(tmp_path / "empty_home2", extra_paths=[sym_prof.parent]) == []
