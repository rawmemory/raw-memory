"""Verify content, speaker and identity against synthetic local chat fixtures."""

from __future__ import annotations

import json

import pytest

from context_collectors.ai_chat.parsers import parse_codex_file, sanitize_turn_text

_NOTE = (
    "<oai-mem-citation>\n<citation_entries>\nexample.md:1-2|note=[hidden evidence]\n"
    "</citation_entries>\n<rollout_ids>\nsample-run\n</rollout_ids>\n</oai-mem-citation>"
)


@pytest.mark.parametrize("tail", ["", "\n\nThe answer continues."])
@pytest.mark.parametrize("split", [True, False])
def test_native_answer_and_wire_copy_with_hidden_note_are_one_turn(tmp_path, tail, split):
    log = tmp_path / "rollout.jsonl"
    body = "First paragraph." + tail

    def line(tag, ms, **values):
        return json.dumps({"type": tag, "timestamp": ms, "payload": values}) + "\n"

    log.write_text(
        line("session_meta", 1_700_000_000_000, id="paper")
        + line("event_msg", 1_700_000_001_000, type="item_completed", thread_id="paper",
               item={"type": "AgentMessage", "id": "one", "phase": "final_answer",
                     "content": [{"type": "text", "text": body}]})
    )
    state = {}
    events = parse_codex_file(log, state_out=state) if split else []
    with log.open("a") as f:
        f.write(line(
            "response_item", 1_700_000_001_003, type="message", id="one",
            role="assistant", phase="final_answer",
            content=[{"type": "output_text", "text": "First paragraph.\n\n" + _NOTE + tail}],
        ))
        f.write(line("event_msg", 1_700_000_002_000, type="user_message", message="Another question."))
    updated = {}
    events.extend(parse_codex_file(
        log, byte_offset=state.get("next_offset", 0), state=state, state_out=updated
    ))
    assert [e.content["text"] for e in events] == [body, "Another question."]
    assert events[0].provenance.source_id == "paper:one"
    assert events[0].t_start == 1_700_000_001_000
    assert updated["turn_index"] == 2 and updated["next_offset"] == log.stat().st_size
    assert "hidden evidence" not in json.dumps(updated)


def test_hidden_notes_never_become_agent_or_owner_intent():
    for role in ("assistant", "user"):
        assert sanitize_turn_text(role, _NOTE) == ("", True)
        assert sanitize_turn_text(role, "Text\n" + _NOTE + "\nMore") == ("Text\n\nMore", True)
        assert sanitize_turn_text(role, "Text\n" + _NOTE[:60]) == ("Text", True)
        assert sanitize_turn_text(role, _NOTE.upper() + "\n" + _NOTE) == ("", True)
        plain = "How is the <oai-mem-citation> tag spelled?"
        assert sanitize_turn_text(role, plain) == (plain, False)


def _step(timestamp, text, number=3):
    return {"type": "USER_INPUT", "step_index": number, "created_at": timestamp, "content": text}


def _steps(folder):
    from context_collectors.ai_chat.parsers import parse_antigravity_records

    return parse_antigravity_records(
        [
            (1, _step(1_760_100_080_000, "Original note")),
            (2, _step(1_760_100_083_000, "Separate question")),
        ],
        conversation_id="garden", path=folder / "transcript.jsonl",
    )[0]


@pytest.fixture
def local_hub(tmp_path):
    from context_hub.store import HubStore

    hub = HubStore(tmp_path / "data")
    try:
        yield hub
    finally:
        hub.close()


@pytest.mark.parametrize("split", [False, True])
def test_reused_step_keeps_both_messages_and_replay_is_idempotent(local_hub, tmp_path, split):
    from context_collectors.ai_chat import AIChatCollector, AIChatPaths
    from context_collectors.runtime import DirectHubSink, HubCheckpointStore

    chat = tmp_path / "brain" / "garden"
    f = chat / ".system_generated" / "logs" / "transcript.jsonl"
    f.parent.mkdir(parents=True)
    hub = local_hub
    source = AIChatCollector(AIChatPaths(antigravity_brain=chat.parent, enabled_providers={"antigravity"}))

    def sync():
        return source.sync(DirectHubSink(hub), HubCheckpointStore(hub))

    a, b = _steps(tmp_path)
    first = json.dumps(_step(a.t_start, a.content["text"])) + "\n"
    second = json.dumps(_step(b.t_start, b.content["text"])) + "\n"
    f.write_text(first)
    if split:
        assert sync().created == 1
    with f.open("a") as out:
        out.write(second)
    report = sync()
    assert report.created == (1 if split else 2) and report.updated == 0
    rows = {r["body_text"]: r for r in hub.list_raw()}
    assert set(rows) == {"Original note", "Separate question"}
    assert rows["Original note"]["provenance"]["source_id"] == "garden:step-3"
    later = rows["Separate question"]
    assert later["privacy"]["tier"] == "local_only" and later["privacy"]["locked"]
    assert later["id"] not in {e["id"] for e in hub.list_raw(agent=True)}
    assert sync().sources_unchanged == 1
    assert hub.ingest_batch([a, b])["existing"] == 2
    hub.rebuild_from_l0()
    assert {r["body_text"]: r["id"] for r in hub.list_raw()} == {s: r["id"] for s, r in rows.items()}
    assert hub.ingest_batch([b, a])["existing"] == 2


