"""Wave 3Y-2 regressions: P0-2 Mobile Sync zero SQLite write lock + SF_DATALESS 409 cure & P1-4 bounded O_NOFOLLOW/S_ISREG reads."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import sqlite3
import stat
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from context_hub import cloud_files, mobile_export, mobile_publish, mobile_sync
from context_hub.audio_curation import transcript_hash
from context_hub.md_memory import (
    MAX_MARKDOWN_CARD_BYTES,
    MarkdownFileReadError,
    MarkdownMemoryStore,
    read_regular_bytes_bounded,
    read_regular_text_bounded,
)
from context_hub.md_memory_bridge import memory_root_dir
from context_hub.mobile_export import (
    _export_episode_records,
    _shareable_candidate_projects,
    export_mobile_snapshot,
)
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore, HubStoreError


def _ingest_note(
    store: HubStore,
    source_id: str,
    text: str,
    *,
    source: str = "ai_chat",
    kind: str = "chat_turn",
    project: str | None = None,
    privacy_tier: str = "shareable",
    t_start: int | None = None,
    context: dict[str, Any] | None = None,
    valid_until: int | None = None,
) -> str:
    ts = now_ms() - 60_000 if t_start is None else t_start
    res = store.ingest_event(
        RawEventIn(
            source=source,
            kind=kind,
            t_start=ts,
            t_end=ts + 1_000,
            actor="self",
            project=project,
            content={"title": f"Note {source_id}", "text": text},
            context=context if context is not None else {"role": "user", "session_id": f"s_{source_id}"},
            provenance=Provenance(connector=f"test.{source}", source_id=source_id),
            privacy=Privacy(tier=privacy_tier),
        )
    )
    ev_id = str(res["event"]["id"])
    if valid_until is not None:
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET valid_until=? WHERE id=?", (valid_until, ev_id))
    return ev_id


def _seed_voice(store: HubStore, source_id: str, text: str, *, t_start: int | None = None) -> str:
    ts = now_ms() - 120_000 if t_start is None else t_start
    return str(
        store.ingest_event(
            RawEventIn(
                source="voice",
                kind="transcript_segment",
                t_start=ts,
                t_end=ts + 30_000,
                actor="self",
                content={"title": text[:40], "text": text},
                context={"source_device": "iphone", "time_zone": "UTC"},
                provenance=Provenance(connector="record-for-agent/icloud-drive", source_id=source_id),
                privacy=Privacy(tier="shareable"),
            )
        )["event"]["id"]
    )


def _init_md(hub_dir: Path) -> MarkdownMemoryStore:
    ms = MarkdownMemoryStore(memory_root_dir(hub_dir))
    ms.reindex_toc()
    return ms


# ---------------------------------------------------------------------------
# P0-2A: Zero SQLite BEGIN IMMEDIATE write lock during guard.verify & publish_snapshot
# ---------------------------------------------------------------------------


def test_p0_2_export_never_opens_sqlite_write_tx_or_blocks_concurrent_writers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """export_mobile_snapshot must NEVER invoke store._tx(True) or hold a write lock across publish_snapshot."""
    hub_dir = tmp_path / "hub"
    out_md = tmp_path / "out_md"
    out_sql = tmp_path / "out_sql"
    store = HubStore(hub_dir)
    try:
        ev = _ingest_note(store, "ev-nolock-1", "Shareable engineering note.", project="alpha")
        store.remember_from_agent(
            title="Keep SQLite write lock short",
            body="Never hold BEGIN IMMEDIATE during iCloud Drive fsync.",
            kind="fact",
            project="alpha",
            evidence_ids=[ev],
        )
        store.upsert_project_profile(
            {
                "project": "alpha",
                "display_name": "Alpha",
                "summary": "Core alpha project.",
                "evidence_ids": [ev],
                "updated_by": "owner",
            }
        )

        tx_log: list[bool] = []
        active_write_tx = 0
        publish_saw_write_tx: list[bool] = []
        writer_succeeded_during_publish = threading.Event()
        publish_entered = threading.Event()
        allow_publish_finish = threading.Event()

        real_tx = store._tx

        @contextmanager
        def _spy_tx(write: bool = False, *, batch: bool = False):
            nonlocal active_write_tx
            tx_log.append(bool(write))
            if write:
                active_write_tx += 1
            try:
                with real_tx(write, batch=batch) as conn:
                    yield conn
            finally:
                if write:
                    active_write_tx -= 1

        monkeypatch.setattr(store, "_tx", _spy_tx)

        real_copy = mobile_publish._copy_atomic

        def _slow_copy_checking_lock(src: Path, dest: Path) -> None:
            publish_saw_write_tx.append(active_write_tx > 0)
            if dest.name == "MEMORY.md" and not publish_entered.is_set():
                publish_entered.set()
                # Wait until a separate SQLite connection acquires BEGIN IMMEDIATE and commits!
                assert allow_publish_finish.wait(timeout=5.0)
            real_copy(src, dest)

        monkeypatch.setattr(mobile_publish, "_copy_atomic", _slow_copy_checking_lock)

        # Spawn a concurrent SQLite writer on a SEPARATE connection that must commit
        # immediately while publish_snapshot is mid-copy (proving 0 BEGIN IMMEDIATE lock held!).
        writer_errors: list[Exception] = []

        def _concurrent_writer() -> None:
            try:
                assert publish_entered.wait(timeout=5.0)
                con = sqlite3.connect(str(store.db_path), timeout=0.5, isolation_level=None)
                try:
                    con.execute("BEGIN IMMEDIATE")
                    con.execute(
                        "INSERT INTO collector_status(collector, source, status, items_synced, message, updated_at) "
                        "VALUES ('test_concurrent', 'window', 'ok', 1, 'unblocked', ?) "
                        "ON CONFLICT(collector) DO UPDATE SET updated_at=excluded.updated_at",
                        (now_ms(),),
                    )
                    con.execute("COMMIT")
                    writer_succeeded_during_publish.set()
                finally:
                    con.close()
            except Exception as exc:  # pragma: no cover - diagnostic capture
                writer_errors.append(exc)
            finally:
                allow_publish_finish.set()

        t = threading.Thread(target=_concurrent_writer, daemon=True)
        t.start()
        res_sql = export_mobile_snapshot(store, out_sql)
        t.join(timeout=5.0)

        assert res_sql["ok"] is True
        assert writer_errors == []
        assert writer_succeeded_during_publish.is_set()
        assert True not in tx_log, f"export_mobile_snapshot opened a write tx: {tx_log}"
        assert publish_saw_write_tx and all(seen is False for seen in publish_saw_write_tx)

        # Also verify Markdown-First mode opens 0 write transactions AND skips store.list_projects!
        monkeypatch.setattr(mobile_publish, "_copy_atomic", real_copy)
        ms = _init_md(hub_dir)
        ms.upsert_card(
            title="Alpha",
            body="Markdown alpha card.",
            kind="project",
            project="alpha",
            evidence_ids=[ev],
            reindex=True,
        )
        tx_log.clear()
        list_proj_calls: list[bool] = []
        monkeypatch.setattr(
            store,
            "list_projects",
            lambda **_kw: list_proj_calls.append(True) or [],
        )
        res_md = export_mobile_snapshot(store, out_md)
        assert res_md["ok"] is True
        assert True not in tx_log
        assert list_proj_calls == []
    finally:
        store.close()


def test_p0_2_concurrent_revocation_during_publish_still_fails_closed_409(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Privacy downgrade during publish_snapshot hydration OR right before manifest MUST still 409."""
    hub_dir = tmp_path / "hub"
    out_dir = tmp_path / "out"
    store = HubStore(hub_dir)
    try:
        ev = _seed_voice(store, "seg-race-1", "Sensitive meeting note about Q4 roadmap.")
        first = export_mobile_snapshot(store, out_dir)
        assert first["ok"] is True
        manifest_before = (out_dir / "snapshot_manifest.json").read_bytes()

        # Case 1: Downgrade happens during publish_snapshot copy (caught by before_manifest hook!)
        real_copy = mobile_publish._copy_atomic
        downgraded = False

        def _downgrade_mid_copy(src: Path, dest: Path) -> None:
            nonlocal downgraded
            if dest.name == "memory_v2.json" and not downgraded:
                downgraded = True
                store.update_raw_privacy(ev, "local_only")
            real_copy(src, dest)

        monkeypatch.setattr(mobile_publish, "_copy_atomic", _downgrade_mid_copy)
        with pytest.raises(HubStoreError, match="changed") as exc_info:
            export_mobile_snapshot(store, out_dir)
        assert downgraded is True
        assert exc_info.value.status == 409
        # Old manifest remains intact (tainted snapshot manifest was never published!)
        assert (out_dir / "snapshot_manifest.json").read_bytes() == manifest_before

        # Next clean export recovers via receipt journal and publishes the pruned/redacted snapshot!
        monkeypatch.setattr(mobile_publish, "_copy_atomic", real_copy)
        recovered = export_mobile_snapshot(store, out_dir)
        assert recovered["ok"] is True
        assert ev not in (out_dir / "memory_v2.json").read_text(encoding="utf-8")

        # Case 2: Wall-clock valid_until expiry crossing AFTER initial verify (during publish_snapshot!)
        # must be caught by earliest_expiry_ms + before_publish and fail closed with 409!
        t_base = now_ms()
        ev_exp = _ingest_note(
            store,
            "ev-exp-race",
            "Short-lived event expiring mid-publish.",
            project="exp-proj",
            valid_until=t_base + 5_000,
        )
        store.remember_from_agent(
            title="Short-lived memory",
            body="Expires right before publish commits.",
            kind="fact",
            project="exp-proj",
            evidence_ids=[ev_exp],
        )
        clock = {"now": t_base}
        monkeypatch.setattr(mobile_export, "now_ms", lambda: clock["now"])
        real_sha = mobile_publish._sha

        def _advance_clock_past_expiry(path: Path, *, check_regular_single_link: bool = False) -> str:
            if check_regular_single_link:
                clock["now"] = t_base + 10_000
            return real_sha(path, check_regular_single_link=check_regular_single_link)

        monkeypatch.setattr(mobile_publish, "_sha", _advance_clock_past_expiry)
        with pytest.raises(HubStoreError, match="changed") as exc_exp:
            export_mobile_snapshot(store, out_dir)
        assert exc_exp.value.status == 409
    finally:
        store.close()


