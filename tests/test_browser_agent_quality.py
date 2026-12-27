"""Default Agent discovery ignores empty browser visits without changing L0."""

from __future__ import annotations

import json

import pytest

from context_hub.models import now_ms
from context_hub.store import HubStore, HubStoreError


def visit(n, title="请稍候…", *, text=None, ms=0, tier="shareable", episode="stream"):
    url = f"https://tealfixture.example.org/posts/{n}"
    start = now_ms() - 120_000 + 100 * n
    return {
        "source": "browser", "kind": "page_visit", "actor": "self", "episode_id": episode,
        "t_start": start, "t_end": start + ms, "project": "tidal",
        "context": {"capture_method": "history", "engine": "chromium", "profile_ref": "sample",
                    "page_ref": f"test-{n}", "visit_id": n, "dwell_ms": ms,
                    "duration_source": "visit_duration" if ms else "unknown",
                    "content_source": "metadata_only" if text is None else "public_refetch"},
        "content": {"title": title, "url": url, "url_norm": url,
                    "text": title + "\n" + url if text is None else text},
        "privacy": {"tier": tier},
        "provenance": {"connector": "read-for-agent/chromium", "source_id": f"visit-{n}", "locator": url},
    }


@pytest.fixture
def hub(tmp_path):
    store = HubStore(tmp_path)
    try:
        yield store
    finally:
        store.close()


def test_waiting_is_neither_context_nor_an_episode_but_raw_evidence_survives(hub):
    hub.ingest_batch([visit(1), visit(2, ms=60), visit(3, ms=14_000)])
    saved = list(hub.raw_log.iter_events())
    assert len(saved) == len(hub.list_raw()) == 3
    assert not hub.list_raw(agent=True)
    for query in ("请稍候", "tealfixture", "today"):
        for scope in (None, ["browser"]):
            found = hub.search_context(query, sources=scope, use_semantic=False, agent=True)
            assert not found["raw_matches"] and not found["episodes"]
        pack = hub.get_context_pack(query=query, agent=True, record_usage=False)
        assert not pack["raw_evidence"] and not pack["episodes"]
    assert not hub.what_was_i_doing(agent=True)["episodes"]
    assert not hub.get_project_state("tidal", agent=True)["recent_episodes"]
    assert len(hub.list_raw(sources=["browser"], agent=True)) == 3
    episode = hub.get_episode("stream", agent=True)
    assert len(episode["events"]) == len(hub.list_raw(episode_id="stream", agent=True)) == 3
    assert hub.get_raw(episode["event_ids"][0], agent=True)["title"] == "请稍候…"
    assert saved == list(hub.raw_log.iter_events())


def test_only_search_recalls_real_title_without_body(hub):
    title = "Loading states explained"
    hub.ingest_batch([visit(1, "Loading..."), visit(2, title), visit(3, "Redirecting…")])
    assert not hub.list_raw(agent=True)
    assert not hub.what_was_i_doing(agent=True)["episodes"]
    result = hub.search_context("Loading", sources=["browser"], agent=True, use_semantic=False)
    assert [r["title"] for r in result["raw_matches"]] == [title]
    assert hub.get_episode("stream", agent=True)["event_count"] == 3
    assert len(hub.list_raw(agent=False)) == 3


def test_mixed_episode_replaces_auto_title_and_respects_all_members_privacy(hub):
    hub.ingest_batch([visit(1), visit(2, "Reading notes", text="A short note about tides"), visit(3, "Loading")])
    first, = hub.what_was_i_doing(agent=True)["episodes"]
    assert first["title"] == "Reading notes" and first["event_count"] == 1
    assert first["event_ids"] == [hub.list_raw(agent=True)[0]["id"]]
    assert hub.get_episode("stream", agent=True)["event_count"] == 3
    # Simulate an old episode containing a now-private, silent member.
    with hub._tx(True) as db:
        db.execute("UPDATE raw_events SET privacy_tier='local_only' WHERE source_id='visit-1'")
    assert not hub.what_was_i_doing(agent=True)["episodes"]
    with pytest.raises(HubStoreError):
        hub.get_episode("stream", agent=True)
    assert len(hub.list_raw(sources=["browser"], agent=True)) == 2


