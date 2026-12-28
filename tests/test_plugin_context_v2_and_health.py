"""Comprehensive tests for Plugin Context v2 Contract, Dual-Lane Consumption Engine, and 6-Dimension Context Health."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from context_eval.plugin_manager import (
    PluginManager,
    build_sanitized_plugin_env,
)
from context_eval.workbench import _render_workbench_html, create_workbench_app
from context_hub.cli import _format_recall_plain
from context_hub.cli import main as cli_main
from context_hub.dream_runner import prepare_daily_dream_brief
from context_hub.knowledge_cards import KnowledgeCardStore
from context_hub.knowledge_vault import KnowledgeVaultManager
from context_hub.mcp_server import execute_expand, execute_recall
from context_hub.models import (
    CurationBatchIn,
    MemoryCurationIn,
    Privacy,
    PrivacyRuleIn,
    Provenance,
    RawEventIn,
    now_ms,
)
from context_hub.remote_mcp import _execute_cloud_tool
from context_hub.store import HubStore, HubStoreError

_BANNED_UI_JARGON = (
    "LaunchAgent",
    "程序性规则",
    "L0 原文",
    "AutoDream",
    "反查衍生",
    "raw_events",
    "content_hash",
    "upsert",
    "local_only",
    "shareable",
)


def _make_event(
    *,
    source: str,
    connector: str = "test-conn",
    source_id: str,
    title: str,
    text: str,
    t_start: int,
    t_end: int | None = None,
    valid_until: int | None = None,
    kind: str = "note",
    actor: str = "self",
    project: str | None = None,
    privacy_tier: str | None = "shareable",
    locked: bool | None = None,
    context: dict[str, Any] | None = None,
    content_hash: str | None = None,
) -> RawEventIn:
    return RawEventIn(
        source=source,
        kind=kind,
        t_start=t_start,
        t_end=t_end if t_end is not None else t_start,
        valid_until=valid_until,
        actor=actor,
        project=project,
        content={"title": title, "text": text},
        context=dict(context or {}),
        provenance=Provenance(
            connector=connector,
            source_id=source_id,
            content_hash=content_hash,
        ),
        privacy=Privacy(tier=privacy_tier, locked=locked),
    )


# ---------------------------------------------------------------------------
# 1. Content-Hash Upsert: idempotent existing vs modified update + FTS refresh
# ---------------------------------------------------------------------------
def test_content_hash_upsert_idempotent_and_modified_update_refreshes_fts(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub_upsert")
    ts = now_ms() - 60_000

    ev1 = _make_event(
        source="notes.obsidian",
        connector="obsidian-v2",
        source_id="note:arch.md",
        title="Architecture Draft v1",
        text="Initial draft discussing alpha_token_original design.",
        t_start=ts,
        project="proj-alpha",
    )
    r1 = store.ingest_event(ev1)
    assert r1["status"] == "created"
    raw_id = r1["event"]["id"]
    ep_id = r1["episode_id"]

    # Curate the episode so we verify narrative update reopens it cleanly
    store.commit_curation_batch(
        CurationBatchIn(
            curator_agent="tester",
            episodes=[
                {
                    "episode_id": ep_id,
                    "title": "Architecture Draft v1",
                    "summary": "Initial architecture note.",
                    "overview": "Initial overview.",
                    "project": "proj-alpha",
                    "evidence_ids": [raw_id],
                }
            ],
        )
    )
    with store._tx(False) as conn:
        assert conn.execute("SELECT status FROM episodes WHERE id=?", (ep_id,)).fetchone()[0] == "curated"

    # Identical re-sync -> status="existing" (2-pass idempotency preserved)
    r2 = store.ingest_event(ev1)
    assert r2["status"] == "existing"
    assert r2["event"]["id"] == raw_id
    assert r2["event"]["revision"] == 1

    # Modified content -> status="updated", FTS refreshed, revision incremented, curated narrative episode reopened
    ev1_mod = _make_event(
        source="notes.obsidian",
        connector="obsidian-v2",
        source_id="note:arch.md",
        title="Architecture Draft v2",
        text="Updated design replacing old approach with zebra_nebula_protocol.",
        t_start=ts,
        t_end=ts + 5000,
        project="proj-alpha",
    )
    r3 = store.ingest_event(ev1_mod)
    assert r3["status"] == "updated"
    assert r3["event"]["id"] == raw_id
    assert r3["event"]["revision"] == 2
    assert r3["event"]["title"] == "Architecture Draft v2"

    # New term searchable via FTS, old term no longer hits
    hits_new = store.list_raw(q="zebra_nebula_protocol", agent=True)
    assert any(h["id"] == raw_id for h in hits_new)
    hits_old = store.list_raw(q="alpha_token_original", agent=True)
    assert not any(h["id"] == raw_id for h in hits_old)

    # Curated narrative episode reopened for fresh curation
    with store._tx(False) as conn:
        assert conn.execute("SELECT status FROM episodes WHERE id=?", (ep_id,)).fetchone()[0] == "pending_curation"

    # Batch ingest tracks created / updated / existing counts accurately
    batch_res = store.ingest_batch([ev1_mod])
    assert batch_res["existing"] == 1
    assert batch_res["created"] == 0
    assert batch_res["updated"] == 0


# ---------------------------------------------------------------------------
# 2. Fair Multi-Source AutoDream Quota Scheduling
# ---------------------------------------------------------------------------
def test_fair_multi_source_autodream_quota_prevents_starvation(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub_fair")
    now = now_ms()

    # Seed 30 ai_chat + 5 notes.obsidian + 5 dev.github + 5 voice distinct episodes
    for i in range(30):
        t = now - (i + 1) * 3_600_000
        store.ingest_event(
            _make_event(
                source="ai_chat",
                connector="ai-cli",
                source_id=f"chat-{i}",
                title=f"AI Chat Session {i}",
                text=f"Detailed architectural discussion number {i} on distributed indexing.",
                t_start=t,
                kind="turn",
                context={"session_id": f"sess_ai_{i}"},
            )
        )
    for i in range(5):
        t = now - (i + 2) * 3_600_000
        store.ingest_event(
            _make_event(
                source="notes.obsidian",
                connector="obs-plugin",
                source_id=f"obs-{i}",
                title=f"Obsidian Note {i}",
                text=f"Personal design reflection note {i} with durable takeaways.",
                t_start=t,
                kind="note",
                context={"session_id": f"sess_obs_{i}"},
            )
        )
        store.ingest_event(
            _make_event(
                source="dev.github",
                connector="gh-plugin",
                source_id=f"gh-{i}",
                title=f"PR #{100 + i}: Improve plugin pipeline",
                text=f"Pull request {100 + i} implementing protocol v2 verification.",
                t_start=t,
                kind="pull_request",
                context={"session_id": f"sess_gh_{i}", "state": "open"},
            )
        )
        store.ingest_event(
            _make_event(
                source="voice",
                connector="record-for-agent",
                source_id=f"voice-{i}",
                title=f"Voice memo {i}",
                text=f"Spoken reminder {i} about prioritization and quality review.",
                t_start=t,
                kind="transcript_segment",
                context={"session_id": f"sess_v_{i}"},
            )
        )

    brief = prepare_daily_dream_brief(store, lookback_hours=72, max_episodes=20, auto_triage_noise=False)
    dist = brief["source_distribution"]
    assert brief["episodes_count"] == 20
    # ai_chat MUST be capped at <= int(20 * 0.55) = 11 when other sources have pending items
    assert dist.get("ai_chat", 0) <= int(20 * 0.55)
    # ALL three plugin/non-chat sources MUST get guaranteed slots (>= 2, here all 5!)
    assert dist.get("notes.obsidian", 0) >= 2
    assert dist.get("dev.github", 0) >= 2
    assert dist.get("voice", 0) >= 2
    assert dist["notes.obsidian"] == 5
    assert dist["dev.github"] == 5
    assert dist["voice"] == 5


# ---------------------------------------------------------------------------
# 3. Created-at Window & Future Calendar Inclusion (AutoDream + Knowledge Cards)
# ---------------------------------------------------------------------------
def test_created_at_window_captures_backdated_obsidian_note_and_future_calendar(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub_win")
    now = now_ms()
    ten_days_ago = now - 10 * 86_400_000
    three_days_ahead = now + 3 * 86_400_000

    # 10-day-old Obsidian note freshly synced today (`created_at == now`, `t_end == 10d ago`)
    r_obs = store.ingest_event(
        _make_event(
            source="notes.obsidian",
            connector="obs-v2",
            source_id="note:old-but-fresh.md",
            title="Evergreen Systems Thinking Note",
            text="本质在于分离数据采集与消费链路，优先保证原始证据准确可溯源，这是长期复利的关键原则。",
            t_start=ten_days_ago,
            t_end=ten_days_ago,
        )
    )
    # Upcoming calendar event 3 days in the future (`t_end == now + 3d`)
    r_cal = store.ingest_event(
        _make_event(
            source="calendar.local",
            connector="cal-v2",
            source_id="cal:future-review",
            title="Q4 Architecture Review",
            text="Upcoming team review for plugin protocol v2 rollout.",
            t_start=three_days_ahead,
            t_end=three_days_ahead + 3_600_000,
            kind="calendar_event",
        )
    )

    brief = prepare_daily_dream_brief(store, lookback_hours=72, max_episodes=20, auto_triage_noise=False)
    ep_ids = set(brief["episode_ids"])
    assert r_obs["episode_id"] in ep_ids
    assert r_cal["episode_id"] in ep_ids

    # KnowledgeCardStore candidate discovery MUST include newly synced 10-day-old note + dev.github/calendar
    kc = KnowledgeCardStore(tmp_path / "hub_win")
    cands = kc.list_candidate_contexts(lookback_hours=48, for_auto_scan=True)
    cand_ep_ids = {c.get("episode_id") for c in cands}
    assert r_obs["episode_id"] in cand_ep_ids
    assert r_cal["episode_id"] in cand_ep_ids


# ---------------------------------------------------------------------------
# 4. Unattributed Shareable Plugin Episode Isolation
# ---------------------------------------------------------------------------
def test_unattributed_shareable_plugin_episodes_isolated_from_window_and_browser(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub_iso")
    now = now_ms() - 120_000

    r_win = store.ingest_event(
        _make_event(
            source="window",
            connector="focus",
            source_id="win-1",
            title="Editor Window",
            text="[Editor] focus 60s",
            t_start=now,
            kind="window_focus",
            project=None,
        )
    )
    r_br = store.ingest_event(
        _make_event(
            source="browser",
            connector="browser-mv3",
            source_id="br-1",
            title="Docs Page",
            text="Reading SQLite WAL documentation",
            t_start=now + 10_000,
            kind="page_visit",
            project=None,
        )
    )
    r_obs = store.ingest_event(
        _make_event(
            source="notes.obsidian",
            connector="obs-v2",
            source_id="obs-iso-1",
            title="Isolated Note",
            text="Plugin note must never be swallowed into window/browser episode.",
            t_start=now + 20_000,
            project=None,
        )
    )
    r_gh = store.ingest_event(
        _make_event(
            source="dev.github",
            connector="gh-v2",
            source_id="gh-iso-1",
            title="Isolated PR",
            text="GitHub PR must keep its own primary_source episode.",
            t_start=now + 30_000,
            kind="pull_request",
            project=None,
        )
    )
    r_win2 = store.ingest_event(
        _make_event(
            source="window",
            connector="focus",
            source_id="win-2",
            title="Terminal Window",
            text="[Terminal] focus 45s",
            t_start=now + 40_000,
            kind="window_focus",
            project=None,
        )
    )

    assert r_obs["episode_id"] != r_win["episode_id"]
    assert r_obs["episode_id"] != r_br["episode_id"]
    assert r_gh["episode_id"] != r_win["episode_id"]
    assert r_gh["episode_id"] != r_obs["episode_id"]
    # Subsequent window event joins window/browser episode, NEVER invades obsidian/github episodes
    assert r_win2["episode_id"] != r_obs["episode_id"]
    assert r_win2["episode_id"] != r_gh["episode_id"]

    with store._tx(False) as conn:
        obs_ep = conn.execute("SELECT primary_source FROM episodes WHERE id=?", (r_obs["episode_id"],)).fetchone()
        gh_ep = conn.execute("SELECT primary_source FROM episodes WHERE id=?", (r_gh["episode_id"],)).fetchone()
    assert obs_ep[0] == "notes.obsidian"
    assert gh_ep[0] == "dev.github"


# ---------------------------------------------------------------------------
# 5. Live Working Context + MCP / Remote MCP / what_was_i_doing + Usage Tracking
# ---------------------------------------------------------------------------
def test_live_working_context_mcp_remote_and_usage_tracking(tmp_path: Path) -> None:
    data_dir = tmp_path / "hub_live"
    store = HubStore(data_dir)
    now = now_ms()

    # 1. Upcoming shareable calendar event (included)
    ev_cal_up = store.ingest_event(
        _make_event(
            source="calendar.local",
            connector="cal",
            source_id="cal-up",
            title="Design Sync Tomorrow",
            text="Review context health metrics",
            t_start=now + 24 * 3_600_000,
            t_end=now + 25 * 3_600_000,
            kind="calendar_event",
        )
    )["event"]["id"]
    # 2. Private local_only calendar event (excluded in agent mode)
    ev_cal_priv = store.ingest_event(
        _make_event(
            source="calendar.local",
            connector="cal",
            source_id="cal-priv",
            title="Private Medical Appointment",
            text="Strictly personal",
            t_start=now + 12 * 3_600_000,
            t_end=now + 13 * 3_600_000,
            kind="calendar_event",
            privacy_tier="local_only",
        )
    )["event"]["id"]
    # 3. Open GitHub PR (included) & closed GitHub PR (excluded)
    ev_pr_open = store.ingest_event(
        _make_event(
            source="dev.github",
            connector="gh",
            source_id="pr-open-1",
            title="PR #42: Context v2",
            text="Open pull request awaiting review",
            t_start=now - 3_600_000,
            kind="pull_request",
            project="proj-live",
            context={"state": "open"},
        )
    )["event"]["id"]
    ev_pr_closed = store.ingest_event(
        _make_event(
            source="dev.github",
            connector="gh",
            source_id="pr-closed-1",
            title="PR #10: Old Merged PR",
            text="Already merged",
            t_start=now - 7_200_000,
            kind="pull_request",
            project="proj-live",
            context={"state": "merged"},
        )
    )["event"]["id"]
    # 4. Custom plugin event with active valid_until (included) & expired valid_until (excluded)
    ev_ttl_active = store.ingest_event(
        _make_event(
            source="tasks.tracker",
            connector="tasks-v2",
            source_id="task-active",
            title="Active Sprint Task",
            text="Ship plugin v2 before Friday",
            t_start=now - 1_800_000,
            valid_until=now + 48 * 3_600_000,
            kind="task",
        )
    )["event"]["id"]
    ev_ttl_expired = store.ingest_event(
        _make_event(
            source="tasks.tracker",
            connector="tasks-v2",
            source_id="task-expired",
            title="Expired Sprint Task",
            text="Old expired item",
            t_start=now - 72 * 3_600_000,
            valid_until=now - 1_000,
            kind="task",
        )
    )["event"]["id"]

    live = store.get_live_working_context(now_ms=now, horizon_days=14, limit=12, agent=True)
    live_ids = [it["id"] for it in live]
    assert ev_cal_up in live_ids
    assert ev_pr_open in live_ids
    assert ev_ttl_active in live_ids
    assert ev_cal_priv not in live_ids
    assert ev_pr_closed not in live_ids
    assert ev_ttl_expired not in live_ids

    # Wired into what_was_i_doing (lifting until_ms for upcoming calendar) & MCP execute_recall (auto & recent)
    recent_res = store.what_was_i_doing(minutes=180, at_ms=now, agent=True)
    assert any(it["id"] == ev_cal_up for it in recent_res["live_context"])
    assert any(ep["primary_source"] == "calendar.local" for ep in recent_res["episodes"])

    recall_auto = execute_recall(store, scope="auto", max_tokens=1200)
    assert any(it["id"] == ev_cal_up for it in recall_auto.get("live_context") or [])
    assert any(it["id"] == ev_pr_open for it in recall_auto.get("live_context") or [])

    recall_recent = execute_recall(store, scope="recent", max_tokens=1200)
    assert any(it["id"] == ev_cal_up for it in recall_recent.get("live_context") or [])

    # Wired into remote_mcp recall_memory
    cloud_payload, is_err, _, _ = _execute_cloud_tool(
        data_dir,
        grant={"id": "g_test", "label": "test-agent", "scopes": ["memories:read", "knowledge:read"]},
        tool_name="recall_memory",
        arguments={"scope": "auto", "max_tokens": 1200},
    )
    assert is_err is False
    cloud_live_ids = [it["id"] for it in (cloud_payload.get("live_context") or [])]
    assert ev_pr_open in cloud_live_ids
    assert ev_cal_up not in cloud_live_ids
    assert ev_cal_priv not in cloud_live_ids

    # Usage tracking coverage in get_project_state() and expand(kind="memory")
    mem = store.save_manual_memory(
        MemoryCurationIn(
            title="Live Context Rule",
            body="Always check open PRs before starting work.",
            kind="workflow",
            project="proj-live",
            scope="project",
            evidence_ids=[ev_pr_open],
        )
    )
    mid = mem["id"]
    with store._tx(False) as conn:
        assert conn.execute("SELECT usage_count FROM memories WHERE id=?", (mid,)).fetchone()[0] == 0

    store.get_project_state("proj-live", agent=True)
    with store._tx(False) as conn:
        assert conn.execute("SELECT usage_count FROM memories WHERE id=?", (mid,)).fetchone()[0] == 1

    store.expand(mid, kind="memory", level="overview", agent=True)
    with store._tx(False) as conn:
        assert conn.execute("SELECT usage_count FROM memories WHERE id=?", (mid,)).fetchone()[0] == 2


# ---------------------------------------------------------------------------
# 6. CLI `raw-memory recall` plain-text output includes Knowledge Vault `hits` + Live Context
# ---------------------------------------------------------------------------
def test_cli_recall_plain_renders_knowledge_vault_hits_and_live_context(tmp_path: Path, capsys) -> None:
    data_dir = tmp_path / "hub_cli_kv"
    vault_dir = tmp_path / "my_vault"
    (vault_dir / "wiki" / "concepts").mkdir(parents=True)
    (vault_dir / "wiki" / "concepts" / "quantum-caching.md").write_text(
        "# Quantum Caching Pattern\n\n"
        "A dedicated caching strategy for low-latency local retrieval.\n\n"
        "- Avoid full-table scans on hot recall paths.\n",
        encoding="utf-8",
    )

    store = HubStore(data_dir)
    now = now_ms()
    store.ingest_event(
        _make_event(
            source="calendar.local",
            connector="cal",
            source_id="cal-cli-1",
            title="Quantum Caching Demo",
            text="Present local caching benchmarks",
            t_start=now + 6 * 3_600_000,
            t_end=now + 7 * 3_600_000,
            kind="calendar_event",
        )
    )
    kvm = KnowledgeVaultManager(data_dir, hub_store=store)
    kvm.update_config({"vault_path": str(vault_dir), "mcp_recall_enabled": True})

    # Verify _format_recall_plain directly and via CLI entrypoint
    rc = cli_main(["--data-dir", str(data_dir), "recall", "Quantum Caching", "--budget", "900"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "## Knowledge" in out
    assert "Quantum Caching Pattern" in out
    assert "wiki/concepts/quantum-caching.md" in out
    assert "## Live Context" in out
    assert "Quantum Caching Demo" in out

    # Also verify legacy `items` key still works in _format_recall_plain
    rendered, hits, _ = _format_recall_plain(
        {"knowledge_vault": {"items": [{"path": "legacy.md", "title": "Legacy Note", "snippet": "compat"}]}}
    )
    assert hits == 1
    assert "Legacy Note" in rendered


# ---------------------------------------------------------------------------
# 7. sync_markdown_memory_layer strictly excludes local_only memories & decisions
# ---------------------------------------------------------------------------
def test_sync_markdown_memory_layer_strictly_excludes_local_only(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub_md_priv")
    ts = now_ms() - 30_000

    ev_pub = store.ingest_event(
        _make_event(
            source="ai_chat",
            source_id="pub-1",
            title="Public Pref",
            text="Use concise output",
            t_start=ts,
            project="proj-md",
            privacy_tier="shareable",
        )
    )["event"]["id"]
    ev_priv = store.ingest_event(
        _make_event(
            source="notes.obsidian",
            source_id="priv-1",
            title="Private Diary",
            text="SUPER_SECRET_LOCAL_ONLY_DIARY_ENTRY",
            t_start=ts + 1000,
            project="proj-md",
            privacy_tier="local_only",
        )
    )["event"]["id"]

    store.commit_curation_batch(
        CurationBatchIn(
            curator_agent="owner",
            decisions=[
                {
                    "project": "proj-md",
                    "topic": "Public Decision",
                    "statement": "PUBLIC_DECISION_MARKER stays visible.",
                    "evidence_ids": [ev_pub],
                },
                {
                    "project": "proj-md",
                    "topic": "Private Decision",
                    "statement": "SECRET_PRIVATE_DECISION_MARKER must stay off disk.",
                    "evidence_ids": [ev_priv],
                },
            ],
            memories=[
                {
                    "kind": "preference",
                    "title": "Public Memory",
                    "body": "PUBLIC_MEMORY_MARKER stays visible.",
                    "project": "proj-md",
                    "scope": "project",
                    "evidence_ids": [ev_pub],
                },
                {
                    "kind": "fact",
                    "title": "Private Memory",
                    "body": "SECRET_PRIVATE_MEMORY_MARKER must stay off disk.",
                    "project": "proj-md",
                    "scope": "project",
                    "evidence_ids": [ev_priv],
                },
            ],
        ),
        allow_local_only=True,
    )

    store.sync_markdown_memory_layer(refresh_projects=True)
    md_root = store.markdown.root
    all_md_text = "\n".join(
        p.read_text(encoding="utf-8") for p in sorted(md_root.rglob("*.md"))
    )
    assert "PUBLIC_DECISION_MARKER" in all_md_text
    assert "PUBLIC_MEMORY_MARKER" in all_md_text
    assert "SECRET_PRIVATE_DECISION_MARKER" not in all_md_text
    assert "SECRET_PRIVATE_MEMORY_MARKER" not in all_md_text


# ---------------------------------------------------------------------------
# 8. Plugin Protocol v2, Privacy Single Source of Truth, Rule Seed & Conformance
# ---------------------------------------------------------------------------
def test_plugin_v2_privacy_toggle_rules_seed_and_conformance(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_plug_v2"
    store = HubStore(hub_dir)

    # Upgraded DB rule seeding: delete a default rule, re-open HubStore -> missing default restored, user rule preserved!
    store.upsert_privacy_rule(
        PrivacyRuleIn(
            scope="source",
            match_value="custom.vault_ext",
            default_tier="shareable",
            priority=15,
            description="User custom rule",
        )
    )
    with store._tx(True) as conn:
        conn.execute("DELETE FROM privacy_rules WHERE id='default-calendar'")
    store2 = HubStore(hub_dir)
    rule_ids = {r["id"] for r in store2.list_privacy_rules()}
    assert "default-calendar" in rule_ids
    assert any(r["match_value"] == "custom.vault_ext" and r["default_tier"] == "shareable" for r in store2.list_privacy_rules())
    store2.close()

    # Build a v2 plugin with consumption_mode="hybrid", default_privacy="local_only", and fixture sync
    pdir = tmp_path / "rawmemory-connector-v2-demo"
    (pdir / "scripts").mkdir(parents=True)
    (pdir / "fixtures").mkdir(parents=True)
    (pdir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "id": "rawmemory-connector-v2-demo",
                "name": "Protocol v2 Demo",
                "version": "1.2.0",
                "source_namespace": "notes.v2demo",
                "default_privacy": "local_only",
                "consumption_mode": "hybrid",
                "default_ttl_hours": 168,
                "max_body_chars": 16384,
                "rate_cap_per_sync": 200,
                "disclaimer": "Community demo plugin",
                "actions": [
                    {
                        "id": "sync",
                        "label": "Sync Demo",
                        "command": ["python3", "{plugin_dir}/scripts/sync.py"],
                        "args": [],
                    }
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (pdir / "scripts" / "sync.py").write_text(
        "import json, os, urllib.request\n"
        "url = os.environ['RAW_MEMORY_WORKBENCH_URL'].rstrip('/') + '/api/v2/events/batch'\n"
        "priv = os.environ.get('RAW_MEMORY_PLUGIN_PRIVACY', 'local_only')\n"
        "ev = {\n"
        "  'source': 'notes.v2demo', 'kind': 'note', 't_start': 1760000000000, 'actor': 'self',\n"
        "  'content': {'title': 'V2 Signal Note', 'text': 'Substantive v2 plugin note body.'},\n"
        "  'provenance': {'connector': 'rawmemory-connector-v2-demo', 'source_id': 'v2-item-1'},\n"
        "  'privacy': {'tier': priv},\n"
        "}\n"
        "req = urllib.request.Request(url, data=json.dumps({'events': [ev]}).encode('utf-8'), headers={'Content-Type': 'application/json'}, method='POST')\n"
        "with urllib.request.urlopen(req, timeout=10) as resp:\n"
        "  ingest = json.loads(resp.read().decode('utf-8'))\n"
        "print(json.dumps({'status': 'ok', 'ingest': ingest}))\n",
        encoding="utf-8",
    )

    # Verify v2 conformance via PluginManager.verify_plugin
    ver = PluginManager.verify_plugin(pdir)
    assert ver["ok"] is True, ver
    check_names = {c["name"]: c["ok"] for c in ver["checks"]}
    assert check_names["protocol_v2_contract"] is True
    assert check_names["signal_hygiene"] is True
    assert check_names["idempotency_pass2"] is True
    assert check_names["content_hash_upsert"] is True

    # Test sanitized env includes RAW_MEMORY_PLUGIN_PRIVACY
    env = build_sanitized_plugin_env(
        data_dir=hub_dir,
        workbench_url="http://127.0.0.1:8765",
        plugin_dir=pdir,
        config_path=hub_dir / "cfg.json",
        plugin_privacy="shareable",
    )
    assert env["RAW_MEMORY_PLUGIN_PRIVACY"] == "shareable"

    # Install plugin via Workbench API and ingest a local_only event + secret event
    client = TestClient(create_workbench_app(hub_dir))
    r_inst = client.post("/api/plugins/install/url", json={"url": str(pdir)})
    assert r_inst.status_code == 200
    assert r_inst.json()["plugin"]["consumption_mode"] == "hybrid"
    assert r_inst.json()["plugin"]["effective_privacy"] == "local_only"

    ts = now_ms() - 5000
    ev_norm = store.ingest_event(
        _make_event(
            source="notes.v2demo",
            connector="rawmemory-connector-v2-demo",
            source_id="existing-1",
            title="Existing Note",
            text="Regular plugin note content",
            t_start=ts,
            privacy_tier="local_only",
        )
    )["event"]["id"]
    ev_secret = store.ingest_event(
        _make_event(
            source="notes.v2demo",
            connector="rawmemory-connector-v2-demo",
            source_id="existing-secret",
            title="Secret Note",
            text="token=sk-proj-1234567890abcdefghijklmnop",
            t_start=ts + 1000,
            privacy_tier="local_only",
        )
    )["event"]["id"]

    ev_private = store.ingest_event(
        _make_event(
            source="notes.v2demo",
            connector="rawmemory-connector-v2-demo",
            source_id="existing-private",
            title="Owner only",
            text="Private fixture retained across plugin toggles",
            t_start=ts + 1100,
            privacy_tier="local_only",
            locked=True,
        )
    )["event"]["id"]
    # A stale client cannot grant a whole plugin access to history.
    r_priv = client.post(
        "/api/plugins/rawmemory-connector-v2-demo/privacy",
        json={"privacy_tier": "shareable", "apply_existing": True},
    )
    assert r_priv.status_code == 410
    assert store.get_raw(ev_norm, agent=False)["privacy"]["tier"] == "local_only"
    assert store.get_raw(ev_secret, agent=False)["privacy"]["tier"] == "local_only"
    assert store.get_raw(ev_private, agent=False)["privacy"]["tier"] == "local_only"
    assert store.get_raw(ev_private, agent=False)["privacy"]["locked"] is True

    # No plugin policy was installed by the retired control.
    ev_new = store.ingest_event(
        _make_event(
            source="notes.v2demo",
            connector="rawmemory-connector-v2-demo",
            source_id="future-unlocked",
            title="Future Boilerplate Note",
            text="Plugin hardcoded local_only without lock",
            t_start=ts + 2000,
            privacy_tier="local_only",
        )
    )
    assert ev_new["event"]["privacy"]["tier"] == "local_only"

    # Event with `privacy.locked=True` STILL stays local_only!
    ev_locked = store.ingest_event(
        _make_event(
            source="notes.v2demo",
            connector="rawmemory-connector-v2-demo",
            source_id="future-locked",
            title="Explicitly Locked Note",
            text="Must stay strictly local",
            t_start=ts + 3000,
            privacy_tier="local_only",
            locked=True,
        )
    )
    assert ev_locked["event"]["privacy"]["tier"] == "local_only"


# ---------------------------------------------------------------------------
# 9. source_event_promote, chat_distill_commit & session policy atomic sync
# ---------------------------------------------------------------------------
def test_promote_and_distill_cannot_unlock_history_or_forge_evidence(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_prom"
    store = HubStore(hub_dir)
    ts = now_ms() - 30_000

    ev_prom = store.ingest_event(
        _make_event(
            source="notes.obsidian",
            source_id="lo-prom-1",
            title="Private Note To Promote",
            text="We standardized on strict schema contracts for all connectors.",
            t_start=ts,
            project="proj-sync",
            privacy_tier="local_only",
        )
    )["event"]["id"]
    ev_dist = store.ingest_event(
        _make_event(
            source="im.team",
            source_id="lo-dist-1",
            title="Team Decision Msg",
            text="Confirmed: ship context health checks in v0.5.",
            t_start=ts + 1000,
            project="proj-sync",
            privacy_tier="local_only",
            context={"session_id": "room_team_1", "session_name": "Core Team"},
        )
    )["event"]["id"]

    client = TestClient(create_workbench_app(hub_dir))

    # 1. Saving a card never changes a source grant, even on a legacy client request.
    r_p = client.post(
        "/api/channels/source/event/promote",
        json={
            "event_id": ev_prom,
            "target_type": "fact",
            "title": "Connector Schema Standard",
            "body": "All connectors follow strict v2 schema contracts.",
            "scope": "project",
            "project": "proj-sync",
            "privacy_tier": "shareable",
            "promote_evidence": True,
        },
    )
    assert r_p.status_code == 403
    grant = client.post("/api/channels/source/event/privacy", json={"event_id": ev_prom, "tier": "shareable"})
    assert grant.status_code == 410
    assert store.get_raw(ev_prom, agent=False)["privacy"]["tier"] == "local_only"
    ev_prom = store.ingest_event(_make_event(
        source="notes.obsidian", source_id="new-note", title="Ordinary Note",
        text="We standardized on strict schema contracts for all connectors.",
        t_start=ts + 1, project="proj-sync", privacy_tier="shareable",
    ))["event"]["id"]
    payload = json.loads(r_p.request.content)
    payload["event_id"] = ev_prom
    r_p = client.post("/api/channels/source/event/promote", json=payload)
    assert r_p.status_code == 200
    assert r_p.json()["privacy_tier"] == "shareable"
    mem_id_1 = r_p.json()["id"]
    expanded_1 = execute_expand(store, item_id=mem_id_1, kind="memory", level="raw")
    assert expanded_1["record"]["id"] == mem_id_1
    assert expanded_1["evidence_ids"] == [ev_prom]
    assert expanded_1["evidence"][0]["record"]["id"] == ev_prom

    # 2. Chat distillation requires the same explicit grant, then expansion follows the card citation.
    r_d = client.post(
        "/api/channels/chat/distill",
        json={
            "items": [
                {
                    "target_type": "decision",
                    "title": "Context Health Release",
                    "body": "Ship 6-dimension context health in v0.5.",
                    "evidence_ids": [ev_dist],
                    "scope": "project",
                    "project": "proj-sync",
                    "privacy_tier": "shareable",
                }
            ]
        },
    )
    assert r_d.status_code == 403
    grant = client.post("/api/channels/source/event/privacy", json={"event_id": ev_dist, "tier": "shareable"})
    assert grant.status_code == 410
    assert store.get_raw(ev_dist, agent=False)["privacy"]["tier"] == "local_only"
    ev_dist = store.ingest_event(_make_event(
        source="im.team", source_id="new-decision", title="New Decision",
        text="Confirmed: ship context health checks in v0.5.", t_start=ts + 2,
        project="proj-sync", privacy_tier="shareable",
        context={"session_id": "room_team_1", "session_name": "Core Team"},
    ))["event"]["id"]
    payload = json.loads(r_d.request.content)
    payload["items"][0]["evidence_ids"] = [ev_dist]
    r_d = client.post("/api/channels/chat/distill", json=payload)
    assert r_d.status_code == 200
    dec_id = r_d.json()["created"][0]["id"]
    expanded_2 = execute_expand(store, item_id=dec_id, kind="decision", level="raw")
    assert expanded_2["record"]["id"] == dec_id
    assert expanded_2["evidence_ids"] == [ev_dist]
    assert expanded_2["evidence"][0]["record"]["id"] == ev_dist

    # Explicit withdrawal removes both new and protected records and cleans entity edges.
    r_rev = client.delete("/api/channels/chat/session/room_team_1?source=im.team")
    assert r_rev.status_code == 200
    with store._tx(False) as conn:
        ee_cnt = conn.execute(
            "SELECT COUNT(*) FROM entity_edges WHERE item_kind='raw' AND item_id=?",
            (ev_dist,),
        ).fetchone()[0]
    assert ee_cnt == 0


# ---------------------------------------------------------------------------
# 10. 6-Dimension Context Health API + Starvation Detection + Zero Leaks + JSDOM UI
# ---------------------------------------------------------------------------
def test_context_health_api_six_dimensions_starvation_and_zero_jargon(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_health"
    store = HubStore(hub_dir)
    now = now_ms()

    # Seed 1 curated ai_chat episode + 6 pending shareable notes.obsidian episodes -> obsidian is starving!
    ev_ai = store.ingest_event(
        _make_event(
            source="ai_chat",
            source_id="h-ai-1",
            title="AI Chat Curated",
            text="Curated AI chat summary",
            t_start=now - 2 * 3_600_000,
            kind="turn",
        )
    )
    store.commit_curation_batch(
        CurationBatchIn(
            curator_agent="tester",
            episodes=[
                {
                    "episode_id": ev_ai["episode_id"],
                    "title": "Curated AI",
                    "summary": "Done",
                    "evidence_ids": [ev_ai["event"]["id"]],
                }
            ],
            memories=[
                {
                    "kind": "preference",
                    "title": "Prefer clean health API",
                    "body": "Keep health summaries plain and concise.",
                    "scope": "global",
                    "evidence_ids": [ev_ai["event"]["id"]],
                }
            ],
        )
    )
    for i in range(6):
        store.ingest_event(
            _make_event(
                source="notes.obsidian",
                source_id=f"h-obs-{i}",
                title=f"Pending Note {i}",
                text=f"Pending shareable note body {i}",
                t_start=now - (i + 1) * 3_600_000,
                context={"session_id": f"obs_starve_{i}"},
            )
        )
    store.ingest_event(
        _make_event(
            source="calendar.local",
            source_id="h-cal-1",
            title="Upcoming Planning",
            text="Planning meeting",
            t_start=now + 4 * 3_600_000,
            t_end=now + 5 * 3_600_000,
            kind="calendar_event",
        )
    )

    client = TestClient(create_workbench_app(hub_dir))
    r = client.get("/api/v2/context/health")
    assert r.status_code == 200
    data = r.json()

    assert 0 <= data["overall_score"] <= 100
    assert data["status"] in {"healthy", "warn", "error"}
    expected_dims = {
        "ingestion",
        "utilization",
        "signal_to_noise",
        "freshness",
        "privacy_integrity",
        "retrieval_efficiency",
    }
    assert set(data["dimensions"].keys()) == expected_dims
    assert data["dimensions"]["privacy_integrity"]["metrics"]["total_leaks"] == 0
    assert data["dimensions"]["privacy_integrity"]["status"] == "healthy"

    # Starvation detection for notes.obsidian
    obs_funnel = data["by_source"]["notes.obsidian"]
    assert obs_funnel["raw_total"] == 6
    assert obs_funnel["episodes_pending"] == 6
    assert obs_funnel["episodes_curated"] == 0
    assert obs_funnel["starving"] is True
    assert any(a.get("source") == "notes.obsidian" for a in data["alerts"])

    # Live active count for calendar.local
    assert data["by_source"]["calendar.local"]["live_active_count"] == 1
    assert data["by_source"]["calendar.local"]["consumption_mode"] == "live_state"

    # Zero banned jargon in any user-facing label, summary, or alert!
    user_texts: list[str] = []
    for dim in data["dimensions"].values():
        user_texts.append(str(dim["label"]))
        user_texts.append(str(dim["summary"]))
    for al in data["alerts"]:
        user_texts.append(str(al["title"]))
        user_texts.append(str(al["detail"]))
        user_texts.append(str(al["action_label"]))
    joined = "\n".join(user_texts)
    for banned in _BANNED_UI_JARGON:
        assert banned not in joined, f"Banned jargon {banned!r} leaked into Context Health UI text"


def test_plugins_and_today_ui_context_v2_jsdom(tmp_path: Path) -> None:
    node_bin = shutil.which("node")
    assert node_bin, "node is required"
    repo_root = Path(__file__).resolve().parents[1]
    jsdom_dir = repo_root / "extensions" / "browser" / "node_modules"
    if not (jsdom_dir / "jsdom").exists():
        res = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        )
        common_git = Path(res.stdout.strip())
        if not common_git.is_absolute():
            common_git = (repo_root / common_git).resolve()
        jsdom_dir = common_git.parent / "extensions" / "browser" / "node_modules"
    assert (jsdom_dir / "jsdom").exists(), "jsdom required"

    wb_html = _render_workbench_html()
    payload_path = tmp_path / "ui_v2.json"
    payload_path.write_text(json.dumps({"html": wb_html}), encoding="utf-8")

    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const data = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));

const privacyPosts = [];
let currentPriv = 'local_only';

const dom = new JSDOM(data.html, {
  url: 'http://127.0.0.1:8765/#plugins',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async () => {} };
    win.fetch = async (url, opts) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/plugins/obs-plugin/privacy') && opts && opts.method === 'POST') {
        const body = JSON.parse(opts.body || '{}');
        privacyPosts.push(body);
        currentPriv = body.privacy_tier;
        return ok({ ok: true, updated_events: 4, plugin: { id: 'obs-plugin', effective_privacy: currentPriv } });
      }
      if (u.startsWith('/api/plugins')) {
        return ok({
          plugins: [{
            id: 'obs-plugin',
            name: 'Obsidian 本地笔记',
            version: '1.0.0',
            author: 'Community',
            description: '同步本地 Markdown 笔记。',
            source_namespace: 'notes.obsidian',
            icon: 'doc',
            default_privacy: 'local_only',
            effective_privacy: currentPriv,
            consumption_mode: 'narrative',
            enabled: true,
            counts: { total: 12, shareable: 12, local_only: 0 },
            actions: [],
            daemon_status: {},
          }],
          broken_plugins: [],
          registries: [],
          suggested_registries: [],
        });
      }
      if (u.startsWith('/api/v2/context/health')) {
        return ok({
          overall_score: 78,
          status: 'warn',
          dimensions: {},
          by_source: {
            'notes.obsidian': {
              source: 'notes.obsidian',
              label: 'Obsidian 本地笔记',
              consumption_mode: 'narrative',
              effective_privacy: currentPriv,
              raw_total: 12,
              shareable_total: 12,
              live_active_count: 0,
              episodes_pending: 6,
              episodes_curated: 0,
              memories_count: 3,
              decisions_count: 1,
              recalled_count: 7,
              starving: true,
            },
          },
          alerts: [{
            id: 'starving:notes.obsidian',
            dimension: 'utilization',
            severity: 'warn',
            source: 'notes.obsidian',
            title: 'Obsidian 本地笔记有 6 段内容积压待整理',
            detail: '已同步且允许 AI 读取，可立即触发一次记忆整理。',
            action: 'open_dream',
            action_label: '前往整理',
          }],
        });
      }
      if (u.startsWith('/api/channels/status')) return ok({ channels: [], im_sessions: [], doctors: {} });
      if (u.startsWith('/api/agents/status')) return ok({ clients: [], connected_count: 1, installed_count: 1 });
      if (u.startsWith('/api/v1/today/pulse')) return ok({ recall: { active_memories: 4, total_recalls: 7 }, rhythm: { streak_days: 2, days: [] }, recent_recalls: [] });
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: { memories_active: 4 } });
      if (u.startsWith('/api/vault/status')) return ok({ unlocked: false, pending_requests: [], pending_requests_count: 0 });
      if (u.startsWith('/api/v1/dream/config')) return ok({ config: { enabled: true }, scheduler: {}, runners: { has_automated_runner: true } });
      if (u.startsWith('/api/v1/dream/runs')) return ok({ runs: [] });
      if (u.startsWith('/api/v1/feed/memory-diffs')) return ok({ batches: [] });
      if (u.startsWith('/api/v1/connect/overview')) return ok({ ok: true, sources: { active_count: 2, items: [] }, local: { connected_count: 1, connected_names: ['Claude'] } });
      return ok({});
    };
  },
});

setTimeout(async () => {
  const w = dom.window;
  const doc = w.document;
  await new Promise(r => setTimeout(r, 250));
  const plTab = doc.getElementById('tab-plugins');
  const plText = plTab ? plTab.textContent : '';
  const privBtn = plTab ? plTab.querySelector('[data-pl-action="toggle-privacy"][data-plugin-id="obs-plugin"]') : null;
  const beforeChecked = privBtn ? privBtn.getAttribute('aria-checked') : null;
  if (privBtn) privBtn.click();
  await new Promise(r => setTimeout(r, 220));
  const privBtnAfter = plTab ? plTab.querySelector('[data-pl-action="toggle-privacy"][data-plugin-id="obs-plugin"]') : null;
  const afterChecked = privBtnAfter ? privBtnAfter.getAttribute('aria-checked') : null;

  // Switch to #today and verify actionable alert row appears cleanly
  w.switchTab('today');
  await new Promise(r => setTimeout(r, 220));
  const railText = doc.getElementById('hb-rail-host')?.textContent || '';
  const alertRow = doc.querySelector('[data-home-action="open-dream-settings"]');
  alertRow?.click();
  const hasAlertRow = Boolean(alertRow) && w.location.hash === '#organize'
    && !!doc.querySelector('#tab-organize #dc_time') && !doc.querySelector('#tab-today .dc-drawer');

  console.log(JSON.stringify({
    errs: w.__errs,
    plText,
    beforeChecked,
    afterChecked,
    privacyPosts,
    railText,
    hasAlertRow,
  }));
  process.exit(0);
}, 120);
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
    assert proc.returncode == 0, f"JSDOM failed:\n{proc.stdout}\n{proc.stderr}"
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["errs"] == []
    assert "长期沉淀" in out["plText"]
    assert "已同步 12 条 · 衍生 4 条记忆 · 被 AI 召回 7 次" in out["plText"]
    assert "有积压待整理" in out["plText"]
    # REC-319 shift-left privacy: secondary-release per-plugin toggle removed
    assert "允许 AI 读取" not in out["plText"]
    assert out["beforeChecked"] is None
    assert out["afterChecked"] is None
    assert out["privacyPosts"] == []
    assert out["hasAlertRow"] is True
    assert "Obsidian 本地笔记有 6 段内容积压待整理" in out["railText"]
    for banned in _BANNED_UI_JARGON:
        assert banned not in out["plText"], f"Banned jargon {banned!r} in #plugins"
        assert banned not in out["railText"], f"Banned jargon {banned!r} in #today rail"
    # Verify zero inline handlers added
    assets = repo_root / "packages" / "eval" / "src" / "context_eval" / "workbench_assets"
    inline_re = re.compile(r"\bon(?:click|change|input|keydown|dblclick)\s*=", re.IGNORECASE)
    for fn in ("agents_plugins.js", "today.js", "memory_atlas.js", "vault.js"):
        assert not inline_re.search((assets / fn).read_text(encoding="utf-8"))


def test_upgrade_from_legacy_db_without_content_hash_or_valid_until(tmp_path: Path) -> None:
    """Upgrading an existing hub.sqlite3 that lacks content_hash/valid_until must migrate cleanly without OperationalError."""
    import sqlite3

    db_path = tmp_path / "hub.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE raw_events (
            id TEXT PRIMARY KEY,
            schema_version TEXT NOT NULL,
            source TEXT NOT NULL,
            connector TEXT NOT NULL,
            source_id TEXT NOT NULL,
            device_id TEXT NOT NULL,
            t_start INTEGER NOT NULL,
            t_end INTEGER,
            actor TEXT,
            project TEXT,
            kind TEXT NOT NULL,
            privacy_tier TEXT NOT NULL,
            episode_id TEXT,
            title TEXT NOT NULL,
            body_text TEXT NOT NULL,
            body_blob_sha256 TEXT,
            body_char_len INTEGER NOT NULL DEFAULT 0,
            locator TEXT,
            event_json TEXT,
            deleted INTEGER NOT NULL DEFAULT 0,
            revision INTEGER NOT NULL DEFAULT 1,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            UNIQUE(source, connector, source_id)
        )
        """
    )
    stamp = now_ms() - 120_000
    conn.execute(
        """INSERT INTO raw_events
           (id,schema_version,source,connector,source_id,device_id,t_start,kind,
            privacy_tier,title,body_text,event_json,created_at,updated_at)
           VALUES ('ev_legacy','2.0','calendar.team','demo','old','fixture',?,
                   'calendar_event','shareable','Session','Synthetic entry','{}',?,?)""",
        (stamp, stamp, stamp),
    )
    conn.commit()
    conn.close()

    store = HubStore(tmp_path)
    try:
        with store._tx(False) as rconn:
            cols = {row[1] for row in rconn.execute("PRAGMA table_info(raw_events)").fetchall()}
            assert "content_hash" in cols
            assert "t_observed" in cols
            row = rconn.execute("SELECT * FROM raw_events WHERE id='ev_legacy'").fetchone()
            assert row["t_observed"] is None
            assert row["event_json"] == "{}" and row["t_start"] == stamp
            from context_hub.live_state import transition

            first_observation = {**dict(row), "t_observed": stamp + 1000}
            assert transition(row, {}, first_observation, None).observed
            assert rconn.execute("SELECT 1 FROM sqlite_master WHERE name='idx_raw_coverage'").fetchone()
            assert "valid_until" in cols
            idx = rconn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_raw_valid_until'"
            ).fetchone()
            assert idx is not None
        from context_hub.context_stream import RawContext

        channel = RawContext(store).coverage()["channels"][0]
        assert channel["latest_observed_ms"] is None and channel["latest_ms"] == stamp
    finally:
        store.close()


