"""Verify the independent CLI history without touching any actual account."""

from __future__ import annotations

import json
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from context_collectors.ai_chat import AIChatCollector, discover_default_paths
from context_collectors.capture_audit import compare_capture
from context_collectors.runtime import (
    DirectHubSink,
    HubCheckpointStore,
    default_device_id,
    run_collector,
)
from context_hub.context_stream import RawContext
from context_hub.session_host import marker
from context_hub.store import HubStore

CLI = "antigravity_cli"
OPTS = (
    "CONTEXT_ANTIGRAVITY_BRAIN_DIR",
    "CONTEXT_ANTIGRAVITY_EXTRA_BRAIN_DIRS",
    "CONTEXT_ANTIGRAVITY_SESSION_ROOTS",
)
NOW = datetime.now(UTC) - timedelta(hours=2)
TEXT = "Remember the final choice of a green cover. See /workspace/not-a-project"


@pytest.fixture
def home(tmp_path, monkeypatch):
    for env in OPTS:
        monkeypatch.delenv(env, raising=False)
    folder = tmp_path / "home"
    folder.mkdir()
    monkeypatch.setenv("HOME", str(folder))
    return folder


def brain(home, *, desktop=False):
    return home / ".gemini" / ("antigravity" if desktop else "antigravity-cli") / "brain"


def path(root, session="fiction"):
    return root / session / ".system_generated" / "logs" / "transcript.jsonl"


def step(index, text, *, seconds=None, kind="USER_INPUT"):
    return {
        "step_index": index,
        "type": kind,
        "created_at": (NOW + timedelta(seconds=index if seconds is None else seconds)).isoformat(),
        "source": "MODEL" if kind == "PLANNER_RESPONSE" else "USER_EXPLICIT",
        "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>" if kind == "USER_INPUT" else text,
    }


def append(file, *records):
    file.parent.mkdir(parents=True, exist_ok=True)
    with file.open("a") as output:
        for row in records:
            output.write(json.dumps(row) + "\n")


def collector(home, *only):
    paths = discover_default_paths(home)
    if only:
        paths.enabled_providers = set(only)
    return AIChatCollector(paths)


def sync(hub, reader):
    result = run_collector(reader, DirectHubSink(hub), HubCheckpointStore(hub))
    assert result.status == "ok"
    return result


def test_cli_and_desktop_same_native_session_and_step_never_collide(home, tmp_path):
    reader = collector(home)
    root = tmp_path / "store"
    with closing(HubStore(root)) as hub:
        assert sync(hub, reader).created == 0
        append(path(brain(home, desktop=True)), step(0, "An independent desktop task"))
        log = path(brain(home))
        append(log, step(0, TEXT), step(1, "Accepted", kind="PLANNER_RESPONSE"))
        cli = reader.doctor()["providers"][CLI]
        assert cli["device_bound"] and "local_only" not in cli
        assert cli["available"] and cli["files"] == cli["total_files"] == 1
        result = sync(hub, reader)
        assert result.created == 3 and result.provider_counts[CLI] == 2
        assert sync(hub, reader).created == 0
        data = {r["content"]["text"]: r for r in hub.list_raw()}
        desk = data["An independent desktop task"]
        user = data[TEXT]
        assert user["actor"] == "unknown" and user["context"]["role"] == "user"
        assert user["provenance"]["connector"] == "chat-history/antigravity-cli"
        assert user["context"]["session_id"] != desk["context"]["session_id"] == "fiction"
        assert user["context"]["native_session_id"] == "fiction"
        assert desk["actor"] == "self" and desk["privacy"]["tier"] == "shareable"
        for row in (user, data["Accepted"]):
            assert row["privacy"]["tier"] == "shareable" and row["privacy"]["device_bound"]
            assert not row.get("project") and not row["context"].get("cwd")
            assert row["context"]["origin"] == "unknown"
            assert not row["context"].get("signal_hints")
            assert row["context"]["provider"] == "antigravity-cli"
        assert {r["text"]: r["role"] for r in RawContext(hub).snapshot()["items"]} == {
            "An independent desktop task": "self", TEXT: "unknown", "Accepted": "agent",
        }
        assert sync(hub, collector(home, "antigravity")).sources_scanned == 1
        assert sync(hub, collector(home, CLI)).sources_scanned == 1

    result = compare_capture(root, "ai_chat", days=7, settle_minutes=10, provider=CLI)
    assert result["status"] == "compared" and result["provider"] == CLI
    assert result["counts"]["matched"] == result["sources"]["fully_matched"] == 2
    assert result["sources"]["order_matched"] == 2 and result["sources"]["files"] == 1
    assert not any(v in json.dumps(result) for v in ("fiction", str(home), TEXT))
    other = compare_capture(root, "ai_chat", days=7, settle_minutes=10, provider="antigravity")
    assert other["counts"]["matched"] == 1


