"""Wave 4F-1 regressions: Zero-churn mobile sync content fingerprint, unified bounded hydration & no 77s watch freeze."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from context_collectors import cli as collectors_cli
from context_hub import cloud_files, md_memory, mobile_export, mobile_publish, mobile_sync
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.md_memory_bridge import memory_root_dir
from context_hub.mobile_publish import (
    DEFAULT_HYDRATE_TIMEOUT_SECONDS,
    export_receipt_key,
    load_local_sync_state,
    local_sync_state_path,
)
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore, HubStoreError


def _seed_store(store: HubStore) -> dict[str, str]:
    ts = now_ms() - 60_000
    ev_voice = store.ingest_event(
        RawEventIn(
            source="voice",
            kind="transcript_segment",
            t_start=ts - 120_000,
            t_end=ts - 90_000,
            actor="self",
            project="raw-memory",
            content={
                "title": "Mobile sync planning",
                "text": "Keep mobile sync zero churn when no database or markdown data changed.",
            },
            context={"source_device": "iphone", "time_zone": "UTC"},
            provenance=Provenance(connector="record-for-agent/icloud-drive", source_id="seg-w4f-1"),
            privacy=Privacy(tier="shareable"),
        )
    )["event"]["id"]
    ev_chat = store.ingest_event(
        RawEventIn(
            source="ai_chat",
            kind="chat_turn",
            t_start=ts - 30_000,
            t_end=ts - 29_000,
            actor="self",
            project="raw-memory",
            content={"title": "Sync architecture", "text": "Use deterministic content fingerprints."},
            context={"role": "user", "session_id": "sess-w4f-1"},
            provenance=Provenance(connector="ai_chat", source_id="chat-w4f-1"),
            privacy=Privacy(tier="shareable"),
        )
    )["event"]["id"]
    m_commit = store.remember_from_agent(
        title="Ship zero-churn mobile sync",
        body="Avoid rewriting unchanged mobile snapshots on idle 5-min ticks.",
        kind="commitment",
        project="raw-memory",
        tags=["release"],
        evidence_ids=[ev_chat],
    )["memory"]["id"]
    m_person = store.remember_from_agent(
        title="Lin Wei",
        body="iCloud sync reliability engineer.",
        kind="person",
        project="raw-memory",
        evidence_ids=[ev_chat],
    )["memory"]["id"]
    store.upsert_project_profile(
        {
            "project": "raw-memory",
            "display_name": "Raw Memory",
            "summary": "Local-first personal memory engine.",
            "evidence_ids": [ev_chat],
            "updated_by": "owner",
        }
    )
    return {
        "ev_voice": str(ev_voice),
        "ev_chat": str(ev_chat),
        "m_commit": str(m_commit),
        "m_person": str(m_person),
    }


def _make_dataless_patch(
    monkeypatch: pytest.MonkeyPatch,
    dataless_paths: set[Path],
    *,
    hardlink_paths: set[Path] | None = None,
) -> None:
    real_stat = Path.stat
    sf_dataless = getattr(stat, "SF_DATALESS", 0x40000000)
    hl = hardlink_paths if hardlink_paths is not None else set()

    class _FakeStat:
        def __init__(self, inner: os.stat_result, *, is_dl: bool, nlink: int | None = None) -> None:
            self._inner = inner
            self.st_flags = (
                (getattr(inner, "st_flags", 0) | sf_dataless)
                if is_dl
                else getattr(inner, "st_flags", 0)
            )
            self.st_nlink = nlink if nlink is not None else inner.st_nlink

        def __getattr__(self, item: str) -> Any:
            return getattr(self._inner, item)

    def _patched_stat(self: Path, *, follow_symlinks: bool = True) -> Any:
        st = real_stat(self, follow_symlinks=follow_symlinks)
        if self in dataless_paths or self in hl:
            return _FakeStat(
                st,
                is_dl=(self in dataless_paths),
                nlink=2 if self in hl else None,
            )
        return st

    monkeypatch.setattr(Path, "stat", _patched_stat)


# ---------------------------------------------------------------------------
# 1. Zero-churn 5-min idle refresh: 0 iCloud writes, 0 SF_DATALESS downloads, 0 FTS rebuilds
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("markdown_mode", [False, True])
def test_wave4f_idle_5min_refresh_zero_icloud_churn_zero_hydration_and_zero_fts_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, markdown_mode: bool
) -> None:
    """Idle 5-min periodic ticks on evicted SF_DATALESS iCloud folders must write 0 bytes and call brctl 0 times."""
    hub_dir = tmp_path / "hub"
    fake_icloud = tmp_path / "Library" / "Mobile Documents"
    out_dir = fake_icloud / "iCloud~test~app" / "Documents" / "RawMemory"
    out_dir.mkdir(parents=True)
    monkeypatch.setattr(mobile_publish, "_icloud_drive_root", lambda: fake_icloud.resolve())

    store = HubStore(hub_dir)
    try:
        ids = _seed_store(store)
        if markdown_mode:
            ms = MarkdownMemoryStore(memory_root_dir(hub_dir))
            with monkeypatch.context() as mp:
                mp.setattr(md_memory, "_now_iso", lambda: "2026-12-26T10:00:00+00:00")
                ms.upsert_card(
                    title="Zero Churn Rule",
                    body="Skip idle mobile snapshot rewrites when logical content is unchanged.",
                    kind="fact",
                    project="raw-memory",
                    evidence_ids=[ids["ev_chat"]],
                    reindex=False,
                )
                ms.upsert_card(
                    title="Raw Memory",
                    body="Markdown project card for Raw Memory.",
                    kind="project",
                    project="raw-memory",
                    evidence_ids=[ids["ev_chat"]],
                    reindex=True,
                )

        mobile_sync.configure_mobile_sync(store, out_dir, max_days=30)
        t0 = now_ms()
        clock = {"now": t0}
        monkeypatch.setattr(mobile_sync, "now_ms", lambda: clock["now"])
        monkeypatch.setattr(mobile_export, "now_ms", lambda: clock["now"])

        first = mobile_sync.sync_if_enabled(store, force_export=True)
        assert first is not None and first["ok"] is True
        assert first["files_written"] >= 4
        assert isinstance(first.get("content_fingerprint"), str)
        assert len(first["content_fingerprint"]) == 64

        state_after_pub = load_local_sync_state(hub_dir, out_dir)
        assert state_after_pub is not None
        assert state_after_pub["content_fingerprint"] == first["content_fingerprint"]
        assert state_after_pub["hydration_pending"] is False
        assert state_after_pub["expected_file_sizes"]

        # Snapshot all destination files & simulate macOS evicting EVERY SINGLE ONE to SF_DATALESS
        all_dest_files = sorted(p for p in out_dir.rglob("*") if p.is_file())
        assert len(all_dest_files) >= 5
        before_bytes = {p: p.read_bytes() for p in all_dest_files}
        dataless = set(all_dest_files)
        _make_dataless_patch(monkeypatch, dataless)

        brctl_calls: list[list[str]] = []
        hydrate_calls: list[str] = []
        copy_calls: list[str] = []
        fts_builds: list[str] = []
        tx_writes: list[bool] = []

        real_tx = store._tx

        @contextmanager
        def _spy_tx(write: bool = False, *, batch: bool = False):
            tx_writes.append(bool(write))
            with real_tx(write, batch=batch) as conn:
                yield conn

        monkeypatch.setattr(store, "_tx", _spy_tx)
        monkeypatch.setattr(
            mobile_publish,
            "_kick_brctl_download",
            lambda brctl, path, timeout: brctl_calls.append([brctl, str(path)]) or False,
        )
        monkeypatch.setattr(
            mobile_publish,
            "_materialize_owned_cloud_file",
            lambda path, **_kw: hydrate_calls.append(path.name) or None,
        )
        monkeypatch.setattr(
            mobile_publish,
            "_copy_atomic",
            lambda src, dest: copy_calls.append(dest.name),
        )
        monkeypatch.setattr(
            mobile_export,
            "_build_mobile_fts_sqlite",
            lambda dest, docs, idx: fts_builds.append(dest.name),
        )

        # Advance +5 minutes (+305s) -> periodic freshness triggers, fingerprint matches -> ZERO churn!
        clock["now"] = t0 + 305_000
        idle_tick = mobile_sync.sync_if_enabled(store, force_export=False)
        assert idle_tick is not None
        assert idle_tick["ok"] is True
        assert idle_tick["skipped"] == "unchanged"
        assert idle_tick["skipped_unchanged"] is True
        assert idle_tick["files_written"] == 0
        assert idle_tick["files_exported"] == 0
        assert idle_tick["files_pruned"] == 0
        assert idle_tick["content_fingerprint"] == first["content_fingerprint"]

        assert brctl_calls == []
        assert hydrate_calls == []
        assert copy_calls == []
        assert fts_builds == []
        assert True not in tx_writes
        # Every single iCloud file stays SF_DATALESS and untouched
        assert dataless == set(all_dest_files)
        for p, raw in before_bytes.items():
            assert p.read_bytes() == raw

        # Collector tick logger stays completely silent on unchanged no-op ticks
        log_buf = io.StringIO()
        log_mobile = collectors_cli.make_mobile_sync_tick_logger(tmp_path, stream=log_buf)
        log_mobile(idle_tick)
        assert log_buf.getvalue() == ""

        # +1 minute later (+365s): local last_checked_at_ms prevents re-rendering every 60s!
        export_invocations: list[int] = []
        real_retry = mobile_sync.export_mobile_snapshot_with_retry
        monkeypatch.setattr(
            mobile_sync,
            "export_mobile_snapshot_with_retry",
            lambda *a, **kw: export_invocations.append(1) or real_retry(*a, **kw),
        )
        clock["now"] = t0 + 365_000
        minute_6 = mobile_sync.sync_if_enabled(store, force_export=False)
        assert minute_6 == {"ok": True}
        assert export_invocations == []

        # +5 minutes after the no-op check (+610s): triggers check again and still skips with 0 churn!
        clock["now"] = t0 + 610_000
        minute_10 = mobile_sync.sync_if_enabled(store, force_export=False)
        assert minute_10 is not None and minute_10["ok"] is True
        assert minute_10["skipped"] == "unchanged"
        assert len(export_invocations) == 1
        assert brctl_calls == [] and hydrate_calls == [] and copy_calls == [] and fts_builds == []

        # Manually backdating snapshot_manifest.json mtime invalidates checked_manifest_mtime_ms
        # so tests or external mtime resets trigger a fresh check immediately.
        manifest_path = out_dir / "snapshot_manifest.json"
        old_s = (clock["now"] - 400_000) / 1000.0
        os.utime(manifest_path, (old_s, old_s))
        backdated_tick = mobile_sync.sync_if_enabled(store, force_export=False)
        assert backdated_tick is not None and backdated_tick["skipped"] == "unchanged"
        assert len(export_invocations) == 2
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. Genuine data changes, force_export=True, missing dest, and unfinished journal still publish
# ---------------------------------------------------------------------------


def test_wave4f_genuine_changes_force_missing_dest_and_unfinished_journal_always_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real DB/MD edits, revocations, missing destination files, unfinished journals, and force=True MUST publish."""
    hub_dir = tmp_path / "hub"
    out_dir = tmp_path / "mobile_out"
    store = HubStore(hub_dir)
    try:
        ids = _seed_store(store)
        mobile_sync.configure_mobile_sync(store, out_dir, max_days=30)
        t0 = now_ms()
        clock = {"now": t0}
        monkeypatch.setattr(mobile_sync, "now_ms", lambda: clock["now"])
        monkeypatch.setattr(mobile_export, "now_ms", lambda: clock["now"])

        r0 = mobile_sync.sync_if_enabled(store, force_export=True)
        assert r0 is not None and r0["ok"] is True
        fp0 = r0["content_fingerprint"]

        # 1. Explicit force_export=True with unchanged data still republishes & advances exported_at_ms
        clock["now"] = t0 + 10_000
        r_force = mobile_sync.sync_if_enabled(store, force_export=True)
        assert r_force is not None and r_force["ok"] is True
        assert "skipped" not in r_force
        assert r_force["content_fingerprint"] == fp0
        mv2_force = json.loads((out_dir / "memory_v2.json").read_text(encoding="utf-8"))
        assert mv2_force["exported_at_ms"] == t0 + 10_000

        # 2. New shareable memory -> next 5-min periodic tick detects new fingerprint and publishes
        store.remember_from_agent(
            title="New architectural decision",
            body="Unify prewarm and publish under one bounded hydration deadline.",
            kind="fact",
            project="raw-memory",
            evidence_ids=[ids["ev_chat"]],
        )
        clock["now"] = t0 + 320_000
        r_new_mem = mobile_sync.sync_if_enabled(store, force_export=False)
        assert r_new_mem is not None and r_new_mem["ok"] is True
        assert "skipped" not in r_new_mem
        assert r_new_mem["content_fingerprint"] != fp0
        assert "New architectural decision" in (out_dir / "memory_v2.json").read_text(encoding="utf-8")
        fp1 = r_new_mem["content_fingerprint"]

        # 3. Privacy revocation (downgrade voice clip) -> next 5-min tick prunes revoked content
        store.update_raw_privacy(ids["ev_voice"], "local_only")
        clock["now"] = t0 + 640_000
        r_revoked = mobile_sync.sync_if_enabled(store, force_export=False)
        assert r_revoked is not None and r_revoked["ok"] is True
        assert "skipped" not in r_revoked
        assert r_revoked["content_fingerprint"] != fp1
        assert ids["ev_voice"] not in (out_dir / "memory_v2.json").read_text(encoding="utf-8")
        fp2 = r_revoked["content_fingerprint"]

        # 4. Missing cloud destination file (e.g. memory_v2.json deleted) -> periodic tick republishes!
        (out_dir / "memory_v2.json").unlink()
        clock["now"] = t0 + 960_000
        r_missing = mobile_sync.sync_if_enabled(store, force_export=False)
        assert r_missing is not None and r_missing["ok"] is True
        assert "skipped" not in r_missing
        assert (out_dir / "memory_v2.json").is_file()
        assert r_missing["content_fingerprint"] == fp2

        # 5. Missing snapshot_manifest.json triggers immediate republish even BEFORE 5 minutes!
        (out_dir / "snapshot_manifest.json").unlink()
        clock["now"] = t0 + 965_000
        r_missing_manifest = mobile_sync.sync_if_enabled(store, force_export=False)
        assert r_missing_manifest is not None and r_missing_manifest["ok"] is True
        assert "skipped" not in r_missing_manifest
        assert (out_dir / "snapshot_manifest.json").is_file()

        # 6. Unfinished 2-hash receipt journal bypasses no-op skip and self-heals to 1-hash receipt!
        rec_path = hub_dir / "mobile_exports" / f"{export_receipt_key(out_dir)}.json"
        rec_doc = json.loads(rec_path.read_text(encoding="utf-8"))
        rec_doc["MEMORY.md"] = [rec_doc["MEMORY.md"][0], "0" * 64]
        rec_path.write_text(json.dumps(rec_doc), encoding="utf-8")
        clock["now"] = t0 + 1_300_000
        r_journal = mobile_sync.sync_if_enabled(store, force_export=False)
        assert r_journal is not None and r_journal["ok"] is True
        assert "skipped" not in r_journal
        healed_rec = json.loads(rec_path.read_text(encoding="utf-8"))
        assert all(len(v) == 1 for v in healed_rec.values())

        # 7. Markdown card edit triggers publish on next 5-min periodic tick
        ms = MarkdownMemoryStore(memory_root_dir(hub_dir))
        with monkeypatch.context() as mp:
            mp.setattr(md_memory, "_now_iso", lambda: "2026-12-26T12:00:00+00:00")
            card = ms.upsert_card(
                title="Markdown Card V1",
                body="Original body before edit.",
                kind="fact",
                project="raw-memory",
                evidence_ids=[ids["ev_chat"]],
                reindex=True,
            )
        clock["now"] = t0 + 1_650_000
        r_md1 = mobile_sync.sync_if_enabled(store, force_export=False)
        assert r_md1 is not None and r_md1["ok"] is True and "skipped" not in r_md1
        fp_md1 = r_md1["content_fingerprint"]

        with monkeypatch.context() as mp:
            mp.setattr(md_memory, "_now_iso", lambda: "2026-12-26T12:05:00+00:00")
            ms.upsert_card(
                title="Markdown Card V1",
                body="Edited markdown body MUST invalidate fingerprint.",
                kind="fact",
                project="raw-memory",
                evidence_ids=[ids["ev_chat"]],
                card_id=card.id,
                rel_path=card.rel_path,
                reindex=True,
            )
        clock["now"] = t0 + 2_000_000
        r_md2 = mobile_sync.sync_if_enabled(store, force_export=False)
        assert r_md2 is not None and r_md2["ok"] is True and "skipped" not in r_md2
        assert r_md2["content_fingerprint"] != fp_md1
        assert "Edited markdown body MUST invalidate fingerprint." in (
            out_dir / "memory_v2.json"
        ).read_text(encoding="utf-8")
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. Unified bounded hydration budget (<= 10s, NOT 25s or 77s) & clean watch deferral
# ---------------------------------------------------------------------------


