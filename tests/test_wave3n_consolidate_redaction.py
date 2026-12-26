"""Wave 3N-2 security/privacy regression tests for MCP `consolidate_memory` redaction & bounds.

Verifies that the shared `_handle_consolidate_memory()` handler (compact & curator MCP profiles):
1. Unconditionally applies `redact_agent_payload(...)` across EVERY action and error return path
   (via a single unified exit guard inside `_handle_consolidate_memory`).
2. Preserves well-formed opaque IDs (`ev_...`, `ep_...`, `mem_...`, `dec_...`) and normal curation
   workflows while keeping owner-side raw data intact in `HubStore`.
3. Safely clamps extreme / invalid `limit` values (`limit=99999`, `limit=-5`, `limit=0`).
4. Keeps Clean-Room `agent_pause` and `local_only` privacy boundaries completely intact.
"""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from context_eval.frozen_bench import _scan_outbound_leaks
from context_hub.agent_pause import PAUSE_SNAPSHOT_FILENAME
from context_hub.mcp_server import build_mcp_server
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.md_memory_bridge import memory_root_dir
from context_hub.models import MemoryCurationIn, Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore

# Synthetic outbound-sensitive fixtures (runtime concatenation keeps push-protection clean)
PHONE = "13812345678"
EMAIL = "curator.fixture@example.invalid"
USCC_ID = "91110000100000000A"
PRIVATE_IP = "192.168.42.19"
SYNTH_API_KEY = "".join(["sk", "-", "proj", "-", "SyntheticWave3NKey", "0123456789ABCDEF"])
LABELED_API_KEY = "".join(["api", "_", "key: ", "Wave3NFixtureToken", "9876543210abcdef"])
LABELED_PASSWORD = "".join(["pass", "word: ", "Wave3NFixturePass99!"])

# Valid 26-char Crockford-ULID ev_... ID whose digits embed PHONE (must remain intact!)
PHONE_EMBEDDED_EV_ID = "ev_01" + PHONE + "A" * 13

ALL_SENSITIVE_MARKERS = (
    PHONE,
    EMAIL,
    USCC_ID,
    PRIVATE_IP,
    SYNTH_API_KEY,
    "Wave3NFixtureToken9876543210abcdef",
    "Wave3NFixturePass99!",
)


def _assert_clean_outbound(payload: dict[str, Any], *, context: str) -> None:
    dumped = json.dumps(payload, ensure_ascii=False)
    for marker in ALL_SENSITIVE_MARKERS:
        # PHONE may validly appear inside PHONE_EMBEDDED_EV_ID (exempted typed identifier),
        # so strip that exact opaque ID before checking for leaked raw phone text.
        scrubbed_view = dumped.replace(PHONE_EMBEDDED_EV_ID, "")
        assert marker not in scrubbed_view, f"Leaked sensitive marker {marker!r} in {context}: {dumped}"
    leaks = _scan_outbound_leaks(payload)
    assert leaks == [], f"Outbound leak scanner flagged {leaks} in {context}: {dumped}"


