"""The owner audit is an opt-in diagnostic. It must never sync or repair a Hub."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from context_collectors import capture_audit, capture_coverage, capture_messages
from context_collectors.ai_chat import AIChatCollector, AIChatPaths
from context_collectors.chat import ChatInboxCollector
from context_collectors.registry import builtin_modules_config_path
from context_collectors.runtime import DirectHubSink, HubCheckpointStore
from context_hub.store import HubStore

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "audit_capture_coverage.py"
_MARKER = "unit-private"
_DAY = capture_audit.DAY


def _snapshot(folder):
    return {p.relative_to(folder): hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None
            for p in folder.rglob("*")}


def _audit(home, *args, code=1):
    before = _snapshot(home)
    run = subprocess.run(
        [sys.executable, "-IB", str(_SCRIPT), "--source-dir", str(home / "hub"), *map(str, args)],
        cwd=home, env={"HOME": str(home), "CFFIXED_USER_HOME": str(home), "PATH": "/nonexistent",
                       "RAWMEMORY_TELEMETRY_DISABLED": "1", "RAWMEMORY_UPDATE_CHECK_DISABLED": "1"},
        text=True, capture_output=True, timeout=30, check=False,
    )
    assert run.returncode == code, (run.stdout, run.stderr)
    assert run.stderr == ""
    assert str(home) not in run.stdout and _MARKER not in run.stdout and "sk-proj" not in run.stdout
    assert _snapshot(home) == before
    return json.loads(run.stdout)


def _write(path, at, *ids):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text("".join(json.dumps({
        "type": "user", "sessionId": _MARKER, "uuid": key, "timestamp": at,
        "message": {"role": "user", "content": _MARKER + " sk-proj-" + "T" * 36},
    }) + "\n" for key in ids))


@pytest.fixture
def archive(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    at = int(time.time() * 1000) - 3_600_000
    path = tmp_path / ".claude" / "projects" / f"{_MARKER}.jsonl"
    _write(path, at, "first")
    collector = AIChatCollector(paths=AIChatPaths(claude_projects=path.parent, enabled_providers={"claude"}))
    root = tmp_path / "hub"
    with closing(HubStore(root)) as store:
        assert collector.sync(DirectHubSink(store), HubCheckpointStore(store)).created == 1
    return root, path, at


def _claude(at):
    return ["--collector", "ai_chat", "--provider", "claude", "--since-ms", at, "--through-ms", at]


def test_cli_uses_only_selected_local_scope_without_creating_sidecars(archive):
    root, _, at = archive
    reply = _audit(root.parent, *_claude(at), "--daily")
    assert reply["status"] == "index_only"
    entry, = reply["channels"]
    assert entry == {"channel": "ai_chat", "provider": "claude", "status": "index_only",
                     "indexed_events": {"active": 1, "withdrawn": 0, "expired": 0, "utc_days_with_active_events": 1,
                                        "active_by_kind": {"chat_turn": 1}, "longest_empty_run_utc_days": 0,
                                        "utc_days_in_window": 1, "nonempty_utc_dates": [
                                            {"day_start_ms": at // _DAY * _DAY, "active": 1,
                                             "withdrawn": 0, "expired": 0}]}}
    reply = _audit(root.parent, *_claude(at), "--compare", code=0)
    row, = reply["channels"]
    assert row["status"] == reply["status"] == "observed_match"
    assert row["counts"] == dict(eligible=1, matched=1, deleted=0, time_only=0, unmatched=0)
    assert row["nonwithdrawn_compared"] == row["sources"]["fully_matched"] == 1
    assert _audit(root.parent, *_claude(at - 1), "--compare")["channels"][0]["status"] == "no_eligible_evidence"


def test_cli_reports_missing_receipts_and_withdrawals(archive):
    root, path, at = archive
    _write(path, at, "first", "lost")
    st = path.stat()
    with closing(HubStore(root)) as store:
        store.set_collector_checkpoint("ai_chat", f"claude:{path}", inode=st.st_ino, mtime_ns=st.st_mtime_ns,
                                       file_size=st.st_size, byte_offset=st.st_size)
    row, = _audit(root.parent, *_claude(at), "--compare")["channels"]
    assert row["status"] == "gaps"
    assert row["counts"] == dict(eligible=2, matched=1, time_only=1, deleted=0, unmatched=0)
    with closing(HubStore(root)) as store:
        store.delete_raw(store.list_raw()[0]["id"])
    row, = _audit(root.parent, *_claude(at), "--compare")["channels"]
    assert row["status"] == "gaps" and row["nonwithdrawn_compared"] == 1
    assert row["counts"] == dict(eligible=2, matched=0, deleted=1, time_only=0, unmatched=1)
    assert row["indexed_events"]["withdrawn"] == 1 and row["indexed_events"]["active"] == 0


def test_a_disappearing_tracked_transcript_prevents_false_green(archive):
    root, path, at = archive
    other = path.with_name("removed.jsonl")
    _write(other, at, "second")
    collector = AIChatCollector(paths=AIChatPaths(claude_projects=path.parent, enabled_providers={"claude"}))
    with closing(HubStore(root)) as store:
        assert collector.sync(DirectHubSink(store), HubCheckpointStore(store)).created == 1
        # A tracked file is now unavailable. The remaining identity still matches.
        other.unlink()
        reply = capture_coverage.report(root, ["ai_chat"], providers=["claude"], since_ms=at,
                                        through_ms=at, compare=True)
        assert reply["status"] == "review"
        row, = reply["channels"]
        assert row["status"] == "partial" and row["sources"]["previously_tracked_unseen"] == 1
        assert row["indexed_events"]["active"] == 2 and row["counts"]["matched"] == 1
        assert "removed" not in json.dumps(row)


def test_default_and_untracked_channels_never_discover_user_sources(archive, monkeypatch):
    root, _, at = archive

    def stop(*args, **kwargs):
        pytest.fail("default or unenrolled comparison started source discovery")

    monkeypatch.setattr(capture_audit, "compare_capture", stop)
    reply = capture_coverage.report(root, ["ai_chat"], providers=["claude"], since_ms=at, through_ms=at)
    assert reply["status"] == "index_only"
    reply = capture_coverage.report(root, ["ai_chat", "clipboard", "browser", "voice"], providers=["codex"],
                                    since_ms=at, through_ms=at, compare=True)
    assert len(reply["channels"]) == 4 and reply["status"] == "review"
    assert all(r["status"] == "no_comparable_source" and "counts" not in r for r in reply["channels"])


def test_dataless_source_is_not_opened_or_certified(archive, monkeypatch):
    root, path, at = archive
    monkeypatch.setattr(capture_audit, "is_placeholder", lambda p, _: path == p)
    original = Path.open

    def guarded(p, *args, **kwargs):
        if p == path:
            pytest.fail("read a cloud placeholder")
        return original(p, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded)
    reply = capture_coverage.report(root, ["ai_chat"], providers=["claude"], since_ms=at, through_ms=at,
                                    compare=True)
    row, = reply["channels"]
    assert row["status"] == "no_comparable_source" and row["sources"]["pending_or_changed"] == 1


def test_index_only_channels_count_utc_dates_and_hide_custom_names(tmp_path):
    start = _DAY * 19_998
    root = tmp_path / "hub"
    root.mkdir()
    namespace = "private.unit_private"
    with closing(sqlite3.connect(root / "hub.sqlite3")) as db:
        db.execute("""CREATE TABLE raw_events(source TEXT, connector TEXT, kind TEXT, t_start INTEGER,
                      deleted INTEGER, valid_until INTEGER)""")
        db.executemany("INSERT INTO raw_events VALUES (?, ?, 'unit-private', ?, ?, NULL)", [
            (src, "other", stamp, deleted)
            for src in ["window", "calendar.local", "notes.obsidian", "dev.github", "im.example", namespace]
            for stamp, deleted in [(start - 1, 0), (start, 1), (start + _DAY, 0), (start + _DAY + 1, 0)]
        ])
        db.execute("INSERT INTO raw_events VALUES ('other', 'chat-for-agent/example', 'example', ?, 0, NULL)", (start,))
        db.commit()
    report = _audit(tmp_path, "--collector", "window,calendar,notes,github,im,plugins",
                    "--plugin-source", namespace, "--since-ms", start, "--through-ms", start + _DAY,
                    "--compare", "--daily")
    assert namespace not in json.dumps(report) and report["status"] == "index_only"
    assert len(report["channels"]) == 6 and report["channels"][-1]["slot"] == 1
    for row in report["channels"]:
        assert row["status"] == "index_only"
        is_im = int(row["channel"] == "im")
        assert row["indexed_events"] == {
            "active": 1 + is_im, "withdrawn": 1, "expired": 0, "active_by_kind": {"other": 1 + is_im},
            "utc_days_with_active_events": 1 + is_im, "utc_days_in_window": 2, "longest_empty_run_utc_days": 1 - is_im,
            "nonempty_utc_dates": [{"day_start_ms": start, "active": is_im, "withdrawn": 1, "expired": 0},
                                   {"day_start_ms": start + _DAY, "active": 1, "withdrawn": 0, "expired": 0}],
        }


def test_cli_counts_all_reviewed_connectors_once_and_keeps_calendars_separate(tmp_path):
    from context_eval.bundled_connectors import BUNDLED_SOURCES

    root = tmp_path / "hub"
    root.mkdir()
    dedicated = ("calendar.local", "notes.obsidian", "dev.github")
    plugins = [ns for ns in BUNDLED_SOURCES.values() if ns not in dedicated]
    assert len(set(BUNDLED_SOURCES.values())) == 13 and len(plugins) == 10
    calendars = {ns for ns in plugins if ns.startswith("calendar.")}
    assert calendars == capture_coverage._CALENDAR_PLUGIN_SOURCES == {"calendar.lark"}
    at = 20_000 * _DAY
    with closing(sqlite3.connect(root / "hub.sqlite3")) as db:
        db.execute("""CREATE TABLE raw_events(source TEXT, connector TEXT, kind TEXT, t_start INTEGER,
                      deleted INTEGER, valid_until INTEGER)""")
        db.executemany("INSERT INTO raw_events VALUES (?,?,?,?,0,NULL)", [
            (ns, pid, "calendar_event" if ns.startswith("calendar.") else _MARKER, at)
            for pid, ns in BUNDLED_SOURCES.items()
        ])
        db.executemany("INSERT INTO raw_events VALUES (?,?,'task',?,?,?)", [
            ("calendar.lark", _MARKER, at, 0, None),
            ("calendar.lark", _MARKER, at, 1, None),
            ("calendar.lark", _MARKER, at, 0, at + 1),
            ("calendar.unreviewed", _MARKER, at, 0, None),
        ])
        db.commit()
    args = ["--since-ms", at, "--through-ms", at, "--compare"]
    local, = _audit(tmp_path, "--collector", "calendar", *args)["channels"]
    assert local["indexed_events"]["active_by_kind"] == {"calendar_event": 1}
    report = _audit(tmp_path, "--collector", "calendar,notes,github,plugins",
                    "--plugin-source", ",".join(plugins), "--plugin-source", "calendar.lark", *args)
    assert report["status"] == "index_only" and len(report["channels"]) == 13
    assert report["channels"][0] == local
    assert all(row["status"] == "index_only" and "sources" not in row for row in report["channels"])
    assert [row["slot"] for row in report["channels"][3:]] == list(range(1, 11))
    assert not any(ns in json.dumps(report) for ns in BUNDLED_SOURCES.values())
    for row, ns in zip(report["channels"], [*dedicated, *plugins], strict=True):
        assert row["indexed_events"]["active"] == (2 if ns == "calendar.lark" else 1)
    extra = report["channels"][3 + plugins.index("calendar.lark")]["indexed_events"]
    assert extra["expired"] == extra["withdrawn"] == 1
    (root / "privacy_pause.json").write_text('{"paused":true}')
    paused = _audit(tmp_path, "--collector", "plugins", "--plugin-source", "calendar.lark", *args, code=2)
    assert paused == {"since_ms": at, "through_ms": at, "status": "disabled_or_paused"}


@pytest.mark.parametrize("namespace", [
    "calendar", "calendar.local", "calendar.lark.private", "calendar.unreviewed", "Calendar.lark",
    "notes.manual", "notes.obsidian", "dev.github", "vault.private", "browser.history",
])
def test_plugin_selection_does_not_accept_lookalikes_or_reserved_sources(namespace):
    with pytest.raises(ValueError):
        list(capture_coverage._selections(["plugins"], [], ["calendar.lark", namespace]))


def test_expired_receipts_never_count_as_active_or_matched(archive):
    root, _, at = archive
    with closing(HubStore(root)) as store, store._tx(True) as db:
        db.execute("UPDATE raw_events SET valid_until=?", (at + 1,))
    row, = _audit(root.parent, *_claude(at), "--compare")["channels"]
    assert row["status"] == "gaps" and row["counts"]["unmatched"] == 1
    index = row["indexed_events"]
    assert index["active"] == 0 and index["expired"] == 1 and index["withdrawn"] == 0
    assert index["longest_empty_run_utc_days"] == 1 and not index["active_by_kind"]


@pytest.mark.parametrize("args", [
    (), ("--collector", _MARKER), ("--collector", "ai_chat"), ("--collector", "ai_chat", "--provider", _MARKER),
    ("--collector", "plugins", "--plugin-source", "vault"), ("--collector", "window", "--since-ms", "23"),
    ("--collector", "window", "--days", "91"), ("--collector", "window", "--unknown", _MARKER),
])
def test_invalid_selections_do_not_echo_input(tmp_path, args):
    assert _audit(tmp_path, *args, code=2) == {"status": "invalid_request"}


def test_unreviewed_calendar_manifest_cannot_enroll_itself_in_coverage(tmp_path):
    folder = tmp_path / "hub" / "plugins" / "demo"
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text('{"source_namespace":"calendar.unreviewed"}')
    response = _audit(tmp_path, "--collector", "plugins", "--plugin-source",
                      "calendar.lark,calendar.unreviewed", code=2)
    assert response == {"status": "invalid_request"}


def test_unavailable_index_never_bootstraps(tmp_path):
    for step in range(3):
        if step == 1:
            (tmp_path / "hub").mkdir()
            (tmp_path / "hub/hub.sqlite3").symlink_to(tmp_path / "other")
        if step == 2:
            (tmp_path / "hub/hub.sqlite3").unlink()
            (tmp_path / "hub/hub.sqlite3").touch()
            (tmp_path / "hub/hub.sqlite3-wal").write_text(_MARKER)
        reply = _audit(tmp_path, "--collector", "window", code=2)
        assert reply["status"] in {"archive_unavailable", "unavailable"}
        assert "indexed_events" not in json.dumps(reply)


def test_one_explicitly_chosen_message_archive_can_verify_its_own_receipts(tmp_path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    at = time.time_ns() // 1_000_000 - 3_600_000
    path = inbox / (_MARKER + ".jsonl")
    path.write_text("".join(json.dumps({"id": str(i), "timestamp": at + i, "sender": _MARKER,
                                         "session_id": _MARKER, "text": _MARKER + " example"}) + "\n"
                            for i in range(3)))
    root = tmp_path / "hub"
    with closing(HubStore(root)) as store:
        collector = ChatInboxCollector(inbox_dir=inbox)
        assert collector.sync(DirectHubSink(store), HubCheckpointStore(store)).created == 3
    args = ["--collector", "im", "--compare", "--since-ms", at, "--through-ms", at + 1]
    reply = _audit(tmp_path, *args)
    assert reply["channels"][0]["status"] == "index_only"
    reply = _audit(tmp_path, *args, "--im-archive", str(path), code=0)
    row, = reply["channels"]
    assert row["unit"] == "archive_message_identity" and row["status"] == "observed_match"
    assert row["counts"] == dict(eligible=2, matched=2, unmatched=0, deleted=0, time_only=0)
    assert row["indexed_events"]["active"] == 2
    with closing(HubStore(root)) as store:
        for event in store.list_raw():
            store.delete_raw(event["id"])
    row, = _audit(tmp_path, *args, "--im-archive", str(path))["channels"]
    assert row["status"] == "withdrawn_only"
    assert row["counts"]["deleted"] == 2 and row["nonwithdrawn_compared"] == 0
    path.write_text("{}")
    row, = _audit(tmp_path, *args, "--im-archive", str(path))["channels"]
    assert row["status"] == "no_comparable_source" and row["sources"]["pending_or_changed"] == 1


def test_selected_message_file_requires_explicit_opt_in_and_prior_checkpoint(archive, monkeypatch):
    root, path, at = archive

    def stop(*args, **kwargs):
        pytest.fail("untracked archive opened")

    monkeypatch.setattr(capture_messages, "parse_chat_export_file", stop)
    for channels, compare in [(["im"], False), (["voice"], True)]:
        with pytest.raises(ValueError):
            capture_coverage.report(root, channels, im_archive=path, compare=compare, since_ms=at, through_ms=at)
    result = capture_coverage.report(root, ["im"], im_archive=path, compare=True, since_ms=at, through_ms=at)
    row, = result["channels"]
    assert row["status"] == "no_comparable_source" and row["sources"]["untracked"] == 1


@pytest.mark.parametrize("location,value", [("privacy", "{"), ("privacy", '{"paused":"false"}'),
                                             ("modules", "{"), ("modules", '{"modules":{"ai_chat":{"enabled":1}}}'),
                                             ("browser", "{")])
def test_audit_never_repairs_invalid_consent(archive, location, value):
    root, _, at = archive
    path = {"privacy": root / "privacy_pause.json", "modules": builtin_modules_config_path(root),
            "browser": root / "browser_config.json"}[location]
    path.write_text(value)
    args = ["--collector", "browser"] if location == "browser" else _claude(at)
    reply = _audit(root.parent, *args, "--compare", code=2)
    assert reply["status"] in {"disabled_or_paused", "unavailable"}
    assert "indexed_events" not in json.dumps(reply)


def test_no_partial_results_if_consent_changes_or_bad_evidence(archive, monkeypatch):
    root, _, at = archive

    def run():
        return capture_coverage.report(root, ["ai_chat"], providers=["claude"], compare=True, since_ms=at, through_ms=at)

    raw = capture_audit.compare_capture(root, "ai_chat", provider="claude", since_ms=at, through_ms=at)
    monkeypatch.setattr(capture_audit, "compare_capture", lambda *args, **kwargs: raw)
    raw["sources"]["unexpected"] = _MARKER
    assert run()["status"] == "observed_match" and _MARKER not in json.dumps(run())
    raw["sources"]["untracked"] = 1
    assert run()["channels"][0]["status"] == "partial"
    del raw["sources"]["untracked"]
    for bad in [True, -1, 5, _MARKER]:
        raw["counts"]["matched"] = bad
        result = run()
        assert result["status"] == "unavailable" and result["channels"][0]["status"] == "comparison_failed"
        assert "indexed_events" not in json.dumps(result) and _MARKER not in json.dumps(result)
    raw["counts"]["matched"] = 1

    def pause(*args, **kwargs):
        (root / "privacy_pause.json").write_text('{"paused": true}')
        return raw

    monkeypatch.setattr(capture_audit, "compare_capture", pause)
    result = run()
    assert result["status"] == "disabled_or_paused" and "channels" not in result


def test_changed_index_and_absent_evidence_cannot_publish_a_success(archive, monkeypatch):
    root, _, at = archive

    def run():
        return capture_coverage.report(root, ["ai_chat"], providers=["claude"], compare=True, since_ms=at, through_ms=at)

    original = capture_audit.compare_capture
    monkeypatch.setattr(capture_audit, "compare_capture", lambda *args, **kwargs: None)
    row, = run()["channels"]
    assert row == {"channel": "ai_chat", "provider": "claude", "status": "comparison_failed"}

    def withdraw(*args, **kwargs):
        old = original(*args, **kwargs)
        with closing(HubStore(root)) as hub:
            hub.delete_raw(hub.list_raw()[0]["id"])
        return old

    monkeypatch.setattr(capture_audit, "compare_capture", withdraw)
    result = run()
    assert result["status"] == "unavailable"
    assert result["channels"] == [{"channel": "ai_chat", "provider": "claude", "status": "archive_changed"}]
