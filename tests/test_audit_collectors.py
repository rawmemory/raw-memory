"""Regression tests for Lane 4 audit findings (Collectors, Audio, AI Chat, Service, Chat, WebReader)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import plistlib
import socket
import sqlite3
import ssl
import threading
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from context_collectors import capture_audit, capture_conversations
from context_collectors import chat as chat_mod
from context_collectors.ai_chat import AIChatCollector, AIChatPaths
from context_collectors.ai_chat import collector as ai_collector_mod
from context_collectors.ai_chat.parsers import (
    _is_private_prompt,
    is_human_visible_turn,
    parse_antigravity_records,
    parse_codex_file,
)
from context_collectors.audio import AudioCollector, AudioPaths, cloud_sync
from context_collectors.audio.asr import ASRResult, AudioTranscriber
from context_collectors.audio.cloud_sync import (
    GoogleDriveAudioTransport,
    build_audio_soak_report,
    pack_audio_packet,
    unpack_audio_packet,
)
from context_collectors.audio.icloud import load_audio_icloud_config, sibling_assets
from context_collectors.browser import summarize_browser_markdown_coverage
from context_collectors.clipcontext import ClipContextCollector
from context_collectors.runtime import (
    DirectHubSink,
    HttpHubSink,
    HubCheckpointStore,
    StandaloneCheckpointStore,
    run_collector,
)
from context_collectors.service import (
    _atomic_write_plist,
    _hub_inventory,
    _wheel_version_key,
)
from context_collectors.web_reader import _PinnedHTTPSConnection
from context_hub.models import RawEventIn
from context_hub.store import HubStore


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
class _StubTranscriber(AudioTranscriber):
    engine_name = "sensevoice-stub"

    def __init__(self, text: str = "SenseVoice upgraded transcript"):
        self.text = text
        self.calls = 0

    def transcribe_file(self, audio_path: Path) -> ASRResult:
        self.calls += 1
        return ASRResult(
            text=self.text,
            spans=[],
            engine=self.engine_name,
            locale="zh-CN",
            audio_seconds=12.0,
            speech_seconds=10.0,
        )


def _chunk_entry(chunks_dir: Path, name: str, count: int) -> dict[str, Any]:
    raw = (chunks_dir / name).read_bytes()
    return {
        "file": name,
        "count": count,
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def _bump_mtime(path: Path, delta_ns: int = 5_000_000_000) -> None:
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + delta_ns))


# ---------------------------------------------------------------------------
# P1-22a & P2 #22: ClipContext cache invalidation, withdrawal order & URL sanitization
# ---------------------------------------------------------------------------
def test_clipcontext_raw_manifest_caches_chunks_with_blocked_and_api_key_items(
    tmp_path: Path,
) -> None:
    raw_dir = tmp_path / "Raw"
    chunks_dir = raw_dir / "chunks"
    chunks_dir.mkdir(parents=True)

    chunk0 = {
        "deviceID": "mac-dev-cache",
        "revision": 1,
        "schemaVersion": 1,
        "items": [
            {
                "id": "normal-0",
                "application": "com.apple.Safari",
                "firstCopiedAt": "2026-12-20T10:00:00Z",
                "lastCopiedAt": "2026-12-20T10:00:00Z",
                "contents": [{"type": "public.utf8-plain-text", "text": "Normal note 0"}],
            },
            {
                "id": "blocked-1pw",
                "application": "com.1password.1password",
                "firstCopiedAt": "2026-12-20T10:00:05Z",
                "lastCopiedAt": "2026-12-20T10:00:05Z",
                "contents": [{"type": "public.utf8-plain-text", "text": "secret-password"}],
            },
            {
                "id": "apikey-0",
                "application": "com.apple.Terminal",
                "firstCopiedAt": "2026-12-20T10:00:10Z",
                "lastCopiedAt": "2026-12-20T10:00:10Z",
                "contents": [
                    {
                        "type": "public.utf8-plain-text",
                        "text": "sk-proj-abcdefghijklmnopqrstuvwxyz0123456789ABCDEF",
                    }
                ],
            },
        ],
    }
    chunk1 = {
        "deviceID": "mac-dev-cache",
        "revision": 1,
        "schemaVersion": 1,
        "items": [
            {
                "id": "normal-1",
                "application": "com.apple.Notes",
                "firstCopiedAt": "2026-12-20T10:01:00Z",
                "lastCopiedAt": "2026-12-20T10:01:00Z",
                "contents": [{"type": "public.utf8-plain-text", "text": "Normal note 1"}],
            }
        ],
    }
    (chunks_dir / "00000000.json").write_text(json.dumps(chunk0), encoding="utf-8")
    (chunks_dir / "00000001.json").write_text(json.dumps(chunk1), encoding="utf-8")
    manifest_path = raw_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schemaVersion": 2,
                "deviceID": "mac-dev-cache",
                "archiveID": "arch-cache",
                "revision": 1,
                "itemCount": 4,
                "chunks": [
                    _chunk_entry(chunks_dir, "00000000.json", 3),
                    _chunk_entry(chunks_dir, "00000001.json", 1),
                ],
            }
        ),
        encoding="utf-8",
    )

    store = HubStore(tmp_path / "hub")
    emitted_ids: list[str] = []

    class _SpySink(DirectHubSink):
        def emit_batch(self, collector: str, events: list[RawEventIn]) -> dict[str, int]:
            emitted_ids.extend(ev.provenance.source_id for ev in events)
            return super().emit_batch(collector, events)

    cps = HubCheckpointStore(store)
    proposed: list[dict[str, Any]] = []
    col = ClipContextCollector(
        snapshot_path=tmp_path / "missing.json",
        raw_manifest_path=manifest_path,
        api_key_proposer=lambda p: proposed.append(p) or {"ok": True},
    )

    r1 = run_collector(col, _SpySink(store), cps)
    assert r1.status == "ok"
    assert emitted_ids == ["mac-dev-cache:normal-0", "mac-dev-cache:normal-1"]
    assert len(proposed) == 1

    # Update chunk1 ONLY; chunk0 contains blocked + API-key items and MUST hit cache (zero re-emit)
    emitted_ids.clear()
    chunk1["revision"] = 2
    chunk1["items"].append(
        {
            "id": "normal-2",
            "application": "com.apple.Notes",
            "firstCopiedAt": "2026-12-20T10:02:00Z",
            "lastCopiedAt": "2026-12-20T10:02:00Z",
            "contents": [{"type": "public.utf8-plain-text", "text": "Normal note 2"}],
        }
    )
    (chunks_dir / "00000001.json").write_text(json.dumps(chunk1), encoding="utf-8")
    _bump_mtime(chunks_dir / "00000001.json")
    manifest_path.write_text(
        json.dumps(
            {
                "schemaVersion": 2,
                "deviceID": "mac-dev-cache",
                "archiveID": "arch-cache",
                "revision": 2,
                "itemCount": 5,
                "chunks": [
                    _chunk_entry(chunks_dir, "00000000.json", 3),
                    _chunk_entry(chunks_dir, "00000001.json", 2),
                ],
            }
        ),
        encoding="utf-8",
    )
    _bump_mtime(manifest_path)

    r2 = run_collector(col, _SpySink(store), cps)
    assert r2.status == "ok"
    assert "mac-dev-cache:normal-0" not in emitted_ids
    assert set(emitted_ids) == {"mac-dev-cache:normal-1", "mac-dev-cache:normal-2"}
    assert len(proposed) == 1  # Cached chunk0 API key not re-diverted
    store.close()


def test_clipcontext_raw_manifest_offline_then_online_api_key_proposals_not_dropped(
    tmp_path: Path,
) -> None:
    """Sync 1 with has_proposal_target=False must NOT permanently suppress proposals when target returns."""
    raw_dir = tmp_path / "Raw"
    chunks_dir = raw_dir / "chunks"
    chunks_dir.mkdir(parents=True)

    chunk0 = {
        "deviceID": "mac-dev-prop",
        "revision": 1,
        "schemaVersion": 1,
        "items": [
            {
                "id": "normal-0",
                "application": "com.apple.Notes",
                "firstCopiedAt": "2026-12-20T10:00:00Z",
                "lastCopiedAt": "2026-12-20T10:00:00Z",
                "contents": [{"type": "public.utf8-plain-text", "text": "Normal note 0"}],
            },
            {
                "id": "secret-1",
                "application": "com.apple.Terminal",
                "firstCopiedAt": "2026-12-20T10:00:10Z",
                "lastCopiedAt": "2026-12-20T10:00:10Z",
                "contents": [
                    {
                        "type": "public.utf8-plain-text",
                        "text": "sk-proj-abcdefghijklmnopqrstuvwxyz0123456789ABCDEF",
                    }
                ],
            },
        ],
    }
    (chunks_dir / "chunk-0.json").write_text(json.dumps(chunk0), encoding="utf-8")
    manifest_path = raw_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schemaVersion": 2,
                "deviceID": "mac-dev-prop",
                "archiveID": "arch-prop",
                "revision": 1,
                "itemCount": 2,
                "chunks": [_chunk_entry(chunks_dir, "chunk-0.json", 2)],
            }
        ),
        encoding="utf-8",
    )

    store = HubStore(tmp_path / "hub")
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)

    # Sync 1: NO proposal target configured (api_key_proposer=None, DirectHubSink, no env workbench URL)
    col_offline = ClipContextCollector(
        snapshot_path=tmp_path / "missing.json",
        raw_manifest_path=manifest_path,
    )
    r1 = run_collector(col_offline, sink, cps)
    assert r1.status == "ok"
    assert r1.created == 1
    cp1 = cps.get("clipcontext", f"manifest:{manifest_path}")
    assert cp1 is not None
    assert cp1["cursor"]["intercepted_ids"] == []
    assert cp1["cursor"]["chunk_intercepted_ids"] == {"chunk-0.json": ["secret-1"]}

    # Sync 2: new chunk-1.json arrives AND proposal target is now enabled -> chunk-0.json MUST propose secret-1!
    chunk1 = {
        "deviceID": "mac-dev-prop",
        "revision": 2,
        "schemaVersion": 1,
        "items": [
            {
                "id": "normal-1",
                "application": "com.apple.Notes",
                "firstCopiedAt": "2026-12-20T10:01:00Z",
                "lastCopiedAt": "2026-12-20T10:01:00Z",
                "contents": [{"type": "public.utf8-plain-text", "text": "Normal note 1"}],
            }
        ],
    }
    (chunks_dir / "chunk-1.json").write_text(json.dumps(chunk1), encoding="utf-8")
    manifest_path.write_text(
        json.dumps(
            {
                "schemaVersion": 2,
                "deviceID": "mac-dev-prop",
                "archiveID": "arch-prop",
                "revision": 2,
                "itemCount": 3,
                "chunks": [
                    _chunk_entry(chunks_dir, "chunk-0.json", 2),
                    _chunk_entry(chunks_dir, "chunk-1.json", 1),
                ],
            }
        ),
        encoding="utf-8",
    )
    _bump_mtime(manifest_path)

    proposed: list[dict[str, Any]] = []
    col_online = ClipContextCollector(
        snapshot_path=tmp_path / "missing.json",
        raw_manifest_path=manifest_path,
        api_key_proposer=lambda p: proposed.append(p) or {"ok": True},
    )
    r2 = run_collector(col_online, sink, cps)
    assert r2.status == "ok"
    assert len(proposed) == 1
    assert proposed[0]["clipboard_item_id"] == "secret-1"
    cp2 = cps.get("clipcontext", f"manifest:{manifest_path}")
    assert cp2 is not None and cp2["cursor"]["intercepted_ids"] == ["secret-1"]

    # Sync 3 (no changes): secret-1 is already proposed, so hits O(1) unchanged and does NOT re-propose!
    r3 = run_collector(col_online, sink, cps)
    assert r3.sources_unchanged == 1
    assert len(proposed) == 1
    store.close()


def test_clipcontext_raw_manifest_withdraws_before_emit_batch(tmp_path: Path) -> None:
    raw_dir = tmp_path / "Raw"
    chunks_dir = raw_dir / "chunks"
    chunks_dir.mkdir(parents=True)

    def _write_archive(rev: int, items_c0: list[dict[str, Any]], items_c1: list[dict[str, Any]]) -> Path:
        (chunks_dir / "00000000.json").write_text(
            json.dumps({"deviceID": "mac-wd", "revision": rev, "items": items_c0}),
            encoding="utf-8",
        )
        (chunks_dir / "00000001.json").write_text(
            json.dumps({"deviceID": "mac-wd", "revision": rev, "items": items_c1}),
            encoding="utf-8",
        )
        _bump_mtime(chunks_dir / "00000000.json", rev * 1_000_000_000)
        _bump_mtime(chunks_dir / "00000001.json", rev * 1_000_000_000)
        mp = raw_dir / "manifest.json"
        mp.write_text(
            json.dumps(
                {
                    "schemaVersion": 2,
                    "deviceID": "mac-wd",
                    "archiveID": "arch-wd",
                    "revision": rev,
                    "itemCount": len(items_c0) + len(items_c1),
                    "chunks": [
                        _chunk_entry(chunks_dir, "00000000.json", len(items_c0)),
                        _chunk_entry(chunks_dir, "00000001.json", len(items_c1)),
                    ],
                }
            ),
            encoding="utf-8",
        )
        _bump_mtime(mp, rev * 1_000_000_000)
        return mp

    def _item(iid: str) -> dict[str, Any]:
        return {
            "id": iid,
            "application": "com.apple.Notes",
            "firstCopiedAt": "2026-12-20T10:00:00Z",
            "lastCopiedAt": "2026-12-20T10:00:00Z",
            "contents": [{"type": "public.utf8-plain-text", "text": f"text {iid}"}],
        }

    manifest_path = _write_archive(1, [_item("a")], [_item("b")])
    store = HubStore(tmp_path / "hub")
    base_sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)
    col = ClipContextCollector(
        snapshot_path=tmp_path / "missing.json",
        raw_manifest_path=manifest_path,
    )
    assert run_collector(col, base_sink, cps).created == 2

    # Remove 'a' and add 'c' while Hub revoke fails offline -> emit_batch MUST NOT be called!
    _write_archive(2, [], [_item("b"), _item("c")])
    order: list[str] = []

    class _FailingRevokeSink(DirectHubSink):
        def emit_batch(self, collector: str, events: list[RawEventIn]) -> dict[str, int]:
            order.append("emit")
            return super().emit_batch(collector, events)

        def revoke(self, *args: Any, **kwargs: Any) -> dict[str, int]:
            order.append("revoke")
            raise OSError("hub offline during revoke")

    rep = run_collector(col, _FailingRevokeSink(store), cps)
    assert rep.status == "error"
    assert order == ["revoke"]
    store.close()


def test_clipcontext_sanitizes_urls_before_offline_spool(tmp_path: Path) -> None:
    snap_path = tmp_path / "clipboard.json"
    snap_path.write_text(
        json.dumps(
            {
                "deviceID": "mac-spool",
                "revision": 1,
                "items": [
                    {
                        "id": "url-item-1",
                        "application": "com.google.Chrome",
                        "firstCopiedAt": "2026-12-20T11:00:00Z",
                        "lastCopiedAt": "2026-12-20T11:00:00Z",
                        "title": "See https://example.com/cb?access_token=topsecret999&q=ok#id_token=fragsecret",
                        "contents": [
                            {
                                "type": "public.url",
                                "text": "https://example.com/cb?access_token=topsecret999&q=ok#id_token=fragsecret",
                            },
                            {
                                "type": "org.chromium.source-url",
                                "text": "https://portal.example.com/view?token=srctok888&page=2#state=xyz",
                            },
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    spool_dir = tmp_path / "spool"
    sink = HttpHubSink("http://127.0.0.1:1", spool_dir=spool_dir, timeout_seconds=0.2)
    cps = StandaloneCheckpointStore(tmp_path / "cp.sqlite3")
    col = ClipContextCollector(snapshot_path=snap_path, raw_manifest_path=tmp_path / "none.json")

    rep = run_collector(col, sink, cps)
    assert rep.spooled == 1
    spool_text = (spool_dir / "clipcontext.jsonl").read_text(encoding="utf-8")
    for secret in ("topsecret999", "fragsecret", "srctok888", "access_token"):
        assert secret not in spool_text
    assert "q=ok" in spool_text
    assert "page=2" in spool_text


# ---------------------------------------------------------------------------
# P1-22b, P2 #25, P3 #10: Audio cloud_sync
# ---------------------------------------------------------------------------
def test_gdrive_pull_to_inbox_does_not_advance_change_token_on_file_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    audio_src = tmp_path / "seg1.m4a"
    audio_src.write_bytes(b"FAKE-M4A-DATA-123456")
    pkt1 = tmp_path / "seg1.ctxaudio.zip"
    pack_audio_packet(audio_src, {"id": "seg1"}, pkt1, compress=False)
    pkt1_bytes = pkt1.read_bytes()
    pkt1_sha = hashlib.sha256(pkt1_bytes).hexdigest()

    audio_src2 = tmp_path / "seg2.m4a"
    audio_src2.write_bytes(b"FAKE-M4A-DATA-999999")
    pkt2 = tmp_path / "seg2.ctxaudio.zip"
    pack_audio_packet(audio_src2, {"id": "seg2"}, pkt2, compress=False)
    pkt2_bytes = pkt2.read_bytes()
    pkt2_sha = hashlib.sha256(pkt2_bytes).hexdigest()

    inbox = tmp_path / "inbox"
    cps = StandaloneCheckpointStore(tmp_path / "cp.sqlite3")
    gd = GoogleDriveAudioTransport("fake-token", "folder-1")

    # Seed incremental checkpoint at tok_1
    cps.put("audio_cloud", "gdrive:folder-1", cursor={"change_token": "tok_1", "seen_ids": {}})
    fail_second = {"fail": True}

    monkeypatch.setattr(
        gd,
        "_list_changes",
        lambda token: (
            [
                {"id": "f1", "name": "seg1.ctxaudio.zip", "sha256Checksum": pkt1_sha.upper()},
                {"id": "f2", "name": "seg2.ctxaudio.zip", "sha256Checksum": pkt2_sha},
            ],
            "tok_2",
        ),
    )

    def _fake_request(method: str, url: str, **_kw: Any) -> bytes:
        if "f1" in url:
            return pkt1_bytes
        if fail_second["fail"]:
            raise OSError("transient download failure")
        return pkt2_bytes

    monkeypatch.setattr(gd, "_request", _fake_request)

    r1 = gd.pull_to_inbox(inbox, cps)
    assert r1.downloaded == 1
    assert len(r1.errors) == 1
    assert r1.cursor == "tok_1"
    cp1 = cps.get("audio_cloud", "gdrive:folder-1")
    assert cp1 is not None
    assert cp1["cursor"]["change_token"] == "tok_1"  # NOT advanced past failed f2!
    assert "f1" in cp1["cursor"]["seen_ids"]
    assert "f2" not in cp1["cursor"]["seen_ids"]

    # Retry succeeds -> f1 skipped via seen_ids, f2 unpacked, change_token advances to tok_2
    fail_second["fail"] = False
    r2 = gd.pull_to_inbox(inbox, cps)
    assert r2.skipped_existing == 1
    assert r2.downloaded == 1
    assert r2.errors == []
    assert r2.cursor == "tok_2"
    cp2 = cps.get("audio_cloud", "gdrive:folder-1")
    assert cp2 is not None and cp2["cursor"]["change_token"] == "tok_2"


def test_unpack_audio_packet_validation_caps_and_case_insensitive_sha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inbox = tmp_path / "inbox"

    def _make_zip(manifest: dict[str, Any], audio_name: str, audio_bytes: bytes, *, symlink: bool = False) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", json.dumps(manifest))
            zi = zipfile.ZipInfo(audio_name)
            if symlink:
                zi.external_attr = 0o120777 << 16
            zf.writestr(zi, audio_bytes)
        return buf.getvalue()

    # 1. Dot-only and dot-prefixed seg_id rejected
    for bad_id in (".", "..", ".hidden_seg"):
        pkt = _make_zip({"id": bad_id, "fileName": "a.m4a"}, "a.m4a", b"abc")
        with pytest.raises(ValueError, match="segment ID"):
            unpack_audio_packet(pkt, inbox)

    # 2. .json audio member (manifest clobber) & unsupported suffix rejected
    for bad_name in ("payload.json", "script.sh", "noext"):
        pkt = _make_zip({"id": "seg_bad_ext", "fileName": bad_name}, bad_name, b"abc")
        with pytest.raises(ValueError, match="Unsupported audio suffix"):
            unpack_audio_packet(pkt, inbox)

    # 3. Symlink ZIP member rejected
    sym_pkt = _make_zip({"id": "seg_sym", "fileName": "a.m4a"}, "a.m4a", b"/etc/passwd", symlink=True)
    with pytest.raises(ValueError, match="Symlink"):
        unpack_audio_packet(sym_pkt, inbox)

    # 4. Uncompressed size cap blocks zip bomb
    monkeypatch.setattr(cloud_sync, "_MAX_PACKET_AUDIO_BYTES", 512)
    bomb_pkt = _make_zip({"id": "seg_bomb", "fileName": "a.m4a"}, "a.m4a", b"A" * 4096)
    with pytest.raises(ValueError, match="maximum allowed size"):
        unpack_audio_packet(bomb_pkt, inbox)

    # 5. Uppercase SHA-256 passes cleanly
    payload = b"VALID-M4A-BYTES"
    upper_sha = hashlib.sha256(payload).hexdigest().upper()
    ok_pkt = _make_zip({"id": "seg_ok", "fileName": "a.m4a", "sha256": upper_sha}, "a.m4a", payload)
    res = unpack_audio_packet(ok_pkt, inbox)
    assert res["segment_id"] == "seg_ok"
    assert (inbox / "seg_ok.m4a").read_bytes() == payload


def test_build_audio_soak_report_rejects_symlinked_sibling_audio(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    outside = tmp_path / "outside.m4a"
    outside.write_bytes(b"OUTSIDE-AUDIO")
    (inbox / "seg1.m4a").symlink_to(outside)
    (inbox / "seg1.json").write_text(
        json.dumps({"id": "seg1", "fileName": "seg1.m4a", "sha256": hashlib.sha256(b"OUTSIDE-AUDIO").hexdigest()}),
        encoding="utf-8",
    )
    rep = build_audio_soak_report(
        inbox_dir=inbox,
        companion_state_dir=tmp_path / "comp",
        probe_cloud=False,
    )
    assert rep["inbox"]["missing_audio_pairs"] == 1
    assert "missing_audio_pairs:1" in rep["issues"]


# ---------------------------------------------------------------------------
# P1-22c, P1-22f, P3 #11, P3 #12: Audio collector & iCloud config
# ---------------------------------------------------------------------------
def test_audio_icloud_and_inbox_never_downgrade_sensevoice_upgrade(tmp_path: Path) -> None:
    day_dir = tmp_path / "Recordings" / "2026-12-20"
    day_dir.mkdir(parents=True)
    inbox_dir = tmp_path / "inbox"
    inbox_dir.mkdir()

    audio_bytes = b"AUDIO-PAYLOAD-DATA-1234"
    sha = hashlib.sha256(audio_bytes).hexdigest()

    # Setup both iCloud and Inbox recordings with Apple draft + verified audio
    ic_audio = day_dir / "seg-ic.m4a"
    ic_audio.write_bytes(audio_bytes)
    ic_meta = day_dir / "seg-ic.json"
    ic_doc = {
        "id": "seg-ic",
        "fileName": "seg-ic.m4a",
        "sha256": sha,
        "byteCount": len(audio_bytes),
        "startedAt": "2026-12-20T09:00:00Z",
        "endedAt": "2026-12-20T09:01:00Z",
        "transcript": "Apple coarse draft icloud",
    }
    ic_meta.write_text(json.dumps(ic_doc), encoding="utf-8")

    in_audio = inbox_dir / "seg-in.m4a"
    in_audio.write_bytes(audio_bytes)
    in_meta = inbox_dir / "seg-in.json"
    in_doc = {
        "id": "seg-in",
        "fileName": "seg-in.m4a",
        "sha256": sha,
        "byteCount": len(audio_bytes),
        "startedAt": "2026-12-20T09:05:00Z",
        "endedAt": "2026-12-20T09:06:00Z",
        "transcript": "Apple coarse draft inbox",
    }
    in_meta.write_text(json.dumps(in_doc), encoding="utf-8")

    store = HubStore(tmp_path / "hub")
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)
    paths = AudioPaths(
        library_dir=None,
        inbox_dir=inbox_dir,
        icloud_recordings_dirs=(tmp_path / "Recordings",),
    )

    tr = _StubTranscriber("High accuracy SenseVoice text")
    col = AudioCollector(paths=paths, transcriber=tr, upgrade_apple_transcripts=True)
    rep1 = run_collector(col, sink, cps)
    assert rep1.created == 2
    by_loc = {r["locator"]: r["body_text"] for r in store.list_raw(sources=["voice"], agent=False)}
    assert by_loc["record-for-agent://icloud/seg-ic"] == "High accuracy SenseVoice text"
    assert by_loc["record-for-agent://inbox/seg-in"] == "High accuracy SenseVoice text"

    # 1. Evict audio (Optimize Mac Storage / Remove Download) + touch sidecar mtime -> MUST NOT downgrade!
    ic_audio.unlink()
    in_audio.unlink()
    _bump_mtime(ic_meta)
    _bump_mtime(in_meta)

    rep2 = run_collector(col, sink, cps)
    assert rep2.events_emitted == 0
    by_loc2 = {r["locator"]: r["body_text"] for r in store.list_raw(sources=["voice"], agent=False)}
    assert by_loc2["record-for-agent://icloud/seg-ic"] == "High accuracy SenseVoice text"
    assert by_loc2["record-for-agent://inbox/seg-in"] == "High accuracy SenseVoice text"

    # 2. Restore audio and sync with transcriber=None (`existing_only`) -> MUST NOT downgrade!
    ic_audio.write_bytes(audio_bytes + b"!")
    in_audio.write_bytes(audio_bytes + b"!")
    ic_doc["sha256"] = hashlib.sha256(audio_bytes + b"!").hexdigest()
    ic_doc["byteCount"] = len(audio_bytes) + 1
    in_doc["sha256"] = ic_doc["sha256"]
    in_doc["byteCount"] = ic_doc["byteCount"]
    ic_meta.write_text(json.dumps(ic_doc), encoding="utf-8")
    in_meta.write_text(json.dumps(in_doc), encoding="utf-8")
    _bump_mtime(ic_meta, 10_000_000_000)
    _bump_mtime(in_meta, 10_000_000_000)

    col_no_asr = AudioCollector(paths=paths, asr_mode="existing_only", upgrade_apple_transcripts=True)
    rep3 = run_collector(col_no_asr, sink, cps)
    assert rep3.events_emitted == 0
    by_loc3 = {r["locator"]: r["body_text"] for r in store.list_raw(sources=["voice"], agent=False)}
    assert by_loc3["record-for-agent://icloud/seg-ic"] == "High accuracy SenseVoice text"
    assert by_loc3["record-for-agent://inbox/seg-in"] == "High accuracy SenseVoice text"

    # 3. Intentional humanVerified edit DOES upgrade cleanly
    ic_doc["transcript"] = "Owner verified final transcript"
    ic_doc["humanVerified"] = True
    ic_meta.write_text(json.dumps(ic_doc), encoding="utf-8")
    _bump_mtime(ic_meta, 20_000_000_000)
    rep4 = run_collector(col_no_asr, sink, cps)
    assert rep4.events_emitted == 1
    by_loc4 = {r["locator"]: r["body_text"] for r in store.list_raw(sources=["voice"], agent=False)}
    assert by_loc4["record-for-agent://icloud/seg-ic"] == "Owner verified final transcript"
    store.close()


def test_load_audio_icloud_config_readonly_doctor_and_dangling_symlink_fail_closed(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    cfg_path = data_dir / "audio_icloud_config.json"

    # 1. Corrupt config + read-only doctor() must fail closed WITHOUT writing .corrupt-* backup (L11)
    cfg_path.write_text("{corrupt-json", encoding="utf-8")
    col = AudioCollector(
        paths=AudioPaths(library_dir=None, inbox_dir=None, icloud_recordings_dirs=()),
        data_dir=data_dir,
    )
    doc = col.doctor()
    assert doc["icloud_policy"]["auto_download_recent"] is False
    assert doc["icloud_policy"]["auto_evict_after_ingest"] is False
    assert list(data_dir.glob("*.corrupt-*")) == []

    # 2. Dangling symlink must fail closed (L6) both directly and via sink.store.data_dir resolution
    cfg_path.unlink()
    cfg_path.symlink_to(tmp_path / "does-not-exist.json")
    loaded = load_audio_icloud_config(cfg_path, backup_invalid=False)
    assert loaded["auto_download_recent"] is False
    assert loaded["auto_evict_after_ingest"] is False

    store = HubStore(data_dir)
    col_auto = AudioCollector(paths=AudioPaths(library_dir=None, inbox_dir=None, icloud_recordings_dirs=()))
    pol = col_auto._effective_icloud_policy(sink=DirectHubSink(store), backup_invalid=False)
    assert pol["auto_download_recent"] is False
    assert pol["auto_evict_after_ingest"] is False
    store.close()

    # 3. Directory at config path also fails closed
    cfg_path.unlink()
    cfg_path.mkdir()
    loaded_dir = load_audio_icloud_config(cfg_path, backup_invalid=False)
    assert loaded_dir["auto_download_recent"] is False


def test_sibling_assets_respects_custom_manifest_filename_and_human_verified_skip_download(
    tmp_path: Path,
) -> None:
    # 1. sibling_assets tracks manifest["fileName"] with a different stem
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    meta = inbox / "segment_meta.json"
    meta.write_text("{}", encoding="utf-8")
    custom_audio = inbox / "custom_recording_01.m4a"
    custom_audio.write_bytes(b"AUDIO-DATA")

    assert sibling_assets(meta, inbox=True) == {}
    assets = sibling_assets(meta, inbox=True, file_name="custom_recording_01.m4a")
    assert ".m4a" in assets

    # 2. _request_pending_icloud_downloads skips humanVerified transcripts even when upgrade_apple_transcripts=True
    rec_root = tmp_path / "Recordings"
    today = datetime.now(UTC).date().isoformat()
    day_dir = rec_root / today
    day_dir.mkdir(parents=True)
    (day_dir / "seg-hv.json").write_text(
        json.dumps(
            {
                "id": "seg-hv",
                "startedAt": f"{today}T08:00:00Z",
                "endedAt": f"{today}T08:01:00Z",
                "transcript": "Already verified by owner",
                "humanVerified": True,
            }
        ),
        encoding="utf-8",
    )
    (day_dir / ".seg-hv.m4a.icloud").write_bytes(b"stub")

    requested: list[Path] = []
    col = AudioCollector(
        paths=AudioPaths(library_dir=None, inbox_dir=None, icloud_recordings_dirs=(rec_root,)),
        upgrade_apple_transcripts=True,
        download_requester=lambda batch, _root: requested.extend(batch) or len(batch),
    )
    cps = StandaloneCheckpointStore(tmp_path / "cp.sqlite3")
    files_req, segs_req = col._request_pending_icloud_downloads(rec_root, None, cps, {})
    assert files_req == 0 and segs_req == 0 and requested == []


# ---------------------------------------------------------------------------
# P1-22d, P1-22e, P2 #26, P2 #27, P2 #28, P3 #10: AI Chat & Capture Conversations
# ---------------------------------------------------------------------------
def test_ai_chat_private_prompt_leading_envelopes_and_codex_session_meta_less(
    tmp_path: Path,
) -> None:
    enveloped_dispatch = (
        "<SYSTEM_MESSAGE>SessionStart hook injected</SYSTEM_MESSAGE>\n"
        "<system-reminder>reminder</system-reminder>\n"
        "<USER_REQUEST>\n<raw_memory_todo_dispatch id=run_42>\nInternal task\n</USER_REQUEST>"
    )
    enveloped_dream = (
        "<environment_context>cwd=/tmp</environment_context>\n"
        "<raw_memory_headless_dream>\nEvidence pack"
    )
    assert _is_private_prompt(enveloped_dispatch) is True
    assert _is_private_prompt(enveloped_dream) is True
    assert is_human_visible_turn("user", "<raw_memory_todo_dispatch id=run_42>\nInternal") is False
    assert is_human_visible_turn("user", enveloped_dispatch) is False
    assert is_human_visible_turn("user", "What does <raw_memory_todo_dispatch id=run_42> mean?") is True

    # Antigravity suppresses enveloped dispatch AND its reply
    ts = datetime.now(UTC).isoformat()
    ag_records = [
        (1, {"step_index": 0, "type": "USER_INPUT", "created_at": ts, "content": enveloped_dispatch}),
        (2, {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": ts, "content": "Private dispatch reply"}),
        (3, {"step_index": 2, "type": "USER_INPUT", "created_at": ts, "content": "Visible user question"}),
        (4, {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": ts, "content": "Visible answer"}),
    ]
    ag_turns, _ = parse_antigravity_records(ag_records, conversation_id="conv1", path=tmp_path / "t.jsonl")
    assert [t.content["text"] for t in ag_turns] == ["Visible user question", "Visible answer"]

    # Codex filename-UUID rollout WITHOUT session_meta (own == False) still suppresses handoff turns
    sid = "dddddddd-dddd-4ddd-addd-dddddddddddd"
    codex_path = tmp_path / f"rollout-{sid}.jsonl"
    rows = [
        {
            "type": "event_msg",
            "timestamp": ts,
            "payload": {
                "type": "item_completed",
                "thread_id": sid,
                "item": {"id": "u1", "type": "UserMessage", "content": [{"type": "text", "text": enveloped_dispatch}]},
            },
        },
        {
            "type": "event_msg",
            "timestamp": ts,
            "payload": {
                "type": "item_completed",
                "thread_id": sid,
                "item": {"id": "a1", "type": "AgentMessage", "content": [{"type": "text", "text": "Leaked curator reply"}]},
            },
        },
        {
            "type": "event_msg",
            "timestamp": ts,
            "payload": {"type": "task_started", "thread_id": sid, "turn_id": "t2"},
        },
        {
            "type": "event_msg",
            "timestamp": ts,
            "payload": {
                "type": "item_completed",
                "thread_id": sid,
                "item": {"id": "u2", "type": "UserMessage", "content": [{"type": "text", "text": "Normal prompt"}]},
            },
        },
        {
            "type": "event_msg",
            "timestamp": ts,
            "payload": {
                "type": "item_completed",
                "thread_id": sid,
                "item": {"id": "a2", "type": "AgentMessage", "content": [{"type": "text", "text": "Normal reply"}]},
            },
        },
    ]
    codex_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    codex_turns = parse_codex_file(codex_path)
    assert [t.content["text"] for t in codex_turns] == ["Normal prompt", "Normal reply"]


def test_opencode_non_text_part_before_text_recovers_late_reply(tmp_path: Path) -> None:
    db_path = tmp_path / "opencode.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE session (id TEXT PRIMARY KEY, project_id TEXT, directory TEXT, parent_id TEXT);
        CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT);
        CREATE TABLE part (id TEXT PRIMARY KEY, session_id TEXT, message_id TEXT, time_created INTEGER, data TEXT);
        """
    )
    conn.execute("INSERT INTO session VALUES ('s1', 'p1', '/tmp/proj', NULL)")
    # Assistant m1 has step-start & tool parts BEFORE its text part arrives (no time.completed yet)
    conn.execute(
        "INSERT INTO message VALUES ('m1', 's1', 1000, ?)",
        (json.dumps({"role": "assistant", "time": {"created": 1000}}),),
    )
    conn.execute(
        "INSERT INTO part VALUES ('p1', 's1', 'm1', 1001, ?)",
        (json.dumps({"type": "step-start"}),),
    )
    conn.execute(
        "INSERT INTO part VALUES ('p2', 's1', 'm1', 1002, ?)",
        (json.dumps({"type": "tool", "name": "read_file"}),),
    )
    # Completed tool-only message m_done (with time.completed set) should NOT stay pending forever
    conn.execute(
        "INSERT INTO message VALUES ('m_done', 's1', 1005, ?)",
        (json.dumps({"role": "assistant", "time": {"created": 1005, "completed": 1006}, "finish": "tool-calls"}),),
    )
    conn.execute(
        "INSERT INTO part VALUES ('p_done', 's1', 'm_done', 1005, ?)",
        (json.dumps({"type": "tool", "name": "grep"}),),
    )
    # Newer message m2 arrives in the same session, advancing rowid & next_tails
    conn.execute(
        "INSERT INTO message VALUES ('m2', 's1', 2000, ?)",
        (json.dumps({"role": "user", "time": {"created": 2000}}),),
    )
    conn.execute(
        "INSERT INTO part VALUES ('p3', 's1', 'm2', 2001, ?)",
        (json.dumps({"type": "text", "text": "Queued follow-up"}),),
    )
    conn.commit()

    store = HubStore(tmp_path / "hub")
    col = AIChatCollector(AIChatPaths(opencode_db=db_path, enabled_providers={"opencode"}))
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)

    r1 = run_collector(col, sink, cps)
    assert r1.created == 1
    assert r1.to_dict()["gaps"] == {"opencode": {"pending_bodies": 1}}

    # Late text part lands for m1
    conn.execute(
        "INSERT INTO part VALUES ('p4', 's1', 'm1', 2010, ?)",
        (json.dumps({"type": "text", "text": "Final assistant reply after tool calls"}),),
    )
    conn.commit()
    _bump_mtime(db_path)

    r2 = run_collector(col, sink, cps)
    assert r2.created == 1
    assert not r2.to_dict()["has_gaps"]
    texts = {r["body_text"] for r in store.list_raw(sources=["ai_chat"], agent=False)}
    assert texts == {"Queued follow-up", "Final assistant reply after tool calls"}
    conn.close()
    store.close()