def test_p0_2_sf_dataless_re_eviction_right_before_sha_recovers_boundedly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If macOS File Provider re-evicts an owned file right before _sha, publish_snapshot re-hydrates once."""
    hub_dir = tmp_path / "hub"
    fake_icloud = tmp_path / "Library" / "Mobile Documents"
    out_dir = fake_icloud / "iCloud~test~app" / "Documents" / "RawMemory"
    out_dir.mkdir(parents=True)
    monkeypatch.setattr(mobile_publish, "_icloud_drive_root", lambda: fake_icloud.resolve())

    store = HubStore(hub_dir)
    try:
        _seed_voice(store, "seg-reevict-1", "Voice note for re-eviction before SHA test.")
        assert export_mobile_snapshot(store, out_dir)["ok"] is True

        manifest_path = out_dir / "snapshot_manifest.json"
        dataless: set[Path] = set()
        real_stat = Path.stat
        sf_dataless = getattr(stat, "SF_DATALESS", 0x40000000)

        class _FakeStat:
            def __init__(self, inner: os.stat_result) -> None:
                self._inner = inner
                self.st_flags = getattr(inner, "st_flags", 0) | sf_dataless

            def __getattr__(self, item: str) -> Any:
                return getattr(self._inner, item)

        monkeypatch.setattr(
            Path,
            "stat",
            lambda self, *, follow_symlinks=True: (
                _FakeStat(real_stat(self, follow_symlinks=follow_symlinks))
                if self in dataless
                else real_stat(self, follow_symlinks=follow_symlinks)
            ),
        )

        # Simulate File Provider evicting manifest_path right on the first _sha call!
        real_sha = mobile_publish._sha
        evicted_once = {"done": False}
        rehydrated: list[str] = []

        def _sha_with_eviction(path: Path, *, check_regular_single_link: bool = False) -> str:
            if check_regular_single_link and path == manifest_path and not evicted_once["done"]:
                evicted_once["done"] = True
                dataless.add(manifest_path)
            return real_sha(path, check_regular_single_link=check_regular_single_link)

        def _rehydrate(path: Path, *, timeout_seconds: float = 5.0, deadline: float | None = None):
            del timeout_seconds, deadline
            rehydrated.append(path.name)
            dataless.discard(path)
            return cloud_files.local_file_stat(path)

        monkeypatch.setattr(mobile_publish, "_sha", _sha_with_eviction)
        monkeypatch.setattr(mobile_publish, "_materialize_owned_cloud_file", _rehydrate)

        res = export_mobile_snapshot(store, out_dir)
        assert res["ok"] is True
        assert evicted_once["done"] is True
        assert rehydrated == ["snapshot_manifest.json"]
    finally:
        store.close()


def test_p0_2_concurrent_exports_serialize_via_publish_lock(tmp_path: Path) -> None:
    """Parallel export_mobile_snapshot calls targeting the same output dir serialize cleanly."""
    hub_dir = tmp_path / "hub"
    out_dir = tmp_path / "shared_out"
    store = HubStore(hub_dir)
    try:
        _ingest_note(store, "ev-par-1", "Shared note for concurrent export test.", project="alpha")
        results: list[dict[str, Any]] = []
        errors: list[Exception] = []
        barrier = threading.Barrier(3)

        def _worker() -> None:
            try:
                barrier.wait(timeout=5.0)
                results.append(export_mobile_snapshot(store, out_dir))
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15.0)

        assert errors == []
        assert len(results) == 3 and all(r["ok"] is True for r in results)
        manifest = json.loads((out_dir / "snapshot_manifest.json").read_text(encoding="utf-8"))
        for entry in manifest["files"]:
            fp = out_dir / entry["path"]
            assert fp.is_file()
            assert hashlib.sha256(fp.read_bytes()).hexdigest() == entry["sha256"]
    finally:
        store.close()


def test_p0_2_candidate_projects_and_fast_episodes_match_store_exact(tmp_path: Path) -> None:
    """Targeted candidate project check and indexed episode LIMIT-16 helper match store 100%."""
    store = HubStore(tmp_path / "hub")
    try:
        now = now_ms()
        # 1. Diverse project visibility cases for _shareable_candidate_projects
        ev_reg = _ingest_note(store, "p-reg", "Regular project event", project="proj-regular")
        _ingest_note(store, "p-priv", "Local only project", project="proj-private", privacy_tier="local_only")
        _ingest_note(
            store, "p-exp", "Expired project", project="proj-expired", valid_until=now - 5_000
        )
        _ingest_note(store, "p-vault", "Vault event", source="vault", project="proj-vault")
        _ingest_note(
            store,
            "p-cal-polluted",
            "Holiday calendar event",
            source="calendar.local",
            project="US Holidays",
            context={"calendar": "US Holidays"},
        )
        _ingest_note(
            store,
            "p-cal-clean",
            "Project meeting on work calendar",
            source="calendar.local",
            project="proj-cal-real",
            context={"calendar": "Work"},
        )
        _seed_voice(store, "p-voice-1", "Voice note for voice project")
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET project='proj-voice' WHERE source='voice'")
            conn.execute(
                """INSERT INTO decisions
                   (id, project, topic, statement, status, authority, confidence,
                    valid_at, privacy_tier, curated_by, revision, created_at, updated_at)
                   VALUES ('dec_proj_only', 'proj-dec-only', 'Storage', 'Use WAL mode',
                           'active', 'owner', 1.0, ?, 'shareable', 'owner', 1, ?, ?)""",
                (now, now, now),
            )
            conn.execute(
                "INSERT INTO decision_evidence(decision_id, raw_id) VALUES ('dec_proj_only', ?)",
                (ev_reg,),
            )
        # Noise slug with raw event, NOT in profiles/memories vs IN profiles
        _ingest_note(store, "p-noise-1", "Noise slug event", project="tmp")
        _ingest_note(store, "p-noise-2", "Profiled noise slug", project="test")
        store.upsert_project_profile(
            {
                "project": "test",
                "display_name": "Test Suite",
                "summary": "Explicitly profiled project.",
                "evidence_ids": [ev_reg],
                "updated_by": "owner",
            }
        )

        candidates = {
            "proj-regular",
            "proj-private",
            "proj-expired",
            "proj-vault",
            "US Holidays",
            "proj-cal-real",
            "proj-voice",
            "proj-dec-only",
            "proj-unknown",
            "tmp",
            "test",
        }
        full_projects = {
            str(p["project"])
            for p in store.list_projects(agent=True)
            if str(p.get("project") or "").strip() not in {"", "unassigned", "vault"}
        }
        expected = candidates & full_projects
        with store.read_snapshot() as conn:
            actual = _shareable_candidate_projects(conn, store, candidates, at_ms=now)
        assert actual == expected
        assert "proj-regular" in actual
        # The seeded decision lacks explicit confirmation. It must not publish its project.
        assert "proj-dec-only" not in actual
        with store._tx(True) as conn:
            conn.execute("UPDATE decisions SET authority='user_confirmed' WHERE id='dec_proj_only'")
        with store.read_snapshot() as conn:
            assert "proj-dec-only" in _shareable_candidate_projects(conn, store, candidates, at_ms=now)
        assert "proj-cal-real" in actual
        assert "proj-voice" in actual
        assert "proj-private" not in actual
        assert "proj-expired" not in actual
        assert "proj-vault" not in actual
        assert "US Holidays" not in actual
        assert "proj-unknown" not in actual

        # 2. Large episode (> 64 events) with tied t_start values exercises indexed fast path
        base_t = now - 500_000
        big_ep_id: str | None = None
        for i in range(72):
            # Intentionally create ties at indices 14..18 to verify deterministic (t_start, id) tie-breaking
            t_ev = base_t + (15_000 if 14 <= i <= 18 else i * 1_000)
            res = store.ingest_event(
                RawEventIn(
                    source="window",
                    kind="focus",
                    t_start=t_ev,
                    t_end=t_ev + 500,
                    actor="self",
                    project="proj-regular",
                    content={"title": f"Big focus {i}", "text": f"Activity step {i}"},
                    context={"session_id": "big-ep-sess"},
                    provenance=Provenance(connector="focus.native", source_id=f"big-{i}"),
                    privacy=Privacy(tier="shareable"),
                )
            )
            big_ep_id = str(res["event"]["episode_id"])
        assert big_ep_id is not None

        with store.read_snapshot() as conn:
            ep_rows = conn.execute("SELECT * FROM episodes WHERE id=?", (big_ep_id,)).fetchall()
            fast_recs = _export_episode_records(conn, store, ep_rows)
            ref_dict = store._episode_dict(conn, ep_rows[0], agent=True)
        assert len(fast_recs) == 1
        assert fast_recs[0]["event_ids"] == list(ref_dict["event_ids"])[:16]
        assert fast_recs[0]["title"] == ref_dict["title"]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# P0-2B: SF_DATALESS hydration in publish_snapshot & bounded retry/backoff
# ---------------------------------------------------------------------------


def test_p0_2_sf_dataless_late_eviction_hydrates_outside_write_lock_and_retries_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Late SF_DATALESS eviction before publish/_sha hydrates safely; transient hydration 409 retries cleanly."""
    hub_dir = tmp_path / "hub"
    fake_icloud = tmp_path / "Library" / "Mobile Documents"
    out_dir = fake_icloud / "iCloud~test~app" / "Documents" / "RawMemory"
    out_dir.mkdir(parents=True)
    monkeypatch.setattr(mobile_publish, "_icloud_drive_root", lambda: fake_icloud.resolve())

    store = HubStore(hub_dir)
    try:
        _seed_voice(store, "seg-dl-1", "Initial voice note for dataless recovery test.")
        assert export_mobile_snapshot(store, out_dir)["ok"] is True

        manifest_path = out_dir / "snapshot_manifest.json"
        mv2_path = out_dir / "memory_v2.json"
        dataless: set[Path] = set()
        real_stat = Path.stat
        sf_dataless = getattr(stat, "SF_DATALESS", 0x40000000)

        class _FakeStat:
            def __init__(self, inner: os.stat_result, *, is_dl: bool) -> None:
                self._inner = inner
                self.st_flags = (
                    (getattr(inner, "st_flags", 0) | sf_dataless)
                    if is_dl
                    else getattr(inner, "st_flags", 0)
                )

            def __getattr__(self, item: str) -> Any:
                return getattr(self._inner, item)

        monkeypatch.setattr(
            Path,
            "stat",
            lambda self, *, follow_symlinks=True: (
                _FakeStat(real_stat(self, follow_symlinks=follow_symlinks), is_dl=True)
                if self in dataless
                else real_stat(self, follow_symlinks=follow_symlinks)
            ),
        )

        # Case 1: Prewarm succeeds, then macOS File Provider re-evicts manifest_path right AFTER
        # prewarm (before publish_snapshot!). publish_snapshot(allow_hydrate=True) MUST hydrate it!
        real_prewarm = mobile_export.prewarm_owned_cloud_files

        def _prewarm_then_evict(*args: Any, **kwargs: Any) -> int:
            warmed = real_prewarm(*args, **kwargs)
            dataless.add(manifest_path)
            dataless.add(mv2_path)
            return warmed

        hydrated: list[str] = []

        def _materialize_ok(path: Path, *, timeout_seconds: float = 5.0, deadline: float | None = None):
            del timeout_seconds, deadline
            hydrated.append(path.name)
            dataless.discard(path)
            return cloud_files.local_file_stat(path)

        monkeypatch.setattr(mobile_export, "prewarm_owned_cloud_files", _prewarm_then_evict)
        monkeypatch.setattr(mobile_publish, "_materialize_owned_cloud_file", _materialize_ok)

        res = export_mobile_snapshot(store, out_dir)
        assert res["ok"] is True
        assert sorted(hydrated) == ["memory_v2.json", "snapshot_manifest.json"]

        # Case 2: Hydration times out on attempt 1 & 2, succeeds on attempt 3 ->
        # export_mobile_snapshot_with_retry retries transient placeholder 409 with bounded backoff!
        monkeypatch.setattr(mobile_export, "prewarm_owned_cloud_files", real_prewarm)
        sleeps: list[float] = []
        monkeypatch.setattr(mobile_sync.time, "sleep", lambda d: sleeps.append(d))

        dataless.add(manifest_path)
        attempts = {"mat": 0}

        def _flaky_materialize(path: Path, *, timeout_seconds: float = 5.0, deadline: float | None = None):
            del timeout_seconds, deadline
            attempts["mat"] += 1
            # Fail prewarm + publish on attempts 1 & 2 (4 calls), succeed on attempt 3 (call 5)
            if attempts["mat"] <= 4:
                return None
            dataless.discard(path)
            return cloud_files.local_file_stat(path)

        monkeypatch.setattr(mobile_publish, "_materialize_owned_cloud_file", _flaky_materialize)
        retried = mobile_sync.export_mobile_snapshot_with_retry(
            store, out_dir, max_attempts=3, retry_delay_s=0.25
        )
        assert retried is not None and retried["ok"] is True
        assert sleeps == [0.25, 0.5]

        # Case 3: Privacy pause during SF_DATALESS retry aborts immediately!
        dataless.add(manifest_path)
        sleeps.clear()
        pause_flag = hub_dir / "privacy_pause.json"
        call_n = {"n": 0}

        def _fail_and_pause(path: Path, *, timeout_seconds: float = 5.0, deadline: float | None = None):
            del path, timeout_seconds, deadline
            call_n["n"] += 1
            pause_flag.write_text('{"paused":true}', encoding="utf-8")
            return None

        monkeypatch.setattr(mobile_publish, "_materialize_owned_cloud_file", _fail_and_pause)
        mobile_sync.configure_mobile_sync(store, out_dir)
        paused_res = mobile_sync.sync_if_enabled(store, force_export=True)
        assert paused_res == {"ok": True, "skipped": "settings_changed"}
        pause_flag.unlink()
        dataless.clear()

        # Case 4: Permanent conflict (externally edited owned file) MUST fail on attempt 1 with 0 retries!
        sleeps.clear()
        (out_dir / "MEMORY.md").write_text("externally edited by user", encoding="utf-8")
        export_calls = {"n": 0}
        real_export = mobile_sync.export_mobile_snapshot

        def _counting_export(*args: Any, **kwargs: Any) -> dict[str, Any]:
            export_calls["n"] += 1
            return real_export(*args, **kwargs)

        monkeypatch.setattr(mobile_sync, "export_mobile_snapshot", _counting_export)
        with pytest.raises(HubStoreError, match="edited outside Raw Memory"):
            mobile_sync.export_mobile_snapshot_with_retry(
                store, out_dir, max_attempts=3, retry_delay_s=0.25
            )
        assert export_calls["n"] == 1
        assert sleeps == []
        assert (out_dir / "MEMORY.md").read_text(encoding="utf-8") == "externally edited by user"

        # Case 5: Unmanaged foreign file (not in local receipt) fails on attempt 1 with 0 retries!
        unmanaged_dir = fake_icloud / "iCloud~test~app" / "Documents" / "ForeignDir"
        unmanaged_dir.mkdir(parents=True)
        (unmanaged_dir / "MEMORY.md").write_text("foreign content", encoding="utf-8")
        export_calls["n"] = 0
        with pytest.raises(HubStoreError, match="Unmanaged or unavailable"):
            mobile_sync.export_mobile_snapshot_with_retry(
                store, unmanaged_dir, max_attempts=3, retry_delay_s=0.25
            )
        assert export_calls["n"] == 1
        assert (unmanaged_dir / "MEMORY.md").read_text(encoding="utf-8") == "foreign content"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# P1-4: Bounded O_NOFOLLOW + S_ISREG reads in md_memory.py & mobile_export.py