def test_only_replay_marked_outputs_are_suppressed_across_restarts(home, tmp_path):
    root = tmp_path / "store"
    log = path(brain(home))
    append(log, step(0, "<raw_memory_headless_dream>\nPrivate summary"))
    with closing(HubStore(root)) as hub:
        assert sync(hub, collector(home, CLI)).created == 0
        assert HubCheckpointStore(hub).get("ai_chat", f"{CLI}:{log}")["byte_offset"] == log.stat().st_size
    append(log, step(1, "Restricted", kind="PLANNER_RESPONSE"), step(2, TEXT), step(3, marker("fiction")))
    with closing(HubStore(root)) as hub:
        assert sync(hub, collector(home, CLI)).created == 1
    append(log, step(4, "Local receipt", kind="PLANNER_RESPONSE"), step(5, "Additional question"))
    with closing(HubStore(root)) as hub:
        assert sync(hub, collector(home, CLI)).created == 1
        assert {e["content"]["text"] for e in hub.list_raw()} == {TEXT, "Additional question"}
        assert {r["text"]: r["role"] for r in RawContext(hub).snapshot()["items"]} == {
            TEXT: "unknown", "Additional question": "unknown",
        }


@pytest.mark.parametrize("env", OPTS)
def test_explicit_root_configuration_never_broadens_to_cli_history(home, tmp_path, monkeypatch, env):
    append(path(brain(home)), step(0, TEXT))
    monkeypatch.setenv(env, str(tmp_path / "unused"))
    reader = collector(home)
    assert not reader.doctor()["providers"].get(CLI, {}).get("available")
    with closing(HubStore(tmp_path / "store")) as hub:
        assert sync(hub, reader).created == 0


@pytest.mark.parametrize("node", [".gemini", "antigravity-cli", "brain", "fiction", ".system_generated",
                                  "logs", "transcript.jsonl"])
def test_cli_requires_real_directories_and_a_regular_file(home, tmp_path, node):
    outsider = tmp_path / "outside"
    file = path(brain(home))
    append(file, step(0, TEXT))
    component = next(part for part in [file, *file.parents] if part.name == node)
    component.rename(outsider)
    component.symlink_to(outsider, target_is_directory=outsider.is_dir())
    reader = collector(home, CLI)
    with closing(HubStore(tmp_path / "store")) as hub:
        assert sync(hub, reader).created == 0
        assert not reader.doctor()["providers"].get(CLI, {}).get("available")


