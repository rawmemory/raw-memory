"""Wave 3Q-2 regression suite: fail-closed `agent_pause` across all MCP tools/resources + Markdown-only Dream status parity.

Covers:
1. [P1-1] `remember()` (lite + compact) and `record_memory()` (full) fail closed on `agent_pause`
   in BOTH Markdown-First and SQLite-only modes BEFORE writing L0/L3 state and BEFORE calling
   `MarkdownMemoryStore.search()` / `HubStore.find_similar_memories()` (zero `similar_existing`
   exfiltration, zero DB/disk mutation, zero daily counter increment, plus mid-call TOCTOU drop).
2. [P1-1] ALL `consolidate_memory` actions (read, mutating, and unknown) in both `compact` and
   `curator` profiles fail closed on `agent_pause` (valid + corrupt snapshot) with zero reads,
   zero mutations, and zero canary leakage.
3. [P1-1] Exhaustive pause enforcement across EVERY registered MCP tool in EVERY profile
   (`brief`, `lite`, `compact`, `curator`, `full`), standalone `build_vault_mcp_server`, and
   ALL 5 MCP resources (`context://now`, `context://projects`, `context://memory-index`,
   `context://curation-rules`, `context://vault-profile`).
4. [Shift-Left Guard] AST + runtime introspection guard asserting every registered MCP tool
   and resource enforces `agent_pause` with zero silent exemptions.
5. [P1-4 Companion] `consolidate_memory(action="status")` augments `stale_relative_time_memories`,
   `duplicate_memory_candidates`, `reasons`, and `due` with active Markdown-only cards (both
   MD<->MD and MD<->SQLite duplicates), without double-counting SQLite-mirrored cards, while
   strictly honoring project scope, profile-hub exclusion, lifecycle (`archived`/`needs_review`/
   expired), and L0 `local_only` withdrawal boundaries.
"""

from __future__ import annotations

import ast
import asyncio
import json
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from context_hub import mcp_server
from context_hub.agent_pause import PAUSE_SNAPSHOT_FILENAME
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.md_memory_bridge import memory_root_dir
from context_hub.models import (
    CurationBatchIn,
    DecisionCurationIn,
    MemoryCurationIn,
    RawEventIn,
    now_ms,
)
from context_hub.store import HubStore
from context_vault.mcp_server import build_vault_mcp_server
from context_vault.store import VaultStore

CANARY_MEM = "CANARY_W3Q_ALPHA_SECRET_PREF_9182"
CANARY_DEC = "CANARY_W3Q_DECISION_7361"
CANARY_VAULT_NAME = "CANARY_W3Q_VAULT_OWNER_4429"
CANARY_SKILL_RULE = "CANARY_W3Q_CUSTOM_SKILL_RULE_5512"


def _seed_event(
    store: HubStore,
    *,
    title: str,
    text: str,
    project: str = "apollo",
    privacy_tier: str = "shareable",
    source_id: str,
    t_start: int | None = None,
) -> str:
    res = store.ingest_event(
        RawEventIn(
            source="ai_chat",
            kind="chat_turn",
            t_start=t_start if t_start is not None else now_ms() - 60_000,
            actor="self",
            project=project,
            content={"title": title, "text": text},
            provenance={"connector": "test-w3q", "source_id": source_id},
            privacy={"tier": privacy_tier},
        )
    )
    return str(res["event"]["id"])


def _extract_tool_payload(call_result: Any) -> dict[str, Any]:
    if isinstance(call_result, tuple) and len(call_result) == 2 and isinstance(call_result[1], dict):
        return call_result[1]
    sc = getattr(call_result, "structuredContent", None)
    if isinstance(sc, dict):
        return sc
    content = getattr(call_result, "content", None)
    if isinstance(content, list) and content:
        txt = getattr(content[0], "text", "")
        if txt:
            return json.loads(txt)
    raise AssertionError(f"Unexpected MCP call_tool result shape: {call_result!r}")


def _init_markdown_store(data_dir: Path) -> MarkdownMemoryStore:
    ms = MarkdownMemoryStore(memory_root_dir(data_dir))
    ms.upsert_card(
        kind="user_profile",
        title="User Profile",
        body="- Prefers concise diffs",
        reindex=True,
    )
    return ms


