"""Check project identity through the store, MCP supplements and file-only CLI."""

import json
import shutil

import pytest

from context_hub import cli
from context_hub.knowledge_vault import KnowledgeVaultManager
from context_hub.mcp_server import _json_tokens, execute_recall
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.models import ProjectProfileIn, RawEventIn, now_ms
from context_hub.store import HubStore


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    store = HubStore(tmp_path / "library", initialize_memory=True)
    try:
        yield store
    finally:
        store.close()


def _ingest(hub, key, title, project, *, pin=False, body="A sample arrived."):
    content = {"title": title, "text": body}
    context = {}
    provenance = {"connector": "fixture", "source_id": key}
    if pin:
        url = f"https://example.invalid/{key}"
        content.update(url=url, url_norm=url)
        context = dict(
            capture_method="mv3", engine="chromium", visit_id=key, page_ref=key, capture_seq=1,
            action_source="extension_command", content_source="dom",
        )
        provenance.update(connector="browser-mv3", source_id=f"mv3:{key}#pin-1", locator=url)
    return hub.ingest_event(RawEventIn(
        id="ev_" + key, t_start=now_ms() - 60_000, actor="self", project=project,
        source="browser" if pin else "notes.obsidian", kind="page_pin" if pin else "note",
        content=content, context=context, provenance=provenance, privacy={"tier": "shareable"},
    ))["event"]["id"]


def test_neighbour_cannot_reserve_space_or_return_after_withdrawal(hub):
    for name, project in (("Atlas One", "outer"), ("Atlas", "inner")):
        ev = _ingest(hub, project, f"{name} / review", project)
        _ingest(hub, project + "pin", f"{name} / samples", project, pin=True)
        hub.save_manual_memory(dict(
            title=f"{name} / decision", scope="project", project=project,
            body=f"The {project} sample was approved.", evidence_ids=[ev],
        ))

    query = "Atlas status?"
    for budget in (600, 1000, 4000):
        result = execute_recall(hub, query=query, max_tokens=budget)
        assert _json_tokens(result) <= budget
        assert "Atlas One" not in str(result) and "outer" not in str(result)
        assert [c["title"] for c in result["markdown_memory"]["cards"]] == ["Atlas / decision"]
        assert "ev_inner" in {r["id"] for r in result["raw_evidence"]}
        if budget >= 1000:
            assert [r["evidence_id"] for r in result["browser_context"]] == ["ev_innerpin"]

    # A keyword or explicit project selection must not inherit the inferred target.
    all_hits = execute_recall(hub, query="atlas", max_tokens=4000)
    assert {r["project"] for r in all_hits["browser_context"]} == {"inner", "outer"}
    for scope in ("auto", "project"):
        scoped = execute_recall(hub, query=query, scope=scope, project="outer", max_tokens=4000)
        assert [c["project"] for c in scoped["markdown_memory"]["cards"]] == ["outer"]
        assert [r["project"] for r in scoped["browser_context"]] == ["outer"]

    for key in ("ev_inner", "ev_innerpin"):
        assert hub.delete_raw(key)["deleted"]
    after = execute_recall(hub, query=query, max_tokens=4000)
    assert not after["raw_evidence"]
    assert not after.get("memories") and not after.get("markdown_memory", {}).get("cards")
    assert not after.get("browser_context")
    assert "outer" not in str(after) and "inner" not in str(after)


@pytest.mark.parametrize("name,other,query", [
    ("Atlas", "Atlas One", "Atlas status?"),
    ("Atlas One", "Atlas", "Atlas One status?"),
    ("白帆计划", "白帆计划分部", "白帆计划近况"),
    ("Cobalt Valley", "Cobalt Venture", "Cobalt Valley status?"),
])
def test_handwritten_card_can_answer_without_raw_records(hub, name, other, query):
    ms = MarkdownMemoryStore(hub.data_dir / "memory")
    for label, project in ((other, "outer"), (name, "inner")):
        ms.upsert_card(title=f"{label} / sample", body=f"Checked {project} sample.", project=project)
    for pack in (hub.get_context_pack(query=query), execute_recall(hub, query=query)):
        assert not pack["raw_evidence"]
        assert "inner" in str(pack) and "outer" not in str(pack)


