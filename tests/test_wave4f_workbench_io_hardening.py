"""Wave 4F-4 Workbench I/O Permission & Symlink/FIFO Hardening Regression Suite (#865).

Covers:
  1. `workbench_memory_atlas.py`:
     - `read_adjudication_records_safe` & `_load_adjudications`: `O_RDONLY | O_NOFOLLOW | O_NONBLOCK`,
       `fstat(S_ISREG)`, symlinked `eval/` & leaf refusal, FIFO non-blocking refusal, and hard byte cap.
     - `append_adjudication_record_safe`, `_clear_dismiss_adjudication_if_needed`, and
       `POST /api/memory/{id}/wake`: `O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC`,
       `0o600` creation under `os.umask(0o022)`, `0o700` `eval/` dir, atomic `os.fchmod(fd, 0o600)`
       tightening of legacy `0o644` files, symlink/FIFO/dir refusal, and `flock` concurrency safety.
  2. `workbench_channels_vault.py`:
     - `POST /api/channels/chat/upload` & `_atomic_write_bytes_private`: unpredictable `mkstemp`
       (`0o600`) + `fsync` + `os.replace` under `os.umask(0o022)`, `0o700` inbox dirs, atomic
       tightening of legacy `0o644` files, and symlink/FIFO/dir target & parent refusal.
     - Timeline adjudications (`GET /api/timeline/memory`, `POST /api/timeline/memory/feedback`):
       shared `O_NOFOLLOW`/`0o600`/`fchmod`/`S_ISREG` read & append path, zero dir creation on read,
       and HTTP 400 fail-closed refusal on symlink/FIFO targets.
     - Sibling Workbench I/O sites: `POST /api/channels/voice/upload`, `_read_remote_mcp_pulse`,
       `_read_tail_lines_bounded` (diagnostics tail scrubber), and `POST /api/feedback/history`.
     - Static AST guard ensuring no unguarded `.open("a")`, `.write_bytes(`, or `.read_text(`
       regressions return to either hardened Workbench module.
"""

from __future__ import annotations

import ast
import base64
import contextlib
import hashlib
import json
import os
import stat
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from context_eval import workbench_channels_vault as channels
from context_eval.workbench import create_workbench_app
from context_eval.workbench_channels_vault import (
    _MAX_REMOTE_MCP_JSON_BYTES,
    _atomic_write_bytes_private,
    _read_tail_lines_bounded,
)
from context_eval.workbench_memory_atlas import (
    _MAX_ADJUDICATIONS_BYTES,
    _clear_dismiss_adjudication_if_needed,
    _load_adjudications,
    append_adjudication_record_safe,
    read_adjudication_records_safe,
)
from context_hub.models import MemoryCurationIn, Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore

_REPO_ROOT = Path(__file__).resolve().parents[1]
_ATLAS_PY = _REPO_ROOT / "packages" / "eval" / "src" / "context_eval" / "workbench_memory_atlas.py"
_CHANNELS_PY = _REPO_ROOT / "packages" / "eval" / "src" / "context_eval" / "workbench_channels_vault.py"


def _lmode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


@contextlib.contextmanager
def _umask(mask: int) -> Iterator[None]:
    prev = os.umask(mask)
    try:
        yield
    finally:
        os.umask(prev)


def _make_fifo(path: Path) -> Path:
    if not hasattr(os, "mkfifo"):
        pytest.skip("FIFO tests require POSIX os.mkfifo")
    path.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(path)
    return path


def _seed_memory(hub_dir: Path) -> tuple[HubStore, str]:
    store = HubStore(hub_dir)
    ts = now_ms()
    ev = RawEventIn(
        source="ai_chat",
        kind="message",
        t_start=ts,
        actor="user",
        project="proj-io",
        content={"text": "Use 0o600 permissions for local adjudication logs."},
        provenance=Provenance(connector="test", source_id="io-ev-1"),
        privacy=Privacy(tier="shareable", locked=False),
    )
    ev_id = str(store.ingest_event(ev)["event"]["id"])
    m = store.save_manual_memory(
        MemoryCurationIn(
            kind="preference",
            title="Private adjudication log mode",
            body="Always keep human adjudication files 0o600 owner-only.",
            project="proj-io",
            evidence_ids=[ev_id],
        )
    )
    return store, str(m["id"])


