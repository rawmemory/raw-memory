"""Brief membership can expire without a write. A partial search index is not evidence of absence."""

from contextlib import closing

import pytest

from context_hub import context_brief as brief
from context_hub import relations
from context_hub.models import now_ms
from context_hub.store import HubStore, HubStoreError


@pytest.fixture
def hub(tmp_path):
    with closing(HubStore(tmp_path)) as store:
        yield store


def add(store, key, text, at, *, chat=True, until=None, tier="shareable"):
    store.ingest_event({
        "id": f"ev_{key}", "source": "ai_chat" if chat else "notes.manual",
        "kind": "chat_turn" if chat else "note", "project": "paper-kites",
        "actor": "self", "t_start": at, "valid_until": until,
        "privacy": {"tier": tier},
        "context": {"session_id": key, "role": "user", "origin": "user"} if chat else {},
        "content": {"title": text[:48], "text": text},
        "provenance": {"connector": "fixture", "source_id": key},
    })


def test_pinned_decision_rechecks_its_other_evidence_on_each_page(hub, monkeypatch):
    at = now_ms()
    monkeypatch.setattr(brief, "now_ms", lambda: at)
    add(hub, "first", "The earlier note", at - 8000, chat=False, until=at + 2000)
    add(hub, "last", "Later observation. " * 300, at - 5000, chat=False)
    hub.commit_curation_batch({"curator_agent": "owner", "decisions": [{
        "project": "paper-kites", "topic": "paper", "statement": "Consider both drafts",
        "authority": "user_confirmed", "valid_at": at - 500,
        "evidence_ids": ["ev_first", "ev_last"],
    }]}, sync_md=False)
    pin, = brief.build_brief(hub, max_tokens=2000)["items"]
    assert pin["type"] == "decision" and pin["id"] == "ev_last"
    page = brief.read_citation(hub, pin["id"], pin["stamp"])
    assert page["next_offset"] == 4000
    # Same DB, same version, but the unpinned supporting note just expired.
    at += 2000
    with pytest.raises(HubStoreError, match="Brief changed"):
        brief.read_citation(hub, pin["id"], pin["stamp"], offset=page["next_offset"])


def test_pinned_request_leaves_the_lookback_before_cache_expiry(hub, monkeypatch):
    at = now_ms()
    monkeypatch.setattr(brief, "now_ms", lambda: at)
    add(hub, "ask", "FERN-32 帮我安排布展。", at - 15 * 60_000)
    pin, = brief.build_brief(hub, minutes=15, max_tokens=2000)["items"]
    at += 1
    with pytest.raises(HubStoreError, match="Brief changed"):
        brief.read_citation(hub, pin["id"], pin["stamp"], minutes=15)


@pytest.mark.parametrize("stale_mapping", [False, True])
def test_unindexed_private_cancellation_still_suppresses_an_indexed_ask(hub, stale_mapping):
    at = now_ms()
    add(hub, "ask", "FERN-32 帮我安排布展。", at - 9000)
    pin, = brief.build_brief(hub, max_tokens=2000)["items"]
    # An old or partially repaired index can retain a rowid after losing the actual text.
    prefix = "Earlier conversation. " * 300 if stale_mapping else ""
    add(hub, "stop", prefix + "FERN-32 不用帮我安排。", at - 2000, tier="local_only")
    with hub._tx(True) as conn:
        conn.execute("DELETE FROM raw_fts WHERE raw_id='ev_stop'")
        if not stale_mapping:
            conn.execute("DELETE FROM raw_fts_rowids WHERE raw_id='ev_stop'")
    assert not brief.build_brief(hub, max_tokens=2000)["items"]
    with pytest.raises(HubStoreError, match="Brief changed"):
        brief.read_citation(hub, pin["id"], pin["stamp"])


def test_absent_release_state_does_not_preserve_expired_relations(hub):
    at = now_ms()
    hub.ingest_event({
        "id": "ev_job", "source": "dev.jobs", "kind": "deployment",
        "actor": "self", "project": "paper-kites", "privacy": {"tier": "shareable"},
        "t_start": at - 80_000, "t_end": at - 70_000,
        "valid_until": at + 60_000, "t_observed": at + 72_000,
        "context": {"work_item_key": "FERN-76"},
        "content": {"title": "FERN-76 shipment", "text": "FERN-76 conversion"},
        "provenance": {"connector": "fixture", "source_id": "job"},
    })
    with hub._tx(True) as conn:
        count = "SELECT count(*) FROM relation_entities WHERE event_id='ev_job'"
        assert conn.execute(count).fetchone()[0] > 0
        assert relations.prune_expired_relations(conn, at_ms=at)["raw_events_pruned"] == 0
        pruned = relations.prune_expired_relations(conn, at_ms=at + 74_000)
        assert pruned["raw_events_pruned"] == 1
        assert conn.execute(count).fetchone()[0] == 0
        assert conn.execute("SELECT deleted FROM raw_events WHERE id='ev_job'").fetchone()[0] == 0
