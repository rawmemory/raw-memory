"""Wave 4E-4 (P1-3) regression tests: Zstd decompression bounds, O_NOFOLLOW/FIFO guards & 0o600 atomic IO.

Covers:
  1. `context_collectors.ai_chat.parsers`:
     - `_load_json_or_jsonl` chunked bounded zstd decompression (+1 sentinel), symlink/FIFO refusal
     - `parse_gemini_session_file` bounded `O_NOFOLLOW | O_NONBLOCK` reads for session & `.project_root`
     - `parse_codex_file` & `parse_export_file` (claude/deepseek/antigravity) bounded zstd & `O_NOFOLLOW`
     - `_cursor_workspace_map` symlink/FIFO/size-cap refusal
  2. `context_collectors.capture_conversations`:
     - `_batches` / `_others` (`gemini_cli`) `O_NOFOLLOW | O_NONBLOCK`, `S_ISREG`, byte cap & size-drift detection
  3. `context_eval.workbench_md_memory`:
     - `/api/v2/md-memory/index` and `/api/v2/md-memory/card` bounded `O_NOFOLLOW` reads (symlink/FIFO/oversize)
     - `/api/v2/md-memory/reveal` symlink/parent-symlink/FIFO rejection & hardened `Popen` (`--`, `DEVNULL`, `close_fds`)
  4. `context_eval.workbench_feed_diffs`:
     - `_save_review_state` atomic `0o600` creation (zero `0o644` race window) & symlink/FIFO refusal
     - `_load_review_state` `O_NOFOLLOW | O_NONBLOCK` + byte cap fail-closed behavior
"""

from __future__ import annotations

import errno
import io
import json
import os
import shutil
import stat
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from context_collectors import capture_conversations as conv_cmp
from context_collectors.ai_chat import parsers
from context_eval import workbench_feed_diffs, workbench_md_memory
from context_eval.workbench import create_workbench_app
from context_hub.md_memory import MAX_MARKDOWN_CARD_BYTES, MarkdownMemoryStore
from context_hub.md_memory_bridge import memory_root_dir
from context_hub.store import HubStore


def _compress_zstd(raw: bytes, dest: Path) -> Path:
    """Compress `raw` into `dest` using system `zstd` CLI."""
    proc = subprocess.run(
        ["zstd", "-q", "-f", "-o", str(dest)],
        input=raw,
        capture_output=True,
        check=True,
    )
    assert proc.returncode == 0
    return dest


def _sample_gemini_session(text: str = "Hello Gemini safe read") -> dict[str, Any]:
    return {
        "sessionId": "gem-sess-wave4e",
        "messages": [
            {
                "id": "m1",
                "type": "user",
                "timestamp": "2026-12-26T10:00:00Z",
                "content": text,
            },
            {
                "id": "m2",
                "type": "gemini",
                "timestamp": "2026-12-26T10:00:05Z",
                "content": "Safe bounded reply.",
            },
        ],
    }


# ---------------------------------------------------------------------------
# 1. ai_chat/parsers.py — Zstd bomb, symlink, FIFO & byte-cap guards
# ---------------------------------------------------------------------------


