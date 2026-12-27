"""Wave 4B-3 Core I/O, Diagnostics, Semantic Cache & Mobile Atlas Dock Regression Suite.

Covers all 5 items from #778 & #772:
  1. [P1-H5] `atomic_io.py`: `exclusive_file_lock` (`O_NOFOLLOW | O_NONBLOCK`, `S_ISREG`, `0o600`),
             `backup_corrupt_file` & `read_json_dict_safe` (zero-TOCTOU bounded reads, `0o600`
             `O_CREAT | O_EXCL | O_NOFOLLOW` backups, symlink/FIFO/oversize rejection).
  2. [P1-H6] `diagnostics_log.py`: `emit()` cross-process `fcntl.flock` around rotation + writes
             with `O_NOFOLLOW | O_NONBLOCK` + `S_ISREG` + `0o600`; `read_recent_diagnostics()`
             bounded tail-seek; `collect_recent_macos_crash_reports()` pre-decode 512 KiB cap.
  3. [P2-H7] `semantic.py` (`PersistentEmbedCache`): `0o600` + symlink/FIFO guard on cache DB and
             WAL/SHM sidecars, deterministic `OrderedDict` LRU cap on `_ram`, and `BEGIN IMMEDIATE`
             rollback guard on write errors.
  4. [P2-H8] Bounded `O_NOFOLLOW | O_NONBLOCK` + `S_ISREG` readers in `project_resolver.py`
             (`<= 8 KiB`), `markdown_sync.py` (`<= 2 MiB`), and `agent_memory_import.py` (`<= 4 MiB`).
  5. [#772] `workbench.css` `@media (max-width: 860px)`: `.kn-shell { min-height: 0; }` and
            `.kn-atlas-stage { flex: none; ... }` keeping the mobile floating dock above the fold.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path

import pytest

from context_hub import (
    agent_memory_import,
    atomic_io,
    diagnostics_log,
    markdown_sync,
    project_resolver,
    semantic,
)

_WORKTREE_ROOT = Path(__file__).resolve().parents[1]
_WORKBENCH_CSS = (
    _WORKTREE_ROOT / "packages" / "eval" / "src" / "context_eval" / "workbench_assets" / "workbench.css"
)


def _file_mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def _make_fifo(path: Path) -> Path:
    if not hasattr(os, "mkfifo"):
        pytest.skip("FIFO tests require POSIX os.mkfifo")
    os.mkfifo(path)
    return path


# ---------------------------------------------------------------------------
# 1. [P1-H5] atomic_io.py: exclusive_file_lock, backup_corrupt_file, read_json_dict_safe
# ---------------------------------------------------------------------------


def test_exclusive_file_lock_enforces_mode_0600_and_refuses_symlinks_and_fifos(tmp_path: Path) -> None:
    lock_path = tmp_path / "sub" / "state.lock"
    with atomic_io.exclusive_file_lock(lock_path):
        assert lock_path.is_file()
        assert _file_mode(lock_path) == 0o600

    # Pre-existing world-readable 0o644 lock file MUST be tightened to 0o600
    os.chmod(lock_path, 0o644)
    assert _file_mode(lock_path) == 0o644
    with atomic_io.exclusive_file_lock(lock_path):
        assert _file_mode(lock_path) == 0o600

    # Symlink (to existing file and dangling) MUST be refused without touching target
    victim = tmp_path / "victim.txt"
    victim.write_text("untouched", encoding="utf-8")
    os.chmod(victim, 0o644)
    link_lock = tmp_path / "link.lock"
    link_lock.symlink_to(victim)
    with pytest.raises(OSError), atomic_io.exclusive_file_lock(link_lock):
        pass
    assert victim.read_text(encoding="utf-8") == "untouched"
    assert _file_mode(victim) == 0o644

    dangling = tmp_path / "dangling.lock"
    dangling.symlink_to(tmp_path / "never_created.txt")
    with pytest.raises(OSError), atomic_io.exclusive_file_lock(dangling):
        pass
    assert not (tmp_path / "never_created.txt").exists()

    # FIFO MUST be refused immediately without hanging
    fifo = _make_fifo(tmp_path / "fifo.lock")
    t0 = time.monotonic()
    with pytest.raises(OSError), atomic_io.exclusive_file_lock(fifo):
        pass
    assert (time.monotonic() - t0) < 1.0

    # Directory MUST be refused
    dir_lock = tmp_path / "dir.lock"
    dir_lock.mkdir()
    with pytest.raises(OSError), atomic_io.exclusive_file_lock(dir_lock):
        pass

    # Cross-process LOCK_EX serialization still blocks properly even with O_NONBLOCK open
    order_file = tmp_path / "order.txt"
    child_code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from context_hub.atomic_io import exclusive_file_lock\n"
        "lp, of = Path(sys.argv[1]), Path(sys.argv[2])\n"
        "with exclusive_file_lock(lp):\n"
        "    with of.open('a', encoding='utf-8') as f:\n"
        "        f.write('child\\n')\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(_WORKTREE_ROOT / "packages" / "hub" / "src"), env.get("PYTHONPATH", "")]
    ).strip(os.pathsep)
    with atomic_io.exclusive_file_lock(lock_path):
        proc = subprocess.Popen(
            [sys.executable, "-c", child_code, str(lock_path), str(order_file)],
            env=env,
        )
        time.sleep(0.2)
        with order_file.open("a", encoding="utf-8") as fh:
            fh.write("parent\n")
    assert proc.wait(timeout=15) == 0
    assert order_file.read_text(encoding="utf-8") == "parent\nchild\n"


def test_backup_corrupt_file_and_read_json_dict_safe_adversarial(tmp_path: Path) -> None:
    # 1. Corrupt regular file -> private 0o600 backup created, idempotent on repeat
    bad = tmp_path / "config.json"
    bad.write_text("{malformed json", encoding="utf-8")
    os.chmod(bad, 0o644)

    data, is_corrupt = atomic_io.read_json_dict_safe(bad)
    assert data is None and is_corrupt is True
    backups = list(tmp_path.glob("config.json.corrupt-*"))
    assert len(backups) == 1
    assert _file_mode(backups[0]) == 0o600
    assert backups[0].read_text(encoding="utf-8") == "{malformed json"
    # Second call returns the exact same backup path
    assert atomic_io.backup_corrupt_file(bad) == backups[0]

    # 2. Pre-planted symlink at the exact `.corrupt-<mtime_ns>` path MUST be refused
    bad2 = tmp_path / "config2.json"
    bad2.write_text("{corrupt2", encoding="utf-8")
    st2 = bad2.lstat()
    trap_target = tmp_path / "trap_target.txt"
    trap_target.write_text("original", encoding="utf-8")
    backup_trap = tmp_path / f"config2.json.corrupt-{st2.st_mtime_ns}"
    backup_trap.symlink_to(trap_target)
    assert atomic_io.backup_corrupt_file(bad2) is None
    assert trap_target.read_text(encoding="utf-8") == "original"

    # 3. Symlink input (both valid JSON target and dangling) fails closed without following
    valid = tmp_path / "valid.json"
    valid.write_text('{"ok": true}\n', encoding="utf-8")
    sym_valid = tmp_path / "sym_valid.json"
    sym_valid.symlink_to(valid)
    assert atomic_io.read_json_dict_safe(sym_valid) == (None, True)
    assert atomic_io.backup_corrupt_file(sym_valid) is None
    assert not list(tmp_path.glob("sym_valid.json.corrupt-*"))

    sym_dangling = tmp_path / "sym_dangling.json"
    sym_dangling.symlink_to(tmp_path / "missing_target.json")
    assert atomic_io.read_json_dict_safe(sym_dangling) == (None, True)

    # 4. FIFO input fails closed immediately without hanging
    fifo = _make_fifo(tmp_path / "config.fifo")
    t0 = time.monotonic()
    assert atomic_io.read_json_dict_safe(fifo) == (None, True)
    assert atomic_io.backup_corrupt_file(fifo) is None
    assert (time.monotonic() - t0) < 1.0

    # 5. Oversized files respect explicit max_bytes caps cleanly without creating partial backups
    big = tmp_path / "big.json"
    big.write_text('{"k": "' + ("a" * 4096) + '"}', encoding="utf-8")
    assert atomic_io.read_json_dict_safe(big, max_bytes=1024) == (None, True)
    assert not list(tmp_path.glob("big.json.corrupt-*"))
    assert atomic_io.backup_corrupt_file(big, max_bytes=1024) is None
    assert not list(tmp_path.glob("big.json.corrupt-*"))

    # Within cap succeeds
    parsed, corrupt = atomic_io.read_json_dict_safe(big, max_bytes=8192)
    assert corrupt is False and isinstance(parsed, dict) and len(parsed["k"]) == 4096

    # 6. Exact boundary check on read_regular_bytes_bounded
    exact = tmp_path / "exact.bin"
    exact.write_bytes(b"12345")
    raw, _ = atomic_io.read_regular_bytes_bounded(exact, max_bytes=5)
    assert raw == b"12345"
    with pytest.raises(ValueError):
        atomic_io.read_regular_bytes_bounded(exact, max_bytes=4)


# ---------------------------------------------------------------------------
# 2. [P1-H6] diagnostics_log.py: flock rotation, O_NOFOLLOW/0o600, tail-seek, bounded .ips
# ---------------------------------------------------------------------------


def test_diagnostics_emit_enforces_0600_and_refuses_symlinks_fifos_and_bad_backups(tmp_path: Path) -> None:
    logger = diagnostics_log.DiagnosticsLogger(tmp_path, component="hub", max_bytes=32 * 1024)
    log_path = diagnostics_log.diagnostics_log_path(tmp_path)

    # Normal emit creates file at 0o600
    rec = logger.emit("boot_check", severity="info", detail="hello world")
    assert rec is not None
    assert _file_mode(log_path) == 0o600

    # Pre-existing 0o644 file is tightened back to 0o600 on next emit
    os.chmod(log_path, 0o644)
    assert _file_mode(log_path) == 0o644
    assert logger.emit("tighten_mode", severity="info", detail="ok") is not None
    assert _file_mode(log_path) == 0o600

    # Symlink at ai_diagnostics.jsonl MUST fail closed (returns None, target untouched)
    victim = tmp_path / "outside.log"
    victim.write_text("untouched\n", encoding="utf-8")
    log_path.unlink()
    log_path.symlink_to(victim)
    assert logger.emit("symlink_probe", severity="warn", detail="blocked") is None
    assert victim.read_text(encoding="utf-8") == "untouched\n"
    assert diagnostics_log.read_recent_diagnostics(tmp_path) == []

    # FIFO at ai_diagnostics.jsonl MUST NOT block emit() or read_recent_diagnostics()
    log_path.unlink()
    _make_fifo(log_path)
    t0 = time.monotonic()
    assert logger.emit("fifo_probe", severity="warn", detail="no-reader") is None
    assert diagnostics_log.read_recent_diagnostics(tmp_path) == []
    assert (time.monotonic() - t0) < 1.0

    # FIFO WITH an active reader thread still MUST NOT accept writes from emit()
    received: list[bytes] = []

    def _fifo_reader() -> None:
        fd = os.open(log_path, os.O_RDONLY)
        try:
            received.append(os.read(fd, 4096))
        finally:
            os.close(fd)

    reader_thread = threading.Thread(target=_fifo_reader, daemon=True)
    reader_thread.start()
    time.sleep(0.05)
    assert logger.emit("fifo_probe_reader", severity="warn", detail="with-reader") is None
    reader_thread.join(timeout=2.0)
    assert received == [b""]

    # Symlink at backup `.1` MUST refuse rotation rather than clobbering unexpected target
    log_path.unlink()
    log_path.write_bytes(b'{"ev":"seed"}\n' * 3000)  # > 32 KiB
    backup_target = tmp_path / "backup_victim.txt"
    backup_target.write_text("keep-me", encoding="utf-8")
    backup_link = log_path.with_name(log_path.name + ".1")
    backup_link.symlink_to(backup_target)
    assert logger.emit("rotate_blocked", severity="warn", detail="x") is None
    assert backup_link.is_symlink()
    assert backup_target.read_text(encoding="utf-8") == "keep-me"


def test_diagnostics_multiprocess_concurrent_emit_and_rotation_integrity(tmp_path: Path) -> None:
    """Multiple OS processes writing & rotating concurrently under flock produce 100% valid JSONL."""
    worker_code = (
        "import sys; from pathlib import Path; "
        "from context_hub.diagnostics_log import DiagnosticsLogger; "
        "d = Path(sys.argv[1]); wid = int(sys.argv[2]); "
        "lg = DiagnosticsLogger(d, component=f'w{wid}', max_bytes=32 * 1024); "
        "payload = 'p' * 280; "
        "ok = 0\n"
        "for i in range(45):\n"
        "    if lg.emit('mp_stress', severity='warn', detail=f'w{wid}-i{i}-{payload}') is not None:\n"
        "        ok += 1\n"
        "assert ok == 45, f'expected 45 emits, got {ok}'\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [
            str(_WORKTREE_ROOT / "packages" / "hub" / "src"),
            env.get("PYTHONPATH", ""),
        ]
    ).strip(os.pathsep)

    procs = [
        subprocess.Popen([sys.executable, "-c", worker_code, str(tmp_path), str(wid)], env=env)
        for wid in range(4)
    ]
    for p in procs:
        assert p.wait(timeout=30) == 0

    log_path = diagnostics_log.diagnostics_log_path(tmp_path)
    backup_path = log_path.with_name(log_path.name + ".1")
    assert log_path.is_file()
    assert backup_path.is_file()
    assert _file_mode(log_path) == 0o600
    assert _file_mode(backup_path) == 0o600

    parsed_count = 0
    for fpath in (backup_path, log_path):
        for raw_line in fpath.read_text(encoding="utf-8").splitlines():
            obj = json.loads(raw_line)
            assert obj["ev"] == "mp_stress"
            assert obj["comp"].startswith("w")
            parsed_count += 1
    assert parsed_count >= 45  # Both active and rotated files contain clean, non-interleaved JSONL


def test_read_recent_diagnostics_bounded_tail_seek_utf8_safe(tmp_path: Path) -> None:
    log_path = diagnostics_log.diagnostics_log_path(tmp_path)
    log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    now_ms = int(time.time() * 1000)

    lines: list[str] = []
    for idx in range(250):
        rec = {
            "ts": "2026-12-27T00:00:00.000Z",
            "ts_ms": now_ms - (250 - idx) * 100,
            "ver": "0.5.0",
            "comp": "hub",
            "ev": f"ev_{idx}",
            "sev": "warn",
            "detail": f"中文边界测试-{idx}-" + ("数据" * 40),
        }
        lines.append(json.dumps(rec, ensure_ascii=False, separators=(",", ":")))
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    assert len(payload) > 40_000
    log_path.write_bytes(payload)

    # Tiny tail window returns ONLY the newest tail entries without reading/parsing early lines
    tail = diagnostics_log.read_recent_diagnostics(
        tmp_path, since_minutes=60, limit=50, max_tail_bytes=2048
    )
    assert len(tail) >= 3
    assert tail[0]["ev"] == "ev_249"
    assert tail[1]["ev"] == "ev_248"
    assert all(int(ev["ev"].split("_")[1]) >= 220 for ev in tail)


def test_collect_recent_macos_crash_reports_bounded_and_refuses_symlinks_and_fifos(tmp_path: Path) -> None:
    reports = tmp_path / "DiagnosticReports"
    reports.mkdir()

    # 1. Valid .ips report
    header = {"timestamp": "2026-12-27 01:00:00 +0800", "app_version": "0.5.0"}
    body = {
        "captureTime": "2026-12-27 01:00:00 +0800",
        "exception": {"type": "EXC_BAD_ACCESS", "signal": "SIGSEGV"},
        "termination": {"namespace": "SIGNAL", "indicator": "11", "byProc": "RawMemoryApp"},
        "faultingThread": 0,
        "threads": [{"frames": [{"imageIndex": 0, "symbol": "main", "sourceFile": "App.swift", "sourceLine": 42}]}],
        "usedImages": [{"name": "RawMemoryApp"}],
    }
    valid_ips = reports / "RawMemoryApp-2026-12-27-010000.ips"
    valid_ips.write_text(json.dumps(header) + "\n" + json.dumps(body) + "\n", encoding="utf-8")

    # 2. Symlink .ips (even newer!) MUST be ignored and NEVER read
    outside_ips = tmp_path / "outside.ips"
    outside_ips.write_text(json.dumps(header) + "\n" + json.dumps(body) + "\n", encoding="utf-8")
    sym_ips = reports / "RawMemoryApp-2026-12-27-020000.ips"
    sym_ips.symlink_to(outside_ips)

    # 3. FIFO .ips MUST NOT hang
    _make_fifo(reports / "RawMemoryApp-2026-12-27-030000.ips")

    # 4. Huge multi-MB .ips (> 512 KiB) whose valid JSON closes past 512 KiB MUST be capped at 512 KiB pre-decode
    assert diagnostics_log.DEFAULT_MAX_CRASH_REPORT_BYTES == 512 * 1024
    huge_body = {
        "captureTime": "2026-12-27 04:00:00 +0800",
        "exception": {"type": "EXC_OVER_512K", "signal": "SIGABRT"},
        "pad": "x" * (600 * 1024),
    }
    huge_ips = reports / "RawMemoryApp-2026-12-27-040000.ips"
    huge_ips.write_text(json.dumps(header) + "\n" + json.dumps(huge_body) + "\n", encoding="utf-8")
    assert huge_ips.stat().st_size > diagnostics_log.DEFAULT_MAX_CRASH_REPORT_BYTES

    t0 = time.monotonic()
    summaries = diagnostics_log.collect_recent_macos_crash_reports(
        max_reports=5, max_age_hours=24.0, reports_dir=reports
    )
    assert (time.monotonic() - t0) < 1.0
    # Only the valid regular <= 512 KiB .ips report yields a parsed summary
    assert len(summaries) == 1
    assert summaries[0]["file"] == valid_ips.name
    assert "EXC_BAD_ACCESS" in summaries[0]["exception"]


# ---------------------------------------------------------------------------
# 3. [P2-H7] semantic.py PersistentEmbedCache: 0o600/symlink, LRU cap, BEGIN IMMEDIATE rollback
# ---------------------------------------------------------------------------


class _FakeEmbedder:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def embed(self, texts: list[str], batch_size: int = 64) -> list[list[float]]:
        self.calls.append(list(texts))
        out: list[list[float]] = []
        for idx, t in enumerate(texts):
            seed = float((sum(ord(c) for c in t) % 97) + idx + 1)
            out.append([seed, 1.0, 0.5, 0.25])
        return out


def test_persistent_embed_cache_permissions_symlink_guard_lru_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("numpy")
    fake = _FakeEmbedder()
    monkeypatch.setattr(semantic, "get_embedder", lambda _model: fake)

    # 1. Symlink cache DB & symlink WAL sidecar MUST be refused
    target = tmp_path / "real.sqlite3"
    target.write_bytes(b"")
    sym_db = tmp_path / "sym_cache.sqlite3"
    sym_db.symlink_to(target)
    with pytest.raises(OSError):
        semantic.PersistentEmbedCache(sym_db)

    wal_trap_db = tmp_path / "wal_trap.sqlite3"
    Path(f"{wal_trap_db}-wal").symlink_to(target)
    with pytest.raises(OSError):
        semantic.PersistentEmbedCache(wal_trap_db)

    fifo_db = _make_fifo(tmp_path / "fifo_cache.sqlite3")
    t0 = time.monotonic()
    with pytest.raises(OSError):
        semantic.PersistentEmbedCache(fifo_db)
    assert (time.monotonic() - t0) < 1.0

    # 2. Created cache DB + WAL/SHM sidecars are 0o600; pre-existing 0o644 is tightened
    cache_db = tmp_path / "embed_cache.sqlite3"
    cache_db.write_bytes(b"")
    os.chmod(cache_db, 0o644)
    cache = semantic.PersistentEmbedCache(cache_db, max_ram_entries=3)
    try:
        assert _file_mode(cache_db) == 0o600
        assert isinstance(cache._ram, OrderedDict)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{cache_db}{suffix}")
            if sidecar.exists():
                assert _file_mode(sidecar) == 0o600

        # 3. Deterministic LRU cap on _ram (max_ram_entries=3)
        mat1 = cache.embed_texts(["alpha", "beta", "gamma"], model_name="m1")
        assert mat1.shape == (3, 4)
        assert len(cache._ram) == 3

        # Touch "alpha" -> becomes MRU; order is now [beta, gamma, alpha]
        _ = cache.embed_texts(["alpha"], model_name="m1")
        assert len(fake.calls) == 1  # served strictly from RAM

        # Insert "delta" -> MUST evict LRU ("beta"), keeping gamma, alpha, delta
        _ = cache.embed_texts(["delta"], model_name="m1")
        assert len(cache._ram) == 3
        keys_in_ram = {th for _, th in cache._ram}
        assert semantic.text_sha256("beta") not in keys_in_ram
        assert semantic.text_sha256("alpha") in keys_in_ram
        assert semantic.text_sha256("gamma") in keys_in_ram
        assert semantic.text_sha256("delta") in keys_in_ram

        # 4. BEGIN IMMEDIATE rollback guard: trigger failure inside write transaction
        assert cache._conn is not None
        cache._conn.execute(
            """CREATE TRIGGER fail_poison BEFORE INSERT ON embed_cache
               WHEN NEW.model = 'poison_model'
               BEGIN SELECT RAISE(ABORT, 'injected write error'); END"""
        )
        with pytest.raises(sqlite3.IntegrityError, match="injected write error"):
            cache.embed_texts(["will-fail"], model_name="poison_model")
        # Transaction MUST have been rolled back cleanly!
        assert cache._conn.in_transaction is False
        assert ("poison_model", semantic.text_sha256("will-fail")) not in cache._ram

        # Subsequent write on same connection MUST succeed without "transaction within a transaction"
        mat_ok = cache.embed_texts(["after-rollback"], model_name="m1")
        assert mat_ok.shape == (1, 4)
        assert cache._conn.in_transaction is False
    finally:
        cache.close()


# ---------------------------------------------------------------------------
# 4. [P2-H8] Bounded O_NOFOLLOW readers: project_resolver, markdown_sync, agent_memory_import
# ---------------------------------------------------------------------------


def test_project_resolver_git_pointer_bounded_and_refuses_symlinks_and_fifos(tmp_path: Path) -> None:
    # Valid worktree .git file resolves parent repo name
    repo_root = tmp_path / "my-cool-repo" / ".git" / "worktrees" / "wt1"
    repo_root.mkdir(parents=True)
    wt_dir = tmp_path / "wt1"
    wt_dir.mkdir()
    dot_git = wt_dir / ".git"
    dot_git.write_text(f"gitdir: {repo_root}\n", encoding="utf-8")
    assert project_resolver._resolve_worktree_parent_repo(dot_git) == "my-cool-repo"
    assert project_resolver.project_from_path(str(wt_dir)) == "my-cool-repo"

    # Symlink .git pointer MUST be refused
    sym_wt = tmp_path / "sym-wt"
    sym_wt.mkdir()
    (sym_wt / ".git").symlink_to(dot_git)
    assert project_resolver._resolve_worktree_parent_repo(sym_wt / ".git") is None

    # FIFO .git pointer MUST NOT block
    fifo_wt = tmp_path / "fifo-wt"
    fifo_wt.mkdir()
    _make_fifo(fifo_wt / ".git")
    t0 = time.monotonic()
    assert project_resolver._resolve_worktree_parent_repo(fifo_wt / ".git") is None
    assert (time.monotonic() - t0) < 1.0

    # Oversized > 8 KiB .git pointer MUST fail closed
    big_wt = tmp_path / "big-wt"
    big_wt.mkdir()
    (big_wt / ".git").write_text(
        f"gitdir: {repo_root}\n" + ("#" * (9 * 1024)) + "\n", encoding="utf-8"
    )
    assert project_resolver._resolve_worktree_parent_repo(big_wt / ".git") is None


def test_markdown_sync_read_file_and_verify_bundle_bounded_nofollow(tmp_path: Path) -> None:
    md_root = tmp_path / "md_root"
    ms = markdown_sync.MarkdownSync(md_root)
    (md_root / "projects").mkdir(parents=True, exist_ok=True)
    ok_file = md_root / "projects" / "demo.md"
    ok_file.write_text("# Demo\nhello\n", encoding="utf-8")
    assert ms.read_file("projects/demo.md") == "# Demo\nhello\n"

    # Leaf symlink refused with FileNotFoundError
    outside = tmp_path / "outside.md"
    outside.write_text("# Secret\n", encoding="utf-8")
    (md_root / "projects" / "link.md").symlink_to(outside)
    with pytest.raises(FileNotFoundError):
        ms.read_file("projects/link.md")

    # Intermediate directory symlink refused with FileNotFoundError
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "nested.md").write_text("# Escaped\n", encoding="utf-8")
    (md_root / "linked_dir").symlink_to(outside_dir)
    with pytest.raises(FileNotFoundError):
        ms.read_file("linked_dir/nested.md")

    # FIFO refused without hanging
    _make_fifo(md_root / "projects" / "pipe.md")
    t0 = time.monotonic()
    with pytest.raises(FileNotFoundError):
        ms.read_file("projects/pipe.md")
    assert (time.monotonic() - t0) < 1.0

    # Oversized > 2 MiB (and custom max_bytes) refused with ValueError
    big_md = md_root / "projects" / "huge.md"
    big_md.write_bytes(b"a" * (markdown_sync.MAX_MANAGED_MARKDOWN_READ_BYTES + 16))
    with pytest.raises(ValueError):
        ms.read_file("projects/huge.md")
    with pytest.raises(ValueError):
        ms.read_file("projects/demo.md", max_bytes=4)

    # verify_static_bundle also handles FIFO & oversized files without blocking or crashing
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    (bundle_dir / "MEMORY.md").write_text("# Memory\n", encoding="utf-8")
    _make_fifo(bundle_dir / "pipe.md")
    t0 = time.monotonic()
    res = markdown_sync.verify_static_bundle(bundle_dir)
    assert (time.monotonic() - t0) < 1.0
    assert res["ok"] is False
    assert any("Non-regular" in issue for issue in res["issues"])


def test_agent_memory_import_read_text_utf8_bounded_nofollow(tmp_path: Path) -> None:
    normal = tmp_path / "note.md"
    normal.write_text("## Pref\nUse concise answers.\n", encoding="utf-8")
    assert agent_memory_import._read_text_utf8(normal) == "## Pref\nUse concise answers.\n"

    # Symlink refused
    sym = tmp_path / "sym.md"
    sym.symlink_to(normal)
    assert agent_memory_import._read_text_utf8(sym) is None

    # FIFO refused without blocking
    fifo = _make_fifo(tmp_path / "pipe.md")
    t0 = time.monotonic()
    assert agent_memory_import._read_text_utf8(fifo) is None
    assert (time.monotonic() - t0) < 1.0

    # Oversized > 4 MiB (and custom cap) refused
    oversized = tmp_path / "huge.md"
    oversized.write_bytes(b"x" * (4 * 1024 * 1024 + 8))
    assert agent_memory_import._read_text_utf8(oversized) is None
    assert agent_memory_import._read_text_utf8(normal, max_bytes=8) is None

    # Binary / NUL refused
    nul_file = tmp_path / "nul.md"
    nul_file.write_bytes(b"abc\x00def")
    assert agent_memory_import._read_text_utf8(nul_file) is None


# ---------------------------------------------------------------------------
# 5. [#772] Mobile 390x844 Knowledge Atlas Dock Fold CSS Fix
# ---------------------------------------------------------------------------


def _extract_media_block(css_src: str, start_pos: int, query_pattern: str) -> str:
    m = re.search(query_pattern, css_src[start_pos:])
    assert m is not None, f"Missing media block matching {query_pattern}"
    open_brace = start_pos + m.end() - 1
    assert css_src[open_brace] == "{"
    depth = 0
    for idx in range(open_brace, len(css_src)):
        ch = css_src[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return css_src[open_brace + 1 : idx]
    raise AssertionError("Unclosed @media block in workbench.css")


def test_workbench_css_mobile_860px_kn_shell_and_atlas_stage_flex_none() -> None:
    css_src = _WORKBENCH_CSS.read_text(encoding="utf-8")
    base_stage_idx = css_src.find(".kn-atlas-stage {")
    assert base_stage_idx > 0

    block = _extract_media_block(css_src, base_stage_idx, r"@media\s*\(max-width:\s*860px\)\s*\{")

    # .kn-shell must NOT force min-height: calc(100dvh - 54px) on <=860px mobile
    assert re.search(r"\.kn-shell\s*\{[^}]*min-height:\s*0;", block) is not None
    assert "min-height: calc(100dvh - 54px);" not in block

    # .kn-atlas-stage must override inherited flex: 1 with flex: none while preserving 184px height
    stage_m = re.search(r"\.kn-atlas-stage\s*\{(?P<stage>[^}]*)\}", block)
    assert stage_m is not None
    stage_body = stage_m.group("stage")
    assert "flex: none;" in stage_body
    assert "min-height: 460px;" in stage_body
    assert "height: max(460px, calc(100dvh - 184px));" in stage_body