def test_workbench_v2_events_batch_counts_updated_events(tmp_path: Path) -> None:
    """POST /api/v2/events/batch must return created/existing/updated counts without KeyError on content_hash change."""
    app = create_workbench_app(tmp_path)
    client = TestClient(app)
    ts = now_ms() - 60_000
    ev1 = _make_event(
        source="notes.obsidian",
        connector="obsidian-test",
        source_id="note-batch-1",
        title="Architecture Draft",
        text="Initial version of the architecture note.",
        t_start=ts,
    ).model_dump(mode="json")
    r1 = client.post("/api/v2/events/batch", json={"events": [ev1]})
    assert r1.status_code == 201, r1.text
    assert r1.json()["created"] == 1
    assert r1.json()["updated"] == 0

    r2 = client.post("/api/v2/events/batch", json={"events": [ev1]})
    assert r2.status_code == 201, r2.text
    assert r2.json()["existing"] == 1
    assert r2.json()["updated"] == 0

    ev2 = _make_event(
        source="notes.obsidian",
        connector="obsidian-test",
        source_id="note-batch-1",
        title="Architecture Draft",
        text="Updated version with new architectural conclusion.",
        t_start=ts,
    ).model_dump(mode="json")
    r3 = client.post("/api/v2/events/batch", json={"events": [ev2]})
    assert r3.status_code == 201, r3.text
    assert r3.json()["updated"] == 1
    assert r3.json()["created"] == 0
    assert r3.json()["existing"] == 0


