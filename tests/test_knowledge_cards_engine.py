"""Backend engine & API tests for Human-Facing Multi-Context Knowledge Cards (`REC-207` / `REC-208`)."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub.knowledge_cards import KnowledgeCardStore
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore


def _ev(
    *,
    source: str,
    connector: str,
    source_id: str,
    kind: str,
    t_start: int,
    t_end: int | None = None,
    actor: str = "self",
    project: str | None = None,
    title: str = "",
    body_text: str = "",
    context: dict | None = None,
    tier: str = "shareable",
) -> RawEventIn:
    return RawEventIn(
        source=source,
        kind=kind,
        t_start=t_start,
        t_end=t_end if t_end is not None else t_start,
        actor=actor,
        project=project,
        content={"title": title, "text": body_text},
        context=context or {},
        provenance=Provenance(connector=connector, source_id=source_id),
        privacy=Privacy(tier=tier),  # type: ignore[arg-type]
    )


def _ingest_multi_context_fixture(store: HubStore, *, base_ts: int) -> dict[str, str]:
    """Ingest realistic multi-source contexts (AI chat + voice + browser + noise) into `HubStore`."""
    # Episode 1 (old, 120 min ago, project='alpha-core'): AI chat + voice discussing memory architecture
    e1 = store.ingest_event(
        _ev(
            source="ai_chat",
            connector="claude_code",
            source_id="kc_e1_1",
            kind="turn",
            t_start=base_ts - 125 * 60_000,
            t_end=base_ts - 125 * 60_000,
            actor="self",
            project="alpha-core",
            title="面向人的知识图卡讨论",
            body_text="痛点：为什么每次和 AI 聊完一大坨文字拍脸上，结束后根本记不住核心重点？",
            context={"session_id": "sess_alpha_1", "provider": "claude", "turn_index": 1, "role": "user"},
        )
    )
    store.ingest_event(
        _ev(
            source="voice",
            connector="watch_audio",
            source_id="kc_e1_2",
            kind="transcript",
            t_start=base_ts - 122 * 60_000,
            t_end=base_ts - 120 * 60_000,
            actor="self",
            project="alpha-core",
            title="手表录音复盘",
            body_text="核心结论：把知识做成独立的纯矢量重点图卡，先勾选去噪再归档成独立 Markdown 文件。顺便备选讨论了手动写脚本先不做。",
        )
    )
    # Pseudo-self noise inside the same window must be ignored cleanly
    store.ingest_event(
        _ev(
            source="ai_chat",
            connector="claude_code",
            source_id="kc_e1_noise",
            kind="turn",
            t_start=base_ts - 121 * 60_000,
            t_end=base_ts - 121 * 60_000,
            actor="self",
            project="alpha-core",
            title="system",
            body_text="<system-reminder>internal runtime instruction</system-reminder>",
            context={"session_id": "sess_alpha_1", "provider": "claude", "turn_index": 2, "role": "user"},
        )
    )

    # Episode 2 (30 min ago, same project='alpha-core'): revises Episode 1 with 1-Hop ego view instead of whiteboard
    e2 = store.ingest_event(
        _ev(
            source="ai_chat",
            connector="codex",
            source_id="kc_e2_1",
            kind="turn",
            t_start=base_ts - 35 * 60_000,
            t_end=base_ts - 35 * 60_000,
            actor="self",
            project="alpha-core",
            title="知识图卡白板性能修正",
            body_text="问题：担心做无限白板在节点多的时候会有前端性能卡顿问题？",
            context={"session_id": "sess_alpha_2", "provider": "codex", "turn_index": 1, "role": "user"},
        )
    )
    store.ingest_event(
        _ev(
            source="browser",
            connector="mv3",
            source_id="kc_e2_2",
            kind="article",
            t_start=base_ts - 32 * 60_000,
            t_end=base_ts - 30 * 60_000,
            actor="self",
            project="alpha-core",
            title="矢量信息图与 1-Hop 焦点图方案",
            body_text="最终结论：放弃重型白板，改为纯 SVG 贝塞尔思维脉络图加 1-Hop 焦点演化图，保证知识图卡恒定毫秒级渲染。",
        )
    )

    # Episode 3 (28 min ago, different project='beta-design'): weak cross-topic resonance sharing 矢量/可视化/图卡
    e3 = store.ingest_event(
        _ev(
            source="browser",
            connector="mv3",
            source_id="kc_e3_1",
            kind="article",
            t_start=base_ts - 29 * 60_000,
            t_end=base_ts - 28 * 60_000,
            actor="self",
            project="beta-design",
            title="单屏可视化评审台笔记",
            body_text="洞察：单屏可视化快捷键评审台与纯矢量信息图在低认知负荷排版上高度一致，适合快速勾选核验。",
        )
    )
    store.ingest_event(
        _ev(
            source="clipboard",
            connector="clipcontext",
            source_id="kc_e3_2",
            kind="clip",
            t_start=base_ts - 28 * 60_000,
            t_end=base_ts - 28 * 60_000,
            actor="self",
            project="beta-design",
            title="排版摘录",
            body_text="原则：每屏只保留一个核心视觉图表与清晰的勾选确认流。",
        )
    )

    # Episode 4 (active: 3 min ago — MUST be skipped by 20m idle scan, caught by nightly fallback)
    e4 = store.ingest_event(
        _ev(
            source="ai_chat",
            connector="claude_code",
            source_id="kc_e4_1",
            kind="turn",
            t_start=base_ts - 4 * 60_000,
            t_end=base_ts - 3 * 60_000,
            actor="self",
            project="gamma-active",
            title="刚刚开始的活跃讨论",
            body_text="正在讨论一个新的活跃议题，还没聊完，先不要提前打断收口。",
            context={"session_id": "sess_gamma_active", "provider": "claude", "turn_index": 1, "role": "user"},
        )
    )
    store.ingest_event(
        _ev(
            source="ai_chat",
            connector="claude_code",
            source_id="kc_e4_2",
            kind="turn",
            t_start=base_ts - 3 * 60_000,
            t_end=base_ts - 3 * 60_000,
            actor="assistant",
            project="gamma-active",
            title="活跃回复",
            body_text="结论：先收集需求边界，等静默 20 分钟或每晚兜底再整理成知识图卡。",
            context={"session_id": "sess_gamma_active", "provider": "claude", "turn_index": 2, "role": "assistant"},
        )
    )

    return {
        "ep1": str(e1["episode_id"]),
        "ep2": str(e2["episode_id"]),
        "ep3": str(e3["episode_id"]),
        "ep4": str(e4["episode_id"]),
    }


def test_knowledge_idle_and_nightly_scan_and_incremental_checkbox_preservation(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_kc"
    store = HubStore(hub_dir)
    base_ts = now_ms()
    eps = _ingest_multi_context_fixture(store, base_ts=base_ts)

    kstore = KnowledgeCardStore(hub_dir, hub_store=store)

    # 1. 20m idle scan drafts ep1/ep2/ep3 (all >= 28m idle) and skips ep4 (3m ago active!)
    idle_res = kstore.scan_closed_contexts(trigger_reason="idle_timeout", now_ts_ms=base_ts)
    assert idle_res["ok"] is True
    assert len(idle_res["created"]) == 3
    assert idle_res["skipped_active"] >= 1

    # Confirm ep4 was NOT drafted yet
    search_drafts = kstore.search_cards(status="draft")
    assert search_drafts["draft_count"] == 3
    ep_ids_drafted = {kstore.get_card(it["id"])["episode_id"] for it in search_drafts["items"]}
    assert eps["ep4"] not in ep_ids_drafted
    assert {eps["ep1"], eps["ep2"], eps["ep3"]}.issubset(ep_ids_drafted)

    # 2. Customize checkbox state & note on ep1 card, then add a new turn to ep1 -> incremental refresh preserves checkboxes!
    c1_id = next(it["id"] for it in search_drafts["items"] if kstore.get_card(it["id"])["episode_id"] == eps["ep1"])
    c1 = kstore.get_card(c1_id)
    assert c1 is not None
    assert len(c1["items"]) >= 2
    assert "ai_chat" in c1["sources"] and "voice" in c1["sources"]
    # Pseudo-self runtime instruction MUST be filtered out
    assert all("system-reminder" not in it["title"] for it in c1["items"])

    dismissed_id = c1["items"][-1]["id"]
    kept_id = c1["items"][0]["id"]
    kstore.update_card_items(
        c1_id,
        item_states={kept_id: "accepted", dismissed_id: "dismissed"},
        item_notes={kept_id: "这条非常关键"},
        user_note="我的个人复盘批注",
    )

    # Simulate user continuing the same episode later (within 30m window of ep1)
    store.ingest_event(
        _ev(
            source="voice",
            connector="watch_audio",
            source_id="kc_e1_cont",
            kind="transcript",
            t_start=base_ts - 115 * 60_000,
            t_end=base_ts - 115 * 60_000,
            actor="self",
            project="alpha-core",
            title="补充想法",
            body_text="补充结论：导出的图片要支持高分屏清晰阅读，方便随时翻看。",
        )
    )
    refreshed = kstore.generate_card_for_source(episode_id=eps["ep1"], trigger_reason="idle_timeout")
    assert refreshed["ok"] is True and refreshed["was_existing"] is True
    c1_after = refreshed["card"]
    items_by_id = {it["id"]: it for it in c1_after["items"]}
    assert items_by_id[kept_id]["state"] == "accepted"
    assert items_by_id[kept_id]["user_note"] == "这条非常关键"
    assert items_by_id[dismissed_id]["state"] == "dismissed"
    assert c1_after["user_note"] == "我的个人复盘批注"

    # 3. Nightly fallback scan catches ep4 even while recent
    nightly_res = kstore.scan_closed_contexts(trigger_reason="nightly", now_ts_ms=base_ts)
    assert nightly_res["ok"] is True
    assert len(nightly_res["created"]) == 1
    assert kstore.search_cards(status="draft")["draft_count"] == 4


def test_knowledge_archive_noise_isolation_markdown_git_and_strong_weak_links(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_kc_arch"
    store = HubStore(hub_dir)
    base_ts = now_ms()
    eps = _ingest_multi_context_fixture(store, base_ts=base_ts)
    client = TestClient(create_workbench_app(hub_dir))

    # Generate all 3 closed cards via API (deterministic mode for fast isolated test)
    r1 = client.post("/api/v1/knowledge/generate", json={"episode_id": eps["ep1"], "use_runner": False})
    r2 = client.post("/api/v1/knowledge/generate", json={"episode_id": eps["ep2"], "use_runner": False})
    r3 = client.post("/api/v1/knowledge/generate", json={"episode_id": eps["ep3"], "use_runner": False})
    assert r1.status_code == 200 and r2.status_code == 200 and r3.status_code == 200

    c1 = r1.json()["card"]
    c2 = r2.json()["card"]
    c3 = r3.json()["card"]

    # Pick explicit accepted vs dismissed items on c1 (add a synthetic unique noise token on the dismissed item)
    acc_item = c1["items"][0]
    dis_item = c1["items"][-1]
    assert acc_item["id"] != dis_item["id"]
    client.post(
        f"/api/v1/knowledge/cards/{c1['id']}/items",
        json={"item_titles": {dis_item["id"]: "独一无二噪音标记XYZ999绝不能入库"}},
    )

    # Archive c1 WITHOUT sync_to_ai -> must NOT touch hub.sqlite3 memories/decisions
    arch1 = client.post(
        f"/api/v1/knowledge/cards/{c1['id']}/archive",
        json={
            "accepted_item_ids": [acc_item["id"]],
            "dismissed_item_ids": [dis_item["id"]],
            "user_note": "首版确认沉淀",
            "sync_to_ai": False,
        },
    )
    assert arch1.status_code == 200
    a1_data = arch1.json()
    assert a1_data["markdown"]["written"] is True
    assert a1_data["synced_artifact_ids"] == []

    # Verify hub.sqlite3 remained clean (For 人 != For AI by default!)
    assert store.list_decisions() == []
    assert store.list_memories() == []

    # Verify independent Markdown file exists, excludes dismissed noise, and has Git commit
    md_path = Path(a1_data["markdown"]["absolute_path"])
    assert md_path.is_file()
    md_text = md_path.read_text(encoding="utf-8")
    assert "独一无二噪音标记XYZ999绝不能入库" not in md_text
    assert acc_item["title"] in md_text
    assert "首版确认沉淀" in md_text

    git_log = subprocess.run(
        ["git", "log", "--oneline"],
        cwd=str(hub_dir / "knowledge"),
        capture_output=True,
        text=True,
        check=True,
    )
    assert "archive(knowledge):" in git_log.stdout

    # Verify Search Back NEVER matches dismissed item text!
    s_noise = client.get("/api/v1/knowledge/search", params={"q": "XYZ999", "status": "archived"})
    assert s_noise.status_code == 200
    assert s_noise.json()["total"] == 0

    # Verify Obsidian external-edit conflict protection (`base_sha256`)
    generated_sha = hashlib.sha256(md_path.read_bytes()).hexdigest()
    edited = md_text + "\n## 我在 Obsidian 手动补充的一段感悟\n"
    md_path.write_text(edited, encoding="utf-8")
    archive_url = f"/api/v1/knowledge/cards/{c1['id']}/archive"
    choices = {"accepted_item_ids": [acc_item["id"]], "dismissed_item_ids": [dis_item["id"]]}
    for _ in range(3):
        rearch = client.post(archive_url, json=choices)
        assert rearch.status_code == 200
        result = rearch.json()
        assert result["markdown"]["conflict_preserved"] and not result["markdown"]["written"]
        assert not result["markdown"]["git_committed"]
        assert result["card"]["markdown_conflict"]
        assert result["card"]["markdown_sha256"] == generated_sha
        assert md_path.read_text(encoding="utf-8") == edited

    # A previous release could already have adopted the edited digest on conflict.
    with KnowledgeCardStore(hub_dir)._tx(True) as conn:
        conn.execute(
            "UPDATE knowledge_cards SET markdown_sha256=? WHERE id=?",
            (hashlib.sha256(md_path.read_bytes()).hexdigest(), c1["id"]),
        )
    assert client.post(archive_url, json=choices).json()["markdown"]["conflict_preserved"]
    assert md_path.read_text(encoding="utf-8") == edited
    resolved = client.post(archive_url, json={**choices, "force_overwrite_md": True}).json()
    assert resolved["markdown"]["written"] and not resolved["card"]["markdown_conflict"]
    assert resolved["card"]["markdown_sha256"] == hashlib.sha256(md_path.read_bytes()).hexdigest()
    assert client.post(archive_url, json=choices).json()["markdown"]["written"]

    # Archive c2 WITH sync_to_ai=True -> creates strong link (revises c1) AND promotes decision to hub.sqlite3
    arch2 = client.post(
        f"/api/v1/knowledge/cards/{c2['id']}/archive",
        json={
            "accepted_item_ids": [it["id"] for it in c2["items"]],
            "sync_to_ai": True,
        },
    )
    assert arch2.status_code == 200
    a2_data = arch2.json()
    assert len(a2_data["synced_artifact_ids"]) == 1
    assert len(store.list_decisions(project="alpha-core")) == 1

    # Archive c3 (beta-design) -> creates cross-topic weak link with c2
    arch3 = client.post(
        f"/api/v1/knowledge/cards/{c3['id']}/archive",
        json={"accepted_item_ids": [it["id"] for it in c3["items"]]},
    )
    assert arch3.status_code == 200

    # Verify c2 bounded 1-Hop Ego API has strong link to c1 with revision & before/after summaries
    ego2 = client.get(f"/api/v1/knowledge/cards/{c2['id']}/ego")
    assert ego2.status_code == 200
    ego_json = ego2.json()
    assert ego_json["total_nodes"] <= 9
    strong_peers = {lk["peer_card_id"]: lk for lk in ego_json["strong"]}
    assert c1["id"] in strong_peers
    assert strong_peers[c1["id"]]["relation"] == "revises"
    assert strong_peers[c1["id"]]["before_summary"]
    assert strong_peers[c1["id"]]["after_summary"]

    # Search Back by keyword + strength filter
    sb_strong = client.get("/api/v1/knowledge/search", params={"q": "白板", "status": "archived", "strength": "strong"})
    assert sb_strong.status_code == 200
    assert any(it["id"] == c2["id"] for it in sb_strong.json()["items"])

    # On-demand raw evidence lookup
    ev_res = client.get(f"/api/v1/knowledge/cards/{c1['id']}/evidence/{acc_item['id']}")
    assert ev_res.status_code == 200
    assert len(ev_res.json()["records"]) >= 1

    # Security guard: external origin and browser extension MUST be blocked on /api/v1/knowledge/*
    assert client.get("/api/v1/knowledge/status", headers={"Origin": "https://evil.com"}).status_code == 403
    assert (
        client.get(
            "/api/v1/knowledge/search",
            headers={"Origin": "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        ).status_code
        == 403
    )
    # Loopback works cleanly
    assert client.get("/api/v1/knowledge/status", headers={"Origin": "http://127.0.0.1:8765"}).status_code == 200


def test_knowledge_real_data_hygiene_strips_prefixes_blocks_tool_links_and_drops_thin_tabs(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_kc_hygiene"
    store = HubStore(hub_dir)
    base_ts = now_ms()

    # Episode A: prefixed ai_chat with low-signal acks, lead-in colon, substantive conclusion, and unrelated thin browser tab
    ea = store.ingest_event(
        _ev(
            source="ai_chat",
            connector="antigravity",
            source_id="hyg_a1",
            kind="turn",
            t_start=base_ts - 90 * 60_000,
            actor="self",
            project="proj-a",
            title="[antigravity] 听起来是还不错的嘞",
            body_text="[antigravity] 听起来是还不错的嘞\n[antigravity] 好的 请你改动\nhttps://example.invalid/raw",
            context={"session_id": "sess_hyg_a", "provider": "antigravity", "turn_index": 1, "role": "user"},
        )
    )
    store.ingest_event(
        _ev(
            source="ai_chat",
            connector="antigravity",
            source_id="hyg_a2",
            kind="turn",
            t_start=base_ts - 89 * 60_000,
            actor="assistant",
            project="proj-a",
            title="[antigravity] SQLite WAL 架构总结",
            body_text=(
                "[antigravity] 以下是本次排查的核心发现：\n"
                "[antigravity] 核心结论：把索引扫描从全表改为前缀覆盖查询，可将读取延迟从数秒降到十毫秒以内。"
            ),
            context={"session_id": "sess_hyg_a", "provider": "antigravity", "turn_index": 2, "role": "assistant"},
        )
    )
    # Unrelated thin browser tab opened during the same window must not pollute the knowledge card
    store.ingest_event(
        _ev(
            source="browser",
            connector="mv3",
            source_id="hyg_a3_tab",
            kind="visit",
            t_start=base_ts - 88 * 60_000,
            actor="self",
            project="proj-a",
            title="随机休闲视频推荐页",
            body_text="随机休闲视频推荐页",
        )
    )

    # Episode B: completely unrelated topic in another project that ALSO carries [antigravity] prefix
    eb = store.ingest_event(
        _ev(
            source="ai_chat",
            connector="antigravity",
            source_id="hyg_b1",
            kind="turn",
            t_start=base_ts - 40 * 60_000,
            actor="self",
            project="proj-b",
            title="[antigravity] 手冲咖啡研磨参数笔记",
            body_text=(
                "[antigravity] 核心结论：浅烘埃塞豆采用九十二度水温配合中细研磨，能显著提升柑橘风味与甜感。"
            ),
            context={"session_id": "sess_hyg_b", "provider": "antigravity", "turn_index": 1, "role": "user"},
        )
    )

    kstore = KnowledgeCardStore(hub_dir, hub_store=store)
    ra = kstore.generate_card_for_source(episode_id=str(ea["episode_id"]), trigger_reason="manual")
    rb = kstore.generate_card_for_source(episode_id=str(eb["episode_id"]), trigger_reason="manual")
    assert ra["ok"] is True and rb["ok"] is True

    ca = ra["card"]
    cb = rb["card"]

    # 1. No [antigravity] prefix leaks in titles, conclusions, or items
    assert "[antigravity]" not in ca["title"].lower()
    assert "[antigravity]" not in ca["conclusion"].lower()
    assert all("[antigravity]" not in it["title"].lower() for it in ca["items"])
    # 2. Low-signal ack title was replaced by substantive conclusion & no trailing colon on conclusion
    assert "听起来" not in ca["title"]
    assert not ca["conclusion"].endswith(("：", ":"))
    assert "覆盖查询" in ca["conclusion"]
    # 3. Unrelated thin browser tab was excluded
    assert all("休闲视频" not in it["title"] for it in ca["items"])
    assert "browser" not in ca["sources"]
    # 4. Tool/provider names never enter entities or cause fake cross-card links!
    assert "antigravity" not in [e.casefold() for e in ca["entities"]]
    assert "antigravity" not in [e.casefold() for e in cb["entities"]]

    kstore.archive_card(ca["id"], accepted_item_ids=[it["id"] for it in ca["items"]])
    kstore.archive_card(cb["id"], accepted_item_ids=[it["id"] for it in cb["items"]])
    cb_after = kstore.get_card(cb["id"])
    assert cb_after is not None
    assert cb_after["links"] == [], f"Unrelated cards must not link via tool/provider name: {cb_after['links']}"


def test_knowledge_blocks_automated_schedules_isolates_long_browser_tabs_and_falls_back_cli(
    tmp_path: Path,
    monkeypatch,
    connect_test_agents,
) -> None:
    import context_hub.knowledge_cards as kc_mod

    hub_dir = tmp_path / "hub_kc_gate"
    store = HubStore(hub_dir)
    connect_test_agents(store.data_dir, "claude_code", "antigravity")
    base_ts = now_ms()

    # 1. Automated schedule & unattended patrol episodes MUST be rejected automatically
    ebot1 = store.ingest_event(
        _ev(
            source="ai_chat",
            connector="claude_code",
            source_id="bot_1",
            kind="turn",
            t_start=base_ts - 90 * 60_000,
            actor="self",
            project="agent-dev",
            title="[hub:m59 from schedule] [⏰ schedule agent-dev-stops] Stops audit",
            body_text="[hub:m59 from schedule] [⏰ schedule agent-dev-stops] Stops audit of background workers.",
            context={"session_id": "sess_bot_1", "provider": "claude", "turn_index": 1, "role": "user"},
        )
    )
    store.ingest_event(
        _ev(
            source="ai_chat",
            connector="claude_code",
            source_id="bot_1_r",
            kind="turn",
            t_start=base_ts - 89 * 60_000,
            actor="assistant",
            project="agent-dev",
            title="audit reply",
            body_text="Completed routine scheduled audit check with zero pending items.",
            context={"session_id": "sess_bot_1", "provider": "claude", "turn_index": 2, "role": "assistant"},
        )
    )

    ebot2 = store.ingest_event(
        _ev(
            source="ai_chat",
            connector="antigravity",
            source_id="bot_2",
            kind="turn",
            t_start=base_ts - 80 * 60_000,
            actor="self",
            project="automation",
            title="Execute one lightweight unattended daily patrol check",
            body_text="Execute one lightweight unattended daily patrol check and close browser tabs.",
            context={"session_id": "sess_bot_2", "provider": "antigravity", "turn_index": 1, "role": "user"},
        )
    )
    store.ingest_event(
        _ev(
            source="ai_chat",
            connector="antigravity",
            source_id="bot_2_r",
            kind="turn",
            t_start=base_ts - 79 * 60_000,
            actor="assistant",
            project="automation",
            title="done",
            body_text="Patrol finished and closed browser space.",
            context={"session_id": "sess_bot_2", "provider": "antigravity", "turn_index": 2, "role": "assistant"},
        )
    )

    # 2. Real human architecture discussion PLUS a long (>150 chars) unrelated social/news browser tab in the same window
    ehuman = store.ingest_event(
        _ev(
            source="ai_chat",
            connector="antigravity",
            source_id="hum_1",
            kind="turn",
            t_start=base_ts - 60 * 60_000,
            actor="self",
            project="arch-study",
            title="分布式缓存一致性讨论",
            body_text="痛点：为什么多节点写入后缓存经常出现脏读，应该采用先更新数据库再删缓存还是延迟双删？",
            context={"session_id": "sess_hum_1", "provider": "antigravity", "turn_index": 1, "role": "user"},
        )
    )
    store.ingest_event(
        _ev(
            source="ai_chat",
            connector="antigravity",
            source_id="hum_2",
            kind="turn",
            t_start=base_ts - 59 * 60_000,
            actor="assistant",
            project="arch-study",
            title="缓存策略结论",
            body_text="核心结论：高并发场景优先采用先更新主库再异步基于 binlog 淘汰缓存，避免并发读写回填旧值。",
            context={"session_id": "sess_hum_1", "provider": "antigravity", "turn_index": 2, "role": "assistant"},
        )
    )
    # Long unrelated browser tab (>150 chars) co-occurring inside the same 30-min episode MUST NOT hijack the card!
    store.ingest_event(
        _ev(
            source="browser",
            connector="mv3",
            source_id="hum_3_noise_tab",
            kind="article",
            t_start=base_ts - 58 * 60_000,
            actor="self",
            project="arch-study",
            title="(99+ 封私信 / 83 条消息) 某车企宣布全球组织架构调整与门店优化 - 知乎",
            body_text="某车企近期被曝进行大规模研发与销售团队重组，补偿方案引发社区热议，多位员工分享了行业转型背景下的求职与职业规划心得体验。",
        )
    )

    kstore = KnowledgeCardStore(hub_dir, hub_store=store)
    scan_res = kstore.scan_closed_contexts(trigger_reason="idle_timeout", now_ts_ms=base_ts, use_runner=False)
    assert scan_res["ok"] is True
    assert len(scan_res["created"]) == 1, f"Only the real human episode should pass gate: {scan_res}"

    only_card = kstore.get_card(scan_res["created"][0])
    assert only_card is not None
    assert only_card["episode_id"] == str(ehuman["episode_id"])
    assert "车企" not in only_card["conclusion"]
    assert all("车企" not in it["title"] for it in only_card["items"])
    assert "browser" not in only_card["sources"]
    assert ebot1["episode_id"] != only_card["episode_id"]
    assert ebot2["episode_id"] != only_card["episode_id"]

    # 3. Verify multi-runner auto fallback chain: claude fails -> seamlessly falls through to agy!
    kc_mod._RUNNER_COOLDOWN_UNTIL.clear()
    kc_mod._LAST_GOOD_RUNNER = None
    calls: list[str] = []

    monkeypatch.setattr(
        kc_mod,
        "detect_dream_runners",
        lambda *_a, **_kw: {
            "runners": [
                {"kind": "claude", "tier": "cli", "ready": True, "executable": "/bin/claude"},
                {"kind": "agy", "tier": "cli", "ready": True, "executable": "/bin/agy"},
            ]
        },
    )
    monkeypatch.setattr(
        kc_mod,
        "_build_cli_invocation",
        lambda kind, **_kw: ([kind], "prompt"),
    )

    def _fake_run(argv, **_kw):
        kind = argv[0]
        calls.append(kind)
        if kind == "claude":
            return (-2, "", "auth expired", False)
        return (
            0,
            '{"worthy": true, "title": "多节点缓存一致性方案", '
            '"conclusion": "高并发场景优先更新主库并通过 binlog 异步淘汰缓存，彻底避免脏读。", '
            '"tags": ["缓存", "一致性"], "items": ['
            f'{{"branch_id": "core", "role": "结论", "title": "基于 binlog 异步删除缓存比双删更可靠", '
            f'"detail": "避免并发读回填旧值", "default_selected": true, "evidence_ids": ["{only_card["items"][0]["evidence_ids"][0]}"]}}'
            "]}",
            "",
            False,
        )

    monkeypatch.setattr(kc_mod, "_run_subprocess_with_pgkill", _fake_run)
    monkeypatch.setattr(kc_mod, "_unwrap_cli_response_text", lambda _kind, out: out)

    resynth = kstore.resynthesize_card(only_card["id"])
    assert resynth["ok"] is True
    assert calls == ["claude", "agy"]
    assert resynth["card"]["extractor"] == "agy"
    assert resynth["card"]["title"] == "多节点缓存一致性方案"
    assert kc_mod._LAST_GOOD_RUNNER == "agy"
    assert "claude" in kc_mod._RUNNER_COOLDOWN_UNTIL

    # Cleanup global cooldown state after test
    kc_mod._RUNNER_COOLDOWN_UNTIL.clear()
    kc_mod._LAST_GOOD_RUNNER = None


def test_knowledge_context_packer_strips_logs_keeps_deep_prose_and_prioritizes_insights() -> None:
    from context_hub.knowledge_cards import (
        _candidate_knowledge_priority,
        _normalize_branch_id,
        _pack_knowledge_context_snippets,
    )

    deep_explanation = (
        "uv run pytest -q\n"
        "✓ 345 passed\n"
        "diff --git a/foo.py b/foo.py\n"
        "```python\nprint('ignore code block')\n```\n"
        "| 指标 | v1 | v2 |\n"
        "|---|---|---|\n"
        + "这是一段关于背景铺垫的说明文字。" * 26
        + "\n本质原因在于：当上游数据准入没有过滤不可证伪的公关口号时，下游无论怎么调优评测模型都无法提升真实信噪比。"
    )
    packed = _pack_knowledge_context_snippets(
        [
            {"id": "ev_deep", "source": "ai_chat", "role": "assistant", "title": "", "body_text": deep_explanation},
            {"id": "ev_ack", "source": "ai_chat", "role": "user", "title": "", "body_text": "好的 收到"},
        ],
        char_budget=4000,
    )
    assert len(packed) == 1
    assert "uv run pytest" not in packed[0]
    assert "ignore code block" not in packed[0]
    assert "diff --git" not in packed[0]
    # Deep reasoning past the old 320-char cutoff MUST survive!
    assert "不可证伪的公关口号" in packed[0]
    assert len(packed[0]) > 340

    # Knowledge-dense discussions & voice reflections must outrank pure ops/ticket status titles
    p_voice = _candidate_knowledge_priority("关于认知负荷与产品设计原则的思考", "voice", 5)
    p_insight = _candidate_knowledge_priority("评测系统性偏差复盘与原理对比", "ai_chat", 10)
    p_ops = _candidate_knowledge_priority("请你回顾一下现在有哪些单子没解决完", "ai_chat", 10)
    assert p_voice > p_ops
    assert p_insight > p_ops

    assert _normalize_branch_id("why") == "why"
    assert _normalize_branch_id("pain") == "why"
    assert _normalize_branch_id("method") == "method"
    assert _normalize_branch_id("reflect") == "reflect"
    assert _normalize_branch_id("extra") == "reflect"


def test_voice_clusters_and_deep_browser_reads_independent_channels(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    base = now_ms() - 60 * 60_000

    # AI chat + contiguous voice segments within 2 min (HubStore merges them into one ai_chat episode)
    store.ingest_event(
        _ev(
            source="ai_chat",
            connector="claude_code",
            source_id="vc_ai_1",
            kind="turn",
            t_start=base,
            t_end=base,
            title="架构设计问答",
            body_text="我们先讨论如何隔离不同输入渠道的信噪比，避免高价值语音思考被普通对话淹没。",
            context={"session_id": "sess_mix_vc", "provider": "claude", "turn_index": 1, "role": "user"},
        )
    )
    v1 = store.ingest_event(
        _ev(
            source="voice",
            connector="watch_audio",
            source_id="vc_v1",
            kind="transcript",
            t_start=base + 60_000,
            t_end=base + 90_000,
            title="手表录音 1",
            body_text=(
                "核心思考：为什么人类走路或运动时冒出的灵感比坐在电脑前更有穿透力？"
                "因为脱离屏幕打断之后，大脑默认模式网络开始把分散的长期记忆做跨域连接，形成真正属于自己的结构化认知。"
                "而如果在电脑前一边被消息弹窗打断一边强行输出，思维只会被切碎成浅层反应。"
            ),
        )
    )
    store.ingest_event(
        _ev(
            source="voice",
            connector="watch_audio",
            source_id="vc_v2",
            kind="transcript",
            t_start=base + 120_000,
            t_end=base + 180_000,
            title="手表录音 2",
            body_text=(
                "方法原则：所有超过三分钟的连续语音记录必须按十五分钟静默边界独立聚类成卡，"
                "绝不能被时间上相邻的文字对话吞并，这样才能完整保留语音里的原生态思维脉络与第一人称反思。"
            ),
        )
    )

    # Deep browser article (>= 500 chars) + noisy navigation page (must be rejected)
    long_article_body = (
        "深度精读：分布式缓存一致性不是简单的读写顺序问题，而是并发窗口下的可见性契约问题。"
        "当系统同时存在主从复制延迟与热点 Key 失效风暴时，单纯的先删缓存再写库必然引发旧值回填。"
        "更稳妥的工程范式是让变更事件通过有序日志流异步触发失效，并结合短期版本戳保护热点读取。"
    ) * 4
    w_long = store.ingest_event(
        _ev(
            source="browser",
            connector="browser_ext",
            source_id="web_long_1",
            kind="page_visit",
            t_start=base - 180 * 60_000,
            t_end=base - 178 * 60_000,
            title="分布式缓存一致性深度解析 · 技术专栏",
            body_text=long_article_body,
        )
    )
    store.ingest_event(
        _ev(
            source="browser",
            connector="browser_ext",
            source_id="web_nav_noise",
            kind="page_visit",
            t_start=base - 170 * 60_000,
            t_end=base - 170 * 60_000,
            title="首页 - 开发者后台",
            body_text="欢迎回来，点击进入控制台查看通知列表。" * 20,
        )
    )

    kstore = KnowledgeCardStore(tmp_path, hub_store=store)
    cands = kstore.list_candidate_contexts(limit=20, for_auto_scan=True)
    by_key = {c["source_key"]: c for c in cands}

    v1_id = str(v1["event"]["id"])
    w_long_id = str(w_long["event"]["id"])
    voice_key = f"voice:{v1_id}"
    web_key = f"web:{w_long_id}"
    assert voice_key in by_key
    assert by_key[voice_key]["candidate_kind"] == "voice_cluster"
    assert by_key[voice_key]["voice_cluster_id"] == v1_id
    assert by_key[voice_key]["event_count"] == 2

    assert web_key in by_key
    assert by_key[web_key]["candidate_kind"] == "web_read"
    assert by_key[web_key]["raw_id"] == w_long_id
    assert not any("开发者后台" in c["title"] for c in cands)

    # Generate standalone cards directly from voice_cluster_id and raw_id
    res_v = kstore.generate_card_for_source(voice_cluster_id=v1_id, use_runner=False)
    assert res_v["ok"] is True
    assert res_v["card"]["primary_source"] == "voice"
    assert res_v["card"]["source_key"] == voice_key

    res_w = kstore.generate_card_for_source(raw_id=w_long_id, use_runner=False)
    assert res_w["ok"] is True
    assert res_w["card"]["primary_source"] == "browser"
    assert res_w["card"]["source_key"] == web_key


def test_opt_in_private_allowlist_and_zero_token_substance_filter(tmp_path: Path) -> None:
    from context_hub.knowledge_cards import save_knowledge_config

    store = HubStore(tmp_path)
    base = now_ms() - 60 * 60_000

    # A: Substantive discussion in allowlisted private channel (>=600 total chars, >=120 max single msg)
    for idx in range(4):
        store.ingest_event(
            _ev(
                source="im.local",
                connector="local_im",
                source_id=f"priv_a_{idx}",
                kind="message",
                t_start=base - 180 * 60_000 + idx * 30_000,
                t_end=base - 180 * 60_000 + idx * 30_000,
                actor="peer" if idx % 2 else "self",
                title="产品架构深度讨论群",
                body_text=(
                    f"第 {idx + 1} 条长讨论：判断一个知识工具能否长期留存，核心看用户复盘成本是否低于认知收益。"
                    "如果每次复盘都要翻几百条聊天记录并手动复制粘贴，任何精美的笔记软件在三周后都会变成电子坟墓。"
                    "反过来，若系统先替人压缩噪声并把结论可视化，人只需勾选确认，习惯就能稳定养成。"
                    "同时为了兼顾隐私与信噪比，必须在本地零成本阶段就过滤掉日常寒暄和短回复，只让深度交流进入提炼环节。"
                ),
                tier="local_only",
            )
        )

    # B: Short casual chatter in the SAME channel name (different time window -> separate episode)
    for idx, msg in enumerate(["哈哈", "好的", "中午吃啥", "一会儿聊"]):
        store.ingest_event(
            _ev(
                source="im.local",
                connector="local_im",
                source_id=f"priv_b_{idx}",
                kind="message",
                t_start=base - 600 * 60_000 + idx * 10_000,
                t_end=base - 600 * 60_000 + idx * 10_000,
                actor="self",
                title="产品架构深度讨论群",
                body_text=msg,
                tier="local_only",
            )
        )

    # C: Long discussion in a NON-allowlisted private channel
    for idx in range(4):
        store.ingest_event(
            _ev(
                source="im.local",
                connector="local_im",
                source_id=f"priv_c_{idx}",
                kind="message",
                t_start=base - 360 * 60_000 + idx * 30_000,
                t_end=base - 360 * 60_000 + idx * 30_000,
                actor="peer",
                title="周末拼车出行群",
                body_text=(
                    "长文本出行安排：周六早上七点半在东门集合出发，大家带好雨衣和防晒装备，"
                    "路上顺便在服务区停靠二十分钟补给饮用水，预计上午十点前抵达山脚停车场。"
                )
                * 2,
                tier="local_only",
            )
        )

    kstore = KnowledgeCardStore(tmp_path, hub_store=store)

    # 1. Disabled by default -> zero local_only candidates
    default_cands = kstore.list_candidate_contexts(limit=20, for_auto_scan=True)
    assert all(c["privacy_tier"] != "local_only" for c in default_cands)

    # 2. REC-319 shift-left privacy: legacy local_only channel discovery & secondary release are removed (fail-closed)
    discovered = kstore.list_local_only_channel_names(lookback_days=7)
    assert discovered == []

    # 3. Legacy opt-in payload keys are ignored; local_only episodes remain strictly excluded
    save_knowledge_config(
        tmp_path,
        {
            "local_only_channels_enabled": True,
            "local_only_title_allowlist": ["产品架构深度讨论群"],
        },
    )
    opt_in_cands = kstore.list_candidate_contexts(limit=20, for_auto_scan=True)
    assert all(c["privacy_tier"] != "local_only" for c in opt_in_cands)


def test_batched_single_cli_call_and_daily_llm_budget_cap(tmp_path: Path, monkeypatch, connect_test_agents) -> None:
    import json
    import re

    import context_hub.knowledge_cards as kc_mod
    from context_hub.knowledge_cards import save_knowledge_config

    kc_mod._RUNNER_COOLDOWN_UNTIL.clear()
    kc_mod._LAST_GOOD_RUNNER = None

    store = HubStore(tmp_path)
    connect_test_agents(store.data_dir, "antigravity")
    base = now_ms() - 90 * 60_000

    # Candidate 1: Voice cluster (>= 180 chars)
    v1 = store.ingest_event(
        _ev(
            source="voice",
            connector="watch_audio",
            source_id="batch_v1",
            kind="transcript",
            t_start=base,
            t_end=base + 60_000,
            title="语音复盘",
            body_text=(
                "核心洞察：把多条待分析上下文压缩后装进同一次模型调用，能把每次启动固定消耗的数万系统提示词成本摊薄到四分之一。"
                "同时必须给每个候选分配独立的原始证据编号，防止模型张冠李戴，并且每天设置硬性调用预算上限防止后台跑飞。"
                "这样即使接入语音、精读网页和白名单讨论，总体成本也能稳稳控制在极低范围内。"
            )
            * 2,
        )
    )
    # Candidate 2: Deep web article (>= 500 chars)
    w1 = store.ingest_event(
        _ev(
            source="browser",
            connector="browser_ext",
            source_id="batch_w1",
            kind="page_visit",
            t_start=base - 180 * 60_000,
            t_end=base - 178 * 60_000,
            title="信息过载与认知卸载原则",
            body_text=(
                "认知科学研究表明，工作记忆在同一时刻仅能稳定维持三到四个组块，超出后推理质量断崖式下降。"
                "有效的个人知识系统不是收集更多网页原文，而是将阅读内容压缩成结构化命题与因果关系，"
                "并在回看时直接展示核心论点与原始出处链接，从而兼顾低认知负荷与可证伪性。"
            )
            * 6,
        )
    )
    # Candidate 3: Pure operational chatter (AI will mark worthy=False)
    for idx in range(2):
        store.ingest_event(
            _ev(
                source="ai_chat",
                connector="claude_code",
                source_id=f"batch_ops_{idx}",
                kind="turn",
                t_start=base - 360 * 60_000 + idx * 30_000,
                t_end=base - 360 * 60_000 + idx * 30_000,
                title="查看常规任务进度",
                body_text=(
                    f"第 {idx + 1} 轮常规操作：请帮我查看今天列表里的待办条目并确认一下目录状态，不需要总结规律。"
                    "另外检查一下本地分支是否干净即可，确认没冲突就可以直接结束。"
                ),
                context={"session_id": "sess_batch_ops", "provider": "claude", "turn_index": idx + 1, "role": "user"},
            )
        )

    save_knowledge_config(
        tmp_path,
        {
            "daily_llm_budget": 1,
            "batch_size": 4,
            "runner_mode": "agy",
            "min_events_to_draft": 1,
        },
    )
    kstore = KnowledgeCardStore(tmp_path, hub_store=store)

    cli_prompts: list[str] = []
    monkeypatch.setattr(
        kc_mod,
        "detect_dream_runners",
        lambda _root, config=None: {
            "runners": [{"kind": "agy", "tier": "cli", "ready": True, "executable": "/usr/local/bin/agy"}],
        },
    )

    def _fake_batch_run(cmd, *, cwd, stdin_text, env, timeout_seconds):
        prompt_blob = stdin_text or " ".join(str(x) for x in cmd)
        cli_prompts.append(prompt_blob)
        # Parse each <CANDIDATE id="C..."> block and its first real ev_... ID
        blocks = re.findall(r'<CANDIDATE id="(C\d+)"[^>]*>(.*?)</CANDIDATE>', prompt_blob, flags=re.S)
        results = []
        for cid, body in blocks:
            ev_ids = re.findall(r"- \[([a-zA-Z0-9_]+)\]", body)
            if not ev_ids:
                continue
            if "常规操作" in body:
                results.append({"candidate_id": cid, "worthy": False, "skip_reason": "纯事务操作，无独立知识", "items": []})
            else:
                results.append(
                    {
                        "candidate_id": cid,
                        "worthy": True,
                        "skip_reason": "",
                        "title": f"合批提炼认知主题 {cid}",
                        "conclusion": f"这是针对 {cid} 提炼出的高信噪比可迁移底层规律。",
                        "tags": ["合批提炼", "认知规律"],
                        "items": [
                            {
                                "branch_id": "core",
                                "role": "认知",
                                "title": f"候选 {cid} 的核心可迁移知识要点",
                                "detail": "严格绑定本候选自身原始证据 ID",
                                "default_selected": True,
                                "evidence_ids": [ev_ids[0]],
                            }
                        ],
                    }
                )
        return 0, json.dumps({"results": results}, ensure_ascii=False), "", False

    monkeypatch.setattr(kc_mod, "_run_subprocess_with_pgkill", _fake_batch_run)
    monkeypatch.setattr(kc_mod, "_unwrap_cli_response_text", lambda _kind, out: out)

    res1 = kstore.scan_closed_contexts(trigger_reason="idle_timeout", use_runner=True)
    assert res1["ok"] is True
    assert res1["mode"] == "batched_ai"
    assert len(cli_prompts) == 1
    assert res1["llm_calls"] == 1
    assert res1["batched_candidates"] == 3
    assert len(res1["created"]) == 2
    assert res1["budget"]["used_today"] == 1
    assert res1["budget"]["remaining"] == 0

    # Verify the two created cards belong to the voice cluster and deep web read, and ops episode was skipped
    created_cards = [kstore.get_card(cid) for cid in res1["created"]]
    created_keys = {c["source_key"] for c in created_cards if c}
    assert created_keys == {f"voice:{v1['event']['id']}", f"web:{w1['event']['id']}"}
    assert all(c["extractor"] == "agy" for c in created_cards if c)

    # Add a 4th idle context; daily_llm_budget=1 MUST block a second automated CLI invocation!
    store.ingest_event(
        _ev(
            source="browser",
            connector="browser_ext",
            source_id="batch_w2",
            kind="page_visit",
            t_start=base - 240 * 60_000,
            t_end=base - 238 * 60_000,
            title="另一篇深度长文",
            body_text="关于长期知识复利与结构化检索的深入探讨，讨论如何建立低维护成本的个人索引。" * 15,
        )
    )
    res2 = kstore.scan_closed_contexts(trigger_reason="idle_timeout", use_runner=True)
    assert res2["ok"] is True
    assert res2["skipped"] is True
    assert res2["reason"] == "daily_budget_reached"
    assert len(cli_prompts) == 1  # Hard cap guaranteed zero additional LLM calls!

    kc_mod._RUNNER_COOLDOWN_UNTIL.clear()
    kc_mod._LAST_GOOD_RUNNER = None


def test_knowledge_api_private_channels_config_and_generate_routes(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    base = now_ms() - 90 * 60_000
    v1 = store.ingest_event(
        _ev(
            source="voice",
            connector="watch_audio",
            source_id="api_v1",
            kind="transcript",
            t_start=base,
            t_end=base + 45_000,
            title="语音随想",
            body_text=(
                "核心结论：复杂系统的稳定性往往取决于边界隔离而不是堆叠补丁。"
                "把读写路径分离并给高频异步任务加上每日配额硬上限，才能避免后台失控。"
            ),
        )
    )
    store.ingest_event(
        _ev(
            source="im.local",
            connector="local_im",
            source_id="api_priv_1",
            kind="message",
            t_start=base - 200 * 60_000,
            t_end=base - 200 * 60_000,
            title="核心设计评审群",
            body_text="深入讨论：为什么设计系统应当优先使用语义变量而不是硬编码色值，避免主题割裂。" * 4,
            tier="local_only",
        )
    )

    app = create_workbench_app(tmp_path)
    client = TestClient(app)

    # Static route `/private-channels` resolves cleanly and returns empty under REC-319 shift-left privacy
    r_priv = client.get("/api/v1/knowledge/private-channels?lookback_days=7")
    assert r_priv.status_code == 200
    assert r_priv.json()["items"] == []

    # Config roundtrip for budget/batch/channel fields; legacy local_only_* keys ignored (fail-closed)
    r_cfg = client.post(
        "/api/v1/knowledge/config",
        json={
            "daily_llm_budget": 6,
            "batch_size": 3,
            "include_voice_clusters": True,
            "include_browser_reads": False,
            "local_only_channels_enabled": True,
            "local_only_title_allowlist": ["核心设计评审群"],
        },
    )
    assert r_cfg.status_code == 200
    cfg = r_cfg.json()["config"]
    assert cfg["daily_llm_budget"] == 6
    assert cfg["batch_size"] == 3
    assert cfg["include_browser_reads"] is False
    assert "local_only_channels_enabled" not in cfg
    assert "local_only_title_allowlist" not in cfg

    # Status exposes budget block matching updated limits
    r_st = client.get("/api/v1/knowledge/status")
    assert r_st.status_code == 200
    budget = r_st.json()["budget"]
    assert budget["daily_limit"] == 6
    assert budget["batch_size"] == 3
    assert budget["used_today"] == 0
    assert budget["remaining"] == 6

    # Manual generate supports voice_cluster_id directly
    r_gen = client.post(
        "/api/v1/knowledge/generate",
        json={"voice_cluster_id": v1["event"]["id"], "use_runner": False},
    )
    assert r_gen.status_code == 200
    assert r_gen.json()["card"]["primary_source"] == "voice"


def test_knowledge_skill_hot_override_card_type_and_ai_tone_cleanup(tmp_path: Path, monkeypatch, connect_test_agents) -> None:
    import json

    import context_hub.knowledge_cards as kc_mod
    from context_hub.curation_rules import load_knowledge_skill
    from context_hub.knowledge_cards import _clean_ai_tone_prefix, save_knowledge_config

    # 1. Bundled wheel copy and top-level repo SKILL.md must remain byte-identical
    repo_root = Path(__file__).resolve().parents[1]
    repo_skill = repo_root / "skills" / "raw-memory-knowledge" / "SKILL.md"
    wheel_skill = repo_root / "packages" / "hub" / "src" / "context_hub" / "bundled_skills" / "raw-memory-knowledge" / "SKILL.md"
    assert repo_skill.is_file() and wheel_skill.is_file()
    assert repo_skill.read_text(encoding="utf-8") == wheel_skill.read_text(encoding="utf-8")

    # 2. First load materializes an editable copy inside data_dir/skills/raw-memory-knowledge/SKILL.md
    loaded = load_knowledge_skill(tmp_path, materialize_user_copy=True)
    user_skill = tmp_path / "skills" / "raw-memory-knowledge" / "SKILL.md"
    assert user_skill.is_file()
    assert loaded["source_path"] == str(user_skill)
    assert "翻案腔" in loaded["body_markdown"]

    # 3. User edits their local SKILL.md -> immediately reflected in CLI prompt without touching code
    custom_marker = "USER_CUSTOM_STYLE_RULE_KEEP_CONCRETE_COMMANDS"
    user_skill.write_text(
        f"---\nname: raw-memory-knowledge\ndescription: custom\n---\n\n# 自定义知识口味\n- {custom_marker}\n",
        encoding="utf-8",
    )

    store = HubStore(tmp_path)
    connect_test_agents(store.data_dir, "antigravity")
    base = now_ms() - 90 * 60_000
    ev = store.ingest_event(
        _ev(
            source="ai_chat",
            connector="claude_code",
            source_id="skill_til_1",
            kind="turn",
            t_start=base,
            t_end=base,
            title="本地网页打不开排查",
            body_text="排查发现 iCloud 空间优化自动卸载了 node_modules，导致端口活着但请求一直超时。",
            context={"session_id": "sess_skill_til", "provider": "claude", "turn_index": 1, "role": "user"},
        )
    )
    save_knowledge_config(tmp_path, {"runner_mode": "agy", "min_events_to_draft": 1})
    kstore = KnowledgeCardStore(tmp_path, hub_store=store)

    # Status exposes skill path cleanly
    st = kstore.get_status()
    assert st["skill"]["name"] == "raw-memory-knowledge"
    assert st["skill"]["source_path"] == str(user_skill)
    assert st["skill"]["is_user_override"] is True

    seen_prompts: list[str] = []
    kc_mod._RUNNER_COOLDOWN_UNTIL.clear()
    kc_mod._LAST_GOOD_RUNNER = None
    monkeypatch.setattr(
        kc_mod,
        "detect_dream_runners",
        lambda _root, config=None: {
            "runners": [{"kind": "agy", "tier": "cli", "ready": True, "executable": "/usr/local/bin/agy"}],
        },
    )

    def _fake_run(cmd, *, cwd, stdin_text, env, timeout_seconds):
        seen_prompts.append(stdin_text or " ".join(str(x) for x in cmd))
        payload = {
            "worthy": True,
            "skip_reason": "",
            "card_type": "til",
            "title": "一句话总结：iCloud 卸载 node_modules 导致网页卡死",
            "conclusion": "核心在于：开启空间优化的 iCloud 目录会把依赖包变成云端占位符，移出同步目录即可恢复。",
            "tags": ["iCloud", "node_modules"],
            "items": [
                {
                    "branch_id": "why",
                    "role": "原因",
                    "title": "根源在于：node_modules 变云端占位符导致请求超时",
                    "detail": "端口仍处于监听状态，读依赖文件时卡住",
                    "default_selected": True,
                    "evidence_ids": [ev["event"]["id"]],
                },
                {
                    "branch_id": "method",
                    "role": "解法",
                    "title": "把代码仓库移出 iCloud 同步目录或右键固定本地保留",
                    "detail": "",
                    "default_selected": True,
                    "evidence_ids": [ev["event"]["id"]],
                },
            ],
        }
        return 0, json.dumps(payload, ensure_ascii=False), "", False

    monkeypatch.setattr(kc_mod, "_run_subprocess_with_pgkill", _fake_run)
    monkeypatch.setattr(kc_mod, "_unwrap_cli_response_text", lambda _kind, out: out)

    res = kstore.generate_card_for_source(episode_id=ev["episode_id"], trigger_reason="manual", use_runner=True)
    assert res["ok"] is True
    assert len(seen_prompts) == 1
    assert custom_marker in seen_prompts[0]

    card = res["card"]
    assert card["card_type"] == "til"
    assert card["card_type_label"] == "踩坑备忘"
    # Leading AI meta-colon prefixes stripped automatically
    assert card["title"] == "iCloud 卸载 node_modules 导致网页卡死"
    assert not card["conclusion"].startswith("核心在于：")
    assert card["items"][0]["title"] == "node_modules 变云端占位符导致请求超时"
    assert _clean_ai_tone_prefix("本质上是：先查日志") == "先查日志"

    kc_mod._RUNNER_COOLDOWN_UNTIL.clear()
    kc_mod._LAST_GOOD_RUNNER = None


def test_stop_loss_controls_disable_scan_ai_chat_toggle_and_drop_all_drafts(tmp_path: Path) -> None:
    from context_hub.knowledge_cards import save_knowledge_config

    store = HubStore(tmp_path)
    base = now_ms() - 90 * 60_000
    e_ai = store.ingest_event(
        _ev(
            source="ai_chat",
            connector="claude_code",
            source_id="sl_ai_1",
            kind="turn",
            t_start=base,
            t_end=base,
            title="日常改代码讨论",
            body_text="我们先改一下配置和字段命名，然后跑一遍测试确认无误。",
            context={"session_id": "sess_sl_ai", "provider": "claude", "turn_index": 1, "role": "user"},
        )
    )
    v1 = store.ingest_event(
        _ev(
            source="voice",
            connector="watch_audio",
            source_id="sl_v1",
            kind="transcript",
            t_start=base - 180 * 60_000,
            t_end=base - 179 * 60_000,
            title="语音随想",
            body_text="这是一段独立的语音思考，用于验证关掉 AI 对话开关后语音候选仍然保留不受影响，并且字数超过一百八十字阈值方便测试。" * 4,
        )
    )

    kstore = KnowledgeCardStore(tmp_path, hub_store=store)

    # 1. Disabling include_ai_chat excludes ai_chat episodes while keeping voice clusters
    save_knowledge_config(tmp_path, {"include_ai_chat": False})
    cands = kstore.list_candidate_contexts(limit=20, for_auto_scan=True)
    assert all(c["primary_source"] != "ai_chat" for c in cands)
    assert any(c["source_key"] == f"voice:{v1['event']['id']}" for c in cands)

    # 2. Disabling enabled skips auto scans immediately
    save_knowledge_config(tmp_path, {"enabled": False, "include_ai_chat": True})
    res_off = kstore.scan_closed_contexts(trigger_reason="idle_timeout", use_runner=False)
    assert res_off["skipped"] is True and res_off["reason"] == "disabled"

    # 3. drop_all_drafts clears ALL drafts (even with user_note) while preserving archived cards
    c_draft = kstore.generate_card_for_source(episode_id=e_ai["episode_id"], use_runner=False)["card"]
    kstore.update_card_items(c_draft["id"], user_note="带批注的草稿也要能一键清掉")
    c_arch = kstore.generate_card_for_source(voice_cluster_id=v1["event"]["id"], use_runner=False)["card"]
    kstore.archive_card(c_arch["id"], accepted_item_ids=[c_arch["items"][0]["id"]])

    pruned = kstore.prune_noisy_drafts(drop_all_drafts=True)
    assert pruned["removed_count"] == 1
    assert pruned["removed_ids"] == [c_draft["id"]]
    st = kstore.get_status()
    assert st["draft_count"] == 0
    assert st["archived_count"] == 1


