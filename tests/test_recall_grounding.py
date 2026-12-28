"""Cross-interface regressions with independent evidence and real temporary stores."""

from __future__ import annotations

import asyncio
import builtins
import json

import pytest
from fastapi.testclient import TestClient

from context_hub import cli
from context_hub.api import create_app
from context_hub.mcp_server import build_mcp_server, execute_expand, execute_recall
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.md_memory_bridge import (
    expand_markdown_card,
    recall_markdown_memory,
    remember_to_markdown,
    render_markdown_hook_context,
    sync_sqlite_to_markdown_memory,
)
from context_hub.models import now_ms
from context_hub.remote_mcp import build_portable_context_brief
from context_hub.store import HubStore, HubStoreError
from context_hub.tokenizer import fts_match_query, index_tokens
from context_hub.voice_calendar import MemoryDateClaim, date_conflicts, draft_date_conflicts


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    store = HubStore(tmp_path / "hub")
    try:
        yield store
    finally:
        store.close()


def _event(hub, key, text, *, source="ai_chat", project="lumen", **extra):
    kind = {"voice": "voice_memo", "calendar": "calendar_event"}.get(source.partition(".")[0], "chat_turn")
    return hub.ingest_event(
        dict(
            id=f"ev_{key}", source=source, kind=kind, actor="self", project=project,
            t_start=now_ms() - 100_000, content={"text": text, "title": "Evidence"},
            provenance={"connector": "fixture", "source_id": key},
            privacy={"tier": "shareable"}, **extra,
        ),
        write_l0=False, sync_md=False,
    )["event"]["id"]


def _decision(hub, key, statement, *, previous=None, project="lumen", future=False):
    ref = _event(hub, key, "The team agreed to the revision.", project=project)
    return hub.commit_curation_batch(
        dict(curator_agent="local", decisions=[dict(
            project=project, topic="Product label", statement=statement, evidence_ids=[ref],
            valid_at=now_ms() + (3_600_000 if future else -30_000),
            supersedes_decision_id=previous,
        )]), sync_md=False,
    )["committed"]["decisions"][0]


def _markdown(hub):
    ms = MarkdownMemoryStore(hub.data_dir / "memory")
    ms.reindex_toc()
    sync_sqlite_to_markdown_memory(hub)
    return ms


def _mcp(hub, query):
    server = build_mcp_server(hub, profile="compact")
    result = asyncio.run(server.call_tool(
        "recall_memory", {"query": query, "project": "lumen", "max_tokens": 3000},
    ))
    if isinstance(result, tuple):
        return result[1]
    return json.loads("".join(block.text for block in result))


