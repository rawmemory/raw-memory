"""Owner-selected visible transcript files. No real sites, profiles or credentials."""

from __future__ import annotations

import json
import shutil
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from context_collectors.ai_chat.archive import ArchiveError, parse_archive_data, parse_web_archive
from context_collectors.ai_chat.coverage import archive_coverage
from context_collectors.ai_chat.web_capture import WEB_HOSTS, WebObservation, save_turns, web_events
from context_collectors.cli import main
from context_eval.workbench import create_workbench_app
from context_hub.context_stream import RawContext
from context_hub.store import HubStore

BASE = "/api/channels/ai_chat/"
FILE = {"content-type": "application/octet-stream"}
T = 1_740_000_000_000


def visible(**overrides):
    return {
        "schema": "visible-chat-v1", "provider": "chatgpt", "host": "chatgpt.com",
        "session": "paper-07", "title": "Paper exhibit", "observed_at": T,
        "turns": [
            {"role": "user", "id": "q", "text": "Prepare a paper map for /workspace/birds"},
            {"role": "assistant", "id": "a", "text": "Start with the wetlands.", "at": T - 1000},
        ], **overrides,
    }


def official():
    return parse_archive_data([{
        "conversation_id": "paper-07", "title": "Wetlands", "current_node": "a",
        "mapping": {k: {
            "parent": None if not i else "q",
            "message": {"author": {"role": t["role"]}, "id": k, "create_time": T // 1000 - 100 + i,
                        "content": {"content_type": "text", "parts": [t["text"]]}},
        } for i, t in enumerate(visible()["turns"]) if (k := t["id"])},
    }])


@pytest.mark.parametrize("provider", sorted(WEB_HOSTS))
def test_manual_file_is_device_bound_partial_and_cannot_prove_browser_coverage(tmp_path, provider):
    sample = visible(provider=provider, host=sorted(WEB_HOSTS[provider])[0])
    parsed = parse_archive_data(sample)
    assert parsed.providers == [provider] and parsed.sessions == parsed.files == 1
    assert parsed.warnings["visible_page_only"] == 1 and len(parsed.events) == 2
    with closing(HubStore(tmp_path)) as hub:
        assert save_turns(hub, parsed.events)["created"] == 2
        assert save_turns(hub, parsed.events)["existing"] == 2
        for row in hub.list_raw():
            ctx = row["context"]
            assert ctx["session_id"] == f"web~{provider}~paper-07"
            assert ctx["capture_method"] == "archive" and ctx["manual_snapshot"] is True
            assert ctx["incomplete"] and not ctx.get("web_observed")
            assert row["privacy"]["device_bound"] and row["privacy"]["tier"] == "shareable"
            assert not row.get("project") and not ctx.get("signal_hints")
            if ctx["role"] == "user":
                assert row["actor"] == "unknown"
                assert ctx["timestamp_status"] == "observed_only"
            else:
                assert ctx["timestamp_status"] == "recorded"
        assert {r["role"] for r in RawContext(hub).snapshot()["items"]} == {"unknown", "agent"}
        assert archive_coverage(hub, parsed)["messages"]["matched"] == 0
        hub.rebuild_from_l0()
        hub.reconcile_projects()
        assert len(hub.list_raw()) == len(hub.list_raw(agent=True)) == 2
        assert all(not event.get("project") for event in hub.list_raw())
        assert save_turns(hub, parsed.events)["existing"] == 2


def test_manual_cannot_replace_original_and_replay_cannot_undo_withdrawal(tmp_path):
    with closing(HubStore(tmp_path)) as hub:
        assert save_turns(hub, official().events)["created"] == 2
        old = hub.list_raw()
        changed = visible()
        changed["turns"][1]["text"] = "A different ending"
        stats = save_turns(hub, parse_archive_data(changed).events)
        assert stats["conflicts"] == stats["existing"] == 1
        assert old == hub.list_raw()
        hub.delete_raw(old[0]["id"])
        assert save_turns(hub, parse_archive_data(visible()).events)["deleted_skipped"] == 1
        assert len(hub.list_raw()) == 1