def test_cursor_tool_call_and_empty_assistant_bubble_does_not_pin_committed(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "cursor.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value TEXT)")
    headers = {
        "composerId": "c1",
        "fullConversationHeadersOnly": [
            {"bubbleId": "b0"},
            {"bubbleId": "b1"},
            {"bubbleId": "b2"},
            {"bubbleId": "b3"},
        ],
    }
    conn.execute("INSERT INTO cursorDiskKV VALUES ('composerData:c1', ?)", (json.dumps(headers),))
    conn.execute(
        "INSERT INTO cursorDiskKV VALUES ('bubbleId:c1:b0', ?)",
        (json.dumps({"bubbleId": "b0", "type": 1, "text": "Fix bug", "createdAt": 1700000001000}),),
    )
    conn.execute(
        "INSERT INTO cursorDiskKV VALUES ('bubbleId:c1:b1', ?)",
        (json.dumps({"bubbleId": "b1", "type": 2, "text": "", "toolFormerData": {"name": "grep"}}),),
    )
    conn.execute(
        "INSERT INTO cursorDiskKV VALUES ('bubbleId:c1:b2', ?)",
        (json.dumps({"bubbleId": "b2", "type": 2, "text": ""}),),
    )
    conn.execute(
        "INSERT INTO cursorDiskKV VALUES ('bubbleId:c1:b3', ?)",
        (json.dumps({"bubbleId": "b3", "type": 2, "text": "Done fixing", "createdAt": 1700000004000}),),
    )
    conn.commit()

    store = HubStore(tmp_path / "hub")
    col = AIChatCollector(AIChatPaths(cursor_global_db=db_path, enabled_providers={"cursor"}))
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)

    r1 = run_collector(col, sink, cps)
    assert r1.created == 2
    assert not r1.to_dict()["has_gaps"]
    cp = cps.get("ai_chat", f"cursor:{db_path}")
    assert cp is not None and cp["cursor"]["composer_counts"]["c1"] == 4

    # Touch DB without adding bubbles -> zero re-emissions!
    _bump_mtime(db_path)
    r2 = run_collector(col, sink, cps)
    assert r2.events_emitted == 0
    assert not r2.to_dict()["has_gaps"]
    conn.close()
    store.close()