def test_wave4f_unified_hydration_deadline_and_watch_deferral_never_freeze_77s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stalled iCloud hydration spends at most ONE unified <= 10s budget, kicks brctl once, defers, and recovers next tick."""
    hub_dir = tmp_path / "hub"
    fake_icloud = tmp_path / "Library" / "Mobile Documents"
    out_dir = fake_icloud / "iCloud~test~app" / "Documents" / "RawMemory"
    out_dir.mkdir(parents=True)
    monkeypatch.setattr(mobile_publish, "_icloud_drive_root", lambda: fake_icloud.resolve())

    store = HubStore(hub_dir)
    try:
        ids = _seed_store(store)
        mobile_sync.configure_mobile_sync(store, out_dir, max_days=30)
        t0 = now_ms()
        wall_clock = {"now": t0}
        monkeypatch.setattr(mobile_sync, "now_ms", lambda: wall_clock["now"])
        monkeypatch.setattr(mobile_export, "now_ms", lambda: wall_clock["now"])

        assert mobile_sync.sync_if_enabled(store, force_export=True)["ok"] is True

        # Evict the 3 files that change on a real data mutation
        manifest_path = out_dir / "snapshot_manifest.json"
        mv2_path = out_dir / "memory_v2.json"
        fts_path = out_dir / "mobile_fts.sqlite"
        dataless = {manifest_path, mv2_path, fts_path}
        _make_dataless_patch(monkeypatch, dataless)

        # Add genuine new data so export MUST publish
        store.remember_from_agent(
            title="Real change during iCloud throttle",
            body="Must hydrate boundedly without blocking collectors watch for 77 seconds.",
            kind="fact",
            project="raw-memory",
            evidence_ids=[ids["ev_chat"]],
        )

        # Simulated monotonic clock so we verify exact bounded hydration elapsed time instantly
        mono = {"t": 1000.0}
        sleeps: list[float] = []
        brctl_kicks: list[str] = []
        verify_calls: list[int] = []

        def _fake_mono() -> float:
            return mono["t"]

        def _fake_sleep(dt: float) -> None:
            sleeps.append(dt)
            mono["t"] += dt

        def _stalled_brctl(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
            brctl_kicks.append(Path(argv[-1]).name)
            mono["t"] += 0.05
            return subprocess.CompletedProcess(argv, 0, "", "")

        real_verify_ro = mobile_export._verify_snapshot_ro

        def _counting_verify_ro(*args: Any, **kwargs: Any) -> Any:
            verify_calls.append(1)
            return real_verify_ro(*args, **kwargs)

        monkeypatch.setattr(time, "monotonic", _fake_mono)
        monkeypatch.setattr(time, "sleep", _fake_sleep)
        monkeypatch.setattr(mobile_export, "_verify_snapshot_ro", _counting_verify_ro)
        monkeypatch.setattr(mobile_publish, "_resolve_brctl", lambda: "/usr/bin/brctl")
        monkeypatch.setattr(mobile_publish.subprocess, "run", _stalled_brctl)

        # Tick 1 (60s watch tick after +5 min): stalls in prewarm up to single 10s deadline,
        # publish_snapshot does NOT wait another 10s, and sync_if_enabled does NOT retry 3x
        # synchronously (no 77s freeze!).
        wall_clock["now"] = t0 + 310_000
        start_mono = mono["t"]
        deferred = mobile_sync.sync_if_enabled(store, force_export=False)
        elapsed_tick1 = mono["t"] - start_mono

        assert deferred is not None
        assert deferred["ok"] is True
        assert deferred["skipped"] == "cloud_placeholder_hydrating"
        assert deferred["deferred"] is True
        assert deferred["reason"] == "cloud_placeholder_hydrating"
        assert elapsed_tick1 <= DEFAULT_HYDRATE_TIMEOUT_SECONDS + 0.5
        assert elapsed_tick1 < 12.0  # Strict <= 12s bound (was 77-82s!)
        assert len(verify_calls) == 1  # Strictly 1 attempt, zero synchronous retries!
        assert sleeps and max(sleeps) <= 0.101  # Only <= 0.1s poll intervals, zero backoff sleeps!
        # Each changed dataless file was kicked ONCE up front (not 2x prewarm+publish, not 3x retries!)
        assert sorted(brctl_kicks) == ["memory_v2.json", "mobile_fts.sqlite", "snapshot_manifest.json"]

        # Local state marks hydration_pending=True while preserving last published fingerprint
        st_def = load_local_sync_state(hub_dir, out_dir)
        assert st_def is not None
        assert st_def["hydration_pending"] is True
        assert st_def["hydration_deferred_count"] == 1
        assert st_def["content_fingerprint"] is not None

        # Collector tick logger emits 0 false 409 errors on deferred hydration
        log_buf = io.StringIO()
        log_mobile = collectors_cli.make_mobile_sync_tick_logger(tmp_path, stream=log_buf)
        log_mobile(deferred)
        assert log_buf.getvalue() == ""

        # Tick 2: 60 seconds later (ONLY 60s, NOT 5 min!), iCloud finished hydrating asynchronously!
        # sync_if_enabled sees hydration_pending=True and immediately completes publish in ~0s!
        dataless.clear()
        brctl_kicks.clear()
        sleeps.clear()
        verify_calls.clear()
        wall_clock["now"] = t0 + 370_000
        t2_start = mono["t"]
        recovered = mobile_sync.sync_if_enabled(store, force_export=False)
        assert recovered is not None and recovered["ok"] is True
        assert "skipped" not in recovered
        assert "deferred" not in recovered
        assert (mono["t"] - t2_start) < 0.5
        assert brctl_kicks == []
        assert sleeps == []
        assert "Real change during iCloud throttle" in mv2_path.read_text(encoding="utf-8")

        st_done = load_local_sync_state(hub_dir, out_dir)
        assert st_done is not None
        assert st_done["hydration_pending"] is False
        assert st_done["hydration_deferred_count"] == 0

        # Direct caller (CLI / defer_on_cloud_placeholder=False, max_attempts=3) ALSO caps at ONE
        # unified bounded budget when hydration actually exhausts the deadline (never 3 x 25s = 75s!).
        wall_clock["now"] = t0 + 380_000
        dataless.update({manifest_path, mv2_path})
        brctl_kicks.clear()
        sleeps.clear()
        verify_calls.clear()
        t3_start = mono["t"]
        with pytest.raises(HubStoreError, match="cloud placeholder") as exc_cli:
            mobile_sync.export_mobile_snapshot_with_retry(
                store,
                out_dir,
                max_attempts=3,
                retry_delay_s=0.25,
                hydrate_timeout_seconds=8.0,
                defer_on_cloud_placeholder=False,
            )
        elapsed_cli = mono["t"] - t3_start
        assert exc_cli.value.status == 409
        assert getattr(exc_cli.value, "transient_cloud_placeholder", False) is True
        assert elapsed_cli <= 8.5  # Single 8s budget, NOT 3 x (15+10) = 75s!
        assert len(verify_calls) == 1  # Stopped after attempt 1 once shared budget expired!
        assert sleeps and max(sleeps) <= 0.101
        assert sorted(brctl_kicks) == ["memory_v2.json", "snapshot_manifest.json"]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 4. Security invariants: external edits (same-length & size-changed), symlinks, hardlinks,
#    FIFOs, corrupt state self-heal, and mid-render privacy revocation!
# ---------------------------------------------------------------------------


def test_wave4f_security_guards_external_edits_symlinks_hardlinks_fifos_and_revocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No-op fast path and local state MUST preserve 100% of 409 external-edit, symlink, hardlink, FIFO & revocation guards."""
    hub_dir = tmp_path / "hub"
    fake_icloud = tmp_path / "Library" / "Mobile Documents"
    out_dir = fake_icloud / "iCloud~test~app" / "Documents" / "RawMemory"
    out_dir.mkdir(parents=True)
    monkeypatch.setattr(mobile_publish, "_icloud_drive_root", lambda: fake_icloud.resolve())

    store = HubStore(hub_dir)
    try:
        ids = _seed_store(store)
        mobile_sync.configure_mobile_sync(store, out_dir, max_days=30)
        t0 = now_ms()
        clock = {"now": t0}
        monkeypatch.setattr(mobile_sync, "now_ms", lambda: clock["now"])
        monkeypatch.setattr(mobile_export, "now_ms", lambda: clock["now"])

        assert mobile_sync.sync_if_enabled(store, force_export=True)["ok"] is True

        mem_md = out_dir / "MEMORY.md"
        orig_md = mem_md.read_bytes()

        # 1. Exact SAME-BYTE-LENGTH external edit on locally materialized MEMORY.md ->
        #    caught immediately on periodic no-op tick with 409, NEVER overwritten!
        assert len(orig_md) >= 10
        tampered_same_len = (b"X" if orig_md[:1] != b"X" else b"Y") + orig_md[1:]
        assert len(tampered_same_len) == len(orig_md)
        mem_md.write_bytes(tampered_same_len)

        clock["now"] = t0 + 310_000
        res_same_len = mobile_sync.sync_if_enabled(store, force_export=False)
        assert res_same_len == {"ok": False, "error": "HubStoreError", "status": 409}
        assert mem_md.read_bytes() == tampered_same_len
        mem_md.write_bytes(orig_md)

        # 2. Size-changed external edit on SF_DATALESS file -> no-op check refuses skip ->
        #    publish_snapshot hydrates, verifies SHA, fails 409, and NEVER overwrites!
        edited_md = orig_md + b"\n# External user note\n"
        mem_md.write_bytes(edited_md)
        dataless = {mem_md}
        hardlinks: set[Path] = set()
        _make_dataless_patch(monkeypatch, dataless, hardlink_paths=hardlinks)
        hydrated: list[str] = []

        def _hydrate_ok(path: Path, **_kw: Any) -> Any:
            hydrated.append(path.name)
            dataless.discard(path)
            return cloud_files.local_file_stat(path)

        monkeypatch.setattr(mobile_publish, "_materialize_owned_cloud_file", _hydrate_ok)
        clock["now"] = t0 + 620_000
        res_dl_edit = mobile_sync.sync_if_enabled(store, force_export=False)
        assert res_dl_edit == {"ok": False, "error": "HubStoreError", "status": 409}
        assert "MEMORY.md" in hydrated
        assert mem_md.read_bytes() == edited_md
        mem_md.write_bytes(orig_md)
        dataless.clear()

        # 3. Hardlink (st_nlink=2) on owned file during no-op tick fails closed 409 without hydrating
        hardlinks.add(mem_md)
        hydrated.clear()
        clock["now"] = t0 + 930_000
        res_hl = mobile_sync.sync_if_enabled(store, force_export=False)
        assert res_hl == {"ok": False, "error": "HubStoreError", "status": 409}
        assert hydrated == []
        hardlinks.clear()

        # 4. Symlink planted at local sync state file fails closed with 400 (refuses to follow!)
        state_file = local_sync_state_path(hub_dir, out_dir)
        state_backup = state_file.read_bytes()
        outside = tmp_path / "outside_state.json"
        outside.write_text('{"schema_version": 1}', encoding="utf-8")
        state_file.unlink()
        state_file.symlink_to(outside)
        clock["now"] = t0 + 1_240_000
        res_sym_state = mobile_sync.sync_if_enabled(store, force_export=False)
        assert res_sym_state == {"ok": False, "error": "HubStoreError", "status": 400}
        state_file.unlink()

        # 5. Named FIFO planted at local sync state file fails closed immediately (< 0.5s) with 409!
        os.mkfifo(state_file)
        t_fifo = time.monotonic()
        res_fifo_state = mobile_sync.sync_if_enabled(store, force_export=False)
        assert (time.monotonic() - t_fifo) < 0.5
        assert res_fifo_state == {"ok": False, "error": "HubStoreError", "status": 409}
        state_file.unlink()

        # 6. Corrupt JSON in local sync state backs up .corrupt-* and self-heals cleanly via full publish!
        state_file.write_text("{not valid json", encoding="utf-8")
        clock["now"] = t0 + 1_550_000
        res_corrupt = mobile_sync.sync_if_enabled(store, force_export=False)
        assert res_corrupt is not None and res_corrupt["ok"] is True
        assert "skipped" not in res_corrupt
        assert list(state_file.parent.glob(f"{state_file.name}.corrupt-*"))
        assert load_local_sync_state(hub_dir, out_dir) is not None

        # 7. Mid-render privacy revocation during an otherwise-unchanged periodic no-op tick
        #    MUST be caught by _verify_snapshot_ro -> 409 -> retry -> publish pruned snapshot!
        state_file.write_bytes(state_backup)
        # Re-publish cleanly first so state & receipt match current DB
        clock["now"] = t0 + 1_600_000
        assert mobile_sync.sync_if_enabled(store, force_export=True)["ok"] is True

        real_render = mobile_export._render_snapshot
        revoked_once = {"done": False}

        def _revoke_mid_noop_render(*args: Any, **kwargs: Any) -> dict[str, Any]:
            rendered = real_render(*args, **kwargs)
            if not revoked_once["done"]:
                revoked_once["done"] = True
                store.update_raw_privacy(ids["ev_voice"], "local_only")
            return rendered

        monkeypatch.setattr(mobile_export, "_render_snapshot", _revoke_mid_noop_render)
        monkeypatch.setattr(mobile_sync.time, "sleep", lambda _d: None)
        clock["now"] = t0 + 1_950_000
        res_race = mobile_sync.sync_if_enabled(store, force_export=False)
        assert revoked_once["done"] is True
        assert res_race is not None and res_race["ok"] is True
        assert "skipped" not in res_race
        assert ids["ev_voice"] not in (out_dir / "memory_v2.json").read_text(encoding="utf-8")
    finally:
        store.close()
