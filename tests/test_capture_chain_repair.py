"""Selective FTS repair on synthetic local databases only."""
from __future__ import annotations

import json
from contextlib import closing

import pytest

from context_collectors import capture_chain as chain
from context_collectors import capture_chain_repair as fix
from context_hub.store import HubStore

AT = 1_700_000_000_000
OPTS = dict(source="notes.manual", connector="example", since_ms=AT, through_ms=AT + 100)
TEXT = ("reading a meadow " * 620) + "RiverSaffron"


@pytest.fixture()
def hub(tmp_path):
    with closing(HubStore(tmp_path / "hub")) as store:
        yield store


def add(hub, n=1, text=TEXT, at=AT, connector="example", tier="shareable", **kw):
    return hub.ingest_event({
        "id": f"ev_test_{n}", "source": "notes.manual", "kind": "note", "actor": "self",
        "t_start": at, "privacy": {"tier": tier}, "content": {"text": text, "title": "Canary"},
        "anchors": ["topic:zeta", "topic:alpha", "feature:sample"],
        "provenance": {"connector": connector, "source_id": f"entry-{n}"}, **kw,
    })["event"]["id"]


def run(hub, token=None, **kw):
    report = fix.repair(hub.data_dir, **{**OPTS, **kw}, confirm=token)
    assert not any(k in json.dumps(report) for k in (str(hub.data_dir), "ev_test", "Canary", "RiverSaffron"))
    return report


def corrupt(hub):
    with hub._tx(True) as db:
        for table in chain._FTS:
            db.execute(f"UPDATE {table} SET tokens='wrong'")


def snapshot(hub):
    with hub._tx(False) as db:
        return {
            name: list(map(tuple, db.execute(f"SELECT rowid,* FROM {name} ORDER BY rowid")))
            for name in ("raw_events", "raw_fts_rowids", "raw_fts", "raw_chunks_fts")
        }


@pytest.mark.parametrize("breakage", [
    "DELETE FROM raw_fts",
    "DELETE FROM raw_chunks_fts",
    "UPDATE raw_chunks_fts SET chunk_offset=13",
    "UPDATE raw_fts SET tokens='wrong'",
    "DELETE FROM raw_fts_rowids",
    "INSERT INTO raw_fts(raw_id,tokens) SELECT raw_id,tokens FROM raw_fts",
    "INSERT INTO raw_chunks_fts SELECT * FROM raw_chunks_fts",
    "INSERT INTO raw_fts(raw_id,tokens) SELECT raw_id,tokens FROM raw_fts;"
    "INSERT INTO raw_fts_rowids SELECT id,'raw_fts',last_insert_rowid() FROM raw_events",
])
def test_exact_plan_idempotency_and_recall(hub, breakage):
    key = add(hub)
    with hub._tx(True) as db:
        for sql in breakage.split(";"):
            db.execute(sql)
    before = snapshot(hub)
    raw_before = {p: p.read_bytes() for p in hub.data_dir.rglob("*.jsonl")}
    plan = run(hub)
    assert plan["status"] == "preview" and plan["eligible"] == 1
    assert plan == run(hub)
    assert snapshot(hub) == before
    token = plan["confirmation"]
    assert run(hub, token) == {"status": "repaired", "repaired": 1}
    assert run(hub) == {"status": "clean", "eligible": 0}
    assert run(hub, token)["status"] == "stale_plan"
    assert before["raw_events"] == snapshot(hub)["raw_events"]
    assert {p: p.read_bytes() for p in hub.data_dir.rglob("*.jsonl")} == raw_before
    assert chain.report(hub.data_dir, **OPTS)["status"] == "observed_match"
    assert key in str(hub.search_context("RiverSaffron", agent=True)["raw_matches"])
    assert key in str(hub.list_raw(q="RiverSaffron"))
    with hub._tx(False) as db:
        for table in chain._FTS:
            assert db.execute(f"SELECT raw_id FROM {table} WHERE {table} MATCH 'RiverSaffron'").fetchall()
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    hub.delete_raw(key)
    assert not hub.list_raw(q="RiverSaffron", agent=True)


def test_mixed_scope_isolation_and_unrelated_recycled_mapping(hub):
    eligible = add(hub, 1)
    other = add(hub, 2, connector="sibling")
    add(hub, 3, at=AT-1)
    add(hub, 4, tier="local_only")
    add(hub, 5, context={"valid_until": AT+100})
    add(hub, 6)
    revoked = add(hub, 7)
    hub.delete_raw(revoked)
    corrupt(hub)
    with hub._tx(True) as db:
        db.execute("UPDATE raw_events SET title='changed' WHERE id='ev_test_6'")
        rowid = db.execute("SELECT rowid FROM raw_fts WHERE raw_id=?", (other,)).fetchone()[0]
        db.execute("INSERT INTO raw_fts_rowids VALUES (?,'raw_fts',?)", (eligible, rowid))
    before = snapshot(hub)
    plan = run(hub)
    assert plan["eligible"] == 1
    assert run(hub, plan["confirmation"])["repaired"] == 1
    after = snapshot(hub)
    assert before["raw_events"] == after["raw_events"]
    for table in [*chain._FTS, "raw_fts_rowids"]:
        assert [r for r in before[table] if r[1] != eligible] == [r for r in after[table] if r[1] != eligible]
    assert run(hub)["status"] == "review"


