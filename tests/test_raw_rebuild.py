"""L0 replay must not turn authoritative evidence and owner edits into disposable indexes."""

import json
import sqlite3

import pytest

from context_hub.evidence_visibility import link_scope_sql
from context_hub.store import HubStore, HubStoreError
from context_hub.voice_quality import RECORDING_TRANSPORTS

START = 1_780_000_000_000


@pytest.fixture(params=[True, False], ids=["memory", "wal"])
def hub(tmp_path, request):
    store = HubStore(tmp_path, in_memory=request.param)
    try:
        yield store
    finally:
        store.close()


def note(key, text):
    return dict(
        id=key, source="notes.fixture", kind="note", t_start=START,
        episode_id=f"ep_{key}", content={"text": text}, privacy={"tier": "shareable"},
        provenance={"connector": "fixture", "source_id": key},
    )


def curate(hub):
    hub.ingest_event(note("ev_a", "Superseded text"))
    hub.ingest_event(note("ev_a", "Orchard blueprint"))
    hub.ingest_event(note("ev_b", "Orchard supplies"))
    hub.commit_curation_batch(
        dict(
            curator_agent="fixture",
            episodes=[dict(episode_id="ep_ev_a", title="Garden", summary="Plan",
                           evidence_ids=["ev_a", "ev_b"])],
            decisions=[dict(project="garden", topic="Layout", statement="Use rows",
                            evidence_ids=["ev_a"])],
            memories=[dict(title="Supplies", body="Pick up seeds", evidence_ids=["ev_b"])],
            links=[dict(src_id="ev_a", dst_id="ev_b", relation="explains", evidence="Review")],
        ),
        sync_md=False,
    )


def snapshot(hub):
    with hub._tx() as conn:
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        return {
            table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            for table in (
                "raw_events", "episode_events", "episodes", "links", "memories", "memory_evidence",
                "decisions", "decision_evidence", "voice_capture_aliases", "voice_review_retries",
            )
        }


def hits(hub, query):
    return {r["id"] for r in hub.list_raw(q=query, agent=True)}


def test_rebuild_keeps_curated_edges_across_logged_revisions_and_repairs_fts(hub):
    curate(hub)
    before = snapshot(hub)
    assert len(before["episode_events"]) == 3
    assert len(before["memory_evidence"]) == len(before["decision_evidence"]) == 1
    assert len(before["links"]) == 1
    assert before["links"][0][-2] == "curator:fixture"
    with hub._tx(True) as conn:
        conn.execute("DELETE FROM raw_fts")
    assert not hits(hub, "orchard")
    for _ in range(2):
        assert hub.rebuild_from_l0()["replayed_raw_events"] == 3
        assert snapshot(hub) == before
        assert hits(hub, "orchard") == {"ev_a", "ev_b"}
        assert not hits(hub, "superseded")
        assert len(hub.list_memories(agent=True)) == len(hub.list_decisions(agent=True)) == 1


@pytest.mark.parametrize("upgrade", [False, True])
def test_overlapping_voice_aliases_and_owner_corrections_survive(hub, upgrade):
    def recording(device, score):
        return dict(
            id=f"ev_{device}", source="voice", kind="transcript_segment",
            t_start=START, t_end=START + 60_000,
            context={"source_device": device, "snr_db": score},
            content={"text": f"Machine transcript {device}"}, privacy={"tier": "shareable"},
            provenance={"connector": RECORDING_TRANSPORTS[0], "source_id": device},
        )

    hub.ingest_event(note("ev_extra", "Orchard reference"))
    first = hub.ingest_event(recording("iphone", 10))
    second = hub.ingest_event(recording("apple_watch", 20 if upgrade else 0))
    assert second["status"] == ("updated" if upgrade else "existing")
    assert second["event"]["id"] == "ev_iphone"
    alias = "iphone" if upgrade else "apple_watch"
    if upgrade:
        hub.verify_voice_transcript("ev_iphone", verified_text="Corrected transcript")
    else:
        with hub._tx(True) as conn:
            conn.execute("INSERT INTO voice_review_retries(raw_id, episode_id) VALUES (?, ?)",
                         ("ev_iphone", first["episode_id"]))
    before = snapshot(hub)
    assert before["voice_capture_aliases"] == [(alias, "ev_iphone")]
    hub.rebuild_from_l0()
    assert snapshot(hub) == before
    assert hits(hub, "orchard") == {"ev_extra"}
    assert hits(hub, "corrected" if upgrade else "machine") == {"ev_iphone"}
    assert hub.delete_raw_by_source("voice", RECORDING_TRANSPORTS[1], alias)["deleted"]
    hub.rebuild_from_l0()
    assert not hits(hub, "transcript")
    assert snapshot(hub)["voice_capture_aliases"] == before["voice_capture_aliases"]