def test_official_archive_can_fill_timing_after_manual_snapshot(tmp_path):
    with closing(HubStore(tmp_path)) as hub:
        assert save_turns(hub, parse_archive_data(visible()).events)["created"] == 2
        ids = {event["id"] for event in hub.list_raw()}
        save_turns(hub, official().events)
        rows = hub.list_raw()
        assert len(rows) == 2 and ids == {row["id"] for row in rows}
        assert all(row["context"]["timestamp_source"] == "message" for row in rows)
        assert ids == {r["id"] for r in hub.list_raw(agent=True)}
        assert archive_coverage(hub, official())["messages"]["matched"] == 0


@pytest.mark.parametrize("change", [
    {"provider": "unknown"}, {"host": "wrong.invalid"}, {"host": "claude.ai"},
    {"history": True}, {"observed_at": True}, {"observed_at": 1720000000}, {"observed_at": T * 3},
    {"privacy": "shareable"}, {"session": "../forbidden"}, {"session": "temporary"},
    {"project": "other"}, {"incomplete": False}, {"schema": "visible-chat-v2"}, {"turns": []},
    {"turns": [visible()["turns"][0]] * 2},
    {"turns": [{"role": "user", "text": str(i)} for i in range(501)]},
])
def test_bad_snapshot_cannot_fall_through_to_archive_or_assign_authority(change):
    with pytest.raises(ArchiveError):
        parse_archive_data(visible(**change))


@pytest.mark.parametrize("field, value", [
    ("role", "system"), ("role", "tool"), ("actor", "self"), ("index", 1), ("at", T + 600_000),
    ("images", []), ("html", "not text"), ("source", "browser"), ("pending", True),
    ("rendered_key", "bogus"), ("text", "x" * 60_001), ("text", "\x00"),
])
def test_unknown_turn_fields_are_rejected_before_writes(field, value):
    sample = visible()
    sample["turns"][-1][field] = value
    with pytest.raises(ArchiveError):
        parse_archive_data(sample)


def test_local_cli_never_spools_snapshot_and_checks_site_policy(tmp_path, capsys, monkeypatch):
    from context_collectors.runtime import HttpHubSink

    monkeypatch.setattr(HttpHubSink, "emit_batch", lambda *_: pytest.fail("Unexpected transport"))
    path = tmp_path / "conversation.json"
    path.write_text(json.dumps(visible()))
    root = tmp_path / "local"
    args = ["--data-dir", str(root)]
    cmd = ["import-chat", "--source", "auto", str(path)]
    assert main([*args, "--hub-url", "http://127.0.0.1:1", *cmd]) == 1
    assert "Omit --hub-url" in capsys.readouterr().err
    policy = root / "browser_config.json"
    for bad in ('{"blocked_domains":["chatgpt.com"]}', '{'):
        policy.write_text(bad)
        assert main([*args, *cmd]) == 1
        assert json.loads(capsys.readouterr().out)["errors"] == 1
    with closing(HubStore(root)) as store:
        assert not store.list_raw()
    policy.write_text("{}")
    assert main([*args, *cmd]) == 0
    assert json.loads(capsys.readouterr().out)["created"] == 2


def test_workbench_compare_does_not_write_and_pause_stops_new_import(tmp_path):
    payload = json.dumps(visible()).encode()
    with TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False)) as client:
        def post(path):
            return client.post(BASE + "archive" + path, content=payload, headers=FILE)

        result = post("/coverage")
        assert result.status_code == 200 and result.json()["warnings"]["visible_page_only"] == 1
        assert client.get(BASE + "sessions").json()["total_turns"] == 0
        pause = tmp_path / "privacy_pause.json"
        pause.write_text('{"paused":true}')
        assert post("").status_code == 423
        pause.unlink()
        assert post("").json()["created"] == 2
        assert post("").json()["existing"] == 2
        assert post("/coverage").json()["messages"]["matched"] == 0
        assert client.get(BASE + "sessions").json()["total_turns"] == 2


