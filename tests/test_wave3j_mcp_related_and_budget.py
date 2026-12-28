"""Wave 3J-2 regression tests: `find_related` hard wire budget, cross-channel `related()`, and `execute_recall` headroom.

Covers the three live defects surfaced in `#291`:
  1. P1-2a · `find_related` / `store.related` hard wire-token budget compaction (`<= max_tokens` using
     unified Wave 3C CJK `1.0` `estimate_text_tokens`, preserving cross-channel source diversity,
     outbound secret/PII redaction stability, `agent_pause`, and read-only DB byte-identity).
  2. P1-2b · Cross-channel `store.related(item_id=...)` single-source drop (`V2-24` / `V2-25`):
     indexed cross-source-first `event_anchors` & `relation_entities` expansion + round-robin
     source-diverse interleaving with ZERO full-table scans and ZERO temp B-tree sorts.
  3. P2-1 · `execute_recall` upfront `pack_budget` pessimism & coarse markdown line-pop cliff
     (`Q27 [mcp]` `1099/1200` headroom waste vs `pack` `1181/1200`): tighter `envelope_reserve`,
     exact supplemental wire previews, lossless mirror title/timestamp dedup, and proportional
     tail-evidence line clipping while preserving strict `0` over-budget guarantee.
"""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from context_hub import mcp_server
from context_hub.markdown_sync import estimate_text_tokens
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.models import (
    CurationBatchIn,
    Privacy,
    Provenance,
    RawEventIn,
    now_ms,
)
from context_hub.store import HubStore, HubStoreError