@pytest.mark.parametrize(("profile", "tool", "budget_arg"), [
    ("compact", "recall_memory", "max_tokens"),
    ("lite", "recall", "budget"),
    ("full", "get_context_pack", "max_tokens"),
])
def test_optional_wiki_import_failure_keeps_authorized_evidence(hub, monkeypatch, profile, tool, budget_arg):
    key = _event(hub, "tide", "Tideglass is scheduled for Thursday.")
    server = build_mcp_server(hub, profile=profile)
    original = builtins.__import__

    def missing_helper(name, globals=None, locals=None, fromlist=(), level=0):
        if level == 1 and name == "knowledge_vault":
            raise ImportError("cannot import name 'read_regular_bytes_bounded' from 'context_hub.atomic_io'")
        return original(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", missing_helper)
    args = {"query": "Tideglass", budget_arg: 3000}
    _, result = asyncio.run(server.call_tool(tool, args))
    assert key in {row["id"] for row in result["raw_evidence"]}
    assert "knowledge_vault" not in result
    assert "Thursday" in str(result)
    assert hub.delete_raw(key)["deleted"]
    _, after = asyncio.run(server.call_tool(tool, args))
    assert key not in str(after) and "Thursday" not in str(after)


@pytest.mark.parametrize("migrate_before_revision", [True, False])
@pytest.mark.parametrize(("query", "statement", "expected"), [
    ("录音工具改名后叫什么？", "The voice recorder is now named Soundprint.", "Soundprint"),
    ("Which name was chosen for the browser extension?", "浏览器扩展正式命名为云舟。", "云舟"),
    ("指纹解锁需要授权吗？", "Fingerprint access requires explicit permission.", "permission"),
])
def test_bilingual_topics_use_active_grounded_decisions(hub, query, statement, expected, migrate_before_revision):
    old = _decision(hub, "old", "Voice browser extension formerly named OLD_LABEL. 指纹授权。")
    ms = _markdown(hub) if migrate_before_revision else None
    active = _decision(hub, "new", statement, previous=old)
    _decision(hub, "unrelated", "The podcast directory was renamed ONE_CONCEPT.")
    _decision(hub, "elsewhere", statement + " FOREIGN_LABEL", project="oriole")
    _decision(hub, "future", statement + " FUTURE_LABEL", future=True)
    if ms is None:
        # The SQL-only installation must produce the same choice before migration.
        sql = hub.search_context(query=query, project="lumen", agent=True)
        assert [d["id"] for d in sql["decisions"] if d["status"] == "active"] == [active]
        ms = _markdown(hub)
        assert ms.get_card(old) is None  # Superseded rows are not imported on first sync.
    else:
        sync_sqlite_to_markdown_memory(hub)
        assert ms.get_card(old).rel_path.startswith("archive/")
    # No project-state fallback: the decision must be found by the query itself.
    found = hub.search_context(query=query, project="lumen", agent=True)
    assert [d["id"] for d in found["decisions"]] == [active]
    md = recall_markdown_memory(hub.data_dir, query=query, project="lumen")
    assert [c["id"] for c in md["cards"]] == [active]
    assert md["cards"][0]["evidence_ids"] == ["ev_new"]
    response = _mcp(hub, query)
    payload = json.dumps(response, ensure_ascii=False)
    assert expected in payload
    assert all(name not in payload for name in ("OLD_LABEL", "FOREIGN_LABEL", "FUTURE_LABEL"))
    hub.update_raw_privacy("ev_new", "local_only")
    assert not hub.search_context(query=query, project="lumen", agent=True)["decisions"]
    assert expected not in json.dumps(_mcp(hub, query), ensure_ascii=False)
    assert expected not in json.dumps(
        recall_markdown_memory(hub.data_dir, query=query, project="lumen"), ensure_ascii=False,
    )


def test_translation_cannot_substitute_for_issue_or_project_or_trigger_dedup(hub):
    ms = _markdown(hub)
    ms.upsert_card(title="Audio recorder", body="The tool is called Chime.", kind="fact")
    ms.upsert_card(title="App name", body="Other recommendations", kind="fact")
    ms.upsert_card(title="Audio tools", body="No change", kind="fact", tags=["name"])
    query = "录音应用正式名称"
    assert not ms.search(query)
    assert len(recall_markdown_memory(hub.data_dir, query=query)["cards"]) == 1
    assert not recall_markdown_memory(hub.data_dir, query="RM-721 " + query)["cards"]
    _decision(hub, "record", "Audio application is now named Chime.")
    assert not hub.search_context("RM-721 " + query, agent=True)["decisions"]


def test_scoped_hook_and_remote_brief_do_not_inject_other_focus_or_private_profiles(hub):
    hub.upsert_user_profile({
        "dynamic_focus": [
            {"project": "oriole", "text": "ForeignFocus\nMoreForeignDetails"},
            {"project": "lumen", "text": "VisibleFocus"},
        ],
    })
    ms = _markdown(hub)
    ms.upsert_project_readme(project="oriole", display_name="HiddenProject", summary="ForeignSummary")
    ms.upsert_project_readme(project="lumen", display_name="Lumen", summary="Design review")
    for payload in (
        _mcp(hub, "focus"), recall_markdown_memory(hub.data_dir, project="lumen"),
        build_portable_context_brief(hub.data_dir, project="lumen", store=hub),
        render_markdown_hook_context(hub.data_dir, project="lumen"),
    ):
        text = json.dumps(payload)
        assert "VisibleFocus" in text
        assert all(s not in text for s in ("ForeignFocus", "MoreForeignDetails", "HiddenProject", "ForeignSummary"))
    path = ms.root / "user/profile.md"
    path.write_text("---\nprivacy_tier: local_only\n---\n# Profile\n- PrivateTrait")
    assert "ForeignFocus" not in render_markdown_hook_context(hub.data_dir)
    assert "PrivateTrait" not in json.dumps(build_portable_context_brief(hub.data_dir, store=hub))
    assert "PrivateTrait" not in json.dumps(_mcp(hub, "profile"))


def test_same_day_mirror_expiry_is_checked_without_resync(hub, monkeypatch):
    ref = _event(hub, "log", "Short-lived advice.")
    deadline = now_ms() + 30_000
    memory = hub.save_manual_memory(
        dict(title="Expiring instruction", body="Temporarily pause indexing.", kind="workflow",
             expires_at=deadline, evidence_ids=[ref]), sync_md=False,
    )
    ms = _markdown(hub)
    ms.reindex_toc()
    assert [card.id for card in ms.list_cards()] == [memory["id"]]
    monkeypatch.setattr("context_hub.md_memory.now_ms", lambda: deadline)
    monkeypatch.setattr("context_hub.md_memory_bridge.now_ms", lambda: deadline)
    assert not ms.list_cards()
    assert "Temporarily pause" not in ms.render_memory_toc()
    assert "Temporarily pause" not in render_markdown_hook_context(hub.data_dir)
    with pytest.raises(HubStoreError):
        expand_markdown_card(hub, memory["id"])


@pytest.mark.parametrize(("query", "noun"), [
    ("normalizer", "normalization"), ("tokenisers", "tokenisation"), ("optimizers", "optimization"),
])
def test_english_derivations_recall_in_both_directions(hub, query, noun):
    ms = _markdown(hub)
    for title in [query, noun, "unrelated organization"]:
        ms.upsert_card(title=title, body="Data processing guide.", kind="fact")
    for prompt in [query, noun]:
        cards = recall_markdown_memory(hub.data_dir, query=prompt)["cards"]
        assert {c["title"] for c in cards} == {query, noun}


@pytest.mark.parametrize("word", ["enterprise", "promise", "sunrise", "surprise", "resize"])
def test_full_english_prefix_survives_ambiguous_word_endings(word):
    assert fts_match_query(word) == f'"{word}"*'
    assert index_tokens(word) == word


def test_search_respects_live_file_edits_and_withdrawal_after_migration(hub):
    ref = _event(hub, "edit", "The shipping team agreed on a new route.")
    saved = hub.save_manual_memory(
        dict(title="Routing", body="Send parcels via Holborn.", project="lumen", kind="workflow", evidence_ids=[ref]),
        sync_md=False,
    )
    assert hub.search_context("Holborn", project="lumen")["memories"][0]["id"] == saved["id"]
    ms = _markdown(hub)
    path = ms.root / ms.get_card(saved["id"]).rel_path
    path.write_text(path.read_text().replace("Holborn", "Rainham"))
    content = path.read_bytes()
    assert not hub.search_context("Holborn", project="lumen")["memories"]
    assert hub.search_context("Rainham", project="lumen")["memories"][0]["id"] == saved["id"]
    assert "Rainham" in json.dumps(_mcp(hub, "Rainham"))
    assert path.read_bytes() == content
    ms.retract_card(saved["id"])
    for query in ("Holborn", "Rainham"):
        assert not hub.search_context(query, project="lumen")["memories"]
        assert not hub.get_context_pack(query=query, project="lumen")["memories"]
        assert query not in json.dumps(_mcp(hub, "Routing"))


def test_file_search_excludes_unavailable_evidence_and_future_claims(hub):
    ms = _markdown(hub)
    ref = _event(hub, "harbor", "The survey is complete.")
    now = now_ms()
    cases = {
        "review": {"status": "needs_review"}, "missing": {"evidence_ids": ["ev_unknown"]},
        "scheduled": {"valid_at_ms": now + 300_000}, "expired": {"expires_at_ms": now - 1},
        "outside": {"project": "oriole"},
    }
    for label, options in cases.items():
        ms.upsert_card(
            title=f"Breakwater {label}", body=f"BLOCK_{label}", kind="decision",
            **({"project": "lumen", "evidence_ids": [ref]} | options),
        )
    current = ms.upsert_card(
        title="Breakwater", body="Use dark granite.", kind="decision",
        project="lumen", evidence_ids=[ref], valid_at_ms=now - 10_000,
    )
    found = hub.search_context("Breakwater", project="lumen", agent=True)
    assert [d["id"] for d in found["decisions"]] == [current.id]
    assert not hub.search_context("Breakwater", project="lumen", since_ms=now)["decisions"]
    assert not hub.search_context("Breakwater", project="lumen", until_ms=now - 20_000)["decisions"]
    for payload in (
        found, _mcp(hub, "Breakwater"), hub.get_context_pack(query="Breakwater", project="lumen"),
        recall_markdown_memory(hub.data_dir, query="Breakwater", project="lumen"),
    ):
        text = json.dumps(payload)
        assert "dark granite" in text
        assert "BLOCK_" not in text


def test_pack_withholds_archived_decision_evidence_unless_still_cited(hub):
    ms = _markdown(hub)
    ref = _event(hub, "signal", "Azimuth beacon must clear the dock.")

    def raw_ids():
        return {item["id"] for item in hub.get_context_pack(query="Azimuth beacon")["raw_evidence"]}

    assert ref in raw_ids()
    old = ms.upsert_card(
        title="Harbor", body="Close the west entrance.", kind="decision", project="lumen", evidence_ids=[ref],
    )
    ms.retract_card(old.id)
    assert ref not in raw_ids()
    ms.upsert_card(
        title="Safety", body="Request a tugboat.", kind="decision", project="lumen", evidence_ids=[ref],
    )
    assert ref in raw_ids()


@pytest.mark.parametrize("authority", ["assistant_suggested", "observed", "future"])
def test_sql_agent_reads_hide_unconfirmed_or_future_decisions_before_and_after_sync(hub, authority):
    ref = _event(hub, "proposal", "The team discussed the Azimuth beacon.")
    pending = hub.commit_curation_batch({
        "curator_agent": "owner", "decisions": [{
            "topic": "Product", "statement": "The voice application is named BLOCKED_PROPOSAL.",
            "project": "lumen", "authority": "user_confirmed" if authority == "future" else authority,
            "valid_at": now_ms() + (180_000 if authority == "future" else -1000), "evidence_ids": [ref],
        }],
    }, sync_md=False)["committed"]["decisions"][0]
    assert hub.expand(pending, agent=False)["record"]["id"] == pending
    assert hub.list_decisions(agent=False)[0]["id"] == pending
    current = _decision(hub, "approved", "The voice application is named Pebble.")
    for migrate in (False, True):
        if migrate:
            _markdown(hub)
        assert [d["id"] for d in hub.list_decisions(agent=True)] == [current]
        assert [d["id"] for d in hub.get_project_state("lumen")["active_decisions"]] == [current]
        assert hub.expand(current, kind="decision")["record"]["statement"].endswith("Pebble.")
        for query in ("voice application named", "录音应用改名"):
            items = hub.search_context(query, project="lumen", agent=True)
            assert [d["id"] for d in items["decisions"]] == [current]
            assert "BLOCKED_PROPOSAL" not in json.dumps(hub.get_context_pack(query=query, project="lumen"))
        raw = hub.get_context_pack(query="Azimuth beacon")["raw_evidence"]
        assert ref not in {item["id"] for item in raw}
        with pytest.raises(HubStoreError):
            execute_expand(hub, item_id=pending, kind="decision")


@pytest.mark.parametrize("kind", ["memory", "decision"])
def test_removed_file_never_reopens_retired_database_row_by_id(hub, kind):
    if kind == "decision":
        key = _decision(hub, "original", "No diesel vehicles in the passenger lane.")
    else:
        ref = _event(hub, "original", "The terminal is closed.")
        key = hub.save_manual_memory(
            dict(title="Transit", body="Redirect buses to the east gate.", kind="workflow", evidence_ids=[ref]),
            sync_md=False,
        )["id"]
    ms = _markdown(hub)
    path = ms.root / ms.get_card(key).rel_path
    assert hub.expand(key, kind=kind)["record"]["id"] == key
    path.unlink()
    for explicit in (kind, "auto"):
        with pytest.raises(HubStoreError):
            hub.expand(key, kind=explicit, agent=True)
        with pytest.raises(HubStoreError):
            execute_expand(hub, item_id=key, kind=explicit)


@pytest.mark.parametrize("file_backed", [False, True])
def test_supersession_link_tracks_live_evidence_visibility(hub, file_backed):
    if file_backed:
        _markdown(hub)
    old = _decision(hub, "initial", "Use cast iron.")
    current = _decision(hub, "replacement", "Use stainless steel.", previous=old)
    assert execute_expand(hub, item_id=old)["record"]["superseded_by"] == current
    with hub._tx(True) as conn:
        conn.execute("UPDATE raw_events SET valid_until=? WHERE id='ev_replacement'", (now_ms() - 1,))
    for payload in (execute_expand(hub, item_id=old), hub.expand(old, kind="decision")):
        assert payload["record"]["superseded_by"] is None
        assert current not in json.dumps(payload)
    with pytest.raises(HubStoreError):
        hub.expand(current, kind="decision", agent=True)


_WHEN = "2028-04-17 09:45 UTC"
_PLAN = f"Exhibition rehearsal on {_WHEN}. Prepare the exhibits and confirm the lighting."


def test_one_cited_calendar_supplies_a_workflow_date_across_fresh_sessions(hub, capsys):
    refs = [
        _event(hub, "memo", "Bring the exhibits.", source="voice"),
        _event(hub, "schedule", f"Exhibition rehearsal: {_WHEN}", source="calendar.local"),
        _event(hub, "checklist", "Confirm lighting.", source="browser_markdown"),
        _event(hub, "request", "Review the exhibition plan."),
    ]
    memory = dict(
        kind="workflow", title="Practical checklist", body=_PLAN, project="lumen", evidence_ids=refs,
    )
    with hub._tx(False) as conn:
        assert draft_date_conflicts(conn, {"memories": [memory]}, set(refs)) == (set(), set())
    hub.commit_curation_batch(dict(curator_agent="local", memories=[memory]), sync_md=False)
    sql = execute_recall(hub, query="exhibition rehearsal", project="lumen", max_tokens=3000)
    assert set(sql["memories"][0]["evidence_ids"]) == set(refs)
    _markdown(hub)
    assert cli.main([
        "--data-dir", str(hub.data_dir), "recall", "exhibition rehearsal",
        "--project", "lumen", "--budget", "3000", "--json",
    ]) == 0
    cli_data = json.loads(capsys.readouterr().out)
    assert _PLAN in json.dumps(cli_data)
    assert _PLAN in json.dumps(_mcp(hub, "exhibition rehearsal"))
    # Simulate passive L0 expiry without refreshing mirrors or changing L3 metadata.
    with hub._tx(True) as conn:
        conn.execute("UPDATE raw_events SET valid_until=? WHERE id=?", (now_ms() - 1, refs[1]))
    assert _PLAN not in json.dumps(_mcp(hub, "exhibition rehearsal"))
    assert _PLAN not in json.dumps(recall_markdown_memory(hub.data_dir, query="exhibition rehearsal"))


@pytest.mark.parametrize("variant", [
    "wrong_project", "wrong_target", "unknown_target", "global_scope", "commitment", "time_zone",
    "uncited", "different_subject", "split", "ambiguous", "tentative", "declined", "expired",
    "restricted", "future_source", "conflicting_voice", "relative", "other_source", "all_day", "cancelled",
])
def test_no_cross_claim_date_laundering(hub, variant):
    extra = {
        "wrong_project": {"project": "oriole"}, "tentative": {"context": {"state": "tentative"}},
        "declined": {"context": {"self_rsvp_status": "declined"}},
        "expired": {"valid_until": now_ms() - 1}, "future_source": {"t_observed": now_ms() + 60_000},
        "all_day": {"context": {"is_all_day": True}},
    }.get(variant, {})
    schedule = {
        "time_zone": "Exhibition rehearsal: 2028-04-17 09:45 GMT+4",
        "different_subject": f"Dental cleaning: {_WHEN}",
        "split": "Exhibition rehearsal on 2028-04-17",
        "ambiguous": f"Exhibition at {_WHEN} or 2028-04-18 09:45 UTC",
        "cancelled": f"Cancelled exhibition rehearsal: {_WHEN}",
    }.get(variant, f"Exhibition rehearsal: {_WHEN}")
    voice = _event(
        hub, "voice", "Rehearse tomorrow." if variant == "conflicting_voice" else "Prepare the exhibits.",
        source="voice",
    )
    event = _event(
        hub, "schedule", schedule, source="notes" if variant == "other_source" else "calendar", **extra,
    )
    if variant == "restricted":
        hub.update_raw_privacy(event, "local_only")
    refs = [voice] if variant == "uncited" else [voice, event]
    if variant == "split":
        refs.append(_event(hub, "time", "Exhibition rehearsal: 09:45 UTC", source="calendar"))
    subject = MemoryDateClaim(
        refs, "Plan", _PLAN + (" Tomorrow" if variant == "relative" else ""),
        "commitment" if variant == "commitment" else "workflow",
        {"wrong_target": "oriole", "unknown_target": None}.get(variant, "lumen"),
        "global" if variant == "global_scope" else "project",
    )
    # A second memory in the same batch explicitly cites the missing calendar.
    other_voice = _event(hub, "other_memo", "Confirm lighting.", source="voice")
    good = _event(hub, "other_event", f"Exhibition rehearsal: {_WHEN}", source="calendar")
    independent = MemoryDateClaim([other_voice, good], "Checklist", _PLAN, "workflow", "lumen")
    with hub._tx(False) as conn:
        assert date_conflicts(conn, [subject, independent]) == {voice}
        # Untyped claims and decisions keep the existing recording-only check.
        assert date_conflicts(conn, [([other_voice, good], "Decision", _PLAN)]) == {other_voice}


def test_restricted_external_cards_never_escape_via_agent_reads(hub, capsys):
    ms = _markdown(hub)
    folder = ms.root / "user"
    folder.mkdir(exist_ok=True)
    cases = {
        "private": "privacy_tier: local_only", "invalid": "privacy_tier: unsupported",
        "future": 'as_of: "2099-01-01"', "expired": 'expires_at: "2000-01-01"',
        "manifest": "privacy_tier: shareable",
    }
    for key, header in cases.items():
        (folder / f"{key}.md").write_text(f"---\n{header}\n---\n# Audio name\nBLOCK_{key}")
    (folder / "plain.md").write_text("# Audio name\nPLAIN_ALLOWED")
    files = {path: path.read_bytes() for path in folder.glob("*.md")}
    ms.reindex_toc()
    manifest = ms.load_manifest()
    manifest["entries"]["user/manifest.md"]["privacy_tier"] = "local_only"
    ms.manifest_path.write_text(json.dumps(manifest))
    query = "录音工具改名"
    assert cli.main(["--data-dir", str(hub.data_dir), "recall", query, "--json"]) == 0
    payloads = [
        capsys.readouterr().out, json.dumps(_mcp(hub, query)),
        json.dumps(recall_markdown_memory(hub.data_dir, query=query)), ms.render_memory_toc(),
        render_markdown_hook_context(hub.data_dir),
    ]
    app = create_app(hub.data_dir)
    with TestClient(app) as client:
        response = client.get("/api/v2/memories", headers={"Authorization": f"Bearer {app.state.agent_token}"})
        assert response.status_code == 200
        payloads.append(response.text)
    for body in payloads:
        assert "PLAIN_ALLOWED" in body
        assert "BLOCK_" not in body
    for key in cases:
        with pytest.raises(HubStoreError):
            expand_markdown_card(hub, f"user/{key}.md")
    with pytest.raises(HubStoreError):
        remember_to_markdown(
            hub, title="Replacement", body="Changed", source_quote="Owner annotation",
            replace_memory_id="user/private.md", dry_run=True,
        )
    assert files == {path: path.read_bytes() for path in folder.glob("*.md")}
