"""Lifecycle views across the owner-approved cutover must not redisplay old SQL text."""

import datetime as dt
import sqlite3
from contextlib import closing

import pytest
from test_file_historical_backfill import FORBIDDEN, cards
from test_workbench_markdown_upgrade import (
    CONFIRM,
    _confirm,
    _event,
    _legacy,
    _open,
    _preview,
    _snapshot,
)

from context_hub.dream_runner import prepare_daily_dream_brief
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.models import now_ms
from context_hub.store import HubStore, HubStoreError


def _upgraded(root):
    ids, expiry = _legacy(root)
    with _open(root) as client:
        assert client.post(CONFIRM, json=_confirm(_preview(client))).status_code == 200
    ms = MarkdownMemoryStore(root / "memory")
    # Deliberately leave incompatible, sensitive-looking text in the retired database.
    with closing(HubStore(root)) as store, store._tx(True) as db:
        db.execute("UPDATE memories SET title='RETIRED-TITLE', body='RETIRED-BODY'")
        db.execute("UPDATE decisions SET topic='RETIRED-TOPIC', statement='RETIRED-STATEMENT'")
        for n, key in enumerate(ids):
            db.execute("UPDATE raw_events SET t_start=? WHERE id=?", (now_ms() - (n+1) * 86400_000, key))
    return ids, expiry, ms


def _deny_legacy(monkeypatch):
    attempted = []
    connect = sqlite3.connect

    def authorize(action, table, *unused):
        if table in FORBIDDEN:
            attempted.append((action, table))
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def checked(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_authorizer(authorize)
        return conn

    monkeypatch.setattr(sqlite3, "connect", checked)
    return attempted


def test_lifecycle_after_switch_uses_one_inventory_and_no_sql_l3(tmp_path, monkeypatch):
    ids, expiry, ms = _upgraded(tmp_path)
    habit = ms.upsert_card(
        title="Check spelling", body="Always check for typos.", kind="preference", evidence_ids=ids[:3],
    )
    before = _snapshot(tmp_path)
    initial = cards(ms)
    with closing(HubStore(tmp_path)) as store, monkeypatch.context() as patch:
        blocked = _deny_legacy(patch)
        original = store._markdown_cards
        scans = []

        def count(*args, **kwargs):
            scans.append(1)
            return original(*args, **kwargs)

        patch.setattr(store, "_markdown_cards", count)
        summary = store.get_memory_lifecycle_summary()
        assert len(scans) == 1
        assert summary["storage"] == "markdown"
        assert "RETIRED" not in str(summary)
        assert summary["expired_recent"] == []
        assert [(c["id"], c["expires_at"]) for c in summary["expiring_soon"]] == [("mem_owner", expiry)]
        assert [c["id"] for c in summary["procedural_active"]] == ["mem_second"]
        candidates = summary["procedural_candidates"]
        assert len(candidates) == 1 and candidates == store.detect_procedural_candidates()
        assert candidates[0]["memory_id"] == habit.id and candidates[0]["distinct_days"] == 3
        assert candidates[0]["sha256"] == habit.sha256 and candidates[0]["rel_path"] == habit.rel_path
        conflicts = summary["conflict_candidates"]
        assert len(conflicts) == 1 and conflicts == store.detect_conflict_candidates()
        pair = [conflicts[0][key] for key in ("item_a", "item_b")]
        assert {item["id"] for item in pair} == {"mem_owner", "mem_second"}
        assert all(item["sha256"] == ms.get_card(item["id"]).sha256 for item in pair)

        for dry_run in (True, False):
            result = store.sweep_memory_lifecycle(dry_run=dry_run, auto_promote_procedural=True)
            assert result["counts"] == summary["counts"]
            assert result["procedural_promoted_ids"] == result["dream_diffs"] == []
            with pytest.raises(HubStoreError) as exc:
                store.promote_procedural_memory(habit.id, dry_run=dry_run)
            assert exc.value.status == 409
        with pytest.raises(HubStoreError) as exc:
            store.extend_or_restore_memory("mem_owner", extend_days=7)
        assert exc.value.status == 409
        brief = prepare_daily_dream_brief(store, auto_triage_noise=False, dry_run=True, save_brief=False)
        assert "RETIRED" not in str(brief)
        assert not blocked
    assert _snapshot(tmp_path) == before
    assert cards(ms) == initial


def test_removed_or_restricted_evidence_and_elapsed_files_never_show_again(tmp_path):
    ids, expiry, ms = _upgraded(tmp_path)
    with closing(HubStore(tmp_path)) as store:
        private = _event(store, "private", "local_only")
        for i, attrs in enumerate([
            {"evidence_ids": [private]}, {"evidence_ids": ["ev_missing"]},
            {"status": "needs_review"}, {"expires_at_ms": now_ms() - 1000},
            {"valid_at_ms": now_ms() + 86400_000}, {"status": "archived"},
        ]):
            ms.upsert_card(title=f"INELIGIBLE-{i}", body="Hidden.", kind="workflow", **attrs)
        status = store.get_memory_lifecycle_summary(agent=False)
        assert "INELIGIBLE" not in str(status)
        assert status["conflict_candidates"]
        assert not store.get_memory_lifecycle_summary(now_ts_ms=expiry)["expiring_soon"]
        with store._tx(True) as db:
            db.execute("UPDATE raw_events SET deleted=1 WHERE id=?", (ids[0],))
            db.execute("UPDATE raw_events SET valid_until=? WHERE id=?", (now_ms()-1, ids[1]))
        for agent in (True, False):
            after = store.get_memory_lifecycle_summary(agent=agent)
            assert not any(after["counts"].values())
            assert not store.detect_procedural_candidates(min_distinct_days=1, min_evidence_count=1)
            assert not store.detect_conflict_candidates()


def test_local_date_is_inclusive_and_owner_http_reflects_live_edits(tmp_path):
    _, _, ms = _upgraded(tmp_path)
    today = dt.date.today()
    deadline = int(dt.datetime.combine(today + dt.timedelta(days=1), dt.time()).timestamp() * 1000)
    card = ms.upsert_card(title="Only today", body="Before midnight.", kind="fact", expires_at=today.isoformat())
    with _open(tmp_path) as client:
        endpoint = "/api/v1/dream/lifecycle"
        status = client.get(endpoint).json()
        assert status["storage"] == "markdown" and "RETIRED" not in str(status)
        expiring = next(c for c in status["expiring_soon"] if c["id"] == card.id)
        assert expiring["expires_at"] == deadline
        path = ms.root / card.rel_path
        path.write_text(path.read_text().replace("Before midnight.", "Owner edited this."))
        changed = client.get(endpoint).json()
        current = next(c for c in changed["expiring_soon"] if c["id"] == card.id)
        assert current["sha256"] != expiring["sha256"] and current["body"] == "Owner edited this."
        ms.archive_card(card.id, expected_sha256=current["sha256"])
        assert card.id not in str(client.get(endpoint).json())
