"""File-backed Atlas, direct provenance and channel badges share one owner boundary."""

from contextlib import closing

import pytest
from test_file_historical_backfill import cards
from test_memory_reverse_provenance_api import _ingest_event
from test_workbench_markdown_lifecycle import _deny_legacy, _upgraded
from test_workbench_markdown_upgrade import CONFIRM, _confirm, _legacy, _open, _preview, _snapshot

from context_eval.workbench_memory_atlas import fetch_derived_artifact_counts
from context_hub import memory_layout
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.models import now_ms
from context_hub.store import HubStore

ATLAS = "/api/memory/atlas"
GRAPH = "/api/memory/graph"
PROV = "/api/memory/provenance/"
CHANNEL = "/api/channels/"


def _get(client, path, status=200, **params):
    response = client.get(path, params=params)
    assert response.status_code == status, (path, response.text)
    if path.startswith("/api/memory/") and status == 200:
        assert response.headers["cache-control"] == "no-store"
    for forbidden in ("RETIRED", "SYNTHETIC-PRIVATE", "mem_private", "mem_review", "dec_old", "dec_gone"):
        assert forbidden not in response.text
    return response.json()


def test_atlas_cutover_disables_stale_l3_but_retains_live_direct_citations(tmp_path, monkeypatch):
    ids, _, ms = _upgraded(tmp_path)
    path = ms.root / ms.get_card("mem_owner").rel_path
    path.write_text(path.read_text().replace("第一条人工修改", "外部直接修订"))
    added = ms.upsert_card(
        title="File-only note", body="Current file rules", kind="preference", evidence_ids=[ids[0], ids[3]],
    )
    before, initial = _snapshot(tmp_path), cards(ms)
    with _open(tmp_path) as client, monkeypatch.context() as patch:
        denied = _deny_legacy(patch)
        data = _get(client, ATLAS, include_inactive=True)
        assert data["markdown_authority"] and data["active_only"]
        assert data["pagination"]["total"] == 4
        assert data["user_profile"]["static_traits"] == ["偏好明确反馈"]
        assert data["project_profiles"]["alpha"]["summary"] == "合成项目"
        assert {row["body"] for row in data["memories"]} == {"外部直接修订", "同名卡片的不同内容", "Current file rules"}
        assert data["decisions"][0]["statement"] == "SYNTHETIC-active"
        assert data["facets"]["by_source"] == {"notes.manual": 4}
        assert data["facets"]["by_project"] == {"alpha": 3, "global": 1}
        scoped = _get(client, ATLAS, project="alpha", kind="memory", source="notes.manual", q="直接修订")
        assert scoped["pagination"]["total"] == 1 and scoped["memories"][0]["id"] == "mem_owner"
        assert set(scoped["evidence_index"]) == {ids[0]}
        assert _get(client, ATLAS, source="browser")["pagination"]["total"] == 0
        for i in range(4):
            one = _get(client, ATLAS, limit=1, offset=i)
            assert one["pagination"]["has_more"] == (i < 3)
            assert set(one["evidence_index"]) == set((one["memories"] + one["decisions"])[0]["evidence_ids"])
        graph = _get(client, GRAPH, include_entities=True, include_l1_links=True, include_dismissed=True)
        assert graph["stats"]["artifacts"] == 4 and graph["stats"]["raw_events"] == 3
        assert len(graph["edges"]) == 5
        assert {e["edge_kind"] for e in graph["edges"]} == {"grounded_by"}
        bounded = _get(client, GRAPH, mode="ego", focus_id=ids[0], max_nodes=2)
        assert len(bounded["nodes"]) == 2 and bounded["truncated"]
        assert bounded["edges"][0]["src"] == ids[0]
        one = _get(client, GRAPH, mode="ego", focus_id=added.id, max_nodes=1)
        assert one["nodes"][0]["id"] == added.id and not one["edges"]
        proof = _get(client, PROV + added.id, evidence_limit=1)
        assert proof["evidence_truncated"] and proof["evidence_total"] == 2
        assert len(proof["evidence_groups"][0]["events"]) == 1
        assert {s["id"] for s in proof["shared_artifacts"]} == {"mem_owner", "dec_active"}
        decision = _get(client, PROV + "dec_active", target_kind="decision")
        assert decision["target"]["statement"] == "SYNTHETIC-active"
        assert decision["evidence_groups"][0]["events"][0]["body_preview"] == "SYNTHETIC-EVIDENCE-3"
        reverse = _get(client, PROV + ids[3], target_kind="raw")
        assert reverse["derived_count"] == 2
        assert reverse["derived_memories"][0]["id"] == added.id
        assert reverse["derived_decisions"][0]["id"] == "dec_active"
        assert _get(client, ATLAS, privacy="local_only")["pagination"]["total"] == 0
        assert _get(client, GRAPH, privacy="local_only")["nodes"] == []
        _get(client, PROV + "dec_active", 404, target_kind="decision", privacy="local_only")
        _get(client, PROV + "mem_review", 404)
        _get(client, GRAPH, 404, mode="ego", focus_id="dec_old")
        _get(client, "/api/memory/profile-review", 409, kind="self", key="self")
        _get(client, "/api/memory/proposal-review", 409, key="mem_review")
        assert client.post("/api/memory/mem_owner/wake").status_code == 409
        assert not denied
    assert _snapshot(tmp_path) == before and cards(ms) == initial


