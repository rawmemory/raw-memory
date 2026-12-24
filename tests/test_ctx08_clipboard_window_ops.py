"""Regression & E2E tests for Module 08: Clipboard Outage Guard, Window Active Dwell / AXDocument, and Causal Workflow Correlation."""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from context_collectors.clipcontext import ClipContextCollector
from context_collectors.runtime import (
    DirectHubSink,
    HttpHubSink,
    HubCheckpointStore,
    run_collector,
)
from context_collectors.window import (
    WindowFocusCollector,
    WindowSample,
    coalesce_window_samples,
    infer_project_from_window,
    sample_to_raw_event,
    sanitize_ax_document,
)
from context_eval.workbench import create_workbench_app
from context_hub.models import CollectorStatusIn, Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore


def _write_raw_archive(root: Path, *, revision: int, items: list[dict[str, Any]], device_id: str = "mac-08") -> Path:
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
                "archiveID": "arch-ctx08",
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


def _scan_dir_for_plaintext(root: Path, needle: str) -> list[str]:
    needle_bytes = needle.encode("utf-8")
    hits: list[str] = []
    for p in root.rglob("*"):
        if p.is_file() and needle_bytes in p.read_bytes():
            hits.append(str(p.relative_to(root)))
    return hits


# ---------------------------------------------------------------------------
# 1. Clipboard Outage Root-Cause Guard (No More False-Green When Producer Stops)
# ---------------------------------------------------------------------------
def test_clipcontext_degrades_when_producer_stopped_and_archive_stale(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    sink = DirectHubSink(store)
    checkpoints = HubCheckpointStore(store)

    manifest_path = _write_raw_archive(
        tmp_path,
        revision=10,
        items=[
            {
                "id": "clip-1",
                "application": "com.apple.Terminal",
                "firstCopiedAt": "2026-12-22T06:42:06Z",
                "lastCopiedAt": "2026-12-22T06:42:06Z",
                "contents": [{"type": "public.utf8-plain-text", "text": "uv run pytest -q"}],
            }
        ],
    )

    state = {"running": True}

    def _probe() -> dict[str, Any]:
        return {
            "checked": True,
            "running": state["running"],
            "installed": True,
            "app_path": "/Applications/Clip for Agent.app",
        }

    col = ClipContextCollector(
        snapshot_path=tmp_path / "missing_snapshot.json",
        raw_manifest_path=manifest_path,
        producer_probe=_probe,
        stale_after_seconds=300.0,
    )

    # First sync ingests the item cleanly while running
    r1 = run_collector(col, sink, checkpoints)
    assert r1.status == "ok"
    assert r1.created == 1
    doc1 = col.doctor()
    assert doc1["available"] is True
    assert doc1["stale"] is False
    assert doc1["producer"]["running"] is True

    # Simulate reboot without LaunchAtLogin: producer stops and manifest ages 3 hours
    state["running"] = False
    stale_ts = time.time() - 10_800
    os.utime(manifest_path, (stale_ts, stale_ts))
    # Update checkpoint mtime_ns to match aged manifest so sync takes unchanged fast-path
    st = manifest_path.stat()
    cp = checkpoints.get(col.name, f"manifest:{manifest_path}")
    assert cp is not None
    checkpoints.put(
        col.name,
        f"manifest:{manifest_path}",
        device_id=cp["device_id"],
        inode=st.st_ino,
        file_size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        cursor=cp["cursor"],
    )

    doc_stale = col.doctor()
    assert doc_stale["stale"] is True
    assert doc_stale["producer"]["running"] is False
    assert doc_stale["archive_age_seconds"] >= 10_000

    r_stale = run_collector(col, sink, checkpoints)
    assert r_stale.status == "degraded"
    assert r_stale.created == 0
    assert "producer_stopped=true" in (r_stale.watermark or "")
    assert "Clip for Agent is not running" in r_stale.message
    assert "Launch at Login" in r_stale.message

    # Once Clip for Agent restarts, status recovers to ok even before a new copy happens
    state["running"] = True
    r_recovered = run_collector(col, sink, checkpoints)
    assert r_recovered.status == "ok"
    assert col.doctor()["stale"] is False


def test_clipcontext_stopped_producer_does_not_block_offline_spool_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If Clip for Agent stopped AFTER events were spooled offline, replay must drain first before degrading."""
    store = HubStore(tmp_path / "hub")
    checkpoints = HubCheckpointStore(store)
    spool_dir = tmp_path / "spool"
    http = HttpHubSink("http://127.0.0.1", spool_dir=spool_dir)

    manifest_path = _write_raw_archive(
        tmp_path,
        revision=1,
        items=[
            {
                "id": "queued-clip-1",
                "application": "com.apple.Terminal",
                "firstCopiedAt": "2026-12-22T06:40:00Z",
                "lastCopiedAt": "2026-12-22T06:40:00Z",
                "contents": [{"type": "public.utf8-plain-text", "text": "spool drain test"}],
            }
        ],
    )
    stale_ts = time.time() - 7200
    os.utime(manifest_path, (stale_ts, stale_ts))

    col = ClipContextCollector(
        snapshot_path=tmp_path / "missing_snapshot.json",
        raw_manifest_path=manifest_path,
        producer_probe=lambda: {"checked": True, "running": False, "installed": True, "app_path": "/Applications/Clip for Agent.app"},
        stale_after_seconds=300.0,
    )

    # Pass 1: Hub offline -> event spools locally and checkpoint advances
    def _offline(*args: Any, **kwargs: Any) -> Any:
        raise OSError("hub offline")

    monkeypatch.setattr(http, "_request_json", _offline)
    r1 = run_collector(col, http, checkpoints)
    assert r1.spooled == 1
    assert http.has_pending(col.name)

    # Pass 2: Hub comes online while producer is stopped -> spool MUST still drain cleanly
    sent: list[dict[str, Any]] = []

    def _online(method: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        if path.endswith("/batch"):
            sent.extend(payload.get("events", []))
            return {"created": len(payload.get("events", []))}
        return {"ok": True}

    monkeypatch.setattr(http, "_request_json", _online)
    r2 = run_collector(col, http, checkpoints)
    assert r2.spool_drained == 1
    assert r2.status == "ok"
    assert not http.has_pending(col.name)
    assert len(sent) == 1

    # Pass 3: Spool is empty and producer is still stopped -> now degrades honestly
    r3 = run_collector(col, http, checkpoints)
    assert r3.status == "degraded"
    assert "producer_stopped=true" in (r3.watermark or "")


def test_workbench_warehouse_summary_humanizes_stopped_clipboard_producer(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_wh"
    store = HubStore(hub_dir)
    store.update_collector_status(
        CollectorStatusIn(
            collector="clipcontext",
            source="clipboard",
            status="degraded",
            items_synced=0,
            watermark="producer_stopped=true,archive_age_s=192000",
            message="Clip for Agent is not running (archive unchanged for 2d 5h); launch Clip for Agent.app and enable Launch at Login to resume clipboard capture",
        )
    )
    client = TestClient(create_workbench_app(hub_dir))
    resp = client.get("/api/channels/warehouse-summary", params={"refresh": "true"})
    assert resp.status_code == 200
    sources = resp.json().get("sources") or []
    clip_ch = next(c for c in sources if c["source"] == "clipboard")
    assert clip_ch["health_state"] == "warn"
    assert clip_ch["health_label"] == "采集端未运行"
    assert "登录时启动" in clip_ch["health_display_message"]


# ---------------------------------------------------------------------------
# 2. Window Active Dwell, Idle Exclusion, Screen Lock, AXDocument & Flickers
# ---------------------------------------------------------------------------
def test_sanitize_ax_document_normalizes_and_fails_closed_on_sensitive_paths() -> None:
    # Standard macOS file:// URL with percent-encoding and workspace repo path
    doc = sanitize_ax_document("file:///Users/alice/workspaces/alpha-core/docs/Spec%20v2.md")
    assert doc is not None
    assert doc["document_path"] == "~/workspaces/alpha-core/docs/Spec v2.md"
    assert doc["document_name"] == "Spec v2.md"
    assert doc["document_ext"] == "md"
    assert doc["document_project"] == "alpha-core"

    # Non-IDE document app path under Documents/<project>/file.pdf
    pdf = sanitize_ax_document("/Users/bob/Documents/Q4-Roadmap/launch-plan.pdf")
    assert pdf is not None
    assert pdf["document_path"] == "~/Documents/Q4-Roadmap/launch-plan.pdf"
    assert pdf["document_name"] == "launch-plan.pdf"
    assert pdf["document_ext"] == "pdf"
    assert pdf["document_project"] == "Q4-Roadmap"
    assert infer_project_from_window("Preview", "launch-plan.pdf", document_path=pdf["document_path"]) == "Q4-Roadmap"

    # HTTP(S) document URL strips query/fragment/userinfo
    web = sanitize_ax_document("https://user:pass@docs.example.com/team/architecture.md?token=drop_me#sec")
    assert web is not None
    assert web["document_path"] == "https://docs.example.com/team/architecture.md"
    assert web["document_name"] == "architecture.md"
    assert "drop_me" not in web["document_path"]
    assert "pass" not in web["document_path"]

    # Strict fail-closed rejection for sensitive files, credentials, temp paths & password managers
    for sensitive in (
        "file:///Users/alice/work/app/.env",
        "file:///Users/alice/work/app/.env%20",
        "file:///Users/alice/work/app/.env.production",
        "file:///Users/alice/work/doc%0A.txt",
        "file:///Users/alice/.ssh",
        "file:///Users/alice/.aws",
        "file:///Users/alice/.gnupg",
        "file:///Users/alice/.kube",
        "file:///Users/alice/Library/Keychains",
        "file:///Users/alice/.ssh/id_ed25519",
        "file:///Users/alice/.aws/credentials",
        "file:///Users/alice/Desktop/prod-cert.pem",
        "file:///Users/alice/Desktop/private.key",
        "file:///Users/alice/Vault/vault.sqlite3",
        "file:///Users/alice/Documents/my-passwords.txt",
        "file:///Users/alice/Documents/api-secrets.json",
        "file:///private/var/folders/ab/cd/T/temp-doc.pdf",
        "file:///tmp/scratch.txt",
        "https://my.1password.com/vault/items/123",
        "https://1password.com./vault/items/123",
        "https://vault.bitwarden.com/#/vault",
        "invalid\x00path",
        "",
    ):
        assert sanitize_ax_document(sensitive) is None, f"Expected fail-closed None for {sensitive!r}"


def test_window_coalescing_active_dwell_flickers_and_privacy_safe_switch_trails() -> None:
    base = 1_766_000_000_000

    # 1. Cmd+Tab bounce: A (60s) -> B (0.8s flicker) -> A (60s) re-joins into ONE A session
    bounce_samples = [
        WindowSample("Preview", "com.apple.Preview", "RFC.pdf", base, base + 60_000, document_path="~/Documents/Core/RFC.pdf", document_name="RFC.pdf"),
        WindowSample("Finder", "com.apple.finder", "Desktop", base + 60_000, base + 60_800),
        WindowSample("Preview", "com.apple.Preview", "RFC.pdf", base + 60_800, base + 120_800, document_path="~/Documents/Core/RFC.pdf", document_name="RFC.pdf"),
    ]
    bounced = coalesce_window_samples(bounce_samples, min_dwell_ms=10_000, flicker_max_ms=2_000)
    assert len(bounced) == 1
    assert bounced[0].app_name == "Preview"
    assert bounced[0].wall_dwell_ms == 120_800
    assert bounced[0].idle_ms == 800
    assert bounced[0].active_dwell_ms == 120_000
    assert bounced[0].flickers_skipped == 1

    # 2. Multi-app Cmd+Tab sweep: A (50s) -> B (0.5s) -> C (0.6s) -> D (40s)
    sweep_samples = [
        WindowSample("Preview", "com.apple.Preview", "Spec.pdf", base, base + 50_000, document_path="~/Documents/Core/Spec.pdf", document_name="Spec.pdf", document_project="Core"),
        WindowSample("Finder", "com.apple.finder", "Home", base + 50_000, base + 50_500),
        WindowSample("Terminal", "com.apple.Terminal", "zsh", base + 50_500, base + 51_100),
        WindowSample("Notes", "com.apple.Notes", "Design Review", base + 51_100, base + 91_100),
    ]
    swept = coalesce_window_samples(sweep_samples, min_dwell_ms=10_000, flicker_max_ms=2_000)
    assert [s.app_name for s in swept] == ["Preview", "Notes"]
    assert swept[1].flickers_skipped == 2
    assert swept[1].from_app == "Preview"
    assert swept[1].from_window_title == "Spec.pdf"
    assert swept[1].from_document == "Spec.pdf"

    # Convert to RawEventIn and check structured fields
    ev_preview = sample_to_raw_event(swept[0])
    assert ev_preview.project == "Core"
    assert ev_preview.context["active_dwell_ms"] == 50_000
    assert ev_preview.context["idle_ms"] == 0
    assert ev_preview.context["document_name"] == "Spec.pdf"
    assert ev_preview.context["document_path"] == "~/Documents/Core/Spec.pdf"
    ev_notes = sample_to_raw_event(swept[1])
    assert ev_notes.context["flickers_skipped"] == 2
    assert not {"from_app", "from_window_title", "from_document"}.intersection(ev_notes.context)

    # 3. Privacy fail-closed: local_only Mail MUST NOT leak into shareable Cursor's from_* trail
    priv_samples = [
        WindowSample("Mail", "com.apple.mail", "Private Bank Notice", base, base + 40_000),
        WindowSample("Cursor", "com.todesktop.cursor", "main.py — alpha", base + 41_000, base + 90_000),
    ]
    priv_merged = coalesce_window_samples(priv_samples, min_dwell_ms=10_000)
    assert len(priv_merged) == 2
    assert priv_merged[1].from_app == ""
    assert priv_merged[1].from_window_title == ""

    # 4. Pure idle sample (active_dwell_ms == 0) is discarded
    idle_only = WindowSample("Cursor", "com.todesktop.cursor", "idle.py", base, base + 60_000, idle_ms=60_000)
    assert coalesce_window_samples([idle_only], min_dwell_ms=10_000) == []


def test_window_collector_screen_lock_and_idle_pause_accounting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("context_collectors.window.platform.system", lambda: "Darwin")
    store = HubStore(tmp_path / "hub_win")
    sink = DirectHubSink(store)
    checkpoints = HubCheckpointStore(store)

    base = 1_766_100_000_000
    locked = {"value": False}
    ticks = iter(
        [
            # t=0s: active editing in Preview with AXDocument
            WindowSample(
                "Preview",
                "com.apple.Preview",
                "PRD.pdf",
                base,
                base,
                idle_seconds=0.0,
                document_path="~/Documents/BetaProj/PRD.pdf",
                document_name="PRD.pdf",
                document_ext="pdf",
                document_project="BetaProj",
            ),
            # t=40s: still active
            WindowSample(
                "Preview",
                "com.apple.Preview",
                "PRD.pdf",
                base + 40_000,
                base + 40_000,
                idle_seconds=2.0,
                document_path="~/Documents/BetaProj/PRD.pdf",
                document_name="PRD.pdf",
                document_ext="pdf",
                document_project="BetaProj",
            ),
            # t=90s: user paused 45s (15s past 30s idle_pause_seconds grace!)
            WindowSample(
                "Preview",
                "com.apple.Preview",
                "PRD.pdf",
                base + 90_000,
                base + 90_000,
                idle_seconds=45.0,
                document_path="~/Documents/BetaProj/PRD.pdf",
                document_name="PRD.pdf",
                document_ext="pdf",
                document_project="BetaProj",
            ),
        ]
    )

    col = WindowFocusCollector(
        activitywatch_url="http://127.0.0.1:1",
        min_dwell_ms=10_000,
        max_open_session_ms=300_000,
        max_idle_seconds=120.0,
        idle_pause_seconds=30.0,
        native_sampler=lambda: next(ticks),
        screen_lock_checker=lambda: locked["value"],
    )

    assert run_collector(col, sink, checkpoints).created == 0
    assert run_collector(col, sink, checkpoints).created == 0
    assert run_collector(col, sink, checkpoints).created == 0

    # Screen locks -> MUST immediately flush open session with accurate active_dwell_ms & idle_ms!
    locked["value"] = True
    r_lock = run_collector(col, sink, checkpoints)
    assert r_lock.created == 1

    win_evs = store.list_raw(sources=["window"], agent=True)
    assert len(win_evs) == 1
    ctx = win_evs[0]["context"]
    assert ctx["wall_dwell_ms"] == 90_000
    assert ctx["idle_ms"] == 15_000
    assert ctx["active_dwell_ms"] == 75_000
    assert ctx["dwell_ms"] == 75_000
    assert ctx["document_name"] == "PRD.pdf"
    assert ctx["document_path"] == "~/Documents/BetaProj/PRD.pdf"
    assert win_evs[0]["project"] == "betaproj"
    assert "doc:prd.pdf" in win_evs[0]["anchors"]
    assert "path:~/Documents/BetaProj/PRD.pdf" in win_evs[0]["anchors"]

    # Workbench window events endpoint exposes active_dwell, idle, and document stats
    client = TestClient(create_workbench_app(tmp_path / "hub_win"))
    res = client.get("/api/channels/source/window/events", params={"days": 3650})
    assert res.status_code == 200
    stats = res.json()["stats"]
    assert stats["total_active_dwell_ms"] == 75_000
    assert stats["total_idle_ms"] == 15_000
    assert stats["with_document_count"] == 1


# ---------------------------------------------------------------------------
# 3. Clipboard <-> Window Causal Correlation & REC-262 Iron Rule Preservation
# ---------------------------------------------------------------------------
def test_clipcontext_correlates_source_document_and_post_copy_target_window(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub_corr")
    sink = DirectHubSink(store)
    checkpoints = HubCheckpointStore(store)
    device_id = "mac-workflow-1"
    # 2026-12-22T06:00:00Z in ms
    base_ms = 1_797_919_200_000

    # Source shareable window: editing requirements.md in Cursor from t=0..60s
    src_win = store.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=base_ms,
            t_end=base_ms + 60_000,
            actor="self",
            device_id=device_id,
            project="alpha-product",
            content={"title": "Cursor: requirements.md — alpha-product", "text": "[Cursor] requirements.md"},
            context={
                "app_name": "Cursor",
                "app_bundle": "com.todesktop.cursor",
                "window_title": "requirements.md — alpha-product",
                "document_name": "requirements.md",
                "document_path": "~/workspaces/alpha-product/docs/requirements.md",
                "active_dwell_ms": 60_000,
                "dwell_ms": 60_000,
                "idle_ms": 0,
            },
            provenance=Provenance(connector="focus-for-agent/macos-app", source_id="win-src-1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    src_win_id = src_win["event"]["id"]

    # Intervening local_only Mail window at t=62s..64s MUST NEVER leak into shareable clipboard target!
    store.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=base_ms + 62_000,
            t_end=base_ms + 64_000,
            actor="self",
            device_id=device_id,
            content={"title": "Mail: Confidential Payroll", "text": "[Mail] Confidential Payroll"},
            context={
                "app_name": "Mail",
                "app_bundle": "com.apple.mail",
                "window_title": "Confidential Payroll",
                "active_dwell_ms": 2_000,
                "dwell_ms": 2_000,
            },
            provenance=Provenance(connector="focus-for-agent/macos-app", source_id="win-mail-private"),
            privacy=Privacy(tier="local_only"),
        )
    )

    # Subsequent shareable target window: Notes at t=65s..120s (switched 5s after copy at t=60s)
    dst_win = store.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=base_ms + 65_000,
            t_end=base_ms + 120_000,
            actor="self",
            device_id=device_id,
            content={"title": "Notes: Launch Checklist", "text": "[Notes] Launch Checklist"},
            context={
                "app_name": "Notes",
                "app_bundle": "com.apple.Notes",
                "window_title": "Launch Checklist",
                "document_name": "Launch Checklist.md",
                "active_dwell_ms": 55_000,
                "dwell_ms": 55_000,
            },
            provenance=Provenance(connector="focus-for-agent/macos-app", source_id="win-dst-1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    dst_win_id = dst_win["event"]["id"]

    # Clipboard item copied at t=60s (2026-12-22T06:01:00Z)
    manifest_path = _write_raw_archive(
        tmp_path,
        revision=1,
        device_id=device_id,
        items=[
            {
                "id": "clip-workflow-1",
                "application": "com.todesktop.cursor",
                "firstCopiedAt": "2026-12-22T06:01:00.000Z",
                "lastCopiedAt": "2026-12-22T06:01:00.000Z",
                "contents": [
                    {"type": "public.utf8-plain-text", "text": "Key milestone: ship v0.6 causal workflow tracking"}
                ],
            }
        ],
    )

    col = ClipContextCollector(
        snapshot_path=tmp_path / "missing_snap.json",
        raw_manifest_path=manifest_path,
    )
    rep = run_collector(col, sink, checkpoints)
    assert rep.status == "ok"
    assert rep.created == 1

    clips = store.list_raw(sources=["clipboard"], agent=True)
    assert len(clips) == 1
    clip_ev = clips[0]
    ctx = clip_ev["context"]
    assert clip_ev["project"] == "alpha-product"
    assert ctx["source_app"] == "Cursor"
    assert ctx["source_window_title"] == "requirements.md — alpha-product"
    assert ctx["source_document"] == "requirements.md"
    assert ctx["source_document_path"] == "~/workspaces/alpha-product/docs/requirements.md"
    assert ctx["source_window_event_id"] == src_win_id
    # Target window is Notes (Mail local_only was strictly excluded!)
    assert ctx["target_app"] == "Notes"
    assert ctx["target_window_title"] == "Launch Checklist"
    assert ctx["target_document"] == "Launch Checklist.md"
    assert ctx["target_switch_delay_ms"] == 5_000
    assert ctx["target_window_event_id"] == dst_win_id
    assert "Mail" not in json.dumps(ctx)
    assert "Confidential Payroll" not in json.dumps(ctx)
    assert ctx["workflow_trail"] == "Cursor (requirements.md) -> Notes (Launch Checklist.md) (+5.0s)"
    assert "doc:requirements.md" in clip_ev["anchors"]
    assert "path:~/workspaces/alpha-product/docs/requirements.md" in clip_ev["anchors"]

    # Verify links persisted in HubStore
    with store._tx(False) as conn:
        rels = {
            (r["src_id"], r["dst_id"], r["relation"])
            for r in conn.execute("SELECT src_id, dst_id, relation FROM links").fetchall()
        }
    assert (clip_ev["id"], src_win_id, "copied_from_window") in rels
    assert (clip_ev["id"], dst_win_id, "switched_to_window") in rels


def test_hub_reverse_links_clipboard_when_target_window_arrives_later(tmp_path: Path) -> None:
    """When a target window flushes AFTER the clipboard copy was ingested, Hub still links them causally."""
    store = HubStore(tmp_path / "hub_rev")
    ts = now_ms()
    device_id = "mac-rev-1"

    clip = store.ingest_event(
        RawEventIn(
            source="clipboard",
            kind="copy",
            t_start=ts,
            t_end=ts,
            actor="self",
            device_id=device_id,
            content={"title": "Copied spec", "text": "Phase 3 architecture summary"},
            context={"app_bundle": "com.apple.Preview", "source_document": "arch.pdf"},
            provenance=Provenance(connector="clipcontext", source_id="mac-rev-1:clip-later-1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    clip_id = clip["event"]["id"]

    # Private local_only window arrives 3s later -> MUST NOT be linked as switched_to_window
    priv_win = store.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=ts + 3_000,
            t_end=ts + 25_000,
            actor="self",
            device_id=device_id,
            content={"title": "Mail: Private", "text": "[Mail] Private"},
            context={"app_name": "Mail", "app_bundle": "com.apple.mail", "window_title": "Private"},
            provenance=Provenance(connector="focus-for-agent/macos-app", source_id="win-priv-after"),
            privacy=Privacy(tier="local_only"),
        )
    )
    # Shareable Notes window arrives 6s later -> MUST reverse-link clip -> Notes via switched_to_window
    pub_win = store.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=ts + 6_000,
            t_end=ts + 50_000,
            actor="self",
            device_id=device_id,
            content={"title": "Notes: Meeting Draft", "text": "[Notes] Meeting Draft"},
            context={"app_name": "Notes", "app_bundle": "com.apple.Notes", "window_title": "Meeting Draft"},
            provenance=Provenance(connector="focus-for-agent/macos-app", source_id="win-pub-after"),
            privacy=Privacy(tier="shareable"),
        )
    )

    with store._tx(False) as conn:
        rows = conn.execute(
            "SELECT src_id, dst_id, relation, evidence FROM links WHERE src_id=?",
            (clip_id,),
        ).fetchall()
    rels = {(r["dst_id"], r["relation"]): r["evidence"] for r in rows}
    assert (pub_win["event"]["id"], "switched_to_window") in rels
    assert rels[(pub_win["event"]["id"], "switched_to_window")] == "copy_then_switch:6000ms"
    assert (priv_win["event"]["id"], "switched_to_window") not in rels


def test_rec262_api_key_interception_preserved_with_window_correlation_enabled(tmp_path: Path) -> None:
    """REC-262 iron rule: API keys divert strictly in RAM, password managers/concealed UTIs drop, zero disk leak."""
    hub_dir = tmp_path / "hub_rec262_guard"
    store = HubStore(hub_dir)
    sink = DirectHubSink(store)
    checkpoints = HubCheckpointStore(store)
    device_id = "mac-rec262-08"
    base_ms = 1_797_919_200_000

    # Seed active shareable window to ensure correlation runs during sync
    store.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=base_ms - 10_000,
            t_end=base_ms + 30_000,
            actor="self",
            device_id=device_id,
            content={"title": "Google Chrome: OpenAI API Keys", "text": "[Chrome] OpenAI API Keys"},
            context={
                "app_name": "Google Chrome",
                "app_bundle": "com.google.Chrome",
                "window_title": "OpenAI API Keys",
            },
            provenance=Provenance(connector="focus-for-agent/macos-app", source_id="win-rec262"),
            privacy=Privacy(tier="shareable"),
        )
    )

    api_secret = "".join(["sk-proj-", "Ctx08KeepRec262ZeroDiskLeak0123456789"])
    pm_secret = "".join(["ghp_", "Ctx08PasswordManagerBlocked0123456789"])
    concealed_secret = "".join(["sk-ant-", "api03-Ctx08ConcealedMustNeverEnterHub1"])

    manifest_path = _write_raw_archive(
        tmp_path,
        revision=1,
        device_id=device_id,
        items=[
            {
                "id": "api-key-divert",
                "application": "com.google.Chrome",
                "firstCopiedAt": "2026-12-22T06:00:05.000Z",
                "lastCopiedAt": "2026-12-22T06:00:05.000Z",
                "contents": [{"type": "public.utf8-plain-text", "text": api_secret}],
            },
            {
                "id": "pm-drop",
                "application": "com.agilebits.onepassword7",
                "firstCopiedAt": "2026-12-22T06:00:06.000Z",
                "lastCopiedAt": "2026-12-22T06:00:06.000Z",
                "contents": [{"type": "public.utf8-plain-text", "text": pm_secret}],
            },
            {
                "id": "concealed-drop",
                "application": "com.apple.Terminal",
                "firstCopiedAt": "2026-12-22T06:00:07.000Z",
                "lastCopiedAt": "2026-12-22T06:00:07.000Z",
                "contents": [
                    {"type": "org.nspasteboard.ConcealedType", "text": ""},
                    {"type": "public.utf8-plain-text", "text": concealed_secret},
                ],
            },
            {
                "id": "normal-ok",
                "application": "com.google.Chrome",
                "firstCopiedAt": "2026-12-22T06:00:08.000Z",
                "lastCopiedAt": "2026-12-22T06:00:08.000Z",
                "contents": [{"type": "public.utf8-plain-text", "text": "Normal design note from Chrome"}],
            },
        ],
    )

    diverted: list[dict[str, Any]] = []
    col = ClipContextCollector(
        snapshot_path=tmp_path / "missing.json",
        raw_manifest_path=manifest_path,
        api_key_proposer=lambda p: diverted.append(dict(p)),
    )
    rep = run_collector(col, sink, checkpoints)
    assert rep.status == "ok"
    assert rep.created == 1
    assert len(diverted) == 1
    assert diverted[0]["key_type"] == "openai_key"

    clips = store.list_raw(sources=["clipboard"], agent=False)
    assert len(clips) == 1
    assert clips[0]["context"]["source_app"] == "Google Chrome"
    assert clips[0]["context"]["source_window_title"] == "OpenAI API Keys"

    for secret in (api_secret, pm_secret, concealed_secret):
        assert _scan_dir_for_plaintext(hub_dir, secret) == []


def test_review_regressions_blocked_gap_bundle_conflict_collections_and_reverse_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression tests covering all Critical/High/Medium findings from fresh-context code review."""
    from context_collectors.clipcontext import probe_clipcontext_producer

    base = 1_797_919_200_000

    # 1. Blocked window or AFK stretch between identical windows MUST NOT inflate active_dwell_ms
    interrupted_samples = [
        WindowSample("Cursor", "com.todesktop.cursor", "app.py", base, base + 20_000),
        WindowSample("1Password", "com.1password.1password", "Unlock", base + 20_000, base + 55_000),
        WindowSample("Cursor", "com.todesktop.cursor", "app.py", base + 55_000, base + 75_000),
    ]
    res_blocked = coalesce_window_samples(interrupted_samples, min_dwell_ms=10_000)
    assert len(res_blocked) == 2
    assert sum(s.active_dwell_ms for s in res_blocked) == 40_000

    afk_interrupted = [
        WindowSample("Cursor", "com.todesktop.cursor", "app.py", base, base + 20_000),
        WindowSample("Cursor", "com.todesktop.cursor", "app.py", base + 20_000, base + 55_000, idle_ms=35_000),
        WindowSample("Cursor", "com.todesktop.cursor", "app.py", base + 55_000, base + 75_000),
    ]
    res_afk = coalesce_window_samples(afk_interrupted, min_dwell_ms=10_000)
    assert len(res_afk) == 2
    assert sum(s.active_dwell_ms for s in res_afk) == 40_000

    # 2. Rejected document_path MUST NOT fall back to unsanitized document_name in WindowFocusCollector
    log_path = tmp_path / "sensitive_doc.jsonl"
    log_path.write_text(
        json.dumps(
            {
                "app_name": "Cursor",
                "app_bundle": "com.todesktop.cursor",
                "window_title": "workspace",
                "document_path": "file:///Users/alice/app/.env",
                "document_name": ".env",
                "t_start": base,
                "t_end": base + 30_000,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    hub_s = HubStore(tmp_path / "hub_sens_doc")
    wcol = WindowFocusCollector(activitywatch_url="http://127.0.0.1:1", sample_log_path=log_path)
    assert run_collector(wcol, DirectHubSink(hub_s), HubCheckpointStore(hub_s)).created == 1
    wrow = hub_s.list_raw(sources=["window"], agent=True)[0]
    assert "document_name" not in wrow["context"]
    assert "document_path" not in wrow["context"]

    # 3. Wrong-app bundle conflict MUST NOT misattribute Cursor as source of Safari copy
    store = HubStore(tmp_path / "hub_bundle_guard")
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)
    device_id = "mac-bundle-guard"
    store.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=base,
            t_end=base + 55_000,
            actor="self",
            device_id=device_id,
            project="proj-cursor",
            content={"title": "Cursor: spec.md", "text": "[Cursor] spec.md"},
            context={
                "app_name": "Cursor",
                "app_bundle": "com.todesktop.cursor",
                "window_title": "spec.md",
                "document_name": "spec.md",
                "document_path": "~/workspaces/proj-cursor/spec.md",
            },
            provenance=Provenance(connector="focus-for-agent/macos-app", source_id="w-cursor-1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    manifest_path = _write_raw_archive(
        tmp_path,
        revision=1,
        device_id=device_id,
        items=[
            {
                "id": "safari-copy-1",
                "application": "com.apple.Safari",
                "firstCopiedAt": "2026-12-22T06:01:00.000Z",  # base + 60s (5s after Cursor ended)
                "lastCopiedAt": "2026-12-22T06:01:00.000Z",
                "contents": [{"type": "public.utf8-plain-text", "text": "Copied from Safari tab"}],
            }
        ],
    )
    col = ClipContextCollector(snapshot_path=tmp_path / "none.json", raw_manifest_path=manifest_path)
    assert run_collector(col, sink, cps).created == 1
    safari_ev = store.list_raw(sources=["clipboard"], agent=True)[0]
    assert safari_ev["context"]["source_app"] == "Safari"
    assert "source_document" not in safari_ev["context"]
    assert "source_window_event_id" not in safari_ev["context"]

    # 4. Pinning via collections.json MUST preserve window correlation context & doc/path anchors!
    store2 = HubStore(tmp_path / "hub_pin_preserve")
    sink2 = DirectHubSink(store2)
    cps2 = HubCheckpointStore(store2)
    store2.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=base,
            t_end=base + 65_000,
            actor="self",
            device_id=device_id,
            project="proj-pin",
            content={"title": "Cursor: plan.md", "text": "[Cursor] plan.md"},
            context={
                "app_name": "Cursor",
                "app_bundle": "com.todesktop.cursor",
                "window_title": "plan.md",
                "document_name": "plan.md",
                "document_path": "~/workspaces/proj-pin/plan.md",
            },
            provenance=Provenance(connector="focus-for-agent/macos-app", source_id="w-pin-src"),
            privacy=Privacy(tier="shareable"),
        )
    )
    man2 = _write_raw_archive(
        tmp_path / "pin_run",
        revision=1,
        device_id=device_id,
        items=[
            {
                "id": "clip-pin-1",
                "application": "com.todesktop.cursor",
                "firstCopiedAt": "2026-12-22T06:00:30.000Z",
                "lastCopiedAt": "2026-12-22T06:00:30.000Z",
                "contents": [{"type": "public.utf8-plain-text", "text": "Important plan excerpt"}],
            }
        ],
    )
    col2 = ClipContextCollector(snapshot_path=tmp_path / "none2.json", raw_manifest_path=man2)
    assert run_collector(col2, sink2, cps2).created == 1
    # Now pin clip-pin-1 in collections.json and rescan unchanged chunk
    (man2.parent / "collections.json").write_text(
        json.dumps({"schemaVersion": 1, "pinnedItemIDs": ["clip-pin-1"], "boards": []}),
        encoding="utf-8",
    )
    r_pin = run_collector(col2, sink2, cps2)
    assert r_pin.updated == 1
    pinned_ev = store2.list_raw(sources=["clipboard"], agent=True)[0]
    assert pinned_ev["context"]["pinned"] is True
    assert pinned_ev["context"]["source_document"] == "plan.md"
    assert pinned_ev["context"]["source_document_path"] == "~/workspaces/proj-pin/plan.md"
    assert "doc:plan.md" in pinned_ev["anchors"]

    # 5. Reverse switched_to_window linker: no fan-out & no same-app false self-link!
    store3 = HubStore(tmp_path / "hub_rev_guard")
    ts = now_ms()
    clip3 = store3.ingest_event(
        RawEventIn(
            source="clipboard",
            kind="copy",
            t_start=ts - 30_000,
            t_end=ts,  # re-copied at ts!
            actor="self",
            device_id="mac-rev-guard",
            content={"title": "Re-copied note", "text": "Re-copied note content"},
            context={"app_bundle": "com.todesktop.cursor"},
            provenance=Provenance(connector="clipcontext", source_id="mac-rev-guard:c1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    clip3_id = clip3["event"]["id"]
    # Same-app rolling slice 2s later -> MUST NOT self-link as switched_to_window
    same_app_win = store3.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=ts + 2_000,
            t_end=ts + 20_000,
            actor="self",
            device_id="mac-rev-guard",
            content={"title": "Cursor: file.py", "text": "[Cursor] file.py"},
            context={"app_name": "Cursor", "app_bundle": "com.todesktop.cursor", "window_title": "file.py"},
            provenance=Provenance(connector="focus-for-agent/macos-app", source_id="w-same"),
            privacy=Privacy(tier="shareable"),
        )
    )
    # First distinct app 5s after re-copy -> MUST link
    first_dst = store3.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=ts + 5_000,
            t_end=ts + 25_000,
            actor="self",
            device_id="mac-rev-guard",
            content={"title": "Notes: Draft", "text": "[Notes] Draft"},
            context={"app_name": "Notes", "app_bundle": "com.apple.Notes", "window_title": "Draft"},
            provenance=Provenance(connector="focus-for-agent/macos-app", source_id="w-dst1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    # Second distinct app 30s after re-copy -> MUST NOT fan-out link
    second_dst = store3.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=ts + 30_000,
            t_end=ts + 60_000,
            actor="self",
            device_id="mac-rev-guard",
            content={"title": "Terminal", "text": "[Terminal]"},
            context={"app_name": "Terminal", "app_bundle": "com.apple.Terminal", "window_title": "zsh"},
            provenance=Provenance(connector="focus-for-agent/macos-app", source_id="w-dst2"),
            privacy=Privacy(tier="shareable"),
        )
    )
    with store3._tx(False) as conn:
        sw_targets = [
            r["dst_id"]
            for r in conn.execute(
                "SELECT dst_id FROM links WHERE src_id=? AND relation='switched_to_window'",
                (clip3_id,),
            ).fetchall()
        ]
    assert sw_targets == [first_dst["event"]["id"]]
    assert same_app_win["event"]["id"] not in sw_targets
    assert second_dst["event"]["id"] not in sw_targets

    # 6. probe_clipcontext_producer fails unknown when pgrep cannot execute (never false-degraded)
    monkeypatch.setattr("context_collectors.clipcontext.platform.system", lambda: "Darwin")

    def _pgrep_err(*args: Any, **kwargs: Any) -> Any:
        raise OSError("pgrep unavailable")

    monkeypatch.setattr("context_collectors.clipcontext.subprocess.run", _pgrep_err)
    res_probe = probe_clipcontext_producer()
    assert res_probe["checked"] is False
    assert res_probe["running"] is None


def test_local_device_id_alias_bridge_and_remote_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """UUID clipboard + hostname window on the SAME Mac correlate cleanly; remote-mac-2 stays strictly isolated."""
    from context_hub.device_identity import equivalent_device_ids

    local_uuid = "11111111-2222-3333-4444-555555555555"
    local_computer_name = "Local MacBook Pro"
    local_short_host = "mac-local-short"
    remote_dev = "remote-mac-2"
    aliases = (local_uuid, local_computer_name, local_short_host)

    # 1. Pure equivalence function invariants
    eq_uuid = equivalent_device_ids(local_uuid, local_aliases=aliases)
    assert set(eq_uuid) == set(aliases)
    assert equivalent_device_ids(remote_dev, local_aliases=aliases) == [remote_dev]

    # 2. End-to-end ClipContextCollector + HubStore across UUID clipboard <-> ComputerName/short window
    store = HubStore(tmp_path / "hub_dev_alias", local_device_aliases=aliases)
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)
    base_ms = 1_797_919_200_000  # 2026-12-22T06:00:00Z

    # Local source window uses macOS localized ComputerName
    local_src = store.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=base_ms,
            t_end=base_ms + 65_000,
            actor="self",
            device_id=local_computer_name,
            project="ctx-bridge-proj",
            content={"title": "Cursor: design.md", "text": "[Cursor] design.md"},
            context={
                "app_name": "Cursor",
                "app_bundle": "com.todesktop.cursor",
                "window_title": "design.md",
                "document_name": "design.md",
                "document_path": "~/workspaces/ctx-bridge-proj/docs/design.md",
            },
            provenance=Provenance(connector="focus-for-agent/macos-app", source_id="w-local-src"),
            privacy=Privacy(tier="shareable"),
        )
    )
    # Local target window uses short hostname (e.g. Python collector or Bonjour transition)
    local_dst = store.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=base_ms + 66_000,
            t_end=base_ms + 110_000,
            actor="self",
            device_id=local_short_host,
            content={"title": "Notes: Summary", "text": "[Notes] Summary"},
            context={
                "app_name": "Notes",
                "app_bundle": "com.apple.Notes",
                "window_title": "Summary",
                "document_name": "Summary.md",
            },
            provenance=Provenance(connector="focus-for-agent/macos_native", source_id="w-local-dst"),
            privacy=Privacy(tier="shareable"),
        )
    )
    # Remote machine window overlapping the exact same time window MUST NEVER cross-correlate!
    remote_win = store.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=base_ms + 61_000,
            t_end=base_ms + 90_000,
            actor="self",
            device_id=remote_dev,
            project="remote-only-proj",
            content={"title": "Safari: Remote Page", "text": "[Safari] Remote Page"},
            context={
                "app_name": "Safari",
                "app_bundle": "com.apple.Safari",
                "window_title": "Remote Page",
            },
            provenance=Provenance(connector="focus-for-agent/macos-app", source_id="w-remote-1"),
            privacy=Privacy(tier="shareable"),
        )
    )

    manifest_path = _write_raw_archive(
        tmp_path,
        revision=1,
        device_id=local_uuid,
        items=[
            {
                "id": "uuid-clip-1",
                "application": "com.todesktop.cursor",
                "firstCopiedAt": "2026-12-22T06:01:00.000Z",  # base_ms + 60s
                "lastCopiedAt": "2026-12-22T06:01:00.000Z",
                "contents": [{"type": "public.utf8-plain-text", "text": "Cross-namespace clipboard paragraph"}],
            }
        ],
    )
    col = ClipContextCollector(
        snapshot_path=tmp_path / "missing_snap.json",
        raw_manifest_path=manifest_path,
    )
    rep = run_collector(col, sink, cps)
    assert rep.status == "ok" and rep.created == 1

    clips = store.list_raw(sources=["clipboard"], agent=True)
    assert len(clips) == 1
    clip_ev = clips[0]
    ctx = clip_ev["context"]
    assert clip_ev["project"] == "ctx-bridge-proj"
    assert ctx["source_app"] == "Cursor"
    assert ctx["source_document"] == "design.md"
    assert ctx["source_window_event_id"] == local_src["event"]["id"]
    # Target must be local_dst (Notes at +6s), NEVER remote_win (Safari at +1s)!
    assert ctx["target_app"] == "Notes"
    assert ctx["target_window_event_id"] == local_dst["event"]["id"]
    assert "Remote Page" not in json.dumps(ctx)

    # 3. HubStore reverse linker: local clipboard (UUID) arriving BEFORE local window (ComputerName)
    ts = now_ms()
    clip_late_local = store.ingest_event(
        RawEventIn(
            source="clipboard",
            kind="copy",
            t_start=ts,
            t_end=ts,
            actor="self",
            device_id=local_uuid,
            content={"title": "Local clip before window", "text": "Paragraph to move"},
            context={"app_bundle": "com.apple.Preview"},
            provenance=Provenance(connector="clipcontext", source_id=f"{local_uuid}:late-1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    # Remote clipboard at the exact same timestamp MUST stay isolated to remote-mac-2!
    clip_remote = store.ingest_event(
        RawEventIn(
            source="clipboard",
            kind="copy",
            t_start=ts,
            t_end=ts,
            actor="self",
            device_id=remote_dev,
            content={"title": "Remote clip", "text": "Remote text"},
            context={"app_bundle": "com.apple.Preview"},
            provenance=Provenance(connector="clipcontext", source_id=f"{remote_dev}:rem-1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    win_late_local = store.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=ts + 4_000,
            t_end=ts + 40_000,
            actor="self",
            device_id=local_computer_name,
            content={"title": "Notes: Local Target", "text": "[Notes] Local Target"},
            context={"app_name": "Notes", "app_bundle": "com.apple.Notes", "window_title": "Local Target"},
            provenance=Provenance(connector="focus-for-agent/macos-app", source_id="w-late-local"),
            privacy=Privacy(tier="shareable"),
        )
    )
    with store._tx(False) as conn:
        local_links = {
            (r["dst_id"], r["relation"])
            for r in conn.execute(
                "SELECT dst_id, relation FROM links WHERE src_id=?",
                (clip_late_local["event"]["id"],),
            ).fetchall()
        }
        remote_links = {
            (r["dst_id"], r["relation"])
            for r in conn.execute(
                "SELECT dst_id, relation FROM links WHERE src_id=?",
                (clip_remote["event"]["id"],),
            ).fetchall()
        }
    assert (win_late_local["event"]["id"], "switched_to_window") in local_links
    assert (remote_win["event"]["id"], "switched_to_window") not in local_links
    assert (win_late_local["event"]["id"], "switched_to_window") not in remote_links

    # 4. Env-based CONTEXT_CLIPCONTEXT_MANIFEST auto-discovery resolves UUID without manual aliases
    monkeypatch.setenv("CONTEXT_CLIPCONTEXT_MANIFEST", str(manifest_path))
    monkeypatch.setenv("CONTEXT_HUB_DEVICE_ID", local_short_host)
    eq_auto = equivalent_device_ids(local_uuid)
    assert local_uuid in eq_auto
    assert local_short_host in eq_auto
    assert remote_dev not in eq_auto


def test_workbench_exposes_window_accessibility_untrusted_warning(tmp_path: Path) -> None:
    """When recent active window events report accessibility_trusted=false, Workbench surfaces an actionable warning."""
    hub_dir = tmp_path / "hub_ax_warn"
    store = HubStore(hub_dir)
    ts = now_ms()
    for idx in range(3):
        store.ingest_event(
            RawEventIn(
                source="window",
                kind="window_focus",
                t_start=ts - (3 - idx) * 60_000,
                t_end=ts - (3 - idx) * 60_000 + 25_000,
                actor="self",
                device_id="mac-ax-test",
                content={"title": "Cursor", "text": "[Cursor] (focus 25.0s)"},
                context={
                    "app_name": "Cursor",
                    "app_bundle": "com.todesktop.cursor",
                    "window_title": "",
                    "dwell_ms": 25_000,
                    "active_dwell_ms": 25_000,
                    "accessibility_trusted": False,
                },
                provenance=Provenance(connector="focus-for-agent/macos-app", source_id=f"ax-false-{idx}"),
                privacy=Privacy(tier="shareable"),
            )
        )

    client = TestClient(create_workbench_app(hub_dir))
    wh = client.get("/api/channels/warehouse-summary", params={"refresh": "true"})
    assert wh.status_code == 200
    sources = wh.json().get("sources") or []
    win_src = next(s for s in sources if s["source"] == "window")
    assert win_src["health_state"] == "warn"
    assert win_src["health_kind"] == "permission_denied"
    assert win_src["health_label"] == "缺少辅助功能权限"
    assert "辅助功能" in win_src["health_display_message"]
    assert "Raw Memory" in win_src["health_display_message"]
    assert win_src["window_accessibility"]["trusted"] is False
    assert win_src["window_accessibility"]["needs_accessibility"] is True
    assert win_src["window_accessibility"]["untrusted_streak"] == 3

    st = client.get("/api/channels/status", params={"refresh": "true"})
    assert st.status_code == 200
    w_doc = (st.json().get("doctors") or {}).get("window") or {}
    assert w_doc["accessibility_trusted"] is False
    assert w_doc["accessibility_needs_permission"] is True

    # Once a newer window event arrives with accessibility_trusted=True, warning clears immediately
    store.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=ts + 1_000,
            t_end=ts + 30_000,
            actor="self",
            device_id="mac-ax-test",
            content={"title": "Cursor: app.py", "text": "[Cursor] app.py (focus 29.0s)"},
            context={
                "app_name": "Cursor",
                "app_bundle": "com.todesktop.cursor",
                "window_title": "app.py",
                "dwell_ms": 29_000,
                "active_dwell_ms": 29_000,
                "accessibility_trusted": True,
            },
            provenance=Provenance(connector="focus-for-agent/macos-app", source_id="ax-true-1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    wh_ok = client.get("/api/channels/warehouse-summary", params={"refresh": "true"})
    assert wh_ok.status_code == 200
    win_ok = next(s for s in (wh_ok.json().get("sources") or []) if s["source"] == "window")
    assert win_ok["health_kind"] != "permission_denied"
    assert win_ok["window_accessibility"]["trusted"] is True
    assert win_ok["window_accessibility"]["needs_accessibility"] is False


def test_window_same_as_prev_guard_and_http_ax_document_all_segments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify _new_open_session suppresses self-switch (A -> flicker B -> A) and HTTP AXDocument checks all segments."""
    # 1. HTTP(S) AXDocument must reject sensitive intermediate path segments, not only leaf segment
    for bad_url in (
        "https://docs.example.com/.ssh/config",
        "https://docs.example.com/secrets/roadmap.md",
        "https://docs.example.com/team/credentials/overview.html",
        "https://docs.example.com/repo/.env/view",
        "https://docs.example.com/passwords/notes.md",
    ):
        assert sanitize_ax_document(bad_url) is None, f"Expected fail-closed None for {bad_url!r}"

    # Normal URL remains valid
    ok_url = sanitize_ax_document("https://docs.example.com/eng/rfc-08.md?ref=nav#top")
    assert ok_url is not None and ok_url["document_name"] == "rfc-08.md"

    # 2. Native polling path: A (30s) -> brief flicker B (2s) -> A (30s) MUST NOT set from_app = A
    monkeypatch.setattr("context_collectors.window.platform.system", lambda: "Darwin")
    store = HubStore(tmp_path / "hub_same_prev")
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)
    base = 1_766_200_000_000
    ticks = iter(
        [
            WindowSample("Cursor", "com.todesktop.cursor", "main.py", base, base),
            WindowSample("Cursor", "com.todesktop.cursor", "main.py", base + 30_000, base + 30_000),
            # Brief flicker to Finder (< 10s min_dwell_ms)
            WindowSample("Finder", "com.apple.finder", "Home", base + 31_000, base + 31_000),
            # Back to exact same Cursor/main.py
            WindowSample("Cursor", "com.todesktop.cursor", "main.py", base + 32_000, base + 32_000),
            WindowSample("Cursor", "com.todesktop.cursor", "main.py", base + 65_000, base + 65_000),
            # Switch away to flush the second Cursor block
            WindowSample("Notes", "com.apple.Notes", "Todo", base + 66_000, base + 66_000),
        ]
    )
    col = WindowFocusCollector(
        activitywatch_url="http://127.0.0.1:1",
        min_dwell_ms=10_000,
        native_sampler=lambda: next(ticks),
        screen_lock_checker=lambda: False,
    )
    for _ in range(6):
        run_collector(col, sink, cps)

    wins = sorted(store.list_raw(sources=["window"], agent=True), key=lambda e: e["t_start"])
    assert len(wins) == 2
    assert wins[1]["context"]["app_name"] == "Cursor"
    assert wins[1]["context"]["flickers_skipped"] == 1
    assert "from_app" not in wins[1]["context"]