def test_reused_step_survives_legacy_last_delivery_and_later_edits(local_hub, tmp_path):
    hub = local_hub
    a, b = _steps(tmp_path)
    original = hub.ingest_event(b)["event"]
    assert hub.ingest_batch([a, b])["created"] == 1
    assert hub.get_raw(original["id"])["body_text"] == "Separate question"
    saved = hub.ingest_event(a)["event"]
    assert saved["id"] != original["id"] and saved["privacy"]["tier"] == "local_only"
    edited = _step(a.t_start, "A clarified note")
    from context_collectors.ai_chat.parsers import parse_antigravity_records

    revised = parse_antigravity_records(
        [(7, edited)], conversation_id="garden", path=tmp_path / "new.jsonl"
    )[0][0]
    result = hub.ingest_event(revised)
    assert result["status"] == "updated" and result["event"]["id"] == saved["id"]
    assert hub.get_raw(saved["id"])["body_text"] == "A clarified note"
    assert len(hub.list_raw()) == 2


def test_legacy_step_withdrawal_is_not_revived_as_new_identity(local_hub, tmp_path):
    hub = local_hub
    a, b = _steps(tmp_path)
    row = hub.ingest_event(a)["event"]
    hub.delete_raw(row["id"])
    for _ in range(2):
        assert hub.ingest_batch([a, b])["deleted_skipped"] == 2
        assert hub.list_raw() == []
        hub.rebuild_from_l0()


def test_deleted_second_occurrence_stays_deleted_after_file_compaction(local_hub, tmp_path):
    hub = local_hub
    a, b = _steps(tmp_path)
    first = hub.ingest_event(a)["event"]
    second = hub.ingest_event(b)["event"]
    assert first["id"] != second["id"]
    hub.delete_raw(second["id"])
    # The original line has since disappeared, changing the turn ordinal.
    b.context["turn_index"] = 0
    for _ in range(2):
        assert hub.ingest_batch([b])["deleted_skipped"] == 1
        assert hub.get_raw(first["id"])["body_text"] == "Original note"
        assert len(hub.list_raw()) == 1
        hub.rebuild_from_l0()


@pytest.mark.parametrize("which", ["first", "next"])
def test_withdrawn_step_does_not_return_from_cold_rebuild(local_hub, tmp_path, which):
    import shutil

    from context_hub.store import HubStore

    hub = local_hub
    a, b = _steps(tmp_path)
    first = hub.ingest_event(a)["event"]
    if which == "first":
        hub.delete_raw(first["id"])
    else:
        second = hub.ingest_event(b)["event"]
        hub.delete_raw(second["id"])
    fresh = tmp_path / "restore"
    shutil.copytree(hub.raw_log.root, fresh / "raw")
    restored = HubStore(fresh)
    try:
        restored.rebuild_from_l0()
        # Dropping the first line changes the input ordinal.
        b.context["turn_index"] = 0
        assert restored.ingest_batch([b])["deleted_skipped"] == 1
        assert [r["body_text"] for r in restored.list_raw()] == (
            [] if which == "first" else ["Original note"]
        )
    finally:
        restored.close()


def test_reused_step_inherits_shorter_expiry_across_retries(local_hub, tmp_path):
    hub = local_hub
    a, b = _steps(tmp_path)
    a.privacy.tier = "local_only"
    a.privacy.locked = True
    a.valid_until = 2_000_000_000_000
    b.valid_until = a.valid_until + 50_000
    hub.ingest_event(a)
    other = hub.ingest_event(b)["event"]
    assert other["valid_until"] == a.valid_until
    b.valid_until = a.valid_until - 50_000
    hub.ingest_event(b)
    cutoff = b.valid_until
    b.valid_until = None
    hub.ingest_event(b)
    row = hub.get_raw(other["id"])
    assert row["valid_until"] == cutoff
    assert row["privacy"]["tier"] == "local_only" and row["privacy"]["locked"]


def test_same_step_time_correction_is_not_a_new_input(local_hub, tmp_path):
    a, _ = _steps(tmp_path)
    raw = local_hub.ingest_event(a)["event"]
    a.t_start += 1
    a.t_end = a.t_start
    corrected = local_hub.ingest_event(a)["event"]
    assert corrected["id"] == raw["id"] and corrected["t_start"] == a.t_start
    assert len(local_hub.list_raw()) == 1


@pytest.mark.parametrize("cold", [False, True])
def test_minimal_replay_cannot_bypass_a_deleted_occurrence(local_hub, tmp_path, cold):
    import shutil

    from context_hub.store import HubStore

    a, b = _steps(tmp_path)
    orig = local_hub.ingest_event(a)["event"]
    withdrawn = local_hub.ingest_event(b)["event"]
    local_hub.delete_raw(withdrawn["id"])
    b.context.clear()
    hub = local_hub
    if cold:
        fresh = tmp_path / "minimal"
        shutil.copytree(local_hub.raw_log.root, fresh / "raw")
        hub = HubStore(fresh)
        hub.rebuild_from_l0()
    try:
        assert hub.ingest_batch([b])["deleted_skipped"] == 1
        assert hub.get_raw(orig["id"])["body_text"] == "Original note"
    finally:
        if cold:
            hub.close()


def test_missing_primary_does_not_republish_a_restricted_sibling(local_hub, tmp_path):
    hub = local_hub
    a, b = _steps(tmp_path)
    orig = hub.ingest_event(a)["event"]
    saved = hub.ingest_event(b)["event"]
    with hub._tx(True) as conn:
        # Model a partial index restore with only the restricted copy present.
        conn.execute("DELETE FROM raw_events WHERE id=?", (orig["id"],))
    assert hub.ingest_event(b)["event"]["id"] == saved["id"]
    assert not hub.list_raw(agent=True)
