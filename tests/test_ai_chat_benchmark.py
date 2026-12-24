"""End-to-end benchmark with only synthetic JSONL and a disposable Hub."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from context_collectors.ai_chat.parsers import make_chat_event, parse_claude_code_records
from context_hub.store import HubStore

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/benchmark_ai_chat.py"
STAMP = "2025-01-01T00:00:00.123Z"
MS = 1735689600123


def write(path, sid, rows, channel="claude-code"):
    path.parent.mkdir(parents=True, exist_ok=True)
    header = {
        "channelId": channel,
        "threadId": sid,
        "sourcePath": "never-read",
        "title": "unreported",
    }
    path.write_text("\n".join(json.dumps(row) for row in [header, *rows]) + "\n")


def invoke(ref, data, code=0):
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--reference", str(ref), "--data-dir", str(data)],
        text=True,
        capture_output=True,
        timeout=12,
    )
    assert result.returncode == code, result.stderr
    output = result.stdout + result.stderr
    assert not any(
        secret in output
        for secret in ("sample-id", "never-read", "unreported", "private-content", str(ref))
    )
    return json.loads(output)


def msg(mid, seq, text="private-content", role="user", ts=STAMP):
    return dict(id=mid, seq=seq, text=text, role=role, ts=ts, sourceRef="never-read")


def add(store, sid, row, *, order=None, **metadata):
    event = make_chat_event(
        provider="claude",
        session_id=sid,
        message_id=row["id"],
        role=row["role"],
        text=row["text"],
        timestamp_ms=MS,
        turn_index=row["seq"],
        order=order,
    )
    event.context.update(metadata)
    store.ingest_event(event)


def test_benchmark_anonymous_native_order_roles_and_times(tmp_path):
    data, ref = tmp_path / "hub", tmp_path / "ref"
    first = msg("one", 1, "  first\r\nline ")
    second = msg("two", 2, "second", "assistant", "2025-01-01T00:00:00.124Z")
    third = msg("three", 3)
    write(ref / "folder" / "first.jsonl", "sample-id", [first, first, second, third])
    write(ref / "second.jsonl", "only-reference", [first])
    write(ref / "third.jsonl", "unsupported", [first], channel="unknown")
    (ref / "skip.json").write_text("never-read")
    (ref / "skip.jsonl").symlink_to(ref / "second.jsonl")
    (ref / "nested").symlink_to(ref / "folder", target_is_directory=True)
    store = HubStore(data)
    add(store, "sample-id", msg("one", 10, "first\nline"))
    add(store, "sample-id", msg("two", 7, "other", "assistant"))
    add(store, "sample-id", msg("three", 12, role="assistant"))
    add(store, "hub-only", msg("one", 1))
    store.close()
    before = {file: file.read_bytes() for file in data.glob("hub.sqlite3*")}
    result = invoke(ref, data)
    assert before == {file: file.read_bytes() for file in data.glob("hub.sqlite3*")}
    assert result["sessions"] == dict(reference=2, hub=2, matched=1, reference_only=1, hub_only=1)
    assert result["messages"] == dict(reference=4, hub=4, matched=2, reference_only=2, hub_only=2)
    assert result["role_mismatches"] == 1
    assert result["body"]["matched"] == result["timestamp_ms"]["matched"] == 1
    assert result["body"]["different"] == result["timestamp_ms"]["different"] == 1
    assert result["relative_order"]["compared_sessions"] == 0
    assert result["relative_order"]["matched_sessions"] == 0
    assert result["relative_order"]["unverified_sessions"] == 2
    assert result["strict"]["messages"]["body_time_matched"] == 1
    assert result["strict"]["messages"]["verified"] == 0
    assert result["input"]["unsupported_files"] == result["input"]["duplicate_rows"] == 1
    assert result["input"]["symlinks"] == 2


def test_conflicting_duplicates_missing_time_and_tiered_body(tmp_path):
    data, ref = tmp_path / "hub", tmp_path / "ref.jsonl"
    rows = [msg("one", 1, "x" * 100_000), msg("two", 2, ts=None), msg("three", 3)]
    write(ref, "sample-id", [*rows, msg("three", 3, "other")])
    store = HubStore(data)
    for row in rows:
        add(store, "sample-id", row)
    store.close()
    result = invoke(ref, data)
    assert result["input"]["conflicting_ids"] == 1
    assert result["role_mismatches"] == 0
    assert result["messages"]["reference"] == 3
    assert result["messages"]["matched"] == result["body"]["matched"] == 2
    assert result["relative_order"]["matched_sessions"] == 0
    assert result["relative_order"]["unverified_sessions"] == 1
    assert result["strict"]["messages"]["reference"] == 3
    assert result["strict"]["messages"]["verified"] == 0
    assert result["timestamp_ms"]["missing_reference"] == 1
    blob = next((data / "blobs").rglob("*.txt"))
    blob.unlink()
    blob.symlink_to(ref)
    assert invoke(ref, data)["body"]["missing_hub"] == 1


def test_missing_or_unsuitable_inputs_never_create_a_db(tmp_path):
    ref, data = tmp_path / "reference", tmp_path / "missing"
    ref.mkdir()
    assert invoke(ref, data, 2)["comparable_messages"] == 0
    write(ref / "m.jsonl", "sample-id", [msg("one", 1)], channel="other")
    assert invoke(ref, data, 2)["input"]["unsupported_files"] == 1
    write(ref / "m.jsonl", "sample-id", [msg("one", 1)])
    assert invoke(ref, data, 2)["unreadable_input"] == 1
    assert not data.exists()
    data.mkdir()
    (data / "hub.sqlite3").symlink_to(ref / "m.jsonl")
    assert invoke(ref, data, 2)["unreadable_input"] == 1


def test_strict_denominator_retains_sessions_and_rows_without_ids(tmp_path):
    data, ref = tmp_path / "hub", tmp_path / "reference"
    row = msg("one", 1)
    write(ref / "valid.jsonl", "sample-id", [row, row])
    write(ref / "no-id.jsonl", "unreported", [msg(None, 1)])
    store = HubStore(data)
    add(store, "sample-id", row)
    store.close()
    result = invoke(ref, data)
    for key in ("sessions", "messages"):
        assert result[key]["matched"] == result[key]["reference"] == 1
        assert result["strict"][key]["reference"] == 2
        assert result["strict"][key]["matched"] == result["strict"][key]["verified"] == 1
        assert result["strict"][key]["unverified"] == 1
    assert result["relative_order"]["single_message_sessions"] == 1
    assert result["relative_order"]["compared_sessions"] == 0
    assert result["input"]["duplicate_rows"] == result["input"]["unidentified_rows"] == 1

    write(ref / "missing-thread.jsonl", None, [msg("three", 3)])
    write(ref / "empty.jsonl", "empty-thread", [])
    write(ref / "another-channel.jsonl", "out-of-scope", [row], channel="other")
    (ref / "valid.jsonl").unlink()
    # No comparable message must not imply a zero-sized reference population.
    result = invoke(ref, tmp_path / "absent", code=2)
    assert result["comparable_messages"] == 0
    assert result["strict"]["sessions"]["reference"] == 3
    assert result["strict"]["messages"]["reference"] == 2
    assert result["strict"]["messages"]["verified"] == 0
    assert not (tmp_path / "absent").exists()


def test_duplicate_keys_cannot_override_header_or_message_fields(tmp_path):
    data, ref = tmp_path / "hub", tmp_path / "reference"
    row = msg("one", 1)
    write(ref / "valid.jsonl", "sample-id", [row])
    with (ref / "valid.jsonl").open("a") as stream:
        stream.write('{"id":"other",' + json.dumps(msg("two", 2))[1:] + "\n")
        stream.write('{"meta":{"a":1,"a":2},' + json.dumps(msg("three", 3))[1:] + "\n")
    (ref / "bad-header.jsonl").write_text(
        '{"channelId":"claude-code","threadId":"elsewhere","threadId":"sample-id"}\n'
        + json.dumps(msg("four", 4))
    )
    store = HubStore(data)
    for i, mid in enumerate(["one", "two", "three", "four"], 1):
        add(store, "sample-id", msg(mid, i))
    store.close()
    result = invoke(ref, data)
    assert result["input"]["duplicate_key_rows"] == 3
    assert result["messages"]["matched"] == result["messages"]["reference"] == 1
    assert result["strict"]["sessions"]["reference"] == 2
    assert result["strict"]["messages"]["reference"] == 4
    assert result["strict"]["messages"]["verified"] == 0


def test_headerless_first_message_counts_but_valid_metadata_does_not(tmp_path):
    data, ref = tmp_path / "hub", tmp_path / "reference"
    ref.mkdir()
    row = msg("one", 1)
    valid = dict(row, channelId="claude-code", threadId="sample-id", title="unreported")
    (ref / "valid.jsonl").write_text(json.dumps(valid) + "\n" + json.dumps(row))
    (ref / "missing.jsonl").write_text(json.dumps(row) + "\n" + json.dumps(msg("two", 2)))
    (ref / "partial.jsonl").write_text(json.dumps({"text": "private-content"}))
    store = HubStore(data)
    add(store, "sample-id", row)
    store.close()
    result = invoke(ref, data)
    assert result["input"]["uncompared_rows"] == result["input"]["unidentified_rows"] == 3
    assert result["strict"]["sessions"]["reference"] == 3
    assert result["strict"]["messages"]["reference"] == 4
    assert result["strict"]["messages"]["verified"] == 1


@pytest.mark.parametrize("malformation", ["duplicate", "string", "array"])
def test_hub_context_must_be_a_unique_object(tmp_path, malformation):
    data, ref = tmp_path / "hub", tmp_path / "reference.jsonl"
    row = msg("one", 1)
    write(ref, "sample-id", [row])
    store = HubStore(data)
    add(store, "sample-id", row)
    with store._tx(True) as db:
        raw = db.execute("SELECT event_json FROM raw_events").fetchone()[0]
        event = json.loads(raw)
        if malformation == "duplicate":
            raw = json.dumps(event)[:-1] + ',"context":{}}'
        else:
            event["context"] = json.dumps(event["context"]) if malformation == "string" else []
            raw = json.dumps(event)
        db.execute("UPDATE raw_events SET event_json=?", (raw,))
    store.close()
    assert invoke(ref, data, code=2) == {"unreadable_input": 1}


def test_synthetic_and_line_fallback_ids_never_prove_native_matches(tmp_path):
    data, ref = tmp_path / "hub", tmp_path / "reference.jsonl"
    rows = [msg("line-valid", 1), msg("line-7", 2), msg("generated", 3)]
    write(ref, "sample-id", [*rows, dict(msg("another", 4), identitySource="synthetic")])
    store = HubStore(data)
    add(store, "sample-id", rows[0])
    source = dict(
        type="user",
        sessionId="sample-id",
        timestamp=STAMP,
        message=dict(role="user", content="private-content"),
    )
    events, _ = parse_claude_code_records([(7, source)], path=tmp_path / "sample.jsonl")
    assert events[0].provenance.source_id == "sample-id:line-7"
    store.ingest_event(events[0])
    add(store, "sample-id", rows[2], identity_source="synthetic")
    store.close()
    result = invoke(ref, data)
    assert result["messages"]["reference"] == 2
    assert result["messages"]["hub"] == result["messages"]["matched"] == 1
    assert result["input"]["uncompared_hub_rows"] == 2
    assert result["strict"]["messages"]["reference"] == 4
    assert result["strict"]["messages"]["verified"] == 0


@pytest.mark.parametrize(
    "indices,orders,verified",
    [
        ([1, None, 3], [None, 2, None], False),
        ([1, 2, 3], [90, 20, 30], False),
        ([1, 2, 3], [30, None, 10], False),
        ([1, 2, 3], [10, 10, 20], False),
        ([1, None, 3], [10, 20, 30], True),
        ([1, 2, 3], [10, None, 30], True),
        ([None, None, None], [10, 20, 30], True),
    ],
)
def test_order_requires_one_complete_noncontradictory_scale(tmp_path, indices, orders, verified):
    data, ref = tmp_path / "hub", tmp_path / "reference.jsonl"
    rows = [msg("one", 1), msg("two", 2), msg("three", 3)]
    write(ref, "sample-id", rows)
    store = HubStore(data)
    for row, index, order in zip(rows, indices, orders, strict=True):
        add(store, "sample-id", dict(row, seq=index), order=order)
    store.close()
    result = invoke(ref, data)
    assert result["relative_order"]["compared_sessions"] == int(verified)
    assert result["relative_order"]["matched_sessions"] == int(verified)
    assert result["strict"]["messages"]["body_time_matched"] == 3
    assert result["strict"]["messages"]["verified"] == (3 if verified else 0)


@pytest.mark.parametrize("gap", ["missing", "extra", "unknown", "tie", "no-sequence", "reversed"])
def test_order_requires_the_whole_session(tmp_path, gap):
    data, ref = tmp_path / "hub", tmp_path / "reference.jsonl"
    rows = [msg("one", 1), msg("two", 2), msg("three", 3)]
    local = list(rows)
    if gap == "missing":
        del local[1]
    elif gap == "extra":
        local.append(msg("extra", 4))
    elif gap == "unknown":
        rows.append(msg(None, 4))
    elif gap == "tie":
        local[1] = msg("two", 1)
    elif gap == "no-sequence":
        rows[1] = msg("two", None)
    elif gap == "reversed":
        local[0], local[2] = msg("one", 3), msg("three", 1)
    write(ref, "sample-id", rows)
    store = HubStore(data)
    for row in local:
        add(store, "sample-id", row)
    store.close()
    result = invoke(ref, data)
    assert result["relative_order"]["matched_sessions"] == 0
    assert result["relative_order"]["compared_sessions"] == int(gap == "reversed")
    assert result["relative_order"]["unverified_sessions"] == int(gap != "reversed")
    assert result["strict"]["messages"]["body_time_matched"] == (2 if gap == "missing" else 3)
    assert result["strict"]["messages"]["verified"] == 0
    assert result["strict"]["sessions"]["verified"] == 0


def test_strict_matches_require_body_and_time_on_the_same_turn(tmp_path):
    data, ref = tmp_path / "hub", tmp_path / "reference.jsonl"
    rows = [msg("one", 1), msg("two", 2), msg("three", 3)]
    write(ref, "sample-id", [rows[0], msg("two", 2, text="other"), msg("three", 3, ts=None)])
    store = HubStore(data)
    for row in rows:
        add(store, "sample-id", row)
    store.close()
    result = invoke(ref, data)
    assert result["relative_order"]["matched_sessions"] == 1
    assert result["body"]["matched"] == result["timestamp_ms"]["matched"] == 2
    assert result["strict"]["messages"]["verified"] == 1
    assert result["strict"]["sessions"]["verified"] == 0
    write(ref, "sample-id", rows)
    result = invoke(ref, data)
    assert result["strict"]["messages"]["verified"] == 3
    assert result["strict"]["sessions"]["verified"] == 1


def test_tool_time_provenance_survives_ingest_and_comparison(tmp_path):
    data, ref = tmp_path / "hub", tmp_path / "reference.jsonl"

    def row(mid, role, content, ts=None):
        return {
            "type": role,
            "sessionId": "sample-id",
            "uuid": mid,
            "timestamp": ts,
            "message": {"role": role, "content": content},
        }

    def call(mid, ts=None):
        return row(
            mid,
            "assistant",
            [
                {"type": "text", "text": "sample answer"},
                {"type": "tool_use", "id": mid, "name": "Read", "input": {}},
            ],
            ts,
        )

    rows = [
        row("question", "user", "private-content", STAMP),
        call("inherited"),
        call("explicit", STAMP),  # The same millisecond is valid if recorded.
        call("legacy", STAMP),
        row(
            "mixed",
            "user",
            [
                {"type": "text", "text": "please continue"},
                {"type": "tool_result", "tool_use_id": "legacy", "content": "done"},
            ],
        ),
    ]
    events, _ = parse_claude_code_records(list(enumerate(rows, 1)), path=tmp_path / "sample.jsonl")
    assert len(events) == len(rows)
    assert all(e.t_start == MS for e in events)
    for e in (events[1], events[4]):
        assert e.context["timestamp_status"] == "missing"
        assert e.context["timestamp_source"] == "inherited"
    assert events[2].context["timestamp_status"] == "recorded"
    # Old tool rows have neither an explicit marker nor enough data to infer one.
    events[3].context.pop("timestamp_status")

    store = HubStore(data)
    references = []
    for i, (record, event) in enumerate(zip(rows, events, strict=True)):
        references.append(msg(record["uuid"], i + 1, event.content["text"], record["type"]))
        store.ingest_event(event)
    store.close()
    write(ref, "sample-id", references)
    result = invoke(ref, data)
    assert result["messages"]["matched"] == result["body"]["matched"] == 5
    assert result["timestamp_ms"] == dict(
        compared=2,
        matched=2,
        different=0,
        missing_reference=0,
        missing_hub=3,
    )
    assert result["input"]["inherited_tool_times"] == 2
    assert result["input"]["unverified_legacy_tool_times"] == 1