def test_load_json_or_jsonl_bounds_zstd_bomb_and_exact_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A. Synthetic unbounded stream proves chunked reads stop right at cap + 1 and close the stream.
    fake_zst = tmp_path / "synthetic_bomb.jsonl.zst"
    fake_zst.write_bytes(b"placeholder")
    reads_seen: list[int] = []
    closed = {"value": False}

    class _InfiniteBombStream:
        def read(self, size: int = -1) -> bytes:
            assert size > 0, "Must never issue unbounded fh.read() on zstd stream"
            reads_seen.append(size)
            return b"A" * size

        def close(self) -> None:
            closed["value"] = True

    @contextmanager
    def _fake_open(_path: Path, **_kw: Any):
        yield _InfiniteBombStream()

    monkeypatch.setattr(parsers, "open_maybe_zstd", _fake_open)
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        parsers._load_json_or_jsonl(fake_zst, max_bytes=1024)
    assert closed["value"] is True
    assert sum(reads_seen) == 1025  # exact cap + 1 sentinel, never unbounded!
    monkeypatch.undo()

    # B. Real zstd CLI zip-bomb test (highly compressible payload expands past cap).
    if shutil.which("zstd"):
        bomb_payload = (b'{"msg":"' + b"x" * 1000 + b'"}\n') * 3000  # ~3 MiB uncompressed
        bomb_zst = _compress_zstd(bomb_payload, tmp_path / "real_bomb.jsonl.zst")
        assert bomb_zst.stat().st_size < 10_000  # tiny compressed bomb (< 10 KiB)
        with pytest.raises(ValueError, match="exceeds maximum allowed size"):
            parsers._load_json_or_jsonl(bomb_zst, max_bytes=4096)

        # Exact boundary == cap succeeds; cap + 1 fails closed.
        valid_payload = json.dumps({"ok": True, "pad": "z" * 120}).encode("utf-8")
        exact_zst = _compress_zstd(valid_payload, tmp_path / "exact.json.zst")
        parsed = parsers._load_json_or_jsonl(exact_zst, max_bytes=len(valid_payload))
        assert parsed == {"ok": True, "pad": "z" * 120}
        with pytest.raises(ValueError, match="exceeds maximum allowed size"):
            parsers._load_json_or_jsonl(exact_zst, max_bytes=len(valid_payload) - 1)


def test_load_json_or_jsonl_refuses_symlinks_fifos_dirs_and_oversized_plain(tmp_path: Path) -> None:
    real_file = tmp_path / "real.json"
    real_payload = json.dumps({"ok": "regular"}).encode("utf-8")
    real_file.write_bytes(real_payload)

    assert parsers._load_json_or_jsonl(real_file, max_bytes=len(real_payload)) == {"ok": "regular"}
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        parsers._load_json_or_jsonl(real_file, max_bytes=len(real_payload) - 1)

    sym = tmp_path / "link.json"
    sym.symlink_to(real_file)
    with pytest.raises(OSError) as sym_exc:
        parsers._load_json_or_jsonl(sym)
    assert sym_exc.value.errno == errno.ELOOP

    sub_dir = tmp_path / "subdir.json"
    sub_dir.mkdir()
    with pytest.raises(OSError) as dir_exc:
        parsers._load_json_or_jsonl(sub_dir)
    assert dir_exc.value.errno == errno.EINVAL

    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "hang.json"
        os.mkfifo(fifo)
        with pytest.raises(OSError) as fifo_exc:
            parsers._load_json_or_jsonl(fifo)
        assert fifo_exc.value.errno == errno.EINVAL