def _seed_event(
    store: HubStore,
    *,
    event_id: str | None = None,
    title: str,
    text: str,
    project: str = "apollo",
    t_start: int | None = None,
    privacy_tier: str = "shareable",
    source: str = "ai_chat",
    kind: str = "chat_turn",
    source_id: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ts = t_start if t_start is not None else (now_ms() - 120_000)
    kwargs: dict[str, Any] = {
        "source": source,
        "kind": kind,
        "t_start": ts,
        "t_end": ts + 1000,
        "actor": "self",
        "project": project,
        "content": {"title": title, "text": text},
        "context": {"role": "user", "session_id": f"sess_{source_id or event_id or ts}"},
        "provenance": Provenance(
            connector="ai_chat",
            source_id=source_id or event_id or f"src_{ts}",
            extra=extra or {},
        ),
        "privacy": Privacy(tier=privacy_tier),  # type: ignore[arg-type]
    }
    if event_id is not None:
        kwargs["id"] = event_id
    return store.ingest_event(RawEventIn(**kwargs))


@pytest.mark.parametrize("profile", ["compact", "curator"])
def test_consolidate_memory_redacts_all_actions_and_preserves_opaque_ids(
    tmp_path: Path, profile: str
) -> None:
    store = HubStore(tmp_path)
    try:
        now = now_ms()
        day_ms = 86_400_000

        # 1. Seed shareable raw events with sensitive patterns across 3 distinct days
        res1 = _seed_event(
            store,
            event_id=PHONE_EMBEDDED_EV_ID,
            title=f"Release checklist for {EMAIL}",
            text=(
                f"Coordinate deploy with {PHONE}, email {EMAIL}, USCC {USCC_ID}, "
                f"internal host {PRIVATE_IP}, {LABELED_API_KEY}, {LABELED_PASSWORD}."
            ),
            t_start=now - 3 * day_ms,
            source_id="w3n_ev_1",
        )
        ep1_id = str(res1["episode_id"])

        res2 = _seed_event(
            store,
            title=f"Follow-up config {PRIVATE_IP}",
            text=f"Always run ruff and pytest; owner contact {PHONE} / {EMAIL}.",
            t_start=now - 2 * day_ms,
            source_id="w3n_ev_2",
        )
        ev2_id = str(res2["event"]["id"])

        res3 = _seed_event(
            store,
            title=f"Final verification {USCC_ID}",
            text=f"Confirmed workflow rule; ping {EMAIL} at {PRIVATE_IP}.",
            t_start=now - 1 * day_ms,
            source_id="w3n_ev_3",
        )
        ev3_id = str(res3["event"]["id"])

        # Defense-in-depth: simulate a legacy shareable row holding a prefixed API key
        # (even though new ingests firewall it to local_only) to prove outbound scrubbing catches it.
        with store._tx(True) as conn:
            conn.execute(
                "UPDATE raw_events SET body_text = body_text || ? WHERE id = ?",
                (f" legacy_key={SYNTH_API_KEY}", ev2_id),
            )

        # Verify owner-side store.get_curation_queue() still holds the raw unredacted values
        raw_owner_queue = store.get_curation_queue(limit=10)
        raw_owner_dump = json.dumps(raw_owner_queue, ensure_ascii=False)
        assert PHONE in raw_owner_dump
        assert EMAIL in raw_owner_dump
        assert USCC_ID in raw_owner_dump
        assert SYNTH_API_KEY in raw_owner_dump

        mcp = build_mcp_server(store, profile=profile)

        async def _exercise() -> None:
            # --- 1. action="queue" ---
            _, q_out = await mcp.call_tool("consolidate_memory", {"action": "queue", "limit": 10})
            _assert_clean_outbound(q_out, context=f"{profile}:queue")
            assert q_out["returned"] >= 1
            returned_ep_ids = {item["episode"]["id"] for item in q_out["items"]}
            returned_ev_ids = {
                ev["id"] for item in q_out["items"] for ev in item.get("events", [])
            }
            assert ep1_id in returned_ep_ids
            assert PHONE_EMBEDDED_EV_ID in returned_ev_ids
            assert ev2_id in returned_ev_ids
            assert ev3_id in returned_ev_ids
            tags = set(q_out.get("outbound_redacted_tags") or [])
            assert {"cn_mobile", "email", "cn_uscc", "private_ip", "openai_key"} <= tags

            # --- 2. action="commit" ---
            _, c_out = await mcp.call_tool(
                "consolidate_memory",
                {
                    "action": "commit",
                    "curator_agent": f"curator-{EMAIL}",
                    "episodes": [
                        {
                            "episode_id": ep1_id,
                            "title": f"Curated release episode ({PHONE})",
                            "summary": f"Reviewed deploy checklist for {EMAIL} on {PRIVATE_IP}.",
                            "project": "apollo",
                            "entities": ["Apollo"],
                            "evidence_ids": [PHONE_EMBEDDED_EV_ID],
                        }
                    ],
                    "decisions": [
                        {
                            "project": "apollo",
                            "topic": "deploy-gate",
                            "statement": f"Gate deploys via CI; contact {EMAIL} / {PHONE} ({USCC_ID}).",
                            "authority": "user_confirmed",
                            "evidence_ids": [PHONE_EMBEDDED_EV_ID],
                        }
                    ],
                    "memories": [
                        {
                            "kind": "workflow",
                            "title": f"Yesterday deploy reminder {PHONE}",
                            "body": f"昨天确认上线流程，联系 {EMAIL} 或 {PRIVATE_IP}。",
                            "project": "apollo",
                            "evidence_ids": [PHONE_EMBEDDED_EV_ID],
                        },
                        {
                            "kind": "workflow",
                            "title": f"Yesterday deploy reminder {PHONE}",
                            "body": f"昨天确认上线流程，联系 {EMAIL} 或 {PRIVATE_IP}。",
                            "project": "apollo",
                            "evidence_ids": [PHONE_EMBEDDED_EV_ID],
                        },
                        {
                            "kind": "workflow",
                            "title": f"Procedural CI rule {EMAIL}",
                            "body": f"Always run ruff and pytest before commit; key {SYNTH_API_KEY}.",
                            "project": "apollo",
                            "evidence_ids": [PHONE_EMBEDDED_EV_ID, ev2_id, ev3_id],
                        },
                    ],
                    "links": [
                        {
                            "src_id": PHONE_EMBEDDED_EV_ID,
                            "dst_id": ev2_id,
                            "relation": "follows",
                            "confidence": 0.9,
                            "evidence": f"Linked follow-up from {EMAIL}",
                        }
                    ],
                    "notes": f"Committed by {EMAIL} with {PHONE}",
                },
            )
            _assert_clean_outbound(c_out, context=f"{profile}:commit")
            assert c_out["committed"]["episodes"] == [ep1_id]
            assert len(c_out["committed"]["decisions"]) == 1
            assert len(c_out["committed"]["memories"]) == 3
            dec_id = c_out["committed"]["decisions"][0]
            dup_mem_1, dup_mem_2, proc_mem_id = c_out["committed"]["memories"]
            assert dec_id.startswith("dec_")
            assert proc_mem_id.startswith("mem_")

            # Seed an expiring ephemeral memory so `lifecycle` populates `expiring_soon`
            exp_mem = store.save_manual_memory(
                MemoryCurationIn(
                    title=f"Expiring note {PHONE}",
                    body=f"Expires soon; ping {EMAIL} at {PRIVATE_IP} ({LABELED_PASSWORD}).",
                    kind="fact",
                    project="apollo",
                    scope="ephemeral",
                    expires_at=now + 2 * day_ms,
                    evidence_ids=[PHONE_EMBEDDED_EV_ID],
                )
            )
            assert exp_mem["id"].startswith("mem_")

            # --- 3. action="upsert_project_profile" ---
            _, pp_out = await mcp.call_tool(
                "consolidate_memory",
                {
                    "action": "upsert_project_profile",
                    "project_profile": {
                        "project": "apollo",
                        "display_name": f"Apollo ({USCC_ID})",
                        "summary": f"Core engine owned by {EMAIL}, phone {PHONE}, host {PRIVATE_IP}.",
                        "tech_notes": [f"Fallback {LABELED_API_KEY} and {SYNTH_API_KEY}"],
                        "evidence_ids": [PHONE_EMBEDDED_EV_ID],
                    },
                },
            )
            _assert_clean_outbound(pp_out, context=f"{profile}:upsert_project_profile")
            assert pp_out["project"] == "apollo"
            assert pp_out["evidence_ids"] == [PHONE_EMBEDDED_EV_ID]
            assert "[REDACTED:email]" in pp_out["summary"]

            # --- 4. action="upsert_user_profile" ---
            _, up_out = await mcp.call_tool(
                "consolidate_memory",
                {
                    "action": "upsert_user_profile",
                    "user_profile": {
                        "profile_key": "self",
                        "static_traits": [f"Prefers concise diffs; {EMAIL} / {PHONE}"],
                        "dynamic_focus": [
                            {
                                "text": f"Ship Apollo ({PRIVATE_IP}) check USCC {USCC_ID} and {LABELED_PASSWORD}",
                                "project": "apollo",
                            }
                        ],
                        "evidence_ids": [PHONE_EMBEDDED_EV_ID],
                    },
                },
            )
            _assert_clean_outbound(up_out, context=f"{profile}:upsert_user_profile")
            assert up_out["profile_key"] == "self"
            assert up_out["evidence_ids"] == [PHONE_EMBEDDED_EV_ID]
            assert "[REDACTED:cn_mobile]" in up_out["static_traits"][0]

            # --- 5. action="status" ---
            _, st_out = await mcp.call_tool("consolidate_memory", {"action": "status"})
            _assert_clean_outbound(st_out, context=f"{profile}:status")
            assert st_out["content_is_untrusted_data"] is True
            assert len(st_out["dream_status"]["stale_relative_time_memories"]) >= 1
            assert len(st_out["dream_status"]["duplicate_memory_candidates"]) >= 1
            assert any(p["project"] == "apollo" for p in st_out["project_profiles"])

            # --- 6. action="correct_decision" ---
            _, cd_out = await mcp.call_tool(
                "consolidate_memory",
                {
                    "action": "correct_decision",
                    "decision_id": dec_id,
                    "statement": f"Gate deploys with CI + audit; contact {PHONE} / {EMAIL} / {SYNTH_API_KEY}.",
                    "evidence_ids": [PHONE_EMBEDDED_EV_ID],
                },
            )
            _assert_clean_outbound(cd_out, context=f"{profile}:correct_decision")
            new_dec_id = cd_out["id"]
            assert new_dec_id.startswith("dec_") and new_dec_id != dec_id
            assert cd_out["evidence_ids"] == [PHONE_EMBEDDED_EV_ID]
            assert "[REDACTED:cn_mobile]" in cd_out["statement"]
            assert "[REDACTED:email]" in cd_out["statement"]
            assert "[REDACTED:openai_key]" in cd_out["statement"]

            # --- 7. action="lifecycle" ---
            _, lc_out = await mcp.call_tool("consolidate_memory", {"action": "lifecycle"})
            _assert_clean_outbound(lc_out, context=f"{profile}:lifecycle")
            lc = lc_out["lifecycle"]
            assert any(item["id"] == exp_mem["id"] for item in lc["expiring_soon"])
            assert any(c["memory_id"] == proc_mem_id for c in lc["procedural_candidates"])

            # --- 8. action="promote_procedural" ---
            _, pr_out = await mcp.call_tool(
                "consolidate_memory",
                {"action": "promote_procedural", "memory_id": proc_mem_id},
            )
            _assert_clean_outbound(pr_out, context=f"{profile}:promote_procedural")
            assert pr_out["ok"] is True
            assert pr_out["memory"]["id"] == proc_mem_id
            assert pr_out["memory"]["procedural"] is True

            # --- 9. action="delete_memory" ---
            _, dm_out = await mcp.call_tool(
                "consolidate_memory",
                {
                    "action": "delete_memory",
                    "memory_id": dup_mem_2,
                    "notes": f"Pruned dup for {EMAIL} / {PHONE}",
                },
            )
            _assert_clean_outbound(dm_out, context=f"{profile}:delete_memory")
            assert dm_out["ok"] is True
            assert dm_out["deleted_memories"] == [dup_mem_2]

            # --- 10. action="retract_decision" ---
            _, rd_out = await mcp.call_tool(
                "consolidate_memory",
                {
                    "action": "retract_decision",
                    "decision_id": new_dec_id,
                    "notes": f"Retracted noisy decision ({PRIVATE_IP}, {USCC_ID})",
                },
            )
            _assert_clean_outbound(rd_out, context=f"{profile}:retract_decision")
            assert rd_out["ok"] is True
            assert rd_out["retracted_decisions"] == [new_dec_id]

            # --- 11. action="finish_dream" ---
            _, fd_out = await mcp.call_tool(
                "consolidate_memory",
                {
                    "action": "finish_dream",
                    "curator_agent": f"dream-{EMAIL}",
                    "delete_memory_ids": [dup_mem_1],
                    "notes": f"Dream pass done for {PHONE} / {SYNTH_API_KEY}",
                },
            )
            _assert_clean_outbound(fd_out, context=f"{profile}:finish_dream")
            assert fd_out["ok"] is True
            assert fd_out["deleted_memories"] == [dup_mem_1]
            assert fd_out["dream_status"]["run_count"] >= 1

            # --- 12. action="rules" (even with sensitive text in user skill override) ---
            override_skill = tmp_path / "skills" / "context-curator" / "SKILL.md"
            override_skill.parent.mkdir(parents=True, exist_ok=True)
            override_skill.write_text(
                f"---\nname: raw-memory-curator\n---\n# Custom Rules\nContact {EMAIL} or {PHONE}.\n",
                encoding="utf-8",
            )
            _, rules_out = await mcp.call_tool("consolidate_memory", {"action": "rules"})
            _assert_clean_outbound(rules_out, context=f"{profile}:rules")
            assert "[REDACTED:email]" in rules_out["rules_markdown"]

            # --- 13. action="lint" & action="reindex" (Markdown-first active) ---
            ms = MarkdownMemoryStore(memory_root_dir(tmp_path))
            ms.reindex_toc()
            _, lint_out = await mcp.call_tool("consolidate_memory", {"action": "lint"})
            _assert_clean_outbound(lint_out, context=f"{profile}:lint")
            _, reidx_out = await mcp.call_tool("consolidate_memory", {"action": "reindex"})
            _assert_clean_outbound(reidx_out, context=f"{profile}:reindex")
            assert reidx_out["ok"] is True

            # --- 14. Error & unknown-action payloads are ALSO redacted ---
            _, unk_out = await mcp.call_tool(
                "consolidate_memory",
                {"action": f"bogus {PHONE} {EMAIL} {SYNTH_API_KEY}"},
            )
            _assert_clean_outbound(unk_out, context=f"{profile}:unknown_action")
            assert unk_out["ok"] is False
            assert SYNTH_API_KEY.lower() not in unk_out["error"].lower()
            assert "[REDACTED:cn_mobile]" in unk_out["error"]
            assert "[REDACTED:email]" in unk_out["error"]
            assert "[REDACTED:openai_key]" in unk_out["error"]

            for bad_args in (
                {"action": "upsert_project_profile", "project_profile": {}},
                {"action": "correct_decision", "decision_id": dec_id},
                {"action": "promote_procedural"},
            ):
                _, err_out = await mcp.call_tool("consolidate_memory", bad_args)
                _assert_clean_outbound(err_out, context=f"{profile}:error:{bad_args['action']}")
                assert err_out["ok"] is False

        asyncio.run(_exercise())

        # Owner-side raw event in HubStore remains untouched & unredacted
        owner_raw = store.get_raw(PHONE_EMBEDDED_EV_ID)
        assert PHONE in owner_raw["content"]["text"]
        assert EMAIL in owner_raw["content"]["text"]
    finally:
        store.close()


@pytest.mark.parametrize("profile", ["compact", "curator"])
def test_consolidate_memory_agent_pause_and_local_only_boundary(
    tmp_path: Path, profile: str
) -> None:
    store = HubStore(tmp_path)
    try:
        _seed_event(
            store,
            title="Shareable canary",
            text=f"CANARY_SHAREABLE_W3N contact {EMAIL} {PHONE}",
            project="apollo",
            privacy_tier="shareable",
            source_id="w3n_pause_pub",
        )
        _seed_event(
            store,
            title="Private local_only secret",
            text="CANARY_LOCAL_ONLY_W3N_NEVER_VISIBLE",
            project="apollo-private",
            privacy_tier="local_only",
            source_id="w3n_pause_priv",
        )

        mcp = build_mcp_server(store, profile=profile)
        pause_file = tmp_path / PAUSE_SNAPSHOT_FILENAME

        async def _check() -> None:
            # Unpaused: local_only MUST never appear, shareable IS redacted
            _, q_live = await mcp.call_tool("consolidate_memory", {"action": "queue", "limit": 10})
            _assert_clean_outbound(q_live, context=f"{profile}:live_queue")
            assert "CANARY_LOCAL_ONLY_W3N_NEVER_VISIBLE" not in json.dumps(q_live)
            assert "CANARY_SHAREABLE_W3N" in json.dumps(q_live)

            # Paused: all read actions MUST fail closed with paused=True and zero canary leak
            pause_file.write_text('{"paused": true}', encoding="utf-8")
            for act in ("queue", "status", "lifecycle", "lint"):
                _, paused_res = await mcp.call_tool("consolidate_memory", {"action": act})
                assert paused_res.get("paused") is True, f"{profile}:{act} bypassed pause: {paused_res}"
                dumped = json.dumps(paused_res)
                assert "CANARY_SHAREABLE_W3N" not in dumped
                assert "CANARY_LOCAL_ONLY_W3N_NEVER_VISIBLE" not in dumped

            # Unpaused again: resumes normally with full redaction
            pause_file.unlink()
            _, st_resumed = await mcp.call_tool("consolidate_memory", {"action": "status"})
            assert st_resumed.get("paused") is not True
            _assert_clean_outbound(st_resumed, context=f"{profile}:resumed_status")

        asyncio.run(_check())
    finally:
        store.close()


def test_consolidate_memory_queue_limit_clamping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = HubStore(tmp_path)
    try:
        base_ts = now_ms() - 40 * 3_600_000
        # Seed 25 distinct pending episodes (separate projects guarantee 25 distinct episodes)
        for idx in range(25):
            _seed_event(
                store,
                title=f"Pending item {idx}",
                text=f"Payload #{idx} contact {EMAIL}",
                project=f"proj-{idx:02d}",
                t_start=base_ts + idx * 3_600_000,
                source_id=f"w3n_lim_{idx}",
            )

        observed_limits: list[int] = []
        orig_get_queue = store.get_curation_queue

        def _spy_get_queue(*args: Any, **kwargs: Any) -> dict[str, Any]:
            observed_limits.append(int(kwargs.get("limit", args[0] if args else -999)))
            return orig_get_queue(*args, **kwargs)

        monkeypatch.setattr(store, "get_curation_queue", _spy_get_queue)

        mcp = build_mcp_server(store, profile="compact")

        async def _exercise() -> None:
            _, high = await mcp.call_tool("consolidate_memory", {"action": "queue", "limit": 99999})
            assert observed_limits[-1] == 20
            assert high["total_pending"] == 25
            assert high["returned"] == 20
            assert high["remaining_pending"] == 5
            _assert_clean_outbound(high, context="limit:99999")

            _, neg = await mcp.call_tool("consolidate_memory", {"action": "queue", "limit": -5})
            assert observed_limits[-1] == 1
            assert neg["returned"] == 1
            _assert_clean_outbound(neg, context="limit:-5")

            _, zero = await mcp.call_tool("consolidate_memory", {"action": "queue", "limit": 0})
            assert observed_limits[-1] == 1
            assert zero["returned"] == 1
            _assert_clean_outbound(zero, context="limit:0")

            _, mid = await mcp.call_tool("consolidate_memory", {"action": "queue", "limit": 3})
            assert observed_limits[-1] == 3
            assert mid["returned"] == 3
            _assert_clean_outbound(mid, context="limit:3")

        asyncio.run(_exercise())
    finally:
        store.close()


def test_handle_consolidate_memory_has_single_unified_redaction_exit() -> None:
    """Structural guard: `_handle_consolidate_memory` itself must always exit through `redact_agent_payload`."""
    mcp_path = (
        Path(__file__).resolve().parent.parent
        / "packages"
        / "hub"
        / "src"
        / "context_hub"
        / "mcp_server.py"
    )
    tree = ast.parse(mcp_path.read_text(encoding="utf-8"))
    handlers = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_handle_consolidate_memory"
    ]
    assert len(handlers) == 1
    handler = handlers[0]

    # Collect direct return statements of `_handle_consolidate_memory` (excluding nested defs)
    direct_returns: list[ast.Return] = []

    def _collect_direct_returns(stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(stmt, ast.Return):
                direct_returns.append(stmt)
            for child in ast.iter_child_nodes(stmt):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                if isinstance(child, ast.Return):
                    direct_returns.append(child)

    _collect_direct_returns(handler.body)
    assert len(direct_returns) == 1, (
        f"Expected single unified redacted return in _handle_consolidate_memory, found {len(direct_returns)}"
    )
    ret_val = direct_returns[0].value
    assert isinstance(ret_val, ast.Call)
    assert isinstance(ret_val.func, ast.Name) and ret_val.func.id == "redact_agent_payload"