def test_body_mentions_survive_but_explicit_neighbours_do_not(hub, tmp_path):
    ms = MarkdownMemoryStore(hub.data_dir / "memory")
    for name, project in (("VioletPier", "inner"), ("VioletPierPro", "outer")):
        ms.upsert_card(title=f"{name} / release", body=f"Ready for {project}.",
                       kind="decision", project=project)
    title, body = "Unrelated Archive / trials", "VioletPier approved the samples."
    ms.upsert_card(title=title, body=body)
    _ingest(hub, "trials", title, "shared", pin=True, body=body)
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "other.md").write_text("# VioletPierPro / tests\n\n> Earlier samples.\n")
    (notes / "trials.md").write_text(f"# {title}\n\n> {body}\n")
    KnowledgeVaultManager(hub.data_dir, hub_store=hub).update_config(
        {"vault_path": str(notes), "mcp_recall_enabled": True}
    )
    result = execute_recall(hub, query="VioletPier status?", max_tokens=4000)
    assert "VioletPierPro" not in str(result)
    assert [d["topic"] for d in result["active_decisions"]] == ["VioletPier / release"]
    assert title in [c["title"] for c in result["markdown_memory"]["cards"]]
    assert [r["title"] for r in result["browser_context"]] == [title]
    assert [hit["rel_path"] for hit in result["knowledge_vault"]["hits"]] == ["trials.md"]


def test_file_only_cli_keeps_uncited_notes_and_hides_unverifiable_citations(hub, tmp_path, capsys):
    for name, project in (("Atlas", "atlas"), ("Atlas One", "atlas-one")):
        hub.upsert_project_profile(ProjectProfileIn(project=project, display_name=name, summary=f"{name} profile"))
    ms = MarkdownMemoryStore(hub.data_dir / "memory")
    ms.upsert_card(title="Atlas / notebook", body="Handwritten schedule.", project="atlas")
    ev = _ingest(hub, "review", "Atlas / review", "atlas")
    hub.save_manual_memory(dict(title="Atlas / rehearsal", body="Cited schedule.", evidence_ids=[ev]))
    pack = hub.get_context_pack(query="Atlas", max_tokens=4000)
    assert [p["project"] for p in pack["project_profiles"]] == ["atlas"]
    root = tmp_path / "portable"
    shutil.copytree(hub.data_dir / "memory", root / "memory")

    def files():
        return {f: f.read_bytes() for f in root.rglob("*") if f.is_file()}

    before = files()
    cmd = ["--data-dir", str(root), "recall", "Atlas status?", "--budget", "4000", "--json"]
    assert cli.main(cmd) == 0
    result = json.loads(capsys.readouterr().out)
    assert "Handwritten schedule." in str(result)
    assert "Atlas One" not in str(result) and "Cited schedule." not in str(result)
    assert cli.main(cmd + ["--project", "atlas-one"]) == 0
    selected = json.loads(capsys.readouterr().out)
    assert "Atlas One" in str(selected) and "Handwritten schedule." not in str(selected)
    assert not (root / "hub.sqlite3").exists() and files() == before


def test_longer_name_confirmed_by_project_key_does_not_reappear_in_background(hub):
    wanted = _ingest(hub, "right", "Atlas / samples", "atlas")
    title, project = "Atlas One sync", "atlas-one"
    _ingest(hub, "old", title, project)
    _ingest(hub, "oldpin", title, project, pin=True)
    ms = MarkdownMemoryStore(hub.data_dir / "memory")
    ms.upsert_card(title=title, project=project, body="Atlas One booked a room.")
    now = now_ms()
    hub.ingest_event(RawEventIn(
        id="ev_old_live", t_start=now - 1000, t_end=now + 60_000, valid_until=now + 120_000,
        actor="self", source="calendar.local", kind="calendar_event", project=project,
        context={"status": "confirmed", "consumption_mode": "live_state"},
        content={"title": title, "text": "Atlas One booked a room."},
        provenance={"connector": "rawmemory-connector-apple-calendar", "source_id": "old-live"},
        privacy={"tier": "shareable"},
    ))
    assert hub.get_live_working_context()[0]["title"] == title
    bundle = execute_recall(hub, query="Atlas status?", max_tokens=4000)
    assert {r["id"] for r in bundle["raw_evidence"]} == {wanted}
    assert title not in str(bundle) and project not in str(bundle)

def test_display_name_with_explicit_label_works_under_an_unrelated_storage_key(hub):
    """Use the visible label even if an older key was chosen before the rename."""
    from context_hub.md_memory_bridge import recall_markdown_memory

    for key, name in (("studio", "Atlas / overview"), ("atlas-one", "Atlas One")):
        hub.upsert_project_profile(ProjectProfileIn(project=key, display_name=name, summary=f"Plan for {name}"))
    for payload in (
        hub.get_context_pack(query="Atlas", max_tokens=4000),
        execute_recall(hub, query="Atlas", max_tokens=4000),
        recall_markdown_memory(hub.data_dir, query="Atlas status?", max_tokens=4000),
    ):
        assert "Atlas / overview" in str(payload)
        assert "Atlas One" not in str(payload)
    scoped = hub.get_context_pack(query="Atlas status?", project="atlas-one", max_tokens=4000)
    assert [p["project"] for p in scoped["project_profiles"]] == ["atlas-one"]