def test_live_client_sees_file_retractions_and_never_restores_retired_sql(tmp_path, monkeypatch):
    ids, _ = _legacy(tmp_path)
    before = _snapshot(tmp_path)
    with _open(tmp_path) as client:
        assert "第一条人工修改" in client.get(ATLAS).text
        assert client.post(CONFIRM, json=_confirm(_preview(client))).status_code == 200
        assert _get(client, ATLAS)["pagination"]["total"] == 3
        with closing(HubStore(tmp_path)) as store:
            store.delete_memory("mem_owner")
            store.retract_decision("dec_active")
        with monkeypatch.context() as patch:
            attempts = _deny_legacy(patch)
            for route in (ATLAS, GRAPH):
                result = _get(client, route, include_inactive=True, include_superseded=True, include_dismissed=True)
                assert "mem_owner" not in str(result) and "dec_active" not in str(result)
            for mid, kind, raw in (("mem_owner", "memory", ids[0]), ("dec_active", "decision", ids[3])):
                _get(client, PROV + mid, 404, target_kind=kind)
                _get(client, GRAPH, 404, mode="ego", focus_id=mid)
                assert _get(client, PROV + raw, target_kind="raw")["derived_count"] == 0
                assert client.post(f"/api/memory/{mid}/wake?rollback=true").status_code == 409
            assert not attempts
    assert before == _snapshot(tmp_path)


@pytest.mark.parametrize("condition", ["privacy_tier='local_only'", "deleted=1", "valid_until=1", "source='vault.test'"])
def test_passive_withdrawal_of_one_source_hides_the_whole_card(tmp_path, monkeypatch, condition):
    ids, _, ms = _upgraded(tmp_path)
    mixed = ms.upsert_card(title="Mixed", body="Mixed permissions", evidence_ids=ids[:2])
    with _open(tmp_path) as client, closing(HubStore(tmp_path)) as store:
        assert _get(client, PROV + mixed.id)["evidence_total"] == 2
        with store._tx(True) as conn:
            conn.execute(f"UPDATE raw_events SET {condition} WHERE id=?", (ids[1],))
        attempts = _deny_legacy(monkeypatch)
        for url in (ATLAS, GRAPH):
            result = _get(client, url, privacy="all", include_inactive=True)
            assert "mem_second" not in str(result) and mixed.id not in str(result)
            assert ids[1] not in str(result)
        _get(client, PROV + mixed.id, 404)
        _get(client, PROV + ids[1], 404, target_kind="raw")
        assert _get(client, PROV + ids[0], target_kind="raw")["derived_count"] == 1
        with store._tx(False) as conn:
            for kwargs in ({}, {"store": store}):
                assert fetch_derived_artifact_counts(conn, ids, **kwargs)[ids[0]]["derived_count"] == 1
        assert not attempts


