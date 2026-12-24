"""Snapshot-quality checks run exclusively on disposable local sources."""

import json
import sqlite3

import pytest

from context_hub import context_audit
from context_hub.context_audit import audit
from context_hub.models import now_ms
from context_hub.store import HubStore


def record(key, at, body, *, tier="shareable"):
    return dict(
        id="ev_" + key,
        source="ai_chat",
        kind="chat_turn",
        actor="self",
        t_start=at,
        content={"text": body},
        context={"session_id": "test", "role": "user"},
        privacy={"tier": tier},
        provenance={"connector": "chat-history/test", "source_id": "test:" + key},
    )


def test_audit_counts_unique_editions_without_exporting_source_data(tmp_path):
    hub = HubStore(tmp_path)
    start = now_ms() - 900000
    hub.ingest_event(record("one", start, "before"))
    hub.ingest_event(record("one", start, "after"))
    hub.ingest_event(record("two", start, "a\r\n" * 2300))
    hub.ingest_event(record("private", start, "private data", tier="local_only"))
    hub.ingest_event(record("erased", start, "must vanish"))
    hub.delete_raw("ev_erased")
    hub.ingest_event(record("future", start + 5000, "after the cutoff"))
    hub.compact_l1_index(dry_run=False, preview_chars=350, blob_threshold=1024, vacuum=False)
    hub.close()
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    report = audit(tmp_path, start, start + 5000)
    assert report["status"] == "consistent" and report["capture_completeness"] == "unknown"
    assert report["archived_ids"] == 3 and report["stream_refs"] == 2
    assert report["roles"] == {"self": 2} and not any(report["issues"].values())
    for value in ("private data", "must vanish", "ev_one", "chat-history/test"):
        assert value not in json.dumps(report)
    assert all(path.read_bytes() == value for path, value in before.items())
    assert not (tmp_path / "todos").exists()


def test_audit_detects_divergence_in_both_directions_and_missing_blob(tmp_path):
    hub = HubStore(tmp_path)
    start = now_ms() - 5000
    for key in ("missing", "different", "stale", "restricted"):
        hub.ingest_event(record(key, start, "fixture"))
    hub.ingest_event(record("blob", start, "page " * 2100))
    hub.ingest_event(record("unbacked", start, "index only"), write_l0=False)
    hub.raw_log.record_tombstone("ev_stale", now_ms())
    hub.raw_log.record_privacy_override("ev_restricted", "local_only", now_ms() + 1000)
    hub.close()
    with sqlite3.connect(tmp_path / "hub.sqlite3") as conn:
        conn.execute("UPDATE raw_events SET body_text='new' WHERE id='ev_different'")
        conn.execute("DELETE FROM raw_events WHERE id='ev_missing'")
    next((tmp_path / "blobs").rglob("*.txt")).unlink()
    report = audit(tmp_path, start, start + 5000)
    assert report["status"] == "review"
    assert report["archive_gaps_by_source"] == {"ai_chat": 1}
    issues = report["issues"]
    assert issues["readable_without_archive"] == 2
    for field in (
        "archive_without_index_row",
        "body_disagreement",
        "readable_tombstones",
        "readable_after_restriction",
        "unavailable_bodies",
    ):
        assert issues[field] == 1


def test_audit_marks_moving_archive_and_cannot_mutate_bad_ledger(tmp_path, monkeypatch):
    hub = HubStore(tmp_path)
    at = now_ms()
    hub.ingest_event(record("one", at, "abc"))
    ledger = hub.raw_log.privacy_overrides_path
    hub.close()
    before = context_audit._files(tmp_path / "raw")
    stats = iter([before, {}])
    with monkeypatch.context() as m:
        m.setitem(audit.__globals__, "_files", lambda root: next(stats))
        assert audit(tmp_path, at, at + 1)["status"] == "retry"
    ledger.write_text("corrupt")
    with pytest.raises(ValueError):
        audit(tmp_path, at, at + 1)
    assert ledger.read_text() == "corrupt"
    assert not list(ledger.parent.glob("*.corrupt-*"))


