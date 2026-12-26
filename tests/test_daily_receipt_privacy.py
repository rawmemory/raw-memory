"""Operational receipts must not become an ungoverned second memory."""

from __future__ import annotations

import io
import json
import urllib.error
from contextlib import closing
from pathlib import Path

import pytest

from context_hub import dream_runner as daily
from context_hub.atomic_io import atomic_write_json, atomic_write_text
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.models import now_ms
from context_hub.store import HubStore

MARK = "GroveLedgerWithdrawn"
MODEL = "LarchModelReply"
GOAL = "TundraOwnerGoal"
CONFIG = {
    "model_tier": "standard",
    "openai_compat": {"base_url": "http://127.0.0.1:1/v1", "model": "fixture"},
}


def _seed(hub, marker=MARK):
    return hub.ingest_event({
        "source": "ai_chat", "kind": "chat_turn", "actor": "self",
        "t_start": now_ms() - 1_800_000, "project": "grove",
        "content": {"title": marker, "text": f"Always use the signed release manifest for {marker}."},
        "privacy": {"tier": "shareable"}, "provenance": {"connector": "fixture", "source_id": marker},
    })


@pytest.fixture
def library(tmp_path, monkeypatch, connect_test_agents):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setattr(daily, "_which_cli", lambda name: "/synthetic/codex" if name == "codex" else None)
    monkeypatch.setattr(daily, "resolve_cli_model_for_stage", lambda *a, **kw: ("fixture", "low"))
    with closing(HubStore(tmp_path / "hub", initialize_memory=True)) as hub:
        connect_test_agents(hub.data_dir, "codex")
        yield hub, _seed(hub)


def _answer(row):
    proof = {"evidence_ids": [row["event"]["id"]], "project": "grove"}
    return {
        "summary": MODEL,
        "episodes": [{
            **proof, "episode_id": row["episode_id"], "title": MARK, "summary": f"Confirm {MARK}.",
        }],
        "memories": [{
            **proof, "title": "Release rule", "kind": "workflow", "body": f"Use the {MARK} manifest.",
        }],
    }


def _check_receipts(hub, result):
    assert result["run"]["finished_at"]
    receipts = [result, hub.list_dream_runs()]
    with hub._tx(False) as db:
        receipts.extend(dict(row) for row in db.execute("SELECT * FROM curation_runs"))
    for folder in ("dream_runs", "diagnostics"):
        for path in (hub.data_dir / folder).rglob("*"):
            if path.is_file():
                assert path.stat().st_mode & 0o077 == 0
                receipts.append(path.read_text())
    assert not any(needle in str(receipts) for needle in (MARK, GOAL, MODEL))


def _run(hub, runner, **kwargs):
    return daily.run_daily_dream(
        hub, runner_override=runner, goal=GOAL, force=True, config_override=CONFIG, **kwargs,
    )


@pytest.mark.parametrize("status", ["succeeded", "http_error", "invalid_output", "timeout", "withdrawal"])
def test_loopback_receipt_excludes_the_prompt_and_raw_response(library, monkeypatch, status):
    hub, row = library
    calls = []

    def request(req, **kwargs):
        prompt = req.data.decode()
        assert MARK in prompt and GOAL in prompt
        calls.append(1)
        if status == "http_error":
            raise urllib.error.HTTPError(req.full_url, 403, MODEL, {}, io.BytesIO(MODEL.encode()))
        if status == "timeout":
            raise TimeoutError(MODEL)
        if status == "withdrawal":
            hub.update_raw_privacy(row["event"]["id"], "local_only")
        response = MODEL if status == "invalid_output" else json.dumps(_answer(row))
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": response}}]}).encode())

    monkeypatch.setattr(daily, "_open_model_request", request)
    result = _run(hub, "openai_compat", max_stale_retries=1)
    assert calls == [1]
    expected = {"succeeded": "", "http_error": "auth_required", "withdrawal": "stale_inventory"}
    assert result["run"]["error_code"] == expected.get(status, status)
    assert result["ok"] == (status == "succeeded")
    _check_receipts(hub, result)
    if status == "succeeded":
        assert result["run"]["memories_added"] == 1
        hub.delete_raw(row["event"]["id"])
        _check_receipts(hub, result)


@pytest.mark.parametrize("status", ["failed", "invalid_output", "runner_failed", "succeeded"])
def test_cli_does_not_keep_stdout_stderr_or_exceptions(library, monkeypatch, status):
    hub, row = library

    def invoke(*args, **kwargs):
        assert MARK in kwargs["prompt_text"]
        if status == "runner_failed":
            raise OSError(MODEL)
        body = json.dumps(_answer(row)) if status == "succeeded" else MODEL
        return int(status == "failed"), body, f"provider echoed {MARK}", False, "fixture", {}

    monkeypatch.setattr(daily, "_run_cli_with_model_fallback", invoke)
    result = _run(hub, "codex")
    assert result["run"]["error_code"] == (status if status != "succeeded" else "")
    detail = Path(result["run"]["log_path"]).read_text()
    assert ("FINAL" if status == "succeeded" else "codex") in detail
    _check_receipts(hub, result)