def test_parse_gemini_session_file_enforces_nofollow_nonblock_and_byte_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj_dir = tmp_path / "gem_proj"
    chats_dir = proj_dir / "chats"
    chats_dir.mkdir(parents=True)

    session_file = chats_dir / "session-1.json"
    session_bytes = json.dumps(_sample_gemini_session()).encode("utf-8")
    session_file.write_bytes(session_bytes)

    marker = proj_dir / ".project_root"
    marker.write_text("/Users/example/work/my-app\n", encoding="utf-8")

    # 1. Valid regular session + .project_root
    events, ids = parsers.parse_gemini_session_file(session_file, max_bytes=len(session_bytes))
    assert len(events) == 2 and len(ids) == 2
    assert events[0].context.get("cwd") == "/Users/example/work/my-app"

    # 2. Oversized session file rejected (+1 sentinel)
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        parsers.parse_gemini_session_file(session_file, max_bytes=len(session_bytes) - 1)

    # 3. Symlinked session file refused
    sym_session = chats_dir / "session-sym.json"
    sym_session.symlink_to(session_file)
    with pytest.raises(OSError) as sym_exc:
        parsers.parse_gemini_session_file(sym_session)
    assert sym_exc.value.errno == errno.ELOOP

    # 4. FIFO session file refused without hanging
    if hasattr(os, "mkfifo"):
        fifo_session = chats_dir / "session-fifo.json"
        os.mkfifo(fifo_session)
        with pytest.raises(OSError) as fifo_exc:
            parsers.parse_gemini_session_file(fifo_session)
        assert fifo_exc.value.errno == errno.EINVAL

    # 5. Symlinked, FIFO, and oversized .project_root markers are ignored safely
    outside_secret = tmp_path / "outside_root.txt"
    outside_secret.write_text("/Users/secret/leaked-path\n", encoding="utf-8")
    marker.unlink()
    marker.symlink_to(outside_secret)
    events_sym_marker, _ = parsers.parse_gemini_session_file(session_file)
    assert events_sym_marker[0].context.get("cwd") is None

    marker.unlink()
    if hasattr(os, "mkfifo"):
        os.mkfifo(marker)
        events_fifo_marker, _ = parsers.parse_gemini_session_file(session_file)
        assert events_fifo_marker[0].context.get("cwd") is None
        marker.unlink()

    monkeypatch.setattr(parsers, "MAX_MARKER_FILE_BYTES", 32)
    marker.write_text("/Users/example/" + "a" * 64 + "\n", encoding="utf-8")
    events_big_marker, _ = parsers.parse_gemini_session_file(session_file)
    assert events_big_marker[0].context.get("cwd") is None