def test_duplicates_and_mixed_files_do_not_become_evidence(tmp_path):
    import zipfile

    p = tmp_path / "conversations.json"
    p.write_text(json.dumps(visible()).replace('"session":', '"session":"other","session":'))
    with pytest.raises(ArchiveError):
        parse_web_archive(p)
    archive = tmp_path / "conversations.zip"
    with zipfile.ZipFile(archive, "w") as writer:
        writer.writestr("conversations.json", json.dumps(visible()))
        writer.writestr("chats.json", json.dumps(visible()))
    with pytest.raises(ArchiveError):
        parse_web_archive(archive)


def test_file_preview_reports_local_duplicates_without_fabricating_web_activity(tmp_path, monkeypatch):
    parsed = parse_archive_data(visible())
    fields = {"new": 2, "existing": 0, "conflicts": 0, "deleted_skipped": 0}
    with closing(HubStore(tmp_path)) as hub:
        def preview(result):
            with monkeypatch.context() as patch:
                original = hub._tx

                def readonly(write=False, *args, **kwargs):
                    assert not write
                    return original(write, *args, **kwargs)

                patch.setattr(hub, "_tx", readonly)
                report = archive_coverage(hub, result)
                assert report["messages"]["matched"] == 0
                assert "paper-07" not in json.dumps(report)
                return report["manual_file"]

        assert preview(parsed) == fields
        assert not hub.list_raw()
        save_turns(hub, parsed.events)
        assert preview(parsed) == dict(fields, new=0, existing=2)
        changed = visible()
        changed["turns"][1]["text"] += " Another branch."
        assert preview(parse_archive_data(changed)) == dict(fields, new=0, existing=1, conflicts=1)
        hub.delete_raw(hub.list_raw()[0]["id"])
        assert preview(parsed) == dict(fields, new=0, existing=1, deleted_skipped=1)
        hub.rebuild_from_l0()
        assert preview(parsed) == dict(fields, new=0, existing=1, deleted_skipped=1)
        assert "manual_file" not in archive_coverage(hub, official())


def test_visible_windows_follow_shared_ids_not_observation_times(tmp_path):
    before, after = visible()["turns"]
    first = {"id": "one", "role": "assistant", "text": "Northern birds"}
    last = {"id": "four", "role": "user", "text": "Show the full map"}
    with TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False)) as client:
        for i, group in enumerate(([before, after], [after, last], [first, before])):
            payload = json.dumps(visible(turns=group, observed_at=T + i * 10_000)).encode()
            result = client.post(BASE + "archive", content=payload, headers=FILE)
            assert result.json()["created"] == (1 if i else 2)
        turns = client.get(BASE + "session/web~chatgpt~paper-07/turns").json()["turns"]
        assert [r["body_text"] for r in turns] == [t["text"] for t in (first, before, after, last)]
        assert [r["turn_index"] for r in turns] == list(range(4))
        assert all(r["manual_snapshot"] for r in turns)
        assert [r["actor"] for r in turns if r["role"] == "user"] == ["unknown", "unknown"]


@pytest.mark.parametrize("strong_first", [True, False])
def test_visible_withdrawal_applies_between_keyed_and_legacy_files(tmp_path, strong_first):
    common = {"provider": "kimi", "host": "kimi.com"}
    turn = {"text": "Cross-view synthetic map", "role": "user"}
    weak = parse_archive_data(visible(**common, turns=[turn]))
    strong = parse_archive_data(visible(**common, turns=[dict(turn, rendered_key="v" * 20)]))
    a, b = (strong, weak) if strong_first else (weak, strong)
    with closing(HubStore(tmp_path)) as hub:
        save_turns(hub, a.events)
        hub.delete_raw(hub.list_raw()[0]["id"])
        assert save_turns(hub, b.events) == {"deleted_skipped": 1}
        assert not hub.list_raw()
        assert archive_coverage(hub, b)["manual_file"]["deleted_skipped"] == 1
        hub.rebuild_from_l0()
        assert save_turns(hub, b.events) == {"deleted_skipped": 1}


