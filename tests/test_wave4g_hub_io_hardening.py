"""Wave 4G-4 Regression & Adversarial Suite: Hub & Cloud-Bridge I/O Hardening.

Verifies fail-closed symlink, dangling-symlink, POSIX FIFO (non-blocking < 1s),
oversized-read bounding, and atomic mode-0o600 secret creation under umask(0o022)
across all 5 hardened Hub modules:
  1. `context_hub.mobile_bridge` (`_read_outbox_response_sha256`, `_withdraw_stale`)
  2. `context_hub.api` (`_load_or_create_token`, `GET /api/v2/markdown`, `GET /api/v2/markdown/file`)
  3. `context_hub.remote_mcp` (`load_or_create_oauth_owner_secret`, audit log)
  4. `context_hub.wiki_v6` (`compute_file_sha256`, `safe_write_wiki_card`, `render_memory_md_v6`, `lint_wiki_v6`)
  5. `context_hub.wiki_projection` (`_owned`, `withdraw_projections`)
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import sqlite3
import stat
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from context_hub import mobile_bridge, remote_mcp, wiki_projection, wiki_v6
from context_hub.api import (
    _MAX_MARKDOWN_FILE_BYTES,
    _MAX_TOKEN_FILE_BYTES,
    _load_or_create_token,
    create_app,
)
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.md_memory_bridge import memory_root_dir
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore, HubStoreError

_FIFO_SUPPORTED = hasattr(os, "mkfifo") and os.name == "posix"
_FIFO_MAX_SECONDS = 1.0


def _make_fifo(path: Path) -> Path:
    if not _FIFO_SUPPORTED:
        pytest.skip("POSIX mkfifo not available on this platform")
    os.mkfifo(path)
    return path


def _seed_mini_wiki_db(db_path: Path) -> str:
    """Create a minimal Hub SQLite database with one clean shareable raw event."""
    ev_id = "ev_01W4GAAAAAAAAAAAAAAAAAAAAA"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE raw_events (
                id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                actor TEXT,
                project TEXT,
                kind TEXT NOT NULL,
                privacy_tier TEXT NOT NULL,
                t_start INTEGER NOT NULL,
                title TEXT,
                body_text TEXT,
                event_json TEXT,
                deleted INTEGER DEFAULT 0
            )
            """
        )
        conn.execute("CREATE TABLE decisions (id TEXT PRIMARY KEY, status TEXT NOT NULL)")
        conn.execute(
            "INSERT INTO raw_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                ev_id,
                "ai_chat",
                "self",
                "demo-proj",
                "chat_turn",
                "shareable",
                1796090400000,
                "Clean note",
                "Keep bounded non-blocking I/O on all Hub paths.",
                "{}",
                0,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return ev_id


def _write_clean_wiki_card(path: Path, ev_id: str, *, name: str = "Clean Card") -> str:
    text = (
        "---\n"
        f"name: {name}\n"
        "description: Safe bounded wiki card\n"
        "type: feedback\n"
        "status: confirmed\n"
        'as_of: "2026-12-27"\n'
        "generated_by: context_hub.wiki_v6\n"
        "sources:\n"
        f"  - {ev_id}\n"
        "---\n\n"
        "Always open untrusted files with O_NOFOLLOW and O_NONBLOCK.\n"
    )
    path.write_text(text, encoding="utf-8")
    return text


# =============================================================================
# 1. mobile_bridge.py: _read_outbox_response_sha256 & _withdraw_stale
# =============================================================================


def test_mobile_bridge_outbox_sha_rejects_symlinks_fifo_and_oversized(tmp_path: Path) -> None:
    regular = tmp_path / "ok.json"
    payload = b'{"status":"completed"}\n'
    regular.write_bytes(payload)
    assert (
        mobile_bridge._read_outbox_response_sha256(regular)
        == hashlib.sha256(payload).hexdigest()
    )

    # Valid symlink and dangling symlink MUST fail closed with HubStoreError(400)
    outside = tmp_path / "outside.json"
    outside.write_bytes(b'{"secret":"nope"}\n')
    sym = tmp_path / "sym.json"
    sym.symlink_to(outside)
    with pytest.raises(HubStoreError, match="symlink") as exc_sym:
        mobile_bridge._read_outbox_response_sha256(sym)
    assert exc_sym.value.status == 400

    dangling = tmp_path / "dangling.json"
    dangling.symlink_to(tmp_path / "does_not_exist.json")
    with pytest.raises(HubStoreError, match="symlink") as exc_dang:
        mobile_bridge._read_outbox_response_sha256(dangling)
    assert exc_dang.value.status == 400

    # POSIX FIFO MUST return None immediately (< 1s), never hanging
    fifo = _make_fifo(tmp_path / "hang.json")
    t0 = time.monotonic()
    assert mobile_bridge._read_outbox_response_sha256(fifo) is None
    assert (time.monotonic() - t0) < _FIFO_MAX_SECONDS

    # Oversized file MUST return None without exceeding cap
    oversized = tmp_path / "oversized.json"
    oversized.write_bytes(b"a" * (mobile_bridge._MAX_OUTBOX_RESPONSE_BYTES + 64))
    assert mobile_bridge._read_outbox_response_sha256(oversized) is None


def test_mobile_bridge_withdraw_stale_handles_toctou_symlink_fifo_and_oversized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_dir = tmp_path / "hub"
    bridge_dir = tmp_path / "bridge"
    outbox = bridge_dir / "outbox"
    outbox.mkdir(parents=True)
    store = HubStore(hub_dir)
    try:
        ev_id = store.ingest_event(
            RawEventIn(
                source="voice",
                kind="transcript_segment",
                t_start=now_ms() - 60_000,
                t_end=now_ms() - 30_000,
                actor="self",
                content={"title": "Mobile note", "text": "Original shareable answer."},
                provenance=Provenance(connector="record-for-agent", source_id="mb-1"),
                privacy=Privacy(tier="shareable"),
            )
        )["event"]["id"]

        bridge_id = hashlib.sha256(str(bridge_dir.resolve()).encode()).hexdigest()
        stale_ts = now_ms() - 10 * 86_400_000  # > 7 days old -> always triggers withdrawal

        def _insert_receipt(task_id: str, response_sha: str) -> None:
            with store._tx(True) as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO mobile_response_receipts VALUES (?,?,?,?,?,?)",
                    (
                        bridge_id,
                        task_id,
                        response_sha,
                        json.dumps([["raw_evidence", ev_id]]),
                        "stale-source-sha",
                        stale_ts,
                    ),
                )

        # Case A: Existing FIFO in outbox -> non-blocking skip (< 1s), FIFO preserved
        fifo_path = _make_fifo(outbox / "task-fifo.json")
        _insert_receipt("task-fifo", "0" * 64)
        t0 = time.monotonic()
        with store._tx(True) as conn:
            assert mobile_bridge._withdraw_stale(conn, outbox, bridge_id, data_dir=hub_dir) == 0
        assert (time.monotonic() - t0) < _FIFO_MAX_SECONDS
        assert stat.S_ISFIFO(fifo_path.lstat().st_mode)

        # Case B: TOCTOU swap from regular file to FIFO AFTER initial lstat -> non-blocking (< 1s)
        toctou_fifo = outbox / "task-toctou-fifo.json"
        toctou_bytes = b'{"task_id":"task-toctou-fifo","status":"completed"}\n'
        toctou_fifo.write_bytes(toctou_bytes)
        _insert_receipt("task-toctou-fifo", hashlib.sha256(toctou_bytes).hexdigest())

        real_load = mobile_bridge._load_grounded_pack
        swapped_fifo = False

        def _swap_to_fifo(*args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal swapped_fifo
            if not swapped_fifo:
                swapped_fifo = True
                toctou_fifo.unlink()
                os.mkfifo(toctou_fifo)
            return real_load(*args, **kwargs)

        monkeypatch.setattr(mobile_bridge, "_load_grounded_pack", _swap_to_fifo)
        t1 = time.monotonic()
        with store._tx(True) as conn:
            assert mobile_bridge._withdraw_stale(conn, outbox, bridge_id, data_dir=hub_dir) == 0
        assert (time.monotonic() - t1) < _FIFO_MAX_SECONDS
        assert swapped_fifo and stat.S_ISFIFO(toctou_fifo.lstat().st_mode)
        monkeypatch.setattr(mobile_bridge, "_load_grounded_pack", real_load)

        # Case C: Oversized outbox file -> skipped safely, untouched
        huge_path = outbox / "task-huge.json"
        huge_payload = b"{" + b" " * (mobile_bridge._MAX_OUTBOX_RESPONSE_BYTES + 128) + b"}"
        huge_path.write_bytes(huge_payload)
        _insert_receipt("task-huge", hashlib.sha256(huge_payload).hexdigest())
        with store._tx(True) as conn:
            assert mobile_bridge._withdraw_stale(conn, outbox, bridge_id, data_dir=hub_dir) == 0
        assert huge_path.stat().st_size == len(huge_payload)

        # Case D: Symlinked .icloud stub is NOT treated as an evicted regular placeholder
        stub_target = tmp_path / "stub_target.txt"
        stub_target.write_text("do not touch", encoding="utf-8")
        (outbox / ".task-symstub.json.icloud").symlink_to(stub_target)
        _insert_receipt("task-symstub", "1" * 64)
        with store._tx(True) as conn:
            assert mobile_bridge._withdraw_stale(conn, outbox, bridge_id, data_dir=hub_dir) == 0
        assert not (outbox / "task-symstub.json").exists()

        # Case E: TOCTOU swap from regular file to symlink AFTER initial stat -> HubStoreError(400), target intact
        outside_target = tmp_path / "outside_outbox_victim.json"
        outside_target.write_text('{"owner":"untouched"}', encoding="utf-8")
        toctou_sym = outbox / "task-toctou-sym.json"
        sym_orig = b'{"task_id":"task-toctou-sym","status":"completed"}\n'
        toctou_sym.write_bytes(sym_orig)
        _insert_receipt("task-toctou-sym", hashlib.sha256(sym_orig).hexdigest())

        swapped_sym = False

        def _swap_to_symlink(*args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal swapped_sym
            if not swapped_sym and toctou_sym.exists() and not toctou_sym.is_symlink():
                swapped_sym = True
                toctou_sym.unlink()
                toctou_sym.symlink_to(outside_target)
            return real_load(*args, **kwargs)

        monkeypatch.setattr(mobile_bridge, "_load_grounded_pack", _swap_to_symlink)
        with pytest.raises(HubStoreError, match="symlink"), store._tx(True) as conn:
            mobile_bridge._withdraw_stale(conn, outbox, bridge_id, data_dir=hub_dir)
        assert swapped_sym
        assert outside_target.read_text(encoding="utf-8") == '{"owner":"untouched"}'
        monkeypatch.setattr(mobile_bridge, "_load_grounded_pack", real_load)
        toctou_sym.unlink()

        # Case F: Genuine stale regular outbox file still withdraws cleanly
        good_path = outbox / "task-good.json"
        good_bytes = b'{"task_id":"task-good","status":"completed"}\n'
        good_path.write_bytes(good_bytes)
        _insert_receipt("task-good", hashlib.sha256(good_bytes).hexdigest())
        with store._tx(True) as conn:
            assert mobile_bridge._withdraw_stale(conn, outbox, bridge_id, data_dir=hub_dir) == 1
        assert json.loads(good_path.read_text(encoding="utf-8"))["status"] == "withdrawn"
    finally:
        store.close()


# =============================================================================
# 2. api.py: _load_or_create_token & GET /api/v2/markdown(/file)
# =============================================================================


def test_api_load_or_create_token_hardening_and_umask_0600(tmp_path: Path) -> None:
    # 1. Atomic 0o600 creation under umask(0o022)
    old_umask = os.umask(0o022)
    try:
        tok_dir = tmp_path / "fresh_hub"
        tok1 = _load_or_create_token(tok_dir, "owner")
        tok_path = tok_dir / "owner.token"
        assert len(tok1) >= 32
        assert stat.S_IMODE(tok_path.lstat().st_mode) == 0o600
        assert not list(tok_dir.glob("*.tmp"))
        assert _load_or_create_token(tok_dir, "owner") == tok1
    finally:
        os.umask(old_umask)

    # 2. Valid symlink MUST fail closed without reading or overwriting target
    victim = tmp_path / "victim_token.txt"
    victim.write_text("victim-contents", encoding="ascii")
    sym_dir = tmp_path / "sym_hub"
    sym_dir.mkdir()
    (sym_dir / "owner.token").symlink_to(victim)
    with pytest.raises(OSError) as exc_sym:
        _load_or_create_token(sym_dir, "owner")
    assert exc_sym.value.errno in {errno.ELOOP, getattr(errno, "EMLINK", -1)}
    assert victim.read_text(encoding="ascii") == "victim-contents"
    assert (sym_dir / "owner.token").is_symlink()

    # 3. Dangling symlink MUST fail closed without creating target or overwriting link
    dang_target = tmp_path / "never_created.txt"
    dang_dir = tmp_path / "dang_hub"
    dang_dir.mkdir()
    (dang_dir / "owner.token").symlink_to(dang_target)
    with pytest.raises(OSError) as exc_dang:
        _load_or_create_token(dang_dir, "owner")
    assert exc_dang.value.errno in {errno.ELOOP, getattr(errno, "EMLINK", -1)}
    assert not dang_target.exists()
    assert (dang_dir / "owner.token").is_symlink()

    # 4. POSIX FIFO MUST fail closed immediately (< 1s) without hanging or overwriting
    fifo_dir = tmp_path / "fifo_hub"
    fifo_dir.mkdir()
    fifo_tok = _make_fifo(fifo_dir / "owner.token")
    t0 = time.monotonic()
    with pytest.raises(OSError) as exc_fifo:
        _load_or_create_token(fifo_dir, "owner")
    assert (time.monotonic() - t0) < _FIFO_MAX_SECONDS
    assert exc_fifo.value.errno == errno.EINVAL
    assert stat.S_ISFIFO(fifo_tok.lstat().st_mode)

    # 5. Oversized regular file MUST fail closed without OOM or overwriting
    big_dir = tmp_path / "big_hub"
    big_dir.mkdir()
    big_tok = big_dir / "owner.token"
    big_tok.write_bytes(b"x" * (_MAX_TOKEN_FILE_BYTES + 64))
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        _load_or_create_token(big_dir, "owner")
    assert big_tok.stat().st_size == _MAX_TOKEN_FILE_BYTES + 64


def test_api_markdown_file_blocks_fifo_hang_symlinks_and_oversized(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_md_io"
    store = HubStore(hub_dir)
    try:
        ms = MarkdownMemoryStore(memory_root_dir(hub_dir))
        ms.upsert_card(kind="user_profile", title="Owner Profile", body="- Non-blocking I/O", reindex=True)

        mem_root = memory_root_dir(hub_dir)
        # Seed hostile artifacts inside memory/
        _make_fifo(mem_root / "fifo_hang.md")
        outside = tmp_path / "outside.md"
        outside.write_text("# Outside Secret\n", encoding="utf-8")
        (mem_root / "sym_escape.md").symlink_to(outside)
        (mem_root / "dangling.md").symlink_to(tmp_path / "missing_outside.md")
        outside_dir = tmp_path / "outside_dir"
        outside_dir.mkdir()
        (outside_dir / "nested.md").write_text("# Escaped Dir\n", encoding="utf-8")
        (mem_root / "symdir").symlink_to(outside_dir)
        (mem_root / "oversized.md").write_bytes(b"m" * (_MAX_MARKDOWN_FILE_BYTES + 128))

        app = create_app(hub_dir, allow_loopback_owner=False)
        client = TestClient(app)
        hdrs = {"Authorization": f"Bearer {app.state.owner_token}"}

        # 1. POSIX FIFO MUST fail fast (< 1s) with 400 — NEVER hang the worker!
        t0 = time.monotonic()
        r_fifo = client.get("/api/v2/markdown/file", params={"path": "fifo_hang.md"}, headers=hdrs)
        assert (time.monotonic() - t0) < _FIFO_MAX_SECONDS
        assert r_fifo.status_code == 400

        # 2. Symlinks (valid, dangling, intermediate dir) MUST return 400 with zero leak
        for bad in ("sym_escape.md", "dangling.md", "symdir/nested.md"):
            r_bad = client.get("/api/v2/markdown/file", params={"path": bad}, headers=hdrs)
            assert r_bad.status_code == 400, f"Expected 400 for {bad}, got {r_bad.status_code}"
            assert "Outside Secret" not in r_bad.text
            assert "Escaped Dir" not in r_bad.text

        # 3. Oversized file MUST return 413
        r_big = client.get("/api/v2/markdown/file", params={"path": "oversized.md"}, headers=hdrs)
        assert r_big.status_code == 413

        # 4. Missing file MUST return 404
        r_missing = client.get("/api/v2/markdown/file", params={"path": "nope.md"}, headers=hdrs)
        assert r_missing.status_code == 404

        # 5. Listing endpoint skips symlinks, dangling symlinks, and FIFOs cleanly
        r_list = client.get("/api/v2/markdown", headers=hdrs)
        assert r_list.status_code == 200
        listed_paths = {item["path"] for item in r_list.json()["items"]}
        assert "MEMORY.md" in listed_paths
        assert "fifo_hang.md" not in listed_paths
        assert "sym_escape.md" not in listed_paths
        assert "dangling.md" not in listed_paths
        assert "symdir/nested.md" not in listed_paths

        # 6. Legitimate file still reads cleanly
        r_ok = client.get("/api/v2/markdown/file", params={"path": "MEMORY.md"}, headers=hdrs)
        assert r_ok.status_code == 200 and "Memory" in r_ok.text
    finally:
        store.close()


# =============================================================================
# 3. remote_mcp.py: load_or_create_oauth_owner_secret & audit log
# =============================================================================


def test_remote_mcp_owner_secret_hardening_and_umask_0600(tmp_path: Path) -> None:
    # 1. Atomic 0o600 creation under umask(0o022)
    old_umask = os.umask(0o022)
    try:
        d_fresh = tmp_path / "rmcp_fresh"
        sec1 = remote_mcp.load_or_create_oauth_owner_secret(d_fresh)
        sec_path = remote_mcp.oauth_owner_secret_path(d_fresh)
        assert sec1.startswith("rmow_") and len(sec1) >= 24
        assert stat.S_IMODE(sec_path.lstat().st_mode) == 0o600
        assert not list(d_fresh.glob("*.tmp"))
        assert remote_mcp.load_or_create_oauth_owner_secret(d_fresh) == sec1
    finally:
        os.umask(old_umask)

    # 2. Valid symlink MUST fail closed without reading or overwriting target
    victim = tmp_path / "rmcp_victim.txt"
    victim.write_text("x" * 40, encoding="ascii")
    d_sym = tmp_path / "rmcp_sym"
    d_sym.mkdir()
    remote_mcp.oauth_owner_secret_path(d_sym).symlink_to(victim)
    with pytest.raises(OSError) as exc_sym:
        remote_mcp.load_or_create_oauth_owner_secret(d_sym)
    assert exc_sym.value.errno in {errno.ELOOP, getattr(errno, "EMLINK", -1)}
    assert victim.read_text(encoding="ascii") == "x" * 40
    assert remote_mcp.oauth_owner_secret_path(d_sym).is_symlink()

    # 3. Dangling symlink MUST fail closed without creating target or overwriting link
    dang_target = tmp_path / "rmcp_never_created.txt"
    d_dang = tmp_path / "rmcp_dang"
    d_dang.mkdir()
    remote_mcp.oauth_owner_secret_path(d_dang).symlink_to(dang_target)
    with pytest.raises(OSError) as exc_dang:
        remote_mcp.load_or_create_oauth_owner_secret(d_dang)
    assert exc_dang.value.errno in {errno.ELOOP, getattr(errno, "EMLINK", -1)}
    assert not dang_target.exists()
    assert remote_mcp.oauth_owner_secret_path(d_dang).is_symlink()

    # 4. POSIX FIFO MUST fail closed immediately (< 1s) without hanging or overwriting
    d_fifo = tmp_path / "rmcp_fifo"
    d_fifo.mkdir()
    fifo_sec = _make_fifo(remote_mcp.oauth_owner_secret_path(d_fifo))
    t0 = time.monotonic()
    with pytest.raises(OSError) as exc_fifo:
        remote_mcp.load_or_create_oauth_owner_secret(d_fifo)
    assert (time.monotonic() - t0) < _FIFO_MAX_SECONDS
    assert exc_fifo.value.errno == errno.EINVAL
    assert stat.S_ISFIFO(fifo_sec.lstat().st_mode)

    # 5. Oversized file MUST fail closed without OOM or overwriting
    d_big = tmp_path / "rmcp_big"
    d_big.mkdir()
    big_sec = remote_mcp.oauth_owner_secret_path(d_big)
    big_sec.write_bytes(b"z" * (remote_mcp._MAX_OWNER_SECRET_BYTES + 64))
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        remote_mcp.load_or_create_oauth_owner_secret(d_big)
    assert big_sec.stat().st_size == remote_mcp._MAX_OWNER_SECRET_BYTES + 64

    # 6. Short regular file (< 24 chars) still regenerates cleanly at mode 0o600
    old_umask2 = os.umask(0o022)
    try:
        d_short = tmp_path / "rmcp_short"
        d_short.mkdir()
        short_path = remote_mcp.oauth_owner_secret_path(d_short)
        short_path.write_text("too_short\n", encoding="ascii")
        rotated = remote_mcp.load_or_create_oauth_owner_secret(d_short)
        assert rotated.startswith("rmow_") and len(rotated) >= 24
        assert stat.S_IMODE(short_path.lstat().st_mode) == 0o600
    finally:
        os.umask(old_umask2)

    # 7. Audit log reader refuses FIFO (< 1s) & symlink without blocking; append refuses symlink & symlinked .1
    d_audit = tmp_path / "rmcp_audit_fifo"
    d_audit.mkdir()
    _make_fifo(remote_mcp.audit_file_path(d_audit))
    t1 = time.monotonic()
    assert remote_mcp.read_remote_audit(d_audit) == []
    assert (time.monotonic() - t1) < _FIFO_MAX_SECONDS

    d_audit_sym = tmp_path / "rmcp_audit_sym"
    d_audit_sym.mkdir()
    audit_victim = tmp_path / "audit_victim.jsonl"
    audit_victim.write_text('{"ts_ms": 1}\n', encoding="utf-8")
    remote_mcp.audit_file_path(d_audit_sym).symlink_to(audit_victim)
    assert remote_mcp.read_remote_audit(d_audit_sym) == []
    with pytest.raises(OSError, match="symlink"):
        remote_mcp.append_remote_audit(
            d_audit_sym,
            grant_id="g1",
            agent_label="bot",
            tool="recall_memory",
            status="ok",
            latency_ms=1.0,
        )

    d_audit_rot = tmp_path / "rmcp_audit_rot"
    d_audit_rot.mkdir()
    audit_path = remote_mcp.audit_file_path(d_audit_rot)
    audit_path.write_text("x" * 2048 + "\n", encoding="utf-8")
    backup_victim = tmp_path / "backup_victim.jsonl"
    backup_victim.write_text("keep-me\n", encoding="utf-8")
    audit_path.with_name(f"{audit_path.name}.1").symlink_to(backup_victim)
    with pytest.raises(OSError, match="symlink"):
        remote_mcp.append_remote_audit(
            d_audit_rot,
            grant_id="g1",
            agent_label="bot",
            tool="recall_memory",
            status="ok",
            latency_ms=1.0,
            max_bytes=1024,
        )
    assert backup_victim.read_text(encoding="utf-8") == "keep-me\n"


# =============================================================================
# 4. wiki_v6.py: compute_file_sha256, safe_write_wiki_card, render_memory_md_v6, lint_wiki_v6
# =============================================================================


def test_wiki_v6_compute_sha256_and_safe_write_reject_hostile_targets(tmp_path: Path) -> None:
    regular = tmp_path / "card.md"
    regular.write_text("hello wiki\n", encoding="utf-8")
    expected = hashlib.sha256(b"hello wiki\n").hexdigest()
    assert wiki_v6.compute_file_sha256(regular) == expected

    # Valid symlink & dangling symlink -> None, and safe_write_wiki_card refuses even force_overwrite=True
    outside = tmp_path / "outside.md"
    outside.write_text("do not overwrite", encoding="utf-8")
    sym = tmp_path / "sym.md"
    sym.symlink_to(outside)
    assert wiki_v6.compute_file_sha256(sym) is None
    res_sym = wiki_v6.safe_write_wiki_card(sym, "new content", force_overwrite=True)
    assert res_sym["written"] is False and res_sym["conflict_preserved"] is True
    assert outside.read_text(encoding="utf-8") == "do not overwrite"

    dangling = tmp_path / "dangling.md"
    dangling.symlink_to(tmp_path / "missing_target.md")
    assert wiki_v6.compute_file_sha256(dangling) is None
    res_dang = wiki_v6.safe_write_wiki_card(dangling, "new content", force_overwrite=True)
    assert res_dang["written"] is False and res_dang["conflict_preserved"] is True
    assert not (tmp_path / "missing_target.md").exists()

    # POSIX FIFO -> None in < 1s, never hangs, safe_write_wiki_card refuses
    fifo = _make_fifo(tmp_path / "fifo.md")
    t0 = time.monotonic()
    assert wiki_v6.compute_file_sha256(fifo) is None
    res_fifo = wiki_v6.safe_write_wiki_card(fifo, "new content", force_overwrite=True)
    assert (time.monotonic() - t0) < _FIFO_MAX_SECONDS
    assert res_fifo["written"] is False and res_fifo["conflict_preserved"] is True
    assert stat.S_ISFIFO(fifo.lstat().st_mode)

    # Oversized file -> None without reading beyond cap
    huge = tmp_path / "huge.md"
    huge.write_bytes(b"h" * (wiki_v6.MAX_WIKI_FILE_BYTES + 64))
    assert wiki_v6.compute_file_sha256(huge) is None
    res_huge = wiki_v6.safe_write_wiki_card(huge, "new content", force_overwrite=True)
    assert res_huge["written"] is False and res_huge["conflict_preserved"] is True
    assert huge.stat().st_size == wiki_v6.MAX_WIKI_FILE_BYTES + 64


def test_wiki_v6_render_and_lint_survive_symlinks_fifo_and_oversized(tmp_path: Path) -> None:
    db_path = tmp_path / "hub.sqlite3"
    ev_id = _seed_mini_wiki_db(db_path)

    wiki_dir = tmp_path / "wiki"
    wiki_dir.mkdir()
    _write_clean_wiki_card(wiki_dir / "feedback_clean.md", ev_id, name="Bounded Rule")

    # Add hostile siblings: symlink, dangling symlink, FIFO, oversized card, symlink _dream_audit.md
    outside = tmp_path / "outside_wiki.md"
    _write_clean_wiki_card(outside, ev_id, name="Outside Leaked Card")
    (wiki_dir / "feedback_sym.md").symlink_to(outside)
    (wiki_dir / "feedback_dangling.md").symlink_to(tmp_path / "no_such_card.md")
    _make_fifo(wiki_dir / "feedback_fifo.md")
    (wiki_dir / "feedback_huge.md").write_bytes(b"x" * (wiki_v6.MAX_WIKI_FILE_BYTES + 64))
    (wiki_dir / "_dream_audit.md").symlink_to(outside)

    # 1. render_memory_md_v6 MUST finish fast (< 1s), skip all hostile files, include only clean card
    t0 = time.monotonic()
    toc = wiki_v6.render_memory_md_v6(wiki_dir)
    assert (time.monotonic() - t0) < _FIFO_MAX_SECONDS
    assert "feedback_clean.md" in toc
    assert "feedback_sym.md" not in toc
    assert "feedback_dangling.md" not in toc
    assert "feedback_fifo.md" not in toc
    assert "feedback_huge.md" not in toc
    assert "_dream_audit.md" not in toc
    assert "Outside Leaked Card" not in toc

    # 2. lint_wiki_v6 MUST finish fast (< 1s) and flag every hostile artifact
    (wiki_dir / "MEMORY.md").write_text(toc, encoding="utf-8")
    t1 = time.monotonic()
    res = wiki_v6.lint_wiki_v6(wiki_dir, db_path)
    assert (time.monotonic() - t1) < _FIFO_MAX_SECONDS
    assert res["ok"] is False
    joined = " | ".join(res["errors"])
    assert "SYMLINK_FORBIDDEN: feedback_sym.md" in joined
    assert "SYMLINK_FORBIDDEN: feedback_dangling.md" in joined
    assert "NON_REGULAR_FILE_FORBIDDEN: feedback_fifo.md" in joined
    assert "FILE_TOO_LARGE: feedback_huge.md" in joined

    # 3. FIFO at MEMORY.md itself MUST fail fast (< 1s) without hanging
    wiki_fifo_mem = tmp_path / "wiki_fifo_mem"
    wiki_fifo_mem.mkdir()
    _write_clean_wiki_card(wiki_fifo_mem / "feedback_clean.md", ev_id)
    _make_fifo(wiki_fifo_mem / "MEMORY.md")
    t2 = time.monotonic()
    res_fm = wiki_v6.lint_wiki_v6(wiki_fifo_mem, db_path)
    assert (time.monotonic() - t2) < _FIFO_MAX_SECONDS
    assert res_fm["ok"] is False
    assert "NON_REGULAR_FILE_FORBIDDEN: MEMORY.md" in res_fm["errors"]

    # 4. Oversized MEMORY.md (> 2 MiB) MUST fail cleanly without OOM
    wiki_big_mem = tmp_path / "wiki_big_mem"
    wiki_big_mem.mkdir()
    _write_clean_wiki_card(wiki_big_mem / "feedback_clean.md", ev_id)
    (wiki_big_mem / "MEMORY.md").write_bytes(b"m" * (wiki_v6.MAX_WIKI_FILE_BYTES + 64))
    res_bm = wiki_v6.lint_wiki_v6(wiki_big_mem, db_path)
    assert res_bm["ok"] is False
    assert any("FILE_TOO_LARGE: MEMORY.md" in e for e in res_bm["errors"])
    assert any("MEMORY_MD_TOO_LARGE" in e for e in res_bm["errors"])


# =============================================================================
# 5. wiki_projection.py: _owned & withdraw_projections
# =============================================================================


def test_wiki_projection_owned_and_withdraw_hardened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ev_id = "ev_01W4GAAAAAAAAAAAAAAAAAAAAA"
    ev_keep = "ev_01W4GBBBBBBBBBBBBBBBBBBBBB"

    # 1. _owned direct checks against symlink, dangling symlink, symlinked skills/, FIFO, oversized
    root = tmp_path / "owned_check"
    root.mkdir()
    good_card = root / "feedback_good.md"
    good_text = _write_clean_wiki_card(good_card, ev_id)
    good_sha = hashlib.sha256(good_text.encode("utf-8")).hexdigest()
    assert wiki_projection._owned(root, "feedback_good.md", good_sha) is True

    outside = tmp_path / "outside_owned.md"
    outside.write_text(good_text, encoding="utf-8")
    (root / "feedback_sym.md").symlink_to(outside)
    assert wiki_projection._owned(root, "feedback_sym.md", good_sha) is False

    (root / "feedback_dangling.md").symlink_to(tmp_path / "missing_owned.md")
    assert wiki_projection._owned(root, "feedback_dangling.md", good_sha) is False

    outside_skills = tmp_path / "outside_skills"
    outside_skills.mkdir()
    skill_text = f"# Skill\n\n{wiki_projection.SKILL_MARKER}\n"
    (outside_skills / "test.md").write_text(skill_text, encoding="utf-8")
    (root / "skills").symlink_to(outside_skills)
    assert (
        wiki_projection._owned(
            root, "skills/test.md", hashlib.sha256(skill_text.encode("utf-8")).hexdigest()
        )
        is False
    )

    _make_fifo(root / "feedback_fifo.md")
    t0 = time.monotonic()
    assert wiki_projection._owned(root, "feedback_fifo.md", good_sha) is False
    assert (time.monotonic() - t0) < _FIFO_MAX_SECONDS

    huge_bytes = b"x" * (wiki_v6.MAX_WIKI_FILE_BYTES + 64)
    (root / "feedback_huge.md").write_bytes(huge_bytes)
    assert (
        wiki_projection._owned(
            root, "feedback_huge.md", hashlib.sha256(huge_bytes).hexdigest()
        )
        is False
    )

    # 2. withdraw_projections with FIFO / symlink / oversized .raw-memory-sources.json MUST fail closed (< 1s)
    for case in ("fifo_manifest", "symlink_manifest", "dangling_manifest", "oversized_manifest"):
        md_root = tmp_path / f"md_{case}"
        w = md_root / "wiki"
        w.mkdir(parents=True)
        card = w / "feedback_keep.md"
        _write_clean_wiki_card(card, ev_id)
        manifest = w / wiki_projection._MANIFEST
        if case == "fifo_manifest":
            _make_fifo(manifest)
        elif case == "symlink_manifest":
            ext = tmp_path / f"ext_{case}.json"
            ext.write_text("{}", encoding="utf-8")
            manifest.symlink_to(ext)
        elif case == "dangling_manifest":
            manifest.symlink_to(tmp_path / "missing_manifest.json")
        else:
            monkeypatch.setattr(wiki_projection, "_MAX_MANIFEST_BYTES", 256)
            manifest.write_bytes(b"{" + b" " * 512 + b"}")

        t_case = time.monotonic()
        wiki_projection.withdraw_projections(md_root, {ev_id})
        assert (time.monotonic() - t_case) < _FIFO_MAX_SECONDS
        assert card.is_file()  # Preserved!
        if case == "oversized_manifest":
            monkeypatch.undo()

    # 3. withdraw_projections with FIFO card + oversized hand-edited MEMORY.md + legitimate card
    md_mixed = tmp_path / "md_mixed"
    w_mixed = md_mixed / "wiki"
    w_mixed.mkdir(parents=True)
    real_card = w_mixed / "feedback_drop.md"
    real_text = _write_clean_wiki_card(real_card, ev_id, name="Drop Me")
    keep_card = w_mixed / "feedback_stay.md"
    keep_text = _write_clean_wiki_card(keep_card, ev_keep, name="Stay")
    fifo_card = _make_fifo(w_mixed / "feedback_fifo.md")
    oversized_mem = b"# Hand-edited giant MEMORY\n" + b"a" * (wiki_v6.MAX_WIKI_FILE_BYTES + 64)
    (w_mixed / "MEMORY.md").write_bytes(oversized_mem)

    manifest_doc = {
        "format": wiki_projection._FORMAT,
        "index": "0" * 64,
        "files": {
            "feedback_drop.md": {
                "sha256": hashlib.sha256(real_text.encode("utf-8")).hexdigest(),
                "sources": [ev_id],
            },
            "feedback_fifo.md": {
                "sha256": "1" * 64,
                "sources": [ev_id],
            },
            "feedback_stay.md": {
                "sha256": hashlib.sha256(keep_text.encode("utf-8")).hexdigest(),
                "sources": [ev_keep],
            },
        },
    }
    (w_mixed / wiki_projection._MANIFEST).write_text(json.dumps(manifest_doc), encoding="utf-8")

    t_mix = time.monotonic()
    wiki_projection.withdraw_projections(md_mixed, {ev_id})
    assert (time.monotonic() - t_mix) < _FIFO_MAX_SECONDS
    assert not real_card.exists()  # Legitimate generated card withdrawn
    assert keep_card.is_file()  # Unrelated card preserved
    assert stat.S_ISFIFO(fifo_card.lstat().st_mode)  # FIFO never touched/hung
    assert (w_mixed / "MEMORY.md").stat().st_size == len(oversized_mem)  # Oversized owner MEMORY.md preserved

    # 4. withdraw_projections when MEMORY.md itself is a FIFO -> completes < 1s without hanging
    md_fifo_idx = tmp_path / "md_fifo_idx"
    w_fi = md_fifo_idx / "wiki"
    w_fi.mkdir(parents=True)
    drop2 = w_fi / "feedback_drop2.md"
    drop2_text = _write_clean_wiki_card(drop2, ev_id, name="Drop Two")
    fifo_idx = _make_fifo(w_fi / "MEMORY.md")
    (w_fi / wiki_projection._MANIFEST).write_text(
        json.dumps(
            {
                "format": wiki_projection._FORMAT,
                "index": "0" * 64,
                "files": {
                    "feedback_drop2.md": {
                        "sha256": hashlib.sha256(drop2_text.encode("utf-8")).hexdigest(),
                        "sources": [ev_id],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    t_fi = time.monotonic()
    wiki_projection.withdraw_projections(md_fifo_idx, {ev_id})
    assert (time.monotonic() - t_fi) < _FIFO_MAX_SECONDS
    assert not drop2.exists()
    assert stat.S_ISFIFO(fifo_idx.lstat().st_mode)