def _seed_rich_workspace(
    hub_dir: Path, *, with_markdown: bool = True, with_vault: bool = True
) -> tuple[HubStore, dict[str, str]]:
    store = HubStore(hub_dir)
    ev_id = _seed_event(
        store,
        title="Apollo Architecture Review",
        text=f"{CANARY_MEM} {CANARY_DEC} agreed to keep strict boundaries.",
        project="apollo",
        source_id="w3q_seed_ev_1",
    )
    committed = store.commit_curation_batch(
        CurationBatchIn(
            curator_agent="owner",
            decisions=[
                DecisionCurationIn(
                    project="apollo",
                    topic="Architecture Gate",
                    statement=f"Always enforce {CANARY_DEC} on pause.",
                    authority="user_confirmed",
                    evidence_ids=[ev_id],
                )
            ],
            memories=[
                MemoryCurationIn(
                    kind="preference",
                    title="Apollo Pause Preference",
                    body=f"Keep {CANARY_MEM} strictly hidden when paused.",
                    project="apollo",
                    evidence_ids=[ev_id],
                )
            ],
        ),
        allow_local_only=False,
    )
    dec_id = str(committed["committed"]["decisions"][0])
    mem_id = str(committed["committed"]["memories"][0])

    md_card_id = ""
    if with_markdown:
        ms = _init_markdown_store(hub_dir)
        card = ms.upsert_card(
            title="Apollo Pause Preference MD",
            body=f"Markdown card containing {CANARY_MEM} for similarity search.",
            kind="preference",
            project="apollo",
            evidence_ids=[ev_id],
            author="agent",
            reindex=True,
        )
        md_card_id = card.id

    # Seed custom user skill override to prove `get_curation_rules` & `context://curation-rules` do not leak
    skill_dir = hub_dir / "skills" / "raw-memory-curator"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: raw-memory-curator\ndescription: Custom\n---\n\n{CANARY_SKILL_RULE}\n",
        encoding="utf-8",
    )

    if with_vault:
        pw = "test-passphrase-w3q-12345"
        vault = VaultStore(hub_dir / "vault")
        vault.init_vault(pw)
        vault.put_record(
            pw,
            kind="person_profile",
            subject_id="self",
            label="Self Profile",
            secret_payload={
                "full_name": CANARY_VAULT_NAME,
                "phones": [{"label": "Primary", "number": "13800138000", "primary": True}],
            },
        )

    return store, {"ev_id": ev_id, "dec_id": dec_id, "mem_id": mem_id, "md_card_id": md_card_id}


# ===========================================================================
# 1. P1-1: `remember()` & `record_memory()` Fail Closed (MD + SQLite + TOCTOU)
# ===========================================================================


@pytest.mark.parametrize("with_markdown", [True, False], ids=["markdown_first", "sqlite_only"])
@pytest.mark.parametrize(
    "profile,tool_name,base_args",
    [
        (
            "lite",
            "remember",
            {
                "title": "Apollo Pause Preference",
                "body": "Always enforce pause preference on Apollo.",
                "quote": "Please remember Apollo Pause Preference",
                "project": "apollo",
            },
        ),
        (
            "compact",
            "remember",
            {
                "title": "Apollo Pause Preference",
                "body": "Always enforce pause preference on Apollo.",
                "source_quote": "Please remember Apollo Pause Preference",
                "project": "apollo",
            },
        ),
        (
            "full",
            "record_memory",
            {
                "title": "Apollo Pause Preference",
                "body": "Always enforce pause preference on Apollo.",
                "source_quote": "Please remember Apollo Pause Preference",
                "project": "apollo",
            },
        ),
    ],
)
def test_remember_and_record_memory_fail_closed_under_agent_pause(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    with_markdown: bool,
    profile: str,
    tool_name: str,
    base_args: dict[str, Any],
) -> None:
    hub_dir = tmp_path / f"hub_{profile}_{with_markdown}"
    store, _ = _seed_rich_workspace(hub_dir, with_markdown=with_markdown, with_vault=False)
    try:
        mcp = mcp_server.build_mcp_server(store, profile=profile)  # type: ignore[arg-type]
        pause_file = hub_dir / PAUSE_SNAPSHOT_FILENAME

        raw_count_before = store.list_raw(limit=100)
        mem_count_before = store.list_memories(limit=100, agent=False)
        md_files_before = (
            sorted(p.relative_to(hub_dir).as_posix() for p in (hub_dir / "memory").rglob("*.md"))
            if with_markdown
            else []
        )

        # Spy on EVERY read/search/write path that `remember` / `record_memory` could invoke
        forbidden_calls: list[str] = []

        def _forbid(label: str):
            def _boom(*args: Any, **kwargs: Any):
                forbidden_calls.append(label)
                raise AssertionError(f"{label} MUST NOT execute while agent_pause is active")

            return _boom

        for pause_payload in ('{"paused": true}', "{"):
            pause_file.write_text(pause_payload, encoding="utf-8")
            with monkeypatch.context() as mp:
                mp.setattr(MarkdownMemoryStore, "search", _forbid("MarkdownMemoryStore.search"))
                mp.setattr(HubStore, "find_similar_memories", _forbid("HubStore.find_similar_memories"))
                mp.setattr(HubStore, "remember_from_agent", _forbid("HubStore.remember_from_agent"))
                mp.setattr(HubStore, "ingest_event", _forbid("HubStore.ingest_event"))
                mp.setattr(
                    "context_hub.md_memory_bridge.remember_to_markdown",
                    _forbid("remember_to_markdown"),
                )

                res = _extract_tool_payload(asyncio.run(mcp.call_tool(tool_name, dict(base_args))))

            assert res == {"paused": True, "items": []}, f"{profile}:{tool_name} bypassed pause: {res}"
            dumped = json.dumps(res, ensure_ascii=False)
            assert CANARY_MEM not in dumped
            assert "similar_existing" not in dumped
            assert forbidden_calls == []
            assert len(store.list_raw(limit=100)) == len(raw_count_before)
            assert len(store.list_memories(limit=100, agent=False)) == len(mem_count_before)
            if with_markdown:
                md_files_after = sorted(
                    p.relative_to(hub_dir).as_posix() for p in (hub_dir / "memory").rglob("*.md")
                )
                assert md_files_after == md_files_before

        # Also test symlinked pause snapshot (must fail closed)
        sym_target = tmp_path / f"sym_target_{profile}_{with_markdown}.json"
        sym_target.write_text('{"paused": false}', encoding="utf-8")
        pause_file.unlink(missing_ok=True)
        pause_file.symlink_to(sym_target)
        res_sym = _extract_tool_payload(asyncio.run(mcp.call_tool(tool_name, dict(base_args))))
        assert res_sym == {"paused": True, "items": []}
        assert CANARY_MEM not in json.dumps(res_sym, ensure_ascii=False)
        assert len(store.list_raw(limit=100)) == len(raw_count_before)
        pause_file.unlink()

        # Daily MCP remember counter must NOT have been recorded while paused
        counter_path = hub_dir / "mcp_daily_counters.json"
        if counter_path.exists():
            assert "mcp_remembers" not in counter_path.read_text(encoding="utf-8")

        # Unpause -> resumes cleanly and saves memory
        res_live = _extract_tool_payload(asyncio.run(mcp.call_tool(tool_name, dict(base_args))))
        assert res_live.get("paused") is not True
        assert res_live.get("id") or (res_live.get("memory") or {}).get("id")
    finally:
        store.close()


