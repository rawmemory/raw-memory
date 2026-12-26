"""Wave 3Y-1 regression & adversarial tests (`#693` Part 1):
1. P0-1: `.rmplugin` zip-bomb OOM bypass (spoofed `info.file_size` on manifest & members, duplicates).
2. P1-1: `HttpHubSink` spool size/disk-free caps, O(1) append, ENOSPC-safe in-place drain/compaction,
   bounded plain & `.zst` `read_incremental_jsonl` (with `O_NOFOLLOW | O_NONBLOCK` + `S_ISREG`),
   bounded `_request_json`, and `open_loopback_aware` scheme/URL validation.
3. P1-2: `ai_chat` 7d/2000-row sub-batched orphan GC + Codex state compaction + self-healing bloat cleanup,
   and `clipcontext` rolling-window manifest checkpoint cap without false withdrawals.
4. P1-3: Browser DB copy size + free-disk headroom guards + `try/finally` temp cleanup,
   and ActivityWatch loopback/HTTPS SSRF guard, `bid` percent-encoding, and bounded HTTP reads.
"""

from __future__ import annotations

import errno
import hashlib
import http.server
import io
import json
import os
import sqlite3
import struct
import threading
import time
import urllib.error
import urllib.request
import zipfile
from collections import namedtuple
from contextlib import closing, suppress
from pathlib import Path
from typing import Any

import pytest

from context_collectors import browser as browser_mod
from context_collectors import clipcontext as clip_mod
from context_collectors import runtime as runtime_mod
from context_collectors import window as window_mod
from context_collectors.ai_chat import collector as ai_collector_mod
from context_collectors.ai_chat.collector import (
    DEFAULT_CHECKPOINT_GC_BATCH_SIZE,
    DEFAULT_CHECKPOINT_GC_MIN_AGE_DAYS,
    AIChatCollector,
    AIChatPaths,
    _compact_codex_state,
)
from context_collectors.browser import (
    BrowserHistoryCollector,
    BrowserProfileSource,
    _snapshot_sqlite_run,
)
from context_collectors.clipcontext import (
    DEFAULT_MAX_CHECKPOINT_CHUNKS,
    ClipContextCollector,
)
from context_collectors.runtime import (
    DirectHubSink,
    HttpHubSink,
    HubCheckpointStore,
    open_loopback_aware,
    open_maybe_zstd,
    read_bounded_response,
    read_incremental_jsonl,
    run_collector,
)
from context_collectors.window import (
    WindowFocusCollector,
    fetch_activitywatch_window_samples,
)
from context_eval import plugin_manager as pm_mod
from context_eval.plugin_manager import PluginManager
from context_hub.models import RawEventIn
from context_hub.store import HubStore

_DiskUsage = namedtuple("_DiskUsage", ("total", "used", "free"))
_MIB = 1024 * 1024
_GIB = 1024 * 1024 * 1024


# ===========================================================================
# Helpers
# ===========================================================================