def test_fast_fts_update_clears_legacy_untracked_rowids_and_skips_metadata_only_fts(tmp_path: Path) -> None:
    """Updating a legacy event (without raw_fts_rowids) removes old FTS tokens via narrow MATCH; metadata-only valid_until backfill skips FTS rewrite."""
    store = HubStore(tmp_path)
    try:
        ts = now_ms() - 120_000
        ev1 = _make_event(
            source="dev.github",
            connector="github-v2",
            source_id="pr-fast-fts-1",
            title="Legacy QuantumTokenAlpha PR",
            text="Original body containing QuantumTokenAlpha implementation details.",
            t_start=ts,
        )
        r1 = store.ingest_event(ev1)
        assert r1["status"] == "created"
        raw_id = r1["event"]["id"]

        # Simulate a pre-upgrade legacy row where raw_fts_rowids was not yet populated
        with store._tx(True) as conn:
            conn.execute("DELETE FROM raw_fts_rowids WHERE raw_id=?", (raw_id,))

        # 1) Metadata-only backfill (adding valid_until while title/body identical)
        ev_meta = _make_event(
            source="dev.github",
            connector="github-v2",
            source_id="pr-fast-fts-1",
            title="Legacy QuantumTokenAlpha PR",
            text="Original body containing QuantumTokenAlpha implementation details.",
            t_start=ts,
            valid_until=now_ms() + 86_400_000,
        )
        r_meta = store.ingest_event(ev_meta)
        assert r_meta["status"] == "updated"
        assert r_meta["event"]["valid_until"] is not None

        # 2) Content change must purge old QuantumTokenAlpha token and index NebulaTokenBeta
        ev_edit = _make_event(
            source="dev.github",
            connector="github-v2",
            source_id="pr-fast-fts-1",
            title="Updated NebulaTokenBeta PR",
            text="Rewritten body introducing NebulaTokenBeta architecture.",
            t_start=ts,
            valid_until=now_ms() + 86_400_000,
        )
        r_edit = store.ingest_event(ev_edit)
        assert r_edit["status"] == "updated"

        with store._tx(False) as conn:
            old_hits = conn.execute(
                'SELECT raw_id FROM raw_fts WHERE raw_fts MATCH \'"quantumtokenalpha"\''
            ).fetchall()
            new_hits = conn.execute(
                'SELECT raw_id FROM raw_fts WHERE raw_fts MATCH \'"nebulatokenbeta"\''
            ).fetchall()
            tracked = conn.execute(
                "SELECT fts_rowid FROM raw_fts_rowids WHERE raw_id=? AND tbl='raw_fts'",
                (raw_id,),
            ).fetchall()
        assert old_hits == []
        assert [r[0] for r in new_hits] == [raw_id]
        assert len(tracked) >= 1
    finally:
        store.close()