def test_all_five_channel_badges_follow_the_live_markdown_links(tmp_path, monkeypatch):
    _legacy(tmp_path)
    with closing(HubStore(tmp_path)) as store:
        def event(source, kind, **ctx):
            return _ingest_event(
                store, source=source, kind=kind, source_id=f"synthetic-{source}", t_start=now_ms() - 12000,
                title="Channel example", text=f"Synthetic {source} sample for Atlas.", context=ctx,
            )["id"]

        chat = event("ai_chat", "turn", session_id="chat_atlas", provider="codex", turn_index=0, role="user")
        room = event("im.demo", "message", session_id="room_atlas", session_name="Atlas Room")
        page = event("browser", "page", domain="atlas.example.org", browser="chrome")
        old = store.save_manual_memory({
            "title": "Legacy cross-channel note", "body": "Collect sample details.", "kind": "fact",
            "evidence_ids": [chat, room, page],
        }, sync_md=False)

    with _open(tmp_path) as client:
        def check_badges(expected):
            for url, key, rid in [
                ("source/browser/events", "items", page), ("browser/recent", "items", page),
                ("ai_chat/session/chat_atlas/turns", "turns", chat),
                ("chat/session/room_atlas/messages?source=im.demo", "items", room),
                (f"source/event/{chat}/full", None, chat),
            ]:
                response = client.get(CHANNEL + url)
                assert response.status_code == 200, (url, response.text)
                data = response.json()
                row = next(r for r in data[key] if r["id"] == rid) if key else data
                assert row["derived_count"] == expected, (url, row)
                assert row["derived_memory_count"] == expected and row["derived_decision_count"] == 0

        check_badges(1)
        assert client.post(CONFIRM, json=_confirm(_preview(client))).status_code == 200
        check_badges(1)
        before = _snapshot(tmp_path)
        with closing(HubStore(tmp_path)) as store:
            store.delete_memory(old["id"])
        with monkeypatch.context() as patch:
            attempted = _deny_legacy(patch)
            check_badges(0)
            ms = MarkdownMemoryStore(tmp_path / "memory")
            ms.upsert_card(title="New file", body="Fresh sample", evidence_ids=[chat, room, page])
            check_badges(1)
            assert not attempted
        assert _snapshot(tmp_path) == before


def test_offline_library_refuses_l3_and_keeps_raw_view_without_old_counts(tmp_path, monkeypatch):
    ids, _, ms = _upgraded(tmp_path)
    with _open(tmp_path) as client:
        assert _get(client, ATLAS)["pagination"]["total"] == 3
        offline = tmp_path / "offline"
        ms.root.rename(offline)
        with monkeypatch.context() as patch:
            patch.setattr(HubStore, "markdown_authority", property(lambda store: True))
            patch.setattr(memory_layout, "markdown_memory_unavailable", lambda root: True)
            attempts = _deny_legacy(patch)
            for path in (ATLAS, GRAPH, PROV + "mem_owner", PROV + ids[0] + "?target_kind=raw"):
                _get(client, path, 409)
            raw = _get(client, CHANNEL + "source/event/" + ids[0] + "/full")
            assert raw["derived_count"] == 0
            assert not attempts
        assert not ms.root.exists()
        offline.rename(ms.root)
        assert _get(client, ATLAS)["pagination"]["total"] == 3


def test_reconnect_cannot_restore_a_card_when_raw_was_deleted_offline(tmp_path, monkeypatch):
    ids, _, ms = _upgraded(tmp_path)
    with _open(tmp_path) as client:
        assert _get(client, PROV + "mem_owner")["target"]["id"] == "mem_owner"
        detached = tmp_path / "disconnected"
        ms.root.rename(detached)
        removed = client.delete("/api/v2/events/" + ids[0])
        assert removed.status_code == 200 and removed.json()["deleted"]
        assert not ms.root.exists()
        detached.rename(ms.root)
        # Exercise the same client before any restart or explicit reconciliation.
        denied = _deny_legacy(monkeypatch)
        pending = memory_layout.markdown_withdrawal_pending(tmp_path)
        for uri in (ATLAS, GRAPH):
            response = str(_get(client, uri, 409 if pending else 200, include_inactive=True))
            assert "mem_owner" not in response and "第一条人工修改" not in response
            assert ("mem_second" in response) is not pending
        _get(client, PROV + "mem_owner", 409 if pending else 404)
        _get(client, PROV + ids[0], 409 if pending else 404, target_kind="raw")
        assert not denied