@pytest.mark.parametrize("key", ["id", "pair", "rendered_key", "at", "truncated", "text"])
def test_explicit_nulls_are_not_valid_fields(key):
    sample = visible()
    sample["turns"][0].pop("id")
    sample["turns"][0][key] = None
    with pytest.raises(ArchiveError):
        parse_archive_data(sample)


def test_visible_files_cannot_be_wrapped_in_a_zip_or_mixed_into_official_records(tmp_path):
    import zipfile

    from context_collectors.ai_chat.coverage import parse_coverage_file

    p = tmp_path / "conversations.zip"
    with zipfile.ZipFile(p, "w") as f:
        f.writestr("conversations.json", json.dumps(visible()))
    for read in (parse_web_archive, parse_coverage_file):
        with pytest.raises(ArchiveError):
            read(p)
    other = {"uuid": "s", "chat_messages": [{"uuid": "a", "sender": "human", "text": "q"}]}
    for obj in ([other, visible()], {"conversations": [visible(), other]}):
        with pytest.raises(ArchiveError):
            parse_archive_data(obj)


@pytest.mark.parametrize("source", ["auto", "generic", "transcript"])
@pytest.mark.parametrize("version", ["visible-chat-v1", "visible-chat-v2"])
def test_visible_schema_cannot_be_read_as_an_owner_authored_generic_file(tmp_path, source, version):
    from context_collectors.ai_chat.parsers import parse_export_file

    sample = visible(
        schema=version, session_id="generic", messages=[{"role": "user", "text": "Another document."}]
    )
    path = tmp_path / "conversation.json"
    path.write_text(json.dumps(sample))
    with pytest.raises(ValueError):
        parse_export_file(path, source=source)


def test_reserved_slot_collision_and_missing_rows_fail_closed():
    first = {"role": "user", "text": "A", "rendered_key": "v" * 20}
    sample = visible(provider="kimi", host="kimi.com", turns=[first, dict(first, text="B")])
    for data in (sample, visible(turns=[None]), visible(turns=[0])):
        with pytest.raises(ArchiveError):
            parse_archive_data(data)


@pytest.mark.parametrize("first_id", [True, False])
def test_native_and_idless_versions_of_a_turn_only_match_in_the_same_slot(tmp_path, first_id):
    plain = {"role": "user", "text": "Check the wetland map"}
    no_id = parse_archive_data(visible(turns=[plain]))
    with_id = parse_archive_data(visible(turns=[dict(plain, id="s1")]))
    a, b = (with_id, no_id) if first_id else (no_id, with_id)
    with closing(HubStore(tmp_path)) as hub:
        save_turns(hub, a.events)
        assert archive_coverage(hub, b)["manual_file"]["existing"] == 1
        assert save_turns(hub, b.events) == {"existing": 1}
        assert len(hub.list_raw()) == 1
        hub.delete_raw(hub.list_raw()[0]["id"])
        assert archive_coverage(hub, b)["manual_file"]["deleted_skipped"] == 1
        assert save_turns(hub, b.events) == {"deleted_skipped": 1}
        assert not hub.list_raw()
        hub.rebuild_from_l0()
        assert save_turns(hub, b.events) == {"deleted_skipped": 1}


def test_distinct_stable_ids_and_repeated_equal_messages_remain_distinct(tmp_path):
    plain = {"role": "user", "text": "Check the wetland map"}
    a = parse_archive_data(visible(turns=[dict(plain, id="s1")]))
    b = parse_archive_data(visible(turns=[dict(plain, id="s2")]))
    with closing(HubStore(tmp_path)) as hub:
        save_turns(hub, a.events)
        hub.delete_raw(hub.list_raw()[0]["id"])
        assert save_turns(hub, b.events) == {"created": 1}
        repeat = parse_archive_data(visible(session="elsewhere", turns=[plain, plain]))
        assert save_turns(hub, repeat.events) == {"created": 2}
        assert save_turns(hub, repeat.events) == {"existing": 2}
        assert len(hub.list_raw()) == 3