def _make_spoofed_zip(entries: list[tuple[str, bytes, int | None]]) -> bytes:
    """Create a ZIP archive and optionally spoof `uncompressed_size` headers to simulate a zip-bomb."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for name, data, _spoof_size in entries:
            zf.writestr(name, data)
    raw = bytearray(buf.getvalue())

    # Patch both Local File Header (PK\x03\x04) and Central Directory Header (PK\x01\x02)
    # `uncompressed_size` fields so `ZipInfo.file_size` lies while the deflate stream stays huge.
    spoof_map = {name.encode("utf-8"): spoof for name, _, spoof in entries if spoof is not None}

    pos = 0
    while pos + 30 <= len(raw):
        idx = raw.find(b"PK\x03\x04", pos)
        if idx < 0 or idx + 30 > len(raw):
            break
        fname_len = struct.unpack_from("<H", raw, idx + 26)[0]
        fname = bytes(raw[idx + 30 : idx + 30 + fname_len])
        if fname in spoof_map:
            struct.pack_into("<I", raw, idx + 22, spoof_map[fname])
        pos = idx + 4

    pos = 0
    while pos + 46 <= len(raw):
        idx = raw.find(b"PK\x01\x02", pos)
        if idx < 0 or idx + 46 > len(raw):
            break
        fname_len = struct.unpack_from("<H", raw, idx + 28)[0]
        fname = bytes(raw[idx + 46 : idx + 46 + fname_len])
        if fname in spoof_map:
            struct.pack_into("<I", raw, idx + 24, spoof_map[fname])
        pos = idx + 4

    return bytes(raw)


def _valid_manifest_bytes(plugin_id: str = "rawmemory-connector-w3y-demo", ns: str = "notes.w3y_demo") -> bytes:
    return json.dumps(
        {
            "protocol_version": 1,
            "id": plugin_id,
            "name": "W3Y Demo",
            "version": "0.1.0",
            "source_namespace": ns,
            "description": "Synthetic plugin for Wave 3Y testing",
            "actions": [
                {
                    "id": "sync",
                    "label": "Sync",
                    "command": ["python3", "scripts/sync.py"],
                }
            ],
        }
    ).encode("utf-8")


def _sample_raw_event(source_id: str, text: str = "sample payload") -> RawEventIn:
    return RawEventIn(
        source="notes.manual",
        kind="note",
        t_start=1_766_700_000_000,
        t_end=1_766_700_000_000,
        actor="self",
        content={"title": source_id, "text": text},
        provenance={"connector": "w3y-test", "source_id": source_id},
    )


def _set_checkpoint_updated_at(
    store_or_db: HubStore | Path,
    collector: str,
    source_key: str,
    updated_at_ms: int,
) -> None:
    if isinstance(store_or_db, HubStore):
        with store_or_db._tx(True) as conn:
            conn.execute(
                "UPDATE collector_checkpoints SET updated_at=? WHERE collector=? AND source_key=?",
                (updated_at_ms, collector, source_key),
            )
    else:
        conn = sqlite3.connect(str(store_or_db), timeout=15)
        try:
            conn.execute(
                "UPDATE collector_checkpoints SET updated_at=? WHERE collector=? AND source_key=?",
                (updated_at_ms, collector, source_key),
            )
            conn.commit()
        finally:
            conn.close()


# ===========================================================================
# 1. P0-1: `.rmplugin` Zip-Bomb OOM Bypass
# ===========================================================================


@pytest.mark.parametrize("member_name", ["manifest.json", "demo-plugin/manifest.json"])
def test_rmplugin_manifest_zip_bomb_with_spoofed_header_aborts_before_oom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, member_name: str
) -> None:
    """Oversized `manifest.json` (and spoofed `info.file_size` streams) MUST abort at `MAX_MANIFEST_BYTES + 1`."""
    # 1. Real 12 MiB highly-compressed manifest.json (< 150 MiB archive limit so header sum passes!)
    #    Prior `zf.read(...)` allocated all 12+ MiB into RAM; bounded streamed reader stops at 1 MiB + 1!
    huge_manifest = b"{" + (b" " * (12 * _MIB)) + b"}"
    real_bomb_bytes = _make_spoofed_zip([(member_name, huge_manifest, None)])
    assert len(real_bomb_bytes) < 64 * 1024

    bytes_decompressed = {"n": 0}
    orig_open = zipfile.ZipFile.open

    def _counting_open(self_zf: zipfile.ZipFile, *args: Any, **kwargs: Any) -> Any:
        fh = orig_open(self_zf, *args, **kwargs)

        class _CountingReader:
            def __enter__(self) -> _CountingReader:
                fh.__enter__()
                return self

            def __exit__(self, *exc: Any) -> Any:
                return fh.__exit__(*exc)

            def read(self, n: int = -1) -> bytes:
                assert n > 0, "Unbounded zip member read() detected!"
                data = fh.read(n)
                bytes_decompressed["n"] += len(data)
                return data

        return _CountingReader()

    monkeypatch.setattr(zipfile.ZipFile, "open", _counting_open)

    mgr = PluginManager(tmp_path / "hub_zipbomb")
    with pytest.raises(ValueError, match="uncompressed size"):
        mgr.install_from_zip_bytes(real_bomb_bytes)

    # Aborted strictly at MAX_MANIFEST_BYTES + 1, NEVER decompressing 12 MiB!
    assert bytes_decompressed["n"] == pm_mod.MAX_MANIFEST_BYTES + 1
    assert not (tmp_path / "hub_zipbomb" / "plugins").exists() or not list(
        (tmp_path / "hub_zipbomb" / "plugins").iterdir()
    )

    # 2. Spoofed ZIP header (`info.file_size = 64`) whose decompressed stream STILL yields 12 MiB
    #    (independent of CPython's internal `_left` clamp): bounded reader STILL aborts at 1 MiB + 1!
    monkeypatch.setattr(zipfile.ZipFile, "open", orig_open)
    tiny_zip_bytes = _make_spoofed_zip([(member_name, b"{}", None)])
    spoof_read = {"n": 0}

    def _spoofed_stream_open(_self_zf: zipfile.ZipFile, info: Any, *_a: Any, **_kw: Any) -> Any:
        assert info.file_size < 100  # Untrusted header claims tiny file

        class _InfiniteBombStream:
            def __enter__(self) -> _InfiniteBombStream:
                return self

            def __exit__(self, *_exc: Any) -> None:
                return None

            def read(self, n: int = -1) -> bytes:
                assert n > 0, "Unbounded zip member read() detected!"
                spoof_read["n"] += n
                return b" " * n

        return _InfiniteBombStream()

    monkeypatch.setattr(zipfile.ZipFile, "open", _spoofed_stream_open)
    with pytest.raises(ValueError, match="uncompressed size"):
        mgr.install_from_zip_bytes(tiny_zip_bytes)
    assert spoof_read["n"] == pm_mod.MAX_MANIFEST_BYTES + 1

    # 3. Binary-patched spoofed ZIP header (`uncompressed_size = 64`) is also cleanly rejected!
    monkeypatch.setattr(zipfile.ZipFile, "open", orig_open)
    patched_bomb = _make_spoofed_zip([(member_name, huge_manifest, 64)])
    with pytest.raises((ValueError, zipfile.BadZipFile)):
        mgr.install_from_zip_bytes(patched_bomb)


def test_rmplugin_member_zip_bomb_spoofed_header_duplicates_and_local_symlink_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spoofed payload member bomb, duplicate archive entries, and symlinked local archives are rejected."""
    mgr = PluginManager(tmp_path / "hub_member_bomb")

    # 1. Payload member claiming tiny header `file_size=16` while streaming 4 MiB under 256 KiB cap
    base_zip = _make_spoofed_zip(
        [
            ("manifest.json", _valid_manifest_bytes(), None),
            ("scripts/sync.py", b"print('ok')\n", None),
            ("data/bomb.bin", b"0123456789abcdef", None),
        ]
    )
    orig_open = zipfile.ZipFile.open
    bomb_read = {"n": 0}

    def _spoof_member_open(self_zf: zipfile.ZipFile, info: Any, *args: Any, **kwargs: Any) -> Any:
        name = info.filename if isinstance(info, zipfile.ZipInfo) else str(info)
        if name == "data/bomb.bin":
            class _MemberBombStream:
                def __enter__(self) -> _MemberBombStream:
                    return self

                def __exit__(self, *_exc: Any) -> None:
                    return None

                def read(self, n: int = -1) -> bytes:
                    assert n > 0
                    bomb_read["n"] += n
                    return b"\x00" * n

            return _MemberBombStream()
        return orig_open(self_zf, info, *args, **kwargs)

    monkeypatch.setattr(pm_mod, "MAX_UNCOMPRESSED_BYTES", 256 * 1024)
    monkeypatch.setattr(zipfile.ZipFile, "open", _spoof_member_open)
    with pytest.raises(ValueError, match="uncompressed size"):
        mgr.install_from_zip_bytes(base_zip)
    assert bomb_read["n"] <= 256 * 1024 + 1
    assert not (mgr.plugins_dir / "rawmemory-connector-w3y-demo").exists()
    monkeypatch.setattr(zipfile.ZipFile, "open", orig_open)

    # 2. Duplicate manifest.json entries rejected
    monkeypatch.setattr(pm_mod, "MAX_UNCOMPRESSED_BYTES", 150 * _MIB)
    dup_manifest_buf = io.BytesIO()
    with zipfile.ZipFile(dup_manifest_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", _valid_manifest_bytes())
        zf.writestr("manifest.json", _valid_manifest_bytes())
    with pytest.raises(ValueError, match="duplicate manifest.json"):
        mgr.install_from_zip_bytes(dup_manifest_buf.getvalue())

    # 3. Duplicate non-manifest member path rejected
    dup_member_buf = io.BytesIO()
    with zipfile.ZipFile(dup_member_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", _valid_manifest_bytes())
        zf.writestr("scripts/sync.py", b"print('a')\n")
        zf.writestr("scripts/sync.py", b"print('b')\n")
    with pytest.raises(ValueError, match="duplicate member path"):
        mgr.install_from_zip_bytes(dup_member_buf.getvalue())

    # 4. Symlinked local .rmplugin rejected by install_from_url without following symlink
    real_pkg = tmp_path / "real.rmplugin"
    ok_buf = io.BytesIO()
    with zipfile.ZipFile(ok_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", _valid_manifest_bytes())
        zf.writestr("scripts/sync.py", b"print('ok')\n")
    real_pkg.write_bytes(ok_buf.getvalue())
    sym_pkg = tmp_path / "link.rmplugin"
    sym_pkg.symlink_to(real_pkg)
    with pytest.raises(OSError):
        mgr.install_from_url(str(sym_pkg))


# ===========================================================================
# 2. P1-1: Spool Disk-Full ENOSPC Trap & Unbounded JSONL/HTTP Reads
# ===========================================================================


def test_http_hub_sink_spool_cap_disk_headroom_and_o1_append_without_full_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spool enforces size & free-disk caps and appends in O(1) without re-validating entire spool."""
    spool_dir = tmp_path / "spool"
    sink = HttpHubSink(
        "http://127.0.0.1:9",
        spool_dir=spool_dir,
        max_spool_bytes=2048,
        min_free_disk_bytes=10 * _MIB,
    )
    monkeypatch.setattr(
        sink, "_request_json", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("offline"))
    )
    monkeypatch.setattr(
        runtime_mod.shutil,
        "disk_usage",
        lambda _p: _DiskUsage(100 * _GIB, 50 * _GIB, 50 * _GIB),
    )

    # First append creates the spool cleanly
    r1 = sink.emit_batch("demo", [_sample_raw_event("ev-1", "a" * 300)])
    assert r1["spooled"] == 1
    spool_file = spool_dir / "demo.jsonl"
    size_after_1 = spool_file.stat().st_size
    assert 0 < size_after_1 < 2048

    # Subsequent append when file ends with '\n' MUST perform ZERO RawEventIn.model_validate_json calls!
    validate_calls = {"n": 0}
    orig_validate = RawEventIn.model_validate_json

    def _spy_validate(raw: Any, *args: Any, **kwargs: Any) -> Any:
        validate_calls["n"] += 1
        return orig_validate(raw, *args, **kwargs)

    monkeypatch.setattr(RawEventIn, "model_validate_json", _spy_validate)
    r2 = sink.emit_batch("demo", [_sample_raw_event("ev-2", "b" * 300)])
    assert r2["spooled"] == 1
    assert validate_calls["n"] == 0

    # If the trailing newline is missing on a multi-line spool, ONLY the last 1 line is validated!
    content_no_nl = spool_file.read_bytes().rstrip(b"\n")
    spool_file.write_bytes(content_no_nl)
    r3 = sink.emit_batch("demo", [_sample_raw_event("ev-3", "c" * 300)])
    assert r3["spooled"] == 1
    assert validate_calls["n"] == 1

    # Exceeding max_spool_bytes raises ENOSPC and does NOT grow the spool file!
    size_before_cap = spool_file.stat().st_size
    with pytest.raises(OSError) as cap_exc:
        sink.emit_batch("demo", [_sample_raw_event("ev-huge", "x" * 1500)])
    assert cap_exc.value.errno == errno.ENOSPC
    assert spool_file.stat().st_size == size_before_cap

    # Low free disk headroom raises ENOSPC before writing!
    monkeypatch.setattr(
        runtime_mod.shutil,
        "disk_usage",
        lambda _p: _DiskUsage(100 * _GIB, 100 * _GIB - 1 * _MIB, 1 * _MIB),
    )
    with pytest.raises(OSError) as low_exc:
        sink.emit_batch("demo", [_sample_raw_event("ev-low", "y" * 20)])
    assert low_exc.value.errno == errno.ENOSPC
    assert spool_file.stat().st_size == size_before_cap


def test_http_hub_sink_drain_spool_recovers_from_enospc_in_place_without_death_spiral(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Partial and full `drain_spool` make forward progress even when disk has 0 extra space (ENOSPC)."""
    spool_dir = tmp_path / "spool_enospc"
    sink = HttpHubSink(
        "http://127.0.0.1:9",
        spool_dir=spool_dir,
        batch_size=2,
        max_spool_bytes=64 * 1024,
        min_free_disk_bytes=0,
    )
    events = [_sample_raw_event(f"ev-{i}", f"body-{i}-" + ("z" * 120)) for i in range(6)]
    monkeypatch.setattr(
        sink, "_request_json", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("offline"))
    )
    assert sink.emit_batch("demo", events)["spooled"] == 6
    spool_file = spool_dir / "demo.jsonl"
    initial_size = spool_file.stat().st_size

    # Simulate 100%-full disk where atomic_write_text always raises ENOSPC and disk_usage.free == 0!
    monkeypatch.setattr(
        runtime_mod.shutil,
        "disk_usage",
        lambda _p: _DiskUsage(100 * _GIB, 100 * _GIB, 0),
    )
    monkeypatch.setattr(
        runtime_mod,
        "atomic_write_text",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError(errno.ENOSPC, "No space left on device")),
    )
    # Also assert stream drain does NOT call `_queued()` (no full-file list load in RAM!)
    monkeypatch.setattr(
        HttpHubSink,
        "_queued",
        classmethod(lambda cls, p: (_ for _ in ()).throw(AssertionError("drain_spool must stream, not call _queued"))),
    )

    delivered: list[str] = []

    def _partial_hub(_method: str, _path: str, payload: dict[str, Any]) -> dict[str, int]:
        batch = payload["events"]
        if len(delivered) >= 2:
            raise OSError("transient hub hiccup on batch 2")
        delivered.extend(ev["provenance"]["source_id"] for ev in batch)
        return {"created": len(batch)}

    monkeypatch.setattr(sink, "_request_json", _partial_hub)
    drained_1 = sink.drain_spool("demo")
    assert drained_1 == 2
    assert delivered == ["ev-0", "ev-1"]
    assert spool_file.is_file()
    assert 0 < spool_file.stat().st_size < initial_size
    remaining_ids = [
        json.loads(line)["provenance"]["source_id"]
        for line in spool_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert remaining_ids == ["ev-2", "ev-3", "ev-4", "ev-5"]

    # Now drain the remaining 4 events -> spool is unlinked cleanly even at 0 free bytes!
    def _full_hub(_method: str, _path: str, payload: dict[str, Any]) -> dict[str, int]:
        batch = payload["events"]
        delivered.extend(ev["provenance"]["source_id"] for ev in batch)
        return {"created": len(batch)}

    monkeypatch.setattr(sink, "_request_json", _full_hub)
    drained_2 = sink.drain_spool("demo")
    assert drained_2 == 4
    assert delivered == [f"ev-{i}" for i in range(6)]
    # Also test clear-queue fallback when unlink raises OSError -> ftruncate(0) clears pending!
    assert not spool_file.exists()
    assert sink.has_pending("demo") is False
    monkeypatch.setattr(
        runtime_mod.shutil,
        "disk_usage",
        lambda _p: _DiskUsage(100 * _GIB, 50 * _GIB, 50 * _GIB),
    )
    monkeypatch.setattr(
        sink, "_request_json", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("offline"))
    )
    assert sink.emit_batch("demo", [_sample_raw_event("ev-trunc", "z" * 40)])["spooled"] == 1
    monkeypatch.setattr(sink, "_request_json", _full_hub)
    monkeypatch.setattr(
        Path,
        "unlink",
        lambda self, missing_ok=False: (_ for _ in ()).throw(OSError(errno.EPERM, "unlink blocked")),
    )
    assert sink.drain_spool("demo") == 1
    assert spool_file.stat().st_size == 0
    assert sink.has_pending("demo") is False


def test_read_incremental_jsonl_bounds_plain_and_zstd_and_refuses_symlinks_and_fifos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both plain and `.zst` JSONL enforce line/byte caps and refuse symlinks & FIFOs without hanging."""
    # 1. Plain JSONL: oversized complete line skipped; valid neighbors preserved; max_batch_bytes splits cleanly
    plain = tmp_path / "events.jsonl"
    line_ok_1 = json.dumps({"seq": 1, "msg": "alpha"}) + "\n"
    line_huge = json.dumps({"seq": 2, "msg": "X" * 2048}) + "\n"
    line_ok_3 = json.dumps({"seq": 3, "msg": "beta"}) + "\n"
    line_ok_4 = json.dumps({"seq": 4, "msg": "gamma"}) + "\n"
    partial_huge = '{"seq":5,"msg":"' + ("Y" * 1500)  # no newline!
    plain.write_text(line_ok_1 + line_huge + line_ok_3 + line_ok_4 + partial_huge, encoding="utf-8")

    b1 = read_incremental_jsonl(plain, None, max_lines=100, max_line_bytes=512, max_batch_bytes=4096)
    assert [r[1]["seq"] for r in b1.records] == [1, 3, 4]
    assert b1.skipped_errors == 1
    assert b1.next_offset == len((line_ok_1 + line_huge + line_ok_3 + line_ok_4).encode("utf-8"))

    # Byte-bounded batch splits multi-line plain file and sets batch_limit_reached=True
    multi = tmp_path / "multi.jsonl"
    multi.write_text(
        "".join(json.dumps({"seq": i, "pad": "p" * 80}) + "\n" for i in range(10)),
        encoding="utf-8",
    )
    m1 = read_incremental_jsonl(multi, None, max_lines=100, max_line_bytes=512, max_batch_bytes=250)
    assert len(m1.records) >= 1 and len(m1.records) < 10
    assert m1.batch_limit_reached is True
    cp = {
        "inode": m1.inode,
        "file_size": m1.file_size,
        "mtime_ns": m1.mtime_ns,
        "byte_offset": m1.next_offset,
        "cursor": {"line_no": m1.next_line_no},
    }
    m2 = read_incremental_jsonl(multi, cp, max_lines=100, max_line_bytes=512, max_batch_bytes=4096)
    assert [r[1]["seq"] for r in m1.records] + [r[1]["seq"] for r in m2.records] == list(range(10))

    # 2. Symlink refusal on both read_incremental_jsonl and open_maybe_zstd
    sym = tmp_path / "link.jsonl"
    sym.symlink_to(multi)
    with pytest.raises(OSError):
        read_incremental_jsonl(sym, None)
    with pytest.raises(OSError), open_maybe_zstd(sym):
        pass

    # 3. FIFO refusal MUST fail immediately (< 1s, zero hang!)
    fifo = tmp_path / "hang.jsonl"
    os.mkfifo(fifo)
    t0 = time.monotonic()
    with pytest.raises(OSError):
        read_incremental_jsonl(fifo, None)
    with pytest.raises(OSError), open_maybe_zstd(fifo):
        pass
    assert time.monotonic() - t0 < 1.0

    # 4. `.zst` stream enforces max_lines, max_line_bytes, AND max_batch_bytes and terminates early cleanly!
    zst_path = tmp_path / "archive.jsonl.zst"
    zst_path.write_bytes(b"synthetic-zstd-placeholder")
    zst_stream_bytes = (
        (json.dumps({"seq": 1, "msg": "first"}) + "\n").encode("utf-8")
        + (json.dumps({"seq": 2, "msg": "Z" * 1024}) + "\n").encode("utf-8")  # oversized
        + b"".join((json.dumps({"seq": i, "msg": "ok"}) + "\n").encode("utf-8") for i in range(3, 50))
    )

    terminated = {"count": 0}

    class _FakeZstdProc:
        def __init__(self, data: bytes) -> None:
            self.stdout = io.BytesIO(data)
            self._rc: int | None = None

        def poll(self) -> int | None:
            return self._rc

        def wait(self, timeout: float | None = None) -> int:
            assert timeout is not None
            if self._rc is None:
                self._rc = 0
            return self._rc

        def terminate(self) -> None:
            terminated["count"] += 1
            self._rc = -15

        def kill(self) -> None:
            self._rc = -9

    monkeypatch.setattr(runtime_mod.subprocess, "Popen", lambda *_a, **_kw: _FakeZstdProc(zst_stream_bytes))
    zb = read_incremental_jsonl(zst_path, None, max_lines=5, max_line_bytes=256, max_batch_bytes=4096)
    assert len(zb.records) == 5
    assert [r[1]["seq"] for r in zb.records] == [1, 3, 4, 5, 6]
    assert zb.skipped_errors == 1
    assert zb.batch_limit_reached is True
    assert terminated["count"] == 1


def test_open_loopback_aware_rejects_non_http_and_request_json_bounds_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`open_loopback_aware` rejects `file://`/non-HTTP schemes, and `_request_json` bounds body reads."""
    for bad_url in (
        "file:///etc/passwd",
        "file://localhost/etc/passwd",
        "ftp://127.0.0.1/file",
        "data:text/plain,hello",
        "gopher://127.0.0.1/",
        "http://127.0.0.1:8765/ok\r\nX-Injected: 1",
        "",
    ):
        with pytest.raises(ValueError):
            open_loopback_aware(bad_url, timeout=1.0)

    with pytest.raises(ValueError, match="non-loopback"):
        open_loopback_aware("https://example.com/api", timeout=1.0, loopback_only=True)

    # Local server returning an oversized JSON response MUST abort before reading entire body
    big_body = b'{"ok":true,"pad":"' + (b"A" * (2 * _MIB)) + b'"}'

    class _BigHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            if length > 0:
                self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(big_body)))
            self.end_headers()
            with suppress(BrokenPipeError):
                self.wfile.write(big_body)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _BigHandler)
    port = int(srv.server_address[1])
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setattr(runtime_mod, "MAX_HUB_HTTP_RESPONSE_BYTES", 64 * 1024)
        sink = HttpHubSink(f"http://127.0.0.1:{port}", timeout_seconds=3.0)
        with pytest.raises(ValueError, match="exceeds maximum size"):
            sink._request_json("POST", "/api/v2/events/batch", {"events": []})
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2.0)

    # Also verify _SafeExternalRedirectHandler refuses file:///ftp:// and cross-origin Authorization redirects
    handler = runtime_mod._SafeExternalRedirectHandler()
    ext_req = urllib.request.Request(
        "https://api.example.com/v1/items",
        headers={"Authorization": "DemoScheme sample-placeholder"},
    )
    for bad_redir in ("file:///etc/passwd", "ftp://files.example.com/x", "https://evil.example.org/steal"):
        with pytest.raises(urllib.error.HTTPError):
            handler.redirect_request(ext_req, None, 302, "Found", {}, bad_redir)

    # Also verify read_bounded_response directly stops reading immediately past limit
    stream = io.BytesIO(b"x" * 200_000)
    with pytest.raises(ValueError, match="exceeds maximum size"):
        read_bounded_response(stream, max_bytes=10_000, chunk_size=4096)
    assert stream.tell() <= 10_001


