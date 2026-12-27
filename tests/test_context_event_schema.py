"""Check the published archive contract against actual files, including revocations."""

import json
from pathlib import Path

from jsonschema import Draft202012Validator

from context_collectors.browser import _page_visit_signal_meta
from context_collectors.clipcontext import _item_to_event
from context_hub.models import Privacy, RawEventIn
from context_hub.store import HubStore

SCHEMA = json.loads(
    (Path(__file__).parents[1] / "schema" / "context-event.schema.json").read_text()
)
START = 1_735_689_600_000  # 2025-01-01 UTC


def test_all_emitted_raw_lines_validate(tmp_path):
    Draft202012Validator.check_schema(SCHEMA)
    validator = Draft202012Validator(SCHEMA)
    store = HubStore(tmp_path)

    def emit(key, *, source="notes.fixture", kind="note", **fields):
        return store.ingest_event(dict(
            source=source, kind=kind, t_start=START,
            provenance={"connector": "fixture", "source_id": key},
            **fields,
        ))["event"]["id"]

    basic = emit(
        "basic", content={"text": "Sample note"},
        privacy={"tier": "shareable", "device_bound": True},
    )
    rich = emit(
        "rich", project="garden", tz="UTC", tz_source="recorded",
        device_id="fixture", actor="self", attention=0.8, episode_id="ep_fixture",
        signal_hint="high", signal_strength="annotated", artifact_stage="edited", project_hint="garden",
        location={"place_name": "Lab"}, anchors=["topic:colour"],
        links=[{"target_id": basic, "relation": "related", "evidence": "Sample"}],
        context={"valid_until": START + 60_000},
        content={"text": "blue " * 1200}, privacy={"tier": "local_only", "locked": True},
    )
    low = emit("low", source="browser", kind="page_visit", content={"url": "https://example.invalid/"})
    _, history, _ = _page_visit_signal_meta("https://example.invalid/article", base_attention=0.4)
    assert history == "raw_history"
    for tier in (history, "raw", "pinned", "auto_curated", "manual", "curated"):
        emit(tier, source="browser", kind="page_visit", context={"curation_tier": tier})
    clip = _item_to_event(
        {"id": "sample", "text": "Unattributed copy"}, device_id="fixture", locator_prefix="fixture"
    )
    assert clip is not None
    clip_id = store.ingest_event(clip)["event"]["id"]
    assert store.delete_raw_by_source("clipboard", "clipcontext", clip.provenance.source_id)["deleted"]
    store.delete_raw(basic)

    events = {}
    revoked = set()
    for path in sorted(store.raw_log.root.rglob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            record = json.loads(line)
            validator.validate(record)
            if path == store.raw_log.tombstones_path:
                assert set(record) == {"id", "deleted_at"}
                revoked.add(record["id"])
            else:
                assert "deleted_at" not in record
                events[record["id"]] = record
    assert (store.raw_log.root / "2025/01/01/notes.fixture.jsonl").is_file()
    assert revoked == {basic, clip_id}
    assert len(events) == 10 and basic in events
    assert events[basic]["privacy"]["device_bound"] is True
    assert events[basic]["privacy"]["tier"] == "shareable"
    assert events[rich]["project"] == "garden"
    assert events[rich]["valid_until"] == START + 60_000
    assert events[rich]["privacy"]["locked"] and events[rich]["content"]["body_blob_sha256"]
    assert events[low]["context"]["curation_tier"] == "low_signal"
    assert events[clip_id]["context"]["app_bundle"] is None
    assert {ev["id"] for ev in store.raw_log.iter_events()} == set(events) - revoked
    # Detect additions to the model even before a fixture exercises the new field.
    assert set(events[rich]) == set(RawEventIn.model_fields)
    assert set(SCHEMA["properties"]["privacy"]["properties"]) == set(Privacy.model_fields)
    for invalid in (
        {**events[rich], "signal_strength": "bogus"}, {**events[rich], "project_hint": "a" * 161},
        {**events[rich], "artifact_stage": "bogus"}, {**events[rich], "signal_hint": "medium"},
        {"id": basic}, {"id": basic, "deleted_at": "now"},
        {**events[rich], "deleted_at": START}, {**events[basic], "unknown_field": True},
        {**events[basic], "privacy": {}}, {**events[basic], "valid_until": "tomorrow"},
        {**events[basic], "privacy": {"tier": "shareable", "device_bound": "false"}},
    ):
        assert not validator.is_valid(invalid)
