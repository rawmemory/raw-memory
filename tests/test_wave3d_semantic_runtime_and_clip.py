"""Wave 3D tests: [semantic] isolated runtime provisioning, ctx-08 AXDocument & Clipboard<->Window-Span correlation."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest

from context_collectors import service as service_mod
from context_collectors.clipcontext import (
    ClipContextCollector,
    _item_to_event,
    _merge_query_ranges,
    _WindowContextIndex,
    _WindowSpan,
)
from context_collectors.runtime import (
    DirectHubSink,
    HttpHubSink,
    HubCheckpointStore,
    run_collector,
)
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore

REPO_ROOT = Path(__file__).resolve().parents[1]
FOCUS_SWIFT_PATH = REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp/NativeFocusSensor.swift"


def _make_fake_repo_with_wheel(tmp_path: Path, version: str = "0.5.0b9") -> tuple[Path, Path]:
    fake_repo = tmp_path / "repo"
    (fake_repo / "pyproject.toml").parent.mkdir(parents=True, exist_ok=True)
    (fake_repo / "pyproject.toml").write_text("[project]\nname='context-instrumentality'\n", encoding="utf-8")
    whl_dir = fake_repo / "dist" / "deliverables" / "python"
    whl_dir.mkdir(parents=True, exist_ok=True)
    whl = whl_dir / f"context_instrumentality-{version}-py3-none-any.whl"
    whl.write_bytes(b"synthetic-wheel")
    return fake_repo, whl


def _write_raw_archive(
    root: Path,
    *,
    revision: int,
    items: list[dict[str, Any]],
    device_id: str = "mac-w3d",
) -> Path:
    raw_dir = root / "Raw"
    chunks_dir = raw_dir / "chunks"
    chunks_dir.mkdir(parents=True, exist_ok=True)
    chunk_bytes = json.dumps(
        {"schemaVersion": 1, "deviceID": device_id, "revision": revision, "items": items}
    ).encode("utf-8")
    chunk_path = chunks_dir / "00000000.json"
    chunk_path.write_bytes(chunk_bytes)
    manifest_path = raw_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schemaVersion": 2,
                "deviceID": device_id,
                "archiveID": "arch-w3d",
                "revision": revision,
                "itemCount": len(items),
                "chunks": [
                    {
                        "file": "chunks/00000000.json",
                        "sha256": hashlib.sha256(chunk_bytes).hexdigest(),
                        "itemCount": len(items),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return manifest_path


# ---------------------------------------------------------------------------
# 1. W3D-4: Provision `[semantic]` in `install_isolated_runtime()`
# ---------------------------------------------------------------------------


def test_pyproject_declares_semantic_and_audio_optional_extras() -> None:
    pyproj = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    extras = pyproj["project"]["optional-dependencies"]
    sem_deps = " ".join(extras["semantic"])
    audio_deps = " ".join(extras["audio"])
    assert "fastembed" in sem_deps
    assert "numpy" in sem_deps
    assert "socksio" in sem_deps
    assert "sherpa-onnx" in audio_deps
    assert "numpy" in audio_deps


def test_install_isolated_runtime_provisions_semantic_and_audio_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    fake_repo, fake_whl = _make_fake_repo_with_wheel(tmp_path)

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

    res = service_mod.install_isolated_runtime(
        data_dir=data_dir,
        repo_root=fake_repo,
        install_audio_asr=True,
    )
    assert res["install_target"] == str(fake_whl)
    assert res["asr_requested"] is True
    assert res["asr_installed"] is True
    assert res["asr_install_error"] is None
    assert res["semantic_requested"] is True
    assert res["semantic_installed"] is True
    assert res["semantic_error"] is None
    assert any(f"{fake_whl}[audio]" in c for c in calls)
    assert any(f"{fake_whl}[semantic]" in c for c in calls)


def test_install_isolated_runtime_semantic_fail_open_offline_and_independent_of_audio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "data"
    fake_repo, _ = _make_fake_repo_with_wheel(tmp_path)

    def _fake_semantic_offline(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1] == "venv":
            py = Path(cmd[-1]) / "bin" / "python"
            py.parent.mkdir(parents=True, exist_ok=True)
            py.write_text("#!/bin/sh\n", encoding="utf-8")
        if any(str(arg).endswith("[semantic]") for arg in cmd):
            raise subprocess.CalledProcessError(1, cmd, stderr="offline: cannot resolve fastembed/onnxruntime")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(service_mod.shutil, "which", lambda name: "/usr/bin/uv" if name == "uv" else None)
    monkeypatch.setattr(service_mod.subprocess, "run", _fake_semantic_offline)

    res = service_mod.install_isolated_runtime(
        data_dir=data_dir,
        repo_root=fake_repo,
        install_audio_asr=True,
    )
    assert res["asr_installed"] is True
    assert res["asr_install_error"] is None
    assert res["semantic_requested"] is True
    assert res["semantic_installed"] is False
    assert "fastembed" in (res["semantic_error"] or "")
    captured = capsys.readouterr()
    assert "[semantic]" in captured.err

    # Reverse: [audio] fails offline, [semantic] STILL succeeds independently!
    def _fake_audio_offline(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if any(str(arg).endswith("[audio]") for arg in cmd):
            raise subprocess.CalledProcessError(1, cmd, stderr="offline: sherpa-onnx missing")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(service_mod.subprocess, "run", _fake_audio_offline)
    res2 = service_mod.install_isolated_runtime(
        data_dir=data_dir,
        repo_root=fake_repo,
        install_audio_asr=True,
    )
    assert res2["asr_installed"] is False
    assert "sherpa-onnx" in (res2["asr_install_error"] or "")
    assert res2["semantic_requested"] is True
    assert res2["semantic_installed"] is True
    assert res2["semantic_error"] is None

    # Explicit opt-out (`install_semantic=False`) skips [semantic] cleanly
    seen_opt_out: list[list[str]] = []

    def _fake_track(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_opt_out.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(service_mod.subprocess, "run", _fake_track)
    res3 = service_mod.install_isolated_runtime(
        data_dir=data_dir,
        repo_root=fake_repo,
        install_audio_asr=False,
        install_semantic=False,
    )
    assert res3["semantic_requested"] is False
    assert res3["semantic_installed"] is False
    assert res3["semantic_error"] is None
    assert not any(any(str(a).endswith("[semantic]") for a in c) for c in seen_opt_out)


def test_install_macos_services_existing_runtime_reports_semantic_receipt_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    agents_dir = tmp_path / "agents"
    iso_bin = data_dir / "runtime" / "bin"
    iso_bin.mkdir(parents=True)
    for exe in ("raw-memory-eval", "raw-collectors", "raw-memory"):
        p = iso_bin / exe
        p.write_text("#!/bin/sh\n", encoding="utf-8")
        p.chmod(0o755)

    monkeypatch.setattr(service_mod, "_find_repo_root", lambda: None)
    res = service_mod.install_macos_services(
        data_dir=data_dir,
        agents_dir=agents_dir,
        load=False,
        use_isolated_runtime=True,
    )
    rt = res["isolated_runtime"]
    assert rt is not None
    assert rt["install_target"] == "existing_runtime"
    assert "semantic_requested" in rt
    assert isinstance(rt["semantic_installed"], bool)
    assert rt["semantic_error"] is None


# ---------------------------------------------------------------------------
# 2. `clipcontext.py`: `_merge_query_ranges`, `_WindowSpan`, `_WindowContextIndex`
# ---------------------------------------------------------------------------


def test_merge_query_ranges_clusters_newest_first_and_caps_max_ranges() -> None:
    assert _merge_query_ranges([]) == []

    # Nearby timestamps within merge gap collapse into a single span
    base = 1_790_000_000_000
    merged = _merge_query_ranges(
        [base, base + 60_000, base + 120_000],
        pad_before_ms=10_000,
        pad_after_ms=20_000,
        merge_gap_ms=100_000,
    )
    assert merged == [(base - 10_000, base + 140_000)]

    # > max_ranges disjoint days keep ONLY the newest max_ranges in newest-first order
    day_ms = 86_400_000
    many = [base + idx * day_ms for idx in range(25)]
    capped = _merge_query_ranges(many, max_ranges=4)
    assert len(capped) == 4
    # Newest cluster (idx=24) comes first, then 23, 22, 21
    assert capped[0][0] > capped[1][0] > capped[2][0] > capped[3][0]
    assert capped[0][0] == many[-1] - 60_000


def test_window_context_index_causal_order_and_bundle_conflict_guards() -> None:
    base = 1_798_000_000_000
    spans = [
        _WindowSpan(
            event_id="win-past-cursor",
            t_start=base,
            t_end=base + 60_000,
            app_name="Cursor",
            app_bundle="com.todesktop.cursor",
            window_title="design.md — alpha",
            document_name="design.md",
            document_path="~/workspaces/alpha/design.md",
            document_project="alpha",
            project="alpha",
        ),
        _WindowSpan(
            event_id="win-same-rolling",
            t_start=base + 61_000,
            t_end=base + 70_000,
            app_name="Cursor",
            app_bundle="com.todesktop.cursor",
            window_title="design.md — alpha",
            document_name="design.md",
            document_path="~/workspaces/alpha/design.md",
            document_project="alpha",
            project="alpha",
        ),
        _WindowSpan(
            event_id="win-target-notes",
            t_start=base + 65_000,
            t_end=base + 110_000,
            app_name="Notes",
            app_bundle="com.apple.Notes",
            window_title="Release Checklist",
            document_name="Release Checklist.md",
            document_path="",
            document_project="",
            project="",
        ),
        _WindowSpan(
            event_id="win-future-same-bundle",
            t_start=base + 125_000,
            t_end=base + 180_000,
            app_name="Safari",
            app_bundle="com.apple.Safari",
            window_title="Future Safari Page",
            document_name="future.html",
            document_path="https://example.com/future.html",
            document_project="",
            project="",
        ),
    ]
    idx = _WindowContextIndex(spans, target_switch_window_ms=90_000)

    # 1. Causal copy at t=base+60s from Cursor -> matches win-past-cursor as source, skips same-app
    #    rolling slice, and attributes win-target-notes (+5s) as target!
    res = idx.lookup(base + 60_000, app_bundle="com.todesktop.cursor")
    assert res is not None
    assert res["source_window_event_id"] == "win-past-cursor"
    assert res["source_app"] == "Cursor"
    assert res["source_document"] == "design.md"
    assert res["source_project"] == "alpha"
    assert res["target_window_event_id"] == "win-target-notes"
    assert res["target_app"] == "Notes"
    assert res["target_switch_delay_ms"] == 5_000

    # 2. Causal time invariant: a window starting AFTER t_copy_ms (t=base+125s) MUST NEVER be
    #    attributed as the source of an earlier Safari copy at t=base+120s (and same-bundle
    #    Safari window is also not a distinct post-copy target -> None)!
    future_check = idx.lookup(base + 120_000, app_bundle="com.apple.Safari")
    assert future_check is None

    # 3. Bundle conflict guard: Safari copy at t=base+30s MUST NOT inherit Cursor's span as source!
    conflict = idx.lookup(base + 30_000, app_bundle="com.apple.Safari")
    assert conflict is not None
    assert "source_window_event_id" not in conflict
    assert "source_app" not in conflict
    assert conflict["target_window_event_id"] == "win-same-rolling"

    # 4. Target window strictly causal: a window with t_start == t_copy_ms is NOT a post-copy switch!
    at_notes_start = idx.lookup(base + 65_000, app_bundle="com.todesktop.cursor")
    assert at_notes_start is not None
    assert at_notes_start.get("target_window_event_id") != "win-target-notes"


def test_window_context_index_from_sink_privacy_expiry_and_device_isolation(tmp_path: Path) -> None:
    aliases = ("uuid-local-mac", "Local Studio Mac", "local-studio")
    store = HubStore(tmp_path / "hub_idx", local_device_aliases=aliases)
    sink = DirectHubSink(store)
    base = now_ms() - 120_000

    # Non-DirectHubSink fails gracefully -> None
    http_sink = HttpHubSink("http://127.0.0.1:1", spool_dir=tmp_path / "spool")
    assert (
        _WindowContextIndex.from_sink(
            http_sink,
            [{"id": "c1", "firstCopiedAt": base + 20_000, "lastCopiedAt": base + 20_000}],
            device_id="uuid-local-mac",
        )
        is None
    )

    # Seed: (1) local_only window -> MUST NOT enter index
    store.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=base,
            t_end=base + 50_000,
            actor="self",
            device_id="Local Studio Mac",
            content={"title": "Mail: Secret Payroll", "text": "[Mail] Secret Payroll"},
            context={
                "app_name": "Mail",
                "app_bundle": "com.apple.mail",
                "window_title": "Secret Payroll",
            },
            provenance=Provenance(connector="focus-for-agent/macos-app", source_id="w-private"),
            privacy=Privacy(tier="local_only"),
        )
    )
    # (2) Expired shareable window -> MUST NOT enter index
    store.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=base,
            t_end=base + 50_000,
            actor="self",
            device_id="Local Studio Mac",
            valid_until=base + 1_000,
            content={"title": "Cursor: expired.md", "text": "[Cursor] expired.md"},
            context={
                "app_name": "Cursor",
                "app_bundle": "com.todesktop.cursor",
                "window_title": "expired.md",
                "document_name": "expired.md",
            },
            provenance=Provenance(connector="focus-for-agent/macos-app", source_id="w-expired"),
            privacy=Privacy(tier="shareable"),
        )
    )
    # (3) Remote device window -> MUST stay isolated from local mac
    store.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=base,
            t_end=base + 50_000,
            actor="self",
            device_id="remote-mac-other",
            content={"title": "Cursor: remote.md", "text": "[Cursor] remote.md"},
            context={
                "app_name": "Cursor",
                "app_bundle": "com.todesktop.cursor",
                "window_title": "remote.md",
                "document_name": "remote.md",
            },
            provenance=Provenance(connector="focus-for-agent/macos-app", source_id="w-remote"),
            privacy=Privacy(tier="shareable"),
        )
    )
    # (4) Shareable local window with sensitive .env document_path & URL token in title ->
    #     sensitive path fails closed (no fallback to raw document_name) and URL token scrubbed!
    good_win = store.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=base,
            t_end=base + 55_000,
            actor="self",
            device_id="Local Studio Mac",
            project="proj-w3d",
            content={"title": "Cursor: workspace", "text": "[Cursor] workspace"},
            context={
                "app_name": "Cursor",
                "app_bundle": "com.todesktop.cursor",
                "window_title": "Review https://example.com/cb?access_token=topsecret123&ok=1",
                "document_path": "file:///Users/alice/app/.env",
                "document_name": ".env",
            },
            provenance=Provenance(connector="focus-for-agent/macos-app", source_id="w-local-good"),
            privacy=Privacy(tier="shareable"),
        )
    )

    items = [
        {
            "id": "clip-1",
            "application": "com.todesktop.cursor",
            "firstCopiedAt": base + 30_000,
            "lastCopiedAt": base + 30_000,
            "contents": [{"type": "public.utf8-plain-text", "text": "hello"}],
        }
    ]
    idx = _WindowContextIndex.from_sink(
        sink,
        items,
        device_id="uuid-local-mac",
        local_device_aliases=aliases,
    )
    assert idx is not None
    found = idx.lookup(base + 30_000, app_bundle="com.todesktop.cursor")
    assert found is not None
    assert found["source_window_event_id"] == good_win["event"]["id"]
    assert found["source_app"] == "Cursor"
    assert "source_document" not in found
    assert "source_document_path" not in found
    assert "topsecret123" not in found.get("source_window_title", "")
    assert "ok=1" in found.get("source_window_title", "")
    assert "Secret Payroll" not in json.dumps(found)
    assert "expired.md" not in json.dumps(found)
    assert "remote.md" not in json.dumps(found)
    store.close()


def test_clipcontext_item_to_event_and_revocable_sync_with_explicit_doc_and_window_ctx(
    tmp_path: Path,
) -> None:
    store = HubStore(tmp_path / "hub_sync")
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)
    device_id = "mac-w3d-sync"
    base_ms = 1_798_100_000_000

    # Direct unit test of `_item_to_event` with window_ctx (verifies links, trail, URL scrubbing)
    ev = _item_to_event(
        {
            "id": "direct-1",
            "application": "com.todesktop.cursor",
            "firstCopiedAt": base_ms + 30_000,
            "lastCopiedAt": base_ms + 30_000,
            "contents": [{"type": "public.utf8-plain-text", "text": "Copied architecture paragraph"}],
        },
        device_id=device_id,
        locator_prefix="clipcontext://Agent/clipboard.json",
        window_ctx={
            "source_app": "Cursor",
            "source_window_title": "Spec https://example.com/p?token=tok_drop_1&v=2",
            "source_document": "spec.md",
            "source_document_path": "~/workspaces/demo/spec.md",
            "source_project": "demo",
            "source_window_event_id": "ev_win_src",
            "target_app": "Notes",
            "target_app_bundle": "com.apple.Notes",
            "target_window_title": "Draft https://example.com/n?access_token=tok_drop_2",
            "target_document": "draft.md",
            "target_switch_delay_ms": 4_500,
            "target_window_event_id": "ev_win_dst",
        },
    )
    assert ev is not None
    assert ev.project == "demo"
    assert ev.context["source_app"] == "Cursor"
    assert ev.context["source_document"] == "spec.md"
    assert ev.context["source_window_event_id"] == "ev_win_src"
    assert ev.context["target_app"] == "Notes"
    assert ev.context["workflow_trail"] == "Cursor (spec.md) -> Notes (draft.md) (+4.5s)"
    assert "tok_drop_1" not in ev.context["source_window_title"]
    assert "tok_drop_2" not in ev.context["target_window_title"]
    assert {(ln.target_id, ln.relation) for ln in ev.links} == {
        ("ev_win_src", "copied_from_window"),
        ("ev_win_dst", "switched_to_window"),
    }

    # Explicit item sourceDocument is NOT overwritten by window_ctx AND survives Hub ingest!
    src_win = store.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=base_ms,
            t_end=base_ms + 60_000,
            actor="self",
            device_id=device_id,
            content={"title": "Cursor: workspace", "text": "[Cursor] workspace"},
            context={
                "app_name": "Cursor",
                "app_bundle": "com.todesktop.cursor",
                "window_title": "workspace",
            },
            provenance=Provenance(connector="focus-for-agent/macos-app", source_id="win-explicit-guard"),
            privacy=Privacy(tier="shareable"),
        )
    )
    snap_path = tmp_path / "clipboard.json"
    snap_path.write_text(
        json.dumps(
            {
                "deviceID": device_id,
                "revision": 1,
                "items": [
                    {
                        "id": "snap-explicit-doc",
                        "application": "com.todesktop.cursor",
                        "sourceDocument": "file:///Users/alice/workspaces/my-app/README.md",
                        "firstCopiedAt": base_ms + 30_000,
                        "lastCopiedAt": base_ms + 30_000,
                        "contents": [{"type": "public.utf8-plain-text", "text": "Snapshot copy text"}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    col = ClipContextCollector(
        snapshot_path=snap_path,
        raw_manifest_path=tmp_path / "missing_manifest.json",
    )
    rep = run_collector(col, sink, cps)
    assert rep.status == "ok" and rep.created == 1
    row = store.list_raw(sources=["clipboard"], agent=True)[0]
    assert row["context"]["source_document"] == "README.md"
    assert row["context"]["source_document_path"] == "~/workspaces/my-app/README.md"
    assert row["context"]["source_window_event_id"] == src_win["event"]["id"]

    # Revocable projection check on Raw manifest sync: deleting the window hides its title immediately
    win_rev = store.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=base_ms + 200_000,
            t_end=base_ms + 260_000,
            actor="self",
            device_id=device_id,
            content={"title": "Preview: EphemeralTitle.pdf", "text": "[Preview] EphemeralTitle.pdf"},
            context={
                "app_name": "Preview",
                "app_bundle": "com.apple.Preview",
                "window_title": "EphemeralTitle.pdf",
                "document_name": "EphemeralTitle.pdf",
                "document_path": "~/Documents/Review/EphemeralTitle.pdf",
            },
            provenance=Provenance(connector="focus-for-agent/macos-app", source_id="win-revocable"),
            privacy=Privacy(tier="shareable"),
        )
    )
    manifest_path = _write_raw_archive(
        tmp_path,
        revision=1,
        device_id=device_id,
        items=[
            {
                "id": "clip-revocable-1",
                "application": "com.apple.Preview",
                "firstCopiedAt": base_ms + 230_000,
                "lastCopiedAt": base_ms + 230_000,
                "contents": [{"type": "public.utf8-plain-text", "text": "Excerpt from PDF"}],
            }
        ],
    )
    col_raw = ClipContextCollector(
        snapshot_path=tmp_path / "missing_snap.json",
        raw_manifest_path=manifest_path,
    )
    assert run_collector(col_raw, sink, cps).created == 1
    clip_row = next(
        r for r in store.list_raw(sources=["clipboard"], agent=True) if r["provenance"]["source_id"].endswith(":clip-revocable-1")
    )
    assert clip_row["context"]["source_document"] == "EphemeralTitle.pdf"
    # Stored raw_events.event_json must NEVER archive the window's revocable label
    with store._tx(False) as conn:
        raw_json = conn.execute("SELECT event_json FROM raw_events WHERE id=?", (clip_row["id"],)).fetchone()[0]
    assert "EphemeralTitle.pdf" not in raw_json
    # Deleting the window immediately removes the projected label
    store.delete_raw(win_rev["event"]["id"])
    after = store.get_raw(clip_row["id"], agent=True)
    assert "EphemeralTitle.pdf" not in json.dumps(after)
    store.close()


# ---------------------------------------------------------------------------
# 3. `NativeFocusSensor.swift`: Passive AXDocument + 50ms Timeout + Privacy/Thread Guards
# ---------------------------------------------------------------------------


def test_native_focus_sensor_ctx08_document_metadata_passive_ax_and_wave3a_guards() -> None:
    swift = FOCUS_SWIFT_PATH.read_text(encoding="utf-8")

    # Ported ctx-08 DocumentMetadata + sanitizeAXDocument + project inference + idle/screen-lock guards
    for required in (
        "struct DocumentMetadata: Equatable",
        "static func sanitizeAXDocument(_ raw: String?) -> DocumentMetadata?",
        "inferProjectFromDocPath(",
        "inferProjectFromWindow(",
        "isSensitiveDocumentName(",
        "isSensitiveURLPathSegment(",
        "axMessagingTimeoutSec: Float = 0.05",
        "AXUIElementSetMessagingTimeout",
        "kAXDocumentAttribute",
        "com.apple.screenIsLocked",
        "com.apple.screenIsUnlocked",
        "sessionDidResignActiveNotification",
        "sessionDidBecomeActiveNotification",
        "onScreenLockChanged(",
        "active_dwell_ms",
        "idle_ms",
        "wall_dwell_ms",
        "ongoingIdleMs",
        "includeOngoingIdle",
    ):
        assert required in swift, f"Missing expected NativeFocusSensor symbol: {required}"

    # Strictly passive Accessibility check: ZERO TCC permission prompts!
    assert "AXIsProcessTrusted()" in swift
    assert "AXIsProcessTrustedWithOptions" not in swift
    assert "kAXTrustedCheckOptionPrompt" not in swift

    # Shift-left AX fail-closed BEFORE querying AX attributes on blocked apps
    read_fn_idx = swift.index("private static func readFrontWindowMetadataOffMain(")
    read_fn_end = swift.index("func start()", read_fn_idx)
    read_fn_block = swift[read_fn_idx:read_fn_end]
    block_check_pos = read_fn_block.index("if isBlockedWindow(appName: appName, bundleID: bundleID, windowTitle: \"\")")
    ax_create_pos = read_fn_block.index("AXUIElementCreateApplication(pid)")
    assert block_check_pos < ax_create_pos
    title_block_pos = read_fn_block.index("if isBlockedWindow(appName: appName, bundleID: bundleID, windowTitle: title)")
    doc_attr_pos = read_fn_block.index("kAXDocumentAttribute")
    assert title_block_pos < doc_attr_pos

    # 100% preservation of Wave 3A shift-left privacy & f42cca4c thread-safety guards
    assert "localOnlyApps" not in swift
    assert '"chat", "messenger"' not in swift
    assert "sensitiveWindowBundleIDs" in swift
    assert "isSensitiveWindowApp(" in swift
    assert "CFGetTypeID(win) == AXUIElementGetTypeID()" in swift
    assert "as! AXUIElement" not in swift
    assert "axQueue.async" in swift
    assert '"accessibility_trusted": activeAccessibilityTrusted' in swift
    assert "pendingQueue.removeAll { $0.seq <= maxSentSeq }" in swift

    # Revocable privacy invariant (96ca15f): never embed prior window labels on focus events
    assert '"from_app"' not in swift
    assert '"from_window_title"' not in swift
    assert '"from_document"' not in swift