def test_ai_chat_live_append_saves_consistent_size_and_mtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_dir = tmp_path / "codex"
    codex_dir.mkdir()
    sid = "eeeeeeee-eeee-4eee-aeee-eeeeeeeeeeee"
    rollout = codex_dir / f"rollout-{sid}.jsonl"
    ts = datetime.now(UTC).isoformat()
    line0 = json.dumps({"type": "session_meta", "timestamp": ts, "payload": {"id": sid}}) + "\n"
    line1 = json.dumps({"type": "event_msg", "timestamp": ts, "payload": {"type": "user_message", "message": "First"}}) + "\n"
    line2 = json.dumps({"type": "event_msg", "timestamp": ts, "payload": {"type": "agent_message", "message": "Second"}}) + "\n"
    rollout.write_text(line0 + line1, encoding="utf-8")

    orig_parse = ai_collector_mod.parse_codex_file

    def _append_then_parse(path: Path, *args: Any, **kwargs: Any):
        # Simulate live append occurring between _start_read and parse_codex_file reading EOF
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line2)
        return orig_parse(path, *args, **kwargs)

    store = HubStore(tmp_path / "hub")
    col = AIChatCollector(AIChatPaths(codex_sessions=codex_dir, enabled_providers={"codex"}))
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)

    with monkeypatch.context() as mp:
        mp.setattr(ai_collector_mod, "parse_codex_file", _append_then_parse)
        r1 = run_collector(col, sink, cps)
    assert r1.created == 2
    cp = cps.get("ai_chat", f"codex:{rollout}")
    assert cp is not None
    st_now = rollout.stat()
    assert cp["byte_offset"] == cp["file_size"] == st_now.st_size
    assert cp["mtime_ns"] == st_now.st_mtime_ns

    # Next quiescent sync hits O(1) unchanged instead of re-parsing from byte 0
    r2 = run_collector(col, sink, cps)
    assert r2.sources_unchanged == 1 and r2.events_emitted == 0
    store.close()