# ===========================================================================
# 3. P1-2: `ai_chat` Checkpoint Bloat & `clipcontext` Rolling-Window Cap
# ===========================================================================


def test_aichat_orphan_gc_tightened_defaults_subbatches_and_codex_state_compaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ai_chat` prunes >7d orphans in 200-row sub-batches, bounds Codex state, and self-heals bloat."""
    assert DEFAULT_CHECKPOINT_GC_MIN_AGE_DAYS == 7.0
    assert DEFAULT_CHECKPOINT_GC_BATCH_SIZE == 2000

    # 1. Unit check `_compact_codex_state` across active, idle, and compressed sessions
    now_ns = time.time_ns()
    base_ms = 1_766_700_000_000
    bloated_state = {
        "format_version": 1,
        "handoff_turn": False,
        "last_ts_ms": base_ms,
        "seen_turns": {
            **{f"user:old-{i}": base_ms - 60_000 - i for i in range(500)},
            **{f"user:recent-{i}": base_ms - (i % 5_000) for i in range(400)},
            **{f"user:untimed-{i}": -1 for i in range(400)},
        },
        "tool_calls_by_id": {f"call_{i:04d}": "exec_command" for i in range(500)},
    }

    active_compact = _compact_codex_state(
        bloated_state,
        is_compressed=False,
        file_mtime_ns=now_ns - 60 * 1_000_000_000,  # 1 min ago (active)
        now_ns=now_ns,
    )
    assert len(active_compact["seen_turns"]) <= ai_collector_mod._CODEX_ACTIVE_MAX_SEEN_TURNS
    assert len(active_compact["tool_calls_by_id"]) <= ai_collector_mod._CODEX_ACTIVE_MAX_TOOL_CALLS
    assert all(not k.startswith("user:old-") for k in active_compact["seen_turns"])
    assert "call_0499" in active_compact["tool_calls_by_id"]

    idle_compact = _compact_codex_state(
        bloated_state,
        is_compressed=False,
        file_mtime_ns=now_ns - 7200 * 1_000_000_000,  # 2 hours ago (idle)
        now_ns=now_ns,
    )
    assert len(idle_compact["seen_turns"]) <= ai_collector_mod._CODEX_IDLE_MAX_SEEN_TURNS
    assert len(idle_compact["tool_calls_by_id"]) <= ai_collector_mod._CODEX_IDLE_MAX_TOOL_CALLS

    zst_compact = _compact_codex_state(
        bloated_state,
        is_compressed=True,
        file_mtime_ns=now_ns,
        now_ns=now_ns,
    )
    assert zst_compact["seen_turns"] == {}
    assert zst_compact["tool_calls_by_id"] == {}

    # 2. End-to-end GC: 10d-old missing orphans pruned (>7d) in <=200-row sub-batches,
    # 5d-old missing kept, AND a pre-existing 300 KB live Codex checkpoint row is self-healed!
    now_ms_val = int(time.time() * 1000)
    day_ms = 86_400 * 1000
    codex_dir = tmp_path / "codex"
    codex_dir.mkdir()
    live_codex = codex_dir / "rollout-2026-12-26-11111111-2222-4333-8444-555555555599.jsonl"
    live_codex.write_text(
        json.dumps({"timestamp": "2026-12-26T10:00:00Z", "type": "session_meta", "payload": {"id": "11111111-2222-4333-8444-555555555599"}}) + "\n",
        encoding="utf-8",
    )
    idle_epoch = time.time() - 7200
    os.utime(live_codex, (idle_epoch, idle_epoch))
    live_st = live_codex.stat()

    with closing(HubStore(tmp_path / "hub_gc_w3y")) as store:
        cps = HubCheckpointStore(store)
        sink = DirectHubSink(store)

        # Seed 450 missing-file orphans aged 10 days (>7d, <30d)
        for i in range(450):
            key = f"codex:{tmp_path / 'gone' / f'dead-{i:04d}.jsonl'}"
            cps.put("ai_chat", key, file_size=512, cursor={"boundary": "b", "state": {"x": i}})
            _set_checkpoint_updated_at(store, "ai_chat", key, now_ms_val - 10 * day_ms + i)

        # Seed 1 recent missing-file checkpoint aged 5 days (<7d -> MUST stay!)
        recent_key = f"codex:{tmp_path / 'gone' / 'recent-5d.jsonl'}"
        cps.put("ai_chat", recent_key, file_size=512, cursor={"boundary": "b"})
        _set_checkpoint_updated_at(store, "ai_chat", recent_key, now_ms_val - 5 * day_ms)

        # Seed 1 pre-existing bloated ~300 KB Codex checkpoint pointing to `live_codex`
        live_key = f"codex:{live_codex}"
        huge_cursor = {
            "boundary": "a" * 64,
            "malformed": 0,
            "state": {
                "format_version": 1,
                "handoff_turn": False,
                "last_ts_ms": base_ms,
                "seen_turns": {
                    f"user:{'k' * 40}-{i:04d}": base_ms - 86_400_000 - i for i in range(3500)
                },
                "tool_calls_by_id": {f"call_{'t' * 20}_{i:04d}": "exec_command" for i in range(500)},
            },
        }
        assert len(json.dumps(huge_cursor)) > 200_000
        cps.put(
            "ai_chat",
            live_key,
            inode=live_st.st_ino,
            file_size=live_st.st_size,
            mtime_ns=live_st.st_mtime_ns,
            byte_offset=live_st.st_size,
            cursor=huge_cursor,
        )

        # Spy on delete_many to assert bounded <=200 sub-batch sizes
        orig_delete_many = cps.delete_many
        delete_chunk_sizes: list[int] = []

        def _spy_delete_many(collector: str, keys: list[str]) -> int:
            delete_chunk_sizes.append(len(keys))
            return orig_delete_many(collector, keys)

        monkeypatch.setattr(cps, "delete_many", _spy_delete_many)

        col = AIChatCollector(
            AIChatPaths(codex_sessions=codex_dir, enabled_providers={"codex"}),
            data_dir=store.data_dir,
        )
        rep = col.sync(sink, cps)
        assert rep.orphaned_checkpoints_pruned == 450
        assert delete_chunk_sizes == [200, 200, 50]
        assert cps.get("ai_chat", recent_key) is not None

        # Pre-existing bloated 200 KB+ live Codex checkpoint was compacted in place!
        compacted_cp = cps.get("ai_chat", live_key)
        assert compacted_cp is not None
        assert compacted_cp["cursor"]["boundary"] == "a" * 64
        assert len(json.dumps(compacted_cp["cursor"])) < 4096
        assert len(compacted_cp["cursor"]["state"]["seen_turns"]) <= 32
        assert len(compacted_cp["cursor"]["state"]["tool_calls_by_id"]) <= 32


def test_clipcontext_manifest_checkpoint_rolling_window_bounds_growth_without_false_withdrawals(
    tmp_path: Path,
) -> None:
    """Persisted `clipcontext` manifest maps stay capped at `max_checkpoint_chunks` with 0 false withdrawals."""
    assert DEFAULT_MAX_CHECKPOINT_CHUNKS == 512

    raw_dir = tmp_path / "Raw"
    chunks_dir = raw_dir / "chunks"
    chunks_dir.mkdir(parents=True)
    manifest_path = raw_dir / "manifest.json"
    base_ts = int(time.time() * 1000) - 3_600_000

    def _write_manifest(rev: int, chunk_items_map: dict[str, list[dict[str, Any]]]) -> None:
        entries: list[dict[str, Any]] = []
        total = 0
        for name, items in chunk_items_map.items():
            raw = b"".join(json.dumps(it).encode("utf-8") + b"\n" for it in items)
            p = chunks_dir / name
            if not p.exists() or p.read_bytes() != raw:
                p.write_bytes(raw)
            entries.append(
                {
                    "file": f"chunks/{name}",
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "itemCount": len(items),
                }
            )
            total += len(items)
        manifest_path.write_text(
            json.dumps(
                {
                    "schemaVersion": 2,
                    "deviceID": "mac-w3y",
                    "archiveID": "arch-w3y",
                    "revision": rev,
                    "itemCount": total,
                    "chunks": entries,
                }
            ),
            encoding="utf-8",
        )

    def _mk_item(idx: int, *, supported: bool = True) -> dict[str, Any]:
        if supported:
            return {
                "id": f"clip-{idx:04d}",
                "firstCopiedAt": base_ts + idx * 1000,
                "contents": [{"type": "public.utf8-plain-text", "text": f"Clipboard entry {idx}"}],
            }
        return {
            "id": f"clip-unsup-{idx:04d}",
            "firstCopiedAt": base_ts + idx * 1000,
            "contents": [{"type": "public.rtf", "base64": "e1xydGYxfQ=="}],
        }

    with closing(HubStore(tmp_path / "hub_clip_cap")) as store:
        sink = DirectHubSink(store)
        cps = HubCheckpointStore(store)
        col = ClipContextCollector(
            snapshot_path=tmp_path / "missing_snapshot.json",
            raw_manifest_path=manifest_path,
            check_producer_health=False,
            max_checkpoint_chunks=8,
        )

        # Rev 1: 16 chunks (each has 1 supported + 1 unsupported item) -> exceeds cap of 8
        chunks_rev1 = {
            f"{i:08d}.jsonl": [_mk_item(i, supported=True), _mk_item(i, supported=False)]
            for i in range(16)
        }
        _write_manifest(1, chunks_rev1)
        r1 = run_collector(col, sink, cps)
        assert r1.status == "ok"
        assert r1.created == 16
        assert r1.revoked == 0

        cp1 = cps.get(col.name, f"manifest:{manifest_path}")
        assert cp1 is not None
        cur1 = cp1["cursor"]
        for field_name in ("chunk_hashes", "chunk_counts", "chunk_filtered_counts", "chunk_item_ids"):
            assert len(cur1[field_name]) == 8
            assert list(cur1[field_name].keys()) == [f"{i:08d}.jsonl" for i in range(8, 16)]
        assert cur1["unsupported_ids"] == [f"clip-unsup-{i:04d}" for i in range(8, 16)]
        size_rev1 = len(json.dumps(cur1))

        # Rev 2: append 8 MORE chunks (24 total) while keeping chunks 0..15 live -> ZERO false withdrawals
        # and checkpoint JSON stays strictly bounded at steady state!
        chunks_rev2 = {
            **chunks_rev1,
            **{
                f"{i:08d}.jsonl": [_mk_item(i, supported=True), _mk_item(i, supported=False)]
                for i in range(16, 24)
            },
        }
        _write_manifest(2, chunks_rev2)
        r2 = run_collector(col, sink, cps)
        assert r2.status == "ok"
        assert r2.created == 8
        assert r2.revoked == 0
        assert len(store.list_raw(sources=["clipboard"], limit=50)) == 24

        cp2 = cps.get(col.name, f"manifest:{manifest_path}")
        assert cp2 is not None
        cur2 = cp2["cursor"]
        assert len(cur2["chunk_hashes"]) == 8
        assert list(cur2["chunk_hashes"].keys()) == [f"{i:08d}.jsonl" for i in range(16, 24)]
        assert len(json.dumps(cur2)) <= size_rev1 + 64

        # Rev 3: genuinely delete an item from a recent chunk (chunk 23) -> MUST withdraw it cleanly!
        chunks_rev3 = {**chunks_rev2, "00000023.jsonl": [_mk_item(23, supported=False)]}
        _write_manifest(3, chunks_rev3)
        r3 = run_collector(col, sink, cps)
        assert r3.status == "ok"
        assert r3.revoked == 1
        assert len(store.list_raw(sources=["clipboard"], limit=50)) == 23


def test_clipcontext_frozen_prefix_prevents_thrashing_duplicate_proposals_and_missed_withdrawals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verifier P1 regression: >max_checkpoint_chunks must NOT thrash, re-emit, re-propose, or miss withdrawals."""
    raw_dir = tmp_path / "Raw"
    chunks_dir = raw_dir / "chunks"
    chunks_dir.mkdir(parents=True)
    manifest_path = raw_dir / "manifest.json"
    base_ts = int(time.time() * 1000) - 3_600_000

    def _write_manifest(rev: int, chunk_items_map: dict[str, list[dict[str, Any]]]) -> None:
        entries: list[dict[str, Any]] = []
        total = 0
        for name, items in chunk_items_map.items():
            raw = b"".join(json.dumps(it).encode("utf-8") + b"\n" for it in items)
            p = chunks_dir / name
            if not p.exists() or p.read_bytes() != raw:
                p.write_bytes(raw)
            entries.append(
                {
                    "file": f"chunks/{name}",
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "itemCount": len(items),
                }
            )
            total += len(items)
        manifest_path.write_text(
            json.dumps(
                {
                    "schemaVersion": 2,
                    "deviceID": "mac-w3y-thrash",
                    "archiveID": "arch-w3y-thrash",
                    "revision": rev,
                    "itemCount": total,
                    "chunks": entries,
                }
            ),
            encoding="utf-8",
        )

    def _mk(item_id: str, text: str) -> dict[str, Any]:
        return {
            "id": item_id,
            "firstCopiedAt": base_ts,
            "contents": [{"type": "public.utf8-plain-text", "text": text}],
        }

    # Treat `sec-0` as an intercepted API-key item (without embedding any static secret literal).
    monkeypatch.setattr(clip_mod, "_item_contains_api_key", lambda item: item.get("id") == "sec-0")
    proposed_ids: list[str] = []

    with closing(HubStore(tmp_path / "hub_clip_thrash")) as store:
        sink = DirectHubSink(store)
        cps = HubCheckpointStore(store)
        col = ClipContextCollector(
            snapshot_path=tmp_path / "missing_snapshot.json",
            raw_manifest_path=manifest_path,
            check_producer_health=False,
            max_checkpoint_chunks=4,
            api_key_proposer=lambda payload: {"ok": True},
        )

        def _spy_divert(item: dict[str, Any], *, device_id: str, sink: Any) -> clip_mod.DiversionOutcome:
            proposed_ids.append(str(item["id"]))
            return clip_mod.DiversionOutcome(True, [{"ok": True}], proposal_delivered=True)

        monkeypatch.setattr(col, "inspect_and_divert_item", _spy_divert)

        emitted_batches: list[list[str]] = []
        orig_emit_batch = sink.emit_batch

        def _spy_emit_batch(collector: str, events: list[RawEventIn]) -> dict[str, int]:
            emitted_batches.append([ev.provenance.source_id for ev in events])
            return orig_emit_batch(collector, events)

        monkeypatch.setattr(sink, "emit_batch", _spy_emit_batch)

        # Rev 1: 6 chunks c0..c5 (c0 has intercepted secret `sec-0` + normal `clip-0`).
        chunks = {
            "c0.jsonl": [_mk("sec-0", "synthetic-intercepted"), _mk("clip-0", "zero")],
            "c1.jsonl": [_mk("clip-1", "one")],
            "c2.jsonl": [_mk("clip-2", "two")],
            "c3.jsonl": [_mk("clip-3", "three")],
            "c4.jsonl": [_mk("clip-4", "four")],
            "c5.jsonl": [_mk("clip-5", "five")],
        }
        _write_manifest(1, chunks)
        r1 = run_collector(col, sink, cps)
        assert r1.status == "ok"
        assert r1.created == 6
        assert proposed_ids == ["sec-0"]

        cp1 = cps.get(col.name, f"manifest:{manifest_path}")
        assert cp1 is not None
        assert list(cp1["cursor"]["chunk_hashes"].keys()) == ["c2.jsonl", "c3.jsonl", "c4.jsonl", "c5.jsonl"]
        assert cp1["cursor"]["frozen_prefix_count"] == 2
        assert cp1["cursor"]["frozen_prefix_item_count"] == 3
        assert cp1["cursor"]["intercepted_ids"] == ["sec-0"]

        # Rev 2: modify ONLY c5 -> frozen prefix [c0, c1] MUST NOT be re-emitted or re-proposed,
        # and active tail [c2, c3, c4, c5] MUST NOT be evicted!
        emitted_batches.clear()
        chunks = {**chunks, "c5.jsonl": [_mk("clip-5", "five"), _mk("clip-5b", "five-b")]}
        _write_manifest(2, chunks)
        r2 = run_collector(col, sink, cps)
        assert r2.status == "ok"
        assert r2.created == 1
        assert len(emitted_batches) == 1  # ONLY c5 emitted, NEVER c0/c1!
        assert proposed_ids == ["sec-0"]  # ZERO duplicate Vault secret proposals!
        cp2 = cps.get(col.name, f"manifest:{manifest_path}")
        assert cp2 is not None
        assert list(cp2["cursor"]["chunk_hashes"].keys()) == ["c2.jsonl", "c3.jsonl", "c4.jsonl", "c5.jsonl"]

        # Rev 3: delete `clip-2` from recent chunk c2 -> MUST withdraw cleanly (no missed withdrawal!)
        emitted_batches.clear()
        chunks = {**chunks, "c2.jsonl": [_mk("clip-2b", "two-replacement")]}
        _write_manifest(3, chunks)
        r3 = run_collector(col, sink, cps)
        assert r3.status == "ok"
        assert r3.revoked == 1
        assert r3.created == 1
        assert len(emitted_batches) == 1  # ONLY c2 emitted
        assert proposed_ids == ["sec-0"]

        # Rev 4: modify ONLY c5 again -> still 1 batch, 0 duplicate proposals, 0 ping-pong!
        emitted_batches.clear()
        chunks = {**chunks, "c5.jsonl": [_mk("clip-5", "five"), _mk("clip-5b", "five-b"), _mk("clip-5c", "five-c")]}
        _write_manifest(4, chunks)
        r4 = run_collector(col, sink, cps)
        assert r4.status == "ok"
        assert r4.created == 1
        assert r4.revoked == 0
        assert len(emitted_batches) == 1
        assert proposed_ids == ["sec-0"]

        # Rev 5: append c6 so c2 ages smoothly into frozen_prefix_count=3 -> 0 false withdrawals!
        emitted_batches.clear()
        chunks = {**chunks, "c6.jsonl": [_mk("clip-6", "six")]}
        _write_manifest(5, chunks)
        r5 = run_collector(col, sink, cps)
        assert r5.status == "ok"
        assert r5.created == 1
        assert r5.revoked == 0
        assert len(emitted_batches) == 1
        assert proposed_ids == ["sec-0"]
        cp5 = cps.get(col.name, f"manifest:{manifest_path}")
        assert cp5 is not None
        assert cp5["cursor"]["frozen_prefix_count"] == 3
        assert list(cp5["cursor"]["chunk_hashes"].keys()) == ["c3.jsonl", "c4.jsonl", "c5.jsonl", "c6.jsonl"]
        assert cp5["cursor"]["intercepted_ids"] == ["sec-0"]

        # Rev 6: even if c0 mutates forcing a frozen-prefix fallback rescan, `sec-0` is STILL not re-proposed!
        chunks = {**chunks, "c0.jsonl": [_mk("sec-0", "synthetic-intercepted"), _mk("clip-0", "zero"), _mk("clip-0b", "zero-b")]}
        _write_manifest(6, chunks)
        r6 = run_collector(col, sink, cps)
        assert r6.status == "ok"
        assert r6.created == 1
        assert proposed_ids == ["sec-0"]

        # Rev 7: manifest shrinks by removing newest chunk c6 (7 -> 6 chunks, frozen_prefix_count 3 -> 2)
        # MUST NOT retain stale frozen_prefix_item_count or fail on subsequent Rev 8 edit!
        chunks_shrunk = {k: v for k, v in chunks.items() if k != "c6.jsonl"}
        _write_manifest(7, chunks_shrunk)
        r7 = run_collector(col, sink, cps)
        assert r7.status == "ok"
        assert r7.revoked == 1  # clip-6 withdrawn cleanly
        cp7 = cps.get(col.name, f"manifest:{manifest_path}")
        assert cp7 is not None
        assert cp7["cursor"]["frozen_prefix_count"] == 2
        assert cp7["cursor"]["frozen_prefix_item_count"] == 4  # c0 (3 items) + c1 (1 item)
        assert list(cp7["cursor"]["chunk_counts"].keys()) == ["c2.jsonl", "c3.jsonl", "c4.jsonl", "c5.jsonl"]

        # Rev 8: normal edit to c5 succeeds cleanly (no Clipboard item count mismatch!)
        chunks_rev8 = {**chunks_shrunk, "c5.jsonl": [*chunks_shrunk["c5.jsonl"], _mk("clip-5d", "five-d")]}
        _write_manifest(8, chunks_rev8)
        r8 = run_collector(col, sink, cps)
        assert r8.status == "ok"
        assert r8.created == 1
        assert proposed_ids == ["sec-0"]

        # Rev 9: increasing `max_checkpoint_chunks` (4 -> 5) cleanly shrinks frozen prefix (2 -> 1)
        # with exact frozen_prefix_item_count and zero subsequent mismatch!
        col_wider = ClipContextCollector(
            snapshot_path=tmp_path / "missing_snapshot.json",
            raw_manifest_path=manifest_path,
            check_producer_health=False,
            max_checkpoint_chunks=5,
            api_key_proposer=lambda payload: {"ok": True},
        )
        monkeypatch.setattr(col_wider, "inspect_and_divert_item", _spy_divert)
        chunks_rev9 = {**chunks_rev8, "c5.jsonl": [*chunks_rev8["c5.jsonl"], _mk("clip-5e", "five-e")]}
        _write_manifest(9, chunks_rev9)
        r9 = run_collector(col_wider, sink, cps)
        assert r9.status == "ok"
        assert r9.created == 1
        cp9 = cps.get(col_wider.name, f"manifest:{manifest_path}")
        assert cp9 is not None
        assert cp9["cursor"]["frozen_prefix_count"] == 1
        assert cp9["cursor"]["frozen_prefix_item_count"] == 3  # c0 only (3 items)
        assert list(cp9["cursor"]["chunk_counts"].keys()) == ["c1.jsonl", "c2.jsonl", "c3.jsonl", "c4.jsonl", "c5.jsonl"]
        assert proposed_ids == ["sec-0"]

        # Rev 10: follow-up edit under wider cap stays 100% consistent!
        chunks_rev10 = {**chunks_rev9, "c5.jsonl": [*chunks_rev9["c5.jsonl"], _mk("clip-5f", "five-f")]}
        _write_manifest(10, chunks_rev10)
        r10 = run_collector(col_wider, sink, cps)
        assert r10.status == "ok"
        assert r10.created == 1
        assert proposed_ids == ["sec-0"]


# ===========================================================================
# 4. P1-3: Browser DB Disk/Size Guard & ActivityWatch SSRF/Encoding/Read Caps
# ===========================================================================


def _make_chromium_history_db(db_path: Path, *, with_wal: bool = True) -> None:
    conn = sqlite3.connect(db_path)
    if with_wal:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute(
        "CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, title TEXT, visit_count INTEGER, last_visit_time INTEGER)"
    )
    conn.execute(
        "CREATE TABLE visits (id INTEGER PRIMARY KEY, url INTEGER, visit_time INTEGER, visit_duration INTEGER, transition INTEGER)"
    )
    now_us = (int(time.time() * 1000) + 11_644_473_600_000) * 1000
    conn.execute(
        "INSERT INTO urls VALUES (1, 'https://docs.example.org/w3y', 'Wave 3Y Spec', 1, ?)",
        (now_us,),
    )
    conn.execute("INSERT INTO visits VALUES (1, 1, ?, 35000000, 0)", (now_us,))
    conn.commit()
    conn.close()


def test_browser_snapshot_guards_low_disk_and_oversized_db_and_cleans_temp_copies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Browser DB snapshot skips gracefully on 99%-full disk or oversized DB with 0 temp leftovers."""
    db_path = tmp_path / "History"
    _make_chromium_history_db(db_path, with_wal=True)
    isolated_tmp = tmp_path / "isolated_tmp"
    isolated_tmp.mkdir()
    monkeypatch.setattr(browser_mod.tempfile, "gettempdir", lambda: str(isolated_tmp))
    monkeypatch.setenv("TMPDIR", str(isolated_tmp))

    src = BrowserProfileSource(
        browser="chrome",
        engine="chromium",
        profile="Default",
        db_path=db_path,
    )
    col = BrowserHistoryCollector(sources=[src], since_days=7.0, data_dir=tmp_path / "cfg")

    # 1. Simulate 99%-full disk (< 512 MiB headroom) -> skips BEFORE copying, 0 temp files created
    monkeypatch.setattr(
        browser_mod.shutil,
        "disk_usage",
        lambda _p: _DiskUsage(460 * _GIB, 459 * _GIB + 800 * _MIB, 200 * _MIB),
    )
    with pytest.raises(OSError) as low_exc:
        _snapshot_sqlite_run(db_path, lambda _c: None)
    assert low_exc.value.errno == errno.ENOSPC
    assert list(isolated_tmp.iterdir()) == []

    with closing(HubStore(tmp_path / "hub_browser_low")) as store:
        rep_low = run_collector(col, DirectHubSink(store), HubCheckpointStore(store))
        assert rep_low.profiles[0]["status"] == "skipped_low_disk"
        assert rep_low.created == 0
        assert store.get_collector_checkpoint("browser", src.source_key) is None
        assert list(isolated_tmp.iterdir()) == []

    # 2. Oversized DB (> max_db_bytes) -> skips BEFORE copying, marks skipped_oversized_db
    monkeypatch.setattr(
        browser_mod.shutil,
        "disk_usage",
        lambda _p: _DiskUsage(460 * _GIB, 100 * _GIB, 360 * _GIB),
    )
    monkeypatch.setattr(browser_mod, "MAX_BROWSER_DB_COPY_BYTES", 1024)
    with pytest.raises(OSError) as big_exc:
        _snapshot_sqlite_run(db_path, lambda _c: None)
    assert big_exc.value.errno == errno.EFBIG
    assert list(isolated_tmp.iterdir()) == []

    with closing(HubStore(tmp_path / "hub_browser_big")) as store:
        rep_big = run_collector(col, DirectHubSink(store), HubCheckpointStore(store))
        assert rep_big.profiles[0]["status"] == "skipped_oversized_db"
        assert rep_big.created == 0
        assert list(isolated_tmp.iterdir()) == []

    # 3. Callback exception inside _snapshot_sqlite_run still unlinks temp copies cleanly in finally!
    monkeypatch.setattr(browser_mod, "MAX_BROWSER_DB_COPY_BYTES", 512 * _MIB)
    with pytest.raises(RuntimeError, match="boom"):
        _snapshot_sqlite_run(db_path, lambda _c: (_ for _ in ()).throw(RuntimeError("boom")))
    assert list(isolated_tmp.iterdir()) == []


def test_activitywatch_ssrf_guard_bid_percent_encoding_and_bounded_http_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ActivityWatch rejects file:///SSRF URLs, percent-encodes bucket IDs, and bounds response reads."""
    # 1. Reject file://, ftp://, metadata SSRF, arbitrary remote hosts, and non-HTTPS allowlisted hosts
    for bad_url in (
        "file:///etc/passwd",
        "ftp://127.0.0.1:5600",
        "http://169.254.169.254",
        "http://10.0.0.5:5600",
        "http://evil.example.com:5600",
        "https://evil.example.com:5600",
        "http://user:pass@127.0.0.1:5600",
        "http://127.0.0.1:5600?x=1",
        "http://127.0.0.1:5600\r\nHost: evil",
    ):
        with pytest.raises(ValueError):
            fetch_activitywatch_window_samples(base_url=bad_url, timeout=1.0)
        wc = WindowFocusCollector(activitywatch_url=bad_url)
        assert wc._activitywatch_available() is False

    # Allowlisted remote host requires HTTPS (cleartext HTTP still rejected!)
    with pytest.raises(ValueError, match="https://"):
        fetch_activitywatch_window_samples(
            base_url="http://aw.trusted.example:5600",
            allowed_hosts=["aw.trusted.example"],
            timeout=1.0,
        )

    # Remote allowlisted ActivityWatch redirects MUST stay on HTTPS + allowlisted host only!
    aw_redir = window_mod._AllowlistedActivityWatchRedirectHandler(
        frozenset({"aw.trusted.example"})
    )
    remote_req = urllib.request.Request("https://aw.trusted.example/api/0/buckets/")
    for bad_target in (
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:8765/api/v2/health",
        "https://127.0.0.1:8765/api/v2/health",
        "http://aw.trusted.example/api/0/buckets/",
        "https://evil.example.org/steal",
        "file:///etc/passwd",
        "https://aw.trusted.example:99999/badport",
    ):
        with pytest.raises(urllib.error.HTTPError):
            aw_redir.redirect_request(remote_req, None, 302, "Found", {}, bad_target)
    ok_redir = aw_redir.redirect_request(
        remote_req, None, 302, "Found", {}, "https://aw.trusted.example/api/0/buckets/?v=2"
    )
    assert ok_redir is not None and ok_redir.full_url.startswith("https://aw.trusted.example/")

    # 2. Real loopback server verifies bucket ID percent-encoding, dot-segment rejection, AND bounded HTTP reads!
    seen_paths: list[str] = []
    mode = {"oversized_events": False, "oversized_buckets": False}
    tricky_bid = "aw-watcher-window_../../admin?evil=1#frag"
    encoded_bid = "aw-watcher-window_..%2F..%2Fadmin%3Fevil%3D1%23frag"

    class _AWHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            seen_paths.append(self.path)
            if self.path == "/api/0/buckets/":
                if mode["oversized_buckets"]:
                    body = b'{"pad":"' + (b"B" * 200_000) + b'"}'
                else:
                    body = json.dumps(
                        {
                            tricky_bid: {"type": "currentwindow"},
                            "..": {"type": "currentwindow"},
                            ".": {"type": "currentwindow"},
                        }
                    ).encode("utf-8")
            elif self.path.startswith(f"/api/0/buckets/{encoded_bid}/events"):
                if mode["oversized_events"]:
                    body = b'[{"data":{"app":"X","title":"' + (b"E" * 200_000) + b'"}}]'
                else:
                    body = json.dumps(
                        [
                            {
                                "timestamp": "2026-12-26T10:00:00Z",
                                "duration": 20.0,
                                "data": {"app": "Code", "title": "window.py"},
                            }
                        ]
                    ).encode("utf-8")
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            with suppress(BrokenPipeError):
                self.wfile.write(body)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _AWHandler)
    port = int(srv.server_address[1])
    base = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        # Normal fetch percent-encodes tricky bucket ID safely (no path traversal / query injection)
        samples = fetch_activitywatch_window_samples(base_url=base, timeout=3.0)
        assert len(samples) == 1
        assert samples[0].app_name == "Code"
        assert any(p.startswith(f"/api/0/buckets/{encoded_bid}/events?limit=500") for p in seen_paths)
        assert not any("evil=1" in p for p in seen_paths)
        assert not any("/buckets/../" in p or "/buckets/./" in p for p in seen_paths)

        # Oversized /events response aborts cleanly under max_response_bytes
        mode["oversized_events"] = True
        with pytest.raises(ValueError, match="exceeds maximum size"):
            fetch_activitywatch_window_samples(base_url=base, timeout=3.0, max_response_bytes=32 * 1024)

        # Oversized /buckets/ response aborts cleanly under max_response_bytes
        mode["oversized_buckets"] = True
        with pytest.raises(ValueError, match="exceeds maximum size"):
            fetch_activitywatch_window_samples(base_url=base, timeout=3.0, max_response_bytes=32 * 1024)
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2.0)
