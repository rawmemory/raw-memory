"""Cache consistency across writer transactions, refreshes, failures and local midnight."""

from __future__ import annotations

import datetime
import sqlite3
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import context_eval.agent_connect as agents
import context_eval.workbench_connect as connect
import context_eval.workbench_dream as dream
import context_eval.workbench_skills_onboarding as onboarding
from context_hub import aggregate_changes
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.md_memory_bridge import memory_root_dir
from context_hub.models import now_ms
from context_hub.store import HubStore

OVERVIEW = "/api/v1/connect/overview"
ONBOARDING = "/api/v1/onboarding/state"
PULSE = "/api/v1/today/pulse"


def _append(store, name, *, source="ai_chat", tier="shareable"):
    return store.ingest_event(
        dict(
            source=source,
            kind="chat_turn",
            t_start=now_ms(),
            content={"text": "Synthetic alert " + name},
            privacy={"tier": tier},
            provenance={"connector": "test", "source_id": name},
        )
    )["event"]["id"]


@pytest.fixture
def local(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(onboarding, "get_agents_connect_status", lambda *a, **kw: {})
    monkeypatch.setattr(dream, "_LINKS_EXACT_INLINE_THRESHOLD", 1)
    with closing(HubStore(tmp_path / "hub")) as store:
        root = store.data_dir
        app = FastAPI()
        app.include_router(connect.build_connect_router(root, home_dir=home))
        app.include_router(
            onboarding.build_skills_and_onboarding_router(
                root=root, store=store, knowledge_store=None
            )
        )
        app.include_router(dream.build_dream_router(store))
        with TestClient(app) as client:
            yield store, client


@pytest.mark.parametrize("target", ["sharing", "overview", "onboarding", "pulse"])
def test_mixed_append_privacy_withdrawal_and_delete_are_not_append_only(local, target):
    store, client = local
    shared = _append(store, "shared")
    soft = _append(store, "soft")
    private = _append(store, "private", source="clipboard", tier="local_only")
    _append(store, "retained", source="browser")
    db = store.data_dir / "hub.sqlite3"

    def counts():
        if target == "sharing":
            snap = agents.build_agent_visibility_snapshot(store.data_dir)
            return snap["raw_shareable"], snap["raw_local_only"]
        if target == "overview":
            return client.get(OVERVIEW).raise_for_status().json()["sources"]["total_events"]
        if target == "onboarding":
            return client.get(ONBOARDING).raise_for_status().json()["summary"]["total_events"]
        return client.get(PULSE).raise_for_status().json()["rhythm"]["days"][-1]["count"]

    assert counts() == ((3, 1) if target == "sharing" else 4)
    # Simulate a separate writer. Its commits and a subsequent collector batch
    # are first observed on one cache miss, while max(rowid) still advances.
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE raw_events SET privacy_tier = 'local_only' WHERE id = ?", (shared,))
        conn.execute("UPDATE raw_events SET deleted = 1 WHERE id = ?", (soft,))
        conn.execute("DELETE FROM raw_events WHERE id = ?", (private,))
    _append(store, "appended")
    assert counts() == ((2, 1) if target == "sharing" else 3)


def test_refresh_recounts_links_even_before_background_reconcile(local):
    store, client = local
    a, b = _append(store, "a"), _append(store, "b")
    with store._tx(True) as conn:
        conn.executemany(
            """INSERT INTO links (id,src_id,dst_id,relation,confidence,method,created_at)
               VALUES (?, ?, ?, ?, 1, 'test', 123)""",
            [(f"link{i}", a, b, f"test{i}") for i in range(4)],
        )
        total = conn.execute("SELECT COUNT(*) FROM links").fetchone()[0]
    assert client.get(PULSE).json()["rhythm"]["links_total"] == total
    with store._tx(True) as conn:
        conn.execute("DELETE FROM links WHERE id='link1'")
    assert client.get(PULSE + "?refresh=true").json()["rhythm"]["links_total"] == total - 1
    assert client.get(PULSE).json()["rhythm"]["links_total"] == total - 1
    with store._tx(True) as conn:
        conn.execute("DELETE FROM links WHERE id='link2'")
        conn.execute(
            """INSERT INTO links (id,src_id,dst_id,relation,confidence,method,created_at)
               VALUES ('more', ?, ?, 'more', 1, 'test', 124)""",
            (a, b),
        )
    assert client.get(PULSE).json()["rhythm"]["links_total"] == total - 1


def test_background_links_snapshot_cannot_overwrite_newer_inline_refresh(local, monkeypatch):
    store, client = local
    a, b = _append(store, "a"), _append(store, "b")
    with store._tx(True) as conn:
        conn.executemany(
            """INSERT INTO links (id,src_id,dst_id,relation,confidence,method,created_at)
               VALUES (?, ?, ?, ?, 1, 'test', 123)""",
            [(f"link{i}", a, b, f"test{i}") for i in range(4)],
        )
    client.get(PULSE).raise_for_status()
    _append(store, "update")
    ready, release = threading.Event(), threading.Event()
    workers = []
    real_connect = sqlite3.connect

    class SlowSnapshot(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            result = super().execute(sql, *args, **kwargs)
            if sql == "SELECT COUNT(*) FROM links":
                workers.append(threading.current_thread())
                ready.set()
                assert release.wait(5)
            return result

    def delayed(*args, **kwargs):
        if threading.current_thread().name == "raw-memory-pulse-links-reconcile":
            kwargs["factory"] = SlowSnapshot
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", delayed)
    monkeypatch.setattr(dream, "_LINKS_RECONCILE_TTL_SEC", 0)
    try:
        client.get(PULSE).raise_for_status()
        assert ready.wait(2)
        with store._tx(True) as conn:
            conn.execute("DELETE FROM links WHERE id='link1'")
            actual = conn.execute("SELECT COUNT(*) FROM links").fetchone()[0]
        assert client.get(PULSE + "?refresh=true").json()["rhythm"]["links_total"] == actual
    finally:
        release.set()
        for worker in workers:
            worker.join(2)
    monkeypatch.setattr(dream, "compute_today_pulse", lambda *a, **k: pytest.fail("lost fresh cache"))
    assert client.get(PULSE).json()["rhythm"]["links_total"] == actual


def test_old_archive_without_invalidation_metadata_uses_exact_read_only_fallback(local):
    store, client = local
    row = _append(store, "first", tier="local_only")
    with store._tx(True) as conn:
        conn.execute("DROP TRIGGER aggregate_raw_events_update")
    assert client.get(OVERVIEW).json()["sources"]["total_events"] == 1
    with store._tx(True) as conn:
        conn.execute("UPDATE raw_events SET deleted=1 WHERE id=?", (row,))
    _append(store, "second")
    assert client.get(OVERVIEW).json()["sources"]["total_events"] == 1
    assert not store.is_schema_current()
    with closing(HubStore(store.data_dir)) as repaired:
        assert repaired.is_schema_current() and not repaired._startup_write_skipped
    with closing(HubStore(store.data_dir)) as reopened:
        assert reopened._startup_write_skipped


def test_append_fast_path_survives_irrelevant_updates_without_new_revision(local):
    store, _ = local
    first = _append(store, "first")
    agents.build_agent_visibility_snapshot(store.data_dir)
    db = str((store.data_dir / "hub.sqlite3").resolve())
    statements = []
    with agents._locked_visibility_slot(db) as slot:
        slot["conn"].set_trace_callback(statements.append)
    with store._tx(True) as conn:
        old = aggregate_changes.revision(conn, "raw_events")
        conn.execute("UPDATE raw_events SET title='Updated',deleted=0 WHERE id=?", (first,))
    _append(store, "next")
    with store._tx(False) as conn:
        assert old is not None and aggregate_changes.revision(conn, "raw_events") == old
    snap = agents.build_agent_visibility_snapshot(store.data_dir)
    assert snap["raw_shareable"] == 2
    assert any("raw_events NOT INDEXED" in sql and "rowid >" in sql for sql in statements)
    assert not any("FROM raw_events\n" in sql and "GROUP BY" in sql for sql in statements)


@pytest.mark.parametrize("operation", ["clear", "evict"])
def test_visibility_cache_never_waits_for_a_busy_reader_under_global_lock(monkeypatch, operation):
    monkeypatch.setattr(agents, "_VISIBILITY_RO_CACHE", OrderedDict())
    monkeypatch.setattr(agents, "_VISIBILITY_RO_CACHE_MAX", 1)
    slot = agents._get_or_create_visibility_slot("test")
    slot["snap"] = {"raw_shareable": 7}
    entered = threading.Event()
    release = threading.Event()

    class Busy:
        def __enter__(self):
            entered.set()
            assert release.wait(3)

        def __exit__(self, *_):
            pass

    slot["lock"] = Busy()
    with ThreadPoolExecutor(max_workers=1) as pool:
        if operation == "clear":
            worker = pool.submit(agents.invalidate_agents_connect_cache)
        else:
            worker = pool.submit(agents._get_or_create_visibility_slot, "next")
        try:
            assert entered.wait(2)
            assert agents._VISIBILITY_RO_CACHE_LOCK.acquire(blocking=False)
            agents._VISIBILITY_RO_CACHE_LOCK.release()
            assert slot["snap"]["raw_shareable"] == 7
        finally:
            release.set()
        worker.result(timeout=2)
    assert slot["snap"] is None


@pytest.mark.parametrize("cached", [True, False])
def test_denied_application_probe_does_not_hide_other_clients(tmp_path, monkeypatch, cached):
    denied = tmp_path / "Denied.app"
    visible = tmp_path / "Visible.app"
    visible.mkdir()
    probe = type(denied).exists

    def exists(path):
        if path == denied:
            raise PermissionError("metadata denied")
        return probe(path)

    monkeypatch.setattr(type(denied), "exists", exists)
    if not cached:
        monkeypatch.setattr(agents.shutil, "which", lambda _: None)
    monkeypatch.setattr(agents, "_HOST_PROBE_CACHE", {"ts": 0, "path_env": None, "bins": {}, "apps": {}})
    blocked = SimpleNamespace(detect_bins=(), detect_app_paths=(str(denied),))
    other = SimpleNamespace(detect_bins=(), detect_app_paths=(str(denied), str(visible)))
    assert not agents._probe_host_installed_cached(blocked)
    assert agents._probe_host_installed_cached(other)


def test_host_probe_cannot_repopulate_after_invalidation(monkeypatch):
    spec = SimpleNamespace(detect_bins=("fake-cli",), detect_app_paths=())
    calls = []

    def probe(name):
        calls.append(name)
        if len(calls) == 1:
            agents.invalidate_agents_connect_cache()
            return "/fake"
        return None

    monkeypatch.setattr(agents.shutil, "which", probe)
    monkeypatch.setattr(agents, "_ORIG_SHUTIL_WHICH", probe)
    agents.invalidate_agents_connect_cache()
    assert agents._probe_host_installed_cached(spec)
    assert not agents._probe_host_installed_cached(spec)
    assert calls == ["fake-cli", "fake-cli"]


def _counts(client, *, force=False):
    response = client.get(OVERVIEW, params={"refresh": force}).raise_for_status().json()
    return {item["id"]: item for item in response["sources"]["items"]}


def test_negative_results_and_transient_read_failures_do_not_poison_sources(local, monkeypatch):
    store, client = local
    _append(store, "plugin", source="demo.feed")
    vault = store.data_dir / "demo"
    (vault / "wiki").mkdir(parents=True)
    locations = iter((None, vault, vault))
    labels = iter((None, {"demo.feed": "Fictional feed"}))
    fields = iter((None, 2))
    scans = iter((None, 7))

    def load(values):
        item = next(values)
        if item is None:
            raise OSError
        return item

    monkeypatch.setattr(connect, "_resolve_vault_root", lambda _: next(locations))
    monkeypatch.setattr(connect, "_count_knowledge_vault_pages_fast", lambda *_: load(scans))
    monkeypatch.setattr(connect, "_count_vault_t1_fields_readonly", lambda _: next(fields))
    monkeypatch.setattr(connect.PluginManager, "source_label_map", lambda _: load(labels))
    first = _counts(client)
    assert first["knowledge_vault"]["count"] == first["vault_t1"]["count"] == 0
    monkeypatch.setattr(connect, "_KV_COUNT_TTL_SEC", 0)
    second = _counts(client)
    assert second["knowledge_vault"]["count"] == 0
    assert second["vault_t1"]["count"] == 2
    assert second["demo.feed"]["label"] == "Fictional feed"
    monkeypatch.setattr(connect, "_KV_COUNT_TTL_SEC", 15)
    assert _counts(client)["knowledge_vault"]["count"] == 7


def test_slow_vault_refresh_cannot_overwrite_newer_manual_refresh(local, monkeypatch):
    store, client = local
    folder = store.data_dir / "vault-example"
    wiki = folder / "wiki"
    section = wiki / "section"
    section.mkdir(parents=True)
    for index in range(25):
        (wiki / f"{index}.md").touch()
    initial = connect._wiki_dir_sig(folder)
    (section / "new.md").touch()
    assert connect._wiki_dir_sig(folder) != initial
    ready, release = threading.Event(), threading.Event()
    workers = []
    foreground = iter((1, 3))

    def count(*_):
        if threading.current_thread().name == "connect-kv-count-refresh":
            workers.append(threading.current_thread())
            ready.set()
            assert release.wait(4)
            return 2
        return next(foreground)

    monkeypatch.setattr(connect, "_resolve_vault_root", lambda _: folder)
    monkeypatch.setattr(connect, "_count_knowledge_vault_pages_fast", count)
    assert _counts(client)["knowledge_vault"]["count"] == 1
    monkeypatch.setattr(connect, "_KV_COUNT_TTL_SEC", 0)
    try:
        assert _counts(client)["knowledge_vault"]["count"] == 1 and ready.wait(2)
        monkeypatch.setattr(connect, "_KV_COUNT_TTL_SEC", 15)
        assert _counts(client, force=True)["knowledge_vault"]["count"] == 3
    finally:
        release.set()
        for worker in workers:
            worker.join(2)
    assert _counts(client)["knowledge_vault"]["count"] == 3


def test_onboarding_read_errors_never_make_an_existing_owner_look_new(local, monkeypatch):
    store, client = local
    _append(store, "prior")
    cards = MarkdownMemoryStore(memory_root_dir(store.data_dir))
    cards.upsert_card(title="Fixture", body="Read the example.", kind="fact", scope="global")

    def broken(*_, **__):
        raise sqlite3.OperationalError("synthetic contention")

    with monkeypatch.context() as m:
        m.setattr(sqlite3, "connect", broken)
        assert client.get(ONBOARDING).status_code == 503
    with monkeypatch.context() as m:

        def transient(*_, **__):
            raise OSError

        m.setattr(MarkdownMemoryStore, "list_cards", transient)
        assert client.get(ONBOARDING).status_code == 503
    summary = client.get(ONBOARDING).raise_for_status().json()["summary"]
    assert summary["active_memories"] == summary["total_events"] == 1


def test_unchanged_markdown_cards_expire_at_local_midnight(local, monkeypatch):
    store, client = local
    cards = MarkdownMemoryStore(memory_root_dir(store.data_dir))
    cards.upsert_card(
        title="One day",
        body="Temporary fact.",
        kind="fact",
        scope="global",
        expires_at=datetime.date.today().isoformat(),
    )

    class Tomorrow(datetime.date):
        @classmethod
        def today(cls):
            return super().today() + datetime.timedelta(days=1)

    class TomorrowClock(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return super().now(tz) + datetime.timedelta(days=1)

    def active():
        a = client.get(ONBOARDING).raise_for_status().json()["summary"]
        b = client.get(PULSE).raise_for_status().json()["recall"]
        return a["active_memories"], b["active_memories"]

    assert active() == (1, 1)
    monkeypatch.setattr(onboarding, "date", Tomorrow)
    monkeypatch.setattr(datetime, "datetime", TomorrowClock)
    assert active() == (0, 0)
