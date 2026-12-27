"""The evidence comparator never reads an untracked source or writes an event."""
from __future__ import annotations

import json
import shutil
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from context_collectors import browser, capture_audit, capture_coverage, cli
from context_collectors.ai_chat import AIChatCollector, AIChatPaths
from context_collectors.ai_chat.parsers import parse_codex_file
from context_collectors.capture_audit import compare_capture
from context_collectors.registry import set_builtin_module_config
from context_collectors.runtime import DirectHubSink, HubCheckpointStore
from context_hub.raw_log import native_key
from context_hub.store import HubStore


@pytest.fixture
def store(tmp_path):
    hub = HubStore(tmp_path / "hub")
    try:
        yield hub
    finally:
        hub.close()


@pytest.fixture
def history(tmp_path, monkeypatch):
    path = tmp_path / "private-profile"
    now = int(time.time() * 1000) - 3_600_000
    stamp = (now + 11_644_473_600_000) * 1000
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
        CREATE TABLE urls(id INTEGER PRIMARY KEY, url TEXT, title TEXT, visit_count INTEGER);
        CREATE TABLE visits(id INTEGER PRIMARY KEY,url INTEGER,visit_time INTEGER,visit_duration INTEGER);
        INSERT INTO urls VALUES(1,'https://example.org/paper', 'Private article', 7);
        INSERT INTO urls VALUES(2,'https://example.org/b', 'Private note', 2);
        """)
        db.executemany("INSERT INTO visits VALUES(?,?,?,?)", [
            (1, 1, stamp, 10_000_000), (2, 1, stamp + 30_000_000, 10_000_000),
            (3, 2, stamp + 40_000_000, 12_000_000),
        ])
        db.commit()
    src = browser.BrowserProfileSource("chrome", "chromium", "TestProfile", path)
    monkeypatch.setattr(browser, "discover_browser_sources", lambda _: [src])
    return src


def _tripwire(*args, **kwargs):
    pytest.fail("unexpected sync, fetch, write or private source read")


def _jsonl(session: str, at: int) -> str:
    timestamp = datetime.fromtimestamp(at / 1000, UTC).isoformat()
    return "".join(json.dumps(line) + "\n" for line in (
        {"type": "session_meta", "timestamp": timestamp, "payload": {"id": session, "source": "cli"}},
        {"type": "event_msg", "timestamp": timestamp, "payload": {
            "type": "item_completed", "thread_id": session,
            "item": {"id": "m", "type": "UserMessage", "content": [{"type": "text", "text": "Synthetic secret"}]},
        }},
    ))


def _tracked(store: HubStore, path: Path, delta=0):
    st = path.stat()
    store.set_collector_checkpoint(
        "ai_chat", f"codex:{path}", inode=st.st_ino, file_size=st.st_size,
        mtime_ns=st.st_mtime_ns, byte_offset=st.st_size - delta,
    )


def test_codex_audit_confidence_and_settling(store, tmp_path, monkeypatch, capsys):
    folder = tmp_path / "local-sessions"
    folder.mkdir()
    paths = []
    now = int(time.time() * 1000) - 3_600_000
    for n, offset in enumerate((0, 0, 1000, 2000, 3_600_000, 4000, 5000)):
        path = folder / f"rollout-{n}.jsonl"
        path.write_text(_jsonl(f"demo-project-{n}", now + offset))
        paths.append(path)
        if n != 6:
            _tracked(store, path, delta=int(n == 5))
    for n in (0, 2):
        event, = parse_codex_file(paths[n])
        store.ingest_event(event)
    victim = next(e["id"] for e in store.list_raw() if e["t_start"] == now + 1000)
    store.delete_raw(victim)
    collector = AIChatCollector(paths=AIChatPaths(codex_sessions=folder))
    monkeypatch.setattr(capture_audit, "AIChatCollector", lambda **kw: collector)
    monkeypatch.setattr(cli, "_build_sink_and_checkpoints", _tripwire)

    def parse(path, **kw):
        assert path not in paths[5:]
        return parse_codex_file(path, **kw)

    monkeypatch.setattr(capture_audit, "parse_codex_file", parse)
    before = store.list_collector_checkpoints()
    assert cli.main(["--data-dir", str(store.data_dir), "audit", "--collector", "ai_chat"]) == 0
    raw = capsys.readouterr().out
    assert all(s not in raw for s in ("Synthetic", str(tmp_path), "demo-project", "local-sessions", "rollout-"))
    result = json.loads(raw)
    assert result["status"] == "partial"
    assert result["counts"] == dict(eligible=4, matched=1, time_only=1, deleted=1, unmatched=1)
    assert result["sources"]["owner_unmatched"] == 1
    assert result["sources"]["untracked"] == result["sources"]["pending_or_changed"] == 1
    assert store.list_collector_checkpoints() == before


def test_browser_groups_tombstones_unmatched_and_no_fetch(store, history, monkeypatch):
    b = browser.BrowserHistoryCollector(data_dir=store.data_dir)
    rep = b.sync(DirectHubSink(store), HubCheckpointStore(store))
    assert rep.created == 2
    victim = next(e for e in store.list_raw() if e["context"]["visit_id"] == 3)
    store.delete_raw(victim["id"])
    with closing(sqlite3.connect(history.db_path)) as db:
        db.execute("INSERT INTO visits SELECT 4,1,visit_time+180000000,45000000 FROM visits WHERE id=3")
        db.commit()
    before = store.list_collector_checkpoints()
    monkeypatch.setattr(browser, "enrich_public_page_visit", _tripwire)
    monkeypatch.setattr(browser.BrowserHistoryCollector, "sync", _tripwire)
    result = compare_capture(store.data_dir, "browser")
    assert result["status"] == "compared"
    assert result["counts"] == dict(eligible=4, matched=2, deleted=1, time_only=0, unmatched=1)
    assert result["sources"]["long_unmatched"] == 1
    assert result["sources"]["grouped_visits"] == 1
    assert all(word not in json.dumps(result) for word in ("TestProfile", "Private", "example.org", history.profile_ref))
    projected = capture_coverage.report(
        store.data_dir, ["browser"], since_ms=result["since_ms"], through_ms=result["through_ms"], compare=True,
    )
    row, = projected["channels"]
    assert projected["status"] == "review" and row["status"] == "gaps"
    assert row["by_kind"]["page_visit"] == result["counts"] and row["by_kind"]["search_query"]["eligible"] == 0
    assert row["indexed_events"]["active"] == 1 and row["nonwithdrawn_compared"] == 3
    assert store.list_collector_checkpoints() == before


@pytest.mark.parametrize("kind", ["page_visit", "search_query", "daily"])
def test_browser_cold_restore_counts_only_proven_withdrawals(store, history, tmp_path, kind):
    day = int(time.time() * 1000) // capture_audit.DAY - 1
    with closing(sqlite3.connect(history.db_path)) as db:
        db.execute("UPDATE visits SET visit_time=?+id*10000000",
                   ((day * capture_audit.DAY + 11_644_473_600_000) * 1000,))
        db.executescript("""
        CREATE TABLE keyword_search_terms(url_id INTEGER, term TEXT);
        INSERT INTO keyword_search_terms VALUES(1,'fixture-term');
        """)
    reader = browser.BrowserHistoryCollector(data_dir=store.data_dir)
    events, _, _ = reader._read_chromium(history, 0, policy=reader._load_policy(), group_visits=False)
    target = "search_query" if kind == "daily" else kind
    victim = next(e for e in events if e.kind == target and e.context["visit_id"] == 1)
    if kind == "daily":
        victim.provenance.source_id = victim.provenance.source_id.partition(":v")[0]
    store.delete_raw(store.ingest_event(victim)["event"]["id"])
    restored = tmp_path / "restored"
    shutil.copytree(store.raw_log.root, restored / "raw")
    with closing(HubStore(restored)) as hub:
        assert hub.rebuild_from_l0()["indexed_raw_events"] == 0
        hub.set_collector_checkpoint("browser", history.source_key)
        before = hub.list_collector_checkpoints()
        result = compare_capture(restored, "browser")
        withdrawn = 2 if kind == "daily" else 1
        assert result["counts"] == dict(
            eligible=5, matched=0, deleted=withdrawn, time_only=0, unmatched=5 - withdrawn,
        )
        assert result["by_kind"][target]["deleted"] == withdrawn
        assert sum(sum(row.values()) for row in result["gap_hints"].values()) == 5 - withdrawn
        assert not hub.list_raw() and before == hub.list_collector_checkpoints()
        assert "fixture-term" not in json.dumps(result)


def test_browser_tombstone_scope_and_receipt_precedence(store, history):
    reader = browser.BrowserHistoryCollector(data_dir=store.data_dir)
    events, _, _ = reader._read_chromium(history, 0, policy=reader._load_policy(), group_visits=False)
    keys = [native_key(event.model_dump()) for event in events]
    # One exact receipt, one reused ID at another time, one unrelated connector.
    store.ingest_event(events[0])
    events[1].t_start -= 1
    store.ingest_event(events[1])
    events[2].provenance.connector = "other-history"
    keys[2] = native_key(events[2].model_dump())
    with store._tx(True) as db:
        db.executemany("INSERT INTO replay_tombstones VALUES (?)", [(key,) for key in keys])
    store.set_collector_checkpoint("browser", history.source_key)
    assert compare_capture(store.data_dir, "browser")["counts"] == dict(
        eligible=3, matched=1, deleted=0, time_only=0, unmatched=2,
    )
    # New generations must not inherit the previous native key.
    store.set_collector_checkpoint("browser", history.source_key, cursor={"generation": "next"})
    with store._tx(True) as db:
        events[2].provenance.connector = events[0].provenance.connector
        db.execute("INSERT INTO replay_tombstones VALUES (?)", (native_key(events[2].model_dump()),))
    assert compare_capture(store.data_dir, "browser")["counts"]["deleted"] == 0


def test_browser_exact_withdrawal_beats_time_only_evidence(store, history):
    reader = browser.BrowserHistoryCollector(data_dir=store.data_dir)
    events, _, _ = reader._read_chromium(history, 0, policy=reader._load_policy(), group_visits=False)
    first = events[0]
    key = native_key(first.model_dump())
    first.provenance.source_id = "different-visit"
    first.context = {}
    store.ingest_event(first)
    store.set_collector_checkpoint("browser", history.source_key)
    assert compare_capture(store.data_dir, "browser")["counts"]["time_only"] == 1
    with store._tx(True) as db:
        db.execute("INSERT INTO replay_tombstones VALUES (?)", (key,))
    result = compare_capture(store.data_dir, "browser")
    assert result["counts"] == dict(eligible=3, matched=0, deleted=1, time_only=0, unmatched=2)
    assert key not in json.dumps(result)


def test_browser_review_hints_do_not_upgrade_or_replay_partial_evidence(store, history):
    day = int(time.time() * 1000) // capture_audit.DAY - 1
    with closing(sqlite3.connect(history.db_path)) as db:
        db.execute("UPDATE visits SET visit_time=?+id*10000000",
                   ((day * capture_audit.DAY + 11_644_473_600_000) * 1000,))
        db.executescript("""
        CREATE TABLE keyword_search_terms(url_id INTEGER, term TEXT);
        INSERT INTO keyword_search_terms VALUES(1,'old-term');
        UPDATE visits SET visit_duration=1000000 WHERE id=3;
        """)
    reader = browser.BrowserHistoryCollector(data_dir=store.data_dir)
    events, _, _ = reader._read_chromium(history, 0, policy=reader._load_policy(), group_visits=False)
    for event in events:
        if event.kind == "search_query":
            if event.context["visit_id"] == 2:
                continue
            event.provenance.source_id = event.provenance.source_id.partition(":v")[0]
        store.ingest_event(event)
    store.set_collector_checkpoint("browser", history.source_key)
    with closing(sqlite3.connect(history.db_path)) as db:
        db.executescript("""
        CREATE TABLE content_annotations(visit_id INTEGER PRIMARY KEY, search_terms TEXT);
        INSERT INTO content_annotations VALUES(1,'old-term'),(2,'old-term');
        UPDATE urls SET visit_count=3 WHERE id=2;
        """)
    result = compare_capture(store.data_dir, "browser")
    assert result["counts"] == dict(eligible=5, matched=2, deleted=0, time_only=1, unmatched=2)
    assert result["gap_hints"]["page_visit"]["possible_short_revisit"] == 1
    assert result["gap_hints"]["search_query"]["changed_search_source"] == 1
    assert result["gap_hints"]["search_query"]["legacy_day_with_page"] == 1
    assert "old-term" not in json.dumps(result)
    assert len(store.list_raw()) == 3


def test_browser_skips_untracked_and_unstable_input(store, history, monkeypatch):
    def unstable(self, src, since_ms, **kw):
        src.db_path.touch()
        return [], 0, False

    with monkeypatch.context() as mp:
        mp.setattr(browser.BrowserHistoryCollector, "_read_chromium", _tripwire)
        assert compare_capture(store.data_dir, "browser")["status"] == "no_comparable_source"
    store.set_collector_checkpoint("browser", history.source_key)
    monkeypatch.setattr(browser.BrowserHistoryCollector, "_read_chromium", unstable)
    result = compare_capture(store.data_dir, "browser")
    assert result["status"] == "no_comparable_source"
    assert result["sources"]["changed_during_read"] == 1


@pytest.mark.parametrize("mode", ["disabled", "paused", "malformed", "changed"])
def test_audit_privacy_before_and_during_discovery(store, history, mode, monkeypatch):
    path = store.data_dir / "privacy_pause.json"
    if mode == "disabled":
        set_builtin_module_config(store.data_dir, "browser", enabled=False)
    elif mode == "paused":
        path.write_text('{"paused":true}')
    elif mode == "malformed":
        path.write_text("{")
    else:
        def pause(self, src, since_ms, **kw):
            path.write_text('{"paused":true}')
            return [], 0, False

        store.set_collector_checkpoint("browser", history.source_key)
        monkeypatch.setattr(browser.BrowserHistoryCollector, "_read_chromium", pause)
    if mode != "changed":
        monkeypatch.setattr(browser, "discover_browser_sources", _tripwire)
    result = compare_capture(store.data_dir, "browser")
    assert result["status"] == "disabled_or_paused" and "counts" not in result


def test_missing_archive_does_not_create_hub(tmp_path):
    folder = tmp_path / "no-such-archive"
    assert compare_capture(folder, "browser")["status"] == "archive_unavailable"
    assert not folder.exists()
    with pytest.raises(ValueError):
        compare_capture(folder, "browser", days=0)
    with pytest.raises(ValueError):
        compare_capture(folder, "ai_chat", days=1, settle_minutes=1440)


def test_one_native_visit_can_have_page_and_search_evidence(store, history, monkeypatch):
    with closing(sqlite3.connect(history.db_path)) as db:
        db.execute("CREATE TABLE keyword_search_terms(url_id INTEGER, term TEXT)")
        db.execute("INSERT INTO keyword_search_terms VALUES(1,'fictional')")
        db.commit()
    b = browser.BrowserHistoryCollector(data_dir=store.data_dir)
    b.sync(DirectHubSink(store), HubCheckpointStore(store))
    result = compare_capture(store.data_dir, "browser")
    assert result["unit"] == "visit_evidence"
    assert result["sources"]["distinct_visits"] == result["sources"]["fully_matched_visits"] == 3
    assert result["counts"]["eligible"] == result["counts"]["matched"] == 5
    assert result["by_kind"]["page_visit"]["matched"] == 3
    assert result["by_kind"]["search_query"]["matched"] == 2
    assert result["sources"]["any_matched_visits"] == 3
    assert result["sources"]["search_keyword_search_terms"] == 2
    assert result["sources"]["search_url"] == result["sources"]["search_content_annotations"] == 0
    terms = [e for e in store.list_raw() if e["kind"] == "search_query"]
    assert all(e["context"]["curation_tier"] == "low_signal" and e["attention"] <= 0.12 for e in terms)
    assert {e["content"]["title"] for e in terms} == {"网址关联词：fictional"}


@pytest.mark.parametrize("origin_changed", [False, True])
def test_daily_search_is_a_hint_only_and_modern_repeats_keep_their_own_ids(store, history, origin_changed):
    day = int(time.time() * 1000) // capture_audit.DAY - 1
    stamp = (day * capture_audit.DAY + 11_644_473_600_000) * 1000
    with closing(sqlite3.connect(history.db_path)) as db:
        db.execute("UPDATE visits SET visit_time=?+id*10000000", (stamp,))
        db.executescript("""
        CREATE TABLE content_annotations(visit_id INTEGER PRIMARY KEY, search_terms TEXT);
        INSERT INTO content_annotations VALUES(1,'synthetic phrase'),(2,'synthetic phrase');
        """)
    collector = browser.BrowserHistoryCollector(data_dir=store.data_dir)
    events, _, _ = collector._read_chromium(history, 0, policy=collector._load_policy(), group_visits=False)
    first, second = [event for event in events if event.kind == "search_query"]
    first.provenance.source_id = first.provenance.source_id.partition(":v")[0]
    if origin_changed:
        first.context["search_source"] = "keyword_search_terms"
    for event in events:
        if event is not second:
            store.ingest_event(event)
    store.set_collector_checkpoint("browser", history.source_key)
    result = compare_capture(store.data_dir, "browser")
    differences = int(origin_changed)
    assert result["by_kind"]["search_query"] == dict(
        eligible=2, matched=1 - differences, deleted=0, time_only=differences, unmatched=1,
    )
    assert result["gap_hints"]["search_query"] == {
        "legacy_day_with_page": 1, "changed_search_source": differences, "changed_term_or_route": 0, "unverified": 0,
    }
    assert "synthetic phrase" not in json.dumps(result)
    collector.sync(DirectHubSink(store), HubCheckpointStore(store))
    keys = {r["provenance"]["source_id"] for r in store.list_raw() if r["kind"] == "search_query"}
    assert keys == {first.provenance.source_id, second.provenance.source_id}
    result = compare_capture(store.data_dir, "browser")
    # Equal term/URL bodies retain the original observation's provenance.
    # Only the genuinely missing second visit becomes a new receipt.
    assert result["by_kind"]["search_query"]["matched"] == 2 - differences
    assert result["gap_hints"]["search_query"]["legacy_day_with_page"] == 0
    assert result["gap_hints"]["search_query"]["changed_search_source"] == differences


def test_later_visit_count_can_make_a_short_hop_eligible_only_in_hindsight(store, history):
    with closing(sqlite3.connect(history.db_path)) as db:
        db.execute("UPDATE visits SET visit_duration=3000000 WHERE id=3")
        db.commit()
    collector = browser.BrowserHistoryCollector(data_dir=store.data_dir)
    collector.sync(DirectHubSink(store), HubCheckpointStore(store))
    before = compare_capture(store.data_dir, "browser")
    assert before["sources"]["filtered_short"] == 1 and before["counts"]["eligible"] == 2
    with closing(sqlite3.connect(history.db_path)) as db:
        db.execute("UPDATE urls SET visit_count=3 WHERE id=2")
        db.execute("INSERT INTO visits SELECT 4,2,visit_time+180000000,45000000 FROM visits WHERE id=3")
        db.commit()
    collector.sync(DirectHubSink(store), HubCheckpointStore(store))
    result = compare_capture(store.data_dir, "browser")
    assert result["counts"] == dict(eligible=4, matched=3, deleted=0, time_only=0, unmatched=1)
    assert result["gap_hints"]["page_visit"]["possible_short_revisit"] == 1


def test_withdrawn_daily_terms_are_not_reintroduced_by_recent_visits(store, history):
    day = int(time.time() * 1000) // capture_audit.DAY - 1
    with closing(sqlite3.connect(history.db_path)) as db:
        db.execute("UPDATE visits SET visit_time=?+id*10000000", ((day * capture_audit.DAY + 11_644_473_600_000) * 1000,))
        db.executescript("""
        CREATE TABLE keyword_search_terms(url_id INTEGER, term TEXT);
        INSERT INTO keyword_search_terms VALUES(1,'synthetic');
        """)
    collector = browser.BrowserHistoryCollector(data_dir=store.data_dir)
    events, _, _ = collector._read_chromium(history, 0, policy=collector._load_policy())
    first = next(event for event in events if event.kind == "search_query")
    first.provenance.source_id = first.provenance.source_id.partition(":v")[0]
    store.ingest_event(first)
    store.delete_raw(store.list_raw()[0]["id"])
    store.set_collector_checkpoint("browser", history.source_key)
    result = compare_capture(store.data_dir, "browser")
    assert result["by_kind"]["search_query"] == dict(eligible=2, matched=0, deleted=2, time_only=0, unmatched=0)
    assert not any(result["gap_hints"]["search_query"].values())


def test_visit_annotation_wins_over_shared_keyword_without_bypassing_prior_policy(store, history):
    with closing(sqlite3.connect(history.db_path)) as db:
        db.executescript("""
        CREATE TABLE keyword_search_terms(url_id INTEGER, term TEXT);
        INSERT INTO keyword_search_terms VALUES(1,'shared');
        CREATE TABLE content_annotations(visit_id INTEGER PRIMARY KEY, search_terms TEXT);
        """)
    b = browser.BrowserHistoryCollector(data_dir=store.data_dir, sources=[history])
    prior, _, _ = b._read_chromium(history, 0, policy=b._load_policy())
    old = next(e for e in prior if e.kind == "search_query" and e.context["visit_id"] == 2)
    # A prior restriction is attached to the original URL-keyword identity.
    store.ingest_event(old)
    store.update_raw_privacy(store.list_raw()[0]["id"], "local_only")
    with closing(sqlite3.connect(history.db_path)) as db:
        db.executescript("""
        INSERT INTO content_annotations VALUES(2,'specific'),(3,'another');
        INSERT INTO keyword_search_terms VALUES(2,'x');
        """)
    b.sync(DirectHubSink(store), HubCheckpointStore(store))
    terms = {e["context"]["visit_id"]: e for e in store.list_raw() if e["kind"] == "search_query"}
    assert {i: (e["context"]["search_source"], e["context"]["search_query"]) for i, e in terms.items()} == {
        1: ("keyword_search_terms", "shared"),
        2: ("content_annotations", "specific"),
        3: ("content_annotations", "another"),
    }
    assert terms[2]["provenance"]["source_id"] == old.provenance.source_id
    assert terms[2]["privacy"]["tier"] == "local_only"
    assert not any(e["kind"] == "search_query" and e["context"]["visit_id"] == 2 for e in store.list_raw(agent=True))
    result = compare_capture(store.data_dir, "browser")
    assert result["by_kind"]["search_query"]["matched"] == 3
    assert result["sources"]["search_content_annotations"] == 2
    assert result["by_search_source"]["content_annotations"]["matched"] == 2
    assert result["by_search_source"]["keyword_search_terms"]["matched"] == 1


def test_audit_same_visit_and_time_do_not_prove_changed_search_or_route(store, history):
    with closing(sqlite3.connect(history.db_path)) as db:
        db.executescript("""
        CREATE TABLE keyword_search_terms(url_id INTEGER, term TEXT);
        INSERT INTO keyword_search_terms VALUES(1,'shared');
        CREATE TABLE content_annotations(visit_id INTEGER PRIMARY KEY, search_terms TEXT);
        INSERT INTO content_annotations VALUES(2,'specific');
        """)
    b = browser.BrowserHistoryCollector(data_dir=store.data_dir, sources=[history])
    b.sync(DirectHubSink(store), HubCheckpointStore(store))
    assert compare_capture(store.data_dir, "browser")["counts"]["matched"] == 5
    with closing(sqlite3.connect(history.db_path)) as db:
        db.executescript("""
        UPDATE content_annotations SET search_terms='changed';
        UPDATE urls SET url='https://example.org/b#changed' WHERE id=2;
        """)
    result = compare_capture(store.data_dir, "browser")
    assert result["counts"] == dict(eligible=5, matched=3, deleted=0, time_only=2, unmatched=0)
    assert result["by_kind"]["search_query"]["time_only"] == 1
    assert result["by_search_source"]["content_annotations"]["time_only"] == 1
    assert result["by_search_source"]["keyword_search_terms"]["matched"] == 1
    assert result["by_kind"]["page_visit"]["time_only"] == 1
    assert result["gap_hints"]["page_visit"]["changed_route"] == 1
    assert result["gap_hints"]["search_query"]["changed_term_or_route"] == 1
    assert result["sources"]["fully_matched_visits"] == 1
    assert result["sources"]["any_matched_visits"] == 2
    assert all(value not in json.dumps(result) for value in ("specific", "example.org", "#changed", "shared"))
    with closing(sqlite3.connect(history.db_path)) as db:
        db.execute("UPDATE urls SET url='https://example.org/other' WHERE id=1")
        db.commit()
    # A grouped child must prove the route too, even when the parent ID changes.
    assert compare_capture(store.data_dir, "browser")["counts"]["time_only"] == 5


def test_search_receipts_preserve_deletions_and_compare_scrubbed_queries(store, history):
    with closing(sqlite3.connect(history.db_path)) as db:
        db.executescript("""
        CREATE TABLE keyword_search_terms(url_id INTEGER, term TEXT);
        INSERT INTO keyword_search_terms VALUES(1,'shared');
        CREATE TABLE content_annotations(visit_id INTEGER PRIMARY KEY, search_terms TEXT);
        """)
    b = browser.BrowserHistoryCollector(data_dir=store.data_dir, sources=[history])
    prior, _, _ = b._read_chromium(history, 0, policy=b._load_policy())
    old = next(e for e in prior if e.kind == "search_query" and e.context["visit_id"] == 2)
    store.ingest_event(old)
    store.delete_raw(store.list_raw()[0]["id"])
    with closing(sqlite3.connect(history.db_path)) as db:
        db.executescript("""
        INSERT INTO content_annotations VALUES(2,'specific'),(3,'https://example.org/page?utm_source=demo');
        """)
    b.sync(DirectHubSink(store), HubCheckpointStore(store))
    terms = {e["context"]["visit_id"]: e for e in store.list_raw() if e["kind"] == "search_query"}
    assert set(terms) == {1, 3}
    assert "utm_source" not in terms[3]["context"]["search_query"]
    result = compare_capture(store.data_dir, "browser")
    assert result["by_kind"]["search_query"] == dict(eligible=3, matched=2, deleted=1, time_only=0, unmatched=0)


def test_ambiguous_url_keywords_never_override_per_visit_evidence(store, history):
    from context_hub.browser_evidence import browser_evidence

    with closing(sqlite3.connect(history.db_path)) as db:
        db.executescript("""
        CREATE TABLE keyword_search_terms(url_id INTEGER, term TEXT);
        INSERT INTO keyword_search_terms VALUES(1,'a term'),(1,'another term'),(1,'a term');
        CREATE TABLE content_annotations(visit_id INTEGER, search_terms TEXT);
        INSERT INTO content_annotations VALUES(2,'observed');
        """)
    b = browser.BrowserHistoryCollector(data_dir=store.data_dir)
    b.sync(DirectHubSink(store), HubCheckpointStore(store))
    result = compare_capture(store.data_dir, "browser")
    assert result["sources"]["search_keyword_search_terms"] == 0
    assert result["sources"]["search_content_annotations"] == 1
    term, = (e for e in store.list_raw() if e["kind"] == "search_query")
    assert term["context"]["visit_id"] == 2 and term["context"]["curation_tier"] == "low_signal"
    assert browser_evidence(term)["search_source"] == "content_annotations"
    term["context"]["search_source"] = "fabricated input"
    assert browser_evidence(term)["search_source"] == "unknown"


@pytest.mark.parametrize("suffix", ["-wal", "-shm"])
def test_linked_history_sidecar_is_not_followed(store, history, monkeypatch, suffix):
    store.set_collector_checkpoint("browser", history.source_key)
    unknown = store.data_dir / "other-file"
    unknown.write_text("Out of scope")
    Path(str(history.db_path) + suffix).symlink_to(unknown)
    monkeypatch.setattr(browser.BrowserHistoryCollector, "_read_chromium", _tripwire)
    result = compare_capture(store.data_dir, "browser")
    assert result["status"] == "no_comparable_source"
    assert result["sources"]["read_errors"] == 1
    assert unknown.read_text() == "Out of scope"


def test_no_stale_page_or_checkpoint_from_an_unreadable_wal(store, history):
    wal = Path(str(history.db_path) + "-wal")
    wal.symlink_to(history.db_path.parent / "vanished")
    b = browser.BrowserHistoryCollector(data_dir=store.data_dir, sources=[history])
    receipt = b.sync(DirectHubSink(store), HubCheckpointStore(store))
    assert receipt.profiles[0]["status"] == "wal_unreadable"
    assert not store.list_raw()
    assert store.get_collector_checkpoint("browser", history.source_key) is None
    wal.unlink()
    assert b.sync(DirectHubSink(store), HubCheckpointStore(store)).created == 2


@pytest.mark.parametrize("mismatch", ["profile", "device", "connector", "method", "malformed"])
def test_history_identity_is_scoped_even_for_identical_timestamps(store, history, mismatch):
    b = browser.BrowserHistoryCollector(data_dir=store.data_dir, sources=[history])
    events, _, _ = b._read_chromium(history, 0, policy=b._load_policy())
    for event in events:
        if mismatch == "profile":
            event.context["profile_ref"] = "another-profile"
        elif mismatch == "device":
            event.device_id = "another-device"
        elif mismatch == "connector":
            event.provenance.connector = "read-for-agent/another"
        elif mismatch == "method":
            event.context["capture_method"] = "other"
        else:
            event.context["profile_ref"] = ["untrusted"]
    for event in events:
        store.ingest_event(event)
    store.set_collector_checkpoint("browser", history.source_key)
    result = compare_capture(store.data_dir, "browser")
    assert result["status"] == "compared"
    assert result["counts"]["unmatched"] == 3 and result["counts"]["matched"] == 0


def test_audit_checks_each_chromium_child_identity_across_page_boundaries(store, history):
    # Real sync can split a grouped visit across batches. Older receipts lack
    # a position but their own scoped navigation key is still conclusive.
    b = browser.BrowserHistoryCollector(data_dir=store.data_dir, max_events_per_source=1)
    first, _, more = b._read_chromium(history, 0, policy=b._load_policy())
    assert more
    following, _, _ = b._read_chromium(history, first[0].t_start, policy=b._load_policy())
    child = following[0]
    assert child.context["visit_id"] == 2
    store.set_collector_checkpoint("browser", history.source_key, cursor={"generation": "test"})
    browser._scope_events([child], "test")
    child.context = {}
    saved = store.ingest_event(child)["event"]
    result = compare_capture(store.data_dir, "browser")
    assert result["counts"] == dict(eligible=3, matched=1, deleted=0, time_only=0, unmatched=2)
    store.delete_raw(saved["id"])
    result = compare_capture(store.data_dir, "browser")
    assert result["counts"] == dict(eligible=3, matched=0, deleted=1, time_only=0, unmatched=2)


def test_audit_child_is_not_proven_by_parent_or_timestamp(store, history):
    b = browser.BrowserHistoryCollector(data_dir=store.data_dir, max_events_per_source=1)
    parent, _, _ = b._read_chromium(history, 0, policy=b._load_policy())
    child, _, _ = b._read_chromium(history, parent[0].t_start, policy=b._load_policy())
    store.set_collector_checkpoint("browser", history.source_key)
    store.ingest_event(parent[0])
    child[0].context = {}
    child[0].provenance.source_id = "wrong"
    store.ingest_event(child[0])
    assert compare_capture(store.data_dir, "browser")["counts"] == dict(
        eligible=3, matched=1, deleted=0, time_only=1, unmatched=1,
    )


@pytest.mark.parametrize("grouped", [True, False])
def test_audit_pages_tied_visits_and_dual_evidence_in_one_snapshot(store, history, monkeypatch, grouped):
    with closing(sqlite3.connect(history.db_path)) as db:
        db.executescript("""
        UPDATE visits SET visit_time = (SELECT visit_time FROM visits WHERE id=1);
        CREATE TABLE keyword_search_terms(url_id INTEGER, term TEXT);
        INSERT INTO keyword_search_terms VALUES(1,'synthetic');
        INSERT INTO visits SELECT 4,2,visit_time-1000000,31000000 FROM visits WHERE id=3;
        """)
    b = browser.BrowserHistoryCollector(data_dir=store.data_dir, sources=[history])
    events, _, _ = b._read_chromium(history, 0, policy=b._load_policy(), group_visits=grouped)
    for event in events:
        store.ingest_event(event)
    store.set_collector_checkpoint("browser", history.source_key)
    before = store.list_collector_checkpoints()
    monkeypatch.setattr(capture_audit, "MAX_VISITS", 1)
    pages = []
    original = browser.BrowserHistoryCollector._read_chromium

    def trace(self, src, since_ms, **kw):
        pages.append((since_ms, kw.get("snapshot"), kw.get("group_visits")))
        return original(self, src, since_ms, **kw)

    monkeypatch.setattr(browser.BrowserHistoryCollector, "_read_chromium", trace)
    result = compare_capture(store.data_dir, "browser")
    assert result["status"] == "compared"
    assert result["counts"] == dict(eligible=6, matched=6, deleted=0, time_only=0, unmatched=0)
    assert result["by_search_source"]["keyword_search_terms"]["matched"] == 2
    assert result["by_kind"]["page_visit"]["matched"] == 4
    assert result["sources"]["grouped_visits"] == int(grouped)
    assert result["sources"]["distinct_visits"] == result["sources"]["fully_matched_visits"] == 4
    assert result["sources"]["rows_scanned"] == 4 and not result["sources"]["truncated"]
    assert len(pages) == 4 and len(set(pages)) == 1 and pages[0][2] is False
    with pytest.raises(sqlite3.ProgrammingError):
        pages[0][1].execute("SELECT 1")
    assert store.list_collector_checkpoints() == before


@pytest.mark.parametrize(("failure", "reason"), [
    ("changed", "changed_during_read"), ("stalled", "incomplete_read"),
    ("wal", "incomplete_read"), ("failed", "read_errors"), ("pause", None),
])
def test_audit_rejects_partial_profile_after_later_page_invalidates(store, history, monkeypatch, failure, reason):
    store.set_collector_checkpoint("browser", history.source_key)
    monkeypatch.setattr(capture_audit, "MAX_VISITS", 1)
    read = browser.BrowserHistoryCollector._read_chromium
    calls = 0

    def unstable(self, src, since_ms, **kw):
        nonlocal calls
        calls += 1
        if calls == 2:
            if failure == "changed":
                with closing(sqlite3.connect(history.db_path)) as db:
                    db.executescript("DELETE FROM visits WHERE id=1;")
            elif failure == "stalled":
                return [], 0, True
            elif failure == "wal":
                kw["meta"]["wal_copy_failed"] = True
            elif failure == "failed":
                raise sqlite3.OperationalError("sensitive fixture")
            else:
                (store.data_dir / "privacy_pause.json").write_text('{"paused":true}')
        return read(self, src, since_ms, **kw)

    monkeypatch.setattr(browser.BrowserHistoryCollector, "_read_chromium", unstable)
    result = compare_capture(store.data_dir, "browser")
    assert calls == 2
    if reason is None:
        assert result["status"] == "disabled_or_paused" and "counts" not in result
    else:
        assert result["status"] == "no_comparable_source" and result["sources"][reason] == 1
        assert result["counts"]["eligible"] == result["by_kind"]["page_visit"]["eligible"] == 0
        assert result["sources"]["distinct_visits"] == 0
    assert "sensitive fixture" not in json.dumps(result)


@pytest.mark.parametrize("engine", ["safari", "firefox"])
def test_audit_filtered_page_still_advances_by_native_id(store, history, monkeypatch, tmp_path, engine):
    path = tmp_path / engine
    at = int(time.time()) - 3600
    table, visits, link, stamp, raw = (
        ("history_items", "history_visits", "history_item", "visit_time", at - 978_307_200)
        if engine == "safari" else ("moz_places", "moz_historyvisits", "place_id", "visit_date", at * 1_000_000)
    )
    with closing(sqlite3.connect(path)) as db:
        db.executescript(f"""
        CREATE TABLE {table}(id INTEGER PRIMARY KEY,url TEXT,title TEXT,visit_count INTEGER);
        CREATE TABLE {visits}(id INTEGER PRIMARY KEY,{link} INTEGER,{stamp} NUMERIC,title TEXT);
        INSERT INTO {table} VALUES(1,'about:blank','Skipped',3),(2,'https://reading.example/article','Read',2);
        """)
        db.executemany(f"INSERT INTO {visits} VALUES(?,?,?,'Read')", [
            (vid, 1 if vid <= 3 else 2, raw) for vid in range(1, 6)
        ])
        db.commit()
    src = browser.BrowserProfileSource(engine, engine, "Test", path)
    monkeypatch.setattr(browser, "discover_browser_sources", lambda _: [src, history])
    monkeypatch.setattr(capture_audit, "MAX_VISITS", 1)
    store.set_collector_checkpoint("browser", src.source_key)
    store.set_collector_checkpoint("browser", history.source_key)
    read = browser.BrowserHistoryCollector._read_chromium

    def fail_second(self, source, since_ms, **kw):
        if kw["meta"]["last_visit_id"]:
            raise sqlite3.OperationalError("discard this profile")
        return read(self, source, since_ms, **kw)

    monkeypatch.setattr(browser.BrowserHistoryCollector, "_read_chromium", fail_second)
    report = compare_capture(store.data_dir, "browser")
    assert report["status"] == "partial"
    assert report["sources"]["read_errors"] == report["sources"]["compared"] == 1
    assert report["sources"]["rows_scanned"] == 5
    assert report["sources"]["distinct_visits"] == report["counts"]["eligible"] == 2
    assert report["counts"]["unmatched"] == 2


@pytest.mark.parametrize("step", ["hub", "snapshot"])
def test_browser_cancellation_inside_sqlite_returns_no_partial_counts(store, history, monkeypatch, step):
    from threading import Event

    store.set_collector_checkpoint("browser", history.source_key)
    stop = Event()
    attempted = []

    def interrupt(db):
        attempted.append(True)
        stop.set()
        # A real SQLite progress-handler interruption must take the same
        # path as cancellation between profiles.
        db.execute("""WITH RECURSIVE series(i) AS
                     (SELECT 1 UNION ALL SELECT i + 1 FROM series WHERE i < 10000)
                     SELECT SUM(i) FROM series""").fetchone()
        pytest.fail("comparison did not stop the SQL query")

    if step == "hub":
        monkeypatch.setattr(capture_audit, "_indexed_visits", lambda db, *_: interrupt(db))
    else:
        monkeypatch.setattr(
            browser.BrowserHistoryCollector, "_read_chromium",
            lambda *args, **kwargs: interrupt(kwargs["snapshot"]),
        )
    with capture_audit.stop_comparison_on(stop):
        report = compare_capture(store.data_dir, "browser")
    assert attempted == [True]
    assert report["status"] == "disabled_or_paused"
    assert "counts" not in report and "sources" not in report
