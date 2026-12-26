"""End-to-end tests for Raw Memory Connector Plugin Protocol v1, packaging, publishing, and UI DOM smoke."""

from __future__ import annotations

import base64
import io
import json
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub.models import RawEventIn
from context_hub.store import HubStore


def test_connector_plugin_protocol_lifecycle_pack_upload_and_registry(tmp_path: Path) -> None:
    """Verify core neutrality + scaffold -> validate -> pack -> Zip-Slip guard -> upload -> daemon/action -> registry -> uninstall."""
    hub_dir = tmp_path / "hub_plugins"
    HubStore(hub_dir)
    client = TestClient(create_workbench_app(hub_dir))

    # 1. Core Workbench MUST NOT hardcode third-party IM platforms in default channel list
    st0 = client.get("/api/channels/status").json()
    core_sources = {c["source"] for c in st0["channels"]}
    assert "browser" in core_sources
    assert "window" in core_sources
    assert "wechat" not in core_sources
    assert "im.lark" not in core_sources

    # 2. Scaffold a brand-new community connector plugin via API
    src_plugin_dir = tmp_path / "dev_plugins" / "rawmemory-connector-demo"
    r_scaf = client.post(
        "/api/plugins/scaffold",
        json={
            "target_dir": str(src_plugin_dir),
            "plugin_id": "rawmemory-connector-demo",
            "name": "Demo Community IM",
            "source_namespace": "im.demo",
            "author": "Test Community",
        },
    )
    assert r_scaf.status_code == 200
    assert (src_plugin_dir / "manifest.json").is_file()
    assert (src_plugin_dir / "scripts" / "sync.py").is_file()

    # Add a safe mock daemon + custom echo action + multi-surface views to manifest.json
    manifest_path = src_plugin_dir / "manifest.json"
    manifest_obj = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_obj["ui_views"] = ["im_threads", "social_feed", "article_reader"]
    manifest_obj["daemon"] = {
        "command": [sys.executable, "-c", "import time; print('DAEMON_READY', flush=True); time.sleep(60)"],
        "args": [],
        "permissions_hint": "No special OS permissions required for demo daemon.",
        "auto_start": False,
    }
    manifest_obj["actions"] = [
        {
            "id": "ping_demo",
            "label": "Run Ping Action",
            "description": "Verify action execution and placeholder interpolation",
            "command": [sys.executable, "-c", "import sys; print('ACTION_OK:' + '|'.join(sys.argv[1:]))"],
            "args": ["{workbench_url}", "{data_dir}"],
        }
    ]
    manifest_path.write_text(json.dumps(manifest_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # 3. Validate plugin directory -> 0 errors
    r_val = client.post("/api/plugins/validate", json={"dir_path": str(src_plugin_dir)})
    assert r_val.status_code == 200
    assert r_val.json()["ok"] is True
    assert r_val.json()["errors"] == []

    # 4. Pack plugin directory -> .rmplugin + SHA-256 + registry-entry.json
    r_pack = client.post("/api/plugins/pack", json={"dir_path": str(src_plugin_dir)})
    assert r_pack.status_code == 200
    pack_data = r_pack.json()
    assert pack_data["ok"] is True
    pkg_path = Path(pack_data["package_path"])
    assert pkg_path.is_file()
    assert pkg_path.name == "rawmemory-connector-demo-v0.1.0.rmplugin"
    assert len(pack_data["sha256"]) == 64
    assert (src_plugin_dir / "dist" / "registry-entry.json").is_file()
    assert pack_data["registry_entry"]["sha256"] == pack_data["sha256"]

    # 5. Zip-Slip security guard MUST reject malicious archive paths
    evil_buf = io.BytesIO()
    with zipfile.ZipFile(evil_buf, "w") as zf:
        zf.writestr("../escape.txt", "should never be extracted")
        zf.writestr("manifest.json", manifest_path.read_text(encoding="utf-8"))
    r_evil = client.post(
        "/api/plugins/install/upload",
        json={
            "filename": "evil.rmplugin",
            "content_b64": base64.b64encode(evil_buf.getvalue()).decode("ascii"),
        },
    )
    assert r_evil.status_code == 400
    assert not (hub_dir / "plugins" / "escape.txt").exists()

    # 6. Upload & install valid .rmplugin package
    r_up = client.post(
        "/api/plugins/install/upload",
        json={
            "filename": pkg_path.name,
            "content_b64": base64.b64encode(pkg_path.read_bytes()).decode("ascii"),
        },
    )
    assert r_up.status_code == 200
    installed = r_up.json()["plugin"]
    assert installed["id"] == "rawmemory-connector-demo"
    assert installed["source_namespace"] == "im.demo"
    assert installed["enabled"] is False
    enable = client.post("/api/plugins/rawmemory-connector-demo/enable", json={"enabled": True})
    assert enable.status_code == 200

    # 7. Enabled plugin dynamically injects into GET /api/channels/status
    st1 = client.get("/api/channels/status").json()
    plugin_ch = next((c for c in st1["channels"] if c["source"] == "im.demo"), None)
    assert plugin_ch is not None
    assert plugin_ch["is_plugin"] is True
    assert plugin_ch["plugin_id"] == "rawmemory-connector-demo"
    assert "im_threads" in plugin_ch["ui_views"]

    # 8. Dynamic settings_schema config read/write
    r_cfg_set = client.post(
        "/api/plugins/rawmemory-connector-demo/config",
        json={"config": {"enabled_auto_sync": False, "custom_tag": "lab"}},
    )
    assert r_cfg_set.status_code == 200
    r_cfg_get = client.get("/api/plugins/rawmemory-connector-demo/config")
    assert r_cfg_get.status_code == 200
    assert r_cfg_get.json()["config"]["enabled_auto_sync"] is False
    assert r_cfg_get.json()["config"]["custom_tag"] == "lab"

    # 9. Independent plugin daemon start -> running -> stop
    r_start = client.post("/api/plugins/rawmemory-connector-demo/daemon/start")
    assert r_start.status_code == 200
    assert r_start.json()["running"] is True
    assert int(r_start.json()["pid"]) > 0
    try:
        r_pl = client.get("/api/plugins").json()
        pl_entry = next(p for p in r_pl["plugins"] if p["id"] == "rawmemory-connector-demo")
        assert pl_entry["daemon_status"]["running"] is True
    finally:
        r_stop = client.post("/api/plugins/rawmemory-connector-demo/daemon/stop")
        assert r_stop.status_code == 200
        assert r_stop.json()["running"] is False

    # 10. Custom plugin action execution with placeholder interpolation
    r_act = client.post("/api/plugins/rawmemory-connector-demo/action/ping_demo")
    assert r_act.status_code == 200
    act_body = r_act.json()
    assert act_body["ok"] is True
    assert "ACTION_OK:http://127.0.0.1:8765|" in act_body["stdout"]
    assert str(hub_dir) in act_body["stdout"]

    # 11. Community Registry subscription -> catalog fetch -> unsubscribe
    reg_file = tmp_path / "community_registry.json"
    reg_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "name": "Test Community Registry",
                "description": "Local fixture registry",
                "plugins": [pack_data["registry_entry"]],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    r_reg_add = client.post("/api/plugins/registries", json={"url": str(reg_file), "name": "Test Registry"})
    assert r_reg_add.status_code == 200
    assert r_reg_add.json()["registry"]["plugin_count"] == 1

    r_cat = client.get("/api/plugins/registries/catalog", params={"url": str(reg_file)})
    assert r_cat.status_code == 200
    assert len(r_cat.json()["plugins"]) == 1
    assert r_cat.json()["plugins"][0]["id"] == "rawmemory-connector-demo"

    r_reg_del = client.delete("/api/plugins/registries", params={"url": str(reg_file)})
    assert r_reg_del.status_code == 200
    assert r_reg_del.json()["registries"] == []

    # 12. Disable hides plugin from active channels; uninstall removes it cleanly
    r_dis = client.post("/api/plugins/rawmemory-connector-demo/enable", json={"enabled": False})
    assert r_dis.status_code == 200
    st2 = client.get("/api/channels/status").json()
    assert all(c["source"] != "im.demo" for c in st2["channels"])

    r_uninst = client.delete("/api/plugins/rawmemory-connector-demo")
    assert r_uninst.status_code == 200
    assert r_uninst.json()["uninstalled"] == "rawmemory-connector-demo"
    assert client.get("/api/plugins").json()["plugins"] == []


def test_workbench_session_merge_and_dom_smoke(tmp_path: Path) -> None:
    """Verify generic session merging, Workbench UI purity, and full JSDOM rendering across all studio views."""
    hub_dir = tmp_path / "hub_dom"
    store = HubStore(hub_dir)
    now = int(time.time() * 1000)

    # Seed two sessions under a generic connector namespace `im.demo` and merge them
    store.ingest_event(
        RawEventIn(
            source="im.demo",
            kind="message",
            t_start=now - 20_000,
            actor="FriendOld",
            content={"title": "hist", "text": "历史导出消息"},
            context={"session_id": "hist_person_a", "session_name": "历史导入A", "is_group": False},
            provenance={"connector": "rawmemory-connector-demo", "source_id": "hist-1"},
            privacy={"tier": "shareable"},
        )
    )
    store.ingest_event(
        RawEventIn(
            source="im.demo",
            kind="visible_message",
            t_start=now - 10_000,
            actor="FriendNew",
            content={"title": "live", "text": "实时新消息"},
            context={"session_id": "live_alias_0001", "session_name": "新备注名abc", "is_group": False},
            provenance={"connector": "rawmemory-connector-demo", "source_id": "live-1"},
            privacy={"tier": "local_only"},
        )
    )

    client = TestClient(create_workbench_app(hub_dir))

    # Install a demo plugin for `im.demo` so JSDOM exercises both core views AND generic plugin workspace!
    src_plugin_dir = tmp_path / "dom_plugin"
    client.post(
        "/api/plugins/scaffold",
        json={
            "target_dir": str(src_plugin_dir),
            "plugin_id": "rawmemory-connector-demo",
            "name": "Demo Community IM",
            "source_namespace": "im.demo",
            "author": "Test Community",
        },
    )
    r_inst = client.post("/api/plugins/install/url", json={"url": str(src_plugin_dir)})
    assert r_inst.status_code == 200

    # Merge the two sessions cleanly
    r_merge = client.post(
        "/api/channels/chat/merge",
        json={
            "source_session_id": "live_alias_0001",
            "target_session_id": "hist_person_a",
            "display_name": "统一联系人名",
        },
    )
    assert r_merge.status_code == 200
    mb = r_merge.json()
    assert mb["ok"] is True
    assert mb["moved_messages"] == 1
    assert mb["allowlist"]["session_aliases"]["live_alias_0001"] == "hist_person_a"
    assert mb["allowlist"]["session_display_names"]["hist_person_a"] == "统一联系人名"

    st_after = client.get("/api/channels/status").json()
    assert len(st_after["im_sessions"]) == 1
    assert st_after["im_sessions"][0]["session_id"] == "hist_person_a"
    assert st_after["im_sessions"][0]["session_name"] == "统一联系人名"
    assert st_after["im_sessions"][0]["message_count"] == 2

    # Core HTML shell MUST be 100% platform-neutral (zero hardcoded WeChat / Lark brand strings)
    wb_html = client.get("/").text
    lower_html = wb_html.casefold()
    assert "wechat" not in lower_html
    assert "微信" not in wb_html
    assert "renderPlugins" in wb_html
    assert "renderAgents" in wb_html

    # Full Node JSDOM smoke test across Today, Agents, Connectors (all 3 tabs), Installed Plugin workspace, and Cmd+K
    ext_dir = Path(__file__).resolve().parent.parent / "extensions" / "browser"
    if shutil.which("node") and (ext_dir / "node_modules" / "jsdom").is_dir():
        wb_timeline = client.get("/api/timeline/memory?range=all").json()
        wb_cmd = client.get("/api/command/search?q=").json()
        wb_overview = client.get("/api/debug/overview").json()
        wb_bench = client.get("/api/debug/benchmarks").json()
        wb_vault = client.get("/api/vault/status").json()
        wb_agents = client.get("/api/agents/status").json()
        wb_plugins = client.get("/api/plugins").json()
        wb_feeds = client.get("/api/channels/chat/feeds?source=im.demo").json()
        wb_pconfig = client.get("/api/plugins/rawmemory-connector-demo/config").json()
        wb_candidates = client.get("/api/channels/chat/candidates?source=im.demo").json()

        dom_script = (
            "const { JSDOM } = require('jsdom');\n"
            "const fs = require('fs');\n"
            "const data = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));\n"
            "(async () => {\n"
            "  const errs = [];\n"
            "  const dom = new JSDOM(data.html, {\n"
            "    url: 'http://127.0.0.1:8765/',\n"
            "    runScripts: 'dangerously',\n"
            "    beforeParse(win) {\n"
            "      win.matchMedia = () => ({ matches: false, addListener() {}, removeListener() {} });\n"
            "      win.fetch = async (u) => ({ ok: true, json: async () => data.api[String(u).split('?')[0]] || { items: [] } });\n"
            "      win.addEventListener('error', (e) => errs.push(String(e.error || e.message)));\n"
            "      win.addEventListener('unhandledrejection', (e) => errs.push(String(e.reason)));\n"
            "    }\n"
            "  });\n"
            "  await new Promise(r => setTimeout(r, 150));\n"
            "  const todayLen = (dom.window.document.getElementById('tab-today')?.innerHTML || '').length;\n"
            "  dom.window.eval('switchTab(\"agents\");');\n"
            "  await new Promise(r => setTimeout(r, 60));\n"
            "  const agLen = (dom.window.document.getElementById('tab-agents')?.innerHTML || '').length;\n"
            "  dom.window.eval('switchTab(\"plugins\"); STATE.pluginsSub=\"installed\"; renderPlugins(); STATE.pluginsSub=\"install\"; renderPlugins(); STATE.pluginsSub=\"author\"; renderPlugins();');\n"
            "  await new Promise(r => setTimeout(r, 60));\n"
            "  const plLen = (dom.window.document.getElementById('tab-plugins')?.innerHTML || '').length;\n"
            "  dom.window.eval('switchTab(\"channels\", \"im.demo\");');\n"
            "  await new Promise(r => setTimeout(r, 80));\n"
            "  dom.window.eval('STATE.showChatConfig = true; renderChannels(); openCmdK();');\n"
            "  dom.window.eval('STATE.showChatConfig = false; toggleBatchMode(); batchSelectPreset(\"im.demo\", \"visible\"); toggleBatchMode();');\n"
            "  dom.window.eval('STATE.showChatDistill = true; STATE.distillData = {items:[], scanned_messages:2, pending_episodes:0}; STATE.distillChecked = {}; renderChannels();');\n"
            "  const chLen = (dom.window.document.getElementById('tab-channels')?.innerHTML || '').length;\n"
            "  const sbLen = (dom.window.document.getElementById('sidebarNav')?.innerHTML || '').length;\n"
            "  if (errs.length || todayLen < 400 || agLen < 600 || plLen < 600 || chLen < 800 || sbLen < 300) {\n"
            "    console.error({ errs, todayLen, agLen, plLen, chLen, sbLen });\n"
            "    process.exit(1);\n"
            "  }\n"
            "})();\n"
        )
        payload_path = tmp_path / "wb_dom_payload.json"
        payload_path.write_text(
            json.dumps(
                {
                    "html": wb_html,
                    "api": {
                        "/api/timeline/memory": wb_timeline,
                        "/api/command/search": wb_cmd,
                        "/api/channels/status": st_after,
                        "/api/debug/overview": wb_overview,
                        "/api/debug/benchmarks": wb_bench,
                        "/api/vault/status": wb_vault,
                        "/api/agents/status": wb_agents,
                        "/api/plugins": wb_plugins,
                        "/api/channels/chat/feeds": wb_feeds,
                        "/api/plugins/rawmemory-connector-demo/config": wb_pconfig,
                        "/api/channels/chat/candidates": wb_candidates,
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        subprocess.run(
            ["node", "-e", dom_script, str(payload_path)],
            cwd=str(ext_dir),
            check=True,
            timeout=15.0,
        )


def test_chat_known_sessions_batch_allow_dedupe_and_distill(tmp_path: Path) -> None:
    """Verify fast known-sessions API, batch allow/project binding, cross-channel dedupe, and evidence-gated distillation."""
    hub_dir = tmp_path / "hub_chat_upgrades"
    store = HubStore(hub_dir)
    now = int(time.time() * 1000)

    def _add(
        *,
        kind: str,
        sid: str,
        sname: str,
        actor: str,
        text: str,
        t_offset_ms: int,
        source_id: str,
        is_group: bool = True,
    ) -> str:
        res = store.ingest_event(
            RawEventIn(
                source="im.demo",
                kind=kind,
                t_start=now - t_offset_ms,
                actor=actor,
                content={"title": sname, "text": text},
                context={"session_id": sid, "session_name": sname, "is_group": is_group},
                provenance={"connector": "rawmemory-connector-demo", "source_id": source_id},
                privacy={"tier": "shareable", "device_bound": True},
            )
        )
        return str(res["event"]["id"])

    # Session 1: cross-channel OCR vs Notification + truncated banner + repeated banner + legitimate short replies
    id_vis_dec = _add(
        kind="visible_message",
        sid="sess_alpha",
        sname="项目核心群",
        actor="Alice",
        text="我们最终方案拍板：全部迁移到独立连接器插件协议 v1，主引擎零硬编码。",
        t_offset_ms=500_000,
        source_id="vis-dec-1",
    )
    _add(
        kind="notification_message",
        sid="sess_alpha",
        sname="项目核心群",
        actor="Alice",
        text="我们最终方案拍板：全部迁移到独立连接器插件协议 v1，主引擎零硬编码。",
        t_offset_ms=495_000,
        source_id="notif-dec-dup",
    )
    _add(
        kind="notification_message",
        sid="sess_alpha",
        sname="项目核心群",
        actor="Alice",
        text="我们最终方案拍板：全部迁移到独立连接器插件...",
        t_offset_ms=480_000,
        source_id="notif-dec-trunc",
    )
    id_vis_comm = _add(
        kind="visible_message",
        sid="sess_alpha",
        sname="项目核心群",
        actor="Bob",
        text="明天下午三点拉会评审 v0.4.1 发布清单并确认上线排期",
        t_offset_ms=400_000,
        source_id="vis-comm-1",
    )
    _add(
        kind="notification_message",
        sid="sess_alpha",
        sname="项目核心群",
        actor="Bob",
        text="[2条] Bob: 明天下午三点拉会评审 v0.4.1 发布清单并确认上线排期",
        t_offset_ms=395_000,
        source_id="notif-comm-dup",
    )
    # Legitimate short reply repeated > 3 minutes later should NOT be deleted
    _add(
        kind="visible_message",
        sid="sess_alpha",
        sname="项目核心群",
        actor="self",
        text="好的",
        t_offset_ms=300_000,
        source_id="ok-1",
    )
    _add(
        kind="visible_message",
        sid="sess_alpha",
        sname="项目核心群",
        actor="self",
        text="好的",
        t_offset_ms=60_000,
        source_id="ok-2",
    )

    # Session 2: workflow + shared link fact
    _add(
        kind="visible_message",
        sid="sess_beta",
        sname="研发文档同步",
        actor="Carol",
        text="上线前必须按标准流程检查：先跑 ruff 和 pytest，再构建独立插件包。",
        t_offset_ms=250_000,
        source_id="vis-wf-1",
        is_group=False,
    )
    _add(
        kind="visible_message",
        sid="sess_beta",
        sname="研发文档同步",
        actor="Carol",
        text="新的接口规范文档地址在这里 https://example.com/plugin-protocol-v1",
        t_offset_ms=200_000,
        source_id="vis-url-1",
        is_group=False,
    )

    client = TestClient(create_workbench_app(hub_dir))

    # 1. Fast known-sessions endpoint
    r_known = client.get("/api/channels/chat/sessions/known", params={"source": "im.demo"})
    assert r_known.status_code == 200
    known = r_known.json()
    assert known["count"] == 2
    assert {s["session_id"] for s in known["sessions"]} == {"sess_alpha", "sess_beta"}

    # 2. Dry-run dedupe detects exact 3 duplicates (exact notif + truncated notif + actor-prefixed notif)
    r_dry = client.post("/api/channels/chat/dedupe", json={"source": "im.demo", "window_minutes": 60, "dry_run": True})
    assert r_dry.status_code == 200
    dry = r_dry.json()
    assert dry["duplicates_found"] == 3
    assert dry["deleted"] == 0

    # Real dedupe deletes those 3 notification echoes while preserving both visible_message records and both short "好的" replies
    r_dedupe = client.post("/api/channels/chat/dedupe", json={"source": "im.demo", "window_minutes": 60, "dry_run": False})
    assert r_dedupe.status_code == 200
    dd = r_dedupe.json()
    assert dd["deleted"] == 3
    assert dd["by_kind_deleted"].get("notification_message") == 3
    assert dd["sessions_cleaned"] == 1

    msgs_alpha = client.get("/api/channels/chat/session/sess_alpha/messages?limit=30").json()["items"]
    assert len(msgs_alpha) == 4  # vis_dec + vis_comm + two "好的"
    alpha_ids = {m["id"] for m in msgs_alpha}
    assert id_vis_dec in alpha_ids
    assert id_vis_comm in alpha_ids

    # Batch assignment has no grant side effect, the old route is retired.
    r_batch = client.post(
        "/api/channels/chat/batch-allow",
        json={
            "session_ids": ["sess_alpha", "sess_beta"],
            "allow": True,
            "tier": "shareable",
            "project": "raw-memory",
        },
    )
    assert r_batch.status_code == 410
    r_batch = client.post("/api/channels/chat/project", json={
        "session_ids": ["sess_alpha", "sess_beta"], "project": "raw-memory", "source": "im.demo",
    })
    assert r_batch.status_code == 200
    bb = r_batch.json()
    assert bb["updated_sessions"] == 2
    assert bb["updated_messages"] == 6
    known_after = client.get("/api/channels/chat/sessions/known", params={"source": "im.demo"}).json()["sessions"]
    assert all(s["privacy_tier"] == "shareable" and s["project"] == "raw-memory" for s in known_after)

    # 4. Zero-LLM high-signal candidate extraction
    r_cand = client.get("/api/channels/chat/candidates", params={"source": "im.demo", "days": 14})
    assert r_cand.status_code == 200
    cands = r_cand.json()
    found_kinds = {c["target_type"] for c in cands["items"]}
    assert {"decision", "commitment", "workflow", "fact"}.issubset(found_kinds)
    dec_cand = next(c for c in cands["items"] if c["raw_id"] == id_vis_dec)
    comm_cand = next(c for c in cands["items"] if c["raw_id"] == id_vis_comm)
    assert dec_cand["target_type"] == "decision"
    assert comm_cand["target_type"] == "commitment"

    # 5. Evidence-gated distillation into L3 Decision + Memory
    r_distill = client.post(
        "/api/channels/chat/distill",
        json={
            "mark_episodes_curated": True,
            "items": [
                {
                    "target_type": "decision",
                    "title": dec_cand["title"],
                    "body": dec_cand["body"],
                    "evidence_ids": dec_cand["evidence_ids"],
                    "scope": "project",
                    "project": "raw-memory",
                    "privacy_tier": "shareable",
                    "tags": ["chat-distilled"],
                },
                {
                    "target_type": "commitment",
                    "title": comm_cand["title"],
                    "body": comm_cand["body"],
                    "evidence_ids": comm_cand["evidence_ids"],
                    "scope": "project",
                    "project": "raw-memory",
                    "privacy_tier": "shareable",
                    "tags": ["chat-distilled"],
                },
            ],
        },
    )
    assert r_distill.status_code == 200
    dres = r_distill.json()
    assert dres["ok"] is True
    assert dres["created_count"] == 2
    assert {c["artifact_type"] for c in dres["created"]} == {"decision", "memory"}

    # Already-curated raw_ids MUST NOT appear again on the next candidate scan!
    r_cand2 = client.get("/api/channels/chat/candidates", params={"source": "im.demo", "days": 14}).json()
    remaining_ids = {c["raw_id"] for c in r_cand2["items"]}
    assert id_vis_dec not in remaining_ids
    assert id_vis_comm not in remaining_ids

    # Distilled decision & commitment MUST appear in /api/timeline/memory with real evidence provenance!
    tl = client.get("/api/timeline/memory?range=all").json()
    tl_ids = {it["id"] for it in tl["items"]}
    for c in dres["created"]:
        assert c["id"] in tl_ids
    assert tl["summary"]["decisions_active"] >= 1
    assert tl["summary"]["memories_active"] >= 1


def test_raw_stream_plugin_reserved_slot_override_and_conformance_harness(tmp_path: Path) -> None:
    """Verify non-IM raw_stream plugins override reserved core slots, support privacy/promote/delete, and pass conformance."""
    hub_dir = tmp_path / "hub_raw_stream"
    HubStore(hub_dir)
    client = TestClient(create_workbench_app(hub_dir))

    # Build a clean idempotent raw_stream plugin claiming reserved slot `notes.obsidian`
    pdir = tmp_path / "rawmemory-connector-notes-demo"
    (pdir / "scripts").mkdir(parents=True)
    (pdir / "fixtures").mkdir(parents=True)
    (pdir / "fixtures" / "sample.md").write_text("# Design Note\n\nAlways verify plugins in a sandbox.\n", encoding="utf-8")
    (pdir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "rawmemory-connector-notes-demo",
                "name": "Notes Demo Connector",
                "version": "0.1.0",
                "author": "Community",
                "description": "Demo raw_stream notes connector",
                "disclaimer": "Community connector",
                "source_namespace": "notes.obsidian",
                "icon": "doc",
                "default_privacy": "shareable",
                "ui_views": ["raw_stream"],
                "actions": [
                    {
                        "id": "sync",
                        "label": "Sync Notes",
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
        """import json, os, time, urllib.request
from pathlib import Path

wb = os.environ["RAW_MEMORY_WORKBENCH_URL"].rstrip("/")
fdir = Path(os.environ.get("RAW_MEMORY_FIXTURE_DIR") or (Path(__file__).resolve().parent.parent / "fixtures"))
events = []
for md in sorted(fdir.glob("*.md")):
    text = md.read_text(encoding="utf-8")
    events.append({
        "source": "notes.obsidian",
        "kind": "note",
        "t_start": int(md.stat().st_mtime * 1000),
        "actor": "owner",
        "project": "demo-notes",
        "content": {"title": md.stem, "text": text, "tags": ["fixture"]},
        "context": {"path": md.name},
        "provenance": {"connector": "rawmemory-connector-notes-demo", "source_id": f"note:{md.name}"},
        "privacy": {"tier": "shareable"},
    })
req = urllib.request.Request(
    f"{wb}/api/v2/events/batch",
    data=json.dumps({"events": events}).encode("utf-8"),
    headers={"Content-Type": "application/json"},
    method="POST",
)
with urllib.request.urlopen(req, timeout=10) as r:
    print(r.read().decode("utf-8"))
""",
        encoding="utf-8",
    )

    # 1. Conformance harness MUST pass static + sandbox pass1 + 2-pass idempotency
    r_ver = client.post("/api/plugins/verify", json={"dir_path": str(pdir)})
    assert r_ver.status_code == 200
    ver = r_ver.json()
    assert ver["ok"] is True, ver
    assert ver["metrics"]["pass1_created"] == 1
    assert ver["metrics"]["pass2_created"] == 0

    # 2. Installing the plugin MUST promote/replace the core reserved `notes.obsidian` slot
    r_inst = client.post("/api/plugins/install/url", json={"url": str(pdir)})
    assert r_inst.status_code == 200
    st = client.get("/api/channels/status").json()
    note_channels = [c for c in st["channels"] if c["source"] == "notes.obsidian"]
    assert len(note_channels) == 1
    assert note_channels[0]["is_plugin"] is True
    assert note_channels[0]["plugin_id"] == "rawmemory-connector-notes-demo"

    # 3. Ingest an event and test raw_stream listing, privacy toggle, promote to L3 memory, and delete
    ev_resp = client.post(
        "/api/v2/events/batch",
        json={
            "events": [
                {
                    "source": "notes.obsidian",
                    "kind": "note",
                    "t_start": int(time.time() * 1000),
                    "actor": "owner",
                    "project": "demo-notes",
                    "content": {"title": "Architecture Note", "text": "Use open plugin protocol for all connectors.", "tags": ["arch"]},
                    "provenance": {"connector": "rawmemory-connector-notes-demo", "source_id": "note:arch"},
                    "privacy": {"tier": "local_only"},
                }
            ]
        },
    )
    assert ev_resp.status_code == 201

    stream = client.get("/api/channels/source/notes.obsidian/events").json()
    assert stream["total"] == 1
    assert stream["by_kind"]["note"] == 1
    ev_id = stream["items"][0]["id"]

    # Old clients cannot unlock pre-existing records.
    before = stream["items"][0]["privacy_tier"]
    assert client.post("/api/channels/source/event/privacy", json={"event_id": ev_id, "tier": "shareable"}).status_code == 410
    assert client.get("/api/channels/source/notes.obsidian/events").json()["items"][0]["privacy_tier"] == before

    # Promote to L3 memory
    r_prom = client.post(
        "/api/channels/source/event/promote",
        json={
            "event_id": ev_id,
            "target_type": "fact",
            "title": "Architecture Note",
            "body": "Use open plugin protocol for all connectors.",
            "scope": "project",
            "project": "demo-notes",
            "privacy_tier": "shareable",
            "tags": ["arch"],
        },
    )
    assert r_prom.status_code == (403 if before == "local_only" else 200)

    # Delete raw event cleanly
    assert client.delete(f"/api/channels/source/event/{ev_id}").status_code == 200
    assert client.get("/api/channels/source/notes.obsidian/events").json()["total"] == 0

    # 4. Conformance harness MUST reject a plugin leaking a secret or personal home path
    bad_dir = tmp_path / "bad_plugin"
    shutil.copytree(pdir, bad_dir)
    (bad_dir / "scripts" / "leak.py").write_text('TOKEN = "ghp_1234567890abcdefghijklmnop"\n', encoding="utf-8")
    r_bad = client.post("/api/plugins/verify", json={"dir_path": str(bad_dir)})
    assert r_bad.status_code == 200
    assert r_bad.json()["ok"] is False
    assert any("secret" in e for e in r_bad.json()["errors"])


def test_first_party_unified_source_stream_facets_and_voice_upload(tmp_path: Path) -> None:
    """Verify first-party connectors (clipboard, voice) expose rich facets and manual transcript import."""
    hub_dir = tmp_path / "hub_first_party"
    HubStore(hub_dir)
    client = TestClient(create_workbench_app(hub_dir))

    # 1. Seed clipboard code & url events and verify sub-facet breakdown + filtering
    now = int(time.time() * 1000)
    r_ing = client.post(
        "/api/v2/events/batch",
        json={
            "events": [
                {
                    "source": "clipboard",
                    "kind": "copy",
                    "t_start": now,
                    "actor": "owner",
                    "content": {"title": "snippet", "text": "def hello(): return 1", "clip_type": "code"},
                    "context": {"app_bundle": "com.apple.Terminal"},
                    "provenance": {"connector": "clipcontext", "source_id": "clip:1"},
                    "privacy": {"tier": "shareable"},
                },
                {
                    "source": "clipboard",
                    "kind": "copy",
                    "t_start": now - 1000,
                    "actor": "owner",
                    "content": {"title": "docs", "text": "https://example.com", "clip_type": "url", "url": "https://example.com"},
                    "context": {"app_bundle": "com.google.Chrome"},
                    "provenance": {"connector": "clipcontext", "source_id": "clip:2"},
                    "privacy": {"tier": "local_only"},
                },
            ]
        },
    )
    assert r_ing.status_code == 201
    res_all = client.get("/api/channels/source/clipboard/events").json()
    assert res_all["total"] == 2
    assert res_all["by_sub"]["code"] == 1
    assert res_all["by_sub"]["url"] == 1

    res_code = client.get("/api/channels/source/clipboard/events?sub=code").json()
    assert len(res_code["items"]) == 1
    assert res_code["items"][0]["clip_type"] == "code"
    assert res_code["items"][0]["app_bundle"] == "com.apple.Terminal"

    # 2. Voice transcript upload immediately creates a voice/transcript_segment event
    r_up = client.post(
        "/api/channels/voice/upload",
        json={
            "filename": "standup-notes.md",
            "content": "Decided to unify first-party and community connectors under one 3-column reader.",
            "privacy_tier": "shareable",
        },
    )
    assert r_up.status_code == 200
    assert r_up.json()["mode"] == "transcript"
    assert r_up.json()["created"] == 1

    res_voice = client.get("/api/channels/source/voice/events").json()
    assert res_voice["total"] == 1
    assert res_voice["items"][0]["asr_engine"] == "manual_import"

    # 3. Reveal path MUST reject arbitrary non-allowlisted targets with 422
    r_bad_path = client.post("/api/channels/reveal-path", json={"target": "/etc/passwd"})
    assert r_bad_path.status_code == 422


def _make_zip_from_dir(src_dir: Path, *, extra_symlink: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for item in sorted(src_dir.rglob("*")):
            if item.is_file():
                zf.write(item, item.relative_to(src_dir))
        if extra_symlink:
            zinfo = zipfile.ZipInfo(extra_symlink)
            zinfo.create_system = 3
            zinfo.external_attr = (0o120777 << 16)
            zf.writestr(zinfo, "/etc/passwd")
    return buf.getvalue()


def test_scaffold_plugin_passes_conformance_verify(tmp_path: Path) -> None:
    """Freshly scaffolded plugins MUST pass verify_plugin_conformance including 2-pass idempotency."""
    from context_eval.plugin_conformance import verify_plugin_conformance
    from context_eval.plugin_manager import PluginManager

    pdir = tmp_path / "rawmemory-connector-starter"
    res_scaf = PluginManager.scaffold_plugin(
        pdir,
        plugin_id="rawmemory-connector-starter",
        name="Starter Connector",
        source_namespace="notes.starter",
        author="Community",
    )
    assert res_scaf["ok"] is True
    assert (pdir / "fixtures" / "sample.json").is_file()

    ver = verify_plugin_conformance(pdir, run_fixture_sync=True, timeout_s=15.0)
    assert ver["ok"] is True, ver
    assert ver["metrics"]["pass1_created"] == 1
    assert ver["metrics"]["pass2_created"] == 0


def test_plugin_install_security_sha256_namespaces_symlink_and_zipbomb(tmp_path: Path, monkeypatch) -> None:
    """Enforce SHA-256 verification, core/duplicate namespace blocks, ZIP symlink rejection, and zip-bomb caps."""
    import pytest

    import context_eval.plugin_manager as pm_mod
    from context_eval.plugin_manager import PluginManager

    mgr = PluginManager(tmp_path / "hub_sec_plug")
    src = tmp_path / "src_ok"
    PluginManager.scaffold_plugin(
        src,
        plugin_id="rawmemory-connector-alpha",
        name="Alpha Connector",
        source_namespace="notes.alpha",
    )
    pack = PluginManager.pack_plugin_dir(src)
    pkg_path = Path(pack["package_path"])
    pkg_bytes = pkg_path.read_bytes()
    good_sha = pack["sha256"]

    # 1. SHA-256 mismatch MUST fail closed; valid expected_sha256 succeeds and records sha256_verified=True
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        mgr.install_from_zip_bytes(pkg_bytes, expected_sha256="0" * 64)
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        mgr.install_from_url(str(pkg_path), expected_sha256="f" * 64)
    with pytest.raises(ValueError, match="expected_sha256"):
        mgr.install_from_url(str(src), expected_sha256=good_sha)

    installed = mgr.install_from_url(str(pkg_path), expected_sha256=good_sha)
    assert installed["id"] == "rawmemory-connector-alpha"
    assert installed["sha256"] == good_sha
    assert installed["sha256_verified"] is True

    # 2. Core namespace hijack MUST be blocked in validate, zip install, and local-dir install
    core_dir = tmp_path / "src_core_hijack"
    PluginManager.scaffold_plugin(
        core_dir,
        plugin_id="rawmemory-connector-evil-core",
        name="Core Hijack",
        source_namespace="ai_chat",
    )
    val_core = PluginManager.validate_plugin_dir(core_dir)
    assert val_core["ok"] is False
    assert any("core channel" in e for e in val_core["errors"])
    with pytest.raises(ValueError, match="core channel"):
        mgr.install_from_local_dir(core_dir)
    with pytest.raises(ValueError, match="core channel"):
        mgr.install_from_zip_bytes(_make_zip_from_dir(core_dir))

    # 3. Duplicate source_namespace across DIFFERENT plugin IDs MUST be blocked (same-ID upgrade still allowed)
    dup_dir = tmp_path / "src_dup_ns"
    PluginManager.scaffold_plugin(
        dup_dir,
        plugin_id="rawmemory-connector-beta",
        name="Beta Collision",
        source_namespace="notes.alpha",
    )
    with pytest.raises(ValueError, match="already claimed"):
        mgr.install_from_local_dir(dup_dir)
    with pytest.raises(ValueError, match="already claimed"):
        mgr.install_from_zip_bytes(_make_zip_from_dir(dup_dir))
    # Same-ID re-install/upgrade succeeds
    reinstalled = mgr.install_from_zip_bytes(pkg_bytes, expected_sha256=good_sha)
    assert reinstalled["id"] == "rawmemory-connector-alpha"

    # 4. ZIP symlink entry MUST be rejected
    sym_bytes = _make_zip_from_dir(src, extra_symlink="scripts/leak_link")
    with pytest.raises(ValueError, match="Symlink"):
        mgr.install_from_zip_bytes(sym_bytes)

    # 5. Zip-bomb uncompressed byte limit & file-count limit MUST be enforced
    bomb_src = tmp_path / "src_bomb"
    PluginManager.scaffold_plugin(
        bomb_src,
        plugin_id="rawmemory-connector-bomb",
        name="Bomb Test",
        source_namespace="notes.bomb",
    )
    (bomb_src / "payload.txt").write_text("A" * 2048, encoding="utf-8")
    bomb_bytes = _make_zip_from_dir(bomb_src)
    monkeypatch.setattr(pm_mod, "MAX_UNCOMPRESSED_BYTES", 1024)
    with pytest.raises(ValueError, match="uncompressed size"):
        mgr.install_from_zip_bytes(bomb_bytes)
    monkeypatch.setattr(pm_mod, "MAX_UNCOMPRESSED_BYTES", 150 * 1024 * 1024)
    monkeypatch.setattr(pm_mod, "MAX_ARCHIVE_FILES", 2)
    with pytest.raises(ValueError, match="file count"):
        mgr.install_from_zip_bytes(bomb_bytes)


def test_plugin_upgrade_preserves_checkpoint_and_state_dir(tmp_path: Path) -> None:
    """Upgrading a plugin via zip or local dir MUST preserve checkpoint.json and persistent plugin_state/<id>."""
    from context_eval.plugin_manager import PluginManager

    mgr = PluginManager(tmp_path / "hub_upgrade")
    src = tmp_path / "plug_v1"
    PluginManager.scaffold_plugin(
        src,
        plugin_id="rawmemory-connector-stateful",
        name="Stateful Connector",
        source_namespace="notes.stateful",
    )
    v1_pack = PluginManager.pack_plugin_dir(src)
    mgr.install_from_zip_bytes(Path(v1_pack["package_path"]).read_bytes())

    ckpt_path = mgr.plugins_dir / "rawmemory-connector-stateful" / "checkpoint.json"
    ckpt_path.write_text(json.dumps({"cursor": "rev-42"}), encoding="utf-8")
    state_file = mgr.resolve_state_dir("rawmemory-connector-stateful") / "durable.json"
    state_file.write_text(json.dumps({"ok": True}), encoding="utf-8")

    # Upgrade to v0.2.0 via zip
    mpath = src / "manifest.json"
    mobj = json.loads(mpath.read_text(encoding="utf-8"))
    mobj["version"] = "0.2.0"
    mpath.write_text(json.dumps(mobj, indent=2), encoding="utf-8")
    v2_pack = PluginManager.pack_plugin_dir(src)
    up_zip = mgr.install_from_zip_bytes(Path(v2_pack["package_path"]).read_bytes())
    assert up_zip["version"] == "0.2.0"
    assert json.loads(ckpt_path.read_text(encoding="utf-8"))["cursor"] == "rev-42"
    assert json.loads(state_file.read_text(encoding="utf-8"))["ok"] is True

    # Upgrade to v0.3.0 via local dir
    mobj["version"] = "0.3.0"
    mpath.write_text(json.dumps(mobj, indent=2), encoding="utf-8")
    up_dir = mgr.install_from_local_dir(src)
    assert up_dir["version"] == "0.3.0"
    assert json.loads(ckpt_path.read_text(encoding="utf-8"))["cursor"] == "rev-42"
    assert Path(up_dir["state_dir"]).is_dir()


def test_plugin_env_secret_scrubbing_for_daemon_and_action(tmp_path: Path, monkeypatch) -> None:
    """Host API keys & tokens MUST NEVER leak into plugin actions or daemons, even via manifest.env_passthrough."""
    from context_eval.plugin_manager import PluginManager

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-should-never-leak-1234567890")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-never-leak-1234567890")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret-never-leak")
    monkeypatch.setenv("CUSTOM_SERVICE_TOKEN", "tok-never-leak")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("CUSTOM_SAFE_MODE", "fast")

    mgr = PluginManager(tmp_path / "hub_env")
    pdir = tmp_path / "plug_env"
    pdir.mkdir()
    daemon_dump = tmp_path / "daemon_env.json"
    (pdir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "rawmemory-connector-envtest",
                "name": "Env Scrub Test",
                "version": "0.1.0",
                "source_namespace": "notes.envtest",
                "default_privacy": "local_only",
                "env_passthrough": ["OPENAI_API_KEY", "CUSTOM_SERVICE_TOKEN", "CUSTOM_SAFE_MODE"],
                "daemon": {
                    "command": [
                        sys.executable,
                        "-c",
                        (
                            "import json, os, pathlib, time; "
                            f"pathlib.Path({str(daemon_dump)!r}).write_text(json.dumps(dict(os.environ))); "
                            "time.sleep(30)"
                        ),
                    ],
                    "args": [],
                    "auto_start": False,
                },
                "actions": [
                    {
                        "id": "inspect_env",
                        "label": "Inspect Env",
                        "command": [sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"],
                        "args": [],
                    }
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    mgr.install_from_local_dir(pdir)

    # 1. Action env verification
    act_res = mgr.run_action("rawmemory-connector-envtest", "inspect_env")
    assert act_res["ok"] is True
    act_env = json.loads(act_res["stdout"].strip())
    for forbidden_key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "AWS_SECRET_ACCESS_KEY", "CUSTOM_SERVICE_TOKEN"):
        assert forbidden_key not in act_env
    assert act_env.get("HTTPS_PROXY") == "http://127.0.0.1:7890"
    assert act_env.get("CUSTOM_SAFE_MODE") == "fast"
    assert act_env.get("RAW_MEMORY_PLUGIN_STATE_DIR") == str(mgr.resolve_state_dir("rawmemory-connector-envtest"))

    # 2. Daemon env verification
    mgr.start_daemon("rawmemory-connector-envtest")
    try:
        deadline = time.monotonic() + 5.0
        while not daemon_dump.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert daemon_dump.is_file(), "daemon did not write env dump"
        d_env = json.loads(daemon_dump.read_text(encoding="utf-8"))
        for forbidden_key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "AWS_SECRET_ACCESS_KEY", "CUSTOM_SERVICE_TOKEN"):
            assert forbidden_key not in d_env
        assert d_env.get("HTTPS_PROXY") == "http://127.0.0.1:7890"
        assert d_env.get("CUSTOM_SAFE_MODE") == "fast"
        assert d_env.get("RAW_MEMORY_PLUGIN_STATE_DIR") == str(mgr.resolve_state_dir("rawmemory-connector-envtest"))
    finally:
        mgr.stop_daemon("rawmemory-connector-envtest")


def test_plugin_action_stdout_telemetry_logging_and_timeout(tmp_path: Path) -> None:
    """run_action MUST parse structured JSON failures even on exit 0, log to plugin_<id>.log, and persist last_run."""
    from context_eval.plugin_manager import PluginManager

    mgr = PluginManager(tmp_path / "hub_telemetry")
    pdir = tmp_path / "plug_tel"
    pdir.mkdir()
    (pdir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "rawmemory-connector-telemetry",
                "name": "Telemetry Test",
                "version": "0.1.0",
                "source_namespace": "notes.telemetry",
                "default_privacy": "local_only",
                "actions": [
                    {
                        "id": "auth_fail_rc0",
                        "label": "Auth Fail",
                        "command": [
                            sys.executable,
                            "-c",
                            (
                                'import json; print(json.dumps({"status": "auth_required", '
                                '"notes": ["CLI session expired; run auth login"], "ingest": {"created": 0}}))'
                            ),
                        ],
                    },
                    {
                        "id": "sync",
                        "label": "Sync OK",
                        "command": [
                            sys.executable,
                            "-c",
                            (
                                'import json; print(json.dumps({"status": "ok", '
                                '"ingest": {"created": 3, "updated": 1, "existing": 2}, "notes": ["synced"]}))'
                            ),
                        ],
                    },
                    {
                        "id": "slow_sync",
                        "label": "Slow Sync",
                        "command": [sys.executable, "-c", "import time; time.sleep(5)"],
                    },
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    mgr.install_from_local_dir(pdir)

    # 1. rc=0 with status=auth_required MUST surface as ok=False with notes + log + persisted last_run
    r_auth = mgr.run_action("rawmemory-connector-telemetry", "auth_fail_rc0")
    assert r_auth["returncode"] == 0
    assert r_auth["ok"] is False
    assert r_auth["status"] == "auth_required"
    assert "CLI session expired" in r_auth["notes"][0]
    pl_after_auth = mgr.get_plugin("rawmemory-connector-telemetry")
    assert pl_after_auth["last_run"]["ok"] is False
    assert pl_after_auth["last_run"]["status"] == "auth_required"
    log_path = mgr.logs_dir / "plugin_rawmemory-connector-telemetry.log"
    assert log_path.is_file()
    assert "status=auth_required" in log_path.read_text(encoding="utf-8")

    # 2. Successful sync updates last_run counts cleanly
    r_ok = mgr.run_action("rawmemory-connector-telemetry", "sync")
    assert r_ok["ok"] is True
    assert r_ok["status"] == "ok"
    assert r_ok["created"] == 3
    assert r_ok["updated"] == 1
    assert r_ok["existing"] == 2
    pl_after_ok = mgr.get_plugin("rawmemory-connector-telemetry")
    assert pl_after_ok["last_run"]["ok"] is True
    assert pl_after_ok["last_run"]["created"] == 3

    # 3. Timeout MUST return structured timeout failure and persist last_run
    r_to = mgr.run_action("rawmemory-connector-telemetry", "slow_sync", timeout_s=0.25)
    assert r_to["ok"] is False
    assert r_to["status"] == "timeout"
    assert r_to["returncode"] == 124
    assert mgr.get_plugin("rawmemory-connector-telemetry")["last_run"]["status"] == "timeout"


def test_plugin_scheduler_cooldown_privacy_pause_and_daemon_autostart(tmp_path: Path) -> None:
    """Background scheduler MUST honor cooldown, enabled_auto_sync, privacy_pause.json, and daemon.auto_start."""
    from context_eval.plugin_manager import PluginManager

    hub_dir = tmp_path / "hub_sched"
    mgr = PluginManager(hub_dir)
    counter_file = tmp_path / "sync_count.txt"
    counter_file.write_text("0", encoding="utf-8")

    # Action plugin
    p_act = tmp_path / "plug_sched_act"
    p_act.mkdir()
    (p_act / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "rawmemory-connector-sched-act",
                "name": "Scheduled Action",
                "version": "0.1.0",
                "source_namespace": "notes.sched_act",
                "default_privacy": "local_only",
                "actions": [
                    {
                        "id": "sync",
                        "label": "Sync",
                        "command": [
                            sys.executable,
                            "-c",
                            (
                                f"import json, os, pathlib; p = pathlib.Path({str(counter_file)!r}); "
                                "n = int(p.read_text().strip()) + 1; "
                                "tmp = p.with_suffix('.tmp'); tmp.write_text(str(n)); os.replace(tmp, p); "
                                'print(json.dumps({"status": "ok", "ingest": {"created": 1}}))'
                            ),
                        ],
                    }
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    mgr.install_from_local_dir(p_act)

    # Auto-start daemon plugin
    p_dae = tmp_path / "plug_sched_dae"
    p_dae.mkdir()
    (p_dae / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "rawmemory-connector-sched-dae",
                "name": "AutoStart Daemon",
                "version": "0.1.0",
                "source_namespace": "notes.sched_dae",
                "default_privacy": "local_only",
                "daemon": {
                    "command": [sys.executable, "-c", "import time; time.sleep(60)"],
                    "args": [],
                    "auto_start": True,
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    mgr.install_from_local_dir(p_dae)

    try:
        # 1. Privacy pause (paused_until_ms) blocks BOTH daemon bootstrap and sync cycle
        pause_file = hub_dir / "privacy_pause.json"
        pause_file.write_text(json.dumps({"paused_until_ms": int(time.time() * 1000) + 60_000}), encoding="utf-8")
        c_paused = mgr.run_scheduled_sync_cycle(include_auto_start_daemons=True, default_cooldown_s=60.0)
        assert c_paused["skipped"] is True
        assert c_paused["reason"] == "privacy_paused"
        assert counter_file.read_text(encoding="utf-8").strip() == "0"
        assert mgr.daemon_status("rawmemory-connector-sched-dae")["running"] is False

        # Corrupt privacy_pause.json MUST also fail closed (paused)
        pause_file.write_text("{corrupt", encoding="utf-8")
        assert mgr.run_scheduled_sync_cycle(default_cooldown_s=60.0)["skipped"] is True
        pause_file.unlink()

        # 2. First active cycle bootstraps auto_start daemon & runs sync action once
        c1 = mgr.run_scheduled_sync_cycle(include_auto_start_daemons=True, default_cooldown_s=300.0)
        assert c1["skipped"] is False
        assert c1["ran_count"] == 1
        assert counter_file.read_text(encoding="utf-8").strip() == "1"
        assert "rawmemory-connector-sched-dae" in c1["daemons"]["started"]
        assert mgr.daemon_status("rawmemory-connector-sched-dae")["running"] is True

        # 3. Immediate second cycle skips due to cooldown
        c2 = mgr.run_scheduled_sync_cycle(default_cooldown_s=300.0)
        assert c2["ran_count"] == 0
        assert any(s["reason"] == "cooldown" for s in c2["skipped_plugins"])

        # 4. Disabling enabled_auto_sync in config skips even when forced
        mgr.save_config("rawmemory-connector-sched-act", {"enabled_auto_sync": False})
        c3 = mgr.run_scheduled_sync_cycle(default_cooldown_s=0.0, force=True)
        assert c3["ran_count"] == 0
        assert any(s["reason"] == "auto_sync_disabled" for s in c3["skipped_plugins"])

        # 5. Background scheduler thread starts & stops cleanly
        mgr.save_config("rawmemory-connector-sched-act", {"enabled_auto_sync": True})
        st_start = mgr.start_background_scheduler(
            poll_interval_s=0.1,
            cooldown_s=0.0,
            initial_delay_s=0.0,
        )
        assert st_start["running"] is True
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            raw_cnt = counter_file.read_text(encoding="utf-8").strip()
            if raw_cnt and int(raw_cnt) >= 2:
                break
            time.sleep(0.05)
        assert int(counter_file.read_text(encoding="utf-8").strip()) >= 2
        st_stop = mgr.stop_background_scheduler(timeout_s=3.0)
        assert st_stop["stopped"] is True
        assert mgr.scheduler_status()["running"] is False
    finally:
        mgr.stop_background_scheduler(timeout_s=3.0)
        mgr.stop_daemon("rawmemory-connector-sched-dae")


def test_plugin_broken_manifests_registry_count_and_sigkill_stop(tmp_path: Path, monkeypatch) -> None:
    """Verify broken_plugins surfacing, registry plugin_count refresh, SIGKILL escalation, and fail-closed uninstall."""
    import pytest

    from context_eval.plugin_manager import PluginManager

    mgr = PluginManager(tmp_path / "hub_hard")
    mgr._ensure_dirs()

    # 1. Corrupt manifest directory surfaces in list_plugins_detailed() without breaking list_plugins()
    broken_dir = mgr.plugins_dir / "broken-connector"
    broken_dir.mkdir(parents=True)
    (broken_dir / "manifest.json").write_text("{not valid json", encoding="utf-8")
    det = mgr.list_plugins_detailed()
    assert det["plugins"] == []
    assert len(det["broken_plugins"]) == 1
    assert det["broken_plugins"][0]["id"] == "broken-connector"

    # 2. Subscribed registry plugin_count refreshes automatically on fetch_registry_catalog()
    reg_file = tmp_path / "reg.json"
    reg_file.write_text(json.dumps({"name": "Local Reg", "plugins": [{"id": "a"}]}), encoding="utf-8")
    mgr.add_registry(str(reg_file))
    assert mgr.list_registries()[0]["plugin_count"] == 1
    reg_file.write_text(json.dumps({"name": "Local Reg", "plugins": [{"id": "a"}, {"id": "b"}]}), encoding="utf-8")
    mgr.fetch_registry_catalog(str(reg_file), force_refresh=True)
    assert mgr.list_registries()[0]["plugin_count"] == 2

    # 3. Stubborn daemon ignoring SIGTERM is terminated via SIGKILL escalation
    stub_src = tmp_path / "plug_stubborn"
    stub_src.mkdir()
    ready_file = tmp_path / "stubborn_ready.txt"
    (stub_src / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "rawmemory-connector-stubborn",
                "name": "Stubborn Daemon",
                "version": "0.1.0",
                "source_namespace": "notes.stubborn",
                "default_privacy": "local_only",
                "daemon": {
                    "command": [
                        sys.executable,
                        "-c",
                        (
                            "import pathlib, signal, time; "
                            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                            f"pathlib.Path({str(ready_file)!r}).write_text('ready'); "
                            "time.sleep(60)"
                        ),
                    ],
                    "args": [],
                    "auto_start": False,
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    mgr.install_from_local_dir(stub_src)
    mgr.start_daemon("rawmemory-connector-stubborn")
    try:
        deadline = time.monotonic() + 5.0
        while not ready_file.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready_file.is_file()
        stop_res = mgr.stop_daemon("rawmemory-connector-stubborn", grace_s=0.25, kill_grace_s=1.0)
        assert stop_res["ok"] is True
        assert stop_res["forced_kill"] is True
        assert stop_res["running"] is False
    finally:
        mgr.stop_daemon("rawmemory-connector-stubborn", grace_s=0.1, kill_grace_s=0.5)

    # 4. uninstall_plugin MUST refuse to rmtree if stop_daemon fails
    monkeypatch.setattr(mgr, "stop_daemon", lambda pid: {"ok": False, "error": "still running"})
    with pytest.raises(RuntimeError, match="still running"):
        mgr.uninstall_plugin("rawmemory-connector-stubborn")
    assert (mgr.plugins_dir / "rawmemory-connector-stubborn").is_dir()


def test_workbench_lifespan_starts_and_stops_plugin_scheduler_and_lists_broken_plugins(tmp_path: Path) -> None:
    """Verify Workbench lifespan scheduler guard + opt-in activation/teardown and GET /api/plugins broken_plugins."""
    hub_dir = tmp_path / "hub_sched_routes"
    HubStore(hub_dir)

    # 1. Default under PYTEST_CURRENT_TEST skips spawning background scheduler threads
    app_default = create_workbench_app(hub_dir)
    with TestClient(app_default) as client_default:
        r0 = client_default.get("/api/plugins")
        assert r0.status_code == 200
        body0 = r0.json()
        assert body0["scheduler"]["running"] is False
        assert body0["broken_plugins"] == []

    # 2. Seed a corrupt manifest directory alongside explicit lifespan scheduler activation
    broken_dir = hub_dir / "plugins" / "corrupt-connector"
    broken_dir.mkdir(parents=True, exist_ok=True)
    (broken_dir / "manifest.json").write_text("{corrupt json", encoding="utf-8")

    app_live = create_workbench_app(hub_dir, enable_plugin_scheduler=True)
    with TestClient(app_live) as client_live:
        r1 = client_live.get("/api/plugins")
        assert r1.status_code == 200
        body1 = r1.json()
        assert body1["scheduler"]["running"] is True
        assert "last_cycle_at_ms" in body1["scheduler"]
        assert "last_cycle_summary" in body1["scheduler"]
        assert body1["plugins"] == []
        assert len(body1["broken_plugins"]) == 1
        assert body1["broken_plugins"][0]["id"] == "corrupt-connector"
        assert body1["broken_plugins"][0]["error"]

    # 3. Lifespan exit cleanly terminates the background scheduler thread
    assert app_live.state.plugin_mgr.scheduler_status()["running"] is False


def test_workbench_plugin_install_url_and_upload_sha256_verification(tmp_path: Path) -> None:
    """Verify POST /api/plugins/install/url and /install/upload enforce optional expected_sha256."""
    hub_dir = tmp_path / "hub_sha_routes"
    HubStore(hub_dir)
    client = TestClient(create_workbench_app(hub_dir))

    src_dir = tmp_path / "plug_sha_route"
    src_dir.mkdir()
    (src_dir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "rawmemory-connector-sha-route",
                "name": "Digest Route Plugin",
                "version": "1.0.0",
                "source_namespace": "notes.sha_route",
                "default_privacy": "local_only",
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    r_pack = client.post("/api/plugins/pack", json={"dir_path": str(src_dir), "out_dir": str(tmp_path / "dist")})
    assert r_pack.status_code == 200
    pkg_path = Path(r_pack.json()["package_path"])
    good_sha = r_pack.json()["sha256"]
    assert len(good_sha) == 64

    # 1. URL install with mismatched expected_sha256 MUST fail closed with HTTP 400
    r_bad = client.post(
        "/api/plugins/install/url",
        json={"url": str(pkg_path), "expected_sha256": "0" * 64},
    )
    assert r_bad.status_code == 400
    assert "SHA-256" in r_bad.json()["detail"]
    assert client.get("/api/plugins").json()["plugins"] == []

    # 2. URL install with matching expected_sha256 succeeds and marks sha256_verified=True
    r_ok = client.post(
        "/api/plugins/install/url",
        json={"url": str(pkg_path), "expected_sha256": good_sha},
    )
    assert r_ok.status_code == 200
    pl_ok = r_ok.json()["plugin"]
    assert pl_ok["id"] == "rawmemory-connector-sha-route"
    assert pl_ok["sha256"] == good_sha
    assert pl_ok["sha256_verified"] is True

    # 3. Empty string expected_sha256 is treated as omitted (not a malformed digest error)
    r_empty = client.post(
        "/api/plugins/install/url",
        json={"url": str(pkg_path), "expected_sha256": ""},
    )
    assert r_empty.status_code == 200
    assert r_empty.json()["plugin"]["sha256_verified"] is False

    # 4. Upload install also enforces expected_sha256 when provided
    b64 = base64.b64encode(pkg_path.read_bytes()).decode("ascii")
    r_up_bad = client.post(
        "/api/plugins/install/upload",
        json={"filename": pkg_path.name, "content_b64": b64, "expected_sha256": "f" * 64},
    )
    assert r_up_bad.status_code == 400
    r_up_ok = client.post(
        "/api/plugins/install/upload",
        json={"filename": pkg_path.name, "content_b64": b64, "expected_sha256": good_sha},
    )
    assert r_up_ok.status_code == 200
    assert r_up_ok.json()["plugin"]["sha256_verified"] is True


def test_workbench_plugin_action_telemetry_cache_invalidation_and_calendar_fail_closed(tmp_path: Path) -> None:
    """Verify action non-ok telemetry, immediate cache invalidation, and calendar.local fail-closed privacy."""
    hub_dir = tmp_path / "hub_action_cal"
    HubStore(hub_dir)
    client = TestClient(create_workbench_app(hub_dir))

    # 1. Reserved calendar.local slot matches canonical registry default (no stale UI lie)
    st_init = client.get("/api/channels/status").json()
    cal_reserved = next(c for c in st_init["channels"] if c["source"] == "calendar.local")
    assert cal_reserved["default_privacy"] == "shareable"

    # 2. Install a plugin with exit-0 failure action + real ingest action
    act_src = tmp_path / "plug_act_route"
    act_src.mkdir()
    ingest_script = (
        "import json, os; from pathlib import Path; "
        "from context_hub.models import Privacy, Provenance, RawEventIn; from context_hub.store import HubStore; "
        "store = HubStore(Path(os.environ['RAW_MEMORY_DATA_DIR'])); "
        "store.ingest_batch([RawEventIn(source='notes.act_route', kind='note', actor='user', "
        "content={'text': 'freshly synced note'}, "
        "provenance=Provenance(connector='notes.act_route', source_id='note-1'), "
        "privacy=Privacy(tier='local_only'), t_start=1700000100000)]); "
        "print(json.dumps({'status': 'ok', 'ingest': {'created': 1, 'updated': 0, 'existing': 0}, 'notes': ['Synced 1 item']}))"
    )
    (act_src / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "rawmemory-connector-act-route",
                "name": "Action Route Plugin",
                "version": "1.0.0",
                "source_namespace": "notes.act_route",
                "default_privacy": "local_only",
                "actions": [
                    {
                        "id": "sync_fail",
                        "label": "Sync Auth Fail",
                        "command": [
                            sys.executable,
                            "-c",
                            "import json; print(json.dumps({'status': 'auth_required', 'notes': ['Missing token'], 'ingest': {'created': 0}}))",
                        ],
                        "args": [],
                    },
                    {
                        "id": "sync_ok",
                        "label": "Sync One Item",
                        "command": [sys.executable, "-c", ingest_script],
                        "args": [],
                    },
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    r_inst = client.post("/api/plugins/install/url", json={"url": str(act_src)})
    assert r_inst.status_code == 200

    # Warm channels_ro_db cache at count=0 before running actions
    st_warm = client.get("/api/channels/status").json()
    ch_warm = next(c for c in st_warm["channels"] if c["source"] == "notes.act_route")
    assert ch_warm["counts"]["total"] == 0
    pl_warm = next(p for p in client.get("/api/plugins").json()["plugins"] if p["id"] == "rawmemory-connector-act-route")
    assert pl_warm["counts"]["total"] == 0

    # Exit-0 structured failure MUST NOT be masked as ok=True
    r_fail = client.post("/api/plugins/rawmemory-connector-act-route/action/sync_fail")
    assert r_fail.status_code == 200
    fail_body = r_fail.json()
    assert fail_body["ok"] is False
    assert fail_body["status"] == "auth_required"
    assert fail_body["notes"] == ["Missing token"]
    assert fail_body["ingest"] == {"created": 0}
    assert fail_body["last_run"]["ok"] is False
    assert fail_body["last_run"]["status"] == "auth_required"

    pl_after_fail = next(
        p for p in client.get("/api/plugins").json()["plugins"] if p["id"] == "rawmemory-connector-act-route"
    )
    assert pl_after_fail["last_run"]["ok"] is False
    assert pl_after_fail["last_run"]["status"] == "auth_required"
    assert pl_after_fail["last_run"]["notes"] == ["Missing token"]

    # Ingesting action invalidates caches so /api/plugins and /api/channels/status immediately see count=1
    r_ok = client.post("/api/plugins/rawmemory-connector-act-route/action/sync_ok")
    assert r_ok.status_code == 200
    ok_body = r_ok.json()
    assert ok_body["ok"] is True
    assert ok_body["status"] == "ok"
    assert ok_body["created"] == 1
    assert ok_body["ingest"]["created"] == 1
    assert ok_body["last_run"]["ok"] is True

    pl_after_ok = next(
        p for p in client.get("/api/plugins").json()["plugins"] if p["id"] == "rawmemory-connector-act-route"
    )
    assert pl_after_ok["counts"]["total"] == 1
    assert pl_after_ok["last_run"]["ok"] is True
    st_after_ok = client.get("/api/channels/status").json()
    ch_after_ok = next(c for c in st_after_ok["channels"] if c["source"] == "notes.act_route")
    assert ch_after_ok["counts"]["total"] == 1
    assert ch_after_ok["last_run"]["ok"] is True

    # 3. Installed calendar.local plugin obeys Single Source of Truth (UI display == real ingest privacy)
    cal_src = tmp_path / "plug_cal_privacy"
    cal_src.mkdir()
    (cal_src / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "id": "rawmemory-connector-calendar-test",
                "name": "Local Calendar Test",
                "version": "1.0.0",
                "source_namespace": "calendar.local",
                "default_privacy": "shareable",
                "consumption_mode": "live_state",
                "settings_schema": [
                    {
                        "key": "default_privacy_tier",
                        "label": "Default Privacy",
                        "type": "select",
                        "options": [
                            {"value": "local_only", "label": "Local Only"},
                            {"value": "redacted", "label": "Redacted"},
                            {"value": "shareable", "label": "Shareable"},
                        ],
                        "default": "shareable",
                    },
                    {"key": "days_back", "label": "Days Back", "type": "string", "default": "30"},
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    r_cal = client.post("/api/plugins/install/url", json={"url": str(cal_src)})
    assert r_cal.status_code == 200
    assert r_cal.json()["plugin"]["effective_privacy"] == "shareable"
    assert r_cal.json()["plugin"]["consumption_mode"] == "live_state"

    # /api/plugins, /api/channels/status, and /config agree on the same effective tier
    pl_cal = next(p for p in client.get("/api/plugins").json()["plugins"] if p["source_namespace"] == "calendar.local")
    assert pl_cal["effective_privacy"] == "shareable"
    assert pl_cal["config"]["default_privacy_tier"] == "shareable"
    ch_cal = next(c for c in client.get("/api/channels/status").json()["channels"] if c["source"] == "calendar.local")
    assert ch_cal["effective_privacy"] == "shareable"
    assert ch_cal["default_privacy"] == "shareable"

    # Legacy plugin controls and config keys must not alter policy or grant historical access.
    r_priv_lo = client.post(
        "/api/plugins/rawmemory-connector-calendar-test/privacy",
        json={"privacy_tier": "local_only", "apply_existing": True},
    )
    assert r_priv_lo.status_code == 410
    r_cfg_optin = client.post(
        "/api/plugins/rawmemory-connector-calendar-test/config",
        json={"config": {"default_privacy_tier": "shareable"}},
    )
    assert r_cfg_optin.status_code == 410
    ch_cal3 = next(c for c in client.get("/api/channels/status").json()["channels"] if c["source"] == "calendar.local")
    assert ch_cal3["effective_privacy"] == "shareable"
    pl_cal3 = next(p for p in client.get("/api/plugins").json()["plugins"] if p["source_namespace"] == "calendar.local")
    assert pl_cal3["effective_privacy"] == "shareable"
    assert client.get("/api/plugins/rawmemory-connector-calendar-test/config").json()["config"]["default_privacy_tier"] == "shareable"
