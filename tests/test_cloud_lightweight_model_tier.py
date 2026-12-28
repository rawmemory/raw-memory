"""Tests for Skill-Constrained Model Policy, Goal-Driven Agentic Memory Extraction Planner & Telemetry."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from context_eval.workbench import _render_workbench_html, create_workbench_app
from context_hub.curation_rules import (
    load_curator_skill,
    reset_curator_skill,
    save_curator_skill,
)
from context_hub.dream_runner import (
    _AGY_LIGHT_MEM_CACHE,
    DEFAULT_DREAM_CONFIG,
    HEADLESS_DREAM_SENTINEL,
    _build_cli_invocation,
    _discover_agy_lightweight_model,
    _extract_cli_usage,
    _run_cli_with_model_fallback,
    _validate_extraction_plan,
    load_dream_config,
    resolve_cli_model_for_stage,
    run_daily_dream,
    save_dream_config,
)
from context_hub.knowledge_vault import _build_vault_cli_invocation
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore


def _seed_event(store: HubStore, *, sid: str, title: str, text: str, project: str = "demo-proj") -> dict:
    ts = now_ms() - 600_000
    ev = RawEventIn(
        source="ai_chat",
        connector="test-conn",
        t_start=ts,
        t_end=ts + 1000,
        actor="self",
        project=project,
        kind="chat_turn",
        title=title,
        content={"text": text},
        context={"session_id": sid},
        privacy=Privacy(tier="shareable"),
        provenance=Provenance(connector="test-conn", source_id=sid),
    )
    return store.ingest_event(ev)


def test_bundled_and_repo_curator_skill_are_in_sync() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    repo_skill = repo_root / "skills" / "context-curator" / "SKILL.md"
    bundled_skill = repo_root / "packages" / "hub" / "src" / "context_hub" / "bundled_skills" / "context-curator" / "SKILL.md"
    assert repo_skill.is_file() and bundled_skill.is_file()
    assert repo_skill.read_text(encoding="utf-8") == bundled_skill.read_text(encoding="utf-8")


def test_dream_config_defaults_and_skill_model_policy_override(tmp_path: Path) -> None:
    cfg = load_dream_config(tmp_path)
    assert DEFAULT_DREAM_CONFIG["model_tier"] == "skill_auto"
    assert cfg["model_tier"] == "skill_auto"

    # Default Skill policy routes claude -> haiku, gemini -> gemini-2.5-flash, codex -> gpt-5.4-mini (effort=low)
    assert resolve_cli_model_for_stage("claude", stage="single", config=cfg, data_dir=tmp_path) == ("haiku", None)
    assert resolve_cli_model_for_stage("gemini", stage="single", config=cfg, data_dir=tmp_path) == ("gemini-2.5-flash", None)
    assert resolve_cli_model_for_stage("codex", stage="single", config=cfg, data_dir=tmp_path) == ("gpt-5.4-mini", "low")

    # Editing context-curator/SKILL.md immediately updates model selection with ZERO code changes!
    custom_skill = """---
name: context-curator
version: "3.1-custom"
default_goal: 只提炼产品战略和架构决策
model_policy:
  default_route: cloud_lightweight
  runner_models:
    claude:
      lightweight: claude-custom-lite
    gemini:
      lightweight: gemini-3-flash-preview
  escalation_policy:
    allow_strong_escalation: false
---

