"""Workbench corrections guide rendering without making manual cards writable."""

from contextlib import closing

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from context_eval.workbench_md_memory import build_md_memory_router
from context_hub import dream_runner as daily
from context_hub.curation_safety import StaleCurationError
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.models import now_ms
from context_hub.store import HubStore


@pytest.fixture
def library(tmp_path):
    with closing(HubStore(tmp_path, initialize_memory=True)) as hub:
        ref = hub.ingest_event({
            "source": "ai_chat", "kind": "chat_turn", "actor": "self",
            "t_start": now_ms() - 1_800_000, "project": "grove",
            "content": {"text": "Use the local checklist for each delivery."},
            "privacy": {"tier": "shareable"}, "provenance": {"connector": "fixture", "source_id": "check"},
        })["event"]["id"]
        ms = MarkdownMemoryStore(tmp_path / "memory")
        old = ms.upsert_card(
            title="Checklist", body="OriginalIntro " + "A lengthy explanation of the checklist. " * 3,
            kind="workflow", project="grove", scope="project", author="curator", evidence_ids=[ref],
        )
        app = FastAPI()
        app.include_router(build_md_memory_router(store=hub, root=tmp_path))
        with TestClient(app) as client:
            yield hub, ms, old, client


def save(client, card, body, **fields):
    return client.put("/api/v2/md-memory/card", json={
        "card_id": card.id, "title": card.title, "body": body, "expected_sha256": card.sha256, **fields,
    })


def prepare(hub):
    return daily.prepare_daily_dream_brief(hub, save_brief=False)


def test_workbench_edit_changes_both_prompts_but_cannot_authorize_writes(library):
    hub, ms, old, client = library
    assert "[owner edit:" not in prepare(hub)["inventory_md"]
    edited = "- Review items\n- Record outcome"
    assert save(client, old, edited).status_code == 200
    assert save(client, old, "Stale update").status_code == 409
    ms.reindex_toc()
    current = ms.get_card(old.id)
    assert "OriginalIntro" not in current.summary
    brief = prepare(hub)
    assert brief["md_edit_shas"] == {old.id: current.sha256}
    assert old.id not in brief["md_memory_shas"]
    assert old.id not in brief["inventory_memory_ids"]
    for prompt in (brief["prompt_text"], daily._build_stage2_synthesis_prompt(brief, {"episodes": []})):
        assert "[owner edit: favor a Markdown list]" in prompt
        assert "For a matching owner edit favoring a Markdown list" in prompt
        assert "Review items" in prompt
        assert "OriginalIntro" not in prompt and "Stale update" not in prompt
    daily._validate_daily_inputs(hub, brief, False)
    assert save(client, current, "Review the items and record the outcome.").status_code == 200
    with pytest.raises(StaleCurationError):
        daily._validate_daily_inputs(hub, brief, False)
    assert "[owner edit: favor prose" in prepare(hub)["inventory_md"]
    ms.archive_card(old.id)
    assert "[owner edit:" not in prepare(hub)["inventory_md"]


def test_only_real_edits_and_live_evidence_supply_hints(library):
    hub, ms, old, client = library
    assert save(client, old, old.body).status_code == 200
    assert not prepare(hub)["md_edit_shas"]
    current = ms.get_card(old.id)
    assert save(client, current, "Use checklist.").status_code == 200
    brief = prepare(hub)
    assert "[owner edit: favor a shorter summary]" in brief["inventory_md"]
    hub.delete_raw(old.evidence_ids[0])
    assert "[owner edit:" not in prepare(hub)["inventory_md"]
    with pytest.raises(StaleCurationError):
        daily._validate_daily_inputs(hub, brief, False)


def test_external_changes_and_free_text_cannot_set_style(library):
    hub, ms, old, client = library
    assert save(client, old, old.body.replace("OriginalIntro", "RevisedIntro")).status_code == 200
    assert "[owner edit: respect the revised wording]" in prepare(hub)["inventory_md"]
    manifest = ms.load_manifest()
    entry = manifest["entries"][old.rel_path]
    assert entry["owner_edit_shape"] == "revised"
    entry["owner_edit_shape"] = "UnexpectedInstructions"
    ms._save_manifest(manifest)
    assert "UnexpectedInstructions" not in prepare(hub)["prompt_text"]
    path = ms.root / old.rel_path
    path.write_text(path.read_text().replace("RevisedIntro", "ModifiedExternally"))
    ms.reindex_toc()
    assert "owner_edit_shape" not in ms.load_manifest()["entries"][old.rel_path]
    assert not prepare(hub)["md_edit_shas"]


def test_title_and_scope_changes_preserve_independent_summary(library):
    hub, ms, old, client = library
    assert save(client, old, old.body, title="Release checklist", summary="Custom summary").status_code == 200
    assert "keep the edited terminology" in prepare(hub)["inventory_md"]
    current = ms.get_card(old.id)
    assert save(client, current, "- Step 1\n- Step 2", project="another").status_code == 200
    assert ms.get_card(old.id).summary == "Custom summary"
    assert not prepare(hub)["md_edit_shas"]
