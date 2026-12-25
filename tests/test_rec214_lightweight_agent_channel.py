"""Comprehensive end-to-end tests for REC-214 (All 3 Phases):

Phase 1:
  - Agent-optimized CLI consumption loop (`raw-memory recall`, `expand`, `remember` incl. `--dry-run`,
    `--budget`, privacy boundary blocking `local_only`/`vault`, outbound secret redaction).
  - `raw-memory agent audit | pause | resume | slim` + `<5ms` zero-DB `hook-context` pause short-circuit
    and opt-in per-project `<=350 tok` hook cap.
Phase 2:
  - Default Zero-MCP single-skill (`cli`, <=80 tok startup / <=60 tok frontmatter) for all 7 Coding Agents
    with zero edits to `mcpServers` / `hooks.json` / `CLAUDE.md` / `GEMINI.md` / `AGENTS.md`.
  - Default 3-tool `lite` MCP (`recall`, `expand`, `remember`, <=500 tok serialized `tools/list` schema)
    for non-skill clients (`claude_desktop`, `zed`).
  - Shared `.gemini/GEMINI.md` safety across `antigravity` & `gemini_cli`.
Phase 3:
  - Workbench `/api/v1/connect/local/{pause,resume,slim-down,layers,{client_id}/injection-preview}` APIs.
  - JSDOM UI verification of `.chub-hygiene-bar`, Token Bill pills, 1-Click Slim-Down, per-layer switches,
    Injection Preview modal, `#today` paused chip, and strict M3 CTA invariants.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import subprocess
import time
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from context_eval.agent_connect import (
    AGY_HOOK_KEY,
    RULE_START_MARK,
    SINGLE_CLI_SKILL_NAME,
    _extract_skill_frontmatter,
    get_agents_connect_status,
    install_agent_mcp,
)
from context_eval.agent_connect import (
    test_mcp_stdio_handshake as run_mcp_stdio_handshake,
)
from context_eval.workbench import _render_workbench_html
from context_eval.workbench_connect import build_connect_router
from context_hub import cli as hub_cli
from context_hub.markdown_sync import estimate_text_tokens
from context_hub.mcp_server import (
    MCP_INSTRUCTIONS_LITE,
    build_mcp_server,
    measure_mcp_profile_tokens,
)
from context_hub.models import MemoryCurationIn, ProjectProfileIn, RawEventIn
from context_hub.store import HubStore

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _seed_rec214_store(hub_dir: Path) -> dict[str, str]:
    store = HubStore(hub_dir)
    now = int(time.time() * 1000)

    ev_pub1 = store.ingest_event(
        RawEventIn(
            source="ai_chat",
            kind="turn",
            t_start=now - 120_000,
            actor="self",
            project="alpha-core",
            content={
                "title": "Alpha Architecture Discussion",
                "text": "Let's use lightweight CLI recall with strict 600-token budget.",
            },
            context={"session_id": "sess_alpha_1"},
            provenance={"connector": "test", "source_id": "rec214-pub-1"},
            privacy={"tier": "shareable"},
        )
    )["event"]["id"]
    # Inject a realistic token pattern into the shareable row directly to verify outbound redaction defense-in-depth
    with store._tx(True) as conn:
        conn.execute(
            "UPDATE raw_events SET body_text = body_text || ? WHERE id = ?",
            (" Outbound leak probe: ghp_1234567890abcdefghij1234567890abcd", ev_pub1),
        )

    ev_pub2 = store.ingest_event(
        RawEventIn(
            source="ai_chat",
            kind="turn",
            t_start=now - 60_000,
            actor="assistant",
            project="alpha-core",
            content={
                "title": "Alpha Followup",
                "text": "Confirmed: CLI recall + single skill keeps startup under 80 tokens.",
            },
            context={"session_id": "sess_alpha_1"},
            provenance={"connector": "test", "source_id": "rec214-pub-2"},
            privacy={"tier": "shareable"},
        )
    )["event"]["id"]

    ev_beta = store.ingest_event(
        RawEventIn(
            source="notes.manual",
            kind="note",
            t_start=now - 30_000,
            actor="self",
            project="beta-mobile",
            content={"title": "Beta Mobile Note", "text": "BETA_MOBILE_ONLY_MARKER_777 SwiftUI layout"},
            provenance={"connector": "test", "source_id": "rec214-beta-1"},
            privacy={"tier": "shareable"},
        )
    )["event"]["id"]

    ev_priv = store.ingest_event(
        RawEventIn(
            source="notes.manual",
            kind="note",
            t_start=now - 20_000,
            actor="self",
            project="alpha-core",
            content={"title": "Private Medical Note", "text": "TOP_SECRET_LOCAL_ONLY_REC214_DO_NOT_LEAK"},
            provenance={"connector": "test", "source_id": "rec214-priv-1"},
            privacy={"tier": "local_only"},
        )
    )["event"]["id"]

    ev_vault = store.ingest_event(
        RawEventIn(
            source="vault",
            kind="credential",
            t_start=now - 10_000,
            actor="self",
            project="alpha-core",
            content={"title": "Bank Card", "text": "VAULT_SECRET_CARD_4242_DO_NOT_LEAK"},
            provenance={"connector": "test", "source_id": "rec214-vault-1"},
            privacy={"tier": "local_only"},
        )
    )["event"]["id"]

    store.upsert_project_profile(
        ProjectProfileIn(
            project="alpha-core",
            display_name="Alpha Core",
            summary="Lightweight CLI-first agent memory core.",
            repos=["org/alpha-core"],
            evidence_ids=[ev_pub1],
        )
    )
    store.upsert_project_profile(
        ProjectProfileIn(
            project="beta-mobile",
            display_name="Beta Mobile",
            summary="Mobile companion app.",
            repos=["org/beta-mobile"],
            evidence_ids=[ev_beta],
        )
    )

    mem_alpha = store.save_manual_memory(
        MemoryCurationIn(
            title="Prefer CLI First Recall",
            body="Always use raw-memory recall CLI with compact token budgets before answering.",
            kind="preference",
            project="alpha-core",
            evidence_ids=[ev_pub1],
        )
    )["id"]
    mem_beta = store.save_manual_memory(
        MemoryCurationIn(
            title="Beta Mobile Animation Rule",
            body="BETA_MOBILE_ONLY_MARKER_777 keep spring damping at 0.82.",
            kind="preference",
            project="beta-mobile",
            evidence_ids=[ev_beta],
        )
    )["id"]
    mem_priv = store.save_manual_memory(
        MemoryCurationIn(
            title="Private Household Secret",
            body="TOP_SECRET_LOCAL_ONLY_REC214_DO_NOT_LEAK",
            kind="manual",
            project="alpha-core",
            evidence_ids=[ev_priv],
        ),
        allow_local_only=True,
    )["id"]

    store.close()
    return {
        "ev_pub1": ev_pub1,
        "ev_pub2": ev_pub2,
        "ev_beta": ev_beta,
        "ev_priv": ev_priv,
        "ev_vault": ev_vault,
        "mem_alpha": mem_alpha,
        "mem_beta": mem_beta,
        "mem_priv": mem_priv,
    }


def test_default_coding_agent_install_zero_mcp_and_le_80_tokens(tmp_path: Path) -> None:
    """All 7 Coding Agents default to Zero-MCP single skill (<=80 tok); Claude Desktop & Zed default to Lite MCP (<=500 tok)."""
    hub_dir = tmp_path / "hub_defaults"
    fake_home = tmp_path / "home_defaults"
    HubStore(hub_dir).close()

    # Pre-populate realistic configs, rules, and hooks for coding agents to prove ZERO modifications
    pre_files: dict[Path, str] = {
        fake_home / ".gemini" / "antigravity" / "mcp_config.json": json.dumps({"mcpServers": {"keep": {"command": "true"}}}),
        fake_home / ".gemini" / "GEMINI.md": "# Personal Gemini Rule\nKeep edits minimal.\n",
        fake_home / ".gemini" / "config" / "hooks.json": json.dumps({"custom-hook": {"enabled": True}}),
        fake_home / ".claude.json": json.dumps({"numStartups": 3, "mcpServers": {"keep-cc": {"command": "echo"}}}),
        fake_home / ".claude" / "CLAUDE.md": "# Personal Claude Rule\n",
        fake_home / ".claude" / "settings.json": json.dumps({"theme": "dark", "hooks": {}}),
        fake_home / ".codex" / "config.toml": 'model = "o3"\n',
        fake_home / ".codex" / "AGENTS.md": "# Personal Codex Rule\n",
        fake_home / ".cursor" / "mcp.json": json.dumps({"mcpServers": {"keep-cur": {"command": "echo"}}}),
        fake_home / ".codeium" / "windsurf" / "mcp_config.json": json.dumps({"mcpServers": {}}),
        fake_home / ".codeium" / "windsurf" / "memories" / "global_rules.md": "# Windsurf Rule\n",
        fake_home / ".gemini" / "settings.json": json.dumps({"theme": "Default", "mcpServers": {}}),
        fake_home / ".config" / "opencode" / "opencode.json": json.dumps({"model": "sonnet", "mcp": {}}),
        fake_home / ".config" / "opencode" / "AGENTS.md": "# OpenCode Rule\n",
    }
    for p, content in pre_files.items():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")

    coding_agents = (
        "antigravity",
        "claude_code",
        "codex",
        "cursor",
        "windsurf",
        "gemini_cli",
        "opencode",
    )
    for cid in coding_agents:
        res = install_agent_mcp(cid, data_dir=hub_dir, home_dir=fake_home)
        assert res["ok"] is True
        assert res["mode"] == "cli"
        assert res["installed_layers"] == ["skills"]
        cl = res["client"]
        assert cl["connected"] is True
        assert cl["up_to_date"] is True
        assert cl["needs_upgrade"] is False
        assert cl["channel_mode"] == "cli"
        assert cl["layers"]["mcp"]["connected"] is False
        assert cl["layers"]["rule"]["installed"] is False
        assert cl["layers"]["hook"]["installed"] is False
        assert cl["layers"]["skills"]["mode"] == "single"
        assert cl["layers"]["skills"]["installed_names"] == [SINGLE_CLI_SKILL_NAME]

        # Hard AC: static startup footprint <= 80 tokens & frontmatter <= 60 tokens
        tb = cl["token_bill"]
        assert tb["startup_tokens"] <= 80, f"{cid} startup_tokens={tb['startup_tokens']} > 80"
        assert tb["layers"]["mcp"] == 0
        assert tb["layers"]["rule"] == 0
        assert tb["layers"]["hook"] == 0
        assert tb["is_legacy_4layer"] is False

        skill_md_path = Path(cl["layers"]["skills"]["path"]) / SINGLE_CLI_SKILL_NAME / "SKILL.md"
        assert skill_md_path.is_file()
        fm = _extract_skill_frontmatter(skill_md_path.read_text(encoding="utf-8"))
        assert math.ceil(len(fm) / 4) <= 60, f"Skill frontmatter char/4={math.ceil(len(fm)/4)} > 60"
        assert len(fm.split()) <= 45

    # Every pre-populated MCP config, global rule, and hooks file MUST be byte-identical (0 edits!)
    for p, orig_content in pre_files.items():
        assert p.read_text(encoding="utf-8") == orig_content, f"Unexpected modification to {p}"

    # Non-skill clients (`claude_desktop`, `zed`) default to 3-tool `lite` MCP (<= 500 tokens)
    for cid in ("claude_desktop", "zed"):
        res = install_agent_mcp(cid, data_dir=hub_dir, home_dir=fake_home)
        assert res["ok"] is True
        assert res["mode"] == "lite"
        assert res["installed_layers"] == ["mcp"]
        cl = res["client"]
        assert cl["connected"] is True
        assert cl["up_to_date"] is True
        assert cl["channel_mode"] == "lite_mcp"
        assert cl["existing_profile"] == "lite"
        assert cl["token_bill"]["startup_tokens"] <= 500
        assert cl["token_bill"]["is_legacy_4layer"] is False


def test_lite_mcp_stdio_handshake_schema_le_500_tokens_and_privacy(tmp_path: Path) -> None:
    """Verify `lite` MCP exposes exact 3 tools, <=500 tok serialized schema, <=45 tok instructions, and strict privacy."""
    hub_dir = tmp_path / "hub_lite_mcp"
    ids = _seed_rec214_store(hub_dir)

    # 1. Instruction & measured schema budgets
    assert estimate_text_tokens(MCP_INSTRUCTIONS_LITE) <= 45
    measured = measure_mcp_profile_tokens("lite")
    assert measured["tool_count"] == 3
    assert measured["tools_tokens"] <= 500
    assert measured["total_tokens"] <= 500

    # 2. Real stdio JSON-RPC 2.0 handshake against `raw-memory mcp --profile lite`
    hs = run_mcp_stdio_handshake(hub_dir, profile="lite")
    assert hs["ok"] is True, f"Lite handshake failed: {hs}"
    assert hs["profile"] == "lite"
    assert hs["tool_count"] == 3
    assert set(hs["tool_names"]) == {"recall", "expand", "remember"}
    assert hs["resource_count"] == 0, "Lite MCP must skip registering heavy resources"
    # Deterministic char/4 & whitespace verification
    assert math.ceil(hs["tools_schema_chars"] / 4) <= 500
    assert hs["tools_schema_tokens"] <= 500
    assert hs["total_schema_tokens"] <= 500

    # 3. Direct tool invocations verify privacy isolation + secret redaction + remember
    store = HubStore(hub_dir)
    try:
        mcp = build_mcp_server(store, profile="lite")

        async def _run() -> None:
            tools = await mcp.list_tools()
            assert {t.name for t in tools} == {"recall", "expand", "remember"}
            raw_json = json.dumps(
                [t.model_dump(mode="json", exclude_none=True) for t in tools],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            assert math.ceil(len(raw_json) / 4) <= 500
            assert len(raw_json.split()) <= 250

            _, rec = await mcp.call_tool("recall", {"query": "CLI recall", "project": "alpha-core", "budget": 500})
            dumped = json.dumps(rec, ensure_ascii=False)
            assert "TOP_SECRET_LOCAL_ONLY_REC214" not in dumped
            assert "VAULT_SECRET_CARD_4242" not in dumped
            assert "ghp_1234567890abcdefghij" not in dumped

            _, exp = await mcp.call_tool("expand", {"id": ids["ev_pub1"], "level": "raw"})
            exp_dump = json.dumps(exp, ensure_ascii=False)
            assert "ghp_1234567890abcdefghij" not in exp_dump
            assert "REDACTED" in exp_dump

            _, rem = await mcp.call_tool(
                "remember",
                {
                    "title": "Lite Remember Preference",
                    "body": "Always keep MCP schema below 500 tokens.",
                    "quote": "Remember to keep Lite MCP schema under 500 tokens",
                    "kind": "preference",
                    "project": "alpha-core",
                },
            )
            assert rem["memory"]["id"].startswith("mem_")
            assert rem["auto_created_evidence_id"].startswith("ev_")

        asyncio.run(_run())
    finally:
        store.close()


def test_cli_recall_expand_remember_loop_privacy_budget_and_dry_run(tmp_path: Path, capsys) -> None:
    """Exercise `raw-memory recall`, `expand`, and `remember` end-to-end with privacy, budgets, and exit codes."""
    hub_dir = tmp_path / "hub_cli_loop"
    ids = _seed_rec214_store(hub_dir)

    # 1. `raw-memory recall` plain text + brief + budget
    rc = hub_cli.main(["--data-dir", str(hub_dir), "recall", "CLI recall", "--budget", "300", "--brief"])
    assert rc == 0
    out_plain = capsys.readouterr().out
    assert "hits" in out_plain and "tokens" in out_plain
    assert "TOP_SECRET_LOCAL_ONLY_REC214" not in out_plain
    assert "VAULT_SECRET_CARD_4242" not in out_plain
    assert "ghp_1234567890abcdefghij" not in out_plain

    # 2. `raw-memory recall --json`
    rc = hub_cli.main(["recall", "CLI recall", "--project", "alpha-core", "--budget", "500", "--json", "--data-dir", str(hub_dir)])
    assert rc == 0
    rec_json = json.loads(capsys.readouterr().out)
    assert rec_json["ok"] is True
    assert rec_json["estimated_tokens"] > 0
    assert "TOP_SECRET_LOCAL_ONLY_REC214" not in json.dumps(rec_json)

    # 3. `raw-memory expand` on shareable raw event (redacts token + includes ±1 context window)
    rc = hub_cli.main(["--data-dir", str(hub_dir), "expand", ids["ev_pub1"], "--level", "raw", "--budget", "600"])
    assert rc == 0
    exp_out = capsys.readouterr().out
    assert "ghp_1234567890abcdefghij" not in exp_out
    assert "REDACTED" in exp_out
    assert "Surrounding Context" in exp_out

    # 4. `raw-memory expand` strictly blocks local_only and vault records with exit code 2
    rc_priv = hub_cli.main(["--data-dir", str(hub_dir), "expand", ids["ev_priv"], "--json"])
    assert rc_priv == 2
    priv_err = json.loads(capsys.readouterr().out)
    assert priv_err["ok"] is False and priv_err["error"] == "blocked_privacy"
    assert "TOP_SECRET_LOCAL_ONLY_REC214" not in json.dumps(priv_err)

    rc_vault = hub_cli.main(["--data-dir", str(hub_dir), "expand", ids["ev_vault"], "--json"])
    assert rc_vault == 2
    vault_err = json.loads(capsys.readouterr().out)
    assert vault_err["ok"] is False and vault_err["error"] == "blocked_privacy"
    assert "VAULT_SECRET_CARD_4242" not in json.dumps(vault_err)

    rc_missing = hub_cli.main(["--data-dir", str(hub_dir), "expand", "ev_does_not_exist", "--json"])
    assert rc_missing == 1
    assert json.loads(capsys.readouterr().out)["error"] == "not_found"

    # 5. `raw-memory remember --dry-run` validates and warns on duplicates WITHOUT mutating SQLite
    store_before = HubStore(hub_dir)
    count_before = len(store_before.list_memories(agent=True))
    store_before.close()

    rc_dry = hub_cli.main([
        "--data-dir", str(hub_dir),
        "remember", "Prefer CLI First Recall",
        "--body", "Always use raw-memory recall CLI with compact token budgets.",
        "--quote", "Remember I prefer CLI first recall",
        "--kind", "preference",
        "--project", "alpha-core",
        "--dry-run",
        "--json",
    ])
    assert rc_dry == 0
    dry_res = json.loads(capsys.readouterr().out)
    assert dry_res["ok"] is True and dry_res["dry_run"] is True
    assert len(dry_res["similar_existing"]) >= 1

    store_after_dry = HubStore(hub_dir)
    assert len(store_after_dry.list_memories(agent=True)) == count_before
    store_after_dry.close()

    # 6. `raw-memory remember` missing both --quote and --evidence-id fails cleanly
    rc_bad = hub_cli.main(["--data-dir", str(hub_dir), "remember", "No Provenance", "--body", "Missing quote", "--json"])
    assert rc_bad == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False

    # 7. Real `raw-memory remember` persists L0 quote + L3 memory
    rc_save = hub_cli.main([
        "--data-dir", str(hub_dir),
        "remember", "CLI Test Workflow",
        "--body", "Always run ruff and pytest before committing.",
        "--quote", "记住每次提交前都要跑 ruff 和 pytest",
        "--kind", "workflow",
        "--project", "alpha-core",
        "--json",
    ])
    assert rc_save == 0
    saved = json.loads(capsys.readouterr().out)
    assert saved["ok"] is True
    assert saved["memory"]["id"].startswith("mem_")
    assert saved["auto_created_evidence_id"].startswith("ev_")


def test_cli_agent_audit_pause_resume_slim_and_hook_short_circuit(tmp_path: Path, capsys) -> None:
    """Verify audit, Clean-Room Pause (zero injections + hook short-circuit), exact Resume, and 1-Click Slim-Down."""
    hub_dir = tmp_path / "hub_agent_ops"
    fake_home = tmp_path / "home_agent_ops"
    _seed_rec214_store(hub_dir)

    # Pre-seed user configs to confirm non-destructive handling
    agy_rule = fake_home / ".gemini" / "GEMINI.md"
    agy_rule.parent.mkdir(parents=True, exist_ok=True)
    agy_rule.write_text("# User Shared Gemini Rule\nDo not lose this line.\n", encoding="utf-8")

    cc_rule = fake_home / ".claude" / "CLAUDE.md"
    cc_rule.parent.mkdir(parents=True, exist_ok=True)
    cc_rule.write_text("# User Claude Rule\nKeep me.\n", encoding="utf-8")
    cc_settings = fake_home / ".claude" / "settings.json"
    cc_settings.write_text(
        json.dumps({"theme": "dark", "hooks": {"SessionStart": [{"matcher": "startup", "hooks": [{"type": "command", "command": "echo keep"}]}]}}),
        encoding="utf-8",
    )

    # Install legacy heavy 4-layer setup across 3 coding agents (including shared GEMINI.md pair) + Claude Desktop
    for cid in ("antigravity", "gemini_cli", "claude_code"):
        install_agent_mcp(
            cid,
            data_dir=hub_dir,
            home_dir=fake_home,
            profile="compact",
            install_rule=True,
            install_skills=True,
            install_hook=True,
        )
    install_agent_mcp("claude_desktop", data_dir=hub_dir, home_dir=fake_home, profile="compact")

    # 1. `raw-memory agent audit --json`
    rc_aud = hub_cli.main(["--data-dir", str(hub_dir), "agent", "audit", "--home-dir", str(fake_home), "--json"])
    assert rc_aud == 0
    aud = json.loads(capsys.readouterr().out)
    assert aud["paused"] is False
    assert aud["legacy_4layer_count"] == 4
    assert aud["total_startup_tokens"] > 10_000
    assert len(aud["warnings"]) == 4

    # 2. `raw-memory agent pause --json` strips ALL injections while preserving user lines & hooks
    rc_pause = hub_cli.main(["--data-dir", str(hub_dir), "agent", "pause", "--home-dir", str(fake_home), "--json"])
    assert rc_pause == 0
    paused = json.loads(capsys.readouterr().out)
    assert paused["paused"] is True
    assert set(paused["paused_clients"]) == {"antigravity", "gemini_cli", "claude_code", "claude_desktop"}
    assert paused["freed_tokens"] > 10_000

    # User content intact, ALL Raw Memory blocks gone
    assert "Do not lose this line." in agy_rule.read_text(encoding="utf-8")
    assert RULE_START_MARK not in agy_rule.read_text(encoding="utf-8")
    assert "Keep me." in cc_rule.read_text(encoding="utf-8")
    assert RULE_START_MARK not in cc_rule.read_text(encoding="utf-8")
    cc_hooks_after = json.loads(cc_settings.read_text(encoding="utf-8"))["hooks"]["SessionStart"]
    assert len(cc_hooks_after) == 1 and cc_hooks_after[0]["hooks"][0]["command"] == "echo keep"
    assert not (fake_home / ".gemini" / "config" / "hooks.json").exists() or AGY_HOOK_KEY not in json.loads(
        (fake_home / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8")
    )

    # `hook-context` MUST short-circuit immediately to `{}` / `""` when paused!
    assert hub_cli._render_hook_context_output(hub_dir, fmt="claude") == "{}"
    assert hub_cli._render_hook_context_output(hub_dir, fmt="antigravity") == "{}"
    assert hub_cli._render_hook_context_output(hub_dir, fmt="plain") == ""

    # Double-pausing is idempotent and does NOT overwrite pre-pause snapshot
    rc_pause2 = hub_cli.main(["--data-dir", str(hub_dir), "agent", "pause", "--home-dir", str(fake_home), "--json"])
    assert rc_pause2 == 0
    paused2 = json.loads(capsys.readouterr().out)
    assert paused2["already_paused"] is True
    assert set(paused2["paused_clients"]) == {"antigravity", "gemini_cli", "claude_code", "claude_desktop"}

    # 3. `raw-memory agent resume --json` restores exact pre-pause layers cleanly
    rc_res = hub_cli.main(["--data-dir", str(hub_dir), "agent", "resume", "--home-dir", str(fake_home), "--json"])
    assert rc_res == 0
    resumed = json.loads(capsys.readouterr().out)
    assert resumed["paused"] is False and resumed["was_paused"] is True
    assert set(resumed["restored_clients"]) == {"antigravity", "gemini_cli", "claude_code", "claude_desktop"}
    assert agy_rule.read_text(encoding="utf-8").count(RULE_START_MARK) == 1
    assert cc_rule.read_text(encoding="utf-8").count(RULE_START_MARK) == 1

    # Opt-in per-project `hook-context` strictly enforces <=350 tokens & project scoping
    scoped_out = hub_cli._render_hook_context_output(
        hub_dir, fmt="plain", project="alpha-core", max_tokens=350
    )
    assert "alpha-core" in scoped_out
    assert "BETA_MOBILE_ONLY_MARKER_777" not in scoped_out
    assert estimate_text_tokens(scoped_out) <= 350

    # 4. `raw-memory agent slim --all --json` shrinks all 4 legacy clients cleanly + keeps backups
    rc_slim = hub_cli.main(["--data-dir", str(hub_dir), "agent", "slim", "--all", "--home-dir", str(fake_home), "--json"])
    assert rc_slim == 0
    slimmed = json.loads(capsys.readouterr().out)
    assert set(slimmed["slimmed_ids"]) == {"antigravity", "gemini_cli", "claude_code", "claude_desktop"}
    assert slimmed["saved_tokens"] > 10_000
    assert slimmed["after_total_tokens"] <= (80 * 3 + 500)
    assert RULE_START_MARK not in agy_rule.read_text(encoding="utf-8")
    assert "Do not lose this line." in agy_rule.read_text(encoding="utf-8")
    assert (fake_home / ".claude.json.rawmemory.bak").is_file()

    st_final = {c["id"]: c for c in get_agents_connect_status(hub_dir, home_dir=fake_home)["clients"]}
    assert st_final["antigravity"]["channel_mode"] == "cli"
    assert st_final["gemini_cli"]["channel_mode"] == "cli"
    assert st_final["claude_code"]["channel_mode"] == "cli"
    assert st_final["claude_desktop"]["channel_mode"] == "lite_mcp"


def test_workbench_connect_rec214_api_endpoints(tmp_path: Path) -> None:
    """Verify all new Phase 3 Workbench Connect Hub endpoints (`/pause`, `/resume`, `/slim-down`, `/layers`, `/injection-preview`)."""
    hub_dir = tmp_path / "hub_wb_api"
    fake_home = tmp_path / "home_wb_api"
    _seed_rec214_store(hub_dir)

    # Seed legacy 4-layer on antigravity + claude_code
    install_agent_mcp(
        "antigravity",
        data_dir=hub_dir,
        home_dir=fake_home,
        profile="compact",
        install_rule=True,
        install_skills=True,
        install_hook=True,
    )
    install_agent_mcp(
        "claude_code",
        data_dir=hub_dir,
        home_dir=fake_home,
        profile="compact",
        install_rule=True,
        install_skills=True,
        install_hook=True,
    )

    app = FastAPI()
    app.include_router(build_connect_router(hub_dir, home_dir=fake_home))
    client = TestClient(app)

    # 1. Overview exposes enriched local token bill & legacy count
    ov = client.get("/api/v1/connect/overview").json()
    assert ov["ok"] is True
    assert ov["local"]["paused"] is False
    assert ov["local"]["legacy_4layer_count"] == 2
    assert ov["local"]["total_startup_tokens"] > 5000

    # 2. Injection preview returns exact files, paths, token bill & verbatim text
    prev = client.get("/api/v1/connect/local/claude_code/injection-preview").json()
    assert prev["ok"] is True
    assert prev["client_id"] == "claude_code"
    assert len(prev["files"]) >= 4
    assert any(f["layer"] == "rule" and RULE_START_MARK in f["content"] for f in prev["files"])
    assert client.get("/api/v1/connect/local/unknown_xyz/injection-preview").status_code == 404

    # 3. Clean-Room Pause & Resume via HTTP
    r_p = client.post("/api/v1/connect/local/pause")
    assert r_p.status_code == 200 and r_p.json()["paused"] is True
    ov_p = client.get("/api/v1/connect/overview").json()
    assert ov_p["local"]["paused"] is True
    assert ov_p["local"]["total_startup_tokens"] == 0

    r_r = client.post("/api/v1/connect/local/resume")
    assert r_r.status_code == 200 and r_r.json()["paused"] is False
    ov_r = client.get("/api/v1/connect/overview").json()
    assert ov_r["local"]["paused"] is False
    assert ov_r["local"]["total_startup_tokens"] > 5000

    # 4. 1-Click Slim-Down (single client first, then all)
    r_s1 = client.post("/api/v1/connect/local/slim-down", json={"client_id": "claude_code"})
    assert r_s1.status_code == 200
    s1 = r_s1.json()
    assert s1["target_mode"] == "cli"
    assert s1["after_tokens"] <= 80
    assert s1["saved_tokens"] > 2000

    r_sa = client.post("/api/v1/connect/local/slim-down", json={"all": True})
    assert r_sa.status_code == 200
    assert r_sa.json()["after_total_tokens"] <= 160

    # 5. Per-layer fine-grained control (`/layers`) including explicit mcp_profile=null & shared GEMINI.md warning
    r_l1 = client.post(
        "/api/v1/connect/local/layers",
        json={"client_id": "antigravity", "mcp_profile": "lite", "rule": True},
    )
    assert r_l1.status_code == 200
    l1 = r_l1.json()
    assert l1["client"]["layers"]["mcp"]["connected"] is True
    assert l1["client"]["layers"]["mcp"]["profile"] == "lite"
    assert l1["client"]["layers"]["rule"]["installed"] is True
    assert "gemini_cli" in l1["shared_rule_affected_peers"]

    r_l2 = client.post(
        "/api/v1/connect/local/layers",
        json={"client_id": "antigravity", "mcp_profile": None, "rule": False},
    )
    assert r_l2.status_code == 200
    l2 = r_l2.json()
    assert l2["client"]["layers"]["mcp"]["connected"] is False
    assert l2["client"]["layers"]["rule"]["installed"] is False
    assert l2["client"]["channel_mode"] == "cli"


def _find_jsdom_node_modules() -> Path | None:
    direct = _REPO_ROOT / "extensions" / "browser" / "node_modules"
    if (direct / "jsdom").exists():
        return direct
    res = subprocess.run(
        ["git", "rev-parse", "--git-common-dir"],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=5.0,
    )
    if res.returncode == 0 and res.stdout.strip():
        common_git = Path(res.stdout.strip())
        if not common_git.is_absolute():
            common_git = (_REPO_ROOT / common_git).resolve()
        cand = common_git.parent / "extensions" / "browser" / "node_modules"
        if (cand / "jsdom").exists():
            return cand
    return None


def test_workbench_rec214_hygiene_bar_layers_preview_and_today_paused_jsdom(tmp_path: Path) -> None:
    """Verify REC-214 UI controls in JSDOM: Clean-Room Pause, 1-Click Slim-Down, per-layer toggles, Preview Modal, M3 CTA invariants."""
    node_bin = shutil.which("node")
    jsdom_dir = _find_jsdom_node_modules()
    assert node_bin and jsdom_dir is not None

    wb_html = _render_workbench_html()
    payload_path = tmp_path / "rec214_ui_payload.json"
    payload_path.write_text(json.dumps({"html": wb_html}), encoding="utf-8")

    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const data = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));

const dom = new JSDOM(data.html, {
  url: 'http://127.0.0.1:8765/#agents',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.__calls = [];
    win.__paused = false;
    win.__damaged = false;
    win.__slimmed = false;
    win.localStorage.setItem('rawmemory_quickstart_dismissed_v1', '1');
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async () => {} };

    function currentClients() {
      const legacy = !win.__slimmed && !win.__paused;
      return [
        {
          id: 'claude_code',
          name: 'Claude Code',
          vendor: 'Anthropic',
          desc: 'Coding Agent',
          installed: true,
          detected: true,
          connected: !win.__paused,
          paused: win.__paused,
          up_to_date: true,
          needs_upgrade: false,
          channel_mode: win.__paused ? 'paused' : (legacy ? 'legacy_4layer' : 'cli'),
          scope_summary: '记忆 + 知识库 + Vault T1',
          restart_hint: '新开会话生效',
          config_path: '~/.claude.json',
          token_bill: {
            startup_tokens: win.__paused ? 0 : (legacy ? 5200 : 47),
            layers: { skills: win.__paused ? 0 : (legacy ? 210 : 47), mcp: legacy ? 3392 : 0, rule: legacy ? 540 : 0, hook: legacy ? 1058 : 0 },
            is_legacy_4layer: legacy,
            target_slim_tokens: 47,
          },
          layers: {
            mcp: { connected: legacy, profile: legacy ? 'compact' : '' },
            rule: { supported: true, installed: legacy, up_to_date: true },
            skills: { supported: true, installed: !win.__paused, cli_skill_installed: !win.__paused && !legacy, mode: win.__paused ? 'none' : (legacy ? 'all' : 'single'), installed_names: win.__paused ? [] : (legacy ? ['raw-memory-recall'] : ['raw-memory']), up_to_date: true },
            hook: { supported: true, installed: legacy, up_to_date: true },
          },
        },
        {
          id: 'claude_desktop',
          name: 'Claude Desktop',
          vendor: 'Anthropic',
          desc: 'Desktop App',
          installed: true,
          detected: true,
          connected: !win.__paused,
          paused: win.__paused,
          up_to_date: true,
          needs_upgrade: false,
          channel_mode: win.__paused ? 'paused' : 'lite_mcp',
          scope_summary: '记忆 + 知识库 + Vault T1',
          restart_hint: '重启生效',
          config_path: '~/Library/Application Support/Claude/claude_desktop_config.json',
          token_bill: { startup_tokens: win.__paused ? 0 : 431, layers: { skills: 0, mcp: win.__paused ? 0 : 431, rule: 0, hook: 0 }, is_legacy_4layer: false, target_slim_tokens: 431 },
          layers: { mcp: { connected: !win.__paused, profile: win.__paused ? '' : 'lite' }, rule: { supported: false, installed: false }, skills: { supported: false, installed: false }, hook: { supported: false, installed: false } },
        },
      ];
    }

    win.fetch = async (url, init = {}) => {
      const u = String(url);
      const method = String(init.method || 'GET').toUpperCase();
      const body = init.body ? JSON.parse(String(init.body)) : null;
      if (method !== 'GET' || u.includes('injection-preview')) win.__calls.push({ method, url: u, body });
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });

      if (u.startsWith('/api/agents/test')) {
        const result = ok({ok: true, handshake:{ok:true, profile:body.profile, tool_count:2, latency_ms:2},
          pack_preview:{hot_index_preview:"DELAYED_PREVIEW"}});
        if (win.__delayPreview) return new Promise(resolve=>{ win.__finishPreview=()=>resolve(result); });
        return result;
      }
      if (u.startsWith('/api/v1/connect/local/pause')) {
        win.__paused = true;
        return ok({ ok: true, paused: true, paused_clients: ['claude_code', 'claude_desktop'], freed_tokens: 5631 });
      }
      if (u.startsWith('/api/v1/connect/local/resume')) {
        win.__paused = false;
        return ok({ ok: true, paused: false, was_paused: true, restored_clients: ['claude_code', 'claude_desktop'] });
      }
      if (u.startsWith('/api/v1/connect/local/slim-down')) {
        win.__slimmed = true;
        return ok({ ok: true, slimmed_ids: ['claude_code'], slimmed_count: 1, saved_tokens: 5153 });
      }
      if (u.startsWith('/api/v1/connect/local/layers')) {
        return ok({ ok: true, client_id: body.client_id, changed_layers: ['mcp:lite'], shared_rule_affected_peers: [] });
      }
      if (u.startsWith('/api/v1/connect/local/claude_code/injection-preview')) {
        return ok({
          ok: true,
          client_id: 'claude_code',
          client_name: 'Claude Code',
          channel_mode: 'cli',
          paused: false,
          token_bill: { startup_tokens: 47, layers: { skills: 47, mcp: 0, rule: 0, hook: 0 } },
          files: [{ layer: 'skills', label: 'Skill · raw-memory', path: '~/.claude/skills/raw-memory/SKILL.md', startup_tokens: 47, content: '---\nname: raw-memory\n---' }],
        });
      }
      const cls = currentClients();
      const totalTok = cls.reduce((s, c) => s + c.token_bill.startup_tokens, 0);
      const legCnt = cls.filter((c) => c.token_bill.is_legacy_4layer).length;
      if (u.startsWith('/api/v1/connect/overview')) {
        return ok({
          ok: true,
          sources: { active_count: 2, total_events: 100, items: [{ id: 'ai_chat', label: 'AI 对话', active: true, count: 100 }] },
          local: {
            connected_count: cls.filter((c) => c.connected).length,
            detected_count: cls.length,
            total_count: cls.length,
            connected_names: cls.filter((c) => c.connected).map((c) => c.name),
            paused: win.__paused,
            pause_recovery_required: Boolean(win.__damaged),
            total_startup_tokens: totalTok,
            legacy_4layer_count: legCnt,
            clients: cls,
          },
          remote: { running: false, active_grants_count: 0, grants: [], recent_audit: [] },
        });
      }
      if (u.startsWith('/api/agents/status')) {
        return ok({
          connected_count: cls.filter((c) => c.connected).length,
          installed_count: cls.length,
          paused: win.__paused,
          total_startup_tokens: totalTok,
          legacy_4layer_count: legCnt,
          visibility: { decisions_shareable: 2, memories_shareable: 5, raw_shareable: 100, raw_local_only: 10 },
          dream_status: { due: false, memory_index_lines: 30, memory_index_max_lines: 200, new_pending_episodes: 0 },
          clients: cls,
          tools: [{ name: 'recall', group: 'read', desc: '召回记忆' }],
          tools_brief: [{ name:'get_brief',group:'read' },{ name:'expand_evidence',group:'read' }],
          brief_json: 'brief-template', brief_toml: 'brief-block',
          cli_skill_snippet: '---\nname: raw-memory\n---',
          universal_json: '{}',
          codex_toml: '',
        });
      }
      if (u.startsWith('/api/v1/today/pulse')) return ok({ recall: {}, rhythm: { active_sources_count: 1, days: [] }, echoes: [], recent_memories: [] });
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/debug/overview')) return ok({ projects: [] });
      if (u.startsWith('/api/memory/atlas')) return ok({ memories: [], decisions: [], summary: {}, user_profile: {}, project_profiles: {} });
      if (u.startsWith('/api/channels/status')) return ok({ channels: [], im_sessions: [], doctors: {} });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [] });
      if (u.startsWith('/api/vault/status')) return ok({ initialized: false, unlocked: false, pending_requests: [] });
      if (u.startsWith('/api/v1/feed/memory-diffs')) return ok({ batches: [] });
      if (u.startsWith('/api/v1/dream/config')) return ok({ config: { enabled: true }, scheduler: {}, runners: {} });
      if (u.startsWith('/api/v1/dream/runs')) return ok({ runs: [] });
      return ok({});
    };
  },
});

async function run() {
  const w = dom.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 260));
  const agTab = doc.getElementById('tab-agents');

  // 1. REC-258 compact slim-tip + inline slim CTA + M3 CTA invariants (hygiene bar removed from top hero)
  const hasSlimTip = Boolean(agTab.querySelector('.chub-slim-tip'));
  const hasHygieneBar = Boolean(agTab.querySelector('.chub-hygiene-bar'));
  const hasSlimAllBtn = Boolean(agTab.querySelector('[data-ag-action="slim-down-all"]'));
  const hasInlineSlimBtn = Boolean(agTab.querySelector('[data-ag-action="slim-down-client"][data-client-id="claude_code"]'));
  const filledLabels = Array.from(agTab.querySelectorAll('.md-btn--filled')).map((b) => b.textContent.trim());
  const dangerLabels = Array.from(agTab.querySelectorAll('.md-btn--danger')).map((b) => b.textContent.trim());

  // 2. Click 1-Click Slim-Down -> slim-tip disappears, claude_code card token pill drops to ~47 tokens
  agTab.querySelector('[data-ag-action="slim-down-all"]')?.click();
  await new Promise((r) => setTimeout(r, 120));
  const hasSlimAllAfter = Boolean(agTab.querySelector('[data-ag-action="slim-down-all"]'));
  const claudeCodeTokAfterSlim = agTab.querySelector('.agent-card[data-client-id="claude_code"] .chub-tok-pill')?.textContent?.trim() || '';

  // 3. Expand detail -> toggle per-layer switch & open Injection Preview modal
  agTab.querySelector('[data-ag-action="toggle-client-detail"][data-client-id="claude_code"]')?.click();
  await new Promise((r) => setTimeout(r, 40));
  const layerSwitchCount = agTab.querySelectorAll('.chub-layer-row .md-switch').length;
  const limited = agTab.querySelector('[data-ag-action="toggle-layer"][data-client-id="claude_code"][data-layer="mcp"][data-next-val="brief"]');
  limited?.click();
  await new Promise((r) => setTimeout(r, 80));
  await w.runAgentHandshakeTest(true);
  const selected = agTab.querySelector('#agentTestProfile')?.value;
  const readOnlyTest = selected === 'brief' && agTab.textContent.includes('brief-template')
    && agTab.textContent.includes('get_brief') && agTab.textContent.includes('expand_evidence')
    && !agTab.textContent.includes('DELAYED_PREVIEW') && w.__calls.some(c=>c.url.endsWith('/agents/test')
      && c.body.profile === 'brief' && c.body.include_pack === false && !('query' in c.body));
  const briefOnly = w.__calls.some((r) => r.url.includes('/local/layers') &&
    r.body?.client_id === 'claude_code' && r.body.mcp_profile === 'brief' && Object.keys(r.body).length === 2);
  agTab.querySelector('[data-ag-action="toggle-layer"][data-client-id="claude_code"][data-layer="mcp"]')?.click();
  await new Promise((r) => setTimeout(r, 80));

  agTab.querySelector('[data-ag-action="preview-injection"][data-client-id="claude_code"]')?.click();
  await new Promise((r) => setTimeout(r, 80));
  const modalVisible = Boolean(agTab.querySelector('.chub-preview-modal'));
  const modalText = agTab.querySelector('.chub-preview-modal')?.textContent || '';
  agTab.querySelector('.chub-preview-modal [data-ag-action="close-injection-preview"]')?.click();
  await new Promise((r) => setTimeout(r, 40));
  const modalClosed = !agTab.querySelector('.chub-preview-modal');

  // 4. Toggle Clean-Room Pause ON -> verify paused banner + header switch + `#today` status tag + M3 CTA invariant
  const select = agTab.querySelector('#agentTestProfile');
  select.value = 'lite';
  select.dispatchEvent(new w.Event('change', {bubbles:true}));
  w.__delayPreview = true;
  const delayed = w.runAgentHandshakeTest(false);
  agTab.querySelector('.md-switch[data-ag-action="toggle-clean-room"]')?.click();
  await new Promise((r) => setTimeout(r, 120));
  w.__finishPreview();
  await delayed;
  const guardedPreview = !agTab.textContent.includes('DELAYED_PREVIEW') &&
    !agTab.querySelector('[data-ag-action="run-handshake"]:enabled') && !w.STATE?.agentsTest;
  const pausedBannerVisible = Boolean(agTab.querySelector('.chub-paused-banner'));
  const pauseSwitchOn = Boolean(agTab.querySelector('.md-switch.on[data-ag-action="toggle-clean-room"]'));

  w.__damaged = true;
  await w.loadAgents(true);
  const recoveryBanner = agTab.querySelector('.chub-paused-banner')?.textContent.includes('暂停配置');
  const blockedResume = agTab.querySelector('.md-switch[data-ag-action="toggle-clean-room"]')?.disabled;
  const noResumeCTA = !agTab.querySelector('.chub-paused-banner [data-ag-action="toggle-clean-room"]');
  w.switchTab('today');
  await new Promise((r) => setTimeout(r, 120));
  const todayTab = doc.getElementById('tab-today');
  const todayPausedChip = todayTab.querySelector('.hb-status-tag.is-paused')?.textContent?.trim() || '';
  const todayFilledLabels = Array.from(todayTab.querySelectorAll('.md-btn--filled')).map((b) => b.textContent.trim());

  console.log(JSON.stringify({
    errs: w.__errs,
    hasSlimTip,
    hasHygieneBar,
    hasSlimAllBtn,
    hasInlineSlimBtn,
    filledLabels,
    dangerLabels,
    hasSlimAllAfter,
    claudeCodeTokAfterSlim,
    layerSwitchCount,
    modalVisible,
    modalHasSkillPath: modalText.includes('~/.claude/skills/raw-memory/SKILL.md'),
    modalClosed,
    pausedBannerVisible,
    briefOnly, recoveryBanner, blockedResume, noResumeCTA, readOnlyTest, guardedPreview,
    pauseSwitchOn,
    todayPausedChip,
    todayFilledLabels,
    calledUrls: w.__calls.map((c) => `${c.method} ${c.url}`),
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    env = dict(os.environ)
    env["NODE_PATH"] = str(jsdom_dir)
    proc = subprocess.run(
        [node_bin, "-e", script, str(payload_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30.0,
    )
    assert proc.returncode == 0, f"JSDOM failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    out = json.loads([ln for ln in proc.stdout.strip().splitlines() if ln.strip()][-1])

    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["hasSlimTip"] is True
    assert out["hasHygieneBar"] is False
    assert out["hasSlimAllBtn"] is True
    assert out["hasInlineSlimBtn"] is True
    assert out["filledLabels"] == ["测试连接"]
    assert set(out["dangerLabels"]) == {"断开"}
    assert out["hasSlimAllAfter"] is False
    assert "47 tokens" in out["claudeCodeTokAfterSlim"]
    assert out["layerSwitchCount"] == 4
    assert out["modalVisible"] is True
    assert out["modalHasSkillPath"] is True
    assert out["modalClosed"] is True
    assert out["pausedBannerVisible"] is True
    assert out["readOnlyTest"] and out["guardedPreview"]
    assert out["briefOnly"] and out["recoveryBanner"] and out["blockedResume"] and out["noResumeCTA"]
    assert out["pauseSwitchOn"] is True
    assert out["todayPausedChip"] == "已暂停注入"
    assert out["todayFilledLabels"] == []
    assert "POST /api/v1/connect/local/slim-down" in out["calledUrls"]
    assert "POST /api/v1/connect/local/layers" in out["calledUrls"]
    assert "GET /api/v1/connect/local/claude_code/injection-preview" in out["calledUrls"]
    assert "POST /api/v1/connect/local/pause" in out["calledUrls"]
