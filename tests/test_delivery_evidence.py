"""Publication is a claim about both the result and its destination."""

from __future__ import annotations

from contextlib import closing

import pytest

from context_hub.models import now_ms
from context_hub.relations import infer_work_item_stage
from context_hub.store import HubStore
from context_hub.work_lifecycle import summarize_work_lifecycle


@pytest.mark.parametrize("kind,fields,stage,shipped", [
    ("deployment", {}, "in_progress", False),
    ("deployment", {"environment": "prod"}, "in_progress", False),
    ("deployment", {"environment": "prod", "state": "failed"}, "blocked", False),
    ("deployment", {"environment": "prod", "status": "failure", "work_lifecycle": "released"}, "blocked", False),
    ("deployment", {"state": "canceled", "work_lifecycle": "released", "environment": "prod"}, "cancelled", False),
    ("deployment", {"environment": "prod", "state": "pending", "work_lifecycle": "released"}, "in_progress", False),
    ("deployment", {"status": "success"}, "in_progress", False),
    ("deployment", {"state": "deployed", "environment": "sandbox"}, "in_progress", False),
    ("deployment", {"is_production": True, "environment": "other", "work_lifecycle": "released"}, "in_progress", False),
    ("deployment", {"is_production": False, "environment": "prod", "work_lifecycle": "released"}, "in_progress", False),
    ("deployment", {"environment": "production", "state": "success"}, "released", True),
    ("deployment", {"is_production": True, "state": "ready"}, "released", True),
    ("deployment", {"environment": "prod", "work_lifecycle": "released"}, "released", True),
    ("release", {"state": "draft", "work_lifecycle": "released"}, "in_progress", False),
    ("release", {"is_prerelease": True, "work_lifecycle": "released"}, "in_progress", False),
    ("release", {"state": "failed", "stage": "published"}, "blocked", False),
    ("release", {"release_tag": "v0.1", "is_draft": True}, "in_progress", False),
    ("release", {"provider": "release_manifest", "work_lifecycle": "released"}, "in_progress", False),
    ("release", {"state": "published"}, "released", True),
    ("release", {"work_lifecycle": "released", "raw_state": "READY_FOR_DISTRIBUTION"}, "in_progress", False),
    ("release", {"state": "ready_for_sale"}, "in_progress", False),
    ("release", {"state": "waiting_for_review"}, "in_progress", False),
    ("deployment", {"state": "deployed", "environment": "prod", "raw_state": "error"}, "blocked", False),
])
def test_compatible_delivery_claims(kind, fields, stage, shipped):
    event = {"kind": kind, "t_start": 10, "id": "example", "context": fields}
    summary = summarize_work_lifecycle([event], now_ms=20)
    assert summary["is_shipped"] is shipped
    assert bool(summary["recent_shipments"]) is shipped
    assert infer_work_item_stage(event) == stage
    if not shipped:
        assert summary["highest_stage"] != "released"


def test_previously_cached_deployment_cannot_claim_release_after_update(tmp_path):
    with closing(HubStore(tmp_path)) as hub:
        hub.ingest_event({
            "source": "dev.sample", "kind": "deployment", "id": "ev_stage",
            "t_start": now_ms() - 60_000, "project": "windmill", "valid_until": now_ms() + 60_000,
            "context": {"work_item_key": "WIND-18", "state": "failed", "environment": "production"},
            "content": {"title": "WIND-18"},
            "provenance": {"source_id": "job-1", "connector": "sample"},
            "privacy": {"tier": "shareable"},
        })
        # Simulate old derived metadata. The original receipt must stay untouched.
        with hub._tx(write=True) as conn:
            affected = conn.execute(
                """UPDATE relation_entities SET metadata_json='{"stage":"released"}'
                   WHERE entity_type='work_item' AND event_id='ev_stage'"""
            ).rowcount
            assert affected
        for _ in range(2):
            for agent in (True, False):
                result = hub.query_relations(work_item="WIND-18", agent=agent)
                (work,) = result["latest_effective_state"]["work_items"]
                assert work["latest_stage"] == "blocked"
                assert work["stage_history"][0]["stage"] == "blocked"
                assert result["timeline"][0]["stage"] == "blocked"
                assert not hub.get_project_state("windmill", agent=agent)["work_lifecycle"]["is_shipped"]
            hub.rebuild_from_l0()
        hub.update_raw_privacy("ev_stage", "local_only")
        assert not hub.query_relations(work_item="WIND-18", agent=True)["timeline"]


@pytest.mark.parametrize("kind,ctx,expected", [
    ("release", {"state": "waiting_for_review", "work_lifecycle": "submitted_review"}, "review"),
    ("release", {"state": "rejected", "work_lifecycle": "blocked"}, "blocked"),
    ("deployment", {"state": "failed", "work_lifecycle": "released", "environment": "production"}, "blocked"),
    ("deployment", {"state": "released", "status": "failed", "environment": "production"}, "blocked"),
])
def test_brief_and_project_show_only_outstanding_delivery_steps(tmp_path, kind, ctx, expected):
    from context_hub.context_brief import build_brief

    with closing(HubStore(tmp_path)) as hub:
        now = now_ms()
        hub.ingest_event({
            "source": "dev.sample", "kind": kind, "id": "ev_current",
            "t_start": now - 10_000, "valid_until": now + 60_000, "project": "windmill",
            "context": ctx, "content": {"title": "WIND-19"},
            "provenance": {"source_id": "job-2", "connector": "sample"},
            "privacy": {"tier": "shareable"},
        })
        summary = hub.get_project_state("windmill", agent=True)["work_lifecycle"]
        assert not summary["recent_shipments"] and not summary["is_shipped"]
        (item,) = build_brief(hub, project="windmill")["items"]
        assert item["type"] == expected
        (live,) = hub.get_live_working_context(now_ms=now, project="windmill", agent=True)
        assert live["work_lifecycle"] == ("blocked" if expected == "blocked" else "submitted_review")
        hub.update_raw_privacy("ev_current", "local_only")
        assert not build_brief(hub, project="windmill")["items"]
        assert not hub.get_live_working_context(now_ms=now, project="windmill", agent=True)