def test_parse_codex_export_and_cursor_workspace_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uid = "11111111-2222-3333-4444-555555555555"
    codex_file = tmp_path / f"rollout-2026-12-26-{uid}.jsonl"
    good_lines = (
        json.dumps({"type": "session_meta", "payload": {"id": uid, "cwd": "/tmp/app"}})
        + "\n"
        + json.dumps(
            {
                "type": "response_item",
                "timestamp": "2026-12-26T10:00:00Z",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Hello bounded codex"}],
                },
            }
        )
        + "\n"
    )
    codex_file.write_text(good_lines, encoding="utf-8")

    # 1. parse_codex_file refuses symlinks & FIFOs
    sym_codex = tmp_path / f"rollout-2026-12-26-{uid}-sym.jsonl"
    sym_codex.symlink_to(codex_file)
    with pytest.raises(OSError) as sym_exc:
        parsers.parse_codex_file(sym_codex)
    assert sym_exc.value.errno == errno.ELOOP

    if hasattr(os, "mkfifo"):
        fifo_codex = tmp_path / f"rollout-2026-12-26-{uid}-fifo.jsonl"
        os.mkfifo(fifo_codex)
        with pytest.raises(OSError) as fifo_exc:
            parsers.parse_codex_file(fifo_codex)
        assert fifo_exc.value.errno == errno.EINVAL

    # 2. parse_codex_file skips oversized plain line safely without OOM while parsing neighbors
    oversized_codex = tmp_path / f"rollout-2026-12-26-{uid}-bigline.jsonl"
    oversized_codex.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": uid}})
        + "\n"
        + ('{"huge":"' + "B" * 2048 + '"}\n')
        + json.dumps(
            {
                "type": "response_item",
                "timestamp": "2026-12-26T10:00:01Z",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "After huge line"}],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    with monkeypatch.context() as mp:
        mp.setattr(parsers, "MAX_CODEX_LINE_BYTES", 512)
        state_out: dict[str, Any] = {}
        evs = parsers.parse_codex_file(oversized_codex, state_out=state_out)
        assert len(evs) == 1
        assert "After huge line" in evs[0].content["text"]
        assert state_out["malformed"] == 1

    # 3. parse_codex_file compressed .zst bomb fails closed
    if shutil.which("zstd"):
        zst_bomb = _compress_zstd(
            (b'{"type":"event_msg","payload":{"x":"' + b"Q" * 512 + b'"}}\n') * 200,
            tmp_path / f"rollout-2026-12-26-{uid}.jsonl.zst",
        )
        with monkeypatch.context() as mp:
            mp.setattr(parsers, "MAX_CODEX_DECOMPRESSED_BYTES", 2048)
            with pytest.raises(ValueError, match="exceeds maximum allowed size"):
                parsers.parse_codex_file(zst_bomb)

    # 4. parse_export_file for claude / deepseek / antigravity rejects zstd bombs & symlinks
    claude_plain = tmp_path / "claude_export.jsonl"
    claude_plain.write_text(
        json.dumps({"type": "user", "sessionId": "s1", "message": {"role": "user", "content": "hi"}})
        + "\n",
        encoding="utf-8",
    )
    claude_sym = tmp_path / "claude_link.jsonl"
    claude_sym.symlink_to(claude_plain)
    for src in ("claude", "deepseek", "antigravity"):
        with pytest.raises(OSError):
            parsers.parse_export_file(claude_sym, src)

    if shutil.which("zstd"):
        claude_bomb = _compress_zstd(
            (b'{"type":"user","sessionId":"s1","message":{"content":"' + b"X" * 500 + b'"}}\n') * 50,
            tmp_path / "claude_bomb.jsonl.zst",
        )
        with monkeypatch.context() as mp:
            mp.setattr(parsers, "MAX_JSON_OR_JSONL_BYTES", 1024)
            for src in ("claude", "deepseek", "antigravity"):
                with pytest.raises(ValueError, match="exceeds maximum allowed size"):
                    parsers.parse_export_file(claude_bomb, src)

    # 5. _cursor_workspace_map skips symlinked/FIFO/oversized workspace.json safely
    ws_root = tmp_path / "workspaceStorage"
    ws_sym = ws_root / "ws_sym"
    ws_sym.mkdir(parents=True)
    (ws_sym / "state.vscdb").write_bytes(b"")
    outside_ws = tmp_path / "outside_ws.json"
    outside_ws.write_text(json.dumps({"folder": "file:///secret"}), encoding="utf-8")
    (ws_sym / "workspace.json").symlink_to(outside_ws)

    ws_big = ws_root / "ws_big"
    ws_big.mkdir(parents=True)
    (ws_big / "state.vscdb").write_bytes(b"")
    (ws_big / "workspace.json").write_text(
        json.dumps({"folder": "file:///" + "x" * 128}), encoding="utf-8"
    )
    if hasattr(os, "mkfifo"):
        ws_fifo = ws_root / "ws_fifo"
        ws_fifo.mkdir(parents=True)
        (ws_fifo / "state.vscdb").write_bytes(b"")
        os.mkfifo(ws_fifo / "workspace.json")

    with monkeypatch.context() as mp:
        mp.setattr(parsers, "MAX_MARKER_FILE_BYTES", 32)
        assert parsers._cursor_workspace_map(ws_root) == {}


# ---------------------------------------------------------------------------
# 2. capture_conversations.py — gemini_cli bounded O_NOFOLLOW + size drift
# ---------------------------------------------------------------------------


