"""Platform-neutral unit tests for signal grading & artifact lifecycle metadata propagation."""

from __future__ import annotations

from pathlib import Path

from context_hub.context_pack import format_evidence_signal_tags
from context_hub.models import Provenance, RawEventIn, extract_signal_metadata, now_ms
from context_hub.store import HubStore


def test_signal_metadata_validation_and_lossless_passthrough(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    try:
        ts = now_ms() - 5_000
        ev = RawEventIn(
            source="files.local",
            kind="file_artifact",
            t_start=ts,
            actor="owner",
            project_hint="apollo-core",
            signal_hint="high",
            signal_strength="published",
            artifact_stage="exported",
            content={
                "title": "Apollo Architecture Deliverable",
                "text": "Final exported specification for local artifact provenance and signal grading.",
            },
            context={"path": "exports/apollo-spec.pdf"},
            provenance=Provenance(
                connector="test-fs-connector",
                source_id="fs:doc-apollo-1",
                content_hash="0123456789abcdef",
                locator="localfile://exports/apollo-spec.pdf",
            ),
            privacy={"tier": "shareable"},
        )
        r1 = store.ingest_event(ev)
        assert r1["status"] == "created"
        raw_id = r1["event"]["id"]

        # 1. Hydrated raw preserves top-level + context signal metadata, project_hint & content_hash
        hydrated = store.get_raw(raw_id, agent=True)
        assert hydrated["project"] == "apollo-core"
        assert hydrated["signal_strength"] == "published"
        assert hydrated["artifact_stage"] == "exported"
        assert hydrated["signal_hint"] == "high"
        assert hydrated["content_hash"] == "0123456789abcdef"
        assert hydrated["context"]["signal_strength"] == "published"
        assert hydrated["context"]["artifact_stage"] == "exported"

        # 2. Curation queue exposes signal_strength, artifact_stage, signal_hint & content_hash
        queue = store.get_curation_queue(limit=10)
        q_events = [e for item in queue["items"] for e in item["events"] if e["id"] == raw_id]
        assert len(q_events) == 1
        assert q_events[0]["signal_strength"] == "published"
        assert q_events[0]["artifact_stage"] == "exported"
        assert q_events[0]["signal_hint"] == "high"
        assert q_events[0]["content_hash"] == "0123456789abcdef"

        # 3. search_context & get_context_pack preserve metadata in both structured raw_evidence and Markdown
        searched = store.search_context(query="Apollo Architecture Deliverable", agent=True)
        hit = next(m for m in searched["raw_matches"] if m["id"] == raw_id)
        assert hit["signal_strength"] == "published"
        assert hit["artifact_stage"] == "exported"
        assert hit["content_hash"] == "0123456789abcdef"

        pack = store.get_context_pack(query="Apollo Architecture Deliverable", agent=True)
        ev_pack = next(m for m in pack["raw_evidence"] if m["id"] == raw_id)
        assert ev_pack["signal_strength"] == "published"
        assert ev_pack["artifact_stage"] == "exported"
        assert ev_pack["signal_hint"] == "high"
        assert ev_pack["content_hash"] == "0123456789abcdef"
        assert "stage=exported · signal=published" in pack["rendered_markdown"]

        # 4. Pass 2 identical payload -> existing; Pass 3 stage promotion -> updated in place
        r2 = store.ingest_event(ev)
        assert r2["status"] == "existing"

        promoted = ev.model_copy(
            update={
                "artifact_stage": "published",
                "t_observed": now_ms() + 1000,
                "context": {"path": "exports/apollo-spec.pdf", "artifact_stage": "published"},
                "provenance": Provenance(
                    connector="test-fs-connector",
                    source_id="fs:doc-apollo-1",
                    content_hash="fedcba9876543210",
                    locator="localfile://exports/apollo-spec.pdf",
                ),
            }
        )
        r3 = store.ingest_event(promoted)
        assert r3["status"] == "updated"
        updated = store.get_raw(raw_id, agent=True)
        assert updated["artifact_stage"] == "published"
        assert updated["content_hash"] == "fedcba9876543210"
    finally:
        store.close()


def test_signal_metadata_absent_keeps_markdown_line_unchanged(tmp_path: Path) -> None:
    assert format_evidence_signal_tags({"id": "ev_1", "source": "notes.obsidian"}) == ""
    assert extract_signal_metadata({"signal_strength": "invalid_value"}, {}) == {}
    # Invalid context value must fall back cleanly to valid top-level event value
    assert extract_signal_metadata(
        {"signal_strength": "invalid_value"},
        {"signal_strength": "published"},
    ) == {"signal_strength": "published"}

    store = HubStore(tmp_path / "hub_plain")
    try:
        ev = RawEventIn(
            source="notes.obsidian",
            kind="note",
            t_start=now_ms() - 5_000,
            actor="owner",
            content={"title": "Plain Note", "text": "Ordinary note without explicit stage metadata."},
            provenance=Provenance(connector="obs", source_id="obs:plain-1"),
            privacy={"tier": "shareable"},
        )
        res = store.ingest_event(ev)
        pack = store.get_context_pack(query="Plain Note", agent=True)
        assert "stage=" not in pack["rendered_markdown"]
        assert "signal=" not in pack["rendered_markdown"]
        hit = next(m for m in pack["raw_evidence"] if m["id"] == res["event"]["id"])
        assert "signal_strength" not in hit
        assert "artifact_stage" not in hit
    finally:
        store.close()


def test_calendar_project_hint_does_not_pollute_projects(tmp_path: Path) -> None:
    """Regression guard: project_hint resolution must never re-introduce calendar-name project pollution."""
    store = HubStore(tmp_path / "hub_cal")
    try:
        ts = now_ms() - 10_000
        cal_ev = RawEventIn(
            source="calendar.local",
            kind="calendar_event",
            t_start=ts,
            t_end=ts + 3_600_000,
            actor="owner",
            project="US Holidays",
            project_hint="US Holidays",
            content={"title": "Holiday", "text": "Public holiday calendar entry."},
            context={"calendar": "US Holidays", "project_hint": "US Holidays"},
            provenance=Provenance(connector="test-cal", source_id="cal:holiday-1"),
            privacy={"tier": "shareable"},
        )
        res = store.ingest_event(cal_ev)
        assert res["status"] == "created"
        assert res["event"]["project"] is None
        store.reconcile_projects()
        reloaded = store.get_raw(res["event"]["id"], agent=True)
        assert reloaded["project"] is None
    finally:
        store.close()