def test_pending_scrub_blocks_even_unrelated_reverse_links(tmp_path, monkeypatch):
    ids, _, _ = _upgraded(tmp_path)
    with _open(tmp_path) as client, closing(HubStore(tmp_path)) as store:
        monkeypatch.setattr(memory_layout, "markdown_withdrawal_pending", lambda root: True)
        attempts = _deny_legacy(monkeypatch)
        _get(client, ATLAS, 409)
        _get(client, PROV + ids[0], 409, target_kind="raw")
        with store._tx(False) as conn:
            assert fetch_derived_artifact_counts(conn, ids, store=store) == {}
            assert fetch_derived_artifact_counts(conn, ids) == {}
        assert not attempts


def test_channel_counts_read_only_citing_files_and_recheck_editor_changes(tmp_path, monkeypatch):
    ids, _, ms = _upgraded(tmp_path)
    path = ms.root / ms.get_card("mem_owner").rel_path
    with closing(HubStore(tmp_path)) as store, store._tx(False) as conn:
        def unrelated_scan(*args, **kwargs):
            raise AssertionError("A channel badge opened unrelated Markdown notes")

        monkeypatch.setattr(MarkdownMemoryStore, "_scan_all_cards", unrelated_scan)
        assert fetch_derived_artifact_counts(conn, ids[:1], store=store)[ids[0]]["derived_count"] == 1
        path.write_text(path.read_text().replace("status: active", "status: retracted"))
        assert fetch_derived_artifact_counts(conn, ids[:1], store=store) == {}


def test_duplicate_active_manifest_ids_block_both_citations_even_on_single_event_pages(tmp_path, monkeypatch):
    ids, _, ms = _upgraded(tmp_path)
    other = ms.get_card("mem_second")
    path = ms.root / other.rel_path
    path.write_text(path.read_text().replace("mem_second", "mem_owner", 1))
    manifest = ms.load_manifest()
    manifest["entries"][other.rel_path]["id"] = "mem_owner"
    ms._save_manifest(manifest)
    with _open(tmp_path) as client, closing(HubStore(tmp_path)) as store:
        denied = _deny_legacy(monkeypatch)
        assert not _get(client, ATLAS)["memories"]
        assert _get(client, GRAPH)["stats"]["memories"] == 0
        _get(client, PROV + "mem_owner", 404)
        # Badge and reverse queries must detect the other identity without reading its body.
        def unrelated_scan(*args, **kwargs):
            raise AssertionError("An event lookup scanned unrelated Markdown notes")

        monkeypatch.setattr(MarkdownMemoryStore, "_scan_all_cards", unrelated_scan)
        for rid in ids[:2]:
            assert _get(client, PROV + rid, target_kind="raw")["derived_count"] == 0
            assert _get(client, CHANNEL + "source/event/" + rid + "/full")["derived_count"] == 0
            with store._tx(False) as conn:
                assert fetch_derived_artifact_counts(conn, [rid]) == {}
                assert fetch_derived_artifact_counts(conn, [rid], store=store) == {}
        assert not denied


def test_edited_card_id_cannot_claim_another_manifest_identity(tmp_path):
    ids, _, ms = _upgraded(tmp_path)
    path = ms.root / ms.get_card("mem_second").rel_path
    path.write_text(path.read_text().replace("mem_second", "mem_owner", 1))
    with _open(tmp_path) as client:
        memories = _get(client, ATLAS)["memories"]
        assert [(m["id"], m["body"]) for m in memories] == [("mem_owner", "第一条人工修改")]
        assert _get(client, PROV + "mem_owner")["target"]["evidence_ids"] == ids[:1]
        _get(client, PROV + "mem_second", 404)
        assert _get(client, PROV + ids[0], target_kind="raw")["derived_count"] == 1
        assert _get(client, PROV + ids[1], target_kind="raw")["derived_count"] == 0


def test_archived_index_entry_does_not_displace_a_live_card_or_an_independent_file(tmp_path):
    ids, _, ms = _upgraded(tmp_path)
    manifest = ms.load_manifest()
    manifest["entries"]["archive/older.md"] = {"id": "mem_owner", "status": "archived", "evidence_ids": ids[:1]}
    ms._save_manifest(manifest)
    (ms.root / "user" / "external.md").write_text("# External note\n\nIndependent file")
    with _open(tmp_path) as client:
        memories = _get(client, ATLAS)["memories"]
        assert any(m["id"] == "mem_owner" for m in memories)
        assert any("Independent file" in m["body"] for m in memories)
        assert _get(client, PROV + ids[0], target_kind="raw")["derived_count"] == 1


