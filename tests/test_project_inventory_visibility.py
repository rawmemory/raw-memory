"""Project navigation must derive its counts from currently accessible records."""

from contextlib import closing

import pytest

from context_hub.delivery import external_delivery
from context_hub.md_memory import migrate_sqlite_to_markdown_memory
from context_hub.models import CurationBatchIn, DecisionCurationIn, now_ms
from context_hub.store import HubStore


def _raw(store, slug, *, voice=False, bound=False, when=None):
    return store.ingest_event(dict(
        source="voice" if voice else "notes.manual", kind="transcript_segment" if voice else "note",
        actor="unknown" if voice else "owner", t_start=when or now_ms() - 9_000, project=slug,
        provenance={"connector": "fixture", "source_id": slug},
        privacy={"tier": "shareable", "device_bound": bound},
        context={"capture_mode": "always_on", "speech_ratio": 0.7, "duration_seconds": 30} if voice else {},
        content={"title": "Synthetic project", "text": "Confirm the kickoff date for the garden team."},
    ), sync_md=False)["event"]["id"]


def _record(store, project, evidence):
    return store.commit_curation_batch(CurationBatchIn(
        curator_agent="owner", decisions=[DecisionCurationIn(
            project=project, topic="Kickoff", statement="Start the planning session in the greenhouse.",
            evidence_ids=[evidence],
        )],
    ))["committed"]["decisions"][0]


def _projects(store, *, agent=True):
    inventory = store.list_projects(agent=agent)
    if agent:
        assert store.list_project_headings() == [
            {"project": p["project"], "active_decisions": p["active_decisions"]} for p in inventory
        ]
    return {p["project"]: p for p in inventory}


def test_markdown_project_list_tracks_retractions_after_migration_and_restart(tmp_path):
    with closing(HubStore(tmp_path)) as store:
        support = _raw(store, "support-project")
        old = _record(store, "retired-project", support)
        assert _projects(store)["retired-project"]["active_decisions"] == 1
        migrate_sqlite_to_markdown_memory(store, preserve_card_ids=True)
        assert store.markdown_authority
        assert _projects(store)["retired-project"]["active_decisions"] == 1
        store.retract_decision(old)
        assert not store.list_decisions(status="active", agent=True)
        _record(store, "greenhouse-team", support)
    with closing(HubStore(tmp_path)) as store:
        for agent in (True, False):
            projects = _projects(store, agent=agent)
            assert "retired-project" not in projects
            assert projects["greenhouse-team"]["active_decisions"] == 1
        with store._tx(False) as conn:
            assert conn.execute("SELECT status FROM decisions WHERE id=?", (old,)).fetchone()[0] == "active"
        store.delete_raw(support)
        assert "greenhouse-team" not in _projects(store)


@pytest.mark.parametrize("markdown", [False, True])
def test_project_navigation_obeys_voice_and_device_scope(tmp_path, markdown):
    with closing(HubStore(tmp_path, initialize_memory=markdown)) as store:
        _raw(store, "ordinary-garden")
        _raw(store, "ambient-garden", voice=True)
        local = _raw(store, "device-garden", bound=True)
        _record(store, "device-decision", local)
        assert "ambient-garden" in _projects(store, agent=False)
        names = _projects(store)
        assert "ambient-garden" not in names
        assert {"ordinary-garden", "device-garden", "device-decision"} <= names.keys()
        with external_delivery():
            assert set(_projects(store)) == {"ordinary-garden"}
        assert _projects(store) == names


def test_project_headings_skip_invalid_latest_and_calendar_labels(tmp_path):
    with closing(HubStore(tmp_path)) as store:
        when = now_ms() - 5000
        _raw(store, "garden-studio", when=when)
        _raw(store, "winter-project", when=when + 1)
        for index, (slug, calendar) in enumerate((
            ("garden-studio", "Garden Studio"), ("regional-events", "Regional Events"),
            ("greenhouse", "Personal"),
        )):
            rid = store.ingest_event(dict(
                source="calendar.local", kind="calendar_event", t_start=when + index + 2,
                project=slug, privacy={"tier": "shareable"}, context={"calendar": calendar},
                content={"title": "Garden supplies"},
                provenance={"connector": "calendar", "source_id": str(index)},
            ), sync_md=False)["event"]["id"]
            with store._tx(True) as conn:
                # Simulate a historical label that is no longer assigned at capture time.
                conn.execute("UPDATE raw_events SET project=? WHERE id=?", (slug, rid))
        with store._tx(True) as conn:
            conn.execute("DROP INDEX idx_raw_project_active_agent_stats")
        inventory = _projects(store)
        assert list(inventory) == ["greenhouse", "winter-project", "garden-studio"]
        assert inventory["garden-studio"]["last_activity_ms"] == when
        with external_delivery():
            assert list(_projects(store)) == ["winter-project", "garden-studio"]