def test_remember_drops_result_when_paused_mid_call_toctou(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_dir = tmp_path / "hub_remember_toctou"
    store, _ = _seed_rich_workspace(hub_dir, with_markdown=True, with_vault=False)
    try:
        mcp = mcp_server.build_mcp_server(store, profile="compact")
        pause_file = hub_dir / PAUSE_SNAPSHOT_FILENAME

        def _flip_pause_during_remember(*args: Any, **kwargs: Any) -> dict[str, Any]:
            pause_file.write_text('{"paused": true}', encoding="utf-8")
            return {
                "memory": {"id": "mem_toctou", "title": CANARY_MEM},
                "similar_existing": [{"id": "mem_old", "title": CANARY_MEM, "summary": CANARY_MEM}],
            }

        monkeypatch.setattr(
            "context_hub.md_memory_bridge.remember_to_markdown", _flip_pause_during_remember
        )
        res = _extract_tool_payload(
            asyncio.run(
                mcp.call_tool(
                    "remember",
                    {
                        "title": "TOCTOU test",
                        "body": "Body text",
                        "source_quote": "User quote",
                    },
                )
            )
        )
        assert res == {"paused": True, "items": []}
        assert CANARY_MEM not in json.dumps(res)
    finally:
        store.close()


# ===========================================================================
# 2. P1-1: ALL `consolidate_memory` Actions Fail Closed (Read + Mutating + Unknown)
# ===========================================================================


@pytest.mark.parametrize("profile", ["compact", "curator"])
def test_consolidate_memory_all_actions_fail_closed_under_agent_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    hub_dir = tmp_path / f"hub_cons_pause_{profile}"
    store, ids = _seed_rich_workspace(hub_dir, with_markdown=True, with_vault=False)
    try:
        mcp = mcp_server.build_mcp_server(store, profile=profile)  # type: ignore[arg-type]
        pause_file = hub_dir / PAUSE_SNAPSHOT_FILENAME
        toc_path = memory_root_dir(hub_dir) / "MEMORY.md"
        toc_before = toc_path.read_text(encoding="utf-8")

        action_payloads: list[tuple[str, dict[str, Any]]] = [
            ("status", {"action": "status"}),
            ("rules", {"action": "rules"}),
            ("queue", {"action": "queue", "limit": 5}),
            ("lifecycle", {"action": "lifecycle"}),
            ("lint", {"action": "lint"}),
            ("reindex", {"action": "reindex"}),
            (
                "commit",
                {
                    "action": "commit",
                    "curator_agent": "paused-agent",
                    "memories": [
                        {
                            "kind": "fact",
                            "title": "Should Never Commit",
                            "body": "Paused write attempt",
                            "project": "apollo",
                            "evidence_ids": [ids["ev_id"]],
                        }
                    ],
                },
            ),
            (
                "upsert_user_profile",
                {
                    "action": "upsert_user_profile",
                    "user_profile": {
                        "static_traits": ["Paused trait"],
                        "evidence_ids": [ids["ev_id"]],
                    },
                },
            ),
            (
                "upsert_project_profile",
                {
                    "action": "upsert_project_profile",
                    "project_profile": {
                        "project": "apollo",
                        "summary": "Paused summary overwrite",
                        "evidence_ids": [ids["ev_id"]],
                    },
                },
            ),
            (
                "correct_decision",
                {
                    "action": "correct_decision",
                    "decision_id": ids["dec_id"],
                    "statement": "Paused decision override",
                    "evidence_ids": [ids["ev_id"]],
                },
            ),
            (
                "delete_memory",
                {
                    "action": "delete_memory",
                    "memory_id": ids["mem_id"],
                    "delete_memory_ids": [ids["md_card_id"]],
                    "notes": "Paused delete attempt",
                },
            ),
            (
                "retract_decision",
                {
                    "action": "retract_decision",
                    "decision_id": ids["dec_id"],
                    "notes": "Paused retract attempt",
                },
            ),
            (
                "finish_dream",
                {
                    "action": "finish_dream",
                    "curator_agent": "paused-agent",
                    "delete_memory_ids": [ids["mem_id"], ids["md_card_id"]],
                    "retract_decision_ids": [ids["dec_id"]],
                    "notes": "Paused finish dream",
                },
            ),
            (
                "promote_procedural",
                {
                    "action": "promote_procedural",
                    "memory_id": ids["mem_id"],
                },
            ),
            ("unknown_action", {"action": "bogus_unknown_action"}),
        ]

        mems_before = store.list_memories(limit=50, agent=False)
        decs_before = store.list_decisions(status="active", limit=50, agent=False)
        ms = MarkdownMemoryStore(memory_root_dir(hub_dir))
        cards_before = [(c.id, c.rel_path, c.status, c.sha256) for c in ms.list_cards(include_archived=True)]

        def _forbid(name: str):
            def _boom(*args: Any, **kwargs: Any):
                raise AssertionError(f"{name} MUST NOT run while agent_pause is active")

            return _boom

        for pause_raw in ('{"paused": true}', "{"):
            pause_file.write_text(pause_raw, encoding="utf-8")
            with monkeypatch.context() as mp:
                for method_name in (
                    "get_dream_status",
                    "get_curation_queue",
                    "commit_curation_batch",
                    "upsert_project_profile",
                    "upsert_user_profile",
                    "correct_decision",
                    "prune_and_reindex",
                    "get_memory_lifecycle_summary",
                    "promote_procedural_memory",
                ):
                    mp.setattr(HubStore, method_name, _forbid(f"HubStore.{method_name}"))
                mp.setattr(MarkdownMemoryStore, "archive_card", _forbid("MarkdownMemoryStore.archive_card"))
                mp.setattr(MarkdownMemoryStore, "reindex_toc", _forbid("MarkdownMemoryStore.reindex_toc"))
                mp.setattr(MarkdownMemoryStore, "lint", _forbid("MarkdownMemoryStore.lint"))

                for label, payload in action_payloads:
                    res = _extract_tool_payload(
                        asyncio.run(mcp.call_tool("consolidate_memory", payload))
                    )
                    assert res == {"paused": True, "items": []}, (
                        f"{profile}:consolidate_memory({label}) bypassed pause ({pause_raw}): {res}"
                    )
                    dumped = json.dumps(res, ensure_ascii=False)
                    assert CANARY_MEM not in dumped
                    assert CANARY_DEC not in dumped
                    assert CANARY_SKILL_RULE not in dumped

        # Verify ZERO state mutations occurred on SQLite, consolidation_state.json, or memory/
        assert store.list_memories(limit=50, agent=False) == mems_before
        assert store.list_decisions(status="active", limit=50, agent=False) == decs_before
        assert not (hub_dir / "consolidation_state.json").exists()
        assert toc_path.read_text(encoding="utf-8") == toc_before
        cards_after = [(c.id, c.rel_path, c.status, c.sha256) for c in ms.list_cards(include_archived=True)]
        assert cards_after == cards_before

        # Unpause -> resumes cleanly
        pause_file.unlink()
        st_live = _extract_tool_payload(
            asyncio.run(mcp.call_tool("consolidate_memory", {"action": "status"}))
        )
        assert st_live.get("paused") is not True
        assert "dream_status" in st_live
    finally:
        store.close()


# ===========================================================================
# 3. P1-1: Exhaustive Pause Matrix Across ALL Profiles, Standalone Vault & Resources
# ===========================================================================


def _build_valid_tool_args(ids: dict[str, str]) -> dict[str, dict[str, Any]]:
    """Valid minimal arguments for EVERY MCP tool across all profiles."""
    return {
        # brief
        "get_brief": {},
        # lite
        "recall": {"query": "Apollo"},
        "expand": {"id": ids["ev_id"]},
        "remember": {
            "title": "Pause matrix note",
            "body": "Should never save",
            "project": "apollo",
        },
        # compact
        "recall_memory": {"query": "Apollo", "scope": "auto"},
        "expand_evidence": {"id": ids["ev_id"]},
        "find_related": {"id": ids["ev_id"]},
        "consolidate_memory": {"action": "commit", "curator_agent": "paused-agent"},
        "vault_read": {"subject": "self", "discover_docs": True, "query": "Apollo"},
        "vault_request": {
            "action": "request_fields",
            "subject": "self",
            "fields": ["phone"],
            "purpose": "pause test",
            "wait_seconds": 0,
        },
        # curator / full
        "get_evidence_context": {"raw_id": ids["ev_id"]},
        "raw_context": {"action": "timeline"},
        "propose_todos": {"proposals": []},
        "get_context_pack": {"query": "Apollo"},
        "what_was_i_doing": {"minutes": 120},
        "search_context": {"query": "Apollo"},
        "get_project_state": {"project": "apollo"},
        "list_project_profiles": {},
        "get_user_profile": {"profile_key": "self"},
        "upsert_user_profile": {"static_traits": ["Paused"], "evidence_ids": [ids["ev_id"]]},
        "upsert_project_profile": {
            "project": "apollo",
            "summary": "Paused",
            "evidence_ids": [ids["ev_id"]],
        },
        "related": {"id": ids["ev_id"]},
        "get_curation_rules": {},
        "get_curation_queue": {"limit": 5},
        "commit_curation_batch": {"curator_agent": "paused-agent"},
        "record_memory": {
            "title": "Pause matrix note",
            "body": "Should never save",
            "source_quote": "User quote",
            "project": "apollo",
        },
        "correct_decision": {
            "decision_id": ids["dec_id"],
            "statement": "Paused override",
            "evidence_ids": [ids["ev_id"]],
        },
    }


def test_every_registered_mcp_tool_and_resource_fails_closed_under_agent_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_dir = tmp_path / "hub_all_tools"
    store, ids = _seed_rich_workspace(hub_dir, with_markdown=True, with_vault=True)
    try:
        pause_file = hub_dir / PAUSE_SNAPSHOT_FILENAME
        pause_file.write_text('{"paused": true}', encoding="utf-8")

        args_by_tool = _build_valid_tool_args(ids)

        def _forbid_http(*args: Any, **kwargs: Any):
            raise AssertionError("Vault broker HTTP MUST NOT be called while agent_pause is active")

        monkeypatch.setattr("context_vault.mcp_server._local_http_json", _forbid_http)

        async def _verify_all() -> None:
            # 1. All 4 Hub MCP profiles: lite, compact, curator, full
            for profile in ("lite", "compact", "curator", "full"):
                server = mcp_server.build_mcp_server(store, profile=profile)  # type: ignore[arg-type]
                tools = await server.list_tools()
                tool_names = [t.name for t in tools]
                assert tool_names, f"No tools registered for profile={profile}"

                for name in tool_names:
                    assert name in args_by_tool, (
                        f"New MCP tool {profile}:{name!r} missing from Wave 3Q-2 pause matrix — "
                        "add valid args and verify fail-closed agent_pause behavior!"
                    )
                    call_args = dict(args_by_tool[name])
                    if profile == "lite" and name == "remember":
                        call_args["quote"] = "User quote"
                    elif profile == "compact" and name == "remember":
                        call_args["source_quote"] = "User quote"

                    payload = _extract_tool_payload(await server.call_tool(name, call_args))
                    assert payload == {"paused": True, "items": []}, (
                        f"MCP tool {profile}:{name} bypassed agent_pause: {payload}"
                    )
                    dumped = json.dumps(payload, ensure_ascii=False)
                    for canary in (CANARY_MEM, CANARY_DEC, CANARY_VAULT_NAME, CANARY_SKILL_RULE):
                        assert canary not in dumped, f"{profile}:{name} leaked {canary}"

                # Preserve explicit review pause contract on full:raw_context
                if profile == "full":
                    for review_act in ("reviews", "review_candidates"):
                        rev_payload = _extract_tool_payload(
                            await server.call_tool("raw_context", {"action": review_act})
                        )
                        assert rev_payload == {"paused": True, "state": "paused", "items": []}

                # Verify ALL registered MCP resources on compact/curator/full fail closed too
                resources = await server.list_resources()
                for res_meta in resources:
                    uri = str(res_meta.uri)
                    parts = await server.read_resource(uri)
                    assert len(parts) == 1
                    parsed = json.loads(parts[0].content)
                    assert parsed == {"paused": True}, (
                        f"MCP resource {profile}:{uri} bypassed agent_pause: {parsed}"
                    )
                    for canary in (CANARY_MEM, CANARY_DEC, CANARY_VAULT_NAME, CANARY_SKILL_RULE):
                        assert canary not in parts[0].content

            # 2. Brief profile (`brief_mcp.py`)
            brief_srv = mcp_server.build_mcp_server(store, profile="brief")
            brief_tools = {t.name for t in await brief_srv.list_tools()}
            assert brief_tools == {"get_brief", "expand_evidence"}
            brief_res = _extract_tool_payload(await brief_srv.call_tool("get_brief", {}))
            assert brief_res == {"paused": True, "items": []}
            with pytest.raises(ToolError, match="Refresh"):
                await brief_srv.call_tool("expand_evidence", {"id": ids["ev_id"], "stamp": "x"})

            # 3. Standalone Vault MCP (`raw-vault mcp` / `component="mcp_vault"`)
            vault_srv = build_vault_mcp_server(hub_dir / "vault")
            vault_tools = [t.name for t in await vault_srv.list_tools()]
            assert set(vault_tools) == {"vault_read", "vault_request"}
            for vname in vault_tools:
                v_payload = _extract_tool_payload(
                    await vault_srv.call_tool(vname, dict(args_by_tool[vname]))
                )
                assert v_payload == {"paused": True, "items": []}, (
                    f"Standalone Vault MCP {vname} bypassed agent_pause: {v_payload}"
                )
                assert CANARY_VAULT_NAME not in json.dumps(v_payload, ensure_ascii=False)

        asyncio.run(_verify_all())
    finally:
        store.close()


# ===========================================================================
# 4. Shift-Left AST Structural Guard (No Future Pause Bypass Exemptions)
# ===========================================================================


def test_shift_left_ast_mcp_pause_hook_and_resources_have_zero_exemptions() -> None:
    """Static AST guard preventing silent exemptions or unguarded MCP tools/resources."""
    mcp_path = (
        Path(__file__).resolve().parent.parent
        / "packages"
        / "hub"
        / "src"
        / "context_hub"
        / "mcp_server.py"
    )
    source = mcp_path.read_text(encoding="utf-8")
    tree = ast.parse(source)

    # 1. Inspect `_install_mcp_diagnostics_hook`: MUST enforce `paused(data_dir)` unconditionally
    #    before AND after `fn(*args, **kwargs)` (no `readOnlyHint` or `strict_vault` exemption).
    hook_fns = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_install_mcp_diagnostics_hook"
    ]
    assert len(hook_fns) == 1
    hook_src = ast.get_source_segment(source, hook_fns[0]) or ""
    assert "readOnlyHint" not in hook_src, (
        "_install_mcp_diagnostics_hook must gate ALL tools, not only readOnlyHint=True tools"
    )
    assert "_consolidate_read_actions" not in hook_src, (
        "_install_mcp_diagnostics_hook must gate ALL consolidate_memory actions, not an allowlist"
    )

    guarded_fns = [
        n for n in ast.walk(hook_fns[0]) if isinstance(n, ast.FunctionDef) and n.name == "_guarded"
    ]
    assert len(guarded_fns) == 1
    pause_calls_in_guarded = [
        n
        for n in ast.walk(guarded_fns[0])
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id == "paused"
    ]
    assert len(pause_calls_in_guarded) >= 2, (
        "_guarded must check paused(data_dir) both BEFORE and AFTER executing fn(*args, **kwargs)"
    )

    # 2. Inspect `build_mcp_server`:
    #    - Every `@mcp.resource(...)` MUST also carry `@memory_resource`.
    #    - Defense-in-depth pause checks exist in `remember` (lite & compact), `record_memory`,
    #      `_handle_consolidate_memory_inner`, `_handle_vault_read`, and `_handle_vault_request`.
    build_fns = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "build_mcp_server"
    ]
    assert len(build_fns) == 1
    build_fn = build_fns[0]

    resource_fns: list[ast.FunctionDef] = []
    for node in ast.walk(build_fn):
        if not isinstance(node, ast.FunctionDef):
            continue
        dec_names: list[str] = []
        is_resource = False
        for dec in node.decorator_list:
            if (
                isinstance(dec, ast.Call)
                and isinstance(dec.func, ast.Attribute)
                and dec.func.attr == "resource"
            ):
                is_resource = True
            elif isinstance(dec, ast.Name):
                dec_names.append(dec.id)
        if is_resource:
            resource_fns.append(node)
            assert "memory_resource" in dec_names, (
                f"MCP resource {node.name!r} is missing @memory_resource pause wrapper"
            )
    assert len(resource_fns) >= 5

    # Defense-in-depth check on critical write/vault handlers
    checked_handlers: dict[str, int] = {
        "remember": 0,
        "record_memory": 0,
        "_handle_consolidate_memory_inner": 0,
        "_handle_vault_read": 0,
        "_handle_vault_request": 0,
    }
    for node in ast.walk(build_fn):
        if isinstance(node, ast.FunctionDef) and node.name in checked_handlers:
            fn_src = ast.get_source_segment(source, node) or ""
            assert "_agent_paused(store.data_dir)" in fn_src, (
                f"{node.name} must have a defense-in-depth _agent_paused(store.data_dir) check"
            )
            checked_handlers[node.name] += 1

    assert checked_handlers["remember"] == 2, "Expected both lite and compact remember() handlers"
    assert checked_handlers["record_memory"] == 1
    assert checked_handlers["_handle_consolidate_memory_inner"] == 1
    assert checked_handlers["_handle_vault_read"] == 1
    assert checked_handlers["_handle_vault_request"] == 1

    # `_handle_consolidate_memory_inner` must not restrict pause to a subset of actions
    cons_inner = next(
        n
        for n in ast.walk(build_fn)
        if isinstance(n, ast.FunctionDef) and n.name == "_handle_consolidate_memory_inner"
    )
    cons_src = ast.get_source_segment(source, cons_inner) or ""
    assert '{"queue", "status", "lifecycle", "lint"}' not in cons_src