def test_replay_restores_missing_raw_and_obeys_tombstones_and_sqlite_privacy(hub):
    hub.ingest_event(note("ev_private", "Orchard confidential"))
    hub.update_raw_privacy("ev_private", "local_only")
    hub.ingest_event(note("ev_revoked", "Orchard withdrawn"))
    hub.raw_log.record_tombstone("ev_revoked", START + 1)
    for text in ("Earlier version", "Orchard recovered"):
        hub.raw_log.append({**note("ev_import", text), "t_end": START, "t_observed": START + 2})
    before = {p: p.read_bytes() for p in hub.raw_log.root.rglob("*.jsonl")}
    for _ in range(2):
        hub.rebuild_from_l0()
        assert hits(hub, "orchard") == {"ev_import"}
        assert not hits(hub, "earlier")
        assert hub.get_raw("ev_private")["privacy"]["tier"] == "local_only"
        with pytest.raises(HubStoreError):
            hub.get_raw("ev_revoked")
    assert {p: p.read_bytes() for p in hub.raw_log.root.rglob("*.jsonl")} == before


@pytest.mark.parametrize("failure", ["exception", "fk"])
def test_rebuild_rolls_back_partial_reindex_and_keeps_prior_search(hub, monkeypatch, failure):
    curate(hub)
    before = snapshot(hub)
    original = hub._insert_raw_fts_rows

    def inject(conn, *args, **kwargs):
        original(conn, *args, **kwargs)
        if failure == "exception":
            raise RuntimeError("injected failure")
        conn.execute("PRAGMA defer_foreign_keys=ON")
        conn.execute("INSERT OR IGNORE INTO voice_capture_aliases VALUES ('bad', 'missing')")

    monkeypatch.setattr(hub, "_insert_raw_fts_rows", inject)
    with pytest.raises(RuntimeError if failure == "exception" else sqlite3.IntegrityError):
        hub.rebuild_from_l0()
    assert snapshot(hub) == before
    assert hits(hub, "orchard") == {"ev_a", "ev_b"}
    assert len(hub.list_memories(agent=True)) == len(hub.list_decisions(agent=True)) == 1


@pytest.mark.parametrize("tombstone", [False, True])
def test_replay_fails_closed_on_partial_jsonl(hub, tombstone):
    curate(hub)
    before = snapshot(hub)
    path = hub.raw_log.tombstones_path if tombstone else next(hub.raw_log.root.rglob("*.jsonl"))
    with path.open("a") as fh:
        fh.write(json.dumps({"id": "ev_a"})[:-1])
    with pytest.raises(ValueError, match="jsonl"):
        hub.rebuild_from_l0()
    assert snapshot(hub) == before
    assert hits(hub, "orchard") == {"ev_a", "ev_b"}


def test_regenerated_clipboard_links_match_the_live_result_with_legacy_fts(hub, monkeypatch):
    """An old untracked index and a fresh rowid index must select the same sources."""
    phrase = "autumn constellation guidebook"
    for n in range(14):
        if n == 4:
            # This ID lies between candidate rowids, outside their time window.
            late = note("ev_interleaved", phrase)
            late.update(source="browser", kind="page_read", device_id="fixture", t_start=START + 86400000)
            hub.ingest_event(late)
        event = note(f"ev_read_{n}", f"prefix {phrase} {n}")
        event.update(
            source="browser",
            kind="page_read",
            device_id="fixture",
            t_start=START - (86400000 if n == 0 else 3000 - n),
            privacy={"tier": "local_only" if n == 1 else "shareable"},
        )
        hub.ingest_event(event)
    hub.delete_raw("ev_read_2")
    with hub._tx(True) as db:
        db.execute("DELETE FROM raw_fts_rowids")
    clipboard = note("ev_clip", phrase)
    clipboard.update(source="clipboard", kind="copy", device_id="fixture")
    hub.ingest_event(clipboard)

    def targets(*, visible=False):
        with hub.read_snapshot() as conn:
            scope = " AND " + link_scope_sql() if visible else ""
            return {
                row[0]
                for row in conn.execute(
                    "SELECT dst_id FROM links WHERE src_id='ev_clip' AND relation='copy_of'" + scope
                )
            }

    expected = targets()
    # The local owner graph can have a private endpoint. Outgoing views cannot.
    assert expected == {f"ev_read_{i}" for i in (1, *range(3, 10))}
    assert targets(visible=True) == expected - {"ev_read_1"}
    extra = note("ev_added", "appeared in the archive, absent from index")
    hub.raw_log.append(extra)
    scans = []
    link = hub._run_deterministic_linker

    def counted(conn, event, *args, **kw):
        scans.append((event["id"], kw.get("fresh_fts", False)))
        return link(conn, event, *args, **kw)

    monkeypatch.setattr(hub, "_run_deterministic_linker", counted)
    for attempt in range(2):
        scans.clear()
        result = hub.rebuild_from_l0()
        assert result["restored_raw_events"] == (1 if attempt == 0 else 0)
        assert targets() == expected
        assert targets(visible=True) == expected - {"ev_read_1"}
        assert len(scans) == len(set(scans)) == result["indexed_raw_events"]
        assert all(fresh for _, fresh in scans)