def test_cli_reused_steps_stay_distinct_and_withdrawal_survives_replay(home, tmp_path):
    file = path(brain(home))
    append(file, step(0, "Initial request"), step(0, "Amended request", seconds=60))
    root = tmp_path / "store"
    reader = collector(home, CLI)
    with closing(HubStore(root)) as hub:
        assert sync(hub, reader).created == 2
        entries = {e["content"]["text"]: e for e in hub.list_raw()}
        assert len(entries) == 2
        report = compare_capture(root, "ai_chat", days=7, settle_minutes=10, provider=CLI)
        assert report["sources"]["reused_steps"] == 1 and report["counts"]["matched"] == 2
        hub.delete_raw(entries["Amended request"]["id"])
        old = file.read_bytes()
        file.rename(file.with_suffix(".old"))
        file.write_bytes(old)
        assert not sync(hub, reader).created
        assert [r["content"]["text"] for r in hub.list_raw()] == ["Initial request"]
        result = compare_capture(root, "ai_chat", days=7, settle_minutes=10, provider=CLI)
        assert result["counts"]["deleted"] == result["counts"]["matched"] == 1


def test_local_archive_does_not_borrow_active_project_or_turn_quotes_into_workspace_evidence(home, tmp_path):
    from context_hub.context_brief import build_brief
    from context_hub.todo_board import TodoBoard

    root = tmp_path / "store"
    file = path(brain(home))
    append(file, step(0, "FEN-27 请帮我把草案改为蓝色，文件在 /workspace/paper/report.txt。"),
           step(1, "已提交，请你确认明天是否发布。", kind="PLANNER_RESPONSE"))
    with closing(HubStore(root)) as hub:
        hub.ingest_event({
            "source": "ai_chat", "kind": "chat_turn", "actor": "self",
            "context": {"role": "user", "origin": "user", "session_id": "unrelated"},
            "content": {"text": "An independent session"}, "project": "unrelated",
            "device_id": default_device_id(), "t_start": int(NOW.timestamp() * 1000) - 1000,
            "provenance": {"connector": "chat-history/fixture", "source_id": "other:1"},
            "privacy": {"tier": "shareable"},
        })
        assert sync(hub, collector(home, CLI)).created == 2

        def check():
            rows = [r for r in hub.list_raw() if r["provenance"]["connector"] == "chat-history/antigravity-cli"]
            assert len(rows) == 2
            for event in rows:
                assert not event.get("project") and not event.get("episode_id")
                assert not event["context"].get("project_inferred")
                assert not event.get("anchors")
            assert "FEN-27" not in json.dumps(build_brief(hub))
            item, = [r for r in RawContext(hub).snapshot()["items"] if "FEN-27" in r["text"]]
            assert item["role"] == "unknown" and not item.get("project")
            todo = TodoBoard(hub)
            while todo.scan()["more"]:
                pass
            assert "FEN-27" not in json.dumps(todo.listing())

        check()
        hub.rebuild_from_l0()
        hub.reconcile_projects()
        check()


def test_cli_parent_namespace_survives_subagent_restart(home, tmp_path):
    child = path(brain(home), "child-fiction")
    append(child, {"type": "SYSTEM_MESSAGE", "content": "[Message] sender=parent-8888 content=Example"},
           step(0, TEXT))
    root = tmp_path / "store"
    with closing(HubStore(root)) as hub:
        assert sync(hub, collector(home, CLI)).created == 1
    append(child, step(1, "Acknowledged", kind="PLANNER_RESPONSE"))
    with closing(HubStore(root)) as hub:
        assert sync(hub, collector(home, CLI)).created == 1
        for row in hub.list_raw():
            assert row["context"]["parent_session_id"] == "antigravity-cli:parent-8888"
            assert row["context"]["is_subagent"] and row["context"]["origin"] == "subagent"
            assert row["actor"] != "self" and row["privacy"]["tier"] == "shareable" and row["privacy"]["device_bound"]