def test_plan_keeps_counts_without_goals_or_model_instructions(library, monkeypatch):
    hub, row = library
    prompts = []

    def invoke(*args, **kwargs):
        prompts.append(kwargs["prompt_text"])
        payload = {
            "goal_interpretation": MODEL, "execution_strategy": "single_lightweight",
            "episode_plan": [{
                "episode_id": row["episode_id"], "action": "extract_deep",
                "reason": MARK, "focus_lens": MODEL,
            }],
            "custom_extraction_instructions": [GOAL],
        } if len(prompts) == 1 else _answer(row)
        return 0, json.dumps(payload), MODEL, False, "fixture", {}

    monkeypatch.setattr(daily, "_run_cli_with_model_fallback", invoke)
    result = daily.run_daily_dream(
        hub, runner_override="codex", goal=GOAL, config_override={"model_tier": "skill_auto"},
    )
    assert result["ok"] and len(prompts) == 2 and MODEL in prompts[1]
    plan = json.loads((Path(result["run"]["brief_path"]).parent / "plan.json").read_bytes())
    assert plan["counts"]["extract_deep"] == 1
    _check_receipts(hub, result)


@pytest.mark.parametrize("success", [True, False])
def test_vertex_receipt_only_keeps_usage_and_status(library, monkeypatch, success):
    hub, row = library
    monkeypatch.setattr(daily, "has_vertex_adc_credentials", lambda: True)
    monkeypatch.setattr(daily, "resolve_vertex_config", lambda *a, **kw: {
        "project": "fixture", "location": "local", "model": "vertex-synthetic",
    })

    def respond(**kwargs):
        assert MARK in kwargs["user_prompt"]
        if not success:
            raise RuntimeError("rate limit 429 " + MODEL)
        return _answer(row), {"prompt_tokens": 50, "completion_tokens": 10, "extra": MODEL}

    monkeypatch.setattr(daily, "call_vertex_ai_json", respond)
    result = _run(hub, "vertex_ai")
    assert result["status"] == ("succeeded" if success else "rate_limited")
    if success:
        assert result["run"]["input_tokens"] == 50
    _check_receipts(hub, result)


def test_manual_prepare_is_separate_and_only_its_own_withdrawal_invalidates_it(library, monkeypatch):
    hub, row = library
    original = daily.prepare_daily_dream_brief(hub)
    files = [Path(original[key]) for key in ("brief_path", "manifest_path")]
    saved = {path: path.read_bytes() for path in files}
    assert MARK in files[0].read_text()
    assert all(path.stat().st_mode & 0o077 == 0 for path in files)
    unrelated = _seed(hub, "SeparateRelease")
    hub.delete_raw(unrelated["event"]["id"])
    monkeypatch.setattr(daily, "_run_cli_with_model_fallback", lambda *a, **kw: (
        0, json.dumps(_answer(row)), MODEL, False, "fixture", {},
    ))
    result = _run(hub, "codex")
    assert result["ok"]
    assert Path(result["run"]["brief_path"]).parent != files[0].parent
    assert all(path.read_bytes() == content for path, content in saved.items())
    with pytest.raises(ValueError, match="rollback"), hub.batch_write():
        hub.delete_raw(row["event"]["id"])
        raise ValueError("rollback")
    assert all(path.read_bytes() == content for path, content in saved.items())
    hub.delete_raw(row["event"]["id"])
    assert not any(path.exists() for path in files)
    _check_receipts(hub, result)


def _old_run(hub):
    """Recreate the prior daily writer's file names, ordering, permissions and ledger."""
    prepared = daily.prepare_daily_dream_brief(hub)
    index = Path(prepared["manifest_path"])
    brief = Path(prepared["brief_path"])
    old = json.loads(index.read_text())
    old.pop("checksum")
    old.pop("prepared_sha256")
    atomic_write_json(index, old)
    run = hub.start_dream_run(run_key=prepared["run_key"], runner_kind="codex")
    log = index.parent / "runner_codex.log"
    summary = index.parent / "runner.log"
    plan = index.parent / "plan.json"
    atomic_write_text(log, f"--- STDOUT (test) ---\n{MODEL}")
    atomic_write_text(summary, f"=== codex SUCCEEDED ===\n{MODEL}")
    atomic_write_json(plan, {
        "execution_strategy": "single_lightweight", "goal_interpretation": GOAL,
        "episode_plan": [{"episode_id": prepared["episode_ids"][0]}], "counts": {"extract_deep": 1},
    })
    hub.finish_dream_run(
        run["id"], status="succeeded", summary=MODEL, plan_summary=GOAL,
        brief_path=str(brief), log_path=str(log), error_message=MARK,
    )
    return [index, brief, log, summary, plan]