def test_malformed_evidence_list_cannot_turn_a_cited_card_into_an_uncited_card(tmp_path):
    ids, _, ms = _upgraded(tmp_path)
    rel = ms.get_card("mem_owner").rel_path
    with _open(tmp_path) as client, closing(HubStore(tmp_path)) as store:
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET privacy_tier='local_only' WHERE id=?", (ids[0],))
        _get(client, PROV + "mem_owner", 404)
        manifest = ms.load_manifest()
        manifest["entries"][rel]["evidence_ids"] = [{"id": ids[0]}]
        ms._save_manifest(manifest)
        _get(client, ATLAS, 409)
        _get(client, PROV + "mem_owner", 409)
        with store._tx(False) as conn:
            assert fetch_derived_artifact_counts(conn, ids[:1], store=store) == {}


@pytest.mark.parametrize("bare", [True, False])
def test_channel_counts_discard_legacy_numbers_when_cutover_overlaps_the_last_query(tmp_path, bare):
    ids, _ = _legacy(tmp_path)
    stage = tmp_path / "prepared"
    MarkdownMemoryStore(stage).upsert_card(title="New library", body="No previous citations.")
    with closing(HubStore(tmp_path)) as store, store._tx(False) as conn:
        assert not store.markdown_authority
        assert fetch_derived_artifact_counts(conn, ids)[ids[0]]["derived_count"] == 1

        def publish(sql):
            if "FROM decision_evidence de" in sql and stage.exists():
                stage.rename(tmp_path / "memory")

        conn.set_trace_callback(publish)
        result = fetch_derived_artifact_counts(conn, ids, store=None if bare else store)
        conn.set_trace_callback(None)
        assert store.markdown_authority
        assert result == {}
        assert fetch_derived_artifact_counts(conn, ids) == {}


def test_redaction_search_does_not_probe_hidden_text_or_scheduled_cards(tmp_path):
    ids, _, ms = _upgraded(tmp_path)
    card = ms.upsert_card(title="Safe title", body="Example contact", evidence_ids=ids[:1])
    # An editor outside Workbench can introduce personal details after the guarded write.
    path = ms.root / card.rel_path
    path.write_text(path.read_text().replace("Example contact", "Contact atlasfixture@example.org"))
    future = ms.upsert_card(title="Scheduled", body="Only next year", valid_at_ms=now_ms() + 86400_000)
    with _open(tmp_path) as client:
        assert _get(client, ATLAS, q="atlasfixture")["pagination"]["total"] == 1
        assert _get(client, ATLAS, q="atlasfixture", redact_preview=True)["pagination"]["total"] == 0
        assert "atlasfixture" not in str(_get(client, PROV + card.id, redact_preview=True))
        assert "atlasfixture" not in str(_get(client, PROV + ids[0], target_kind="raw", redact_preview=True))
        assert future.id not in str(_get(client, ATLAS, include_inactive=True))
        assert future.id not in str(_get(client, GRAPH, include_superseded=True))
        _get(client, PROV + future.id, 404)


def test_overlapping_publication_aborts_a_stale_view(tmp_path, monkeypatch):
    from context_eval import workbench_md_atlas

    _, _, ms = _upgraded(tmp_path)
    original = workbench_md_atlas.MarkdownAtlas.atlas

    def withdraw_during_render(self, *args):
        response = original(self, *args)
        assert "mem_owner" in str(response)
        with closing(HubStore(tmp_path)) as store:
            store.delete_memory("mem_owner")
        return response

    with _open(tmp_path) as client:
        with monkeypatch.context() as patch:
            patch.setattr(workbench_md_atlas.MarkdownAtlas, "atlas", withdraw_during_render)
            _get(client, ATLAS, 409)
        assert "mem_owner" not in str(_get(client, ATLAS))
        ms.manifest_path.write_text("malformed")
        before = set(ms.root.rglob("*"))
        _get(client, ATLAS, 409)
        assert before == set(ms.root.rglob("*"))
