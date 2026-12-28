"""Bookmark checkpoints are separate from dated visit counts. Synthetic inputs only."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing

import pytest
from test_browser_history_integrity import _PAGE, _insert, _source, _sync

from context_collectors import browser, capture_coverage
from context_hub.store import HubStore


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    src = _source(tmp_path / "synthetic")
    now = time.time_ns() // 1_000_000
    _insert(src, [_PAGE], now - 20_000)
    src.bookmarks_path.write_text(json.dumps({"roots": {"bar": {"children": [
        {"type": "url", "id": str(i), "url": f"{_PAGE}-{i}", "name": f"合成书签 {i}",
         "date_added": str(13414000000000000 + i * 1000000) if i else "0"}
        for i in range(3)
    ]}}}))
    monkeypatch.setattr(browser.BrowserHistoryCollector, "_sources", lambda self: [src])
    with closing(HubStore(tmp_path / "hub")) as store:
        def tick():
            return _sync(store, browser.BrowserHistoryCollector(data_dir=store.data_dir, bookmark_import_limit=2))

        def check(**options):
            result = capture_coverage.report(
                store.data_dir, ["browser"], compare=True, since_ms=now-30_000, through_ms=now, **options,
            )
            assert all(v not in json.dumps(result, ensure_ascii=False) for v in (str(tmp_path), _PAGE, "合成书签"))
            return result

        yield src.bookmarks_path, store, tick, check


def test_opt_in_distinguishes_current_checkpoint_backlog_and_withdrawal(ledger, monkeypatch):
    _, store, tick, check = ledger
    assert not tick().skipped_errors
    assert "bookmark_snapshot" not in check()["channels"][0]
    output = check(bookmark_snapshot=True)["channels"][0]
    assert output["status"] == "partial"
    assert output["counts"]["eligible"] == 1
    assert output["bookmark_snapshot"] == dict(
        compared_profiles=1, unavailable_profiles=0, changed_profiles=0, items=3,
        matched=2, withdrawn=0, pending=1, missing=0, unverified=0, device_id_only=0,
    )
    assert tick().created == 1 and tick().events_emitted == 0
    monkeypatch.setattr(browser, "_parse_chromium_bookmarks", lambda *a, **kw: pytest.fail("opened bookmark body"))
    before = store.list_collector_checkpoints()
    result = check(bookmark_snapshot=True)
    assert result["status"] == "observed_match"
    assert result["channels"][0]["bookmark_snapshot"]["matched"] == 3
    assert before == store.list_collector_checkpoints()
    key = next(row["id"] for row in store.list_raw(agent=False) if row["kind"] == "bookmark")
    store.delete_raw(key)
    output = check(bookmark_snapshot=True)["channels"][0]["bookmark_snapshot"]
    assert output["matched"] == 2 and output["withdrawn"] == 1 and output["missing"] == 0


@pytest.mark.parametrize("history", ["unavailable", "untracked", "malformed"])
def test_current_bookmark_proofs_do_not_depend_on_a_readable_visit_cursor(ledger, monkeypatch, history):
    from context_collectors import capture_audit

    _, store, tick, check = ledger
    tick()
    tick()
    if history == "unavailable":
        available = capture_audit._available_database
        monkeypatch.setattr(capture_audit, "_available_database", lambda path: path.name != "History" and available(path))
    else:
        mutation = ("DELETE FROM collector_checkpoints" if history == "untracked" else
                    "UPDATE collector_checkpoints SET cursor_json='not-json'")
        with closing(sqlite3.connect(store.data_dir / "hub.sqlite3")) as db, db:
            assert db.execute(mutation + " WHERE source_key GLOB 'browser:*'").rowcount == 1
        if history == "untracked":
            assert "bookmark_snapshot" not in check()["channels"][0]

    monkeypatch.setattr(browser, "_parse_chromium_bookmarks", lambda *a, **kw: pytest.fail("opened bookmark body"))
    snapshot = check(bookmark_snapshot=True)["channels"][0]
    assert snapshot["status"] != "observed_match"
    assert snapshot["sources"].get("compared", 0) == 0
    assert snapshot["bookmark_snapshot"]["matched"] == 3
    assert snapshot["bookmark_snapshot"]["compared_profiles"] == 1


@pytest.mark.parametrize("what", ["stale", "missing", "wrong_device", "mixed", "title", "scope", "paused"])
def test_stale_policy_and_foreign_editions_never_prove_a_bookmark(ledger, what):
    path, store, tick, check = ledger
    tick()
    tick()
    if what == "stale":
        old = path.stat()
        path.write_text(path.read_text().replace("page-1", "page-8"))
        os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    elif what in ("scope", "paused"):
        cfg = {"blocked_domains": ["docs.example.org"]} if what == "scope" else {"sync_bookmarks": False}
        browser.save_browser_config(store.data_dir / "browser_config.json", cfg)
    else:
        statement = {
            "missing": "DELETE FROM raw_events",
            "wrong_device": "UPDATE raw_events SET device_id='other-device'",
            "mixed": "UPDATE raw_events SET device_id='other-device', "
                     "event_json=json_set(event_json,'$.content.title','other')",
            "title": "UPDATE raw_events SET event_json=json_set(event_json,'$.content.title','other')",
        }[what]
        with closing(sqlite3.connect(store.data_dir / "hub.sqlite3")) as db, db:
            db.execute(f"{statement} WHERE kind='bookmark'")
    result = check(bookmark_snapshot=True)
    if what == "paused":
        assert result["status"] == "disabled_or_paused" and "channels" not in result
        return
    assert result["status"] == "review"
    counts = result["channels"][0]["bookmark_snapshot"]
    assert counts["matched"] == 0
    assert counts["device_id_only"] == (3 if what == "wrong_device" else 0)
    assert "other-device" not in json.dumps(result)
    if what == "stale":
        assert counts["changed_profiles"] == 1
    elif what == "scope":
        assert counts["unavailable_profiles"] == 1
    else:
        assert counts["missing" if what == "missing" else "unverified"] == 3


@pytest.mark.parametrize("archived_device", ["fixture-foreign", None, " ", 42])
def test_matching_device_column_cannot_hide_an_unverified_receipt(ledger, monkeypatch, archived_device):
    monkeypatch.setenv("CONTEXT_HUB_DEVICE_ID", "fixture-local")
    _, store, tick, check = ledger
    tick()
    tick()
    with closing(sqlite3.connect(store.data_dir / "hub.sqlite3")) as db:
        with db:
            changed = db.execute(
                """UPDATE raw_events SET event_json=json_set(event_json,'$.device_id',?)
                   WHERE kind='bookmark' AND device_id='fixture-local'""", (archived_device,),
            )
            assert changed.rowcount == 3
        version = db.execute("PRAGMA data_version").fetchone()
        for _ in range(2):
            result = check(bookmark_snapshot=True)
            counts = result["channels"][0]["bookmark_snapshot"]
            assert counts["matched"] == 0 and counts["unverified"] == 3
            assert counts["device_id_only"] == (3 if archived_device == "fixture-foreign" else 0)
            assert result["status"] == "review" and counts["missing"] == 0
            assert "fixture-" not in json.dumps(result)
        assert db.execute("PRAGMA data_version").fetchone() == version


def test_no_follow_or_materialization_even_during_first_sync(ledger, monkeypatch):
    path, store, tick, check = ledger
    orig = path.with_suffix(".bak")
    path.rename(orig)
    path.symlink_to(orig)
    real_open = os.open

    def forbidden(src, *a, **kw):
        assert str(src) not in {str(path), str(orig)}
        return real_open(src, *a, **kw)

    monkeypatch.setattr(os, "open", forbidden)
    assert tick().skipped_errors == 1
    path.unlink()
    orig.rename(path)
    monkeypatch.setattr(browser, "is_placeholder", lambda p, _: p == path)
    assert tick().skipped_errors == 1
    assert not any(row["kind"] == "bookmark" for row in store.list_raw(agent=False))
    assert check(bookmark_snapshot=True)["channels"][0]["bookmark_snapshot"]["items"] == 0


def test_same_url_distinct_ids_survive_but_ambiguous_nodes_cannot_advance(ledger):
    path, store, tick, check = ledger
    data = json.loads(path.read_text())
    children = data["roots"]["bar"]["children"]
    children[1]["url"] = children[2]["url"]
    path.write_text(json.dumps(data))
    tick()
    tick()
    assert check(bookmark_snapshot=True)["channels"][0]["bookmark_snapshot"]["matched"] == 3
    prior = store.list_collector_checkpoints()
    children[1]["id"] = children[2]["id"]
    path.write_text(json.dumps(data))
    assert tick().skipped_errors == 1
    assert prior == store.list_collector_checkpoints()
    assert check(bookmark_snapshot=True)["channels"][0]["bookmark_snapshot"]["changed_profiles"] == 1


def test_cli_separates_snapshot_from_the_requested_visit_dates(tmp_path):
    from test_capture_coverage import _audit

    home = tmp_path.resolve()
    profile = home / "Library/Application Support/Google/Chrome/Default"
    _source(profile)
    src, = browser.discover_browser_sources(home)
    now = time.time_ns() // 1_000_000
    _insert(src, [_PAGE], now - 3_600_000)
    (profile / "Bookmarks").write_text(json.dumps({"roots": {"bar": {"children": [
        {"type": "url", "id": "7", "url": _PAGE, "name": "unit-private", "date_added": "12414000000000000"},
    ]}}}))
    src, = browser.discover_browser_sources(home)
    with closing(HubStore(home / "hub")) as store:
        report = _sync(store, browser.BrowserHistoryCollector(data_dir=store.data_dir, sources=[src]))
        assert report.created == 2
    args = ["--collector", "browser", "--bookmark-snapshot"]
    assert _audit(home, *args, code=2) == {"status": "invalid_request"}
    result = _audit(home, *args, "--compare", code=0)
    item, = result["channels"]
    assert item["counts"]["eligible"] == 1
    assert item["bookmark_snapshot"]["matched"] == 1
    assert not item["indexed_events"]["active_by_kind"].get("bookmark")


@pytest.mark.parametrize("problem", ["none", "stale", "wrong_profile", "restricted", "withdrawn", "unreadable"])
def test_bookmark_rehearsal_never_updates_the_hub(ledger, problem):
    from context_collectors.bookmark_rehearsal import rehearse

    path, store, tick, _ = ledger
    tick()
    tick()
    root = store.data_dir
    with closing(sqlite3.connect(root / "hub.sqlite3")) as db:
        db.execute("UPDATE raw_events SET device_id='legacy' WHERE kind='bookmark'")
        if problem == "restricted":
            db.execute("UPDATE raw_events SET privacy_tier='local_only' WHERE kind='bookmark'")
        if problem == "wrong_profile":
            db.execute("""UPDATE raw_events SET event_json=json_set(event_json,'$.context.profile_ref','foreign')
                          WHERE kind='bookmark'""")
        if problem == "withdrawn":
            db.execute("UPDATE raw_events SET deleted=1 WHERE kind='bookmark'")
        db.commit()
        if problem == "stale":
            path.write_text("{}")
        if problem == "unreadable":
            for bucket in (root / "raw").rglob("browser.jsonl"):
                bucket.rename(bucket.with_suffix(".offline"))
        before = db.execute("PRAGMA data_version").fetchone()
        result = rehearse(root)
        assert result["before"] == (0 if problem == "withdrawn" else 3)
        assert result["changed_in_copy"] == (3 if problem == "none" else 0)
        assert result["after_reopen"] == result["before"] - result["changed_in_copy"]
        assert result["repeat_updates"] == 0
        assert "legacy" not in json.dumps(result)
        assert db.execute("PRAGMA data_version").fetchone() == before
        assert db.execute("SELECT count(*) FROM raw_events WHERE device_id='legacy'").fetchone()[0] == 3