def test_ai_chat_sqlite_stores_reject_symlinks(tmp_path: Path) -> None:
    real_cursor = tmp_path / "real_cursor.db"
    conn = sqlite3.connect(real_cursor)
    conn.execute("CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    conn.close()
    sym_cursor = tmp_path / "sym_cursor.db"
    sym_cursor.symlink_to(real_cursor)

    oc_db = tmp_path / "opencode.db"
    oc = sqlite3.connect(oc_db)
    oc.executescript(
        """
        CREATE TABLE session (id TEXT PRIMARY KEY, project_id TEXT, directory TEXT, parent_id TEXT);
        CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT);
        CREATE TABLE part (id TEXT PRIMARY KEY, session_id TEXT, message_id TEXT, time_created INTEGER, data TEXT);
        """
    )
    oc.commit()
    oc.close()
    outside_wal = tmp_path / "outside_wal"
    outside_wal.write_bytes(b"fake")
    Path(f"{oc_db}-wal").symlink_to(outside_wal)

    store = HubStore(tmp_path / "hub")
    col = AIChatCollector(
        AIChatPaths(
            cursor_global_db=sym_cursor,
            opencode_db=oc_db,
            enabled_providers={"cursor", "opencode"},
        )
    )
    rep = run_collector(col, DirectHubSink(store), HubCheckpointStore(store))
    assert rep.events_emitted == 0
    assert rep.skipped_errors == 2
    assert "cursor" in rep.gaps and "opencode" in rep.gaps
    store.close()


def test_capture_conversations_cursor_opencode_supports_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "opencode.db"
    ts = int((datetime.now(UTC) - timedelta(minutes=5)).timestamp() * 1000)
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE session (id TEXT PRIMARY KEY, project_id TEXT, directory TEXT, parent_id TEXT);
        CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT);
        CREATE TABLE part (id TEXT PRIMARY KEY, session_id TEXT, message_id TEXT, time_created INTEGER, data TEXT);
        """
    )
    conn.execute("INSERT INTO session VALUES ('s1', 'p1', '/tmp/proj', NULL)")
    for i in range(40):
        conn.execute(
            "INSERT INTO message VALUES (?, 's1', ?, ?)",
            (f"m{i}", ts + i, json.dumps({"role": "user", "time": {"created": ts + i}})),
        )
        conn.execute(
            "INSERT INTO part VALUES (?, 's1', ?, ?, ?)",
            (f"p{i}", f"m{i}", ts + i, json.dumps({"type": "text", "text": f"msg {i}"})),
        )
    conn.commit()
    conn.close()

    store = HubStore(tmp_path / "hub")
    paths = AIChatPaths(opencode_db=db_path, enabled_providers={"opencode"})
    col = AIChatCollector(paths)
    assert run_collector(col, DirectHubSink(store), HubCheckpointStore(store)).created == 40

    stop = threading.Event()
    orig_parse = capture_conversations.parsers.parse_opencode_db

    def _cancel_mid_scan(*args: Any, **kwargs: Any):
        assert kwargs.get("conn") is not None  # Snapshot connection used, not live host DB
        assert callable(kwargs.get("check_cancel"))
        stop.set()
        return orig_parse(*args, **kwargs)

    monkeypatch.setattr(capture_conversations.parsers, "parse_opencode_db", _cancel_mid_scan)
    hub_conn = sqlite3.connect(store.db_path)
    hub_conn.row_factory = sqlite3.Row
    try:
        with capture_audit.stop_comparison_on(stop), pytest.raises(capture_audit._Blocked):
            capture_conversations.compare(
                store.data_dir,
                hub_conn,
                ts - 10_000,
                ts + 100_000,
                7,
                "opencode",
                lambda **_kw: AIChatCollector(paths),
            )
    finally:
        hub_conn.close()
    store.close()


# ---------------------------------------------------------------------------
# P2/P3: service.py, browser.py, chat.py, web_reader.py
# ---------------------------------------------------------------------------
def test_service_wheel_version_sort_atomic_plist_and_uri_escaping(tmp_path: Path) -> None:
    w9 = tmp_path / "context_instrumentality-0.5.0b9-py3-none-any.whl"
    w10 = tmp_path / "context_instrumentality-0.5.0b10-py3-none-any.whl"
    w_final = tmp_path / "context_instrumentality-0.5.0-py3-none-any.whl"
    for p in (w9, w10, w_final):
        p.write_bytes(b"whl")
    ordered = sorted([w10, w9, w_final], key=_wheel_version_key)
    assert [p.name for p in ordered] == [w9.name, w10.name, w_final.name]

    # Atomic plist write + symlink rejection
    plist_ok = tmp_path / "com.rawmemory.test.plist"
    _atomic_write_plist(plist_ok, {"Label": "com.rawmemory.test", "RunAtLoad": True})
    assert plistlib.loads(plist_ok.read_bytes())["Label"] == "com.rawmemory.test"

    sym_plist = tmp_path / "sym.plist"
    sym_plist.symlink_to(plist_ok)
    with pytest.raises(OSError, match="symlinked"):
        _atomic_write_plist(sym_plist, {"Label": "evil"})

    # Paths with '#' and '?' work with .as_uri() + "?mode=ro"
    special_dir = tmp_path / "hub#1?test=ok"
    store = HubStore(special_dir)
    inv = _hub_inventory(special_dir)
    assert inv["db_exists"] is True
    cov = summarize_browser_markdown_coverage(special_dir / "hub.sqlite3")
    assert cov["total_events"] == 0
    store.close()


def test_chat_zip_bomb_symlink_guards_and_neutral_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. ZIP bomb exceeding real decompressed byte cap is skipped safely
    monkeypatch.setattr(chat_mod, "_MAX_ZIP_MEMBER_BYTES", 256)
    zip_path = tmp_path / "bomb.zip"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("huge.txt", "Alice 2026-12-20 10:00\n" + ("A" * 2048))
        zf.writestr("small.txt", "Alice 2026-12-20 10:00\nHello\nBob 2026-12-20 10:01\nWorld")
    zip_path.write_bytes(buf.getvalue())
    evs = chat_mod.parse_chat_export_file(zip_path)
    assert len(evs) == 2
    assert {e.content["text"] for e in evs} == {"Hello", "World"}

    # 2. Symlinked chat archive rejected by parse_chat_export_file and skipped by ChatInboxCollector
    inbox = tmp_path / "chat_inbox"
    inbox.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("Alice 2026-12-20 10:00\nSecret\nBob 2026-12-20 10:01\nReply", encoding="utf-8")
    sym = inbox / "linked.txt"
    sym.symlink_to(outside)
    with pytest.raises(OSError, match="symlink"):
        chat_mod.parse_chat_export_file(sym)
    col = chat_mod.ChatInboxCollector(inbox_dir=inbox)
    assert col._discover_files() == []

    # 3. Neutral helpers & generic desktop JSON defaults to neutral 'im.chat'
    generic_json = tmp_path / "desktop_export.json"
    generic_json.write_text(
        json.dumps(
            {
                "name": "Team Room",
                "type": "private_group",
                "id": 999,
                "messages": [
                    {"id": 1, "type": "message", "date_unixtime": "1766220000", "from": "Alice", "text": "Ship it"}
                ],
            }
        ),
        encoding="utf-8",
    )
    gen_evs = chat_mod.parse_chat_export_file(generic_json)
    assert len(gen_evs) == 1
    assert gen_evs[0].source == "im.chat"
    assert chat_mod.looks_like_chat_thread("Alice 2026-12-20 10:00\nHi\nBob 2026-12-20 10:01\nHey") is True


def test_web_reader_pinned_https_closes_raw_sock_on_ssl_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_sock = MagicMock()
    monkeypatch.setattr(socket, "create_connection", lambda *a, **kw: fake_sock)
    conn = _PinnedHTTPSConnection("example.com", 443, pinned_ips=["93.184.216.34"])
    fake_ctx = MagicMock()
    fake_ctx.wrap_socket.side_effect = ssl.SSLError("certificate verify failed")
    conn._context = fake_ctx

    with pytest.raises(ssl.SSLError):
        conn.connect()
    fake_sock.close.assert_called_once()