# Custom Curator Rules
Only extract architecture decisions.
"""
    saved_sk = save_curator_skill(tmp_path, custom_skill)
    assert saved_sk["is_user_override"] is True
    assert saved_sk["default_goal"] == "只提炼产品战略和架构决策"
    assert resolve_cli_model_for_stage("claude", stage="single", config=cfg, data_dir=tmp_path) == ("claude-custom-lite", None)
    assert resolve_cli_model_for_stage("gemini", stage="cards", config=cfg, data_dir=tmp_path) == ("gemini-3-flash-preview", None)
    # Because allow_strong_escalation is false in Skill, even stage2 stays lightweight!
    assert resolve_cli_model_for_stage("claude", stage="stage2", config=cfg, data_dir=tmp_path) == ("claude-custom-lite", None)

    # Resetting restores bundled Skill cleanly
    reset_sk = reset_curator_skill(tmp_path)
    assert reset_sk["is_user_override"] is False
    assert resolve_cli_model_for_stage("claude", stage="single", config=cfg, data_dir=tmp_path) == ("haiku", None)

    # Sanitization of extraction_goal and cli_lightweight_models
    saved = save_dream_config(
        tmp_path,
        {
            "model_tier": "tiered",
            "extraction_goal": "重点整理本周架构决策",
            "cli_lightweight_models": {"claude": "haiku; rm -rf /"},
        },
    )
    assert saved["model_tier"] == "tiered"
    assert saved["extraction_goal"] == "重点整理本周架构决策"
    assert ";" not in saved["cli_lightweight_models"]["claude"]
    assert " " not in saved["cli_lightweight_models"]["claude"]


def test_resolve_cli_model_and_agy_discovery_scoring(tmp_path: Path, monkeypatch) -> None:
    _AGY_LIGHT_MEM_CACHE.clear()
    fake_models_output = (
        "Fetching available models...\n"
        "gemini-4-neon-high\tGemini 4 Neon (High)\n"
        "gemini-4-carbon-low\tGemini 4 Carbon (Low)\n"
        "gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n"
        "gemini-pro-orchestrator-neon\tOrchestrator (Neon)\n"
        "claude-opus-5-5-high\tClaude Opus 5.5 (High)\n"
    )
    monkeypatch.setattr(
        "context_hub.dream_runner.subprocess.run",
        lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout=fake_models_output, stderr=""),
    )

    best = _discover_agy_lightweight_model("/fake/bin/agy", data_dir=tmp_path, allow_probe=True)
    assert best == "gemini-4-carbon-low"
    assert (tmp_path / "agy_light_model_cache.json").is_file()

    cfg_auto = {**DEFAULT_DREAM_CONFIG, "model_tier": "skill_auto"}
    assert resolve_cli_model_for_stage(
        "agy", stage="planner", config=cfg_auto, executable="/fake/bin/agy", data_dir=tmp_path
    ) == ("gemini-4-carbon-low", "low")

    cfg_std = {**DEFAULT_DREAM_CONFIG, "model_tier": "standard"}
    assert resolve_cli_model_for_stage("claude", stage="single", config=cfg_std, data_dir=tmp_path) == (None, None)
    assert resolve_cli_model_for_stage(
        "agy", stage="stage1", config=cfg_std, executable="/fake/bin/agy", data_dir=tmp_path
    ) == (None, None)


def test_cli_invocation_flags_usage_extraction_and_model_fallback(tmp_path: Path, monkeypatch) -> None:
    mcp_p = tmp_path / "mcp.json"
    argv_c, _ = _build_cli_invocation(
        "claude", executable="/bin/claude", prompt_text="hi", mcp_config_path=mcp_p, timeout_seconds=60, model="haiku"
    )
    assert "--model" in argv_c and argv_c[argv_c.index("--model") + 1] == "haiku"

    argv_x, _ = _build_cli_invocation(
        "codex", executable="/bin/codex", prompt_text="hi", mcp_config_path=mcp_p, timeout_seconds=60, model="gpt-5.4-mini"
    )
    assert "--json" in argv_x
    assert "-m" in argv_x and argv_x[argv_x.index("-m") + 1] == "gpt-5.4-mini" and argv_x[-1] == "-"
    assert "-c" in argv_x and argv_x[argv_x.index("-c") + 1] == "model_reasoning_effort=low"

    argv_g, _ = _build_cli_invocation(
        "gemini", executable="/bin/gemini", prompt_text="hi", mcp_config_path=mcp_p, timeout_seconds=60, model="gemini-2.5-flash"
    )
    assert "-m" in argv_g and argv_g[argv_g.index("-m") + 1] == "gemini-2.5-flash"

    argv_a, _ = _build_cli_invocation(
        "agy", executable="/bin/agy", prompt_text="hi", mcp_config_path=mcp_p, timeout_seconds=60, model="gemini-4-carbon-low", effort="low"
    )
    assert "--model" in argv_a and argv_a[argv_a.index("--model") + 1] == "gemini-4-carbon-low"
    assert "--effort" in argv_a and argv_a[argv_a.index("--effort") + 1] == "low"

    v_argv, _ = _build_vault_cli_invocation(
        "agy", executable="/bin/agy", prompt_text="hi", read_only=True, timeout_seconds=60, model="gemini-4-carbon-low", effort="low"
    )
    assert "--model" in v_argv and "--effort" in v_argv

    agy_out = json.dumps({
        "status": "SUCCESS",
        "response": '{"ok": true}',
        "usage": {"input_tokens": 1200, "output_tokens": 80, "thinking_tokens": 0},
    })
    assert _extract_cli_usage("agy", agy_out) == {"input_tokens": 1200, "output_tokens": 80, "thinking_tokens": 0}

    seen_argvs: list[list[str]] = []

    def _fake_subproc(argv, **_kw):
        seen_argvs.append(list(argv))
        if "--model" in argv:
            return (1, "", "Error: unknown model 'bad-alias'", False)
        return (0, agy_out, "", False)

    monkeypatch.setattr("context_hub.dream_runner._run_subprocess_with_pgkill", _fake_subproc)
    rc, _out, _err, timed_out, used_label, usage = _run_cli_with_model_fallback(
        "agy",
        executable="/bin/agy",
        prompt_text="hello",
        mcp_config_path=mcp_p,
        timeout_seconds=60,
        run_dir=tmp_path,
        env={},
        model="bad-alias",
        effort="low",
    )
    assert rc == 0 and not timed_out
    assert len(seen_argvs) == 2
    assert "--model" in seen_argvs[0]
    assert "--model" not in seen_argvs[1]
    assert used_label == "default"
    assert usage["input_tokens"] == 1200


def test_skill_driven_agentic_planner_constructs_and_executes_goal_plan(tmp_path: Path, monkeypatch, connect_test_agents) -> None:
    """In default `skill_auto` mode, the Agent constructs an ExtractionPlan from the Goal & Skill constraints."""
    _AGY_LIGHT_MEM_CACHE.clear()
    store = HubStore(tmp_path)
    connect_test_agents(store.data_dir, "antigravity")
    try:
        r_deep = _seed_event(
            store,
            sid="plan-ev-deep",
            title="Skill-Driven Architecture Decision",
            text="We decided model choice belongs in SKILL.md and the Agent dynamically builds the extraction plan from the user's goal. " * 6,
            project="raw-memory",
        )
        r_noise = _seed_event(
            store,
            sid="plan-ev-noise",
            title="Noisy ping chatter",
            text="NOISE_MARKER_SHOULD_NOT_EXPAND " * 25,
            project="misc",
        )
        ev_deep, ep_deep = r_deep["event"]["id"], r_deep["episode_id"]
        ep_noise = r_noise["episode_id"]

        save_dream_config(
            tmp_path,
            {
                "enabled": True,
                "runner_mode": "agy",
                "model_tier": "skill_auto",
                "cli_lightweight_models": {"agy": "gemini-4-carbon-low"},
            },
        )
        monkeypatch.setattr("context_hub.dream_runner._which_cli", lambda name: "/bin/agy" if name == "agy" else None)
        monkeypatch.setattr(
            "context_hub.dream_runner._discover_agy_models_catalog",
            lambda *_a, **_kw: ["gemini-4-carbon-low", "gemini-4-neon-high"],
        )

        # Verify Skill escalation guard clamps `two_stage_escalate` when forbidden by Skill
        clamped = _validate_extraction_plan(
            {"execution_strategy": "two_stage_escalate", "episode_plan": []},
            brief={"episode_ids": [ep_deep], "pending_annotations_count": 0},
            skill_policy={"escalation_policy": {"allow_strong_escalation": False}},
            available_models=["gemini-4-carbon-low"],
        )
        assert clamped["execution_strategy"] == "single_lightweight"

        calls: list[dict] = []

        def _fake_agent_planner_and_exec(argv, **_kw):
            prompt = str(_kw.get("stdin_text") or "")
            mdl = argv[argv.index("--model") + 1] if "--model" in argv else ""
            is_planner = "Raw Memory Extraction Planner" in prompt
            calls.append({"is_planner": is_planner, "model": mdl, "prompt": prompt})
            if is_planner:
                assert "重点提炼架构决策并忽略杂项噪音" in prompt
                plan_obj = {
                    "goal_interpretation": "聚焦架构决策深提，杂项噪声直接跳过以省额度",
                    "execution_strategy": "single_lightweight",
                    "selected_models": {"extract": "gemini-4-carbon-low", "synthesize": None},
                    "episode_plan": [
                        {
                            "episode_id": ep_deep,
                            "action": "extract_deep",
                            "focus_lens": "提取模型治理与 Agent 自主规划原则",
                            "reason": "直接命中用户目标",
                        },
                        {
                            "episode_id": ep_noise,
                            "action": "skip_noise",
                            "focus_lens": "",
                            "reason": "纯重复杂项，跳过以节省词元",
                        },
                    ],
                    "custom_extraction_instructions": [
                        "重点提炼 Skill 驱动与 Agent 自主构造提取方案的架构原则"
                    ],
                }
                return (
                    0,
                    json.dumps({
                        "response": json.dumps(plan_obj, ensure_ascii=False),
                        "usage": {"input_tokens": 500, "output_tokens": 120, "thinking_tokens": 0},
                    }),
                    "",
                    False,
                )
            # Extraction call must include Agent's custom instruction & NOT expand skipped noise raw body
            assert "重点提炼 Skill 驱动与 Agent 自主构造提取方案的架构原则" in prompt
            assert "NOISE_MARKER_SHOULD_NOT_EXPAND" not in prompt
            extract_obj = {
                "summary": "已按 Agent 构造方案提取 1 条架构决策并轻量归档 1 条噪音",
                "episodes": [
                    {
                        "episode_id": ep_deep,
                        "title": "Skill 驱动与目标规划架构拍板",
                        "summary": "明确由 Skill 约束模型策略，由 Agent 按目标动态构造提取方案。",
                        "overview": "Skill-Driven Agentic Extraction",
                        "project": "raw-memory",
                        "evidence_ids": [ev_deep],
                    }
                ],
                "decisions": [
                    {
                        "project": "raw-memory",
                        "topic": "skill_driven_extraction_plan",
                        "statement": "模型选择在 Skill 中约束，由 Agent 基于目标自主构造提取方案",
                        "evidence_ids": [ev_deep],
                    }
                ],
                "memories": [],
                "delete_memory_ids": [],
                "retract_decision_ids": [],
            }
            return (
                0,
                json.dumps({
                    "response": json.dumps(extract_obj, ensure_ascii=False),
                    "usage": {"input_tokens": 750, "output_tokens": 180, "thinking_tokens": 0},
                }),
                "",
                False,
            )

        monkeypatch.setattr("context_hub.dream_runner._run_subprocess_with_pgkill", _fake_agent_planner_and_exec)
        res = run_daily_dream(
            store,
            trigger="manual",
            force=True,
            goal="重点提炼架构决策并忽略杂项噪音",
        )
        assert res["ok"] is True
        assert len(calls) == 2
        assert calls[0]["is_planner"] is True and calls[0]["model"] == "gemini-4-carbon-low"
        assert calls[1]["is_planner"] is False and calls[1]["model"] == "gemini-4-carbon-low"

        run_rec = res["run"]
        assert run_rec["model_tier"] == "skill_auto"
        assert run_rec["model_used"] == "gemini-4-carbon-low"
        assert "single_lightweight" in run_rec["plan_summary"]
        assert "聚焦架构决策深提" in run_rec["plan_summary"]
        assert run_rec["input_tokens"] == 1250
        assert run_rec["output_tokens"] == 300
        assert run_rec["decisions_added"] >= 1
        assert run_rec["episodes_curated"] == 2  # Both deep & skip_noise graduated cleanly!

        plan_file = Path(run_rec["brief_path"]).parent / "plan.json"
        assert plan_file.is_file()
        persisted_plan = json.loads(plan_file.read_text(encoding="utf-8"))
        assert persisted_plan["counts"] == {"extract_deep": 1, "summarize_light": 0, "skip_noise": 1}
    finally:
        store.close()


def test_planner_auth_failure_fails_over_immediately_without_double_invoking(tmp_path: Path, monkeypatch, connect_test_agents) -> None:
    """If the first candidate runner returns auth_required during Planning, fail over in 1 call."""
    _AGY_LIGHT_MEM_CACHE.clear()
    store = HubStore(tmp_path)
    connect_test_agents(store.data_dir, "claude_code", "antigravity")
    try:
        r1 = _seed_event(store, sid="fo-1", title="Topic A", text="Important architecture principle about Skill governance.")
        r2 = _seed_event(store, sid="fo-2", title="Topic B", text="Another substantive engineering workflow note.")
        save_dream_config(
            tmp_path,
            {"enabled": True, "runner_mode": "auto", "model_tier": "skill_auto", "cli_lightweight_models": {"agy": "gemini-4-carbon-low"}},
        )
        monkeypatch.setattr(
            "context_hub.dream_runner._which_cli",
            lambda name: f"/bin/{name}" if name in {"claude", "agy"} else None,
        )
        monkeypatch.setattr(
            "context_hub.dream_runner._discover_agy_models_catalog",
            lambda *_a, **_kw: ["gemini-4-carbon-low"],
        )

        invoked_exes: list[str] = []

        def _fake_subproc(argv, **_kw):
            exe = Path(argv[0]).name
            invoked_exes.append(exe)
            if exe == "claude":
                return (-2, '{"error_status":401,"error":"authentication_failed"}\n', "", False)
            prompt = str(_kw.get("stdin_text") or "")
            if "Raw Memory Extraction Planner" in prompt:
                plan = {
                    "goal_interpretation": "聚焦两条工程记录",
                    "execution_strategy": "single_lightweight",
                    "selected_models": {"extract": "gemini-4-carbon-low", "synthesize": None},
                    "episode_plan": [
                        {"episode_id": r1["episode_id"], "action": "extract_deep", "focus_lens": "原则", "reason": "重要"},
                        {"episode_id": r2["episode_id"], "action": "summarize_light", "focus_lens": "", "reason": "简述"},
                    ],
                }
                return (0, json.dumps({"response": json.dumps(plan, ensure_ascii=False)}), "", False)
            out_obj = {
                "summary": "已完成切换后的提取",
                "episodes": [
                    {"episode_id": r1["episode_id"], "title": "A", "summary": "S1", "evidence_ids": [r1["event"]["id"]]},
                    {"episode_id": r2["episode_id"], "title": "B", "summary": "S2", "evidence_ids": [r2["event"]["id"]]},
                ],
                "decisions": [],
                "memories": [],
            }
            return (0, json.dumps({"response": json.dumps(out_obj, ensure_ascii=False)}), "", False)

        monkeypatch.setattr("context_hub.dream_runner._run_subprocess_with_pgkill", _fake_subproc)
        res = run_daily_dream(store, trigger="manual", force=True, goal="提取工程原则")
        assert res["ok"] is True
        # claude must ONLY be called once (during planning), never twice!
        assert invoked_exes == ["claude", "agy", "agy"]
        assert res["run"]["runner_kind"] == "agy"
        assert "claude:auth_required" in res["run"]["summary"]
    finally:
        store.close()


def test_tiered_autodream_two_stage_and_stage1_short_circuit(tmp_path: Path, monkeypatch, connect_test_agents) -> None:
    store = HubStore(tmp_path)
    connect_test_agents(store.data_dir, "antigravity")
    try:
        r1 = _seed_event(
            store,
            sid="tiered-ev-1",
            title="Cloud Lightweight Tier Decision",
            text="We decided to use cloud lightweight models for 85% of context prescreening and keep strong models only for final curation. " * 12,
        )
        ev_id = r1["event"]["id"]
        ep_id = r1["episode_id"]

        save_dream_config(
            tmp_path,
            {
                "enabled": True,
                "runner_mode": "agy",
                "model_tier": "tiered",
                "cli_lightweight_models": {"agy": "gemini-4-carbon-low"},
            },
        )
        monkeypatch.setattr("context_hub.dream_runner._which_cli", lambda name: "/bin/agy" if name == "agy" else None)

        calls: list[dict] = []

        def _fake_run_two_stage(argv, **_kw):
            prompt = str(_kw.get("stdin_text") or "")
            has_model = "--model" in argv
            mdl = argv[argv.index("--model") + 1] if has_model else ""
            calls.append({"model": mdl, "prompt_len": len(prompt)})
            if has_model:
                s1 = {
                    "episodes": [
                        {
                            "episode_id": ep_id,
                            "title": "云端轻量档分层方案拍板",
                            "summary": "决定用云端轻量模型处理初筛压缩，主力模型负责终审。",
                            "overview": "分层模型策略",
                            "project": "demo-proj",
                            "signal_score": 5,
                            "key_evidence_ids": [ev_id],
                            "candidate_notes": ["采用云端轻量档承担初筛压缩以节省额度"],
                        }
                    ]
                }
                env_out = json.dumps({
                    "response": json.dumps(s1, ensure_ascii=False),
                    "usage": {"input_tokens": 900, "output_tokens": 110, "thinking_tokens": 0},
                })
                return (0, env_out, "", False)
            s2 = {
                "summary": "完成双层整理并沉淀 1 条决策",
                "episodes": [
                    {
                        "episode_id": ep_id,
                        "title": "云端轻量档分层方案拍板",
                        "summary": "确定以云端轻量档处理上下文初筛。",
                        "overview": "云端轻量档策略",
                        "project": "demo-proj",
                        "evidence_ids": [ev_id],
                    }
                ],
                "decisions": [
                    {
                        "project": "demo-proj",
                        "topic": "context_lightweight_tier",
                        "statement": "Context 初筛与整理优先使用云端轻量档以节省主力额度",
                        "evidence_ids": [ev_id],
                    }
                ],
                "memories": [],
                "delete_memory_ids": [],
                "retract_decision_ids": [],
            }
            env_out = json.dumps({
                "response": json.dumps(s2, ensure_ascii=False),
                "usage": {"input_tokens": 350, "output_tokens": 140, "thinking_tokens": 20},
            })
            return (0, env_out, "", False)

        monkeypatch.setattr("context_hub.dream_runner._run_subprocess_with_pgkill", _fake_run_two_stage)
        res = run_daily_dream(store, trigger="manual", force=True)
        assert res["ok"] is True
        assert len(calls) == 2
        assert calls[0]["model"] == "gemini-4-carbon-low"
        assert calls[1]["model"] == ""
        run_rec = res["run"]
        assert run_rec["model_tier"] == "tiered"
        assert "gemini-4-carbon-low" in run_rec["model_used"]
        assert run_rec["input_tokens"] == 1250
        assert run_rec["output_tokens"] == 250
        assert run_rec["thinking_tokens"] == 20
        assert run_rec["decisions_added"] >= 1

        r2 = _seed_event(
            store,
            sid="tiered-ev-low-2",
            title="Routine build log check",
            text="Checked the morning build status dashboard, verified all preview deployments finished normally, and reviewed routine CI logs with no new action items or changes.",
            project="other-proj",
        )
        ep2 = r2["episode_id"]
        ev2 = r2["event"]["id"]
        sc_calls: list[str] = []

        def _fake_short_circuit(argv, **_kw):
            mdl = argv[argv.index("--model") + 1] if "--model" in argv else "default"
            sc_calls.append(mdl)
            s1 = {
                "episodes": [
                    {
                        "episode_id": ep2,
                        "title": "常规状态确认",
                        "summary": "无新增长期结论。",
                        "overview": "常规检查",
                        "project": "other-proj",
                        "signal_score": 1,
                        "key_evidence_ids": [ev2],
                        "candidate_notes": [],
                    }
                ]
            }
            return (
                0,
                json.dumps({
                    "response": json.dumps(s1, ensure_ascii=False),
                    "usage": {"input_tokens": 420, "output_tokens": 60, "thinking_tokens": 0},
                }),
                "",
                False,
            )

        monkeypatch.setattr("context_hub.dream_runner._run_subprocess_with_pgkill", _fake_short_circuit)
        res2 = run_daily_dream(store, trigger="manual", force=True)
        assert res2["ok"] is True
        assert sc_calls == ["gemini-4-carbon-low"]
        assert "stage1-only" in res2["run"]["model_used"]
        assert res2["run"]["input_tokens"] == 420
    finally:
        store.close()


def test_legacy_dream_runs_table_migrates_telemetry_and_plan_columns(tmp_path: Path) -> None:
    db_path = tmp_path / "hub.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE dream_runs (
            id TEXT PRIMARY KEY,
            run_key TEXT NOT NULL,
            trigger TEXT NOT NULL DEFAULT 'manual',
            runner_kind TEXT NOT NULL DEFAULT 'manual',
            status TEXT NOT NULL DEFAULT 'running',
            window_start_ms INTEGER,
            window_end_ms INTEGER,
            episodes_scanned INTEGER NOT NULL DEFAULT 0,
            episodes_triaged_noise INTEGER NOT NULL DEFAULT 0,
            episodes_curated INTEGER NOT NULL DEFAULT 0,
            memories_added INTEGER NOT NULL DEFAULT 0,
            decisions_added INTEGER NOT NULL DEFAULT 0,
            diffs_created INTEGER NOT NULL DEFAULT 0,
            annotations_consumed INTEGER NOT NULL DEFAULT 0,
            brief_path TEXT NOT NULL DEFAULT '',
            log_path TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            error_code TEXT NOT NULL DEFAULT '',
            error_message TEXT NOT NULL DEFAULT '',
            started_at INTEGER NOT NULL,
            finished_at INTEGER
        )
        """
    )
    conn.commit()
    conn.close()

    store = HubStore(tmp_path)
    try:
        with store._tx(False) as rconn:
            cols = {r[1] for r in rconn.execute("PRAGMA table_info(dream_runs)").fetchall()}
        assert {"model_tier", "model_used", "plan_summary", "input_tokens", "output_tokens", "thinking_tokens"} <= cols
    finally:
        store.close()


