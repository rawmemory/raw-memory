"""Cross-check file-authoritative history and retention against real local writers."""

from __future__ import annotations

import json
import os
import time
from contextlib import closing
from pathlib import Path

import pytest
from test_file_historical_backfill import Caller, ingest, run
from test_file_historical_backfill import hub as hub
from test_voice_fast_path_and_dream_resilience import _dialogue_clip

from context_hub import dream_backfill, dream_runner, voice_fast_path
from context_hub.delivery import external_delivery
from context_hub.evidence_visibility import withheld_project_refs
from context_hub.md_profiles import profile_view
from context_hub.models import DynamicFocusItem, ProjectProfileIn, UserProfileIn, now_ms
from context_hub.store import HubStore


def test_markdown_backfill_hides_parent_and_focus_without_legacy_tables(hub):
    store, ms = hub
    caller = Caller(*ingest(store, 1))
    ingest(store, 2, project="hidden-parent", tier="local_only")
    caller.output["project_profiles"][0]["parent_project"] = "hidden-parent"
    caller.output["user_profile"]["dynamic_focus"] = [
        {"text": "Restricted focus", "project": "hidden-parent"},
        {"text": "Visible focus", "project": "orchard"},
    ]
    result = run(store, caller)
    assert result["committed"]["project_profiles"] == 1
    assert result["committed"]["user_profile_updated"]
    parent = ms.get_card("proj_orchard")
    user = ms.get_card("user_profile")
    assert profile_view(parent)["parent_project"] is None
    assert "hidden-parent" not in parent.body + user.body and "Restricted focus" not in user.body
    assert [item["project"] for item in profile_view(user)["dynamic_focus"]] == ["orchard"]


def test_markdown_empty_parent_is_a_clear_and_retained_parent_is_rechecked(hub):
    store, ms = hub
    owner = ProjectProfileIn(project="orchard", display_name="Orchard", parent_project="umbrella")
    store.upsert_project_profile(owner)
    omitted = owner.model_copy(update={"parent_project": None})
    assert store.upsert_project_profile(omitted)["parent_project"] == "umbrella"
    ingest(store, 1, project="umbrella", tier="local_only")
    with store._tx() as conn:
        cleaned = dream_backfill._sanitize_backfill_project_parents(store, conn, [omitted])
    assert cleaned[0].parent_project == ""
    assert store.upsert_project_profile(cleaned[0])["parent_project"] is None
    assert "umbrella" not in ms.get_card("proj_orchard").body


def test_markdown_hidden_profile_and_device_only_pointer_on_unprojected_writer(hub):
    store, ms = hub
    source, _ = ingest(store, 1, project="evidence-only", tier="local_only")
    ms.upsert_project_readme(
        project="restricted-doc", display_name="Restricted project", evidence_ids=[source],
        summary="Not an agent profile", author="autodream:test",
    )
    store.ingest_event({
        "id": "ev_device_note", "kind": "note", "source": "notes.manual", "actor": "self",
        "project": "device-scoped", "t_start": now_ms(), "content": {"text": "Synthetic note"},
        "privacy": {"tier": "shareable", "device_bound": True},
        "provenance": {"connector": "fixture", "source_id": "device-bound"},
    })
    focus = UserProfileIn(dynamic_focus=[DynamicFocusItem(text="Review", project="restricted-doc")])
    with store._tx(True) as conn:
        assert dream_backfill._sanitize_backfill_user_profile_focus(store, conn, focus) is None
        assert not withheld_project_refs(conn, {"device-scoped"}, markdown_withheld=set())
        with external_delivery():
            assert withheld_project_refs(conn, {"device-scoped"}, markdown_withheld=set()) == {"device-scoped"}


def _prune(data_dir):
    return dream_runner.prune_old_dream_runs(data_dir, now_s=time.time() + 60 * 86_400)


def test_retention_rechecks_all_siblings_before_unlinking_any(tmp_path):
    folder = tmp_path / "run"
    folder.mkdir()
    first, edited = folder / "first.md", folder / "last.md"
    first.write_text("first")
    edited.write_text("initial")
    snapshot = {p: p.lstat() for p in (first, edited)}
    identity = folder.lstat()
    edited.write_text("changed after scan")
    future = time.time() + 10
    os.utime(edited, (future, future))
    with pytest.raises(OSError, match="changed"):
        dream_runner._remove_recorded_files(folder, identity, snapshot)
    assert first.read_text() == "first"
    assert edited.read_text() == "changed after scan"