def test_capture_conversations_gemini_cli_guards_symlink_fifo_oversize_and_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "hub"
    root.mkdir()
    gem_file = tmp_path / "session-1.json"
    raw = json.dumps(_sample_gemini_session("Captured safely")).encode("utf-8")
    gem_file.write_bytes(raw)
    st = gem_file.lstat()

    # 1. Valid regular file with matching size yields turns
    batches = list(conv_cmp._batches(root, "gemini_cli", (st.st_mtime_ns, st.st_ino, st.st_size, gem_file)))
    assert len(batches) == 1
    assert len(batches[0][0]) == 2

    # 2. Size drift between enrollment and read raises FileNotFoundError (-> changed_during_read)
    with pytest.raises(FileNotFoundError):
        list(conv_cmp._batches(root, "gemini_cli", (st.st_mtime_ns, st.st_ino, st.st_size + 1, gem_file)))

    # 3. Symlink refused atomically via O_NOFOLLOW
    sym = tmp_path / "session-sym.json"
    sym.symlink_to(gem_file)
    with pytest.raises(OSError) as sym_exc:
        list(conv_cmp._batches(root, "gemini_cli", (st.st_mtime_ns, st.st_ino, st.st_size, sym)))
    assert sym_exc.value.errno == errno.ELOOP

    # 4. FIFO refused immediately via O_NONBLOCK + S_ISREG
    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "session-fifo.json"
        os.mkfifo(fifo)
        with pytest.raises(OSError) as fifo_exc:
            list(conv_cmp._batches(root, "gemini_cli", (0, 0, 0, fifo)))
        assert fifo_exc.value.errno == errno.EINVAL

    # 5. Oversized file rejected via byte cap
    with monkeypatch.context() as mp:
        mp.setattr(parsers, "MAX_JSON_OR_JSONL_BYTES", len(raw) - 1)
        with pytest.raises(ValueError, match="exceeds maximum allowed size"):
            list(conv_cmp._batches(root, "gemini_cli", (st.st_mtime_ns, st.st_ino, st.st_size, gem_file)))

    # 6. End-to-end `_others` maps oversize to "read_errors" (never leaking exception text)
    with monkeypatch.context() as mp:
        mp.setattr(parsers, "MAX_JSON_OR_JSONL_BYTES", len(raw) - 1)
        results = list(
            conv_cmp._others(
                root,
                [(st.st_mtime_ns, st.st_ino, st.st_size, gem_file)],
                0,
                9_999_999_999_999,
                "gemini_cli",
                "chat-history/gemini",
                {},
            )
        )
        assert results == ["read_errors"]


# ---------------------------------------------------------------------------
# 3. workbench_md_memory.py — Bounded O_NOFOLLOW reads & hardened reveal
# ---------------------------------------------------------------------------


def _setup_md_memory_workbench(tmp_path: Path) -> tuple[TestClient, MarkdownMemoryStore, str]:
    hub_dir = tmp_path / "hub_md"
    HubStore(hub_dir)
    ms = MarkdownMemoryStore(memory_root_dir(hub_dir))
    card = ms.upsert_card(
        title="Safe Markdown Card",
        body="Bounded IO verification body.",
        kind="preference",
        scope="global",
        status="active",
        author="owner",
        reindex=True,
    )
    client = TestClient(create_workbench_app(hub_dir))
    return client, ms, card.rel_path