@pytest.mark.parametrize("change", ["selector", "raw", "body", "receipt", "revoked", "private", "pause"])
def test_revalidate_before_apply(hub, change):
    rid = add(hub)
    corrupt(hub)
    token = run(hub)["confirmation"]
    args = {}
    if change == "selector":
        args["since_ms"] = AT - 1
    elif change == "raw":
        with hub._tx(True) as db:
            db.execute("UPDATE raw_events SET revision=revision+1")
    elif change == "body":
        next((hub.data_dir / "blobs").rglob("*.txt")).write_text("not the same")
    elif change == "receipt":
        with hub._tx(True) as db:
            db.execute("DELETE FROM raw_fts_rowids")
    elif change == "revoked":
        hub.delete_raw(rid)
    elif change == "private":
        hub.update_raw_privacy(rid, "local_only")
    else:
        (hub.data_dir / "privacy_pause.json").write_text('{"paused":true}')
    before = snapshot(hub)
    assert run(hub, token, **args)["status"] in {"disabled_or_paused", "stale_plan"}
    assert before == snapshot(hub)


@pytest.mark.parametrize("failure", ["verification", "ledger", "insert"])
def test_rollback_entire_batch_on_interruption(hub, monkeypatch, failure):
    add(hub)
    add(hub, 2)
    corrupt(hub)
    before = snapshot(hub)
    token = run(hub)["confirmation"]
    original = HubStore._insert_raw_fts_rows

    def inject(self, db, rid, docs, chunks):
        original(self, db, rid, docs, chunks)
        if rid == "ev_test_2":
            if failure == "verification":
                db.execute("UPDATE raw_fts SET tokens='broken' WHERE raw_id=?", (rid,))
            elif failure == "ledger":
                hub.raw_log.record_privacy_override(rid, "local_only", AT + 500)
            else:
                raise OSError("synthetic")

    monkeypatch.setattr(HubStore, "_insert_raw_fts_rows", inject)
    assert run(hub, token)["status"] in {"repair_failed", "archive_changed"}
    assert before == snapshot(hub)


@pytest.mark.parametrize("text", ["short text", TEXT])
def test_project_reassignment_keeps_canonical_terms(hub, text):
    add(hub, text=text, project="pastfolder")
    (hub.data_dir / "project_aliases.json").write_text(json.dumps({"aliases": {"pastfolder": "freshfolder"}}))
    assert hub.reconcile_projects(curation_only=True)["raw_events_updated"] == 1
    assert chain.report(hub.data_dir, **OPTS)["status"] == "observed_match"


def test_legacy_dedup_keeps_canonical_header_order(hub):
    add(hub, project="sample")
    with hub._tx(True) as db:
        db.execute("INSERT INTO raw_fts(raw_id,tokens) SELECT raw_id,tokens FROM raw_fts")
    assert hub.dedup_legacy_raw_fts_incremental()["collapsed_events"] == 1
    assert run(hub)["status"] == "clean"


def test_permission_bound_plugin_plan(tmp_path, hub):
    import sys

    from context_eval.plugin_manager import PluginManager

    source, pid = "sample.notes", "rawmemory-connector-sample"
    scope = dict(source=source, connector=pid)
    pm = PluginManager(hub.data_dir)
    folder = tmp_path / "sample"
    folder.mkdir()
    (folder / "manifest.json").write_text(json.dumps({
        "schema_version": 2, "id": pid, "name": "Sample", "version": "0.1.0",
        "source_namespace": source, "default_privacy": "shareable",
        "actions": [{"id": "sync", "label": "Sync", "command": [sys.executable, "-c", "pass"]}],
    }))
    pm.install_from_local_dir(folder)
    pm.set_enabled(pid, True)
    hub.ingest_event({
        "source": source, "kind": "note", "actor": "self", "t_start": AT,
        "content": {"text": TEXT}, "provenance": {"source_id": "entry", "connector": pid},
        "privacy": {"tier": "shareable", "device_bound": True},
    })
    corrupt(hub)
    token = run(hub, **scope)["confirmation"]
    pm.set_enabled(pid, False)
    assert run(hub, token, **scope)["status"] == "disabled_or_paused"
    pm.set_enabled(pid, True)
    assert run(hub, run(hub, **scope)["confirmation"], **scope)["repaired"] == 1


def test_corrupt_tracker_trigger_cannot_change_evidence(hub):
    add(hub)
    corrupt(hub)
    with hub._tx(True) as db:
        db.execute("""CREATE TRIGGER untrusted AFTER DELETE ON raw_fts_rowids BEGIN
                        UPDATE raw_events SET title='other'; END""")
    before = snapshot(hub)
    token = run(hub)["confirmation"]
    assert run(hub, token)["status"] == "repair_failed"
    assert snapshot(hub) == before