def test_daily_and_voice_retention_do_not_displace_each_other(tmp_path, monkeypatch):
    from test_wave3u_sem_stepper_and_hygiene import _make_run_dir

    data_dir = tmp_path / "hub"
    root = data_dir / "dream_runs"
    now = time.time()
    day = _make_run_dir(root, "daily-2026-11-21", now - 3600)
    voices = [_make_run_dir(root, f"voice-fast-{i}", now - 60 + i) for i in range(15)]
    monkeypatch.setattr(dream_runner, "detect_dream_runners", lambda *_a, **_kw: {"runners": [], "candidate_order": []})
    with closing(HubStore(data_dir)) as store:
        assert dream_runner.run_daily_dream(store, runner_override="manual")["ok"]
    assert day.is_dir() and all(v.is_dir() for v in voices)
    voice_fast_path._prune_old_fast_path_run_dirs(data_dir, keep=2)
    assert day.is_dir() and [v for v in voices if v.exists()] == voices[-2:]


def test_completed_history_is_eligible_but_manual_report_and_open_plan_are_preserved(hub):
    store, _ = hub
    caller = Caller(*ingest(store, 1))
    result = run(store, caller)
    report = Path(result["report_path"])
    root = report.parent.parent
    plan = root / "backfill-open"
    plan.mkdir()
    (plan / "plan.json").write_text(json.dumps({"run_key": plan.name}))
    note = root / "daily-owner"
    note.mkdir()
    (note / "brief.md").write_text(f"# {note.name}\n")
    original = report.read_bytes()
    report.write_bytes(original + b"Owner edit\n")
    assert _prune(store.data_dir)["pruned"] == 0
    report.write_bytes(original)
    machine_report = report.with_suffix(".json")
    machine_original = machine_report.read_bytes()
    machine_report.write_text(json.dumps({**json.loads(machine_original), "note": "Owner edit"}))
    assert _prune(store.data_dir)["pruned"] == 0
    machine_report.write_bytes(machine_original)
    cleaned = _prune(store.data_dir)
    assert cleaned["pruned_names"] == [report.parent.name]
    assert not report.parent.exists()
    assert (note / "brief.md").is_file() and (plan / "plan.json").is_file()


@pytest.mark.parametrize("change", ["prepare", "unknown", "symlink", "edited", "none"])
def test_daily_retention_matches_recorded_attempts_only(tmp_path, monkeypatch, change):
    monkeypatch.setattr(dream_runner, "detect_dream_runners", lambda *_a, **_kw: {"runners": [], "candidate_order": []})
    with closing(HubStore(tmp_path / "hub")) as store:
        result = dream_runner.run_daily_dream(store, runner_override="manual")
        assert result["ok"]
        receipt = next((store.data_dir / "dream_runs").glob("*/drun_*/receipt.json"))
        folder = receipt.parent.parent
        if change == "prepare":
            dream_runner.prepare_daily_dream_brief(store, run_key=folder.name)
            assert (folder / "brief.md").is_file()
        elif change == "unknown":
            (receipt.parent / "owner.md").write_text("Owner notes")
        elif change == "symlink":
            (receipt.parent / "runner.log").symlink_to(receipt)
        elif change == "edited":
            receipt.write_text(json.dumps({**json.loads(receipt.read_bytes()), "owner": "modified"}))
            future = time.time() + 60
            os.utime(receipt, (future, future))
        result = _prune(store.data_dir)
        assert result["pruned"] == int(change == "none")
        assert folder.exists() == (change != "none")


def test_voice_retention_requires_completed_unchanged_output(tmp_path):
    with closing(HubStore(tmp_path / "hub")) as store:
        _dialogue_clip(store, sid="fixture", turn1="先检查模拟案例。", turn2="收到，下一步核对日志。", age_minutes=20)
        result = voice_fast_path.run_voice_fast_path(store, runner_fn=lambda *_args: {}, force=True)
        folder = store.data_dir / "dream_runs" / result["run_key"]
        marker = folder / "completion.json"
        assert set(json.loads(marker.read_bytes())["files"]) == {"brief.md"}
        assert marker.stat().st_mode & 0o077 == 0
        brief = folder / "brief.md"
        untracked = folder.parent / "voice-fast-untracked"
        untracked.mkdir()
        (untracked / "brief.md").write_text("Keep this owner's note")
        initial = brief.read_bytes()
        brief.write_text("Owner's changes")
        assert _prune(store.data_dir)["pruned"] == 0
        brief.write_bytes(initial)
        assert _prune(store.data_dir)["pruned_names"] == [folder.name]
        assert (untracked / "brief.md").is_file()