def test_workbench_dream_skill_api_and_jsdom_goal_ui(tmp_path: Path) -> None:
    app = create_workbench_app(tmp_path)
    client = TestClient(app)

    g1 = client.get("/api/v1/dream/config")
    assert g1.status_code == 200
    body1 = g1.json()
    assert body1["config"]["model_tier"] == "skill_auto"
    assert body1["curator_skill"]["model_policy"]["default_route"] == "cloud_lightweight"

    p1 = client.post("/api/v1/dream/config", json={"extraction_goal": "重点沉淀产品设计原则"})
    assert p1.status_code == 200
    assert p1.json()["config"]["extraction_goal"] == "重点沉淀产品设计原则"

    sk_get = client.get("/api/v1/dream/skill")
    assert sk_get.status_code == 200
    assert "model_policy" in sk_get.json()["skill"]["raw_markdown"]

    sk_save = client.post(
        "/api/v1/dream/skill",
        json={"markdown": "---\nname: context-curator\nversion: '3.2'\nmodel_policy:\n  default_route: cloud_lightweight\n---\n# Custom Skill"},
    )
    assert sk_save.status_code == 200
    assert sk_save.json()["skill"]["is_user_override"] is True
    assert load_curator_skill(tmp_path)["version"] == "3.2"

    sk_reset = client.post("/api/v1/dream/skill/reset")
    assert sk_reset.status_code == 200
    assert sk_reset.json()["skill"]["is_user_override"] is False

    # JSDOM check of Goal input, Skill constraint bar, Skill editor toggle, and cloud presets
    repo_root = Path(__file__).resolve().parents[1]
    jsdom_dir = repo_root / "extensions" / "browser" / "node_modules"
    if not (jsdom_dir / "jsdom").is_dir():
        common = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=repo_root, text=True, capture_output=True, check=True, timeout=5,
        )
        jsdom_dir = Path(common.stdout.strip()).parent / "extensions" / "browser" / "node_modules"
    assert (jsdom_dir / "jsdom").is_dir(), "Install jsdom with npm ci in extensions/browser"
    html = _render_workbench_html()
    html_path = tmp_path / "wb.html"
    html_path.write_text(html, encoding="utf-8")
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const html = fs.readFileSync(process.argv[1], 'utf8');
const errs = [];
const dom = new JSDOM(html, {
  url: 'http://127.0.0.1:8765/#today',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.localStorage.setItem('rawmemory_quickstart_dismissed_v1', '1');
    win.addEventListener('error', (e) => errs.push(String(e.message || e)));
    win.addEventListener('unhandledrejection', (e) => errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.fetch = mockFetch;
  },
});
const w = dom.window;
async function mockFetch(url) {
  if (String(url).includes('/api/v1/dream/skill')) {
    return { ok: true, status: 200, json: async () => ({ ok: true, skill: { raw_markdown: '---\nname: context-curator\n---\n# Skill Body', is_user_override: false, model_policy: { default_route: 'cloud_lightweight' } } }) };
  }
  return { ok: true, status: 200, json: async () => ({}), text: async () => '{}' };
}
setTimeout(async () => {
  const ctrl = w.eval('DREAM_CTRL_STATE');
  ctrl.loaded = true;
  w.switchTab('organize');
  ctrl.data = {
    config: { enabled: true, runner_mode: 'openai_compat', model_tier: 'skill_auto', extraction_goal: '聚焦产品与架构决策', schedule_hour: 23, schedule_minute: 30, auto_triage_noise: true, openai_compat: {} },
    curator_skill: { name: 'context-curator', version: '3.0', is_user_override: false, default_goal: '默认目标', model_policy: { default_route: 'cloud_lightweight', escalation_policy: { allow_strong_escalation: true } } },
    runners: { active_runner: 'agy', recommended_runner: 'agy', has_automated_runner: true, runners: [{ kind: 'agy', label: 'Antigravity CLI', ready: true, lightweight_model: 'gemini-4-carbon-low' }] },
    scheduler: { schedule_label: '23:30', launchagent_installed: true },
  };
  ctrl.runs = [{
    started_at: Date.now() - 60000, status: 'succeeded', runner_kind: 'agy',
    memories_added: 2, decisions_added: 1, model_tier: 'skill_auto',
    model_used: 'gemini-4-carbon-low', plan_summary: '[single_lightweight] 聚焦架构决策',
    input_tokens: 4200, output_tokens: 300,
  }];
  const host = w.document.querySelector('#tab-organize #dream-status-host');
  if (!host) throw new Error('Missing daily settings host');
  w.renderDreamStatusSlot();
  const goalInput = w.document.getElementById('dc_extraction_goal');
  const toggleBtn = host.querySelector('[data-dc-action="toggle-skill-editor"]');
  if (toggleBtn) toggleBtn.click();
  await new Promise((r) => setTimeout(r, 60));
  const ta = w.document.getElementById('dc_skill_editor_ta');
  const presetBtn = host.querySelector('[data-dc-preset="gemini-flash"]');
  if (presetBtn) presetBtn.click();
  console.log(JSON.stringify({
    errs,
    goalVal: goalInput ? goalInput.value : null,
    skillTaVal: ta ? ta.value : null,
    text: host.textContent,
    runText: host.querySelector('.dc-run-row').textContent,
    urlVal: (w.document.getElementById('dc_oai_url') || {}).value || '',
    mdlVal: (w.document.getElementById('dc_oai_model') || {}).value || '',
    envVal: (w.document.getElementById('dc_oai_env') || {}).value || '',
  }));
  process.exit(0);
}, 120);
"""
    env = {**os.environ, "NODE_PATH": str(jsdom_dir)}
    proc = subprocess.run(["node", "-e", script, str(html_path)], capture_output=True, text=True, env=env, timeout=30.0)
    assert proc.returncode == 0, f"JSDOM failed:\n{proc.stdout}\n{proc.stderr}"
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["errs"] == []
    assert out["goalVal"] == "聚焦产品与架构决策"
    assert "# Skill Body" in (out["skillTaVal"] or "")
    assert "模型与提取约束由整理 Skill 管理" in out["text"]
    assert "Gemini 轻量档 · 约 4.5 千字" in out["runText"]
    assert "gemini-4-carbon-low" not in out["text"]
    assert out["urlVal"] == "https://generativelanguage.googleapis.com/v1beta/openai"
    assert out["mdlVal"] == "gemini-2.5-flash"
    assert out["envVal"] == "GEMINI_API_KEY"
    assert HEADLESS_DREAM_SENTINEL not in out["text"]


def test_security_and_review_hardening_model_tokens_yaml_and_all_noise(tmp_path: Path) -> None:
    """Covers review findings: leading-hyphen injection, foreign model bypass, strict YAML, inline ---, all-skip-noise."""
    import pytest

    from context_hub.curation_rules import parse_skill_frontmatter

    # 1. Leading hyphen model injection rejected everywhere
    mcp_p = tmp_path / "mcp.json"
    argv_g, _ = _build_cli_invocation(
        "gemini", executable="/bin/gemini", prompt_text="hi", mcp_config_path=mcp_p, timeout_seconds=60, model="--yolo"
    )
    assert "--yolo" not in argv_g and "-m" not in argv_g

    argv_v, _ = _build_vault_cli_invocation(
        "agy", executable="/bin/agy", prompt_text="hi", read_only=True, timeout_seconds=60, model="--dangerously-skip-permissions"
    )
    assert "--dangerously-skip-permissions" not in argv_v and "--model" not in argv_v

    # 2. Foreign lightweight token from Planner on non-agy runner cannot cause fallback escalation
    policy = load_curator_skill(tmp_path)["model_policy"]
    cfg = load_dream_config(tmp_path)
    plan_checked = _validate_extraction_plan(
        {
            "execution_strategy": "single_lightweight",
            "selected_models": {"extract": "--yolo-flash", "synthesize": "--yolo"},
            "episode_plan": [{"episode_id": "ep_1", "action": "skip_noise", "reason": "noise"}],
        },
        brief={"episode_ids": ["ep_1"], "pending_annotations_count": 0},
        skill_policy=policy,
        available_models=[],
        runner_kind="claude",
    )
    assert plan_checked["selected_models"] == {"extract": "", "synthesize": ""}
    # All-skip_noise with 0 pending annotations auto-promotes to skip_low_signal!
    assert plan_checked["execution_strategy"] == "skip_low_signal"

    # Foreign token `flash-lite` on `claude` must fall back to claude's Skill lightweight (`haiku`), never pass `flash-lite`
    assert resolve_cli_model_for_stage(
        "claude", stage="single", config=cfg, data_dir=tmp_path, requested_model="flash-lite"
    ) == ("haiku", None)

    # 3. Inline `---` inside YAML string value does not break frontmatter parsing
    inline_md = '---\nname: context-curator\ndefault_goal: "Focus A --- Focus B"\n---\n\n# Body text\n'
    meta, body = parse_skill_frontmatter(inline_md, strict=True)
    assert meta["default_goal"] == "Focus A --- Focus B"
    assert body == "# Body text"

    # 4. Invalid YAML frontmatter is rejected BEFORE writing to disk
    bad_md = "---\nname: context-curator\nmodel_policy: [unclosed\n---\n\n# Body\n"
    with pytest.raises(ValueError, match="YAML"):
        save_curator_skill(tmp_path, bad_md)
    assert not (tmp_path / "skills" / "context-curator" / "SKILL.md").exists()
