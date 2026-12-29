"""Use only a synthetic Hub. Check L0, SQLite and FTS independently."""
from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing

import pytest

from context_collectors import capture_chain as chain
from context_collectors import capture_chain_files as files
from context_collectors.registry import set_builtin_module_config
from context_hub.raw_log import REVISION
from context_hub.store import HubStore

_AT = 1_700_000_000_000
_MARK = "synthetic-frost-样本"
_SOURCE = "example.events"


def event(n=1, text=_MARK, at=_AT, tier="shareable", connector=_MARK, **extra):
    return {
        "source": _SOURCE, "kind": "entry", "actor": "self", "id": f"ev_{_MARK}_{n}",
        "t_start": at, "t_observed": at + 100, "privacy": {"tier": tier},
        "content": {"text": text}, "context": {"window_title": _MARK},
        "provenance": {"source_id": f"key-{_MARK}-{n}", "connector": connector, "version": "v1"},
        **extra,
    }


@pytest.fixture
def hub(tmp_path):
    with closing(HubStore(tmp_path / "hub")) as store:
        yield store


def audit(tmp_path, **options):
    args = dict(source=_SOURCE, connector=_MARK, since_ms=_AT, through_ms=_AT + 5)
    args.update(options)
    result = chain.report(tmp_path / "hub", **args)
    for forbidden in ("frost", str(tmp_path), "example.events", "ev_", "v1"):
        assert forbidden not in json.dumps(result)
    return result