@pytest.mark.parametrize("first_upgrade", [True, False])
def test_legacy_deletions_are_detected_before_backup_and_durable_after_upgrade(
    tmp_path, first_upgrade
):
    import shutil

    root = tmp_path / "original"
    hub = HubStore(root)
    at = now_ms() - 1000
    for key in ("a", "b", "already", "retained", "outside"):
        hub.ingest_event(record(
            key, at - int(key == "outside"), "fixture " + key,
            tier="local_only" if key == "b" else "shareable",
        ))
    hub.delete_raw("ev_already")
    hub.close()
    with sqlite3.connect(root / "hub.sqlite3") as db:
        # Simulate earlier SQLite-only withdrawals. No tombstones, unchanged revision.
        db.execute("DELETE FROM replay_migrations WHERE version>=?", (1 if first_upgrade else 2,))
        db.execute("UPDATE raw_events SET deleted=1 WHERE id IN ('ev_a','ev_b','ev_outside')")
        if not first_upgrade:
            assert db.execute("SELECT version FROM replay_migrations").fetchall() == [(1,)]
    db.close()
    initial = {p: p.read_bytes() for p in (root / "raw").rglob("*.jsonl")}
    before = audit(root, at, at + 1)
    assert before["status"] == "review" and before["issues"]["unlogged_deletions"] == 2
    assert before["stream_refs"] == 1 and before["issues"]["archive_without_index_row"] == 0
    assert "fixture a" not in str(before) and "ev_a" not in str(before)
    assert initial == {p: p.read_bytes() for p in (root / "raw").rglob("*.jsonl")}

    hub = HubStore(root)
    assert hub.raw_log.deleted_ids() == {"ev_a", "ev_b", "ev_already", "ev_outside"}
    ledger = hub.raw_log.tombstones_path
    logged = ledger.read_bytes()
    assert len(logged.splitlines()) == 4 and b"fixture" not in logged
    hub.close()
    HubStore(root).close()
    assert ledger.read_bytes() == logged
    assert audit(root, at, at + 1)["status"] == "consistent"
    restored = tmp_path / "replacement"
    shutil.copytree(root / "raw", restored / "raw")
    fresh = HubStore(restored)
    assert fresh.rebuild_from_l0()["indexed_raw_events"] == 1
    with fresh.read_snapshot() as db:
        assert [x[0] for x in db.execute("SELECT id FROM raw_events")] == ["ev_retained"]
    fresh.close()


def test_legacy_ledger_retries_a_failed_append_on_next_writable_open(tmp_path, monkeypatch):
    hub = HubStore(tmp_path)
    hub.ingest_event(record("a", 1000, "removed sample"))
    hub.close()
    with sqlite3.connect(tmp_path / "hub.sqlite3") as db:
        db.execute("DELETE FROM replay_migrations WHERE version=2")
        db.execute("UPDATE raw_events SET deleted=1")
    db.close()

    def offline(*args):
        raise OSError("ledger offline")

    with monkeypatch.context() as patch:
        patch.setattr(type(hub.raw_log), "record_tombstone", offline)
        with pytest.raises(OSError, match="ledger offline"):
            HubStore(tmp_path)
    assert audit(tmp_path, 1000, 1001)["issues"]["unlogged_deletions"] == 1
    retry = HubStore(tmp_path)
    with retry.read_snapshot() as db:
        assert not db.execute("SELECT 1 FROM withdrawal_jobs").fetchone()
    assert retry.raw_log.deleted_ids() == {"ev_a"}
    retry.close()


def test_frozen_prefix_ignores_appends_but_detects_replacement_or_bad_ledger(tmp_path):
    hub = HubStore(tmp_path)
    hub.ingest_event(record("early", 1000, "earlier"))
    before = context_audit._files(tmp_path / "raw")
    hub.ingest_event(record("late", 1000, "later"))
    after = context_audit._files(tmp_path / "raw")
    assert not context_audit._changed(before, after)
    assert [ev["id"] for ev in context_audit._events(before)] == ["ev_early"]
    assert context_audit._changed(after, before)
    hub.raw_log.record_privacy_override("ev_early", "local_only", now_ms())
    assert context_audit._changed(after, context_audit._files(tmp_path / "raw"))
    path = next(iter(before))
    path.rename(path.with_suffix(".bak"))
    path.write_text("{}\n")
    with pytest.raises(ValueError):
        list(context_audit._events(before))
    hub.close()


def test_audit_rechecks_ledger_after_stream_and_hides_a_failure(tmp_path, monkeypatch):
    hub = HubStore(tmp_path)
    hub.ingest_event(record("edit", 1000, "fixture"))
    original = context_audit.RawContext.page

    def revoke(stream, *args, **kwargs):
        page = original(stream, *args, **kwargs)
        hub.raw_log.record_privacy_override("ev_edit", "local_only", now_ms())
        return page

    with monkeypatch.context() as m:
        m.setattr(context_audit.RawContext, "page", revoke)
        result = audit(tmp_path, 1000, 1001)
        assert result["status"] == "retry" and result["archive_changed_during_read"]
    hub.raw_log.privacy_overrides_path.write_text("broken")
    assert context_audit.report(tmp_path, 1000, 1001) == {
        "status": "unavailable",
        "capture_completeness": "unknown",
    }
    hub.close()


def test_historical_ids_are_observations_not_two_missing_rows(tmp_path):
    hub = HubStore(tmp_path)
    current = record("present", 1000, "editorial note")
    hub.ingest_event(current)
    hub.raw_log.append(dict(current, id="ev_legacy"))
    hub.raw_log.append(dict(current, id="ev_older", content={"text": "older note"}))
    hub.ingest_event(record("clean", 1000, "<USER_REQUEST>\nsample\n</USER_REQUEST>"))
    hub.repair_raw_hygiene()
    hub.close()
    report = audit(tmp_path, 1000, 1001)
    assert report["status"] == "consistent"
    assert report["verified_envelope_cleanups"] == 1
    assert report["other_id_same_body"] == 1 and report["other_id_different_body"] == 1
    assert report["issues"]["archive_without_index_row"] == 0
    assert report["stream_refs"] == 2 and report["archived_ids"] == 4
