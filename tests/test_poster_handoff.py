"""The two fictional poster threads may exercise a real adapter without reclassifying exec."""

import json
import runpy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from context_collectors.ai_chat.parsers import parse_codex_file

TRIAL = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "scripts" / "try_work_inventory.py")
)


@pytest.fixture
def poster(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    workspace = root / "workspace"
    workspace.mkdir()
    home = root / "codex"
    folder = home / "sessions" / "2026" / "01" / "01"
    folder.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setenv("CODEX_HOME", str(home))
    (root / "bin").mkdir()
    binary = root / "bin" / "codex"
    binary.write_text("#!/bin/sh\nexit 1\n")
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(binary.parent))
    paths = []
    for index, (prompt, answer) in enumerate(TRIAL["POSTER"]):
        tid = str(uuid4())
        path = folder / f"rollout-sample-{tid}.jsonl"
        start = datetime.now(UTC) - timedelta(minutes=2 - index)
        meta = {"source": "exec", "thread_source": "user", "id": tid, "cwd": str(workspace)}
        messages = [
            {"type": "task_started"},
            {"type": "user_message", "message": prompt},
            {"type": "agent_message", "message": answer},
            {"type": "task_complete", "last_agent_message": answer},
        ]
        lines = [{"type": "session_meta", "payload": meta}]
        lines.extend(
            {"type": "event_msg", "payload": {"thread_id": tid, "turn_id": "t1", **msg}}
            for msg in messages
        )
        path.write_text(
            "".join(
                json.dumps({"timestamp": (start + timedelta(seconds=i)).isoformat(), **line}) + "\n"
                for i, line in enumerate(lines)
            )
        )
        paths.append(path)
    (root / "sample.txt").write_text(
        "".join(str(path.relative_to(home / "sessions")) + "\n" for path in paths)
    )
    return root, paths


@pytest.mark.parametrize("source", ["cli", "exec"])
def test_only_poster_replay_can_promote_the_two_user_initiated_exact_fixtures(poster, source):
    root, paths = poster
    for path in paths:
        path.write_text(path.read_text().replace('"source": "exec"', f'"source": "{source}"'))
    before = [path.read_bytes() for path in paths]
    handoffs = TRIAL["poster_example"](root)
    try:
        (item,) = handoffs.listing()["items"]
        view = handoffs.detail(item["id"])
        assert view["status"] == "agent" and view["can_dispatch"] and not view["attempts"]
        (target,) = [t for t in view["targets"]["items"] if t["mode"] == "original"]
        preview = handoffs.preview(item["id"], item["version"], target["handle"])
        assert preview["target"]["session_id"] == paths[0].stem[-36:]
        assert "只保留第二条" in preview["material"] and "回答 OK" not in preview["material"]
        assert [path.read_bytes() for path in paths] == before
        for path in paths:
            rows = parse_codex_file(path, project="湿地展板")
            assert {r.context["origin"] for r in rows} == {"exec": {"automation"}, "cli": {"user"}}[
                source
            ]
    finally:
        handoffs.hub.close()


@pytest.mark.parametrize("change", ["automation", "missing", "subagent", "answer", "renamed"])
def test_invalid_poster_sources_are_rejected_before_import(poster, change):
    root, paths = poster
    path = paths[1]
    if change == "renamed":
        other = path.with_name(f"rollout-sample-{uuid4()}.jsonl")
        path.rename(other)
        manifest = root / "sample.txt"
        manifest.write_text(manifest.read_text().replace(path.name, other.name))
    elif change == "answer":
        path.write_text(path.read_text().replace('"OK"', '"unexpected response"'))
    else:
        lines = path.read_text().splitlines()
        first = json.loads(lines[0])
        meta = first["payload"]
        if change == "automation":
            meta["thread_source"] = "automation"
        elif change == "missing":
            del meta["thread_source"]
        else:
            meta["parent_thread_id"] = str(uuid4())
        path.write_text("\n".join([json.dumps(first), *lines[1:]]) + "\n")
    with pytest.raises(ValueError):
        TRIAL["poster_example"](root)
    assert not (root / "local-board").exists()