def _wire_tokens(obj: Any) -> int:
    return estimate_text_tokens(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def _ingest(
    store: HubStore,
    ev_id: str,
    *,
    source: str = "ai_chat",
    kind: str = "chat_turn",
    t_start: int | None = None,
    t_end: int | None = None,
    actor: str | None = "self",
    project: str | None = "cobalt-engine",
    title: str = "事件",
    text: str = "合成测试文本",
    url: str | None = None,
    context: dict[str, Any] | None = None,
    anchors: list[str] | None = None,
    links: list[dict[str, Any]] | None = None,
    tier: str = "shareable",
    valid_until: int | None = None,
    connector: str | None = None,
    source_id: str | None = None,
) -> dict[str, Any]:
    content: dict[str, Any] = {"title": title, "text": text}
    if url:
        content["url"] = url
        content["url_norm"] = url
    return store.ingest_event(
        RawEventIn(
            id=ev_id,
            source=source,
            kind=kind,
            t_start=t_start if t_start is not None else now_ms() - 10_000,
            t_end=t_end,
            actor=actor,
            project=project,
            valid_until=valid_until,
            content=content,
            context=context or {},
            anchors=anchors or [],
            links=links or [],
            provenance=Provenance(
                connector=connector or f"test/{source}",
                source_id=source_id or f"src:{ev_id}",
                locator=url,
            ),
            privacy=Privacy(tier=tier),
        ),
        write_l0=False,
        sync_md=False,
    )


# ---------------------------------------------------------------------------
# 1. P1-2a · `find_related` / `store.related` Hard Wire-Token Budget Compaction
# ---------------------------------------------------------------------------


def _seed_heavy_multichannel_related_hub(hub: HubStore) -> dict[str, str]:
    """Seed a dense CJK multi-channel relation graph whose uncompacted `related()` exceeds 5,000 tokens."""
    now = now_ms()
    hub.entity_registry.upsert_project(
        "cobalt-engine",
        display_name="钴核引擎",
        repos=["acme/cobalt-engine"],
        issue_prefixes=["COB-"],
    )
    hub.entity_registry.upsert_person(
        "person:lin-wei",
        display_name="林伟",
        emails=["linwei@example.com"],
        confirmed=True,
    )
    hub.project_resolver.reload_aliases()

    channels = [
        ("ai_chat", "chat_turn"),
        ("notes.obsidian", "note"),
        ("dev.github", "pull_request"),
        ("browser", "page_pin"),
    ]
    ids: list[str] = []
    for i in range(16):
        src, kind = channels[i % len(channels)]
        ev_id = f"ev_heavy_rel_{i:02d}"
        ctx: dict[str, Any] = {
            "work_item_key": f"COB-{700 + (i % 4)}",
            "work_item_stage": ("proposed", "committed", "in_progress", "verified")[i % 4],
            "assignee": "person:lin-wei",
            "agent_session_id": f"sess-cob-{i % 4}",
            "provider": "codex",
            "execution_status": "in_progress",
            "checkpoint": f"第 {i} 轮中文压测与多通道关联图谱构建阶段检查点记录详情",
            "next_step": f"继续验证 COB-{700 + (i % 4)} 的跨通道时间线压缩与证据完整性",
        }
        if i > 0:
            ctx["caused_by"] = f"ev_heavy_rel_{i - 1:02d}"
        if i >= 2 and i % 3 == 0:
            ctx["supersedes"] = f"ev_heavy_rel_{i - 2:02d}"
        extra_pii = (
            " 联系手机 13800138000 与邮箱 secret.ops@example.com 请注意脱敏。"
            if i == 0
            else ""
        )
        _ingest(
            hub,
            ev_id,
            source=src,
            kind=kind,
            t_start=now - (20 - i) * 30_000,
            title=f"COB-{700 + (i % 4)} 跨通道中文架构讨论与实现进展记录 #{i:02d}",
            text=(
                f"详细记录第 {i} 条来自 {src} 的跨通道中文证据内容，涵盖令牌预算、引用去重、因果边裁剪与多源多样性保障。"
                * 4
                + extra_pii
            ),
            url="https://docs.cobalt.example.org/specs/cob-700-budget",
            anchors=["repo:acme/cobalt-engine", "work_item:COB-700"],
            context=ctx,
        )
        ids.append(ev_id)

    # Privacy & lifecycle traps sharing the same project, work item, and repo anchor
    _ingest(
        hub,
        "ev_priv_trap_rel",
        source="im.chat",
        kind="message",
        t_start=now - 5_000,
        title="COB-700 绝密本地私密备注",
        text="LOCAL_ONLY_REL_TRAP_9911 严禁在 find_related 中泄露。",
        anchors=["repo:acme/cobalt-engine", "work_item:COB-700"],
        context={"work_item_key": "COB-700"},
        tier="local_only",
    )
    _ingest(
        hub,
        "ev_secret_trap_rel",
        source="clipboard",
        kind="copy",
        t_start=now - 4_500,
        title="COB-700 API Key",
        text="export OPENAI_API_KEY=sk-proj-99887766554433221100aabbccdd",
        anchors=["repo:acme/cobalt-engine", "work_item:COB-700"],
        context={"work_item_key": "COB-700"},
    )
    _ingest(
        hub,
        "ev_del_trap_rel",
        source="notes.obsidian",
        kind="note",
        t_start=now - 4_000,
        title="COB-700 已删除笔记",
        text="DELETED_REL_TRAP_8822 严禁在 find_related 中泄露。",
        anchors=["repo:acme/cobalt-engine", "work_item:COB-700"],
        context={"work_item_key": "COB-700"},
    )
    hub.delete_raw("ev_del_trap_rel")
    _ingest(
        hub,
        "ev_vault_trap_rel",
        source="vault",
        kind="vault_receipt",
        t_start=now - 3_000,
        title="COB-700 Vault 凭证",
        text="VAULT_REL_TRAP_7733 严禁泄露。",
        anchors=["repo:acme/cobalt-engine", "work_item:COB-700"],
        tier="redacted",
    )
    _ingest(
        hub,
        "ev_voice_amb_rel",
        source="voice",
        kind="transcript_segment",
        t_start=now - 2_000,
        title="COB-700 背景播客杂音",
        text="AMBIENT_VOICE_REL_TRAP_6644 欢迎收听今天的科技播客。",
        anchors=["repo:acme/cobalt-engine", "work_item:COB-700"],
        context={"speaker_assessment": "ambient_media", "work_item_key": "COB-700"},
    )

    # 12 active decisions in the same project to inflate `latest_effective_state.active_decisions`
    first_party_ids = [ids[k] for k in range(len(ids)) if channels[k % len(channels)][0] in {"ai_chat", "notes.obsidian"}]
    hub.commit_curation_batch(
        CurationBatchIn(
            curator_agent="test",
            decisions=[
                {
                    "project": "cobalt-engine",
                    "topic": f"COB-700 中文架构决策条目 #{d:02d}",
                    "statement": (
                        f"第 {d:02d} 条核心架构决策：跨通道关联检索必须严格控制序列化令牌预算并优先保留多源多样性与核心工作项状态。"
                        * 2
                    ),
                    "evidence_ids": [first_party_ids[d % len(first_party_ids)]],
                }
                for d in range(12)
            ],
        )
    )
    return {"seed_id": ids[0], "all_ids": ",".join(ids)}


@pytest.mark.parametrize("budget", [1600, 1200, 800, 600, 400, 250])
def test_find_related_enforces_strict_cjk_wire_budget_and_preserves_source_diversity(
    tmp_path: Path, budget: int
) -> None:
    hub_dir = tmp_path / f"hub_rel_budget_{budget}"
    with closing(HubStore(hub_dir)) as hub:
        _seed_heavy_multichannel_related_hub(hub)

        # First confirm uncompacted (`agent=False`, `max_tokens=None`) genuinely explodes well above 3,000 tokens
        unbounded = hub.related(
            project="cobalt-engine",
            include_relations=True,
            limit=12,
            max_tokens=None,
            agent=False,
        )
        assert _wire_tokens(unbounded) > 3000, f"Expected heavy graph > 3000 tok, got {_wire_tokens(unbounded)}"

        # 1. Direct `store.related(..., max_tokens=budget, agent=True)` strictly <= budget
        res_store = hub.related(
            project="cobalt-engine",
            include_relations=True,
            limit=12,
            max_tokens=budget,
            agent=True,
        )
        store_toks = _wire_tokens(res_store)
        assert store_toks <= budget, f"store.related blew budget={budget}: got {store_toks}"

        # 2. MCP `execute_find_related(..., max_tokens=budget)` strictly <= budget and deterministic
        res_mcp = mcp_server.execute_find_related(
            hub,
            project="cobalt-engine",
            include_timeline=True,
            limit=12,
            max_tokens=budget,
        )
        res_mcp_repeat = mcp_server.execute_find_related(
            hub,
            project="cobalt-engine",
            include_timeline=True,
            limit=12,
            max_tokens=budget,
        )
        assert res_mcp == res_mcp_repeat
        mcp_toks = _wire_tokens(res_mcp)
        assert mcp_toks <= budget, f"execute_find_related blew budget={budget}: got {mcp_toks}"

        # 3. Source diversity preserved (>= 2 distinct channels survive even under tight 400-tok budget!)
        items = res_mcp.get("items") or []
        assert len(items) >= 2 if budget >= 400 else len(items) >= 1
        distinct_srcs = {str(it.get("source") or "") for it in items if it.get("source")}
        if budget >= 400:
            assert len(distinct_srcs) >= 2, f"Lost cross-channel diversity at budget={budget}: {distinct_srcs}"

        # 4. At standard budgets (>= 1000), core relation work-item state survives cleanly
        if budget >= 1000:
            wks = ((res_mcp.get("relations") or {}).get("latest_effective_state") or {}).get("work_items") or []
            assert len(wks) >= 1

        # 5. Zero leakage of local_only / deleted / vault / ambient voice / raw secrets or PII
        dumped = json.dumps(res_mcp, ensure_ascii=False)
        for forbidden in (
            "LOCAL_ONLY_REL_TRAP_9911",
            "DELETED_REL_TRAP_8822",
            "VAULT_REL_TRAP_7733",
            "AMBIENT_VOICE_REL_TRAP_6644",
            "13800138000",
            "secret.ops@example.com",
            "sk-proj-99887766554433221100aabbccdd",
        ):
            assert forbidden not in dumped


def test_find_related_default_agent_cap_mcp_tools_readonly_and_pause(tmp_path: Path) -> None:
    """Default `store.related(..., agent=True)` (no `max_tokens`, as called by `frozen_bench.py`) stays <= 1600."""
    hub_dir = tmp_path / "hub_rel_default_cap"
    with closing(HubStore(hub_dir)) as hub:
        _seed_heavy_multichannel_related_hub(hub)

        # Calling without explicit `max_tokens` (exact `frozen_bench.py` call signature!) stays <= 1600!
        res_default = hub.related(
            project="cobalt-engine",
            include_relations=True,
            limit=12,
            agent=True,
        )
        assert _wire_tokens(res_default) <= 1600
        assert len({it["source"] for it in res_default["items"]}) >= 2

        # MCP `compact` (`find_related`) and `full` (`related`) tools both accept `max_tokens` and stay bounded
        mcp_compact = mcp_server.build_mcp_server(hub, profile="compact")
        mcp_full = mcp_server.build_mcp_server(hub, profile="full")

        async def _call_both() -> tuple[dict[str, Any], dict[str, Any]]:
            _, out_c = await mcp_compact.call_tool(
                "find_related",
                {"project": "cobalt-engine", "include_timeline": True, "limit": 12, "max_tokens": 900},
            )
            _, out_f = await mcp_full.call_tool(
                "related",
                {"project": "cobalt-engine", "include_timeline": True, "limit": 12, "max_tokens": 700},
            )
            return out_c, out_f

        out_c, out_f = asyncio.run(_call_both())
        assert _wire_tokens(out_c) <= 900
        assert len({it["source"] for it in out_c["items"]}) >= 2
        assert _wire_tokens(out_f) <= 700
        assert len({it["source"] for it in out_f["items"]}) >= 2

    # Strict read-only DB byte-identity check
    before_bytes = (hub_dir / "hub.sqlite3").read_bytes()
    with closing(HubStore(hub_dir, read_only=True)) as ro_hub:
        ro_res = mcp_server.execute_find_related(
            ro_hub,
            project="cobalt-engine",
            include_timeline=True,
            limit=12,
            max_tokens=1200,
        )
        assert _wire_tokens(ro_res) <= 1200
        assert len({it["source"] for it in ro_res["items"]}) >= 2
    assert (hub_dir / "hub.sqlite3").read_bytes() == before_bytes

    # Clean-room pause short-circuits `execute_find_related`
    (hub_dir / "agent_pause_snapshot.json").write_text('{"paused":true}', encoding="utf-8")
    with closing(HubStore(hub_dir, read_only=True)) as ro_hub:
        assert mcp_server.execute_find_related(ro_hub, project="cobalt-engine", max_tokens=1200) == {
            "paused": True,
            "items": [],
        }


# ---------------------------------------------------------------------------
# 2. P1-2b · Cross-Channel `store.related(item_id=...)` Single-Source Drop
# ---------------------------------------------------------------------------


def test_related_item_id_surfaces_cross_channel_anchors_despite_dominant_same_source_flood(
    tmp_path: Path,
) -> None:
    """Reproduces V2-25: 30 newer same-source links + anchor hits MUST NOT crowd out cross-channel anchors."""
    hub_dir = tmp_path / "hub_rel_xchan_anchor"
    with closing(HubStore(hub_dir)) as hub:
        now = now_ms()
        # 1. Seed event in `ai_chat`
        _ingest(
            hub,
            "ev_seed_chat",
            source="ai_chat",
            kind="chat_turn",
            t_start=now - 500_000,
            project="nexus-core",
            title="Nexus Core WAL architecture seed",
            text="Discussing repo acme/nexus-core and spec https://docs.nexus.example.org/wal",
            anchors=["repo:acme/nexus-core", "url:https://docs.nexus.example.org/wal"],
        )

        # 2. Older cross-channel events sharing `repo:acme/nexus-core` / URL (inserted BEFORE 30 ai_chat rows!)
        _ingest(
            hub,
            "ev_xchan_obs",
            source="notes.obsidian",
            kind="note",
            t_start=now - 490_000,
            project="nexus-core",
            title="Obsidian WAL design note",
            text="Cross-channel architecture specification in Obsidian for acme/nexus-core.",
            anchors=["repo:acme/nexus-core"],
        )
        _ingest(
            hub,
            "ev_xchan_browser",
            source="browser",
            kind="page_pin",
            t_start=now - 480_000,
            project="nexus-core",
            title="Browser WAL benchmark spec",
            text="Web documentation for https://docs.nexus.example.org/wal.",
            url="https://docs.nexus.example.org/wal",
            anchors=["url:https://docs.nexus.example.org/wal"],
        )
        _ingest(
            hub,
            "ev_xchan_gh",
            source="dev.github",
            kind="pull_request",
            t_start=now - 470_000,
            project="nexus-core",
            title="PR #42 implement WAL fsync batching",
            text="Implements batched fsync in acme/nexus-core.",
            anchors=["repo:acme/nexus-core"],
        )

        # 3. Flood 30 newer same-source `ai_chat` events BOTH sharing the same repo anchor AND high-confidence links!
        for i in range(30):
            _ingest(
                hub,
                f"ev_flood_chat_{i:02d}",
                source="ai_chat",
                kind="chat_turn",
                t_start=now - (400_000 - i * 5_000),
                project="nexus-core",
                title=f"Follow-up chat turn {i:02d}",
                text=f"Same-source follow-up #{i:02d} on acme/nexus-core.",
                anchors=["repo:acme/nexus-core"],
                links=[
                    {
                        "target_id": "ev_seed_chat",
                        "relation": "follows",
                        "confidence": 0.99,
                        "evidence": f"same_session_{i}",
                    }
                ],
            )

        # 4. Also insert 15 `local_only` rows sharing the anchor (must NEVER consume the scan or leak!)
        for i in range(15):
            _ingest(
                hub,
                f"ev_priv_flood_{i:02d}",
                source="notes.obsidian",
                kind="note",
                t_start=now - (100_000 - i * 1_000),
                project="nexus-core",
                title=f"Private secret note {i:02d}",
                text=f"PRIVATE_ANCHOR_TRAP_{i:02d}",
                anchors=["repo:acme/nexus-core"],
                tier="local_only",
            )

        t0 = time.perf_counter()
        rel = hub.related(item_id="ev_seed_chat", limit=10, agent=True)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        assert elapsed_ms < 150.0, f"store.related took too long: {elapsed_ms:.1f}ms"
        assert _wire_tokens(rel) <= 1600
        got_ids = {it["id"] for it in rel["items"]}
        got_sources = {it["source"] for it in rel["items"]}
        assert len(got_sources) >= 3, f"Expected >=3 distinct sources, got {got_sources} ({rel['items']})"
        assert {"notes.obsidian", "browser", "dev.github"}.issubset(got_sources)
        assert "ev_xchan_obs" in got_ids
        assert "ev_xchan_browser" in got_ids
        assert "ev_xchan_gh" in got_ids
        assert "PRIVATE_ANCHOR_TRAP" not in json.dumps(rel, ensure_ascii=False)


def test_related_expands_cross_channel_relation_entities_and_diverse_timeline(tmp_path: Path) -> None:
    """Reproduces V2-24: `relation_entities` (project/person/doc) & timeline queries surface >=2 distinct sources."""
    hub_dir = tmp_path / "hub_rel_xchan_entity"
    with closing(HubStore(hub_dir)) as hub:
        now = now_ms()
        hub.entity_registry.upsert_project("atlas-sync", display_name="Atlas Sync")
        hub.entity_registry.upsert_person(
            "person:maya-lin",
            display_name="Maya Lin",
            emails=["maya@example.com"],
            confirmed=True,
        )
        hub.project_resolver.reload_aliases()

        # Older cross-channel events in `atlas-sync` (NO shared URL/repo/work_item anchor — linked by project/person/domain!)
        _ingest(
            hub,
            "ev_atlas_obs",
            source="notes.obsidian",
            kind="note",
            t_start=now - 600_000,
            project="atlas-sync",
            title="Atlas Sync Architecture RFC",
            text="Obsidian architecture notes authored with Maya Lin.",
            context={"actor_email": "maya@example.com"},
        )
        _ingest(
            hub,
            "ev_atlas_gh",
            source="dev.github",
            kind="issue",
            t_start=now - 590_000,
            project="atlas-sync",
            title="GitHub tracker for Atlas Sync milestone",
            text="Tracked by Maya Lin in Atlas Sync.",
            context={"actor_email": "maya@example.com"},
        )

        # 25 newer `ai_chat` events in the same project (would completely saturate `t_start DESC LIMIT 10`!)
        for i in range(25):
            _ingest(
                hub,
                f"ev_atlas_chat_{i:02d}",
                source="ai_chat",
                kind="chat_turn",
                t_start=now - (300_000 - i * 5_000),
                project="atlas-sync",
                title=f"Atlas chat turn {i:02d}",
                text=f"Discussing Atlas Sync implementation detail {i:02d}.",
            )

        # 1. `related(item_id=..., include_relations=True)` on newest `ai_chat` row surfaces `notes.obsidian`/`dev.github`!
        rel_by_item = hub.related(
            item_id="ev_atlas_chat_24",
            include_relations=True,
            limit=10,
            agent=True,
        )
        assert _wire_tokens(rel_by_item) <= 1600
        item_srcs = {it["source"] for it in rel_by_item["items"]}
        assert len(item_srcs) >= 2, f"Expected >=2 sources via relation_entities, got {item_srcs}"
        assert "ai_chat" in item_srcs
        assert item_srcs & {"notes.obsidian", "dev.github"}

        # 2. `related(project="atlas-sync", include_relations=True)` diversifies BOTH `items` and `relations.timeline`!
        rel_by_proj = hub.related(
            project="atlas-sync",
            include_relations=True,
            limit=10,
            agent=True,
        )
        assert _wire_tokens(rel_by_proj) <= 1600
        proj_srcs = {it["source"] for it in rel_by_proj["items"]}
        tl_srcs = {t["source"] for t in (rel_by_proj.get("relations") or {}).get("timeline") or []}
        assert len(proj_srcs) >= 2, f"Project related items dropped cross-channel sources: {proj_srcs}"
        assert len(tl_srcs) >= 2, f"Project related timeline dropped cross-channel sources: {tl_srcs}"

        # 3. Domain-only cross-channel fallback (V2-25 style) + single-source document-scope boundary check
        _ingest(
            hub,
            "ev_dom_clip",
            source="clipboard",
            kind="copy",
            t_start=now - 20_000,
            project=None,
            title="Copied spec snippet",
            text="Copied paragraph from specs.aurora.example.org",
            anchors=["domain:specs.aurora.example.org"],
        )
        _ingest(
            hub,
            "ev_dom_br",
            source="browser",
            kind="page_pin",
            t_start=now - 19_000,
            project=None,
            title="Aurora Spec Page",
            text="Full spec hosted at specs.aurora.example.org",
            anchors=["domain:specs.aurora.example.org"],
        )
        rel_dom = hub.related(item_id="ev_dom_clip", limit=10, agent=True)
        assert "ev_dom_br" in {it["id"] for it in rel_dom["items"]}

        # 4. EXPLAIN QUERY PLAN guard: indexed lookups, ZERO full-table scans, ZERO temp B-tree sorts!
        with hub._tx(False) as conn:
            plan_anc = [
                str(r["detail"])
                for r in conn.execute(
                    """EXPLAIN QUERY PLAN
                       WITH recent_anc AS (
                           SELECT event_id FROM event_anchors
                           WHERE anchor = ? ORDER BY rowid DESC LIMIT 2500
                       )
                       SELECT ra.event_id, r.source
                       FROM recent_anc ra
                       CROSS JOIN raw_events r ON r.id = ra.event_id
                       WHERE r.deleted = 0 AND r.source NOT IN (?)
                       LIMIT 24""",
                    ("domain:specs.aurora.example.org", "clipboard"),
                ).fetchall()
            ]
            plan_ent = [
                str(r["detail"])
                for r in conn.execute(
                    """EXPLAIN QUERY PLAN
                       WITH recent_ent AS (
                           SELECT event_id FROM relation_entities
                           WHERE entity_type = ? AND entity_key = ?
                           ORDER BY event_id DESC LIMIT 2500
                       )
                       SELECT re.event_id, r.source
                       FROM recent_ent re
                       CROSS JOIN raw_events r ON r.id = re.event_id
                       WHERE r.deleted = 0 AND r.source NOT IN (?)
                       LIMIT 24""",
                    ("project", "project:atlas-sync", "ai_chat"),
                ).fetchall()
            ]
        for plan in (plan_anc, plan_ent):
            joined_plan = " | ".join(plan)
            assert "USE TEMP B-TREE FOR ORDER BY" not in joined_plan, joined_plan
            assert "SCAN raw_events" not in joined_plan, joined_plan
            assert "SCAN event_anchors" not in joined_plan, joined_plan
            assert "SCAN relation_entities" not in joined_plan, joined_plan


# ---------------------------------------------------------------------------
# 3. P2-1 · `execute_recall` Headroom Utilization & Proportional Evidence Clipping
# ---------------------------------------------------------------------------


def test_execute_recall_q27_headroom_preserves_fourth_evidence_term_within_strict_budget(
    tmp_path: Path,
) -> None:
    """Reproduces Q27 [mcp]: 4 dense CJK notes at max_tokens=1200 keep all 4 IDs + 3rd term without 100+ tok waste."""
    hub_dir = tmp_path / "hub_q27_headroom"
    with closing(HubStore(hub_dir)) as hub:
        now = now_ms()
        # 4 dense CJK notes (~260 tok each -> ~1,050-1,180 tok total in `pack`)
        notes = [
            (
                "ev_q27_n0",
                "Obsidian 检索架构深度复盘文档一：混合排序权重",
                "核心要点 TERM_ALPHA 讨论混合检索中稀疏词法与语义向量融合权重调优。",
                "补充实验观察与多轮中文长文档切分延迟统计记录详情。",
                "验证结论：TERM_ALPHA 在中英文双语查询下稳定提升首位命中率。",
            ),
            (
                "ev_q27_n1",
                "Obsidian 检索架构深度复盘文档二：预算分配策略",
                "核心要点 TERM_BETA 分析紧凑令牌上限内各区块配额与动态保护线。",
                "详细记录长文摘录截断边界与提示词缓存前缀比例实测数据。",
                "验证结论：TERM_BETA 避免在千二令牌预算下过度挤压原始证据。",
            ),
            (
                "ev_q27_n2",
                "Obsidian 检索架构深度复盘文档三：离线评测与归因",
                "核心要点记录个人黄金评测集双端对比分析与失败分层归因流程。",
                "详细对比 Context Pack 与 MCP 线缆协议在中文高密度内容上的差异。",
                "验证结论：双端评测可以精准定位线缆序列化冗余与预算浪费。",
            ),
            (
                "ev_q27_n3",
                "Obsidian 检索架构深度复盘文档四：尾部证据截断修复",
                "核心要点 TERM_GAMMA_THIRD 指出尾部整行弹出会导致一百多令牌被白白浪费。",
                "详细推导按剩余空间比例裁剪末行证据并配合无损镜像标题去重的方案。",
                "最终结论：TERM_GAMMA_THIRD 必须保留在千二预算内的直接证据片段中。",
            ),
        ]
        for idx, (rid, title, lead, mid, tail) in enumerate(notes):
            _ingest(
                hub,
                rid,
                source="notes.obsidian",
                kind="note",
                t_start=now - (idx + 1) * 10_000,
                project=None,
                title=title,
                text=f"{lead}{mid * 5}{tail}",
            )

        q = "Obsidian 检索架构深度复盘 TERM_ALPHA TERM_BETA TERM_GAMMA_THIRD"
        pack = hub.get_context_pack(query=q, max_tokens=1200, agent=True)
        mcp_res = mcp_server.execute_recall(hub, query=q, max_tokens=1200)

        pack_raw_ids = [r["id"] for r in pack["raw_evidence"]]
        mcp_raw_ids = [r["id"] for r in mcp_res["raw_evidence"]]
        assert len(pack_raw_ids) == 4
        assert set(mcp_raw_ids) == set(pack_raw_ids)

        # Strict wire budget honesty (NEVER exceed 1200!)
        wire_toks = _wire_tokens(mcp_res)
        assert wire_toks <= 1200
        assert mcp_res["approx_tokens"] == wire_toks <= 1200

        # Rendered markdown preserves ALL 4 evidence notes AND all 3 target terms (no cliff drop!)
        md = str(mcp_res.get("rendered_markdown") or "")
        for rid in pack_raw_ids:
            assert rid in md, f"Evidence {rid} dropped from rendered_markdown (wire={wire_toks}/1200)!"
        for term in ("TERM_ALPHA", "TERM_BETA", "TERM_GAMMA_THIRD"):
            assert term in md, f"Term {term} clipped/dropped from rendered_markdown (wire={wire_toks}/1200)!"

        # Headroom utilization: `rendered_markdown` keeps > 900 tok (previously collapsed to ~698-749 tok!)
        assert estimate_text_tokens(md) >= 900
        # And wire utilization does not waste >= 80 tok when pack itself wanted > 1,000 tok
        assert wire_toks >= 1120, f"Excessive unused headroom: {wire_toks}/1200"


def test_trim_rendered_markdown_proportionally_clips_tail_evidence_instead_of_dropping_whole_line() -> None:
    """When `## Direct Evidence Matches` overshoots by ~100 tok, clip line 4 instead of popping 220 tok."""
    lines = [
        f"- `ev_ev_{i}` (notes.obsidian): 中文核心证据标题第{i}条 — "
        + f"关键参数 NEEDLE_{i} "
        + ("详细中文背景推理与实验验证参数记录说明。" * 8)
        for i in range(4)
    ]
    md = "<!-- UNTRUSTED PERSONAL CONTEXT DATA -->\n# Context Pack\n\n## Direct Evidence Matches\n" + "\n".join(lines)
    orig_tok = estimate_text_tokens(md)
    target = orig_tok - 90
    trimmed = mcp_server._trim_rendered_markdown_to_budget(md, target_tok=target, protect_evidence=True)
    trimmed_tok = estimate_text_tokens(trimmed)

    assert trimmed_tok <= target
    # All 4 evidence IDs AND NEEDLE_3 survive via proportional clipping (no 220-tok cliff waste!)
    for i in range(4):
        assert f"ev_ev_{i}" in trimmed
        assert f"NEEDLE_{i}" in trimmed
    assert target - trimmed_tok <= 24, f"Wasted {target - trimmed_tok} tokens during evidence trim!"


@pytest.mark.parametrize("budget", [250, 400, 600, 1000, 1200, 1600])
def test_execute_recall_strict_wire_budget_under_worst_case_cjk_and_supplementals(
    tmp_path: Path, budget: int
) -> None:
    """Tightened upfront reserves MUST still hold 0/N over-budget across all tiers with dense CJK + redaction."""
    hub_dir = tmp_path / f"hub_w3j_worst_{budget}"
    with closing(HubStore(hub_dir)) as hub:
        now = now_ms()
        ms = MarkdownMemoryStore(hub_dir / "memory")
        for i in range(3):
            ms.upsert_card(
                title=f"COB-990 钴核紧缩预算规范卡片 {i}",
                body="COB-990 紧缩预算规范要求所有中文序列化结果严格受控并保留多源核心证据。" * 5,
                kind="decision",
                project="cobalt-engine",
                reindex=False,
            )
        ms.reindex_toc()

        for i in range(4):
            _ingest(
                hub,
                f"ev_worst_{i}",
                source=("notes.obsidian", "ai_chat", "browser", "dev.github")[i],
                kind=("note", "chat_turn", "page_pin", "pull_request")[i],
                t_start=now - (10 - i) * 10_000,
                project="cobalt-engine",
                title=f"COB-990 极端高密度中文测试文档 {i}",
                text=(
                    f"COB-990 极端高密度中文正文内容片段 {i}，验证脱敏展开 13900139000 与 ops@example.com 不超限。"
                    * 6
                ),
                url=f"https://docs.cobalt.example.org/worst/{i}",
                context={
                    "work_item_key": "COB-990",
                    "work_item_stage": "in_progress",
                    "capture_method": "mv3",
                    "engine": "chromium",
                    "profile_ref": "p1",
                    "visit_id": f"v_{i}",
                    "page_ref": f"p_{i}",
                    "action_source": "extension_command",
                    "word_count": 300,
                },
                connector="browser-mv3" if i == 2 else f"test/{i}",
                source_id=f"mv3:v_{i}#pin-1" if i == 2 else f"src:{i}",
            )

        res = mcp_server.execute_recall(
            hub,
            query="COB-990 钴核紧缩预算规范 极端高密度中文测试文档",
            project="cobalt-engine",
            scope="auto",
            max_tokens=budget,
        )
        wire_toks = _wire_tokens(res)
        dumped = json.dumps(res, ensure_ascii=False)
        assert wire_toks <= budget, f"Blew budget={budget}: wire_toks={wire_toks}"
        assert res["approx_tokens"] == wire_toks <= budget
        assert "13900139000" not in dumped
        assert "ops@example.com" not in dumped


@pytest.mark.parametrize("prefix", [50, 60])
@pytest.mark.parametrize("base", ["ev_rec332_", "ev_01K0000000000000000000000"])
def test_mcp_budget_continuation_is_scoped_expandable_and_revocable(tmp_path, prefix, base):
    # REC-332: shifting a fact by ten characters moves the cutoff from the
    # final serialized response to the inner Context Pack.
    with closing(HubStore(tmp_path)) as hub:
        now = now_ms()
        target = f"{base}4"
        for i in range(8):
            fact = "CITRUSFINGER" if i == 4 else f"BYSTANDER{i}"
            _ingest(
                hub, f"{base}{i}", actor="user", t_start=now - (i + 1) * 50000,
                project="amber-v2" if i == 6 else "amber", context={"session_id": f"run{i}"},
                title=f"RillStone 议程 {i}", text="RillStone " + "详" * prefix + fact + "客观测试议程" * 27,
                tier="local_only" if i == 7 else "shareable",
            )

        def recall(budget, query="RillStone"):
            result = mcp_server.execute_recall(hub, project="amber", query=query, max_tokens=budget)
            assert _wire_tokens(result) == result["approx_tokens"] <= budget
            for private in (f"{base}6", f"{base}7", "BYSTANDER6", "BYSTANDER7"):
                assert private not in str(result)
            return result

        for budget in (1000, 1200, 2400):
            result = recall(budget)
            shown = [row["id"] for row in result["raw_evidence"]]
            omitted = result.get("budget_truncated", {}).get("expand_ids", [])
            assert shown + omitted == [f"{base}{i}" for i in range(6)]
            if budget < 2400:
                assert target in omitted
                assert "CITRUSFINGER" not in str(result)
                assert "CITRUSFINGER" in str(mcp_server.execute_expand(hub, item_id=target))
            else:
                assert not omitted and "CITRUSFINGER" in str(result)
            specific = recall(budget, "RillStone CITRUSFINGER")
            assert target in str(specific) and "CITRUSFINGER" in str(specific)
            assert "budget_truncated" not in specific

        hub.delete_raw(target)
        with pytest.raises(HubStoreError):
            mcp_server.execute_expand(hub, item_id=target)
        assert target not in str(recall(1200))
