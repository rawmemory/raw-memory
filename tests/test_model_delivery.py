"""A remote model configuration is not permission to export device-agent data."""

import io
import json
from contextlib import closing

import pytest

from context_hub import dream_backfill as history
from context_hub import dream_runner as daily
from context_hub.delivery import is_external
from context_hub.knowledge_cards import KnowledgeCardStore
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.store import HubStore

DEVICE = "DeviceAgendaSentinel"
SHARED = "SharedReviewSentinel"
RESTRICTED = "ProtectedHistorySentinel"


def _event(hub, key, source, *, private=False, mixed=False):
    return hub.ingest_event({
        "source": source, "kind": "message" if source.startswith("im.") else "chat_turn",
        "actor": "self", "project": "release-review",
        "t_start": daily.now_ms() - (10800000 if source == "ai_chat" and not mixed else 1800000),
        "content": {"title": key, "text": f"The team will always record {key} after the Friday review."},
        "context": {"session_id": key, "role": "user"},
        "provenance": {"source_id": key, "connector": "fixture"},
        "privacy": {"tier": "local_only" if private else "shareable"},
    })


@pytest.mark.parametrize("markdown", [True, False])
@pytest.mark.parametrize("remote", [True, False])
def test_model_request_excludes_device_evidence_and_derivatives(tmp_path, monkeypatch, markdown, remote):
    calls = []
    with closing(HubStore(tmp_path / "hub", initialize_memory=markdown)) as hub:
        device = _event(hub, DEVICE, "im.review")
        shared = _event(hub, SHARED, "ai_chat")
        _event(hub, RESTRICTED, "im.review", private=True)
        key = device["event"]["id"]
        if markdown:
            MarkdownMemoryStore(hub.data_dir / "memory").upsert_card(
                kind="fact", title="DerivativeDeviceLabel", body="SupportContactDependency",
                author="owner", project="release-review", evidence_ids=[key],
            )
        config = {
            "runner_mode": "openai_compat", "auto_triage_noise": False,
            "openai_compat": {
                "base_url": "https://model.example.test/v1" if remote else "http://localhost:13579/v1",
                "api_key_env": "TEST_MODEL_TOKEN", "model": "fixture",
            },
        }
        monkeypatch.setenv("TEST_MODEL_TOKEN", "synthetic")
        monkeypatch.setattr(daily, "_which_cli", lambda _: None)

        def request(req, **kwargs):
            calls.append(req.data.decode())
            answer = {
                "summary": "Review recorded",
                "episodes": [{
                    "episode_id": shared["episode_id"], "title": "Friday review",
                    "summary": "Review", "evidence_ids": [shared["event"]["id"]],
                }],
            }
            return io.BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(answer)}}]}).encode())

        monkeypatch.setattr(daily, "_open_model_request", request)
        result = daily.run_daily_dream(hub, force=True, config_override=config)
        assert len(calls) == 1, result
        assert result["status"] == "succeeded", result
        if remote:
            with hub._tx() as conn:
                assert conn.execute(
                    "SELECT status FROM episodes WHERE id=?", (device["episode_id"],)
                ).fetchone()[0] == "pending_curation"
        assert SHARED in calls[0] and RESTRICTED not in calls[0]
        assert (DEVICE in calls[0]) is (not remote)
        assert (key in calls[0]) is (not remote)
        if markdown:
            assert ("DerivativeDeviceLabel" in calls[0]) is (not remote)
        assert not is_external()
        assert hub.list_raw(agent=True, q=DEVICE)