@pytest.mark.parametrize("mode", ["alias", "shared", "explicit"])
def test_desktop_roots_must_never_promote_cli_input(home, tmp_path, monkeypatch, mode):
    primary = brain(home)
    desktop = brain(home, desktop=True)
    append(path(primary), step(0, TEXT))
    if mode == "alias":
        desktop.parent.mkdir(exist_ok=True)
        desktop.symlink_to(primary, target_is_directory=True)
    elif mode == "explicit":
        monkeypatch.setenv(OPTS[0], str(primary))
    reader = collector(home)
    if mode == "shared":
        reader.paths.antigravity_brain = primary
    with closing(HubStore(tmp_path / "store")) as hub:
        assert sync(hub, reader).created == 1
        user, = hub.list_raw()
        assert user["actor"] == "unknown" and user["privacy"]["tier"] == "shareable" and user["privacy"]["device_bound"]
        assert user["context"]["provider"] == "antigravity-cli"
        reader.paths.enabled_providers = {"antigravity"}
        assert not reader.doctor()["providers"]["antigravity"]["available"]
        assert sync(hub, reader).sources_scanned == 0


def test_cli_rejects_hardlinks_and_honors_caps(home, tmp_path):
    file = path(brain(home), "fiction-0")
    append(file, step(0, "Discard"))
    (tmp_path / "other").hardlink_to(file)
    append(path(brain(home), "fiction-1"), step(0, "One"))
    append(path(brain(home), "fiction-2"), step(0, "Two"))
    reader = collector(home, CLI)
    reader.max_files_per_provider = 1
    check = reader.doctor()["providers"][CLI]
    assert check["total_files"] == 2 and check["files"] == 1
    with closing(HubStore(tmp_path / "store")) as hub:
        assert sync(hub, reader).created == 1
        reader.max_files_per_provider = None
        assert sync(hub, reader).created == 1
        assert {r["content"]["text"] for r in hub.list_raw()} == {"One", "Two"}


@pytest.mark.parametrize("env", OPTS)
def test_empty_scope_never_enables_cli(home, tmp_path, monkeypatch, env):
    append(path(brain(home)), step(0, TEXT))
    monkeypatch.setenv(env, "")
    with closing(HubStore(tmp_path / "store")) as hub:
        assert sync(hub, collector(home)).created == 0


def test_direct_import_cannot_relabel_standalone_input_as_human(home, tmp_path, capsys):
    from context_collectors.cli import main

    file = path(brain(home))
    append(file, step(0, TEXT))
    root = tmp_path / "data"
    for src, field in (("antigravity", "created"), ("auto", "existing"), (CLI, "existing")):
        assert main(["--data-dir", str(root), "import-chat", "--source", src, str(file)]) == 0
        assert json.loads(capsys.readouterr().out)[field] == 1
        with closing(HubStore(root)) as hub:
            e, = hub.list_raw()
            assert e["actor"] == "unknown" and e["privacy"]["tier"] == "shareable"
            assert e["context"]["session_id"] == "antigravity-cli:fiction"
            assert e["privacy"]["device_bound"] and len(hub.list_raw(agent=True)) == 1
    with closing(HubStore(root)) as hub:
        assert not sync(hub, collector(home, CLI)).created
        assert len(hub.list_raw()) == 1


def test_no_cli_file_ever_spooled_for_http_delivery(home, tmp_path, monkeypatch, capsys):
    from context_collectors.cli import main
    from context_collectors.runtime import HttpHubSink

    file = path(brain(home))
    append(file, step(0, TEXT))
    root = tmp_path / "data"
    sink = HttpHubSink("http://127.0.0.1:1", spool_dir=root / "spool")

    def reject(*args, **kwargs):
        pytest.fail("Unbound CLI history must not enter transport or shared replay.")

    monkeypatch.setattr(HttpHubSink, "emit_batch", reject)
    with closing(HubStore(root)) as hub:
        cp = HubCheckpointStore(hub)
        result = collector(home, CLI).sync(sink, cp)
        assert result.sources_scanned == 0 and result.gaps[CLI]["local_store_required"] == 1
        assert not cp.get("ai_chat", f"{CLI}:{file}")
    argv = ["--data-dir", str(root), "--hub-url", sink.hub_url, "--token", "fixture", "import-chat"]
    assert main([*argv, "--source", "antigravity", str(file)]) == 1
    assert "Omit --hub-url" in capsys.readouterr().err
    assert not list((root / "spool").glob("*.jsonl"))