def test_locked_evidence_survives_same_body_and_changed_body_retries(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    ts = now_ms()

    def deliver(body: str, *, private: bool = False) -> dict:
        return store.ingest_event(
            _make_event(
                source="notes.fixture", source_id="one", title="Boundary", text=body, t_start=ts,
                privacy_tier="local_only" if private else "shareable", locked=private,
            )
        )

    original = deliver("stable fixture")
    evidence_id = original["event"]["id"]
    store.remember_from_agent(
        title="Traceable fact", body="stable fixture", kind="fact", evidence_ids=[evidence_id],
    )
    assert len(store.list_memories(agent=True)) == 1
    restricted = deliver("stable fixture", private=True)
    assert restricted["status"] == "updated"
    assert restricted["event"]["privacy"]["locked"] is True
    assert not store.list_memories(agent=True)
    assert not store.list_raw(agent=True)
    assert deliver("stable fixture", private=True)["status"] == "existing"
    assert deliver("stable fixture")["event"]["privacy"]["tier"] == "local_only"
    # Changing consent alone leaves a supported fact usable again.
    store.update_raw_privacy(evidence_id, "shareable")
    assert len(store.list_memories(agent=True)) == 1
    deliver("stable fixture", private=True)
    assert not store.list_memories(agent=True)
    edited = deliver("revised fixture")
    assert edited["event"]["privacy"]["tier"] == "local_only"
    assert edited["event"]["privacy"]["locked"] is True
    assert not store.list_memories(agent=True)
    assert not store.list_raw(agent=True)
    store.update_raw_privacy(evidence_id, "shareable")
    # Permission to see the corrected original does not validate an obsolete conclusion.
    assert store.get_raw(evidence_id, agent=True)["body_text"] == "revised fixture"
    assert store.list_memories()[0]["needs_review"] is True
    assert not store.list_memories(agent=True)


def test_session_grants_skip_hard_secrets_and_revoke_blocks_replay(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    client = TestClient(create_workbench_app(tmp_path))
    ts = now_ms()
    for idx, text in enumerate(["ordinary session fixture", "protected session fixture"]):
        event = _make_event(
            source="chat.fixture", source_id=f"item-{idx}", title="Synthetic", text=text,
            t_start=ts + idx, privacy_tier="local_only", context={"session_id": "sample-001"},
        )
        if idx:
            event.privacy.pii_tags = ["credential"]
        store.ingest_event(event)
    for allow in (True, False):
        res = client.post(
            "/api/channels/chat/allowlist",
            json={"source": "chat.fixture", "session_id": "sample-001", "allow": allow},
        )
        assert res.status_code == 410
        assert not store.list_raw(agent=True)
    assert client.delete("/api/channels/chat/session/sample-001?source=chat.fixture").status_code == 200
    with pytest.raises(HubStoreError) as error:
        store.ingest_event(_make_event(
            source="chat.fixture", source_id="item-0", title="Synthetic", text="replayed with new text",
            t_start=ts, privacy_tier="shareable", context={"session_id": "sample-001"},
        ))
    assert error.value.status == 410
    assert not store.list_raw(agent=True)

def test_malformed_consent_cannot_enable_capture_or_grant_history(tmp_path: Path) -> None:
    from context_collectors.chat import (
        load_chat_allowlist,
        parse_chat_export_file,
        save_chat_allowlist,
    )

    path = tmp_path / "consent.json"
    archive = tmp_path / "sample.csv"
    archive.write_text("时间,发送者,类型,内容\n2026-11-26 15:00:00,测试,文本,历史标记\n", encoding="utf-8-sig")
    event = parse_chat_export_file(archive)[0]
    sid = event.context["session_id"]
    assert event.privacy.device_bound and event.privacy.tier == "shareable"
    for malformed in (
        {"ambient_ocr_enabled": "false"}, {"default_allowed_tier": "unknown"},
        {"session_tiers": {sid: False}}, {"allow_sessions": sid}, {"watch_dirs": 23},
    ):
        path.write_text(json.dumps({"allow_sessions": [sid], **malformed}), encoding="utf-8")
        policy = load_chat_allowlist(path)
        assert policy["allow_sessions"] == []
        assert not policy["ambient_ocr_enabled"] and not policy["articles_default_shareable"]
        with pytest.raises(ValueError, match="exclusions"):
            parse_chat_export_file(archive, allowlist=policy)
    assert list(tmp_path.glob("consent.json.corrupt-*"))
    save_chat_allowlist(path, {"allow_sessions": [sid], "default_allowed_tier": "local_only"})
    assert not parse_chat_export_file(archive, allowlist=load_chat_allowlist(path))
    save_chat_allowlist(path, {"allow_sessions": [sid], "default_allowed_tier": "shareable"})
    assert parse_chat_export_file(archive, allowlist=load_chat_allowlist(path))[0].privacy.tier == "shareable"