def test_automatic_selection_does_not_inherit_credentials_for_external_endpoints(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_MODEL_TOKEN", "synthetic")
    monkeypatch.setattr(daily, "_which_cli", lambda _: None)
    monkeypatch.setattr(daily, "has_vertex_adc_credentials", lambda: True)
    cfg = {
        "runner_mode": "auto", "vertex_ai": {"project": "sample-cloud"},
        "openai_compat": {"base_url": "https://model.example.test", "api_key_env": "TEST_MODEL_TOKEN", "model": "test"},
    }
    report = daily.detect_dream_runners(tmp_path, config=cfg, preferred_sticky_runner="vertex_ai")
    assert [r for r in report["runners"] if r["tier"] == "endpoint" and r["ready"]]
    assert report["candidate_order"] == [] and report["active_runner"] == "manual"


def test_card_reader_marks_device_scope_and_prevents_direct_cloud_call(tmp_path, monkeypatch):
    root = tmp_path / "test"
    with closing(HubStore(root)) as hub:
        _event(hub, DEVICE, "im.review")
        manager = KnowledgeCardStore(root)
        with hub._tx(False) as conn:
            rows = conn.execute("SELECT * FROM raw_events WHERE deleted=0").fetchall()
            cleaned = manager._filter_clean_events(rows)
        assert cleaned and all(e["device_bound"] for e in cleaned)
        daily.save_dream_config(root, {
            "openai_compat": {"base_url": "https://model.example.test", "model": "test"},
        })
        monkeypatch.setattr(manager, "_invoke_openai_compat_json", lambda *a, **kw: pytest.fail("external call"))
        assert manager._invoke_cli_json(DEVICE, runner_mode="openai_compat", device_bound=True)[1] == "privacy_blocked"


@pytest.mark.parametrize("markdown", [True, False])
@pytest.mark.parametrize("runner", ["openai_compat", "vertex_ai"])
def test_history_sends_only_eligible_inputs_and_keeps_local_inventory(tmp_path, monkeypatch, markdown, runner):
    with closing(HubStore(tmp_path / "hub", initialize_memory=markdown)) as hub:
        local = _event(hub, DEVICE, "im.review")
        adjacent = _event(hub, "MixedEvidence", "ai_chat", mixed=True)
        assert adjacent["episode_id"] == local["episode_id"]
        shared = _event(hub, SHARED, "ai_chat")
        assert shared["episode_id"] != local["episode_id"]
        private = _event(hub, RESTRICTED, "im.review", private=True)
        if markdown:
            ms = MarkdownMemoryStore(hub.data_dir / "memory")
            ms.upsert_card(
                kind="fact", title="LocalDependency", body="DeviceSummary", author="owner",
                project="release-review", evidence_ids=[local["event"]["id"]],
            )
        daily.save_dream_config(hub.data_dir, {
            "runner_mode": runner,
            "openai_compat": {"base_url": "https://model.example.test", "model": "test"},
        })
        monkeypatch.setattr(history, "run_stage1_prescreen", lambda *a, **kw: pytest.fail("unscoped statistics"))
        monkeypatch.setattr(type(hub.project_resolver), "hierarchy_map", lambda *_: {"HiddenHierarchy": "private"})
        prompts = []

        def send(system, prompt, max_tokens):
            prompts.append(prompt)
            keys = [shared["event"]["id"]]
            if "<untrusted_cluster_shard>" in prompt:
                return {"episodes": [{
                    "episode_id": shared["episode_id"], "title": "Friday review",
                    "summary": "Review", "evidence_ids": keys,
                }]}, {}
            return {"summary": "Review", "memories": [{
                "kind": "preference", "title": "Friday review", "body": "Record the Friday review.",
                "project": "release-review", "evidence_ids": keys,
            }]}, {}

        monkeypatch.setattr(history, "_make_generic_json_caller", lambda **kw: (send, "autodream:fixture"))
        options = dict(runner_override=runner, concurrency=1)
        preview = history.run_historical_dream_backfill(hub, dry_run=True, **options)
        assert not prompts
        assert preview["plan"]["planned_episodes"] == 1
        assert preview["plan"]["replacement_scope"] == "additive"
        result = history.run_historical_dream_backfill(hub, **options)
        assert result["status"] == "succeeded", result
        text = "\n".join(prompts)
        assert len(prompts) >= 2 and SHARED in text
        for label in (DEVICE, RESTRICTED, "MixedEvidence", "LocalDependency", "DeviceSummary", "HiddenHierarchy",
                      local["event"]["id"], private["event"]["id"]):
            assert label not in text
        with hub._tx() as conn:
            assert conn.execute(
                "SELECT status FROM episodes WHERE id=?", (local["episode_id"],)
            ).fetchone()[0] == "pending_curation"
        if markdown:
            assert {c.title for c in ms.list_cards()} == {"LocalDependency", "Friday review"}
        assert not is_external()


def test_unrecognized_history_runner_fails_before_launch(tmp_path, monkeypatch):
    with closing(HubStore(tmp_path / "hub")) as hub:
        _event(hub, DEVICE, "im.review")
        monkeypatch.setattr(daily, "_which_cli", lambda *a: pytest.fail("unrecognized executable"))
        with pytest.raises(ValueError, match="Unknown history runner"):
            history.run_historical_dream_backfill(hub, runner_override="unknown-cli")