# ---------------------------------------------------------------------------
# 1. workbench_memory_atlas.py: bounded O_NOFOLLOW | O_NONBLOCK read hardening
# ---------------------------------------------------------------------------


def test_load_adjudications_refuses_symlinks_fifos_dirs_and_oversized_files(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    hub_dir.mkdir()

    # Absent file -> empty dict AND must NOT create eval/ directory on read
    assert _load_adjudications(hub_dir) == {}
    assert not (hub_dir / "eval").exists()

    # Normal file with valid + malformed + non-dict lines
    eval_dir = hub_dir / "eval"
    eval_dir.mkdir(mode=0o700)
    adj_path = eval_dir / "human_adjudications.jsonl"
    adj_path.write_text(
        "\n"
        + "{corrupt-json\n"
        + '["not-a-dict"]\n'
        + json.dumps(
            {
                "target_kind": "memory",
                "target_id": "m1",
                "verdict": "accurate",
                "note": "looks good",
                "recorded_at_ms": 123,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    loaded = _load_adjudications(hub_dir)
    assert loaded["memory:m1"]["verdict"] == "accurate"
    assert loaded["memory:m1"]["note"] == "looks good"

    # Symlink leaf pointing to existing secret file -> refused (empty)
    secret = tmp_path / "secret.jsonl"
    secret.write_text(
        json.dumps({"target_kind": "memory", "target_id": "leak", "verdict": "accurate"}) + "\n",
        encoding="utf-8",
    )
    adj_path.unlink()
    adj_path.symlink_to(secret)
    assert _load_adjudications(hub_dir) == {}
    assert read_adjudication_records_safe(hub_dir) == []

    # Dangling symlink leaf -> refused (empty)
    adj_path.unlink()
    adj_path.symlink_to(tmp_path / "nonexistent.jsonl")
    assert _load_adjudications(hub_dir) == {}
    adj_path.unlink()

    # POSIX FIFO leaf -> refused immediately without hanging (O_NONBLOCK + S_ISREG)
    _make_fifo(adj_path)
    t0 = time.monotonic()
    assert _load_adjudications(hub_dir) == {}
    assert (time.monotonic() - t0) < 1.0
    adj_path.unlink()

    # Directory at target path -> refused safely
    adj_path.mkdir()
    assert _load_adjudications(hub_dir) == {}
    adj_path.rmdir()

    # Oversized file (explicit small cap + real >4 MiB default cap) -> refused safely
    adj_path.write_text(
        json.dumps({"target_kind": "memory", "target_id": "m2", "verdict": "accurate", "note": "x" * 300})
        + "\n",
        encoding="utf-8",
    )
    assert _load_adjudications(hub_dir, max_bytes=128) == {}

    big_line = (
        json.dumps({"target_kind": "memory", "target_id": "big", "verdict": "accurate", "note": "a" * 1000})
        + "\n"
    ).encode("utf-8")
    repeats = (_MAX_ADJUDICATIONS_BYTES // len(big_line)) + 2
    adj_path.write_bytes(big_line * repeats)
    assert adj_path.stat().st_size > _MAX_ADJUDICATIONS_BYTES
    assert _load_adjudications(hub_dir) == {}
    adj_path.unlink()

    # Symlinked eval/ directory -> refused (O_DIRECTORY | O_NOFOLLOW)
    outside_eval = tmp_path / "outside_eval"
    outside_eval.mkdir()
    (outside_eval / "human_adjudications.jsonl").write_text(
        json.dumps({"target_kind": "memory", "target_id": "escape", "verdict": "accurate"}) + "\n",
        encoding="utf-8",
    )
    eval_dir.rmdir()
    eval_dir.symlink_to(outside_eval)
    assert _load_adjudications(hub_dir) == {}


# ---------------------------------------------------------------------------
# 2. workbench_memory_atlas.py: 0o600 O_NOFOLLOW append & wake restore hardening
# ---------------------------------------------------------------------------


def test_adjudication_append_and_wake_enforce_0600_under_umask_022_and_refuse_attacks(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub_append"
    hub_dir.mkdir()
    adj_path = hub_dir / "eval" / "human_adjudications.jsonl"

    # 2a. Fresh creation under umask(0o022) -> eval/ is 0o700 and file is 0o600 (NOT 0o644)
    with _umask(0o022):
        append_adjudication_record_safe(
            hub_dir,
            {
                "target_kind": "memory",
                "target_id": "m_fresh",
                "verdict": "noise",
                "note": "dismissed",
                "recorded_at_ms": 1,
            },
        )
    assert _lmode(hub_dir / "eval") == 0o700
    assert _lmode(adj_path) == 0o600

    # 2b. Legacy world-readable 0o644 file + 0o755 eval/ -> tightened atomically via fchmod on restore
    os.chmod(hub_dir / "eval", 0o755)
    os.chmod(adj_path, 0o644)
    assert _lmode(hub_dir / "eval") == 0o755
    assert _lmode(adj_path) == 0o644
    with _umask(0o022):
        cleared = _clear_dismiss_adjudication_if_needed(
            hub_dir,
            target_kind="memory",
            target_id="m_fresh",
            project="proj-io",
            ts=2,
        )
    assert cleared is True
    assert _lmode(hub_dir / "eval") == 0o700
    assert _lmode(adj_path) == 0o600
    assert _load_adjudications(hub_dir)["memory:m_fresh"]["verdict"] == "accurate"

    # 2c. Full API route POST /api/memory/{id}/wake tightens legacy 0o644 adjudication file
    wake_dir = tmp_path / "hub_wake"
    store, mem_id = _seed_memory(wake_dir)
    store.delete_memory(mem_id)
    wake_adj = wake_dir / "eval" / "human_adjudications.jsonl"
    wake_adj.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    os.chmod(wake_adj.parent, 0o755)
    wake_adj.write_text(
        json.dumps(
            {
                "target_kind": "memory",
                "target_id": mem_id,
                "verdict": "noise",
                "note": "archived",
                "project": "proj-io",
                "snapshot_summary": "",
                "recorded_at_ms": now_ms() - 500,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    os.chmod(wake_adj, 0o644)
    client = TestClient(create_workbench_app(wake_dir))
    with _umask(0o022):
        resp = client.post(f"/api/memory/{mem_id}/wake")
    assert resp.status_code == 200
    assert resp.json()["restored"] is True
    assert _lmode(wake_adj.parent) == 0o700
    assert _lmode(wake_adj) == 0o600

    # 2d. Symlink target (existing victim + dangling) MUST be refused without touching victim
    victim = tmp_path / "victim.jsonl"
    victim.write_text("UNTOUCHED\n", encoding="utf-8")
    os.chmod(victim, 0o644)
    adj_path.unlink()
    adj_path.symlink_to(victim)
    with pytest.raises(OSError):
        append_adjudication_record_safe(hub_dir, {"target_kind": "memory", "target_id": "x", "verdict": "accurate"})
    assert victim.read_text(encoding="utf-8") == "UNTOUCHED\n"
    assert _lmode(victim) == 0o644

    dangling_target = tmp_path / "never_created.jsonl"
    adj_path.unlink()
    adj_path.symlink_to(dangling_target)
    with pytest.raises(OSError):
        append_adjudication_record_safe(hub_dir, {"target_kind": "memory", "target_id": "x", "verdict": "accurate"})
    assert not dangling_target.exists()
    adj_path.unlink()

    # 2e. POSIX FIFO target (no reader AND active reader) MUST be refused immediately without writing
    fifo = _make_fifo(adj_path)
    t0 = time.monotonic()
    with pytest.raises(OSError):
        append_adjudication_record_safe(hub_dir, {"target_kind": "memory", "target_id": "x", "verdict": "accurate"})
    assert (time.monotonic() - t0) < 1.0

    # With an open non-blocking reader attached so O_WRONLY|O_NONBLOCK opens -> fstat(S_ISREG) MUST still reject!
    rfd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    try:
        with pytest.raises(OSError):
            append_adjudication_record_safe(
                hub_dir, {"target_kind": "memory", "target_id": "x", "verdict": "accurate"}
            )
        # Ensure zero bytes were written into the pipe (EOF b"" after writer closed, or EAGAIN)
        try:
            piped = os.read(rfd, 64)
        except BlockingIOError:
            piped = b""
        assert piped == b""
    finally:
        os.close(rfd)
    fifo.unlink()

    # 2f. Directory at target path -> refused
    adj_path.mkdir()
    with pytest.raises(OSError):
        append_adjudication_record_safe(hub_dir, {"target_kind": "memory", "target_id": "x", "verdict": "accurate"})
    adj_path.rmdir()

    # 2g. Symlinked eval/ directory -> refused
    outside = tmp_path / "outside_write_eval"
    outside.mkdir()
    (hub_dir / "eval").rmdir()
    (hub_dir / "eval").symlink_to(outside)
    with pytest.raises(OSError):
        append_adjudication_record_safe(hub_dir, {"target_kind": "memory", "target_id": "x", "verdict": "accurate"})
    assert not (outside / "human_adjudications.jsonl").exists()
    (hub_dir / "eval").unlink()

    # 2h. Concurrent multi-thread appends stay intact & 0o600 under flock
    with _umask(0o022):
        def _worker(i: int) -> None:
            append_adjudication_record_safe(
                hub_dir,
                {
                    "target_kind": "memory",
                    "target_id": f"conc_{i}",
                    "verdict": "accurate",
                    "note": f"note-{i}",
                    "recorded_at_ms": i,
                },
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(_worker, range(40)))

    assert _lmode(adj_path) == 0o600
    assert len(_load_adjudications(hub_dir)) == 40


# ---------------------------------------------------------------------------
# 3. workbench_channels_vault.py: chat upload atomic 0o600 & symlink/FIFO guards
# ---------------------------------------------------------------------------


def test_chat_upload_uses_disposable_private_storage_away_from_watched_inbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub_dir = tmp_path / "hub_chat"
    HubStore(hub_dir)
    client = TestClient(create_workbench_app(hub_dir))

    weflow = json.dumps(
        {
            "session": {"accountId": "chatroom_4f", "name": "核心安全群", "isGroup": True},
            "messages": [
                {
                    "id": "m_4f_1",
                    "createTime": 1764202000,
                    "senderName": "Alice",
                    "isSelf": False,
                    "content": "Sensitive chat export body",
                },
            ],
        },
        ensure_ascii=False,
    )
    raw_bytes = weflow.encode("utf-8")
    digest = hashlib.sha256(raw_bytes).hexdigest()[:12]
    observed = []
    parse = channels.parse_chat_export_file

    def check(path: Path, *args, **kwargs):
        assert path.name == f"group_{digest}.json"
        assert _lmode(path.parent) == 0o700 and _lmode(path) == 0o600
        assert path.read_bytes() == raw_bytes
        assert not path.is_relative_to(hub_dir)
        observed.append(path)
        return parse(path, *args, **kwargs)

    monkeypatch.setattr(channels, "parse_chat_export_file", check)
    with _umask(0o022):
        for _ in range(2):
            response = client.post("/api/channels/chat/upload", json={"filename": "group.json", "content": weflow})
            assert response.status_code == 200 and "saved_path" not in response.json()
            assert not observed[-1].parent.exists()
    assert len(observed) == 2 and observed[0] != observed[1]
    assert not (hub_dir / "inbox" / "chat" / f"group_{digest}.json").exists()


def test_private_upload_writer_rejects_unsafe_paths_and_tightens_modes(tmp_path: Path) -> None:
    hub_dir = tmp_path / "upload"
    hub_dir.mkdir()
    inbox_dir = hub_dir / "inbox" / "chat"
    saved = inbox_dir / "group.json"

    def publish():
        _atomic_write_bytes_private(saved, b"example", mode=0o600, root_boundary=hub_dir)

    with _umask(0o022):
        publish()
    assert _lmode(hub_dir / "inbox") == _lmode(inbox_dir) == 0o700
    assert _lmode(saved) == 0o600
    assert list(inbox_dir.glob("*.tmp")) == []
    os.chmod(saved, 0o644)
    os.chmod(inbox_dir, 0o755)
    publish()
    assert _lmode(inbox_dir) == 0o700 and _lmode(saved) == 0o600

    # 3c. Pre-planted symlink at exact destination (existing victim + dangling) -> refused
    victim = tmp_path / "victim_chat.json"
    victim.write_text("DO NOT OVERWRITE", encoding="utf-8")
    os.chmod(victim, 0o644)
    saved.unlink()
    saved.symlink_to(victim)
    with pytest.raises(OSError):
        publish()
    assert victim.read_text(encoding="utf-8") == "DO NOT OVERWRITE"
    assert _lmode(victim) == 0o644
    assert list(inbox_dir.glob("*.tmp")) == []

    dangling = tmp_path / "never_written_chat.json"
    saved.unlink()
    saved.symlink_to(dangling)
    with pytest.raises(OSError):
        publish()
    assert not dangling.exists()
    saved.unlink()

    # 3d. Pre-planted POSIX FIFO at destination -> refused in < 1.0s
    _make_fifo(saved)
    t0 = time.monotonic()
    with pytest.raises(OSError):
        publish()
    assert (time.monotonic() - t0) < 1.0
    saved.unlink()

    # 3e. Pre-planted directory at destination -> refused
    saved.mkdir()
    with pytest.raises(OSError):
        publish()
    saved.rmdir()

    # 3f. Symlinked inbox/chat directory -> refused & target untouched
    evil_dir = tmp_path / "evil_inbox"
    evil_dir.mkdir()
    for child in list(inbox_dir.iterdir()):
        child.unlink()
    inbox_dir.rmdir()
    inbox_dir.symlink_to(evil_dir)
    with pytest.raises(OSError):
        publish()
    assert list(evil_dir.iterdir()) == []
    inbox_dir.unlink()

    # 3g. Symlinked root/inbox parent directory -> refused & target untouched
    (hub_dir / "inbox").rmdir()
    (hub_dir / "inbox").symlink_to(evil_dir)
    with pytest.raises(OSError):
        publish()
    assert list(evil_dir.iterdir()) == []


def test_atomic_write_bytes_private_cleans_up_temp_on_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "sub" / "payload.bin"
    seen_tmp_modes: list[int] = []

    def _boom_replace(src: Path | str, dst: Path | str) -> None:
        seen_tmp_modes.append(_lmode(Path(src)))
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", _boom_replace)
    with _umask(0o022), pytest.raises(OSError, match="simulated replace failure"):
        _atomic_write_bytes_private(target, b"secret-bytes", mode=0o600, root_boundary=tmp_path)

    # Temp file MUST already have been 0o600 BEFORE os.replace, and cleaned up on error
    assert seen_tmp_modes == [0o600]
    assert not target.exists()
    assert list((tmp_path / "sub").glob("*.tmp")) == []


# ---------------------------------------------------------------------------
# 4. workbench_channels_vault.py: timeline adjudication read & append hardening
# ---------------------------------------------------------------------------


def test_timeline_adjudication_api_enforces_0600_and_refuses_symlinks_and_fifos(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub_timeline"
    _store, mem_id = _seed_memory(hub_dir)
    client = TestClient(create_workbench_app(hub_dir))

    # 4a. Read-only GET /api/timeline/memory must NOT create eval/ directory
    r_get0 = client.get("/api/timeline/memory")
    assert r_get0.status_code == 200
    assert not (hub_dir / "eval").exists()

    # 4b. POST /api/timeline/memory/feedback under umask(0o022) creates eval/ 0o700 & file 0o600
    adj_path = hub_dir / "eval" / "human_adjudications.jsonl"
    with _umask(0o022):
        r_fb = client.post(
            "/api/timeline/memory/feedback",
            json={
                "artifact_type": "memory",
                "target_id": mem_id,
                "verdict": "accurate",
                "note": "private owner verdict",
                "apply_action": False,
            },
        )
    assert r_fb.status_code == 200
    assert _lmode(hub_dir / "eval") == 0o700
    assert _lmode(adj_path) == 0o600

    # 4c. Legacy 0o644 file tightened atomically to 0o600 on subsequent timeline feedback
    os.chmod(hub_dir / "eval", 0o755)
    os.chmod(adj_path, 0o644)
    with _umask(0o022):
        r_fb2 = client.post(
            "/api/timeline/memory/feedback",
            json={
                "artifact_type": "memory",
                "target_id": mem_id,
                "verdict": "accurate",
                "note": "updated private note",
                "apply_action": False,
            },
        )
    assert r_fb2.status_code == 200
    assert _lmode(hub_dir / "eval") == 0o700
    assert _lmode(adj_path) == 0o600

    # 4d. Pre-planted symlink at human_adjudications.jsonl -> POST returns 400, GET ignores cleanly
    victim = tmp_path / "timeline_victim.jsonl"
    victim.write_text(
        json.dumps({"target_kind": "memory", "target_id": mem_id, "verdict": "noise", "note": "LEAK"}) + "\n",
        encoding="utf-8",
    )
    os.chmod(victim, 0o644)
    adj_path.unlink()
    adj_path.symlink_to(victim)

    r_sym_post = client.post(
        "/api/timeline/memory/feedback",
        json={
            "artifact_type": "memory",
            "target_id": mem_id,
            "verdict": "accurate",
            "note": "should fail",
            "apply_action": False,
        },
    )
    assert r_sym_post.status_code == 400
    assert len(victim.read_text(encoding="utf-8").splitlines()) == 1
    assert _lmode(victim) == 0o644

    r_sym_get = client.get("/api/timeline/memory")
    assert r_sym_get.status_code == 200
    mem_items = [x for x in r_sym_get.json()["items"] if x.get("id") == mem_id]
    assert mem_items and mem_items[0]["feedback"] is None
    adj_path.unlink()

    # 4e. Pre-planted FIFO -> POST returns 400 and GET returns 200, both in < 1.0s (zero hang)
    _make_fifo(adj_path)
    t0 = time.monotonic()
    r_fifo_post = client.post(
        "/api/timeline/memory/feedback",
        json={
            "artifact_type": "memory",
            "target_id": mem_id,
            "verdict": "accurate",
            "note": "fifo check",
            "apply_action": False,
        },
    )
    r_fifo_get = client.get("/api/timeline/memory")
    assert r_fifo_post.status_code == 400
    assert r_fifo_get.status_code == 200
    assert (time.monotonic() - t0) < 1.0


# ---------------------------------------------------------------------------
# 5. Sibling I/O hardening in workbench_channels_vault.py
# ---------------------------------------------------------------------------


def test_sibling_workbench_io_voice_upload_remote_mcp_pulse_diag_tail_and_feedback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_dir = tmp_path / "hub_siblings"
    HubStore(hub_dir)
    monkeypatch.delenv("CONTEXT_AUDIO_INBOX_DIR", raising=False)
    client = TestClient(create_workbench_app(hub_dir))

    # 5a. Voice audio upload creates 0o600 audio + 0o600 receipt under umask(0o022) and rejects FIFO/symlink
    audio_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 32
    audio_b64 = base64.b64encode(audio_bytes).decode("ascii")
    with _umask(0o022):
        r_v = client.post(
            "/api/channels/voice/upload",
            json={"filename": "clip.wav", "content_b64": audio_b64, "privacy_tier": "local_only"},
        )
    assert r_v.status_code == 200
    saved_audio = Path(r_v.json()["saved_path"])
    saved_receipt = saved_audio.with_suffix(".json")
    assert _lmode(saved_audio) == 0o600
    assert _lmode(saved_receipt) == 0o600

    # Pre-planted FIFO at audio destination -> HTTP 400 in < 1.0s
    saved_audio.unlink()
    _make_fifo(saved_audio)
    t0 = time.monotonic()
    r_vfifo = client.post(
        "/api/channels/voice/upload",
        json={"filename": "clip.wav", "content_b64": audio_b64, "privacy_tier": "local_only"},
    )
    assert r_vfifo.status_code == 400
    assert (time.monotonic() - t0) < 1.0
    saved_audio.unlink()

    # 5b. Remote MCP pulse state/grants reads work on regular files and refuse symlinks, FIFOs, and oversized files
    state_path = hub_dir / "remote_mcp_state.json"
    grants_path = hub_dir / "remote_mcp_grants.json"
    state_path.write_text(
        json.dumps({"running": True, "public_url": "https://ok.example"}), encoding="utf-8"
    )
    grants_path.write_text(
        json.dumps({"grants": [{"id": "g1", "revoked": False, "expires_at_ms": now_ms() + 60_000}]}),
        encoding="utf-8",
    )
    r_pulse_ok = client.get("/api/menubar/pulse", params={"recent_limit": 0, "mode": "lite"})
    assert r_pulse_ok.status_code == 200
    ag_ok = r_pulse_ok.json().get("agents") or {}
    assert ag_ok.get("remote_enabled") is True
    assert ag_ok.get("remote_public_url") == "https://ok.example"
    assert ag_ok.get("remote_active_grants") == 1
    state_path.unlink()
    grants_path.unlink()

    secret_state = tmp_path / "secret_state.json"
    secret_state.write_text(
        json.dumps({"running": True, "public_url": "https://leak.example"}), encoding="utf-8"
    )
    state_path.symlink_to(secret_state)
    _make_fifo(grants_path)
    t0 = time.monotonic()
    r_pulse = client.get("/api/menubar/pulse", params={"recent_limit": 0, "mode": "lite"})
    assert r_pulse.status_code == 200
    assert (time.monotonic() - t0) < 2.0
    ag_sym = r_pulse.json().get("agents") or {}
    assert ag_sym.get("remote_enabled") is False
    assert ag_sym.get("remote_public_url") == ""
    assert ag_sym.get("remote_active_grants") == 0
    state_path.unlink()
    grants_path.unlink()

    # Oversized remote_mcp_state.json (> _MAX_REMOTE_MCP_JSON_BYTES) fails closed
    state_path.write_bytes(b'{"running": true, "pad": "' + b"x" * (_MAX_REMOTE_MCP_JSON_BYTES + 128) + b'"}')
    r_pulse_big = client.get("/api/menubar/pulse", params={"recent_limit": 0, "mode": "lite"})
    assert r_pulse_big.status_code == 200
    assert (r_pulse_big.json().get("agents") or {}).get("remote_enabled") is False
    state_path.unlink()

    # 5c. Bounded diagnostics tail reader: tail-seeks large files, refuses symlinks & FIFOs
    logs_dir = hub_dir / "logs"
    logs_dir.mkdir(exist_ok=True, mode=0o700)
    big_log = logs_dir / "hub.log"
    big_log.write_text("".join(f"line-{i:05d} " + ("x" * 100) + "\n" for i in range(4000)), encoding="utf-8")
    tail = _read_tail_lines_bounded(big_log, max_lines=5, max_tail_bytes=2048, root_boundary=hub_dir)
    assert tail is not None and len(tail) == 5
    assert tail[-1].startswith("line-03999 ")

    sym_log = logs_dir / "sym.log"
    sym_log.symlink_to(big_log)
    assert _read_tail_lines_bounded(sym_log, max_lines=5, root_boundary=hub_dir) == []

    fifo_log = _make_fifo(logs_dir / "pipe.log")
    t0 = time.monotonic()
    assert _read_tail_lines_bounded(fifo_log, max_lines=5, root_boundary=hub_dir) == []
    assert (time.monotonic() - t0) < 1.0

    # Absent file returns None so callers can check fallback locations
    assert _read_tail_lines_bounded(logs_dir / "missing.log", max_lines=5, root_boundary=hub_dir) is None

    # 5d. Feedback history refuses symlinked target & writes 0o600 normally
    fb_path = hub_dir / "feedback_history.json"
    fb_victim = tmp_path / "fb_victim.json"
    fb_victim.write_text('{"items": []}\n', encoding="utf-8")
    fb_path.symlink_to(fb_victim)
    r_fb_sym = client.post(
        "/api/feedback/history",
        json={"id": "fb-1", "category": "bug", "summary": "symlink test", "source": "in-app"},
    )
    assert r_fb_sym.status_code == 400
    fb_path.unlink()
    with _umask(0o022):
        r_fb_ok = client.post(
            "/api/feedback/history",
            json={"id": "fb-2", "category": "bug", "summary": "normal write", "source": "in-app"},
        )
    assert r_fb_ok.status_code == 200
    assert _lmode(fb_path) == 0o600


# ---------------------------------------------------------------------------
# 6. Static AST regression guard for both hardened Workbench files
# ---------------------------------------------------------------------------


def test_workbench_atlas_and_channels_have_no_unguarded_raw_file_io() -> None:
    """Ensure neither hardened Workbench file reintroduces raw `Path.open()`, `open()`, `.read_text()`, or `.write_bytes()`."""
    forbidden_attrs = {"open", "read_text", "read_bytes", "write_text", "write_bytes"}
    offenders: list[str] = []
    for path in (_ATLAS_PY, _CHANNELS_PY):
        tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in forbidden_attrs:
                    # Low-level `os.open(...)` with O_NOFOLLOW/O_NONBLOCK/0o600 is the safe primitive.
                    if (
                        node.func.attr == "open"
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id == "os"
                    ):
                        continue
                    offenders.append(f"{path.name}:{node.lineno}:.{node.func.attr}()")
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "open":
                offenders.append(f"{path.name}:{node.lineno}:open()")
    assert offenders == [], f"Found unguarded file I/O in hardened Workbench modules: {offenders}"