def browser_turn(turn):
    web = visible(incomplete=True, turns=[dict(turn, index=0)])
    del web["schema"]
    return web_events(WebObservation.model_validate(web))


@pytest.mark.parametrize("delivery", ["archive", "web_native", "web_idless"])
def test_withdrawn_manual_snapshot_cannot_return_through_other_channels(tmp_path, delivery):
    original = visible()["turns"][0]
    plain = {k: v for k, v in original.items() if k != "id"}
    identified = delivery == "web_idless"
    first = parse_archive_data(visible(turns=[original if identified else plain]))
    if delivery == "archive":
        retry = official().events
    else:
        retry = browser_turn(plain if identified else original)
    with closing(HubStore(tmp_path / "first")) as hub:
        save_turns(hub, first.events)
        hub.delete_raw(hub.list_raw()[0]["id"])
        shutil.copytree(tmp_path / "first" / "raw", tmp_path / "cold" / "raw")
        assert save_turns(hub, retry)["deleted_skipped"] == 1
        assert all(row["context"]["role"] == "assistant" for row in hub.list_raw())
    with closing(HubStore(tmp_path / "cold")) as hub:
        hub.rebuild_from_l0()
        assert save_turns(hub, retry)["deleted_skipped"] == 1
        assert len(hub.list_raw()) == int(delivery == "archive")
        assert len(hub.list_raw(agent=True)) == int(delivery == "archive")
        assert all(r["context"]["role"] == "assistant" for r in hub.list_raw(agent=True))


@pytest.mark.parametrize("withdraw", [False, True])
def test_native_id_after_manual_snapshot_never_claims_a_second_id(tmp_path, withdraw):
    plain = {"role": "user", "text": "Next section"}
    first = browser_turn(dict(plain, id="s1"))
    second = browser_turn(dict(plain, id="s2"))
    with closing(HubStore(tmp_path)) as hub:
        save_turns(hub, parse_archive_data(visible(turns=[plain])).events)
        assert save_turns(hub, first)["aligned"] == 1
        if withdraw:
            hub.delete_raw(hub.list_raw()[0]["id"])
            assert save_turns(hub, first) == {"deleted_skipped": 1}
        assert save_turns(hub, second) == {"created": 1}
        assert len(hub.list_raw()) == 2 - int(withdraw)


@pytest.mark.parametrize("first_id", [False, True])
def test_repeated_manual_turns_align_by_slot_and_preserve_surviving_copy(tmp_path, first_id):
    plain = {"role": "user", "text": "Next section"}
    one = {"role": "assistant", "id": "anchor", "text": "First section"}
    two = {"role": "assistant", "id": "end", "text": "Last section"}
    weak = parse_archive_data(visible(turns=[plain, one, plain, two]))
    strong = parse_archive_data(visible(turns=[dict(plain, id="s1"), one, dict(plain, id="s2"), two]))
    first, retry = (strong, weak) if first_id else (weak, strong)
    with closing(HubStore(tmp_path)) as hub:
        assert save_turns(hub, first.events) == {"created": 4}
        assert archive_coverage(hub, retry)["manual_file"]["existing"] == 4
        assert save_turns(hub, retry.events) == {"existing": 4}
        hub.delete_raw(next(row["id"] for row in hub.list_raw() if row["context"]["turn_index"] == 0))
        expected = {"existing": 3, "deleted_skipped": 1}
        assert archive_coverage(hub, retry)["manual_file"] == dict(expected, new=0, conflicts=0)
        assert save_turns(hub, retry.events) == expected
        assert len(hub.list_raw()) == 3


