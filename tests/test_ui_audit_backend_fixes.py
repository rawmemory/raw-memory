"""Backend regression tests for UI Audit Tracks A-D fixes (P0/P1/P2).

Covers:
  1. [P0] `kind="procedure"` support across Memory Create, Annotate, Promote, and Chat Distill (`procedural=True`).
  2. [P0] Removal of banned jargon `程序性规则` from Memory Atlas/Graph (`常驻原则`) + humanized raw-node actor labels.
  3. [P0] Supersession invariant protection on `POST /api/memory/{id}/wake` and `/api/timeline/memory/restore` (HTTP 409 + explicit rollback).
  4. [P1] Humanized `[[dir/slug|alias]]` wikilinks in Knowledge Vault overview, page summaries, bullets, and pending excerpts.
  5. [P1] `memory_kind` populated in Today dream diffs + `body` excerpt included on `/api/v1/today/pulse` `top_memory`.
  6. [P1] Malformed Personal Benchmark JSON returns structured HTTP 400 JSON instead of unhandled HTTP 500.
  7. [P2] Community IM connector message kinds scanned consistently in `/api/channels/chat/candidates` with scoped `pending_episodes`.
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub.models import (
    CurationBatchIn,
    DecisionCurationIn,
    MemoryCurationIn,
    Privacy,
    Provenance,
    RawEventIn,
    now_ms,
)
from context_hub.store import HubStore


def _ingest_raw(
    store: HubStore,
    *,
    source: str,
    kind: str,
    source_id: str,
    text: str,
    title: str = "",
    actor: str = "self",
    project: str | None = "demo-proj",
    privacy_tier: str = "shareable",
    t_start: int | None = None,
    context: dict | None = None,
    connector: str = "test-suite",
) -> str:
    ts = t_start if t_start is not None else now_ms()
    res = store.ingest_event(
        RawEventIn(
            source=source,
            kind=kind,
            t_start=ts,
            actor=actor,
            project=project,
            content={"title": title or text[:40], "text": text},
            context=context or {},
            provenance=Provenance(connector=connector, source_id=source_id),
            privacy=Privacy(tier=privacy_tier),  # type: ignore[arg-type]
        )
    )
    return str(res["event"]["id"])


def test_p0_procedure_kind_create_annotate_promote_and_distill(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_proc"
    store = HubStore(hub_dir)
    ts = now_ms()
    ev_raw = _ingest_raw(
        store,
        source="notes.obsidian",
        kind="note",
        source_id="note_proc_1",
        text="发版前必须执行完整的回归测试并检查静态语法。",
        title="发版规范",
        t_start=ts - 60_000,
    )
    ev_chat = _ingest_raw(
        store,
        source="im.team_demo",
        kind="chat_message",
        source_id="chat_proc_1",
        text="我们以后统一遵循先跑测试再提交代码的常驻流程规范。",
        title="团队规范",
        t_start=ts - 30_000,
        context={"session_id": "sess_ops", "session_name": "工程群", "is_group": True},
    )

    # Existing pre-migration libraries retain SQL procedure flags and Atlas labels.
    store.save_manual_memory(MemoryCurationIn(
        title="Legacy fixture", body="Existing library", evidence_ids=[ev_raw], kind="fact",
    ))
    client = TestClient(create_workbench_app(hub_dir))
    assert not store.markdown_authority

    # 1. Create `procedure` memory via /api/timeline/memory/create -> HTTP 200 (never 422)
    r_create = client.post(
        "/api/timeline/memory/create",
        json={
            "target_type": "procedure",
            "title": "发版前必须双盲复核",
            "body": "每次发版前必须运行 lint 和回归测试，确认零报错。",
            "scope": "global",
            "privacy_tier": "shareable",
            "tags": ["release"],
        },
    )
    assert r_create.status_code == 200, r_create.text
    created_id = r_create.json()["id"]
    assert r_create.json()["memory_kind"] == "procedure"

    with store._tx(False) as conn:
        row = conn.execute(
            "SELECT kind, procedural, procedural_promoted_at FROM memories WHERE id = ?",
            (created_id,),
        ).fetchone()
    assert row is not None
    assert row["kind"] == "procedure"
    assert int(row["procedural"]) == 1
    assert row["procedural_promoted_at"] is not None

    # 2. Edit `procedure` memory via /api/timeline/memory/annotate -> HTTP 200 (never 422)
    r_edit = client.post(
        "/api/timeline/memory/annotate",
        json={
            "artifact_type": "memory",
            "target_id": created_id,
            "title": "发版前必须跑通全量测试",
            "body": "所有主干修改在合并前必须通过 ruff 和 pytest。",
            "kind": "procedure",
            "scope": "global",
            "privacy_tier": "shareable",
        },
    )
    assert r_edit.status_code == 200, r_edit.text
    assert r_edit.json()["ok"] is True

    # 3. Convert a preference memory -> procedure and back -> preference
    r_pref = client.post(
        "/api/timeline/memory/create",
        json={
            "target_type": "preference",
            "title": "简洁回复偏好",
            "body": "优先用简短直接的结论回复。",
            "scope": "global",
            "privacy_tier": "shareable",
        },
    )
    assert r_pref.status_code == 200
    pref_id = r_pref.json()["id"]

    r_to_proc = client.post(
        "/api/timeline/memory/annotate",
        json={
            "artifact_type": "memory",
            "target_id": pref_id,
            "kind": "procedure",
        },
    )
    assert r_to_proc.status_code == 200
    with store._tx(False) as conn:
        row_p = conn.execute("SELECT kind, procedural FROM memories WHERE id = ?", (pref_id,)).fetchone()
    assert row_p["kind"] == "procedure" and int(row_p["procedural"]) == 1

    r_back_pref = client.post(
        "/api/timeline/memory/annotate",
        json={
            "artifact_type": "memory",
            "target_id": pref_id,
            "kind": "preference",
        },
    )
    assert r_back_pref.status_code == 200
    with store._tx(False) as conn:
        row_p2 = conn.execute("SELECT kind, procedural FROM memories WHERE id = ?", (pref_id,)).fetchone()
    assert row_p2["kind"] == "preference" and int(row_p2["procedural"]) == 0

    # 4. Promote raw event & distill chat item with target_type="procedure" -> HTTP 200 & procedural=1
    r_prom = client.post(
        "/api/channels/source/event/promote",
        json={
            "event_id": ev_raw,
            "target_type": "procedure",
            "title": "上线前先检视测试",
            "body": "任何发布必须先跑通测试。",
            "scope": "global",
            "privacy_tier": "shareable",
        },
    )
    assert r_prom.status_code == 200, r_prom.text
    prom_id = r_prom.json()["id"]

    r_distill = client.post(
        "/api/channels/chat/distill",
        json={
            "items": [
                {
                    "target_type": "procedure",
                    "title": "提交代码前必跑测试",
                    "body": "团队常驻规范：先跑测试再提交。",
                    "evidence_ids": [ev_chat],
                    "scope": "global",
                    "privacy_tier": "shareable",
                }
            ]
        },
    )
    assert r_distill.status_code == 200, r_distill.text
    distill_id = r_distill.json()["created"][0]["id"]

    with store._tx(False) as conn:
        for mid in (prom_id, distill_id):
            mrow = conn.execute("SELECT kind, procedural FROM memories WHERE id = ?", (mid,)).fetchone()
            assert mrow is not None
            assert mrow["kind"] == "procedure"
            assert int(mrow["procedural"]) == 1

    # 5. Atlas & Timeline both report `常驻原则` cleanly
    atlas = client.get("/api/memory/atlas").json()
    atlas_by_id = {m["id"]: m for m in atlas["memories"]}
    assert atlas_by_id[created_id]["kind"] == "procedure"
    assert atlas_by_id[created_id]["kind_label"] == "常驻原则"
    assert atlas_by_id[created_id]["procedural"] is True


def test_p0_memory_graph_removes_banned_jargon_and_humanizes_raw_actors(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_graph_jargon"
    store = HubStore(hub_dir)
    ts = now_ms()
    ev_self = _ingest_raw(
        store,
        source="ai_chat",
        kind="turn",
        source_id="chat_self_1",
        actor="self",
        title="用户要求",
        text="所有规则都要以常驻原则呈现，不要暴露内部术语。",
        t_start=ts - 120_000,
    )
    ev_owner = _ingest_raw(
        store,
        source="voice",
        kind="transcript_segment",
        source_id="voice_owner_1",
        actor="owner",
        title="语音备忘",
        text="记得优先做本地隐私隔离。",
        t_start=ts - 90_000,
    )
    ev_ai = _ingest_raw(
        store,
        source="ai_chat",
        kind="turn",
        source_id="chat_ai_1",
        actor="assistant",
        title="AI 建议",
        text="建议用结构化卡片展示来源。",
        t_start=ts - 60_000,
    )
    ev_named = _ingest_raw(
        store,
        source="im.team_demo",
        kind="chat_message",
        source_id="im_alice_1",
        actor="Alice",
        title="评审意见",
        text="请确认接口返回中全部使用面向用户的自然中文标签。",
        t_start=ts - 30_000,
        context={"session_id": "sess_review", "session_name": "评审群"},
    )
    mem_proc = store.save_manual_memory(
        MemoryCurationIn(
            title="接口改动先补回归测试",
            body="每次修改后端接口都需要同步补充单测覆盖。",
            kind="procedure",
            scope="global",
            evidence_ids=[ev_self, ev_owner, ev_ai, ev_named],
        )
    )

    client = TestClient(create_workbench_app(hub_dir))

    r_atlas = client.get("/api/memory/atlas")
    assert r_atlas.status_code == 200
    assert "程序性规则" not in r_atlas.text

    r_graph = client.get("/api/memory/graph", params={"mode": "ego", "focus_id": mem_proc["id"]})
    assert r_graph.status_code == 200
    assert "程序性规则" not in r_graph.text
    gdata = r_graph.json()
    nodes_by_id = {n["id"]: n for n in gdata["nodes"]}

    proc_node = nodes_by_id[mem_proc["id"]]
    assert proc_node["meta"]["kind_label"] == "常驻原则"
    assert "常驻原则" in proc_node["sublabel"]

    assert nodes_by_id[ev_self]["sublabel"] == "AI 对话 · 我"
    assert nodes_by_id[ev_self]["meta"]["actor"] == "self"
    assert nodes_by_id[ev_self]["meta"]["actor_label"] == "我"

    assert nodes_by_id[ev_owner]["sublabel"] == "语音记录 · 我"
    assert nodes_by_id[ev_owner]["meta"]["actor"] == "owner"

    assert nodes_by_id[ev_ai]["sublabel"] == "AI 对话 · AI"
    assert nodes_by_id[ev_ai]["meta"]["actor"] == "assistant"
    assert nodes_by_id[ev_ai]["meta"]["actor_label"] == "AI"

    assert nodes_by_id[ev_named]["sublabel"].endswith("· Alice")


def test_p0_wake_protects_decision_supersession_invariant(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_wake_inv"
    store = HubStore(hub_dir)
    ts = now_ms()
    ev1 = _ingest_raw(store, source="ai_chat", kind="turn", source_id="d_ev_1", text="第一版用方案 A", t_start=ts - 90_000)
    ev2 = _ingest_raw(store, source="ai_chat", kind="turn", source_id="d_ev_2", text="第二版改为方案 B", t_start=ts - 60_000)
    ev3 = _ingest_raw(store, source="ai_chat", kind="turn", source_id="d_ev_3", text="第三版定稿方案 C", t_start=ts - 30_000)

    c1 = store.commit_curation_batch(
        CurationBatchIn(
            curator_agent="owner",
            decisions=[
                DecisionCurationIn(
                    project="demo-proj",
                    topic="storage_backend",
                    statement="第一版：采用方案 A",
                    authority="user_confirmed",
                    evidence_ids=[ev1],
                )
            ],
        )
    )
    dec_v1 = str(c1["committed"]["decisions"][0])
    dec_v2 = str(
        store.correct_decision(dec_v1, statement="第二版：改为方案 B", evidence_ids=[ev2])["id"]
    )
    dec_v3 = str(
        store.correct_decision(dec_v2, statement="第三版：最终定稿方案 C", evidence_ids=[ev3])["id"]
    )

    client = TestClient(create_workbench_app(hub_dir))

    # 1. Default POST /wake (empty body AND no body) on superseded dec_v1 MUST return 409
    for kwargs in ({}, {"json": {}}):
        r_block = client.post(f"/api/memory/{dec_v1}/wake", **kwargs)
        assert r_block.status_code == 409, r_block.text
        body = r_block.json()
        assert body["ok"] is False
        assert "该决策已被新版本取代" in body["error"]
        assert body["superseded_by"] == dec_v3

    # Also verify /api/timeline/memory/restore guards superseded decisions with 409
    r_restore_block = client.post(
        "/api/timeline/memory/restore",
        json={"artifact_type": "decision", "target_id": dec_v1},
    )
    assert r_restore_block.status_code == 409
    assert r_restore_block.json()["superseded_by"] == dec_v3

    # Verify DB invariant intact: ONLY dec_v3 is active
    with store._tx(False) as conn:
        active_ids = [
            str(r["id"])
            for r in conn.execute("SELECT id FROM decisions WHERE status = 'active'").fetchall()
        ]
    assert active_ids == [dec_v3]

    # 2. Explicit rollback=true atomically supersedes dec_v3 and activates dec_v2 (still single active!)
    r_rb = client.post(f"/api/memory/{dec_v2}/wake", json={"rollback": True})
    assert r_rb.status_code == 200, r_rb.text
    rb_json = r_rb.json()
    assert rb_json["ok"] is True
    assert rb_json["restored"] is True
    assert rb_json["rolled_back_from"] == dec_v3

    with store._tx(False) as conn:
        rows = {
            str(r["id"]): (str(r["status"]), r["superseded_by"])
            for r in conn.execute("SELECT id, status, superseded_by FROM decisions").fetchall()
        }
        fts_ids = {
            str(r[0]) for r in conn.execute("SELECT decision_id FROM decisions_fts").fetchall()
        }
    assert rows[dec_v2] == ("active", None)
    assert rows[dec_v3] == ("superseded", dec_v2)
    assert [did for did, (st, _) in rows.items() if st == "active"] == [dec_v2]
    assert dec_v2 in fts_ids
    assert dec_v3 not in fts_ids

    # 3. If active successor is retracted, waking a superseded predecessor succeeds and clears superseded_by
    store.retract_decision(dec_v2, reason="no longer valid", author="owner")
    r_wake_orphan = client.post(f"/api/memory/{dec_v3}/wake")
    assert r_wake_orphan.status_code == 200
    assert r_wake_orphan.json()["restored"] is True
    with store._tx(False) as conn:
        d3 = conn.execute("SELECT status, superseded_by FROM decisions WHERE id = ?", (dec_v3,)).fetchone()
    assert d3["status"] == "active"
    assert d3["superseded_by"] is None


def test_p1_knowledge_vault_humanizes_wikilinks_in_summaries_and_bullets(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_kv_links"
    vault_dir = tmp_path / "my_vault"
    HubStore(hub_dir)
    client = TestClient(create_workbench_app(hub_dir))

    r_init = client.post("/api/v1/knowledge/vault/init", json={"target_dir": str(vault_dir)})
    assert r_init.status_code == 200

    (vault_dir / "wiki" / "concepts" / "progressive-disclosure.md").write_text(
        "# 渐进式披露\n\n> 按需展开上下文细节，避免首屏信息过载。\n\n*由 LLM 从原始素材编译*\n",
        encoding="utf-8",
    )
    (vault_dir / "wiki" / "concepts" / "context-budget.md").write_text(
        "# 上下文预算控制\n\n"
        "> 结合 [[concepts/progressive-disclosure]] 与 [[concepts/progressive-disclosure|分层加载]] 以及 [[concepts/missing-concept-slug]] 控制提示词体积。\n\n"
        "## 核心要点\n"
        "- 优先采用 [[wiki/concepts/progressive-disclosure#核心原则]] 减少冷启动 token 消耗\n"
        "- 避免未索引的 [[concepts/orphan-topic-note]] 堆积\n\n"
        "*由 LLM 从原始素材编译*\n",
        encoding="utf-8",
    )
    (vault_dir / "Clippings").mkdir(parents=True, exist_ok=True)
    (vault_dir / "Clippings" / "article.md").write_text(
        "# 一篇剪藏文章\n\n"
        "这篇文章深入讨论了 [[concepts/progressive-disclosure]] 在大型 Agent 系统中的落地实践，包括多级检索、缓存前缀复用与低认知负荷界面设计。\n",
        encoding="utf-8",
    )

    r_ov = client.get("/api/v1/knowledge/vault/overview")
    assert r_ov.status_code == 200
    ov = r_ov.json()
    pages_by_slug = {p["slug"]: p for p in ov["pages"]}
    cb = pages_by_slug["context-budget"]

    # Zero raw bracket wikilinks in summaries, bullets, or pending excerpts
    assert "[[" not in cb["summary"] and "]]" not in cb["summary"]
    assert "渐进式披露" in cb["summary"]
    assert "分层加载" in cb["summary"]
    assert "Missing Concept Slug" in cb["summary"]
    assert all("[[" not in b and "]]" not in b for b in cb["bullets"])
    assert any("渐进式披露" in b for b in cb["bullets"])
    assert any("Orphan Topic Note" in b for b in cb["bullets"])
    assert "_raw_summary" not in cb and "_raw_bullets" not in cb

    # Pending vault excerpt also humanized
    assert len(ov["pending_vault_files"]) >= 1
    clip_item = next(f for f in ov["pending_vault_files"] if f["rel_path"].endswith("article.md"))
    assert "[[" not in clip_item["excerpt"] and "]]" not in clip_item["excerpt"]
    assert "渐进式披露" in clip_item["excerpt"]

    # Raw links, graph edge resolution, and broken-link lint remain fully intact
    assert "concepts/progressive-disclosure" in cb["links"]
    assert len(ov["graph"]["edges"]) >= 1
    assert ov["lint"]["broken_links_count"] >= 1

    # Single-page summary endpoint also resolves wikilinks cleanly
    r_pg = client.get(
        "/api/v1/knowledge/vault/page",
        params={"path": "wiki/concepts/context-budget.md"},
    )
    assert r_pg.status_code == 200
    pg = r_pg.json()
    assert "[[" not in pg["summary"] and "渐进式披露" in pg["summary"]
    assert "_raw_summary" not in pg and "_raw_bullets" not in pg


def test_p1_today_dream_diffs_memory_kind_and_pulse_top_memory_body(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_today_kind"
    store = HubStore(hub_dir)
    ts = now_ms()
    ev_id = _ingest_raw(
        store,
        source="ai_chat",
        kind="turn",
        source_id="today_ev_1",
        text="以后所有 API 改动都要先写回归测试，并按项目归档。",
        t_start=ts - 60_000,
    )

    m_pref = store.save_manual_memory(
        MemoryCurationIn(
            title="snake_case_top_rule",
            body="默认先展示核心结论，再附带原始来源链接。",
            kind="preference",
            scope="global",
            evidence_ids=[ev_id],
        )
    )
    m_comm = store.save_manual_memory(
        MemoryCurationIn(
            title="周五前完成压测",
            body="本周五下午前输出接口延迟压测报告。",
            kind="commitment",
            scope="project",
            project="demo-proj",
            evidence_ids=[ev_id],
        )
    )
    m_proc = store.save_manual_memory(
        MemoryCurationIn(
            title="常驻发版原则",
            body="发版前必跑全量回归。",
            kind="procedure",
            scope="global",
            evidence_ids=[ev_id],
        )
    )
    dec_res = store.commit_curation_batch(
        CurationBatchIn(
            curator_agent="owner",
            decisions=[
                DecisionCurationIn(
                    project="demo-proj",
                    topic="cache_policy",
                    statement="启用本地只读连接缓存。",
                    authority="user_confirmed",
                    evidence_ids=[ev_id],
                )
            ],
        )
    )
    dec_id = str(dec_res["committed"]["decisions"][0])

    # Make m_pref the most-recalled top memory
    for _ in range(5):
        store.record_memory_usage([m_pref["id"]])

    inserted = store.record_dream_diff_batch(
        dream_run_key="dream_test_kinds",
        changes=[
            {
                "target_kind": "memory",
                "target_id": m_pref["id"],
                "change_type": "created",
                "title": m_pref["title"],
                "summary": m_pref["body"],
                "evidence_ids": [ev_id],
            },
            {
                "target_kind": "memory",
                "target_id": m_comm["id"],
                "change_type": "created",
                "title": m_comm["title"],
                "summary": m_comm["body"],
                "evidence_ids": [ev_id],
            },
            {
                "target_kind": "memory",
                "target_id": m_proc["id"],
                "change_type": "created",
                "title": m_proc["title"],
                "summary": m_proc["body"],
                "evidence_ids": [ev_id],
            },
            {
                "target_kind": "decision",
                "target_id": dec_id,
                "change_type": "created",
                "title": "cache_policy",
                "summary": "启用本地只读连接缓存。",
                "evidence_ids": [ev_id],
            },
        ],
    )
    assert len(inserted) == 4

    client = TestClient(create_workbench_app(hub_dir))

    # 1. /api/v1/feed/memory-diffs includes real memory_kind on every diff row
    r_diffs = client.get("/api/v1/feed/memory-diffs")
    assert r_diffs.status_code == 200
    items = r_diffs.json()["batches"][0]["items"]
    by_target = {it["target_id"]: it for it in items}
    assert by_target[m_pref["id"]]["memory_kind"] == "preference"
    assert by_target[m_comm["id"]]["memory_kind"] == "commitment"
    assert by_target[m_proc["id"]]["memory_kind"] == "procedure"
    assert by_target[dec_id]["memory_kind"] == "decision"

    # Annotating a single diff also preserves memory_kind
    ann = store.annotate_dream_diff(by_target[m_comm["id"]]["id"], "保持优先级")
    assert ann["memory_kind"] == "commitment"

    # 2. /api/v1/today/pulse includes `body` on `top_memory`
    r_pulse = client.get("/api/v1/today/pulse")
    assert r_pulse.status_code == 200
    top_mem = r_pulse.json()["recall"]["top_memory"]
    assert top_mem["id"] == m_pref["id"]
    assert top_mem["title"] == "snake_case_top_rule"
    assert top_mem["body"] == "默认先展示核心结论，再附带原始来源链接。"


def test_p1_personal_benchmark_malformed_json_returns_400_json(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_bad_bench"
    HubStore(hub_dir)
    eval_dir = hub_dir / "eval"
    eval_dir.mkdir(parents=True, exist_ok=True)
    bench_path = eval_dir / "personal_bench_v1.json"

    client = TestClient(create_workbench_app(hub_dir))

    malformed_payloads = [
        "{not valid json!!!",
        json.dumps({"cases": [{"case_id": "missing_id_field", "query": "test"}]}),
        json.dumps(["root", "is", "not", "object"]),
        json.dumps({"cases": [{"id": "c1", "query": "test", "max_tokens": "not_an_int"}]}),
    ]
    for raw_payload in malformed_payloads:
        bench_path.write_text(raw_payload, encoding="utf-8")
        res = client.post("/api/debug/benchmarks/run-personal")
        assert res.status_code == 400, f"Expected 400 for {raw_payload!r}, got {res.status_code}: {res.text}"
        data = res.json()
        assert data["ok"] is False
        assert data["error"].startswith("个人评测集格式有误：")


def test_p2_im_distill_candidates_scans_community_connector_kinds_and_scopes_pending_episodes(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub_im_distill"
    store = HubStore(hub_dir)
    ts = now_ms()

    # Seed community IM connector messages with non-legacy message kinds (`chat_message`, `im_message`, `group_message`)
    im_ev1 = _ingest_raw(
        store,
        source="im.team_demo",
        kind="chat_message",
        source_id="im_m1",
        actor="self",
        text="我们最终决定全面采用本地优先架构，默认仅本机保存聊天记录。",
        t_start=ts - 180_000,
        context={"session_id": "sess_design", "session_name": "架构评审群", "is_group": True},
        connector="community-im/demo",
    )
    im_ev2 = _ingest_raw(
        store,
        source="im.team_demo",
        kind="im_message",
        source_id="im_m2",
        actor="Bob",
        text="我明天下午前把接口回归测试全部补齐并提交验收。",
        t_start=ts - 120_000,
        context={"session_id": "sess_design", "session_name": "架构评审群", "is_group": True},
        connector="community-im/demo",
    )
    _ingest_raw(
        store,
        source="im.team_demo",
        kind="group_message",
        source_id="im_m3",
        actor="Alice",
        text="好的收到",
        t_start=ts - 90_000,
        context={"session_id": "sess_design", "session_name": "架构评审群", "is_group": True},
        connector="community-im/demo",
    )
    # Feed surface item under same source MUST NOT be counted as chat messages
    _ingest_raw(
        store,
        source="im.team_demo",
        kind="article_read",
        source_id="im_art1",
        actor="self",
        text="我们决定阅读一篇长文章，作为 feed surface 样本不应混入私聊扫描。",
        t_start=ts - 80_000,
        context={"session_id": "sess_design", "session_name": "架构评审群"},
        connector="community-im/demo",
    )
    # Another session under the same IM source
    im_other = _ingest_raw(
        store,
        source="im.team_demo",
        kind="direct_message",
        source_id="im_other_1",
        actor="Carol",
        text="以后每周一上午十点固定同步发布清单，不要临时变更。",
        t_start=ts - 70_000,
        context={"session_id": "sess_other", "session_name": "发布协调", "is_group": False},
        connector="community-im/demo",
    )
    # Unrelated core browser raw event + pending episode (must NOT inflate IM pending_episodes)
    br_ev = _ingest_raw(
        store,
        source="browser",
        kind="page_visit",
        source_id="br_1",
        text="Browser page visit",
        t_start=ts - 60_000,
    )

    # Replace any auto-created episodes with deterministic test episodes for sess_design, sess_other, skipped, and browser
    with store._tx(True) as conn:
        conn.execute("DELETE FROM episode_events")
        conn.execute("DELETE FROM episodes")
        conn.execute(
            """INSERT INTO episodes(id, title, summary, primary_source, project, t_start, t_end, status, privacy_tier, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'pending_curation', 'shareable', ?, ?)""",
            ("ep_im_design", "架构评审讨论", "讨论架构方案", "im.team_demo", "demo-proj", ts - 180_000, ts - 90_000, ts, ts),
        )
        conn.executemany(
            "INSERT INTO episode_events(episode_id, raw_id) VALUES (?, ?)",
            [("ep_im_design", im_ev1), ("ep_im_design", im_ev2)],
        )
        conn.execute(
            """INSERT INTO episodes(id, title, summary, primary_source, project, t_start, t_end, status, privacy_tier, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'skipped_low_signal', 'shareable', ?, ?)""",
            ("ep_im_skipped", "低信号寒暄", "寒暄消息", "im.team_demo", "demo-proj", ts - 95_000, ts - 90_000, ts, ts),
        )
        conn.execute(
            """INSERT INTO episodes(id, title, summary, primary_source, project, t_start, t_end, status, privacy_tier, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'pending_curation', 'shareable', ?, ?)""",
            ("ep_im_other", "发布协调", "讨论周例会", "im.team_demo", "demo-proj", ts - 70_000, ts - 70_000, ts, ts),
        )
        conn.execute("INSERT INTO episode_events(episode_id, raw_id) VALUES (?, ?)", ("ep_im_other", im_other))
        conn.execute(
            """INSERT INTO episodes(id, title, summary, primary_source, project, t_start, t_end, status, privacy_tier, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'pending_curation', 'shareable', ?, ?)""",
            ("ep_browser_1", "浏览器记录", "浏览网页", "browser", "demo-proj", ts - 60_000, ts - 60_000, ts, ts),
        )
        conn.execute("INSERT INTO episode_events(episode_id, raw_id) VALUES (?, ?)", ("ep_browser_1", br_ev))

    client = TestClient(create_workbench_app(hub_dir))

    # 1. Scoped to single community IM session
    r_sess = client.get(
        "/api/channels/chat/candidates",
        params={"source": "im.team_demo", "session_id": "sess_design", "days": 14},
    )
    assert r_sess.status_code == 200
    d_sess = r_sess.json()
    assert d_sess["scanned_messages"] == 3  # chat_message + im_message + group_message (excludes article_read)
    assert d_sess["pending_episodes"] == 1  # only ep_im_design
    cand_raw_ids = {it["raw_id"] for it in d_sess["items"]}
    assert im_ev1 in cand_raw_ids
    assert im_ev2 in cand_raw_ids

    # 2. Scoped to all sessions of community IM connector
    r_src = client.get(
        "/api/channels/chat/candidates",
        params={"source": "im.team_demo", "days": 14},
    )
    assert r_src.status_code == 200
    d_src = r_src.json()
    assert d_src["scanned_messages"] == 4
    assert d_src["pending_episodes"] == 2  # ep_im_design + ep_im_other (excludes browser)

    # 3. Unscoped (all IM connectors) excludes browser episodes & messages
    r_all = client.get("/api/channels/chat/candidates", params={"days": 14})
    assert r_all.status_code == 200
    d_all = r_all.json()
    assert d_all["scanned_messages"] == 4
    assert d_all["pending_episodes"] == 2