def test_discovery_filters_before_pagination_and_preserves_other_sources(hub):
    note = visit(1, "Loading", episode="memo")
    note.update(source="notes.demo", kind="note", content={"title": "Loading", "text": "Loading"},
                provenance={"connector": "fixture", "source_id": "memo"})
    hub.ingest_batch([note, visit(2, "Just a moment", text="A real article survived loading", episode="body"),
                      *[visit(i, "Loading", episode=f"waiting-{i}") for i in range(3, 20)]])
    assert [row["episode_id"] for row in hub.list_raw(agent=True, limit=1)] == ["body"]
    assert [row["episode_id"] for row in hub.list_raw(agent=True, limit=1, offset=1)] == ["memo"]
    assert [ep["id"] for ep in hub.list_episodes(agent=True, limit=1, offset=1)] == ["memo"]
    assert hub.search_context("article", agent=True, use_semantic=False)["raw_matches"][0]["episode_id"] == "body"
    assert "memo" in json.dumps(hub.search_context("Loading", agent=True, use_semantic=False))


def test_highly_repeated_placeholders_cannot_starve_fts(hub):
    with hub.batch_write():
        for i in range(210):
            hub.ingest_event(visit(i, "Loading"), write_l0=False, sync_md=False)
        hub.ingest_event(visit(211, "Reading notes", text="Loading " + "article " * 100),
                         write_l0=False, sync_md=False)
    result = hub.search_context("Loading", limit=1, agent=True, use_semantic=False)
    assert [row["title"] for row in result["raw_matches"]] == ["Reading notes"]


def test_keyword_results_prioritize_body_and_do_not_repeat_synthetic_metadata(hub):
    hub.ingest_batch([visit(1, "Loading...", text="Coastline " + "evidence " * 40, episode="full"),
                      visit(2, "Coastline", episode="hint")])
    results = hub.search_context("Coastline", agent=True, use_semantic=False)["raw_matches"]
    assert [r["episode_id"] for r in results] == ["full", "hint"]
    assert not results[0]["title"] and "Coastline" in results[0]["snippet"]
    assert results[1]["content_quality"] == "title_only" and not results[1]["snippet"]
    assert hub.get_raw(results[1]["id"], agent=True)["content"]["text"].startswith("Coastline\n")


def test_expired_snapshot_cannot_promote_an_empty_episode_or_raw_hit(hub):
    expired = visit(1, "Old article", text="Expired sample body")
    expired["context"]["valid_until"] = expired["t_start"]
    hub.ingest_batch([expired, visit(2)])
    assert not hub.what_was_i_doing(agent=True)["episodes"]
    assert not hub.list_raw(agent=True)
    assert not hub.search_context("Expired", agent=True, use_semantic=False)["raw_matches"]
    owner = {e["context"]["visit_id"]: e for e in hub.list_raw(sources=["browser"])}
    assert set(owner) == {1, 2}
    old_id = owner[1]["id"]
    assert hub.get_raw_content(old_id)["text"] == "Expired sample body"
    # Explicit history can include placeholder pages, but cannot extend an expired lease.
    visible = hub.list_raw(sources=["browser"], agent=True)
    assert [e["id"] for e in visible] == [owner[2]["id"]]
    assert visible[0]["title"] == "请稍候…"
    assert old_id not in str(visible) and "Expired sample body" not in str(visible)
    assert not hub.list_raw(sources=["browser"], q="Expired", agent=True)
    for read in (hub.get_raw, hub.get_raw_content):
        with pytest.raises(HubStoreError):
            read(old_id, agent=True)
    hub.ingest_event(visit(3, "Active article", text="Current sample", episode="fresh"))
    episode, = hub.what_was_i_doing(agent=True)["episodes"]
    assert episode["title"] == "Active article" and episode["event_count"] == 1


@pytest.mark.parametrize(("title", "expected"), [("请稍候...", 0), ("Guide", 1), ("", 0), ("文" * 300, 1)])
def test_long_url_stub_is_not_a_tiered_article(hub, title, expected):
    from context_hub.blob_store import INLINE_BODY_LIMIT
    from context_hub.browser_discovery import signal
    from context_hub.browser_quality import preview

    event = visit(1, title[:240])
    url = "https://reading.example.org/" + "section/" * (INLINE_BODY_LIMIT // 8) + "article"
    event["content"].update(url=url, url_norm=url, text=title + "\n" + url)
    event["provenance"]["locator"] = url
    event["context"] = {}
    hub.ingest_event(event)
    with hub.read_snapshot() as db:
        stored = json.loads(db.execute("SELECT event_json FROM raw_events").fetchone()[0])
    content = stored["content"]
    assert content["body_blob_sha256"]
    assert signal(stored) == expected
    assert not preview("page_visit", {}, content)[1]
    assert not hub.list_raw(agent=True)


def test_empty_excerpt_metadata_is_not_an_article():
    from context_hub.browser_discovery import signal

    event = {"kind": "page_read", "content": {"title": "Loading", "text": "", "excerpts": [{}, {"text": " "}]}}
    assert signal(event) == 0
    event["content"]["excerpts"].append({"text": "Selected evidence"})
    assert signal(event) == 2