def test_workbench_md_memory_index_and_card_reject_symlinks_fifos_and_oversize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, ms, rel_path = _setup_md_memory_workbench(tmp_path)
    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("OUTSIDE_SECRET_DO_NOT_LEAK\n", encoding="utf-8")

    # 1. Symlinked MEMORY.md is never read; falls back to safe regenerated TOC
    ms.toc_path.unlink()
    ms.toc_path.symlink_to(outside_secret)
    r_idx_sym = client.get("/api/v2/md-memory/index")
    assert r_idx_sym.status_code == 200
    assert "OUTSIDE_SECRET_DO_NOT_LEAK" not in r_idx_sym.json()["memory_md"]

    # 2. FIFO MEMORY.md does not block; falls back to safe regenerated TOC
    ms.toc_path.unlink()
    if hasattr(os, "mkfifo"):
        os.mkfifo(ms.toc_path)
        r_idx_fifo = client.get("/api/v2/md-memory/index")
        assert r_idx_fifo.status_code == 200
        assert "Safe Markdown Card" in r_idx_fifo.json()["memory_md"] or "user/" in r_idx_fifo.json()["memory_md"]
        ms.toc_path.unlink()

    # 3. Oversized MEMORY.md (> MAX_MARKDOWN_CARD_BYTES) is rejected by fstat/bounded read
    ms.toc_path.write_bytes(b"OVERSIZED_TOC_MARKER\n" + b"x" * (MAX_MARKDOWN_CARD_BYTES + 64))
    r_idx_big = client.get("/api/v2/md-memory/index")
    assert r_idx_big.status_code == 200
    assert "OVERSIZED_TOC_MARKER" not in r_idx_big.json()["memory_md"]
    ms.reindex_toc()

    # 4. Normal /api/v2/md-memory/card succeeds
    r_ok = client.get("/api/v2/md-memory/card", params={"path": rel_path})
    assert r_ok.status_code == 200
    assert "Bounded IO verification body." in r_ok.json()["markdown_raw"]

    # 5. Symlinked card file returns 400 and never reads outside file
    card_path = ms.root / rel_path
    orig_card_bytes = card_path.read_bytes()
    card_path.unlink()
    card_path.symlink_to(outside_secret)
    r_card_sym = client.get("/api/v2/md-memory/card", params={"path": rel_path})
    assert r_card_sym.status_code == 400
    assert "OUTSIDE_SECRET_DO_NOT_LEAK" not in r_card_sym.text

    # 6. Oversized card file returns 400
    card_path.unlink()
    card_path.write_bytes(orig_card_bytes + b"\n" + b"Z" * (MAX_MARKDOWN_CARD_BYTES + 64))
    r_card_big = client.get("/api/v2/md-memory/card", params={"path": rel_path})
    assert r_card_big.status_code == 400

    # 7. TOCTOU swap right after get_card() is caught atomically by read_regular_text_bounded
    card_path.write_bytes(orig_card_bytes)
    real_card = ms.get_card(rel_path)
    assert real_card is not None

    def _toctou_get_card(self: MarkdownMemoryStore, _key: str):
        # Simulate attacker swapping regular card file to a symlink right after get_card() returns
        target = self.root / real_card.rel_path
        if not target.is_symlink():
            target.unlink()
            target.symlink_to(outside_secret)
        return real_card

    with monkeypatch.context() as mp:
        mp.setattr(MarkdownMemoryStore, "get_card", _toctou_get_card)
        r_toctou = client.get("/api/v2/md-memory/card", params={"path": rel_path})
        assert r_toctou.status_code == 400
        assert "OUTSIDE_SECRET_DO_NOT_LEAK" not in r_toctou.text


