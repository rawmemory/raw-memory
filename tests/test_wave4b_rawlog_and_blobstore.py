"""Wave 4B-2 regression & adversarial suite: RawLog hardening (P1-H3) and BlobStore hardening + GC (P1-H4).

Covers:
1. P1-H3 (`raw_log.py`):
   - Strict `safe_source` filename component sanitization against `/`, `\\`, NUL, `..`,
     leading `.`, and leading `_` (cannot escape date bucket or collide with internal ledgers).
   - `0o700` permissions on `raw/` and date subdirectories, `0o600` on `.jsonl` logs, and
     automatic tightening of pre-existing world-readable `0o644` logs on append.
   - Symlink refusal across parent dir, `raw/` root, intermediate date dirs, and leaf files,
     plus `O_NONBLOCK` + `S_ISREG` fast-fail refusal of FIFOs and directories on both writes and reads.
   - Cross-process + multi-thread `fcntl.flock(LOCK_EX)` serialization for concurrent appends
     larger than `PIPE_BUF` (> 16 KiB JSONL lines) with zero torn or interleaved lines.
2. P1-H4 (`blob_store.py` + `evidence_withdrawal.py`):
   - Symlink refusal across parent dir, `blobs/` root, 2-hex buckets, and leaf blobs across
     `put_text()`, `verify_blob_text()`, `get_text()`, `has_blob()`, `delete_blob()`, `stats()`,
     and `gc_orphan_blobs()`.
   - `O_NONBLOCK` + `S_ISREG` fast-fail refusal of FIFOs and directories, plus strict `MAX_BLOB_BYTES`
     cap preventing unbounded RAM reads (verified via zero-block sparse file and small cap).
   - `0o700` dirs, `0o600` files via `O_CREAT | O_EXCL | O_NOFOLLOW` temp + atomic `os.replace`,
     legacy `0o644` tightening, and `mtime` refresh on dedup hit to eliminate GC-vs-ingest races.
   - Bounded `gc_orphan_blobs()` respecting `referenced_shas`, `min_age_seconds`, `max_delete`,
     `dry_run`, symlinks, FIFOs, and in-flight temp files.
   - Transactional post-commit single-SHA blob cleanup in `evidence_withdrawal.py`: shared
     content-addressed blob refcount protection, `local_only` preservation, rollback safety,
     crash-recovery replay via `withdrawal_jobs`, and `gc_unreferenced_blobs()` read-only guard.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

import context_hub.blob_store as blob_store_mod
from context_hub.blob_store import INLINE_BODY_LIMIT, MAX_BLOB_BYTES, BlobStore
from context_hub.evidence_withdrawal import (
    _SYNC_BLOB_GC_MAX_UNINDEXED_ROWID,
    _has_body_blob_index,
    cleanup_unreferenced_blobs_for_shas,
    gc_unreferenced_blobs,
)
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.raw_log import RawLog, _safe_source_component
from context_hub.store import HubStore

_REPO_ROOT = Path(__file__).resolve().parent.parent
_FIXED_TS_MS = 1_780_000_000_000  # 2026-05-28 UTC


def _sample_event(ev_id: str, *, source: str = "ai_chat", text: str = "sample body") -> dict[str, Any]:
    return {
        "id": ev_id,
        "source": source,
        "kind": "note",
        "t_start": _FIXED_TS_MS,
        "t_end": _FIXED_TS_MS,
        "t_observed": _FIXED_TS_MS,
        "actor": "self",
        "content": {"title": f"Title {ev_id}", "text": text},
        "privacy": {"tier": "shareable"},
        "provenance": {"connector": "fixture", "source_id": f"src-{ev_id}"},
    }


def _long_raw_event(
    ev_id: str,
    text: str,
    *,
    source_id: str | None = None,
    tier: str = "shareable",
) -> RawEventIn:
    assert len(text) > INLINE_BODY_LIMIT
    ts = now_ms()
    return RawEventIn(
        id=ev_id,
        source="notes.manual",
        kind="note",
        t_start=ts,
        t_end=ts,
        t_observed=ts,
        actor="self",
        project="wave4b-proj",
        content={"title": f"Doc {ev_id}", "text": text},
        privacy=Privacy(tier=tier),
        provenance=Provenance(connector="fixture", source_id=source_id or f"src-{ev_id}"),
    )


# ===========================================================================
# 1. P1-H3: RawLog Hardening (`raw_log.py`)
# ===========================================================================


def test_p1_h3_safe_source_hardening_against_traversal_backslash_nul_dot_and_underscore(
    tmp_path: Path,
) -> None:
    # Normal sources remain unchanged.
    assert _safe_source_component("ai_chat") == "ai_chat"
    assert _safe_source_component("notes.obsidian") == "notes.obsidian"
    assert _safe_source_component("im.alpha-1") == "im.alpha-1"

    with pytest.raises(ValueError, match="string"):
        _safe_source_component(None)  # type: ignore[arg-type]

    adversarial_sources = [
        "../etc/passwd",
        "..\\..\\windows\\system32",
        "dir/sub/source",
        "dir\\sub\\source",
        "nul\x00byte",
        "a..b...c",
        "..",
        ".",
        "...",
        ".hidden",
        "..double_dot",
        "_tombstones",
        "_privacy_overrides",
        "",
        "   ",
        "source.",
        "x" * 240,
    ]
    raw_log = RawLog(tmp_path / "hub" / "raw")
    expected_bucket_dir = (raw_log.root / "2026" / "05" / "28").resolve()

    written_ids: set[str] = set()
    for idx, bad_source in enumerate(adversarial_sources):
        safe = _safe_source_component(bad_source)
        assert safe and safe not in {".", ".."}
        assert not safe.startswith(".")
        assert not safe.startswith("_")
        assert ".." not in safe
        assert "/" not in safe and "\\" not in safe and "\x00" not in safe
        assert len(safe) <= 128

        ev_id = f"ev_safe_{idx}"
        written_ids.add(ev_id)
        out_path = raw_log.append(_sample_event(ev_id, source=bad_source))
        assert out_path.parent.resolve() == expected_bucket_dir
        assert out_path.resolve().is_relative_to(raw_log.root.resolve())
        assert not out_path.name.startswith(".")
        assert not out_path.name.startswith("_")

    # Every sanitized record replays cleanly through both iter_events() and ordered_replay().
    iter_ids = {ev["id"] for ev in raw_log.iter_events()}
    assert iter_ids == written_ids

    conn = sqlite3.connect(":memory:")
    try:
        replay_ids = {ev["id"] for ev in raw_log.ordered_replay(conn)}
        assert replay_ids == written_ids
    finally:
        conn.close()


def test_p1_h3_raw_log_permissions_0700_dirs_and_0600_files_and_tightens_legacy_0644(
    tmp_path: Path,
) -> None:
    if os.name != "posix":
        pytest.skip("POSIX file mode test")

    raw_dir = tmp_path / "hub_perms" / "raw"
    raw_log = RawLog(raw_dir)
    assert stat.S_IMODE(raw_dir.lstat().st_mode) == 0o700

    p = raw_log.append(_sample_event("ev_perm_1", source="ai_chat"))
    assert stat.S_IMODE(p.lstat().st_mode) == 0o600
    for d in (raw_dir, raw_dir / "2026", raw_dir / "2026" / "05", raw_dir / "2026" / "05" / "28"):
        assert stat.S_IMODE(d.lstat().st_mode) == 0o700

    # Simulate pre-Wave-4B world-readable 0o644 file & 0o755 dirs -> tightened automatically on append!
    os.chmod(p, 0o644)
    os.chmod(p.parent, 0o755)
    os.chmod(raw_dir, 0o755)
    assert stat.S_IMODE(p.lstat().st_mode) == 0o644

    raw_log.append(_sample_event("ev_perm_2", source="ai_chat"))
    assert stat.S_IMODE(p.lstat().st_mode) == 0o600
    assert stat.S_IMODE(p.parent.lstat().st_mode) == 0o700
    assert stat.S_IMODE(raw_dir.lstat().st_mode) == 0o700

    # Tombstone file also created/tightened to 0o600.
    raw_log.record_tombstone("ev_perm_1", _FIXED_TS_MS + 10)
    assert stat.S_IMODE(raw_log.tombstones_path.lstat().st_mode) == 0o600
    os.chmod(raw_log.tombstones_path, 0o644)
    raw_log.record_tombstone("ev_perm_2", _FIXED_TS_MS + 20)
    assert stat.S_IMODE(raw_log.tombstones_path.lstat().st_mode) == 0o600


def test_p1_h3_raw_log_refuses_symlinks_fifos_and_dirs_on_write_and_read(tmp_path: Path) -> None:
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    outside_file = outside_dir / "target.jsonl"
    outside_seed = '{"id":"outside_marker","deleted_at":1}\n'
    outside_file.write_text(outside_seed, encoding="utf-8")

    # 1. Symlinked parent directory (e.g. symlinked hub data_dir) refused immediately.
    sym_parent = tmp_path / "sym_hub"
    sym_parent.symlink_to(outside_dir)
    with pytest.raises(ValueError, match="Symlinked"):
        RawLog(sym_parent / "raw", create=True)
    ro_parent = RawLog(sym_parent / "raw", create=False)
    with pytest.raises(ValueError, match="Symlinked"):
        ro_parent.append(_sample_event("ev_sym_parent"))
    with pytest.raises(ValueError, match="Symlinked"):
        list(ro_parent.iter_events())

    # 2. Symlinked `raw/` root refused on create, append, iter_events, and ordered_replay.
    sym_root = tmp_path / "hub_sym_root" / "raw"
    sym_root.parent.mkdir()
    sym_root.symlink_to(outside_dir)
    with pytest.raises(ValueError, match="Symlinked"):
        RawLog(sym_root, create=True)
    ro_sym = RawLog(sym_root, create=False)
    with pytest.raises(ValueError, match="Symlinked"):
        ro_sym.append(_sample_event("ev_sym_root"))
    with pytest.raises(ValueError, match="Symlinked"):
        list(ro_sym.iter_events())

    # 3. Symlinked intermediate date directory (`raw/2026`) refused on write & read.
    hub_mid = tmp_path / "hub_mid"
    rl_mid = RawLog(hub_mid / "raw")
    (rl_mid.root / "2026").symlink_to(outside_dir)
    with pytest.raises(ValueError, match="Symlinked"):
        rl_mid.append(_sample_event("ev_mid"))
    with pytest.raises(ValueError, match="Symlinked"):
        list(rl_mid.iter_events())
    assert outside_file.read_text(encoding="utf-8") == outside_seed

    # 4. Symlinked leaf `.jsonl` bucket file refused on write & read; outside target untouched.
    hub_leaf = tmp_path / "hub_leaf"
    rl_leaf = RawLog(hub_leaf / "raw")
    bucket_dir = rl_leaf.root / "2026" / "05" / "28"
    bucket_dir.mkdir(parents=True, mode=0o700)
    bucket_leaf = bucket_dir / "ai_chat.jsonl"
    bucket_leaf.symlink_to(outside_file)
    with pytest.raises(ValueError, match="Symlinked"):
        rl_leaf.append(_sample_event("ev_leaf", source="ai_chat"))
    with pytest.raises(ValueError, match="Symlinked"):
        list(rl_leaf.iter_events())
    conn = sqlite3.connect(":memory:")
    try:
        with pytest.raises(ValueError, match="Symlinked"):
            list(rl_leaf.ordered_replay(conn))
    finally:
        conn.close()
    assert outside_file.read_text(encoding="utf-8") == outside_seed

    # 5. Dangling symlink at `_tombstones.jsonl` fails closed (never treated as missing!).
    rl_leaf.tombstones_path.symlink_to(tmp_path / "nonexistent_tombstone.jsonl")
    with pytest.raises(ValueError, match="Symlinked"):
        rl_leaf.deleted_ids()
    with pytest.raises(ValueError, match="Symlinked"):
        rl_leaf.record_tombstone("ev_x", _FIXED_TS_MS)
    rl_leaf.tombstones_path.unlink()

    # 6. Directory masquerading as `.jsonl` fails closed cleanly.
    bucket_leaf.unlink()
    bucket_leaf.mkdir()
    with pytest.raises(ValueError, match="Non-regular"):
        rl_leaf.append(_sample_event("ev_dir", source="ai_chat"))
    bucket_leaf.rmdir()

    # 7. FIFO (named pipe) fails fast (< 2s) on write AND read across bucket, tombstones, overrides, and lock!
    if hasattr(os, "mkfifo"):
        os.mkfifo(str(bucket_leaf))
        t0 = time.monotonic()
        with pytest.raises(ValueError, match="Non-regular"):
            rl_leaf.append(_sample_event("ev_fifo", source="ai_chat"))
        with pytest.raises(ValueError, match="Non-regular"):
            list(rl_leaf.iter_events())
        conn = sqlite3.connect(":memory:")
        try:
            with pytest.raises(ValueError, match="Non-regular"):
                list(rl_leaf.ordered_replay(conn))
        finally:
            conn.close()
        assert time.monotonic() - t0 < 2.0
        bucket_leaf.unlink()

        os.mkfifo(str(rl_leaf.tombstones_path))
        t1 = time.monotonic()
        with pytest.raises(ValueError, match="Non-regular"):
            rl_leaf.record_tombstone("ev_fifo_t", _FIXED_TS_MS)
        with pytest.raises(ValueError, match="Non-regular"):
            rl_leaf.deleted_ids()
        assert time.monotonic() - t1 < 2.0
        rl_leaf.tombstones_path.unlink()

        os.mkfifo(str(rl_leaf.privacy_overrides_lock_path))
        t2 = time.monotonic()
        with pytest.raises(ValueError, match="Non-regular"):
            rl_leaf.record_privacy_override("ev_fifo_p", "local_only", _FIXED_TS_MS)
        assert time.monotonic() - t2 < 2.0
        rl_leaf.privacy_overrides_lock_path.unlink()


def test_p1_h3_raw_log_concurrent_multiprocess_large_appends_zero_interleaving(
    tmp_path: Path,
) -> None:
    """Concurrent multi-process + multi-thread appends > PIPE_BUF (20 KiB/line) must NEVER interleave."""
    raw_dir = tmp_path / "hub_conc_append" / "raw"
    raw_log = RawLog(raw_dir)

    n_procs = 3
    n_threads = 2
    lines_per_worker = 25
    payload_pad = "Z" * 20_480  # > 20 KiB (5x POSIX PIPE_BUF = 4096)

    subproc_script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from context_hub.raw_log import RawLog\n"
        "rl = RawLog(Path(sys.argv[1]))\n"
        "wid = sys.argv[2]\n"
        "count = int(sys.argv[3])\n"
        "ts = int(sys.argv[4])\n"
        "pad = 'P' * 20480\n"
        "for i in range(count):\n"
        "    rl.append({\n"
        "        'id': f'proc_{wid}_{i}',\n"
        "        'source': 'ai_chat',\n"
        "        'kind': 'turn',\n"
        "        't_start': ts,\n"
        "        't_end': ts,\n"
        "        't_observed': ts + i,\n"
        "        'content': {'text': f'{wid}:{i}:' + pad + f':END_{wid}_{i}'},\n"
        "        'privacy': {'tier': 'shareable'},\n"
        "        'provenance': {'connector': 'stress', 'source_id': f'p-{wid}-{i}'},\n"
        "    })\n"
    )

    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(_REPO_ROOT / "packages/hub/src"), env.get("PYTHONPATH", "")]
    ).strip(os.pathsep)

    thread_errors: list[BaseException] = []

    def _thread_writer(tid: int) -> None:
        try:
            local_rl = RawLog(raw_dir)
            for i in range(lines_per_worker):
                ev = _sample_event(
                    f"thr_{tid}_{i}",
                    source="ai_chat",
                    text=f"t{tid}:{i}:{payload_pad}:END_t{tid}_{i}",
                )
                local_rl.append(ev)
        except BaseException as exc:  # pragma: no cover - asserted empty below
            thread_errors.append(exc)

    procs = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                subproc_script,
                str(raw_dir),
                str(pid),
                str(lines_per_worker),
                str(_FIXED_TS_MS),
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for pid in range(n_procs)
    ]
    threads = [threading.Thread(target=_thread_writer, args=(tid,)) for tid in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30.0)
        assert not t.is_alive()
    for proc in procs:
        out, err = proc.communicate(timeout=30.0)
        assert proc.returncode == 0, f"Child writer failed: {out}\n{err}"
    assert not thread_errors, f"Thread errors: {thread_errors!r}"

    bucket = raw_dir / "2026" / "05" / "28" / "ai_chat.jsonl"
    assert bucket.is_file()
    if os.name == "posix":
        assert stat.S_IMODE(bucket.lstat().st_mode) == 0o600

    # Every line MUST be valid, non-interleaved JSON with exact expected payload markers.
    seen_ids: set[str] = set()
    for lineno, raw_line in enumerate(bucket.read_text(encoding="utf-8").splitlines(), 1):
        rec = json.loads(raw_line)
        rid = rec["id"]
        assert rid not in seen_ids, f"Duplicate ID {rid} at line {lineno}"
        seen_ids.add(rid)
        body = rec["content"]["text"]
        assert len(body) > 20_480
        if rid.startswith("proc_"):
            _, wid, idx = rid.split("_")
            assert body.startswith(f"{wid}:{idx}:") and body.endswith(f":END_{wid}_{idx}")
        else:
            _, tid, idx = rid.split("_")
            assert body.startswith(f"t{tid}:{idx}:") and body.endswith(f":END_t{tid}_{idx}")

    expected_total = (n_procs + n_threads) * lines_per_worker
    assert len(seen_ids) == expected_total
    assert len(list(raw_log.iter_events())) == expected_total


# ===========================================================================
# 2. P1-H4: BlobStore Hardening & Safe Orphan GC (`blob_store.py`)
# ===========================================================================


def test_p1_h4_blob_store_permissions_atomic_create_crlf_and_dedup_mtime_refresh(
    tmp_path: Path,
) -> None:
    blobs_dir = tmp_path / "hub_blobs" / "blobs"
    store = BlobStore(blobs_dir)

    text = "Line1\r\nLine2\rLine3\nUnicode-你好世界-" + ("A" * 5000)
    sha, char_len = store.put_text(text)
    assert char_len == len(text)
    assert sha == hashlib.sha256(text.encode("utf-8")).hexdigest()

    dest = store._path_for(sha)
    assert dest.is_file()
    assert not list(dest.parent.glob(".blob-*.tmp"))

    if os.name == "posix":
        assert stat.S_IMODE(blobs_dir.lstat().st_mode) == 0o700
        assert stat.S_IMODE(dest.parent.lstat().st_mode) == 0o700
        assert stat.S_IMODE(dest.lstat().st_mode) == 0o600

    # CRLF and lone CR preserved verbatim.
    assert store.verify_blob_text(sha) == text
    got = store.get_text(sha, offset=0, limit=20)
    assert got["text"] == text[:20]
    assert got["total_chars"] == len(text)
    assert got["has_more"] is True
    assert got["next_offset"] == 20
    assert store.get_text(sha)["text"] == text

    # Pre-existing legacy 0o644 blob & stale mtime -> dedup put_text tightens mode to 0o600
    # AND refreshes mtime so concurrent GC(min_age_seconds=3600) cannot reap it!
    old_mtime = time.time() - 7200.0
    os.utime(dest, (old_mtime, old_mtime))
    if os.name == "posix":
        os.chmod(dest, 0o644)
        os.chmod(dest.parent, 0o755)
    sha2, _ = store.put_text(text)
    assert sha2 == sha
    st_after = dest.lstat()
    if os.name == "posix":
        assert stat.S_IMODE(st_after.st_mode) == 0o600
        assert stat.S_IMODE(dest.parent.lstat().st_mode) == 0o700
    assert time.time() - st_after.st_mtime < 10.0

    # Immediate GC with empty referenced_shas MUST skip this freshly dedup-touched blob!
    gc_res = store.gc_orphan_blobs(set(), min_age_seconds=3600.0, dry_run=False)
    assert gc_res["orphan_files"] == 1
    assert gc_res["skipped_too_new"] == 1
    assert gc_res["deleted_files"] == 0
    assert dest.is_file()


def test_p1_h4_blob_store_refuses_symlinks_fifos_dirs_and_oversized_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outside_dir = tmp_path / "outside_blobs"
    outside_dir.mkdir()
    outside_text = "SENSITIVE_OUTSIDE_BLOB_DATA"
    outside_sha = hashlib.sha256(outside_text.encode("utf-8")).hexdigest()
    outside_file = outside_dir / f"{outside_sha}.txt"
    outside_file.write_text(outside_text, encoding="utf-8")

    # 1. Symlinked parent dir refused across operations.
    sym_parent = tmp_path / "sym_hub_b"
    sym_parent.symlink_to(outside_dir)
    with pytest.raises(ValueError, match="Symlinked"):
        BlobStore(sym_parent / "blobs", create=True)
    ro_parent = BlobStore(sym_parent / "blobs", create=False)
    with pytest.raises(ValueError, match="Symlinked"):
        ro_parent.put_text(outside_text)
    with pytest.raises(ValueError, match="Symlinked"):
        ro_parent.get_text(outside_sha)
    with pytest.raises(ValueError, match="Symlinked"):
        ro_parent.stats()
    with pytest.raises(ValueError, match="Symlinked"):
        ro_parent.gc_orphan_blobs(set(), dry_run=True)
    assert ro_parent.has_blob(outside_sha) is False
    assert ro_parent.verify_blob_text(outside_sha) is None

    # 2. Symlinked `blobs/` root dir refused.
    sym_root = tmp_path / "hub_sym_b" / "blobs"
    sym_root.parent.mkdir()
    sym_root.symlink_to(outside_dir)
    with pytest.raises(ValueError, match="Symlinked"):
        BlobStore(sym_root, create=True)
    ro_sym = BlobStore(sym_root, create=False)
    with pytest.raises(ValueError, match="Symlinked"):
        ro_sym.stats()
    with pytest.raises(ValueError, match="Symlinked"):
        ro_sym.gc_orphan_blobs(set(), dry_run=True)

    # 3. Symlinked 2-hex bucket dir refused on put/get/verify/delete and skipped in stats/GC.
    store = BlobStore(tmp_path / "hub_real_b" / "blobs")
    bucket_sym = store.root / outside_sha[:2]
    bucket_sym.symlink_to(outside_dir)
    assert store.has_blob(outside_sha) is False
    assert store.verify_blob_text(outside_sha) is None
    with pytest.raises(ValueError, match="Symlinked"):
        store.get_text(outside_sha)
    with pytest.raises(ValueError, match="Symlinked"):
        store.put_text(outside_text)
    with pytest.raises(ValueError, match="Symlinked"):
        store.delete_blob(outside_sha)
    assert store.stats() == {"blob_count": 0, "blob_bytes": 0}
    gc_sym_b = store.gc_orphan_blobs(set(), min_age_seconds=0.0, dry_run=False)
    assert gc_sym_b["skipped_symlinks"] == 1
    assert gc_sym_b["deleted_files"] == 0
    assert outside_file.is_file() and outside_file.read_text(encoding="utf-8") == outside_text
    bucket_sym.unlink()

    # 4. Symlinked leaf blob file refused everywhere; outside target untouched!
    bucket_real = store.root / outside_sha[:2]
    bucket_real.mkdir(mode=0o700)
    leaf_sym = bucket_real / f"{outside_sha}.txt"
    leaf_sym.symlink_to(outside_file)
    assert store.has_blob(outside_sha) is False
    assert store.verify_blob_text(outside_sha) is None
    with pytest.raises(ValueError, match="Symlinked"):
        store.get_text(outside_sha)
    with pytest.raises(ValueError, match="Symlinked"):
        store.put_text(outside_text)
    with pytest.raises(ValueError, match="Symlinked"):
        store.delete_blob(outside_sha)
    assert store.stats() == {"blob_count": 0, "blob_bytes": 0}
    gc_sym_l = store.gc_orphan_blobs(set(), min_age_seconds=0.0, dry_run=False)
    assert gc_sym_l["skipped_symlinks"] == 1
    assert gc_sym_l["deleted_files"] == 0
    assert outside_file.is_file() and outside_file.read_text(encoding="utf-8") == outside_text
    leaf_sym.unlink()

    # 5. Directory masquerading as blob file fails closed.
    leaf_sym.mkdir()
    assert store.has_blob(outside_sha) is False
    assert store.verify_blob_text(outside_sha) is None
    with pytest.raises(ValueError, match="Non-regular"):
        store.get_text(outside_sha)
    with pytest.raises(ValueError, match="Non-regular"):
        store.put_text(outside_text)
    with pytest.raises(ValueError, match="Non-regular"):
        store.delete_blob(outside_sha)
    assert store.stats() == {"blob_count": 0, "blob_bytes": 0}
    leaf_sym.rmdir()

    # 6. FIFO (named pipe) at leaf blob fails fast (< 2s) everywhere.
    if hasattr(os, "mkfifo"):
        os.mkfifo(str(leaf_sym))
        t0 = time.monotonic()
        assert store.has_blob(outside_sha) is False
        assert store.verify_blob_text(outside_sha) is None
        with pytest.raises(ValueError, match="Non-regular"):
            store.get_text(outside_sha)
        with pytest.raises(ValueError, match="Non-regular"):
            store.put_text(outside_text)
        with pytest.raises(ValueError, match="Non-regular"):
            store.delete_blob(outside_sha)
        assert store.stats() == {"blob_count": 0, "blob_bytes": 0}
        gc_fifo = store.gc_orphan_blobs(set(), min_age_seconds=0.0, dry_run=False)
        assert gc_fifo["skipped_non_regular"] == 1
        assert gc_fifo["deleted_files"] == 0
        assert time.monotonic() - t0 < 2.0
        leaf_sym.unlink()

    # 7. Oversized blob rejected BEFORE unbounded RAM read (sparse file uses 0 real disk blocks!).
    with open(leaf_sym, "wb") as fh:
        fh.truncate(MAX_BLOB_BYTES + 4096)
    assert store.verify_blob_text(outside_sha) is None
    with pytest.raises(ValueError, match="maximum allowed size"):
        store.get_text(outside_sha)
    leaf_sym.unlink()

    # Also test small cap on both read and put_text.
    sha_ok, _ = store.put_text("0123456789" * 10)
    monkeypatch.setattr(blob_store_mod, "MAX_BLOB_BYTES", 32)
    assert store.verify_blob_text(sha_ok) is None
    with pytest.raises(ValueError, match="maximum allowed size"):
        store.get_text(sha_ok)
    with pytest.raises(ValueError, match="maximum allowed size"):
        store.put_text("A" * 64)


def test_p1_h4_gc_orphan_blobs_age_guard_ref_safety_max_delete_dry_run_and_temp_skip(
    tmp_path: Path,
) -> None:
    store = BlobStore(tmp_path / "hub_gc" / "blobs")
    now = time.time()
    stale_ts = now - 7200.0  # 2h old (> default 3600s)
    future_ts = now + 600.0  # clock skew in future -> treated as too new!

    def _seed(label: str, *, mtime: float | None = None) -> tuple[str, Path]:
        sha, _ = store.put_text(f"payload-{label}-" + ("X" * 200))
        p = store._path_for(sha)
        if mtime is not None:
            os.utime(p, (mtime, mtime))
        return sha, p

    ref_a, ref_a_p = _seed("ref_a", mtime=stale_ts)
    ref_b, ref_b_p = _seed("ref_b", mtime=stale_ts)
    stale_orphans = [_seed(f"stale_{i}", mtime=stale_ts) for i in range(4)]
    fresh_orphans = [_seed(f"fresh_{i}") for i in range(2)]
    future_sha, future_p = _seed("future", mtime=future_ts)

    # Plant an in-flight temp file (must NEVER be touched by GC).
    inflight_tmp = ref_a_p.parent / ".blob-99999-deadbeef.tmp"
    inflight_tmp.write_text("partial", encoding="utf-8")
    os.utime(inflight_tmp, (stale_ts, stale_ts))

    # Plant an external symlink target + symlinked leaf inside blobs/.
    outside_secret = tmp_path / "outside_keep.txt"
    outside_secret.write_text("KEEP_OUTSIDE", encoding="utf-8")
    fake_sha = "ff" + ("0" * 62)
    (store.root / "ff").mkdir(exist_ok=True, mode=0o700)
    sym_leaf = store.root / "ff" / f"{fake_sha}.txt"
    sym_leaf.symlink_to(outside_secret)

    referenced = {ref_a, ref_b.upper()}  # uppercase also normalized safely!

    # 1. Dry-run reports exact orphan counts and deletes ZERO files.
    dry = store.gc_orphan_blobs(referenced, min_age_seconds=3600.0, max_delete=2000, dry_run=True)
    assert dry["dry_run"] is True
    assert dry["scanned_files"] == 9
    assert dry["referenced_kept"] == 2
    assert dry["orphan_files"] == 7
    assert dry["skipped_too_new"] == 3  # 2 fresh + 1 future
    assert dry["skipped_symlinks"] == 1
    assert dry["would_delete_files"] == 4
    assert dry["deleted_files"] == 0
    assert dry["deleted_bytes"] == 0
    for _, p in stale_orphans:
        assert p.is_file()

    # 2. Bounded deletion (`max_delete=2`) removes exactly 2 stale orphans.
    run1 = store.gc_orphan_blobs(referenced, min_age_seconds=3600.0, max_delete=2, dry_run=False)
    assert run1["dry_run"] is False
    assert run1["deleted_files"] == 2
    assert run1["would_delete_files"] == 2
    assert run1["skipped_max_delete"] == 2
    assert run1["deleted_bytes"] > 0
    remaining_stale = [p for _, p in stale_orphans if p.is_file()]
    assert len(remaining_stale) == 2

    # 3. Second bounded run cleans up the remaining 2 stale orphans cleanly.
    run2 = store.gc_orphan_blobs(referenced, min_age_seconds=3600.0, max_delete=10, dry_run=False)
    assert run2["deleted_files"] == 2
    assert run2["skipped_max_delete"] == 0
    assert all(not p.exists() for _, p in stale_orphans)

    # 4. Referenced, fresh, future-mtime, temp file, and symlink outside target ALL survive!
    assert ref_a_p.is_file() and ref_b_p.is_file()
    assert all(p.is_file() for _, p in fresh_orphans)
    assert future_p.is_file()
    assert inflight_tmp.is_file()
    assert outside_secret.is_file() and outside_secret.read_text(encoding="utf-8") == "KEEP_OUTSIDE"
    assert store.verify_blob_text(ref_a) is not None
    assert store.verify_blob_text(ref_b) is not None
    assert store.verify_blob_text(future_sha) is not None


# ===========================================================================
# 3. P1-H4: Post-Withdrawal Blob Cleanup & Refcount Safety (`evidence_withdrawal.py`)
# ===========================================================================


def test_p1_h4_withdrawal_post_commit_blob_cleanup_shared_refcount_rollback_and_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub_dir = tmp_path / "hub_wd_blobs"
    unique_body = "UNIQUE_WITHDRAWAL_BODY_" + ("U" * 5000)
    shared_body = "SHARED_CONTENT_ADDRESSED_BODY_" + ("S" * 5000)
    priv_body = "PRIVATE_OWNER_KEEP_BODY_" + ("P" * 5000)
    rb_body = "ROLLBACK_KEEP_BODY_" + ("R" * 5000)
    crash_body = "CRASH_REPLAY_BODY_" + ("C" * 5000)
    edit_v1 = "EDITED_EVENT_VERSION_ONE_" + ("1" * 5000)
    edit_v2 = "EDITED_EVENT_VERSION_TWO_" + ("2" * 5000)

    with closing(HubStore(hub_dir)) as hub:
        # 1. Single-owner withdrawal immediately deletes unreferenced blob post-commit!
        hub.ingest_event(_long_raw_event("ev_u1", unique_body))
        u1_sha = hub.get_raw("ev_u1", agent=False)["body_blob_sha256"]
        assert u1_sha and hub.blobs.has_blob(u1_sha)
        hub.delete_raw("ev_u1")
        assert not hub.blobs.has_blob(u1_sha)
        with hub._tx(False) as conn:
            row = conn.execute(
                "SELECT deleted, body_blob_sha256 FROM raw_events WHERE id='ev_u1'"
            ).fetchone()
            assert row["deleted"] == 1
            assert row["body_blob_sha256"] is None

        # 2. Shared content-addressed blob used by TWO active rows MUST NOT be deleted
        # until the LAST active referencing row is withdrawn!
        hub.ingest_event(_long_raw_event("ev_s1", shared_body, source_id="shared-1"))
        hub.ingest_event(_long_raw_event("ev_s2", shared_body, source_id="shared-2"))
        s_sha = hub.get_raw("ev_s1", agent=False)["body_blob_sha256"]
        assert s_sha == hub.get_raw("ev_s2", agent=False)["body_blob_sha256"]
        assert hub.blobs.has_blob(s_sha)

        hub.delete_raw("ev_s1")
        assert hub.blobs.has_blob(s_sha), "Shared blob must survive while ev_s2 is still active!"
        exp_s2 = hub.expand("ev_s2", level="raw", limit=20000, agent=True)
        assert exp_s2["record"]["full_content"]["text"] == shared_body

        hub.delete_raw("ev_s2")
        assert not hub.blobs.has_blob(s_sha), "Shared blob should be removed once last ref is deleted!"

        # 3. Privacy downgrade (`local_only`) MUST preserve blob for owner!
        hub.ingest_event(_long_raw_event("ev_priv", priv_body))
        priv_sha = hub.get_raw("ev_priv", agent=False)["body_blob_sha256"]
        hub.update_raw_privacy("ev_priv", "local_only")
        assert hub.blobs.has_blob(priv_sha)
        assert (
            hub.expand("ev_priv", level="raw", limit=20000, agent=False)["record"]["full_content"][
                "text"
            ]
            == priv_body
        )

        # 4. Rolled-back batch_write MUST NOT delete the blob!
        hub.ingest_event(_long_raw_event("ev_rb", rb_body))
        rb_sha = hub.get_raw("ev_rb", agent=False)["body_blob_sha256"]
        with pytest.raises(RuntimeError, match="rollback"), hub.batch_write():
            hub.delete_raw("ev_rb")
            assert hub.blobs.has_blob(rb_sha)
            raise RuntimeError("rollback")
        assert hub.blobs.has_blob(rb_sha)
        assert (
            hub.expand("ev_rb", level="raw", limit=20000, agent=True)["record"]["full_content"][
                "text"
            ]
            == rb_body
        )

        # 5. Edited event leaves old version's blob as orphan -> gc_unreferenced_blobs sweeps it cleanly
        # while keeping the active v2 blob intact!
        hub.ingest_event(_long_raw_event("ev_ed", edit_v1, source_id="ed-src"))
        ed_sha1 = hub.get_raw("ev_ed", agent=False)["body_blob_sha256"]
        hub.ingest_event(_long_raw_event("ev_ed", edit_v2, source_id="ed-src"))
        ed_sha2 = hub.get_raw("ev_ed", agent=False)["body_blob_sha256"]
        assert ed_sha1 != ed_sha2
        assert hub.blobs.has_blob(ed_sha1) and hub.blobs.has_blob(ed_sha2)
        old_ts = time.time() - 7200.0
        os.utime(hub.blobs._path_for(ed_sha1), (old_ts, old_ts))

        gc_dry = gc_unreferenced_blobs(hub, min_age_seconds=3600.0, dry_run=True)
        assert gc_dry["orphan_files"] == 1
        assert gc_dry["would_delete_files"] == 1
        assert gc_dry["deleted_files"] == 0
        assert hub.blobs.has_blob(ed_sha1)

        gc_real = gc_unreferenced_blobs(hub, min_age_seconds=3600.0, dry_run=False)
        assert gc_real["deleted_files"] == 1
        assert not hub.blobs.has_blob(ed_sha1)
        assert hub.blobs.has_blob(ed_sha2)
        assert hub.blobs.has_blob(priv_sha)
        assert hub.blobs.has_blob(rb_sha)

        # Direct helper handles invalid/absent SHAs safely.
        assert cleanup_unreferenced_blobs_for_shas(hub, ["not-a-sha", "0" * 64]) == {
            "checked": 1,
            "still_referenced": 0,
            "deleted": 0,
            "deferred_unindexed": 0,
        }

        # 6. Crash during flush_updates (tombstone I/O failure) preserves pending blob_gc job
        # until next writable HubStore open; read_only open NEVER deletes blobs!
        hub.ingest_event(_long_raw_event("ev_crash", crash_body))
        crash_sha = hub.get_raw("ev_crash", agent=False)["body_blob_sha256"]
        with monkeypatch.context() as scoped:
            def _boom(*_args: Any, **_kwargs: Any) -> None:
                raise OSError("simulated disk error")

            scoped.setattr(hub.raw_log, "record_tombstone", _boom)
            with pytest.raises(OSError, match="simulated disk error"):
                hub.delete_raw("ev_crash")
        assert hub.blobs.has_blob(crash_sha)

    # Read-only open refuses mutating GC and does NOT flush pending withdrawal_jobs.
    with closing(HubStore(hub_dir, read_only=True)) as ro:
        assert ro.blobs.has_blob(crash_sha)
        with pytest.raises(PermissionError, match="read-only"):
            gc_unreferenced_blobs(ro, dry_run=False)
        ro_dry = gc_unreferenced_blobs(ro, min_age_seconds=0.0, dry_run=True)
        assert ro_dry["orphan_files"] == 1
        assert ro_dry["deleted_files"] == 0
        assert ro.blobs.has_blob(crash_sha)

    # Next writable open replays withdrawal_jobs cleanly: tombstones + unlinks orphan blob!
    with closing(HubStore(hub_dir)) as recovered:
        assert "ev_crash" in recovered.raw_log.deleted_ids()
        assert not recovered.blobs.has_blob(crash_sha)
        assert recovered.blobs.has_blob(ed_sha2)
        assert recovered.blobs.has_blob(priv_sha)
        assert recovered.blobs.has_blob(rb_sha)
        with recovered._tx(False) as conn:
            assert conn.execute("SELECT COUNT(*) FROM withdrawal_jobs").fetchone()[0] == 0


def test_p1_h4_sync_blob_cleanup_defers_on_large_unindexed_db_and_runs_when_indexed(
    tmp_path: Path,
) -> None:
    """Prevent 27s synchronous full-table scans in flush_updates() on large unindexed DBs,
    while still performing instant O(log N) cleanup once an index covers `body_blob_sha256`.
    """
    hub_dir = tmp_path / "hub_large_unindexed"
    body_unidx = "LARGE_UNINDEXED_WITHDRAW_BODY_" + ("L" * 5000)
    body_idx = "LARGE_INDEXED_WITHDRAW_BODY_" + ("I" * 5000)
    body_shared = "LARGE_INDEXED_SHARED_BODY_" + ("H" * 5000)

    with closing(HubStore(hub_dir)) as hub:
        # Advance raw_events MAX(rowid) past _SYNC_BLOB_GC_MAX_UNINDEXED_ROWID using a single synthetic row.
        ts = now_ms()
        high_rowid = _SYNC_BLOB_GC_MAX_UNINDEXED_ROWID + 5000
        with hub._tx(True) as conn:
            assert _has_body_blob_index(conn) is False
            conn.execute(
                """INSERT INTO raw_events(
                       rowid, id, source, kind, connector, source_id, t_start, t_end, t_observed,
                       privacy_tier, title, body_text, body_char_len, deleted, revision, created_at, updated_at
                   ) VALUES (?, 'ev_high_wm', 'notes.manual', 'note', 'fixture', 'wm-high', ?, ?, ?,
                             'shareable', 'wm', 'wm', 2, 0, 1, ?, ?)""",
                (high_rowid, ts, ts, ts, ts, ts),
            )

        # 1. Without a body_blob_sha256 index on a large DB, delete_raw() MUST fail fast in flush_updates()
        # without scanning raw_events, while still recording the tombstone & clearing body_blob_sha256 = NULL!
        hub.ingest_event(_long_raw_event("ev_big_unidx", body_unidx))
        unidx_sha = hub.get_raw("ev_big_unidx", agent=False)["body_blob_sha256"]
        assert unidx_sha and hub.blobs.has_blob(unidx_sha)

        hub.delete_raw("ev_big_unidx")
        # Deferred (not synchronously deleted by full-table scan), yet tombstone & PK NULL clear succeeded!
        assert hub.blobs.has_blob(unidx_sha)
        assert "ev_big_unidx" in hub.raw_log.deleted_ids()
        with hub._tx(False) as conn:
            row = conn.execute(
                "SELECT deleted, body_blob_sha256 FROM raw_events WHERE id='ev_big_unidx'"
            ).fetchone()
            assert row["deleted"] == 1
            assert row["body_blob_sha256"] is None
            assert conn.execute("SELECT COUNT(*) FROM withdrawal_jobs").fetchone()[0] == 0

        # Direct helper reports deferred_unindexed == 1 without scanning.
        res_def = cleanup_unreferenced_blobs_for_shas(hub, [unidx_sha])
        assert res_def == {
            "checked": 1,
            "still_referenced": 0,
            "deleted": 0,
            "deferred_unindexed": 1,
        }

        # Periodic gc_unreferenced_blobs() reaps the deferred orphan cleanly.
        gc_res = gc_unreferenced_blobs(hub, min_age_seconds=0.0, dry_run=False)
        assert gc_res["deleted_files"] == 1
        assert not hub.blobs.has_blob(unidx_sha)

        # 2. Once a partial covering index on body_blob_sha256 exists, even on the large-rowid DB,
        # _has_body_blob_index() returns True and withdrawal cleans up unreferenced blobs immediately!
        with hub._tx(True) as conn:
            conn.execute(
                "CREATE INDEX idx_test_active_body_blob_sha "
                "ON raw_events(body_blob_sha256) "
                "WHERE deleted = 0 AND body_blob_sha256 IS NOT NULL AND body_blob_sha256 != ''"
            )
            assert _has_body_blob_index(conn) is True

        hub.ingest_event(_long_raw_event("ev_big_idx", body_idx))
        idx_sha = hub.get_raw("ev_big_idx", agent=False)["body_blob_sha256"]
        assert idx_sha and hub.blobs.has_blob(idx_sha)
        hub.delete_raw("ev_big_idx")
        assert not hub.blobs.has_blob(idx_sha)

        # Shared blob under indexed large DB is STILL protected until last active row is deleted!
        hub.ingest_event(_long_raw_event("ev_big_sh1", body_shared, source_id="big-sh-1"))
        hub.ingest_event(_long_raw_event("ev_big_sh2", body_shared, source_id="big-sh-2"))
        sh_sha = hub.get_raw("ev_big_sh1", agent=False)["body_blob_sha256"]
        assert sh_sha == hub.get_raw("ev_big_sh2", agent=False)["body_blob_sha256"]
        hub.delete_raw("ev_big_sh1")
        assert hub.blobs.has_blob(sh_sha)
        hub.delete_raw("ev_big_sh2")
        assert not hub.blobs.has_blob(sh_sha)