def test_expired_older_row_does_not_count_as_a_usable_match(tmp_path):
    common = {"provider": "kimi", "host": "kimi.com"}
    turn = {"text": "Check the wetland map", "role": "user"}
    with closing(HubStore(tmp_path)) as hub:
        a = parse_archive_data(visible(**common, turns=[dict(turn, rendered_key="v" * 20)]))
        b = parse_archive_data(visible(**common, turns=[turn]))
        save_turns(hub, a.events)
        with hub._tx(True) as db:
            db.execute("UPDATE raw_events SET valid_until=? WHERE source='ai_chat'", (T + 1000,))
        assert archive_coverage(hub, b)["manual_file"]["deleted_skipped"] == 1
        assert save_turns(hub, b.events) == {"deleted_skipped": 1}


def test_file_check_counts_only_without_creating_or_migrating_a_store(tmp_path, capsys, monkeypatch):
    import sqlite3

    from context_collectors.runtime import HttpHubSink

    monkeypatch.setattr(HttpHubSink, "emit_batch", lambda *_: pytest.fail("unexpected network"))
    root = tmp_path / "store"
    path = tmp_path / "sensitive-filename.json"
    args = ["--data-dir", str(root), "check-chat", str(path)]
    path.write_text(json.dumps(visible()))

    def check(command=None, expected=0):
        assert main(command or args) == expected
        result = capsys.readouterr()
        assert not result.err
        assert all(s not in result.out for s in ("paper-07", "Paper exhibit", "wetlands", str(tmp_path), path.name))
        return json.loads(result.out)

    first = check()
    assert first["status"] == "file_only" and first["type"] == "visible-chat-v1"
    assert first["turns"] == 2 and first["recorded_times"] == 1 and first["attachments"] == 0
    assert first["roles"] == {"assistant": 1, "user": 1} and first["native_ids"] == 2
    assert "comparison" not in first and not root.exists()
    refused = check([*args[:2], "--hub-url", "http://127.0.0.1:1", *args[2:]], 1)
    assert refused["status"] == "local_only" and not root.exists()
    root.mkdir()
    db = root / "hub.sqlite3"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE raw_events(id TEXT PRIMARY KEY)")
    initial = db.read_bytes()
    assert check()["status"] == "file_only"
    assert db.read_bytes() == initial
    assert list(root.iterdir()) == [db]
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE ai_turn_aliases(alias_hash TEXT PRIMARY KEY, raw_id TEXT)")
        conn.execute("CREATE TABLE ai_withdrawn_keys(source_hash TEXT PRIMARY KEY)")
    initial = db.read_bytes()
    assert check()["status"] == "file_only"
    assert db.read_bytes() == initial
    db.unlink()
    with closing(HubStore(root)) as store:
        save_turns(store, parse_archive_data(visible()).events)
    before = db.read_bytes()
    report = check()
    assert report["status"] == "compared"
    assert report["comparison"]["manual_file"]["existing"] == 2
    assert report["comparison"]["messages"]["matched"] == 0
    assert db.read_bytes() == before
    path.write_text("not a valid document")
    assert check(expected=1) == {"status": "invalid_file"}


def test_cli_handles_reference_and_official_file_counts_without_content(tmp_path, capsys):
    path = tmp_path / "chosen.json"
    args = ["--data-dir", str(tmp_path / "hub"), "check-chat", str(path)]
    samples = [
        ({"schema": "ai-chat-reference-v1", "sessions": [
            {"session_id": "water", "provider": "chatgpt", "messages": [{"role": "user", "text": "pond"}]},
        ]}, "ai-chat-reference-v1"),
        ([{"uuid": "water", "chat_messages": [{"uuid": "a", "sender": "human", "text": "pond"}]}], "archive"),
    ]
    for sample, schema in samples:
        path.write_text(json.dumps(sample))
        assert main(args) == 0
        got = capsys.readouterr()
        assert "water" not in got.out and "pond" not in got.out and not got.err
        result = json.loads(got.out)
        assert result["type"] == schema and result["turns"] == 1 and result["sessions"] == 1
        assert result["status"] == "file_only" and "comparison" not in result
    assert not (tmp_path / "hub").exists()
