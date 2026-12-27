"""Synthetic interrupted ingest, read-only planning and transactional L1 restoration."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from context_hub import replay_guards
from context_hub.archive_repair import diagnose
from context_hub.context_stream import RawContext
from context_hub.models import now_ms
from context_hub.raw_log import REVISION
from context_hub.store import INLINE_BODY_LIMIT, HubStore

START = 1_700_000_000_000


def record(n: int, *, browser: bool = False) -> dict:
    stamp = START + n * 1000
    url = "https://example.org/index"
    return {
        "id": f"ev_case_{n}", "source": "browser" if browser else "window",
        "kind": "page_visit" if browser else "window_focus", "actor": "self",
        "device_id": "desktop", "t_start": stamp, "t_end": stamp + 550,
        "t_observed": stamp + 680, "privacy": {"tier": "shareable"},
        "project": "orchard",
        "provenance": {
            "connector": "read-for-agent/chrome" if browser else "focus-for-agent/macos-app",
            "source_id": f"{n:024x}", "locator": url if browser else f"window://studio#{stamp}",
        },
        "content": {
            "text": f"documentation orchard {n}", "title": "Window", **({"url": url} if browser else {}),
        },
        "context": {"browser": "chrome", "capture_method": "history"} if browser
        else {"app_name": "Studio", "window_title": "Window"},
    }


@pytest.fixture
def archive(tmp_path):
    with closing(HubStore(tmp_path / "fixture")) as source:
        for n in range(1, 21):
            source.ingest_event(record(n, browser=n == 2))
        return {ev["id"]: ev for ev in source.raw_log.iter_events()}


def interrupted(tmp_path, archive):
    root = tmp_path / "target"
    with closing(HubStore(root)) as hub:
        for n in (1, 2):
            hub.raw_log.append(archive[f"ev_case_{n}"])
    return root


def files(root: Path):
    return {q.relative_to(root): q.read_bytes() for q in root.rglob("*") if q.is_file()}


def run_cli(root, *args):
    proc = subprocess.run(
        [sys.executable, "scripts/diagnose_archive_gaps.py", "--source-dir", str(root), *args],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=30,
    )
    assert not proc.stderr
    assert all(word not in proc.stdout for word in (
        str(root), "orchard", "ev_case", "example.org", "window://", "1700000", "macos-app",
    ))
    return proc.returncode, json.loads(proc.stdout)


def test_owner_approval_only_restores_missing_indexes_once(tmp_path, archive):
    root = interrupted(tmp_path, archive)
    with closing(HubStore(root)) as hub:
        hub.ingest_event(record(50))
        cursor = RawContext(hub).page()["cursor"]
    before = files(root)
    code, plan = run_cli(root)
    assert code == 0 and plan["mode"] == "dry_run"
    assert plan["eligible_by_source"] == {"window": 1, "browser": 1}
    assert plan["apply_ready"] and plan["blocked"] is None
    token = plan["confirm_plan"]
    assert run_cli(root, "--apply")[1]["status"] == "confirmation_required"
    assert run_cli(root, "--confirm-plan", token)[1]["status"] == "confirmation_required"
    assert run_cli(root, "--apply", "--confirm-plan", "0" * 64)[1]["status"] == "plan_changed"
    assert diagnose(root, START + 2000, confirm_plan=token)["status"] == "plan_changed"
    assert files(root) == before
    code, result = run_cli(root, "--apply", "--confirm-plan", token)
    assert code == 0 and result["status"] == "applied" and result["restored"] == 2
    after = files(root)
    assert {k: v for k, v in after.items() if k.name != "hub.sqlite3"} == {
        k: v for k, v in before.items() if k.name != "hub.sqlite3"
    }
    assert diagnose(root, confirm_plan=token)["status"] == "unchanged"
    assert files(root) == after
    with closing(HubStore(root)) as hub, hub._tx() as db:
        assert db.execute("SELECT COUNT(*) FROM raw_events WHERE episode_id IS NULL").fetchone()[0] == 2
        assert db.execute("SELECT COUNT(*) FROM episode_events").fetchone()[0] == 1
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert {hit["id"] for hit in hub.list_raw(q="documentation", agent=True)} == {
            "ev_case_1", "ev_case_2", "ev_case_50",
        }
        assert [r["t_start"] for r in RawContext(hub).page(cursor=cursor)["items"]] == [
            START + 1000, START + 2000,
        ]


def test_disjoint_rejection_reasons_and_canonical_owners(tmp_path, archive):
    root = tmp_path / "denied"
    with closing(HubStore(root)) as hub:
        def event(n):
            return archive[f"ev_case_{n}"]

        event(1)["privacy"]["tier"] = "local_only"
        (root / "browser_config.json").write_text('{"local_only_domains":["example.org"]}')
        event(3)["valid_until"] = 1
        hub.raw_log.record_privacy_override(event(4)["id"], "local_only", now_ms())
        hub.raw_log.record_tombstone(event(5)["id"], now_ms())
        with hub._tx(True) as db:
            replay_guards.deny_replay(db, {**event(6), "id": "ev_old"})
        event(7)["content"]["text"] = "z" * (INLINE_BODY_LIMIT + 1)
        event(8)["content"]["body_blob_sha256"] = "7" * 64
        event(9)["context"]["title"] = "sk-proj-" + "Y" * 39
        event(10)["provenance"]["extra"][REVISION] = 2
        event(11)["content"]["text"] = "tampered"
        event(12)["kind"] = "unsupported"
        event(13)["t_observed"] = 0
        event(14)["context"]["session_id"] = "other"
        hub.raw_log.append(event(15))
        hub.raw_log.append({**event(16), "id": "ev_repeat", "t_observed": START})
        hub.ingest_event({**record(17), "id": "ev_current", "t_observed": now_ms()})
        hub.ingest_event({**record(18), "id": "ev_edited", "content": {"text": "Newer text"}})
        hub.ingest_event({**record(40), "t_start": event(19)["t_start"]})
        for entry in archive.values():
            hub.raw_log.append(entry)
    report = diagnose(root)
    assert report["missing"]["ids"] == 18 and report["tombstoned_ids"] == 1
    assert report["alternate_id"]["same_body"]["indexed_newer"] == 1
    assert report["alternate_id"]["different_body"]["ids"] == 1
    assert report["excluded_by_reason"] == {
        "private": 1, "browser_policy": 1, "expired": 1, "owner_override": 1,
        "withdrawn_identity": 1, "external_body": 2, "current_privacy": 1,
        "revision": 1, "unverified_content": 1, "unsupported_source": 1,
        "incomplete_identity": 1, "unverified_context": 1, "multiple_editions": 1,
        "duplicate_distinct_observation": 2, "time_conflict": 1,
    }
    assert report["eligible"] == 1
    assert diagnose(root, confirm_plan=report["confirm_plan"])["restored"] == 1
    with closing(HubStore(root)) as hub:
        assert {r["id"] for r in hub.list_raw()} == {"ev_case_20", "ev_current", "ev_edited", "ev_case_40"}


def test_migration_never_attempted_by_repair(tmp_path, archive):
    root = interrupted(tmp_path, archive)
    with closing(sqlite3.connect(root / "hub.sqlite3")) as db:
        for table in ("raw_events", "links"):
            for op in ("delete", "update"):
                db.execute(f"DROP TRIGGER aggregate_{table}_{op}")
        db.execute("DROP TABLE aggregate_revisions")
        db.commit()
    before = files(root)
    plan = diagnose(root)
    assert plan["blocked"] == "migration_required" and plan["eligible"] == 2
    assert "confirm_plan" not in plan
    assert diagnose(root, confirm_plan="a" * 64)["status"] == "blocked"
    assert files(root) == before
    with closing(HubStore(root)) as hub:
        assert not hub.list_raw()
    updated = diagnose(root)
    assert updated["apply_ready"] and not updated["blocked"]
    assert diagnose(root, confirm_plan=updated["confirm_plan"])["restored"] == 2


@pytest.mark.parametrize("cause", ["owner", "pause", "agent", "tombstone", "pending", "policy", "rule"])
def test_old_approval_never_wins_after_a_change(tmp_path, archive, cause):
    root = interrupted(tmp_path, archive)
    token = diagnose(root)["confirm_plan"]
    with closing(HubStore(root)) as hub, hub._tx(True) as db:
        if cause == "owner":
            hub.raw_log.record_privacy_override("ev_case_1", "local_only", now_ms())
        elif cause == "pause":
            (root / "privacy_pause.json").write_text('{"paused":true}')
        elif cause == "agent":
            (root / "agent_pause_snapshot.json").write_text('{"paused":true}')
        elif cause == "tombstone":
            hub.raw_log.record_tombstone("ev_case_1", now_ms())
        elif cause == "pending":
            db.execute("INSERT INTO withdrawal_jobs VALUES ('tombstone','ev_case_1','ticket',1)")
        elif cause == "policy":
            (root / "browser_config.json").write_text('{"disabled_browsers":["chrome"]}')
        elif cause == "rule":
            db.execute(
                """UPDATE privacy_rules SET default_tier='local_only', priority=10
                   WHERE scope='source' AND match_value='window'"""
            )
    before = files(root)
    assert diagnose(root, confirm_plan=token)["status"] in {"blocked", "plan_changed"}
    assert files(root) == before


@pytest.mark.parametrize("failure", ["sqlite", "permission", "append"])
def test_revalidation_rolls_back_every_row_and_search_hit(tmp_path, archive, monkeypatch, failure):
    root = interrupted(tmp_path, archive)
    token = diagnose(root)["confirm_plan"]
    original = HubStore._index_raw_event
    calls = []

    def interrupt(hub, conn, event, **kwargs):
        original(hub, conn, event, **kwargs)
        calls.append(event["id"])
        if len(calls) == 2:
            if failure == "sqlite":
                raise sqlite3.IntegrityError("synthetic failure")
            if failure == "permission":
                (root / "privacy_pause.json").write_text('{"paused":true}')
            else:
                hub.raw_log.record_tombstone("ev_case_1", now_ms())

    monkeypatch.setattr(HubStore, "_index_raw_event", interrupt)
    result = diagnose(root, confirm_plan=token)
    assert calls == ["ev_case_1", "ev_case_2"]
    assert result["status"] == "rolled_back" and result["restored"] == 0
    with closing(sqlite3.connect(root / "hub.sqlite3")) as db:
        for table in ("raw_events", "raw_fts", "raw_chunks_fts", "raw_fts_rowids", "context_changes"):
            assert not db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()


def test_bad_ledger_or_config_never_creates_backups(tmp_path, archive):
    root = interrupted(tmp_path, archive)
    for name in ("entity_registry.json", "project_aliases.json", "browser_config.json"):
        (root / name).write_text("{invalid")
    before = files(root)
    with closing(HubStore(root, read_only=True)) as hub:
        assert hub.entity_registry.corrupt_files
    assert diagnose(root)["excluded_by_reason"] == {"browser_policy": 1}
    assert before == files(root)
    broken = root / "raw" / "_privacy_overrides.jsonl"
    broken.write_text("{private")
    before = files(root)
    assert run_cli(root)[1]["status"] == "unavailable"
    assert before == files(root)


def test_live_wal_and_residual_indexes_are_never_ignored(tmp_path, archive):
    root = interrupted(tmp_path, archive)
    with closing(sqlite3.connect(root / "hub.sqlite3")) as db:
        db.execute("INSERT INTO raw_fts_rowids VALUES ('ev_case_1','raw_fts',55)")
        db.execute("INSERT INTO raw_fts(raw_id,tokens) VALUES ('ev_case_2','orphan')")
        db.commit()
        plan = diagnose(root)
        assert plan["excluded_by_reason"] == {"residual_index": 2}
        assert not plan["apply_ready"]
        assert not plan["eligible"]