# ---------------------------------------------------------------------------


def test_p1_4_read_regular_bytes_bounded_rejects_symlinks_fifos_and_oversized(tmp_path: Path) -> None:
    """Shared bounded reader must atomically reject symlinks, intermediate dir symlinks, FIFOs, and >cap files."""
    root = tmp_path / "root"
    sub = root / "sub"
    sub.mkdir(parents=True)

    # 1. Exact cap succeeds; cap + 1 fails closed
    exact_file = sub / "exact.md"
    exact_file.write_bytes(b"a" * 1024)
    assert len(read_regular_bytes_bounded(exact_file, root=root, max_bytes=1024)) == 1024

    over_file = sub / "over.md"
    over_file.write_bytes(b"b" * 1025)
    with pytest.raises(MarkdownFileReadError) as exc_over:
        read_regular_bytes_bounded(over_file, root=root, max_bytes=1024)
    assert exc_over.value.reason == "oversized"

    # 2. Leaf symlink & dangling symlink rejected via O_NOFOLLOW
    outside = tmp_path / "outside.txt"
    outside.write_text("SECRET_OUTSIDE_CONTENT", encoding="utf-8")
    leaf_sym = sub / "leaf_sym.md"
    leaf_sym.symlink_to(outside)
    with pytest.raises(MarkdownFileReadError) as exc_leaf:
        read_regular_text_bounded(leaf_sym, root=root)
    assert exc_leaf.value.reason == "symlink"

    dangling_sym = sub / "dangling.md"
    dangling_sym.symlink_to(tmp_path / "does_not_exist.txt")
    with pytest.raises(MarkdownFileReadError) as exc_dang:
        read_regular_text_bounded(dangling_sym, root=root)
    assert exc_dang.value.reason == "symlink"

    # 3. Intermediate directory symlink rejected via O_DIRECTORY | O_NOFOLLOW
    ext_dir = tmp_path / "ext_dir"
    ext_dir.mkdir()
    (ext_dir / "escape.md").write_text("ESCAPED", encoding="utf-8")
    dir_sym = root / "sym_sub"
    dir_sym.symlink_to(ext_dir)
    with pytest.raises(MarkdownFileReadError) as exc_dir_sym:
        read_regular_text_bounded(dir_sym / "escape.md", root=root)
    assert exc_dir_sym.value.reason == "symlink"

    # 4. Named FIFO (no writer!) fails immediately (< 0.5s) via O_NONBLOCK + S_ISREG
    fifo_path = sub / "trap.md"
    os.mkfifo(fifo_path)
    t0 = time.monotonic()
    with pytest.raises(MarkdownFileReadError) as exc_fifo:
        read_regular_text_bounded(fifo_path, root=root)
    elapsed = time.monotonic() - t0
    assert exc_fifo.value.reason == "non_regular"
    assert elapsed < 0.5

    # 5. Directory path where file expected fails closed
    with pytest.raises(MarkdownFileReadError) as exc_dir:
        read_regular_text_bounded(sub, root=root)
    assert exc_dir.value.reason == "non_regular"

    # 6. .icloud stub refused when reject_placeholder=True
    icloud_stub = sub / ".day.json.icloud"
    icloud_stub.write_text("stub", encoding="utf-8")
    with pytest.raises(MarkdownFileReadError) as exc_ph:
        read_regular_text_bounded(icloud_stub, root=root, reject_placeholder=True)
    assert exc_ph.value.reason == "placeholder"


