"""The archive path reads only synthetic fixtures and never contacts a provider."""

import json
import stat
import zipfile
from pathlib import Path

import pytest

from context_collectors.ai_chat import archive
from context_collectors.ai_chat.archive import ArchiveError, parse_web_archive
from context_collectors.ai_chat.parsers import parse_export_file
from context_collectors.cli import main
from context_hub.store import HubStore


def _write(folder: Path, value) -> Path:
    path = folder / "input.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def _node(key, role, text, parent=None, at=1700000000):
    return {
        "parent": parent,
        "message": {
            "id": key,
            "author": {"role": role},
            "content": {"content_type": "text", "parts": [text]},
            "create_time": at,
        },
    }


def _tree():
    return {
        "conversation_id": "demo",
        "title": "Sample",
        "current_node": "b",
        "mapping": {
            "a": _node("first", "assistant", "First answer", "hidden"),
            "b": _node("second", "assistant", "Second answer", "q", None),
            "hidden": _node("z", "tool", "Never shown", "q"),
            "q": _node("question", "user", "Sample prompt"),
        },
    }


def test_multivolume_branches_and_duplicate_retry(tmp_path):
    path = tmp_path / "input.zip"
    tree = _tree()
    tree["mapping"]["q"]["message"]["content"]["parts"].append(
        {"content_type": "image_asset_pointer", "asset_pointer": "ignore"}
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("data/conversations-001.json", json.dumps([tree]))
        bundle.writestr("data/conversations-000.json", json.dumps([tree]))
        bundle.writestr("data/accounts.json", "not chat")
    result = parse_web_archive(path, project="demo")
    assert (result.files, result.sessions, result.providers) == (2, 1, ["chatgpt"])
    assert result.warnings == {
        "duplicate_message": 3,
        "attachments_omitted": 2,
        "missing_timestamp": 2,
    }
    assert [e.provenance.source_id for e in result.events] == [
        "demo:question",
        "demo:first",
        "demo:second",
    ]
    question, first, second = result.events
    assert question.t_start == 1700000000000
    assert question.context["archive_node_id"] == "q"
    assert question.context["incomplete"] and question.context["attachment_count"] == 1
    assert not first.context["incomplete"] and first.context["attachment_count"] == 0
    assert question.context["branch_status"] == second.context["branch_status"] == "active"
    assert first.context["branch_status"] == "alternate"
    assert first.context["parent_message_id"] == second.context["parent_message_id"] == "question"
    assert second.t_start == 0 and second.context["timestamp_status"] == "missing"
    assert all(
        e.privacy.device_bound and e.privacy.tier == "shareable" and e.project == "demo"
        for e in result.events
    )
    assert "Never shown" not in str(result.events) and "asset_pointer" not in str(result.events)


def test_claude_native_roles_parent_and_naive_timestamp(tmp_path):
    path = _write(
        tmp_path,
        [
            {
                "uuid": "demo",
                "current_leaf_message_uuid": "a",
                "chat_messages": [
                    {
                        "uuid": "q",
                        "sender": "human",
                        "created_at": "2023-11-15T06:13:20+08:00",
                        "text": "A prompt",
                    },
                    {
                        "uuid": "a",
                        "sender": "assistant",
                        "created_at": "2023-11-14T22:13:21",
                        "parent_message_uuid": "q",
                        "content": [
                            {"type": "thinking", "text": "Never shown"},
                            {"type": "text", "text": "A reply"},
                        ],
                    },
                    {"uuid": "s", "sender": "system", "text": "Never shown"},
                ],
            }
        ],
    )
    result = parse_web_archive(path)
    assert result.warnings == {"unsupported_role": 1, "missing_timestamp": 1}
    prompt, answer = result.events
    assert [prompt.context["role"], answer.context["role"]] == ["user", "assistant"]
    assert prompt.t_start == 1700000000000 and answer.t_start == 0
    assert answer.context["parent_message_id"] == "q"
    assert answer.provenance.source_id == "demo:a"
    assert answer.provenance.connector == "chat-history/claude-web"
    assert answer.content["text"] == "A reply" and "Never shown" not in str(result.events)


def test_deepseek_fragments_and_native_numeric_ids(tmp_path):
    path = _write(
        tmp_path,
        {
            "id": "thread",
            "mapping": {
                "root": {"message": None},
                "one": {
                    "parent": "root",
                    "message": {
                        "id": 1,
                        "inserted_at": "2023-11-14T22:13:20Z",
                        "fragments": [{"type": "REQUEST", "content": "Example question"}],
                    },
                },
                "two": {
                    "parent": "one",
                    "message": {
                        "id": 2,
                        "inserted_at": 1700000001000,
                        "fragments": [
                            {"type": "THINK", "content": "Never shown"},
                            {"type": "RESPONSE", "content": "Example reply"},
                        ],
                    },
                },
            },
        },
    )
    events = parse_export_file(path, "auto")
    assert [e.context["provider"] for e in events] == ["deepseek-web"] * 2
    assert [e.provenance.source_id for e in events] == ["thread:1", "thread:2"]
    assert [e.t_start for e in events] == [1700000000000, 1700000001000]
    assert [e.content["text"] for e in events] == ["Example question", "Example reply"]
    assert events[1].context["parent_message_id"] == "1"
    assert "Never shown" not in str(events)
    with pytest.raises(ArchiveError, match="archive_provider_mismatch"):
        parse_web_archive(path, source="chatgpt")


def test_takeout_reorders_linked_prompts_keeps_unlinked_activity_separate(tmp_path):
    linked = {
        "header": "Gemini Apps",
        "title": "Prompted Sample",
        "time": "2023-11-14T22:13:20Z",
        "details": [{"url": "https://gemini.google.com/app/demo"}],
        "safeHtmlItem": [{"html": "<p>A &amp; B</p><script>Never shown</script>"}],
    }
    path = _write(
        tmp_path,
        [
            dict(linked, time="2023-11-14T22:13:21Z"),
            linked,
            dict(linked, title="提问：样例", details=[], safeHtmlItem=[]),
            dict(linked, header="Other activity"),
        ],
    )
    result = parse_web_archive(path)
    assert result.sessions == 2 and result.providers == ["gemini-web"]
    assert result.warnings == {
        "missing_activity_reply": 1,
        "missing_thread_id": 1,
        "unrecognized_record": 1,
    }
    assert "Never shown" not in str(result.events)
    first, answer, later, _ = sorted(
        [e for e in result.events if e.context["session_id"] == "demo"],
        key=lambda e: e.context["turn_index"],
    )
    assert first.t_start < later.t_start and answer.t_start == first.t_start
    assert answer.context["timestamp_status"] == "activity"
    assert answer.context["parent_message_id"] == first.context["message_id"]
    assert answer.content["text"] == "A & B"
    isolated = next(e for e in result.events if e.context["thread_id_source"] == "synthetic")
    assert isolated.content["text"] == "样例"
    assert isolated.context["identity_source"] == "synthetic"


def test_structured_gemini_and_visible_gaps(tmp_path):
    path = _write(
        tmp_path,
        {
            "id": "demo",
            "entries": [
                {"role": "user", "content": "Question"},
                {"role": "model", "id": "a", "parts": [{"text": "Answer"}]},
            ],
        },
    )
    warnings = {}
    q, a = parse_export_file(path, "auto", diagnostics=warnings)
    assert q.context["identity_source"] == "synthetic"
    assert a.context["role"] == "assistant" and a.content["text"] == "Answer"
    assert a.provenance.connector == "chat-history/gemini-web"
    assert warnings == {"missing_timestamp": 2, "missing_message_id": 1}


def test_cycles_or_dangling_links_cannot_invent_ancestry(tmp_path):
    tree = _tree()
    tree["mapping"]["q"]["parent"] = "a"
    tree["mapping"]["b"]["parent"] = "unknown"
    result = parse_web_archive(_write(tmp_path, tree))
    assert len(result.events) == 3
    assert result.warnings["parent_cycle"] == result.warnings["missing_parent"] == 1


def test_conflicting_native_id_is_never_silently_overwritten(tmp_path):
    modified = _tree()
    modified["mapping"]["q"]["message"]["content"]["parts"] = ["Replaced"]
    with pytest.raises(ArchiveError, match="archive_message_conflict"):
        parse_web_archive(_write(tmp_path, [_tree(), modified]))


@pytest.mark.parametrize(
    ("text", "code"),
    [
        (b'{"mapping":{}, "mapping":{}}', "duplicate_json_key"),
        (b'{"unknown":NaN}', "invalid_archive_json"),
        (b"PK broken", "invalid_archive_zip"),
        (b'{"secret":"private"', "invalid_archive_json"),
        (b"[]", "archive_no_visible_turns"),
        (
            b'{"id":"t","messages":[{"role":"assistant","text":"ignore"}]}',
            "archive_no_visible_turns",
        ),
    ],
)
def test_invalid_inputs_only_return_static_codes(tmp_path, text, code):
    path = tmp_path / "private"
    path.write_bytes(text)
    with pytest.raises(ArchiveError) as exc:
        parse_web_archive(path)
    assert str(exc.value) == code


@pytest.mark.parametrize("kind", ["traversal", "symlink", "duplicate", "unrelated", "large"])
def test_zip_refuses_unsafe_entries_and_expansion(tmp_path, monkeypatch, kind):
    path = tmp_path / "input.zip"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        name = {"traversal": "../conversations.json", "unrelated": "settings.json"}.get(
            kind, "conversations.json"
        )
        info = zipfile.ZipInfo(name)
        if kind == "symlink":
            info.external_attr = stat.S_IFLNK << 16
        bundle.writestr(info, json.dumps(_tree()))
        if kind == "duplicate":
            bundle.writestr("CONVERSATIONS.JSON", json.dumps(_tree()))
        if kind == "large":
            bundle.writestr("conversations-2.json", " " * 16384)
    if kind == "large":
        monkeypatch.setattr(archive, "MAX_UPLOAD_BYTES", path.stat().st_size + 1)
    code = {
        "duplicate": "duplicate_archive_member",
        "large": "archive_too_large",
        "unrelated": "archive_no_conversations_json",
    }.get(kind, "unsafe_archive_member")
    with pytest.raises(ArchiveError, match=code):
        parse_web_archive(path)
    assert list(tmp_path.iterdir()) == [path]


def test_regular_file_and_resource_limits(tmp_path, monkeypatch):
    path = _write(tmp_path, _tree())
    link = tmp_path / "link.json"
    link.symlink_to(path)
    with pytest.raises(ArchiveError):
        parse_web_archive(link)
    monkeypatch.setattr(archive, "_MAX_EVENTS", 2)
    with pytest.raises(ArchiveError, match="archive_too_large"):
        parse_web_archive(path)


def test_cli_ingests_device_bound_turns_once(tmp_path, capsys):
    path = _write(tmp_path, _tree())
    folder = tmp_path / "data"
    for source, expected in [("auto", "created"), ("chatgpt", "existing")]:
        assert main(["--data-dir", str(folder), "import-chat", "--source", source, str(path)]) == 0
        output = json.loads(capsys.readouterr().out)
        assert output[expected] == 3 and output["warnings"]["missing_timestamp"] == 1
    store = HubStore(folder)
    assert len(store.list_raw(agent=True)) == 3
    rows = store.list_raw(agent=False)
    assert len(rows) == 3
    assert all(row["context"]["session_id"] == "web~chatgpt~demo" for row in rows)


def test_claude_only_visible_blocks_can_become_imported_body(tmp_path):
    data = {
        "uuid": "session",
        "chat_messages": [
            dict(uuid="prompt", sender="human", text="Visible prompt"),
            dict(uuid="tools", sender="assistant", type="tool_result", text="Hidden output"),
            dict(
                uuid="hidden",
                sender="assistant",
                text="Hidden metadata",
                metadata={"is_visually_hidden_from_conversation": True},
            ),
            dict(
                uuid="ambiguous",
                sender="assistant",
                text="Hidden fallback",
                content=[dict(type="thinking", text="Hidden thought")],
            ),
            dict(
                uuid="response",
                sender="assistant",
                text="Hidden flat copy",
                content=[
                    dict(type="text", text="Visible response"),
                    dict(type="text", text="Hidden body", hidden=True),
                    dict(type="tool_result", text="Hidden tool output"),
                ],
            ),
        ],
    }
    result = parse_web_archive(_write(tmp_path, data))
    assert [event.content["text"] for event in result.events] == [
        "Visible prompt",
        "Visible response",
    ]
    assert "Hidden" not in repr(result) and "Hidden" not in repr(result.scope)
    assert result.warnings["empty_or_filtered"] == 3