# ===========================================================================
# 5. P1-4 Companion: Markdown-Only Dream Status Parity (`consolidate_memory(action="status")`)
# ===========================================================================


def test_dream_status_augments_stale_relative_time_and_duplicates_for_markdown_only_cards(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub_md_dream_status"
    with closing(HubStore(hub_dir)) as store:
        ev_sql = _seed_event(
            store,
            title="SQLite seed",
            text="Always run ruff check before pushing commits.",
            project="apollo",
            source_id="w3q_md_status_sql",
        )
        # Seed ONE active SQLite memory to test MD<->SQLite cross-store duplicate detection
        sql_mem = store.save_manual_memory(
            MemoryCurationIn(
                kind="workflow",
                title="Pre-push Ruff Rule",
                body="Always run ruff check before pushing commits in Apollo.",
                project="apollo",
                evidence_ids=[ev_sql],
            )
        )
        # Import the pre-existing record with the SAME id. It must not self-duplicate.
        _init_markdown_store(hub_dir)
        ms = MarkdownMemoryStore(memory_root_dir(hub_dir))
        ms.upsert_card(
            card_id=sql_mem["id"],
            title=sql_mem["title"],
            body=sql_mem["body"],
            kind="workflow",
            project="apollo",
            evidence_ids=[ev_sql],
            author="owner",
            reindex=True,
        )
        # Seed a project README containing relative words -> must NOT be flagged as stale memory card
        ms.upsert_project_readme(
            project="apollo",
            summary="昨天更新了项目总览 README，仅作目录摘要。",
            reindex=True,
        )
        # Seed a needs_review card & archived card -> must NOT appear in Dream diagnostics
        ms.upsert_card(
            title="Unreviewed Stale Card",
            body="昨天待审核的草稿",
            kind="fact",
            project="apollo",
            status="needs_review",
            reindex=True,
        )
        arch_card = ms.upsert_card(
            title="Archived Stale Card",
            body="上周已经归档的记录",
            kind="fact",
            project="apollo",
            reindex=True,
        )
        ms.archive_card(arch_card.id, status="archived", reason="Done")

        mcp = mcp_server.build_mcp_server(store, profile="compact")

        async def _run() -> None:
            # Create 3 Markdown-only stale-relative-time cards via `remember()`
            stale_ids: list[str] = []
            for idx, body_txt in enumerate(
                (
                    "昨天我们确定了接口限流阈值为 120 rpm。",
                    "We discussed the release checklist last week for Apollo.",
                    "上周决定先发布 beta 版本再收集反馈。",
                )
            ):
                r = _extract_tool_payload(
                    await mcp.call_tool(
                        "remember",
                        {
                            "title": f"MD Stale Note {idx}",
                            "body": body_txt,
                            "kind": "fact",
                            "project": "apollo",
                            "source_quote": body_txt,
                        },
                    )
                )
                assert r.get("storage") == "markdown-first"
                stale_ids.append(str(r["memory"]["id"]))

            # Create 1 Markdown-only card WITH an explicit ISO date -> must NOT be flagged as stale
            iso_r = _extract_tool_payload(
                await mcp.call_tool(
                    "remember",
                    {
                        "title": "MD Absolute Date Note",
                        "body": "2026-12-25（昨天）完成了数据库备份校验。",
                        "kind": "fact",
                        "project": "apollo",
                        "source_quote": "2026-12-25 backup verified",
                    },
                )
            )
            iso_card_id = str(iso_r["memory"]["id"])

            # Create 2 Markdown-only duplicate cards in same project (MD <-> MD duplicate)
            dup_md_1 = _extract_tool_payload(
                await mcp.call_tool(
                    "remember",
                    {
                        "title": "Apollo Deploy Checklist",
                        "body": "Verify wheel runtime imports and run pytest before tagging a release.",
                        "kind": "workflow",
                        "project": "apollo",
                        "source_quote": "Verify wheel imports before tagging",
                    },
                )
            )["memory"]["id"]
            dup_md_2 = _extract_tool_payload(
                await mcp.call_tool(
                    "remember",
                    {
                        "title": "Apollo Deploy Checklist",
                        "body": "Verify wheel runtime imports and run pytest before tagging a release.",
                        "kind": "workflow",
                        "project": "apollo",
                        "source_quote": "Run pytest before tagging release",
                    },
                )
            )["memory"]["id"]

            # Create 1 Markdown-only card duplicating the existing SQLite memory (MD <-> SQLite duplicate)
            dup_cross = _extract_tool_payload(
                await mcp.call_tool(
                    "remember",
                    {
                        "title": "Pre-push Ruff Rule",
                        "body": "Always run ruff check before pushing commits in Apollo.",
                        "kind": "workflow",
                        "project": "apollo",
                        "source_quote": "Always run ruff check before pushing",
                    },
                )
            )["memory"]["id"]

            # Create 1 Markdown-only card with identical title in a DIFFERENT project -> must NOT pair
            other_proj_id = _extract_tool_payload(
                await mcp.call_tool(
                    "remember",
                    {
                        "title": "Apollo Deploy Checklist",
                        "body": "Verify wheel runtime imports and run pytest before tagging a release.",
                        "kind": "workflow",
                        "project": "zeus",
                        "source_quote": "Zeus release checklist",
                    },
                )
            )["memory"]["id"]

            # The engine and MCP see the very same file-backed inventory.
            direct = store.get_dream_status(agent=True)
            assert set(stale_ids) == {row["id"] for row in direct["stale_relative_time_memories"]}
            assert direct["duplicate_memory_candidates"]

            # Now call MCP `consolidate_memory(action="status")` -> MUST surface all Markdown-only rot/dups!
            st_out = _extract_tool_payload(
                await mcp.call_tool("consolidate_memory", {"action": "status"})
            )
            ds = st_out["dream_status"]
            assert ds["duplicate_memory_candidates"] == direct["duplicate_memory_candidates"]

            stale_found = {item["id"]: item for item in ds["stale_relative_time_memories"]}
            for sid in stale_ids:
                assert sid in stale_found, f"Markdown-only stale card {sid} missing from dream_status"
                assert stale_found[sid]["storage"] == "markdown"
                assert stale_found[sid]["rel_path"].endswith(".md")
            assert iso_card_id not in stale_found
            assert arch_card.id not in stale_found
            assert all(item["title"] != "Unreviewed Stale Card" for item in ds["stale_relative_time_memories"])
            assert all(item["project"] != "apollo" or "README" not in item["title"] for item in ds["stale_relative_time_memories"])

            # Verify BOTH MD<->MD and MD<->SQLite duplicates are detected, zero self-duplication, zero cross-project pairs
            dup_pairs = {
                frozenset((d["keep_id"], d["duplicate_id"]))
                for d in ds["duplicate_memory_candidates"]
            }
            assert frozenset((dup_md_1, dup_md_2)) in dup_pairs
            assert frozenset((dup_cross, sql_mem["id"])) in dup_pairs
            for d in ds["duplicate_memory_candidates"]:
                assert d["keep_id"] != d["duplicate_id"], "Mirrored SQLite+MD card must never self-duplicate"
                assert other_proj_id not in (d["keep_id"], d["duplicate_id"]), (
                    "Different project cards must never be paired as duplicates"
                )

            # 3 Markdown-only stale cards must trip the AutoDream >=3 trigger reason & `due=True`
            assert ds["due"] is True
            assert any("含相对时间词" in r and "3" in r for r in ds["reasons"])

            # Archive the duplicate & stale Markdown-only cards via `finish_dream` -> disappear from status!
            fin = _extract_tool_payload(
                await mcp.call_tool(
                    "consolidate_memory",
                    {
                        "action": "finish_dream",
                        "curator_agent": "test-curator",
                        "delete_memory_ids": [*stale_ids, dup_md_1, dup_cross],
                        "notes": "Cleaned Markdown-only stale & duplicate cards",
                    },
                )
            )
            assert fin["ok"] is True

            st_after = _extract_tool_payload(
                await mcp.call_tool("consolidate_memory", {"action": "status"})
            )
            ds_after = st_after["dream_status"]
            assert ds_after["stale_relative_time_memories"] == []
            assert ds_after["duplicate_memory_candidates"] == []

        asyncio.run(_run())


def test_dream_status_markdown_augmentation_respects_local_only_withdrawal_and_redaction(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub_md_dream_privacy"
    with closing(HubStore(hub_dir)) as store:
        _init_markdown_store(hub_dir)
        ev_priv = _seed_event(
            store,
            title="Soon-to-be local_only",
            text="Internal discussion from yesterday.",
            project="apollo",
            source_id="w3q_md_priv_ev",
        )
        ev_pub = _seed_event(
            store,
            title="Shareable contact note",
            text="Reached out yesterday.",
            project="apollo",
            source_id="w3q_md_pub_ev",
        )
        ms = MarkdownMemoryStore(memory_root_dir(hub_dir))
        priv_card = ms.upsert_card(
            title="WITHDRAWN_CANARY_STALE_9911",
            body="昨天讨论的私密事项",
            kind="fact",
            project="apollo",
            evidence_ids=[ev_priv],
            author="agent",
            reindex=True,
        )
        # Write a card citing shareable evidence with a synthetic phone number directly to test outbound redaction
        pub_card = ms.upsert_card(
            title="Public Stale Followup",
            body="昨天和对方确认了进展",
            kind="fact",
            project="apollo",
            evidence_ids=[ev_pub],
            author="agent",
            reindex=True,
        )

        # Hand-edited plain Markdown card (no frontmatter) containing PII + relative date ->
        # MUST appear in stale_relative_time_memories AND have its PII outbound-redacted.
        hand_md = memory_root_dir(hub_dir) / "user" / "hand_edited_stale.md"
        hand_md.write_text(
            "# Followup 13800138999 dev.w3q@example.com\n\n昨天和对方确认了进展。\n",
            encoding="utf-8",
        )

        # Downgrade `ev_priv` to `local_only` -> `priv_card` MUST vanish from agent status diagnostics!
        store.update_raw_privacy(ev_priv, "local_only")

        mcp = mcp_server.build_mcp_server(store, profile="compact")
        st_out = _extract_tool_payload(
            asyncio.run(mcp.call_tool("consolidate_memory", {"action": "status"}))
        )
        dumped = json.dumps(st_out, ensure_ascii=False)
        assert "WITHDRAWN_CANARY_STALE_9911" not in dumped
        assert "13800138999" not in dumped
        assert "dev.w3q@example.com" not in dumped
        stale_ids = {item["id"] for item in st_out["dream_status"]["stale_relative_time_memories"]}
        assert priv_card.id not in stale_ids
        assert pub_card.id in stale_ids
        assert any(
            item.get("rel_path") == "user/hand_edited_stale.md"
            for item in st_out["dream_status"]["stale_relative_time_memories"]
        )