def test_explicit_legacy_withdrawal_retries_after_io_failure(library, monkeypatch):
    hub, row = library
    files = _old_run(hub)
    index, brief, log, _, _ = files
    folder = index.parent
    manual = folder / "owner.md"
    manual.write_text("Owner annotation")
    checkpoint = folder.parent / "backfill-synthetic" / "plan.json"
    atomic_write_json(checkpoint, {"run_key": "backfill-synthetic", "note": "Resume later"})
    (folder / "runner_gemini.log").symlink_to(manual)
    (folder / "runner_agy.log").hardlink_to(manual)
    before = {p: p.read_bytes() for p in [manual, checkpoint]}
    with closing(HubStore(hub.data_dir)) as reopened:
        assert reopened.list_dream_runs()[0]["summary"] == MODEL
    assert all(p.is_file() for p in files)
    original = Path.unlink

    def fail_log(path, *args, **kwargs):
        if path == log:
            raise PermissionError("test interruption")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_log)
        with pytest.raises(PermissionError, match="test interruption"):
            hub.delete_raw(row["event"]["id"])
    assert index.exists() and log.exists() and brief.exists()
    with closing(HubStore(hub.data_dir, read_only=True)) as reader:
        assert reader.list_dream_runs()[0]["summary"] == ""
        assert index.exists()
    with closing(HubStore(hub.data_dir)) as writer:
        assert not any(p.exists() for p in files)
        assert list(writer._withdrawal_pending) == []
        with writer._tx() as db:
            assert not db.execute("SELECT 1 FROM withdrawal_jobs").fetchone()
    assert all(p.read_bytes() == data for p, data in before.items())
    assert (folder / "runner_gemini.log").is_symlink()
    assert (folder / "runner_agy.log").samefile(manual)


def test_external_edits_are_not_automatically_erased(library):
    hub, row = library
    prepared = daily.prepare_daily_dream_brief(hub)
    brief = Path(prepared["brief_path"])
    brief.write_text("I replaced this document with my own notes.")
    hub.update_raw_privacy(row["event"]["id"], "local_only")
    assert brief.read_text() == "I replaced this document with my own notes."
    assert not Path(prepared["manifest_path"]).exists()


def test_manual_brief_with_only_an_older_file_keeps_the_original_withdrawal_boundary(library, monkeypatch):
    hub, row = library
    monkeypatch.setattr(daily, "_run_cli_with_model_fallback", lambda *a, **kw: (
        0, json.dumps(_answer(row)), MODEL, False, "fixture", {},
    ))
    assert _run(hub, "codex")["ok"]
    prepared = daily.prepare_daily_dream_brief(hub)
    brief = Path(prepared["brief_path"])
    raw_id = row["event"]["id"]
    assert raw_id not in prepared["valid_evidence_ids"]
    assert MARK in brief.read_text()
    hub.delete_raw(raw_id)
    assert not brief.exists() and not Path(prepared["manifest_path"]).exists()


@pytest.mark.parametrize("label", ["assistant_suggested", "observed", "unknown", None])
def test_daily_unconfirmed_decision_cannot_replace_or_reappear_as_memory(library, label):
    hub, row = library
    ms = MarkdownMemoryStore(hub.data_dir / "memory")
    prior = ms.upsert_card(
        project="grove", title="Release review", body="Keep the existing policy.",
        kind="decision", author="autodream:test",
    )
    raw = row["event"]["id"]
    parsed = _answer(row)
    parsed["decisions"] = [{
        "project": "grove", "topic": prior.title, "statement": "Proposed alternative.",
        "authority": label, "evidence_ids": [raw], "supersedes_decision_id": prior.id,
    }]
    parsed["retract_decision_ids"] = [prior.id]
    brief = daily.prepare_daily_dream_brief(hub, save_brief=False)
    daily._apply_structured_dream_payload(
        hub, parsed=parsed, brief=brief, curator_agent="autodream:test", allow_local_only=False,
    )
    assert brief["pending_review"] == 1
    assert brief["_committed"]["decisions_added"] == brief["_committed"]["memories_added"] == 0
    assert [c.sha256 for c in ms.list_cards()] == [prior.sha256]
    candidate, = ms.list_cards(status="needs_review")
    assert candidate.kind == "decision" and candidate.evidence_ids == [raw]
    assert candidate.tags == ["assistant_suggested" if label == "assistant_suggested" else "observed"]
    assert not candidate.supersedes


@pytest.mark.parametrize("order", [0, 1])
def test_merging_subbatches_keeps_the_less_certain_decision(order):
    proposals = [
        ({"decisions": [{"topic": "Same", "statement": "Same", "evidence_ids": [ref],
                          "authority": label}]}, set(), {ref})
        for ref, label in [("ev_a", "assistant_suggested"), ("ev_b", "user_confirmed")]
    ]
    merged = daily._merge_dream_payloads(proposals if order else list(reversed(proposals)))
    candidate, = merged["decisions"]
    assert candidate["authority"] == "assistant_suggested"
    assert set(candidate["evidence_ids"]) == {"ev_a", "ev_b"}
