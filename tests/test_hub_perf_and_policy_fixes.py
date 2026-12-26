"""Regression tests for Wave 2 Hub performance, policy consistency, skills, onboarding, and restore fixes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub.api import create_app
from context_hub.cli import main as cli_main
from context_hub.curation_rules import (
    _resolve_default_builtin_skill_path,
    get_skill_entry,
    list_all_skills,
    load_curator_skill,
    load_knowledge_skill,
    save_skill_entry,
)
from context_hub.dream_runner import run_daily_dream, save_dream_config
from context_hub.knowledge_cards import KnowledgeCardStore
from context_hub.models import CurationBatchIn, Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import (
    _RAW_EMPTY_CONTENT_PRED_SQL,
    _RAW_SECRET_LEAK_PRED_SQL,
    HubStore,
)


def _make_event(
    *,
    source: str,
    source_id: str,
    title: str,
    text: str,
    t_start: int | None = None,
    privacy_tier: str = "shareable",
    pii_tags: list[str] | None = None,
    project: str | None = None,
) -> RawEventIn:
    ts = t_start if t_start is not None else now_ms()
    return RawEventIn(
        source=source,
        kind="note",
        t_start=ts,
        t_end=ts,
        project=project,
        content={"title": title, "text": text},
        provenance=Provenance(connector="test_conn", source_id=source_id),
        privacy=Privacy(tier=privacy_tier, pii_tags=pii_tags or []),
    )


# ---------------------------------------------------------------------------
# 1. /api/v2/context/health query optimization, index plans, parity & caching
# ---------------------------------------------------------------------------
def test_context_health_indexes_parity_and_cache_invalidation(tmp_path: Path, monkeypatch) -> None:
    store = HubStore(tmp_path)
    ts = now_ms() - 60_000

    # Normal event + empty content event + forced secret-tier leak row
    ev_ok = store.ingest_event(
        _make_event(
            source="ai_chat",
            source_id="ok-1",
            title="Design Note",
            text="We use covering indexes for fast health queries.",
            t_start=ts,
            project="proj-perf",
        )
    )
    ev_empty = store.ingest_event(
        _make_event(
            source="notes.obsidian",
            source_id="empty-1",
            title="placeholder",
            text="placeholder",
            t_start=ts + 1000,
        )
    )
    ev_secret = store.ingest_event(
        _make_event(
            source="clipboard",
            source_id="sec-1",
            title="Clipboard note",
            text="ordinary text",
            t_start=ts + 2000,
        )
    )
    # Simulate an empty-content row and a leaked secret tag on a non-local_only row directly in SQLite
    with store._tx(True) as conn:
        conn.execute(
            "UPDATE raw_events SET title = '   ', body_text = '' WHERE id = ?",
            (ev_empty["event"]["id"],),
        )
        row = conn.execute(
            "SELECT event_json FROM raw_events WHERE id = ?",
            (ev_secret["event"]["id"],),
        ).fetchone()
        payload = json.loads(row["event_json"])
        payload["privacy"] = {"tier": "shareable", "pii_tags": ["openai_key"]}
        conn.execute(
            "UPDATE raw_events SET privacy_tier = 'shareable', event_json = ? WHERE id = ?",
            (json.dumps(payload, separators=(",", ":")), ev_secret["event"]["id"]),
        )

    store.commit_curation_batch(
        CurationBatchIn(
            curator_agent="tester",
            decisions=[
                {
                    "project": "proj-perf",
                    "topic": "health_indexes",
                    "statement": "Use partial and covering indexes for context health.",
                    "evidence_ids": [ev_ok["event"]["id"]],
                }
            ],
        )
    )

    # Verify covering & partial index plans (and decisions-first plan for dec_stats)
    with store._tx(False) as conn:
        idx_names = {r[1] for r in conn.execute("PRAGMA index_list(raw_events)").fetchall()}
        assert "idx_raw_active_source_health" in idx_names
        assert "idx_raw_active_empty_content" in idx_names
        assert "idx_raw_active_secret_leaks" in idx_names

        plan_src = " ".join(
            str(r[3])
            for r in conn.execute(
                """EXPLAIN QUERY PLAN
                   SELECT source, COUNT(*), MAX(COALESCE(created_at, t_start))
                   FROM raw_events INDEXED BY idx_raw_active_source_health
                   WHERE deleted = 0 GROUP BY source"""
            ).fetchall()
        )
        assert "idx_raw_active_source_health" in plan_src

        plan_empty = " ".join(
            str(r[3])
            for r in conn.execute(
                f"""EXPLAIN QUERY PLAN
                    SELECT source, COUNT(*)
                    FROM raw_events INDEXED BY idx_raw_active_empty_content
                    WHERE {_RAW_EMPTY_CONTENT_PRED_SQL} GROUP BY source"""
            ).fetchall()
        )
        assert "idx_raw_active_empty_content" in plan_empty

        plan_secret = " ".join(
            str(r[3])
            for r in conn.execute(
                f"""EXPLAIN QUERY PLAN
                    SELECT COUNT(*)
                    FROM raw_events INDEXED BY idx_raw_active_secret_leaks
                    WHERE {_RAW_SECRET_LEAK_PRED_SQL}"""
            ).fetchall()
        )
        assert "idx_raw_active_secret_leaks" in plan_secret

        plan_dec = " ".join(
            str(r[3])
            for r in conn.execute(
                """EXPLAIN QUERY PLAN
                   SELECT r.source, COUNT(DISTINCT d.id)
                   FROM decisions d
                   CROSS JOIN decision_evidence de ON de.decision_id = d.id
                   CROSS JOIN raw_events r ON r.id = de.raw_id
                   WHERE d.status = 'active' AND r.deleted = 0
                   GROUP BY +r.source"""
            ).fetchall()
        )
        assert "SCAN d" in plan_dec

    indexed_health = store.get_context_health()
    assert indexed_health["dimensions"]["privacy_integrity"]["metrics"]["secret_tier_leaks"] == 1
    assert any(a["id"] == "privacy:integrity" for a in indexed_health["alerts"])
    assert indexed_health["dimensions"]["signal_to_noise"]["metrics"]["empty_event_ratio"] > 0
    assert indexed_health["by_source"]["ai_chat"]["decisions_count"] == 1

    # Verify fallback single-pass path (when partial indexes are absent) returns identical results
    with store._tx(True) as conn:
        conn.execute("DROP INDEX idx_raw_active_source_health")
        conn.execute("DROP INDEX idx_raw_active_empty_content")
        conn.execute("DROP INDEX idx_raw_active_secret_leaks")
    fallback_health = store.get_context_health()
    assert fallback_health["dimensions"]["privacy_integrity"]["metrics"] == (
        indexed_health["dimensions"]["privacy_integrity"]["metrics"]
    )
    assert fallback_health["dimensions"]["signal_to_noise"]["metrics"] == (
        indexed_health["dimensions"]["signal_to_noise"]["metrics"]
    )
    assert fallback_health["by_source"]["ai_chat"]["decisions_count"] == 1

    # Verify /api/v2/context/health PRAGMA data_version cache hit & write invalidation
    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
    client = TestClient(app)

    calls = {"n": 0}
    orig_get_health = HubStore.get_context_health

    def _counting_health(self: HubStore, *args: Any, **kwargs: Any) -> dict[str, Any]:
        calls["n"] += 1
        return orig_get_health(self, *args, **kwargs)

    monkeypatch.setattr(HubStore, "get_context_health", _counting_health)

    r1 = client.get("/api/v2/context/health")
    assert r1.status_code == 200
    assert calls["n"] == 1

    # Back-to-back call must hit the cache (zero recomputation)
    r2 = client.get("/api/v2/context/health")
    assert r2.status_code == 200
    assert r2.json() == r1.json()
    assert calls["n"] == 1

    # Explicit refresh=true bypasses cache
    r3 = client.get("/api/v2/context/health?refresh=true")
    assert r3.status_code == 200
    assert calls["n"] == 2

    # Mutating hub.sqlite3 bumps PRAGMA data_version -> automatic cache invalidation
    store.ingest_event(
        _make_event(
            source="ai_chat",
            source_id="ok-2",
            title="Second event",
            text="Triggers data_version bump",
            t_start=ts + 3000,
        )
    )
    r4 = client.get("/api/v2/context/health")
    assert r4.status_code == 200
    assert calls["n"] == 3
    assert r4.json()["dimensions"]["ingestion"]["metrics"]["total_events"] == (
        r1.json()["dimensions"]["ingestion"]["metrics"]["total_events"] + 1
    )
    store.close()


# ---------------------------------------------------------------------------
# 2. raw-memory-knowledge false is_user_override
# ---------------------------------------------------------------------------
def test_raw_memory_knowledge_untouched_not_marked_user_override(tmp_path: Path) -> None:
    app = create_workbench_app(tmp_path, enable_plugin_scheduler=False)
    client = TestClient(app)

    # Read-only /api/v1/knowledge/status must NOT materialize a copy or flip is_user_override
    st_res = client.get("/api/v1/knowledge/status")
    assert st_res.status_code == 200
    assert st_res.json()["skill"]["is_user_override"] is False
    user_file = tmp_path / "skills" / "raw-memory-knowledge" / "SKILL.md"
    assert not user_file.exists()

    sk_list = client.get("/api/v1/skills").json()["items"]
    k_item = next(x for x in sk_list if x["id"] == "raw-memory-knowledge")
    assert k_item["is_user_override"] is False
    assert k_item["can_reset"] is False

    # Even if a byte-identical (or CRLF-normalized) copy exists on disk, is_user_override stays False
    default_path = _resolve_default_builtin_skill_path("raw-memory-knowledge")
    assert default_path is not None
    default_text = default_path.read_text(encoding="utf-8")
    user_file.parent.mkdir(parents=True, exist_ok=True)
    user_file.write_text(default_text.replace("\n", "\r\n"), encoding="utf-8")

    assert get_skill_entry("raw-memory-knowledge", tmp_path)["is_user_override"] is False
    assert load_knowledge_skill(tmp_path)["is_user_override"] == "false"
    kstore = KnowledgeCardStore(tmp_path, hub_store=HubStore(tmp_path))
    assert kstore.get_status()["skill"]["is_user_override"] is False
    k_item2 = next(x for x in list_all_skills(tmp_path) if x["id"] == "raw-memory-knowledge")
    assert k_item2["is_user_override"] is False

    # Once user actually modifies the content, is_user_override becomes True
    save_skill_entry(
        tmp_path,
        "raw-memory-knowledge",
        default_text + "\n- Custom user knowledge preference\n",
    )
    assert get_skill_entry("raw-memory-knowledge", tmp_path)["is_user_override"] is True
    assert load_knowledge_skill(tmp_path)["is_user_override"] == "true"

    # Resetting + calling /api/v1/knowledge/status keeps is_user_override False
    r_reset = client.post("/api/v1/skills/raw-memory-knowledge/reset")
    assert r_reset.status_code == 200
    assert r_reset.json()["skill"]["is_user_override"] is False
    assert client.get("/api/v1/knowledge/status").json()["skill"]["is_user_override"] is False
    assert not user_file.exists()
    k_after = next(x for x in client.get("/api/v1/skills").json()["items"] if x["id"] == "raw-memory-knowledge")
    assert k_after["is_user_override"] is False


# ---------------------------------------------------------------------------
# 3. Onboarding Step 3 connecting an agent does not drop fresh user mid-flow
# ---------------------------------------------------------------------------
def test_onboarding_step3_agent_connect_preserves_should_auto_show(tmp_path: Path, monkeypatch) -> None:
    connected = {"count": 0}
    monkeypatch.setattr(
        "context_eval.workbench_skills_onboarding.get_agents_connect_status",
        lambda *_a, **_kw: {"connected_count": connected["count"], "installed_count": 1, "clients": []},
    )
    client = TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False))

    # Fresh user starts at Step 1
    assert client.get("/api/v1/onboarding/state").json()["should_auto_show"] is True

    # Progresses Steps 1 -> 2 -> 3 (explicitly_saved becomes True)
    client.post("/api/v1/onboarding/state", json={"current_step": 3})

    # Connects an AI agent in Step 3 -> must NOT prematurely flip should_auto_show to False!
    connected["count"] = 1
    st_mid = client.get("/api/v1/onboarding/state").json()
    assert st_mid["summary"]["connected_agents"] == 1
    assert st_mid["completed"] is False
    assert st_mid["should_auto_show"] is True

    # Dismissing or completing turns should_auto_show False
    client.post("/api/v1/onboarding/state", json={"dismissed": True})
    assert client.get("/api/v1/onboarding/state").json()["should_auto_show"] is False

    # Pre-existing user (never saved onboarding state) with connected agent gets should_auto_show=False
    pre_dir = tmp_path / "pre_existing"
    pre_client = TestClient(create_workbench_app(pre_dir, enable_plugin_scheduler=False))
    st_pre = pre_client.get("/api/v1/onboarding/state").json()
    assert st_pre["completed"] is True
    assert st_pre["should_auto_show"] is False


# ---------------------------------------------------------------------------
# 4. Sticky working runner consistency across Workbench, Hub API, and CLI
# ---------------------------------------------------------------------------
def test_sticky_working_runner_consistent_across_workbench_api_and_cli(
    tmp_path: Path, monkeypatch, capsys, connect_test_agents
) -> None:
    store = HubStore(tmp_path)
    ts = now_ms()
    run = store.start_dream_run(
        run_key="daily-2026-12-10",
        trigger="manual",
        runner_kind="agy",
        window_start_ms=ts - 3600_000,
        window_end_ms=ts,
    )
    store.finish_dream_run(run["id"], status="succeeded")
    store.close()

    def _fake_which(name: str, *_args: Any, **_kwargs: Any) -> str | None:
        if name in {"claude", "agy"}:
            return f"/usr/local/bin/{name}"
        return None

    monkeypatch.setattr("context_hub.dream_runner.shutil.which", _fake_which)
    # A previous successful call is a preference, never a connection.
    from context_hub.dream_runner import detect_dream_runners

    monkeypatch.setenv("HOME", str(tmp_path))
    assert not detect_dream_runners(tmp_path, preferred_sticky_runner="agy")["candidate_order"]
    connect_test_agents(tmp_path, "claude_code", "antigravity")

    # 1. Workbench endpoints
    wb_client = TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False))
    assert wb_client.get("/api/v1/dream/config").json()["runners"]["active_runner"] == "agy"
    assert wb_client.get("/api/v1/dream/runners").json()["active_runner"] == "agy"
    assert wb_client.post("/api/v1/dream/config", json={"enabled": True}).json()["runners"]["active_runner"] == "agy"

    # 2. Hub API endpoints
    hub_app = create_app(data_dir=tmp_path, allow_loopback_owner=True)
    hub_client = TestClient(hub_app)
    assert hub_client.get("/api/v1/dream/config").json()["runners"]["active_runner"] == "agy"
    assert hub_client.get("/api/v1/dream/runners").json()["active_runner"] == "agy"
    assert hub_client.post("/api/v1/dream/config", json={"enabled": True}).json()["runners"]["active_runner"] == "agy"

    # 3. CLI `dream detect`
    rc = cli_main(["--data-dir", str(tmp_path), "dream", "detect"])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["active_runner"] == "agy"


# ---------------------------------------------------------------------------
# 5. Skills Center suppresses contradictory resolved_lightweight_model on strong/standard
# ---------------------------------------------------------------------------
def test_skills_resolved_lightweight_model_empty_when_strong_or_standard(
    tmp_path: Path, monkeypatch, connect_test_agents
) -> None:
    connect_test_agents(tmp_path, "claude_code")
    monkeypatch.setattr(
        "context_eval.workbench_skills_onboarding.get_agents_connect_status",
        lambda *_a, **_kw: {"connected_count": 1, "installed_count": 1, "clients": [{"id": "claude_code", "connected": True}]},
    )
    monkeypatch.setattr(
        "context_hub.dream_runner.shutil.which",
        lambda name, *_a, **_kw: "/usr/local/bin/claude" if name == "claude" else None,
    )
    client = TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False))

    # Default lightweight route resolves a non-empty lightweight model
    cur_default = next(x for x in client.get("/api/v1/skills").json()["items"] if x["id"] == "context-curator")
    assert cur_default.get("resolved_lightweight_model")

    # Switching model_policy.default_route to strong clears resolved_lightweight_model
    strong_md = (
        "---\n"
        "name: context-curator\n"
        "version: '3.0'\n"
        "model_policy:\n"
        "  default_route: strong\n"
        "  runner_models:\n"
        "    claude:\n"
        "      lightweight: claude-haiku-4-5\n"
        "      strong: claude-sonnet-4-5\n"
        "---\n\n# Strong Curator\n"
    )
    assert client.put("/api/v1/skills/context-curator", json={"markdown": strong_md}).status_code == 200
    cur_strong = next(x for x in client.get("/api/v1/skills").json()["items"] if x["id"] == "context-curator")
    assert cur_strong["resolved_lightweight_model"] == ""
    assert cur_strong.get("resolved_primary_model") == "claude-sonnet-4-5"

    # Reset skill back to lightweight default, then set dream config model_tier="standard"
    assert client.post("/api/v1/skills/context-curator/reset").status_code == 200
    save_dream_config(tmp_path, {"model_tier": "standard"})
    cur_std = next(x for x in client.get("/api/v1/skills").json()["items"] if x["id"] == "context-curator")
    assert cur_std["resolved_lightweight_model"] == ""


# ---------------------------------------------------------------------------
# 6. POST /api/v1/skills/sync-agents accurate breakdown
# ---------------------------------------------------------------------------
def test_skills_sync_agents_breakdown_single_vs_all_mode(tmp_path: Path, monkeypatch) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    mode_holder = {"mode": "single"}
    monkeypatch.setattr(
        "context_eval.workbench_skills_onboarding.get_agents_connect_status",
        lambda *_a, **_kw: {
            "connected_count": 1,
            "installed_count": 1,
            "clients": [
                {
                    "id": "claude_code",
                    "name": "Claude Code",
                    "connected": True,
                    "layers": {"skills": {"mode": mode_holder["mode"]}},
                }
            ],
        },
    )
    client = TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False))

    # No body -> backwards-compatible, requested_slug_synced is None
    r_empty = client.post("/api/v1/skills/sync-agents")
    assert r_empty.status_code == 200
    d_empty = r_empty.json()
    assert d_empty["synced_count"] == 1
    assert d_empty["single_mode_agents"] == 1
    assert d_empty["all_mode_agents"] == 0
    assert d_empty["synced_slugs"] == ["raw-memory"]
    assert d_empty["requested_slug_synced"] is None

    # Requesting context-curator when only single-mode agents are connected -> requested_slug_synced is False
    r_cur = client.post("/api/v1/skills/sync-agents", json={"slug": "context-curator"})
    assert r_cur.status_code == 200
    d_cur = r_cur.json()
    assert d_cur["single_mode_agents"] == 1
    assert d_cur["all_mode_agents"] == 0
    assert d_cur["synced_slugs"] == ["raw-memory"]
    assert d_cur["requested_slug_synced"] is False
    assert "context-curator" in d_cur["message"]

    # Requesting raw-memory on single-mode agent -> requested_slug_synced is True
    r_rm = client.post("/api/v1/skills/sync-agents", json={"slug": "raw-memory"})
    assert r_rm.status_code == 200
    assert r_rm.json()["requested_slug_synced"] is True

    # Switching connected agent to all-skill mode -> context-curator IS synced
    mode_holder["mode"] = "all"
    r_all = client.post("/api/v1/skills/sync-agents", json={"slug": "context-curator"})
    assert r_all.status_code == 200
    d_all = r_all.json()
    assert d_all["single_mode_agents"] == 0
    assert d_all["all_mode_agents"] == 1
    assert "context-curator" in d_all["synced_slugs"]
    assert d_all["requested_slug_synced"] is True


# ---------------------------------------------------------------------------
# 7. Undo 忘掉 on a 待确认 diff restores dream_diffs row back to pending
# ---------------------------------------------------------------------------
def test_timeline_memory_restore_with_diff_id_unreverts_dream_diff(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    ts = now_ms()
    ev = store.ingest_event(
        _make_event(
            source="ai_chat",
            source_id="diff-undo-1",
            title="Preference chat",
            text="I prefer concise commit messages.",
            t_start=ts,
        )
    )
    store.commit_curation_batch(
        CurationBatchIn(
            curator_agent="tester",
            memories=[
                {
                    "kind": "preference",
                    "title": "Concise commits",
                    "body": "Prefer concise commit messages.",
                    "scope": "global",
                    "evidence_ids": [ev["event"]["id"]],
                }
            ],
        )
    )
    with store._tx(False) as conn:
        mem_id = str(conn.execute("SELECT id FROM memories WHERE deleted = 0 LIMIT 1").fetchone()[0])
    diffs = store.record_dream_diff_batch(
        dream_run_key="daily-2026-12-10",
        changes=[
            {
                "change_type": "added",
                "target_kind": "memory",
                "target_id": mem_id,
                "title": "Concise commits",
                "after_snapshot": "Prefer concise commit messages.",
                "reason": "Extracted from chat",
            }
        ],
    )
    diff_id = diffs[0]["id"]

    # Revert the diff (simulates 忘掉 on 待确认 card)
    rev = store.revert_dream_diff(diff_id)
    assert rev["ok"] is True
    assert rev["diff"]["status"] == "reverted"

    client = TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False))

    # Restore WITHOUT diff_id stays backwards-compatible (does not touch diff status)
    r_compat = client.post(
        "/api/timeline/memory/restore",
        json={"artifact_type": "memory", "target_id": mem_id},
    )
    assert r_compat.status_code == 200
    assert "diff" not in r_compat.json()
    with store._tx(False) as conn:
        assert conn.execute("SELECT status FROM dream_diffs WHERE id = ?", (diff_id,)).fetchone()[0] == "reverted"

    # Re-delete and restore WITH diff_id -> restores both memory AND dream_diffs back to 'pending'
    store.delete_memory(mem_id)
    r_undo = client.post(
        "/api/timeline/memory/restore",
        json={"artifact_type": "memory", "target_id": mem_id, "diff_id": diff_id},
    )
    assert r_undo.status_code == 200
    body = r_undo.json()
    assert body["ok"] is True
    assert body["diff"]["id"] == diff_id
    assert body["diff"]["status"] == "pending"
    assert body["diff"]["reverted_at"] is None
    with store._tx(False) as conn:
        assert conn.execute("SELECT deleted FROM memories WHERE id = ?", (mem_id,)).fetchone()[0] == 0
        row_d = conn.execute("SELECT status, reverted_at FROM dream_diffs WHERE id = ?", (diff_id,)).fetchone()
        assert row_d["status"] == "pending"
        assert row_d["reverted_at"] is None
    store.close()


# ---------------------------------------------------------------------------
# 8. Minor polish: YAML string boolean coercion + dry_run active_goal echo
# ---------------------------------------------------------------------------
def test_yaml_string_boolean_coercion_and_dry_run_active_goal(tmp_path: Path) -> None:
    md_false = (
        "---\n"
        "name: context-curator\n"
        "version: '3.0'\n"
        "model_policy:\n"
        "  escalation_policy:\n"
        "    allow_strong_escalation: 'false'\n"
        "    skip_second_pass_when_low_signal: 'no'\n"
        "---\n\n# Curator\n"
    )
    save_skill_entry(tmp_path, "context-curator", md_false)
    sk = load_curator_skill(tmp_path)
    assert sk["model_policy"]["escalation_policy"]["allow_strong_escalation"] is False
    assert sk["model_policy"]["escalation_policy"]["skip_second_pass_when_low_signal"] is False

    md_zero_off = (
        "---\n"
        "name: context-curator\n"
        "version: '3.0'\n"
        "model_policy:\n"
        "  escalation_policy:\n"
        "    allow_strong_escalation: '0'\n"
        "    skip_second_pass_when_low_signal: 'off'\n"
        "---\n\n# Curator\n"
    )
    save_skill_entry(tmp_path, "context-curator", md_zero_off)
    sk2 = load_curator_skill(tmp_path)
    assert sk2["model_policy"]["escalation_policy"]["allow_strong_escalation"] is False
    assert sk2["model_policy"]["escalation_policy"]["skip_second_pass_when_low_signal"] is False

    md_true = (
        "---\n"
        "name: context-curator\n"
        "version: '3.0'\n"
        "model_policy:\n"
        "  escalation_policy:\n"
        "    allow_strong_escalation: 'yes'\n"
        "    skip_second_pass_when_low_signal: '1'\n"
        "---\n\n# Curator\n"
    )
    save_skill_entry(tmp_path, "context-curator", md_true)
    sk3 = load_curator_skill(tmp_path)
    assert sk3["model_policy"]["escalation_policy"]["allow_strong_escalation"] is True
    assert sk3["model_policy"]["escalation_policy"]["skip_second_pass_when_low_signal"] is True

    # dry_run echoes active_goal
    store = HubStore(tmp_path)
    dry = run_daily_dream(store, dry_run=True, goal="Focus on architecture tradeoffs and release risks")
    assert dry["ok"] is True
    assert dry["status"] == "dry_run"
    assert dry["active_goal"] == "Focus on architecture tradeoffs and release risks"
    store.close()


def test_list_projects_agent_uses_covering_index(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    try:
        now = 1_900_000_000_000
        with store._tx(False) as conn:
            plan = [
                str(r[3])
                for r in conn.execute(
                    f"""EXPLAIN QUERY PLAN
                        SELECT project, COUNT(*), COALESCE(MAX(t_start), 0)
                        FROM raw_events
                        WHERE deleted = 0 AND project IS NOT NULL
                          AND privacy_tier != 'local_only'
                          AND source!='vault' AND source NOT LIKE 'vault.%'
                          AND (valid_until IS NULL OR valid_until>{now})
                        GROUP BY project"""
                ).fetchall()
            ]
        joined = " | ".join(plan)
        assert "COVERING INDEX idx_raw_project_active_agent_stats" in joined, joined
    finally:
        store.close()