def test_p1_4_md_memory_survives_fifo_oversized_and_symlink_toctou(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FIFOs, >1 MiB external files, and TOCTOU symlinks under memory/ must NEVER hang, OOM, or leak."""
    mem_dir = tmp_path / "memory"
    ms = MarkdownMemoryStore(mem_dir)
    good = ms.upsert_card(
        title="Valid Memory Card",
        body="This valid card must remain readable despite hostile sibling files.",
        kind="fact",
        reindex=True,
    )

    # Plant FIFO & oversized (> 1 MiB) .md files inside memory/user/
    fifo_card = mem_dir / "user" / "fifo_trap.md"
    os.mkfifo(fifo_card)

    huge_card = mem_dir / "user" / "huge_external.md"
    huge_card.write_bytes(b"# Huge External\n\n" + (b"x" * (MAX_MARKDOWN_CARD_BYTES + 128)))

    # 1. list_cards(), search(), and reindex_toc() complete immediately without hang or OOM!
    t0 = time.monotonic()
    cards = ms.list_cards()
    hits = ms.search("Valid Memory Card")
    ms.reindex_toc()
    assert (time.monotonic() - t0) < 2.0
    assert [c.id for c in cards] == [good.id]
    assert len(hits) == 1 and hits[0].card.id == good.id

    # 2. Explicit get_card() and upsert_card() targeting FIFO or oversized file fail closed with ValueError
    with pytest.raises(ValueError):
        ms.get_card("user/fifo_trap.md")
    with pytest.raises(ValueError):
        ms.get_card("user/huge_external.md")
    with pytest.raises(ValueError):
        ms.upsert_card(
            title="Overwrite huge",
            body="Should fail closed instead of silently reading/clobbering oversized file",
            rel_path="user/huge_external.md",
        )

    # 3. _allocate_rel_path encountering oversized user/huge_external.md allocates user/huge_external_2.md
    allocated = ms.upsert_card(
        title="huge external",
        body="New card with colliding title must not hang or clobber oversized file.",
        kind="fact",
        reindex=False,
    )
    assert allocated.rel_path == "user/huge_external_2.md"

    # 4. lint() completes immediately and flags both FIFO and oversized file!
    t1 = time.monotonic()
    lint_res = ms.lint()
    assert (time.monotonic() - t1) < 2.0
    assert lint_res["ok"] is False
    assert any("non-regular" in e.lower() for e in lint_res["errors"])
    assert any("exceeds" in e.lower() and "huge_external.md" in e for e in lint_res["errors"])

    # 5. Symlink TOCTOU race between _iter_card_files() and read: O_NOFOLLOW blocks external leak!
    outside_secret = tmp_path / "host_secret.txt"
    outside_secret.write_text("HOST_SECRET_MUST_NOT_BE_READ", encoding="utf-8")
    race_card = mem_dir / "user" / "race_target.md"
    race_card.write_text("# Safe initial card\n\nNormal content.\n", encoding="utf-8")

    real_iter = ms._iter_card_files

    def _swap_to_symlink_after_iter(*, include_archived: bool = False):
        items = real_iter(include_archived=include_archived)
        race_card.unlink()
        race_card.symlink_to(outside_secret)
        return items

    monkeypatch.setattr(ms, "_iter_card_files", _swap_to_symlink_after_iter)
    scanned = ms.list_cards()
    assert all("HOST_SECRET_MUST_NOT_BE_READ" not in c.body for c in scanned)
    assert all(c.rel_path != "user/race_target.md" for c in scanned)
    monkeypatch.setattr(ms, "_iter_card_files", real_iter)
    race_card.unlink()

    # 6. FIFO at MEMORY.md and .raw-memory-manifest.json fail closed without hanging!
    fifo_card.unlink()
    huge_card.unlink()
    ms.toc_path.unlink()
    os.mkfifo(ms.toc_path)
    t2 = time.monotonic()
    lint_toc_fifo = ms.lint()
    assert (time.monotonic() - t2) < 1.0
    assert lint_toc_fifo["ok"] is False
    assert any("MEMORY.md" in e for e in lint_toc_fifo["errors"])

    ms.manifest_path.unlink()
    os.mkfifo(ms.manifest_path)
    t3 = time.monotonic()
    with pytest.raises(ValueError):
        ms.load_manifest()
    assert (time.monotonic() - t3) < 1.0


def test_p1_4_mobile_export_narrative_and_settings_reject_fifo_oversized_and_toctou_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FIFO, >1 MiB JSON, or TOCTOU symlink in mobile_narratives/ must fail closed to L0 without hanging/OOM."""
    hub_dir = tmp_path / "hub"
    out_dir = tmp_path / "mobile_out"
    store = HubStore(hub_dir)
    try:
        today_noon = int(
            datetime.datetime.now(datetime.UTC)
            .replace(hour=12, minute=0, second=0, microsecond=0)
            .timestamp()
            * 1000
        )
        day_key = datetime.datetime.fromtimestamp(today_noon / 1000.0, tz=datetime.UTC).strftime(
            "%Y-%m-%d"
        )
        voice_text = "今天确认了本地记忆引擎的移动端安全边界。"
        ev_id = _seed_voice(store, "seg-narr-safe", voice_text, t_start=today_noon)

        narr_dir = hub_dir / "mobile_narratives"
        narr_dir.mkdir(parents=True, exist_ok=True)
        narr_path = narr_dir / f"{day_key}.json"

        # 1. FIFO at mobile_narratives/<day>.json -> no hang, falls back cleanly to L0
        os.mkfifo(narr_path)
        t0 = time.monotonic()
        res_fifo = export_mobile_snapshot(store, out_dir)
        assert (time.monotonic() - t0) < 3.0
        assert res_fifo["ok"] is True
        day_doc = json.loads((out_dir / "timeline" / f"{day_key}.json").read_text(encoding="utf-8"))
        assert any(
            m["evidence_id"] == ev_id for sc in day_doc["scenes"] for m in sc["moments"]
        )
        narr_path.unlink()

        # 2. Oversized (> 1 MiB) narrative JSON -> rejected without OOM, falls back cleanly to L0
        oversized_payload = json.dumps(
            {
                "schema_version": 1,
                "date": day_key,
                "scenes": [
                    {
                        "moments": [
                            {
                                "evidence_id": ev_id,
                                "transcript_hash": transcript_hash(voice_text),
                                "headline": "OVERSIZED_HEADLINE_MUST_NOT_APPLY",
                                "summary": "S" * (MAX_MARKDOWN_CARD_BYTES + 2048),
                                "verbatim_quote": "移动端安全边界",
                            }
                        ]
                    }
                ],
            },
            ensure_ascii=False,
        )
        narr_path.write_text(oversized_payload, encoding="utf-8")
        res_big = export_mobile_snapshot(store, out_dir)
        assert res_big["ok"] is True
        day_big = json.loads((out_dir / "timeline" / f"{day_key}.json").read_text(encoding="utf-8"))
        assert "OVERSIZED_HEADLINE_MUST_NOT_APPLY" not in json.dumps(day_big, ensure_ascii=False)
        narr_path.unlink()

        # 3. Symlink TOCTOU right after local_file_stat -> O_NOFOLLOW rejects external JSON!
        outside_json = tmp_path / "external_narrative.json"
        outside_json.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "date": day_key,
                    "scenes": [
                        {
                            "moments": [
                                {
                                    "evidence_id": ev_id,
                                    "transcript_hash": transcript_hash(voice_text),
                                    "headline": "SYMLINK_TOCTOU_LEAK",
                                    "summary": "SYMLINK_TOCTOU_SUMMARY",
                                    "verbatim_quote": "移动端安全边界",
                                }
                            ]
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        narr_path.write_text("{}", encoding="utf-8")
        real_lfs = mobile_export.local_file_stat

        def _swap_after_lfs(p: Path):
            st = real_lfs(p)
            if p == narr_path and st is not None:
                narr_path.unlink()
                narr_path.symlink_to(outside_json)
            return st

        monkeypatch.setattr(mobile_export, "local_file_stat", _swap_after_lfs)
        # Note: watched_file_stats captures ("unavailable",) after swap, and read_regular_text_bounded
        # rejects the symlink via O_NOFOLLOW so SYMLINK_TOCTOU_LEAK is never read or exported!
        res_sym = export_mobile_snapshot(store, out_dir)
        assert res_sym["ok"] is True
        day_sym = json.loads((out_dir / "timeline" / f"{day_key}.json").read_text(encoding="utf-8"))
        assert "SYMLINK_TOCTOU_LEAK" not in json.dumps(day_sym, ensure_ascii=False)
        monkeypatch.setattr(mobile_export, "local_file_stat", real_lfs)
        narr_path.unlink()

        # 4. FIFO at mobile_sync.json fails closed immediately without hanging!
        cfg_fifo = hub_dir / "mobile_sync.json"
        os.mkfifo(cfg_fifo)
        t1 = time.monotonic()
        with pytest.raises(ValueError, match="Invalid mobile settings"):
            mobile_sync._settings(hub_dir)
        assert (time.monotonic() - t1) < 0.5
        cfg_fifo.unlink()

        # 5. FIFO at local receipt file fails closed with 409 immediately without hanging!
        key = hashlib.sha256(str(out_dir.resolve()).encode()).hexdigest()
        receipt_path = hub_dir / "mobile_exports" / f"{key}.json"
        receipt_path.unlink(missing_ok=True)
        os.mkfifo(receipt_path)
        t2 = time.monotonic()
        with pytest.raises(HubStoreError, match="Malformed local mobile export receipt") as exc_rec:
            export_mobile_snapshot(store, out_dir)
        assert exc_rec.value.status == 409
        assert (time.monotonic() - t2) < 1.0
    finally:
        store.close()