def test_workbench_md_memory_reveal_blocks_symlinks_and_hardens_popen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, ms, rel_path = _setup_md_memory_workbench(tmp_path)
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    outside_file = outside_dir / "leak.md"
    outside_file.write_text("# outside\n", encoding="utf-8")

    popen_calls: list[tuple[list[str], dict[str, Any]]] = []

    def _fake_popen(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
        popen_calls.append((list(cmd), dict(kwargs)))
        return object()

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(workbench_md_memory.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(workbench_md_memory.platform, "system", lambda: "Darwin")

    # 1. Symlinked card leaf -> 400, Popen NOT invoked
    sym_card = ms.root / "user" / "sym_card.md"
    sym_card.symlink_to(outside_file)
    r_sym = client.post("/api/v2/md-memory/reveal", json={"rel_path": "user/sym_card.md", "mode": "finder"})
    assert r_sym.status_code == 400
    assert popen_calls == []

    # 2. Symlinked parent directory inside memory/ -> 400, Popen NOT invoked
    sym_parent = ms.root / "projects" / "linked_proj"
    sym_parent.symlink_to(outside_dir)
    r_parent_sym = client.post(
        "/api/v2/md-memory/reveal", json={"rel_path": "projects/linked_proj/leak.md", "mode": "finder"}
    )
    assert r_parent_sym.status_code == 400
    assert popen_calls == []

    # 3. Symlinked MEMORY.md -> 400, Popen NOT invoked
    toc_backup = ms.toc_path.read_bytes()
    ms.toc_path.unlink()
    ms.toc_path.symlink_to(outside_file)
    r_toc_sym = client.post("/api/v2/md-memory/reveal", json={"rel_path": "MEMORY.md", "mode": "editor"})
    assert r_toc_sym.status_code == 400
    assert popen_calls == []
    ms.toc_path.unlink()
    ms.toc_path.write_bytes(toc_backup)

    # 4. FIFO inside memory/ -> 400, Popen NOT invoked
    if hasattr(os, "mkfifo"):
        fifo_card = ms.root / "user" / "pipe.md"
        os.mkfifo(fifo_card)
        r_fifo = client.post("/api/v2/md-memory/reveal", json={"rel_path": "user/pipe.md", "mode": "finder"})
        assert r_fifo.status_code == 400
        assert popen_calls == []

    # 5. Missing regular file -> 404, Popen NOT invoked
    r_missing = client.post("/api/v2/md-memory/reveal", json={"rel_path": "user/missing.md", "mode": "finder"})
    assert r_missing.status_code == 404
    assert popen_calls == []

    # 6. Valid Darwin finder reveal passes `--`, DEVNULL stdio, and close_fds=True
    r_finder = client.post("/api/v2/md-memory/reveal", json={"rel_path": rel_path, "mode": "finder"})
    assert r_finder.status_code == 200
    assert len(popen_calls) == 1
    cmd, kw = popen_calls[-1]
    assert cmd == ["open", "-R", "--", str((ms.root / rel_path).resolve())]
    assert kw["stdin"] is subprocess.DEVNULL
    assert kw["stdout"] is subprocess.DEVNULL
    assert kw["stderr"] is subprocess.DEVNULL
    assert kw["close_fds"] is True

    # 7. Valid Darwin editor reveal passes `open -- <target>`
    r_editor = client.post("/api/v2/md-memory/reveal", json={"rel_path": rel_path, "mode": "editor"})
    assert r_editor.status_code == 200
    cmd_ed, kw_ed = popen_calls[-1]
    assert cmd_ed == ["open", "--", str((ms.root / rel_path).resolve())]
    assert kw_ed["close_fds"] is True

    # 8. Valid Darwin root reveal passes `open -- <root>`
    r_root = client.post("/api/v2/md-memory/reveal", json={"mode": "finder"})
    assert r_root.status_code == 200
    cmd_root, _ = popen_calls[-1]
    assert cmd_root == ["open", "--", str(ms.root.resolve())]

    # 9. Linux reveal passes xdg-open with DEVNULL stdio and close_fds=True
    monkeypatch.setattr(workbench_md_memory.platform, "system", lambda: "Linux")
    r_linux = client.post("/api/v2/md-memory/reveal", json={"rel_path": rel_path, "mode": "finder"})
    assert r_linux.status_code == 200
    cmd_lx, kw_lx = popen_calls[-1]
    assert cmd_lx == ["xdg-open", str((ms.root / rel_path).resolve().parent)]
    assert kw_lx["stdin"] is subprocess.DEVNULL
    assert kw_lx["stdout"] is subprocess.DEVNULL
    assert kw_lx["stderr"] is subprocess.DEVNULL
    assert kw_lx["close_fds"] is True


# ---------------------------------------------------------------------------
# 4. workbench_feed_diffs.py — Atomic 0o600 write & bounded O_NOFOLLOW read
# ---------------------------------------------------------------------------


def test_workbench_feed_diffs_atomic_0600_no_0644_race_and_bounded_nofollow_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_dir = tmp_path / "hub_diffs"
    store = HubStore(hub_dir)
    state_path = workbench_feed_diffs._review_state_path(store)

    # 1. Temp file MUST already be 0o600 at creation (before os.chmod / os.replace), even under umask 0o022
    observed_tmp_modes: list[int] = []
    real_chmod = os.chmod

    def _spy_chmod(p: Any, mode: int, *args: Any, **kwargs: Any) -> None:
        if Path(p).parent == hub_dir and Path(p).name.startswith(".today_review_state.json."):
            observed_tmp_modes.append(stat.S_IMODE(os.lstat(p).st_mode))
        return real_chmod(p, mode, *args, **kwargs)

    old_umask = os.umask(0o022)
    try:
        with monkeypatch.context() as mp:
            mp.setattr(os, "chmod", _spy_chmod)
            saved = workbench_feed_diffs._save_review_state(
                store,
                acknowledged_through_ms=1_766_000_000_000,
                acknowledged_ids=["diff_1", "diff_2"],
            )
    finally:
        os.umask(old_umask)

    assert saved["acknowledged_ids"] == ["diff_1", "diff_2"]
    assert observed_tmp_modes == [0o600], f"Expected atomic 0o600 creation (no 0o644 race), saw {observed_tmp_modes}"
    assert stat.S_IMODE(state_path.lstat().st_mode) == 0o600
    assert workbench_feed_diffs._load_review_state(store) == saved

    # 2. _load_review_state refuses symlinks, FIFOs, and oversized payloads cleanly
    outside_json = tmp_path / "outside_state.json"
    outside_json.write_text(
        json.dumps({"acknowledged_through_ms": 999, "acknowledged_ids": ["leaked"]}),
        encoding="utf-8",
    )
    state_path.unlink()
    state_path.symlink_to(outside_json)
    assert workbench_feed_diffs._load_review_state(store) == {
        "acknowledged_through_ms": 0,
        "acknowledged_ids": [],
    }

    # 3. _save_review_state & POST /api/v1/feed/memory-diffs/ack refuse symlink target (400, target untouched)
    with pytest.raises(OSError) as save_sym_exc:
        workbench_feed_diffs._save_review_state(
            store, acknowledged_through_ms=123, acknowledged_ids=["x"]
        )
    assert save_sym_exc.value.errno == errno.ELOOP
    assert "leaked" in outside_json.read_text(encoding="utf-8")

    client = TestClient(create_workbench_app(hub_dir))
    r_ack_sym = client.post("/api/v1/feed/memory-diffs/ack", json={"ids": ["d1"]})
    assert r_ack_sym.status_code == 400
    assert "leaked" in outside_json.read_text(encoding="utf-8")

    # 4. FIFO at today_review_state.json does not hang load or overwrite via save
    state_path.unlink()
    if hasattr(os, "mkfifo"):
        os.mkfifo(state_path)
        assert workbench_feed_diffs._load_review_state(store) == {
            "acknowledged_through_ms": 0,
            "acknowledged_ids": [],
        }
        r_ack_fifo = client.post("/api/v1/feed/memory-diffs/ack", json={"ids": ["d1"]})
        assert r_ack_fifo.status_code == 400
        state_path.unlink()

    # 5. Oversized review state fails closed without OOM
    with monkeypatch.context() as mp:
        mp.setattr(workbench_feed_diffs, "_MAX_REVIEW_STATE_BYTES", 64)
        state_path.write_text(
            json.dumps({"acknowledged_through_ms": 42, "acknowledged_ids": ["id_" + "a" * 128]}),
            encoding="utf-8",
        )
        assert workbench_feed_diffs._load_review_state(store) == {
            "acknowledged_through_ms": 0,
            "acknowledged_ids": [],
        }

    # 6. Static check: workbench_feed_diffs no longer uses insecure tmp_path.open("w")
    src = Path(workbench_feed_diffs.__file__).read_text(encoding="utf-8")
    assert 'tmp_path.open("w"' not in src
    assert "atomic_write_json" in src


def test_iter_lines_bounded_handles_exact_line_and_total_boundaries() -> None:
    # Exact total == max_bytes and exact line == max_line_bytes passes
    stream_ok = io.BytesIO(b"1234\n6789\n")
    lines = list(parsers._iter_lines_bounded(stream_ok, max_bytes=10, max_line_bytes=5, label="ok"))
    assert lines == [b"1234\n", b"6789\n"]

    # Total == max_bytes + 1 fails closed
    stream_over_total = io.BytesIO(b"1234\n67890\n")
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        list(parsers._iter_lines_bounded(stream_over_total, max_bytes=10, max_line_bytes=10, label="over_total"))

    # Single line == max_line_bytes + 1 fails closed
    stream_over_line = io.BytesIO(b"12345\n")
    with pytest.raises(ValueError, match="Line exceeds maximum allowed size"):
        list(parsers._iter_lines_bounded(stream_over_line, max_bytes=100, max_line_bytes=5, label="over_line"))