def snapshot(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_closed_window_exact_scope_revisions_and_readonly_compaction(tmp_path, hub):
    # The latest edition is in an earlier date bucket with an older source clock.
    hub.ingest_event(event(1, "superseded", at=_AT + chain.audit.DAY))
    hub.ingest_event(event(1, "current"))
    hub.ingest_event(event(2, "moved out"))
    hub.ingest_event(event(2, "outside", at=_AT - chain.audit.DAY))
    hub.ingest_event(event(3, _MARK * 500, at=_AT + 5))
    hub.ingest_event(event(4, "x" * 1800, tier="local_only"))
    hub.ingest_event(event(5, connector="other"), write_l0=False)
    hub.ingest_event(event(6, source="example.other"), write_l0=False)
    hub.ingest_event(event(7, at=_AT + 6), write_l0=False)
    hub.compact_l1_index(dry_run=False, preview_chars=350, blob_threshold=1024, vacuum=False)
    hub.close()
    before = snapshot(tmp_path)
    result = audit(tmp_path)
    assert result["status"] == "observed_match" and result["upstream"] == "unknown"
    counts = result["counts"]
    assert counts["archived_ids"] == counts["indexed_ids"] == counts["matched"] == counts["fts_checked"] == 3
    assert audit(tmp_path, connector="no-samples")["status"] == "review"
    assert snapshot(tmp_path) == before


def test_equal_aggregate_totals_cannot_mask_missing_evidence(tmp_path, hub):
    hub.ingest_event(event(1), write_l0=False)
    hub.raw_log.append(event(2))
    hub.ingest_event(event(3))
    result = audit(tmp_path)
    counts = result["counts"]
    assert result["status"] == "review"
    assert counts["archived_ids"] == counts["indexed_ids"] == 2
    assert counts["archive_only"] == counts["index_only"] == counts["matched"] == 1


@pytest.mark.parametrize(("assignment", "field"), [
    ("source_id='different'", "identity_mismatch"),
    ("t_observed=t_observed+1", "version_mismatch"),
    ("event_json=json_set(event_json,'$.provenance.version','v2')", "version_mismatch"),
    ("t_start=t_start+6", "time_mismatch"),
    ("event_json=json_set(event_json,'$.context.window_title','other')", "content_mismatch"),
    ("event_json=json_set(event_json,'$.content.text','other')", "content_mismatch"),
    ("body_text='other'", "content_mismatch"),
    ("title='other'", "content_mismatch"),
    ("privacy_tier='local_only'", "policy_mismatch"),
    ("deleted=1", "policy_mismatch"),
])
def test_sql_divergence_cannot_reuse_a_source_hash(tmp_path, hub, assignment, field):
    hub.ingest_event(event())
    with hub._tx(True) as db:
        db.execute("UPDATE raw_events SET " + assignment)
    result = audit(tmp_path)
    assert result["status"] == "review" and result["counts"][field] == 1


def test_same_observation_conflict_and_alternate_ids(tmp_path, hub):
    hub.ingest_event(event())
    original, = hub.raw_log.iter_events()
    hub.raw_log.append({**original, "content": {"text": "conflict"}})
    assert audit(tmp_path)["counts"]["ambiguous"] == 1
    hub.raw_log.append({**original, "id": "historical"})
    assert audit(tmp_path)["counts"]["ambiguous"] == 2


def test_later_archive_revision_outside_the_window_does_not_pass(tmp_path, hub):
    hub.ingest_event(event())
    original, = hub.raw_log.iter_events()
    original["provenance"]["extra"][REVISION] = 3
    original["t_start"] -= chain.audit.DAY
    hub.raw_log.append(original)
    result = audit(tmp_path)
    assert result["status"] == "review" and result["counts"]["time_mismatch"] == 1


@pytest.mark.parametrize("change", ["remove", "corrupt", "link", "hardlink"])
def test_blob_digest_requires_real_available_bytes(tmp_path, hub, change):
    hub.ingest_event(event(text=_MARK * 1000))
    assert audit(tmp_path)["status"] == "observed_match"
    blob, = (tmp_path / "hub/blobs").rglob("*.txt")
    if change == "remove":
        blob.unlink()
    elif change == "corrupt":
        blob.write_text("other")
    elif change == "hardlink":
        (tmp_path / "duplicate").hardlink_to(blob)
    else:
        target = blob.rename(tmp_path / "external")
        blob.symlink_to(target)
    result = audit(tmp_path)
    assert result["status"] == "review" and result["counts"]["content_unavailable"] == 1


@pytest.mark.parametrize("sql", [
    "DELETE FROM raw_fts",
    "DELETE FROM raw_chunks_fts",
    "UPDATE raw_fts SET tokens='other'",
    "UPDATE raw_chunks_fts SET chunk_offset=25",
    "DELETE FROM raw_fts_rowids",
    "INSERT INTO raw_fts(raw_id,tokens) SELECT raw_id,tokens FROM raw_fts",
])
def test_fts_rows_offsets_and_real_tokens_are_verified(tmp_path, hub, sql):
    hub.ingest_event(event(text=_MARK * 1000))
    with hub._tx(True) as db:
        db.execute(sql)
    result = audit(tmp_path)
    assert result["status"] == "review"
    assert result["counts"]["matched"] == result["counts"]["fts_mismatch"] == 1


def test_missing_search_schema_is_unknown_without_migration(tmp_path, hub):
    hub.ingest_event(event())
    with hub._tx(True) as db:
        db.execute("DROP TABLE raw_chunks_fts")
    result = audit(tmp_path)
    assert result["status"] == "review" and result["counts"]["fts_unknown"] == 1
    with hub._tx(False) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='raw_chunks_fts'").fetchone()


def test_withdrawals_expiry_overrides_and_anonymous_replay_guards(tmp_path, hub):
    hub.ingest_event(event(1))
    hub.ingest_event(event(2, text="expired" * 1000, valid_until=_AT + 2))
    hub.ingest_event(event(3, text="withdrawn" * 1000))
    hub.update_raw_privacy(event(1)["id"], "local_only")
    hub.delete_raw(event(3)["id"])
    for blob in (tmp_path / "hub/blobs").rglob("*.txt"):
        blob.unlink()
    result = audit(tmp_path)
    assert result["status"] == "observed_match"
    assert result["counts"]["withdrawn"] == result["counts"]["expired"] == 1
    with hub._tx(True) as db:
        db.execute("INSERT INTO replay_tombstones VALUES (?)", (chain.digest(event(1)["id"]),))
    assert audit(tmp_path)["counts"]["policy_mismatch"] == 1


def test_cold_rebuild_respects_withdrawal_by_native_identity(tmp_path, hub):
    hub.ingest_event(event(1))
    hub.ingest_event(event(2))
    hub.delete_raw(event(1)["id"])
    hub.close()
    cold = tmp_path / "cold"
    shutil.copytree(tmp_path / "hub/raw", cold / "hub/raw")
    with closing(HubStore(cold / "hub")) as restored:
        restored.rebuild_from_l0()
        result = audit(cold)
        assert result["status"] == "observed_match" and result["counts"]["withdrawn"] == 1
        restored.raw_log.record_privacy_override(event(2)["id"], "local_only", _AT + 10_000)
        assert audit(cold)["counts"]["policy_mismatch"] == 1


@pytest.mark.parametrize("filename", ["_privacy_overrides.jsonl", "_tombstones.jsonl", "bucket"])
def test_corrupt_ledger_is_never_backed_up_or_treated_as_empty(tmp_path, hub, filename):
    hub.ingest_event(event())
    hub.close()
    root = tmp_path / "hub/raw"
    target = next(root.rglob("example.events.jsonl")) if filename == "bucket" else root / filename
    with target.open("ab") as fp:
        fp.write(b'{"partial":')
    before = snapshot(tmp_path)
    assert audit(tmp_path) == {"status": "comparison_failed"}
    assert before == snapshot(tmp_path)


def test_pause_disabled_sources_and_pending_withdrawals(tmp_path, hub):
    hub.ingest_event(event())
    root = tmp_path / "hub"
    blocked = {"status": "disabled_or_paused"}
    for filename in ("agent_pause_snapshot.json", "privacy_pause.json"):
        path = root / filename
        path.write_text('{"paused":true}')
        assert audit(tmp_path) == blocked
        path.write_text('{"paused":true,"paused":false}')
        assert audit(tmp_path) == blocked
        path.unlink()
    set_builtin_module_config(root, "window", enabled=False)
    assert audit(tmp_path, source="window") == blocked
    with hub._tx(True) as db:
        db.execute("INSERT INTO withdrawal_jobs VALUES ('tombstone','sample','pending',1)")
    assert audit(tmp_path) == blocked


@pytest.mark.parametrize("change", ["pause", "sql", "blob", "log", "override"])
def test_moving_snapshot_drops_all_counts(tmp_path, hub, monkeypatch, change):
    hub.ingest_event(event(text=_MARK * 1000))
    root = tmp_path / "hub"
    original = chain._match

    def race(*args):
        verdict = original(*args)
        if change == "pause":
            (root / "privacy_pause.json").write_text('{"paused":true}')
        elif change == "sql":
            with closing(sqlite3.connect(root / "hub.sqlite3")) as db:
                db.execute("UPDATE raw_events SET t_observed=t_observed+1")
                db.commit()
        elif change == "log":
            hub.raw_log.append(event(3))
        elif change == "blob":
            next((root / "blobs").rglob("*.txt")).write_text("changed")
        else:
            hub.raw_log.record_privacy_override(event()["id"], "local_only", _AT + 1)
        return verdict

    monkeypatch.setattr(chain, "_match", race)
    assert audit(tmp_path) == {"status": "disabled_or_paused" if change == "pause" else "archive_changed"}


def test_expiry_and_size_cutoffs(tmp_path, hub, monkeypatch):
    hub.ingest_event(event(valid_until=_AT + 10_000))
    clock = iter([_AT + 500, _AT + 10_001])
    with monkeypatch.context() as patch:
        patch.setattr(chain, "now_ms", lambda: next(clock))
        assert audit(tmp_path) == {"status": "archive_changed"}
    monkeypatch.setattr(files, "_MAX_LINE", 50)
    assert audit(tmp_path) == {"status": "limit_exceeded"}


def test_invalid_scope_and_unsafe_paths_never_bootstrap(tmp_path):
    for override in ({"source": "vault.secret"}, {"source": "../escape"}, {"connector": ""},
                     {"since_ms": True}, {"through_ms": _AT - 1}, {"since_ms": 1}):
        assert audit(tmp_path, **override) == {"status": "invalid_request"}
    assert audit(tmp_path) == {"status": "archive_unavailable"}
    assert not (tmp_path / "hub").exists()
    root = tmp_path / "hub"
    with closing(HubStore(root)) as hub:
        hub.ingest_event(event())
    raw = (root / "raw").rename(tmp_path / "elsewhere")
    assert audit(tmp_path) == {"status": "archive_unavailable"}
    (root / "raw").symlink_to(raw, target_is_directory=True)
    assert audit(tmp_path) == {"status": "archive_unavailable"}


def test_normal_poll_observation_and_renewal_are_separate_from_revisions(tmp_path, hub):
    later = chain.now_ms() + 100_000
    for n in (1, 2, 3):
        hub.ingest_event(event(n, valid_until=later))
        result = hub.ingest_event(event(
            n, t_observed=_AT + 200, valid_until=later + (1000 if n == 2 else 0),
        ))
        assert result["status"] == "existing"
    result = audit(tmp_path)
    assert result["status"] == "observed_match"
    counts = result["counts"]
    assert counts["observation_advanced"] == 2 and counts["lease_extended"] == 1
    assert counts["matched"] == counts["fts_checked"] == 3
    # A renewal cannot explain a changed edition or stale observation.
    with hub._tx(True) as db:
        db.execute("""UPDATE raw_events SET event_json=json_set(event_json,'$.provenance.version','v2')
                      WHERE id=?""", (event(2)["id"],))
        db.execute("""UPDATE raw_events SET event_json=json_set(event_json,'$.t_observed',?),
                      t_observed=? WHERE id=?""", (_AT, _AT, event(3)["id"]))
    result = audit(tmp_path)
    assert result["status"] == "review" and result["counts"]["version_mismatch"] == 2
    assert result["counts"]["lease_extended"] == 0


def test_fts_multiple_and_chunk_mismatch_can_overlap(tmp_path, hub):
    hub.ingest_event(event(text=_MARK * 1000))
    with hub._tx(True) as db:
        extra = db.execute("INSERT INTO raw_fts(raw_id,tokens) SELECT raw_id,tokens FROM raw_fts")
        db.execute("INSERT INTO raw_fts_rowids VALUES (?, 'raw_fts', ?)", (event()["id"], extra.lastrowid))
        db.execute("UPDATE raw_chunks_fts SET tokens='different'")
    result = audit(tmp_path)
    assert result["status"] == "review"
    counts = result["counts"]
    assert counts["fts_document_multiple"] == counts["fts_chunks_mismatch"] == counts["fts_mismatch"] == 1


def test_no_active_evidence_and_untracked_withdrawn_fts(tmp_path, hub):
    hub.ingest_event(event())
    hub.delete_raw(event()["id"])
    result = audit(tmp_path)
    assert result["status"] == "review" and result["counts"]["withdrawn"] == 1
    hub.ingest_event(event(2))
    with hub._tx(True) as db:
        db.execute("INSERT INTO raw_fts(raw_id,tokens) VALUES (?, 'untouched')", (event()["id"],))
    result = audit(tmp_path)
    assert result["status"] == "review" and result["counts"]["fts_untracked"] == 1


def test_live_wal_snapshot_never_ignores_uncheckpointed_rows(tmp_path, hub):
    with closing(sqlite3.connect(tmp_path / "hub/hub.sqlite3")) as db:
        db.execute("SELECT count(*) FROM raw_events").fetchone()
        hub.ingest_event(event())
        assert (tmp_path / "hub/hub.sqlite3-wal").stat().st_size > 0
        result = audit(tmp_path)
        assert result["status"] == "observed_match" and result["counts"]["matched"] == 1


def test_rebuilt_project_header_still_requires_every_body_and_chunk_token(tmp_path, hub):
    hub.ingest_event(event(
        text="evidence " * 1000 + "trailingword", project="project-alpha",
        anchors=["module:alpha", "topic:beta"],
    ))
    assert audit(tmp_path)["status"] == "observed_match"
    with hub._tx(True) as db:
        db.execute("UPDATE raw_fts SET tokens='obsolete'")
        db.execute("UPDATE raw_chunks_fts SET tokens='obsolete'")
    previous = audit(tmp_path)["counts"]
    assert previous["fts_document_mismatch"] == previous["fts_chunks_mismatch"] == 1
    assert hub.rebuild_from_l0()["indexed_raw_events"] == 1
    current = audit(tmp_path)
    assert current["status"] == "observed_match"
    assert current["counts"]["fts_rebuilt_header"] == 1
    with hub._tx(True) as db:
        db.execute("UPDATE raw_fts SET tokens=replace(tokens, 'trailingword', '')")
    changed = audit(tmp_path)
    assert changed["status"] == "review"
    assert changed["counts"]["fts_document_mismatch"] == 1
    assert not changed["counts"]["fts_rebuilt_header"]


def test_expired_observation_may_have_a_later_expired_deadline(tmp_path, hub, monkeypatch):
    hub.ingest_event(event(valid_until=_AT + 1))
    hub.ingest_event(event(valid_until=_AT + 2, t_observed=_AT + 200))
    monkeypatch.setattr(chain, "_match", lambda *a: pytest.fail("read expired content"))
    result = audit(tmp_path)
    assert result["status"] == "review" and result["counts"]["matched"] == 0
    assert result["counts"]["expired"] == result["counts"]["expired_after_extension"] == 1
    with hub._tx(True) as db:
        db.execute("UPDATE raw_events SET valid_until=?", (chain.now_ms() + 100_000,))
    assert audit(tmp_path)["counts"]["policy_mismatch"] == 1
