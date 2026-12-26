"""Engineering & Architecture Guard Tests (modeled on Magpie's invariant guard suite).

Enforces:
  1. Localhost Security Middleware: blocks DNS rebinding (`Host`), `Origin: null`, and cross-origin API calls,
     while permitting loopback and restricting browser extensions strictly to `/api/v2/*` & `/api/channels/browser/*`.
  2. Atomic I/O & Fail-Closed Config Reads: malformed JSON fails closed and preserves a `.corrupt-*` backup.
  3. Core Platform Neutrality & macOS Shell Regression Guards: zero third-party IM strings in core & desktop shell,
     and required AppKit drag/edit hooks remain wired in `RawMemoryApp`.
  4. Modular Workbench Assets: every `.js` module passes `node --check` and serves cleanly via `/assets/*`.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from context_collectors.browser import load_browser_config, save_browser_config
from context_collectors.chat import load_chat_allowlist, save_chat_allowlist
from context_eval.plugin_manager import PluginManager
from context_eval.workbench import _ASSETS_DIR, _WORKBENCH_JS_MODULES, create_workbench_app
from context_hub.atomic_io import atomic_write_json, read_json_dict_safe
from context_hub.store import HubStore

_REPO_ROOT = Path(__file__).resolve().parent.parent


def test_localhost_security_middleware_blocks_dns_rebinding_and_cross_origin(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_sec"
    HubStore(hub_dir)
    client = TestClient(create_workbench_app(hub_dir))

    # 1. DNS rebinding Host headers MUST be blocked with 403
    for bad_host in ("evil.com", "evil.com:8765", "127.0.0.1.nip.io:8765", "attacker.localhost:8765"):
        r = client.get("/api/v2/health", headers={"Host": bad_host})
        assert r.status_code == 403, f"Expected 403 for Host={bad_host}, got {r.status_code}"

    # 2. Loopback Host headers MUST pass and expose engine_host_mode
    for ok_host in ("127.0.0.1:8765", "localhost:8765", "[::1]:8765"):
        r = client.get("/api/v2/health", headers={"Host": ok_host})
        assert r.status_code == 200, f"Expected 200 for Host={ok_host}, got {r.status_code}"
        assert r.json().get("engine_host_mode") in {"standalone", "app-owned"}

    # 3. Origin: null (sandboxed iframe / file://) & external Origin MUST be rejected on /api/*
    for bad_origin in ("null", "https://evil.com", "http://sub.localhost:8765"):
        r_pl = client.get("/api/plugins", headers={"Origin": bad_origin})
        assert r_pl.status_code == 403, f"Expected 403 for Origin={bad_origin}"
        r_v = client.get("/api/vault/status", headers={"Origin": bad_origin})
        assert r_v.status_code == 403

    # 4. Browser extension Origin is strictly allowlisted to minimal MV3 endpoints
    ext_origin = "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    assert client.get("/api/v2/health", headers={"Origin": ext_origin}).status_code == 200
    # Unpaired extension MUST be rejected on personal context, privacy config, and revoke routes
    assert client.get("/api/channels/browser/config", headers={"Origin": ext_origin}).status_code == 403
    assert client.get("/api/v2/related", params={"q": "test"}, headers={"Origin": ext_origin}).status_code == 403
    assert (
        client.post("/api/v2/events/batch", json={"events": []}, headers={"Origin": ext_origin}).status_code
        in {200, 201}
    )
    # LocalhostSecurityMiddleware is outermost: OPTIONS preflight on non-allowlisted /api/vault/* is 403
    r_opt_vault = client.options(
        "/api/vault/status",
        headers={"Origin": ext_origin, "Access-Control-Request-Method": "GET"},
    )
    assert r_opt_vault.status_code == 403
    assert "access-control-allow-origin" not in {k.lower() for k in r_opt_vault.headers}
    # Must NOT allow reading browser history, mutating browser config, or reading vault/plugins
    assert client.get("/api/channels/browser/recent", headers={"Origin": ext_origin}).status_code == 403
    assert client.post("/api/channels/browser/config", json={}, headers={"Origin": ext_origin}).status_code == 403
    assert client.get("/api/vault/status", headers={"Origin": ext_origin}).status_code == 403
    assert client.post("/api/vault/copy", json={"record_id": "v1"}, headers={"Origin": ext_origin}).status_code == 403
    assert client.post("/api/vault/http-proxy", json={"url": "https://api.example.com"}, headers={"Origin": ext_origin}).status_code == 403
    assert client.post("/api/vault/grants/enqueue", json={"target_origin": "https://example.com"}, headers={"Origin": ext_origin}).status_code == 403
    # Unpaired extension is blocked from pulling grants and CANNOT self-approve pairing!
    assert client.post("/api/vault/grants/pull", json={"current_origin": "https://example.com"}, headers={"Origin": ext_origin}).status_code == 403
    assert client.post("/api/vault/extension/pair/approve", json={"pair_id": "vpair_fake"}, headers={"Origin": ext_origin}).status_code == 403
    p_st = client.post("/api/vault/extension/pair/start", json={"label": "Read for Agent"}, headers={"Origin": ext_origin})
    assert p_st.status_code == 200
    pair_id = p_st.json()["pair_id"]
    assert client.post("/api/vault/extension/pair/approve", json={"pair_id": pair_id, "approve": True}).status_code == 200
    ext_tok = client.post("/api/vault/extension/pair/claim", json={"pair_id": pair_id}, headers={"Origin": ext_origin}).json()["extension_token"]
    assert (
        client.post(
            "/api/vault/grants/pull",
            json={"current_origin": "https://example.com"},
            headers={"Origin": ext_origin, "X-RawMemory-Extension-Token": ext_tok},
        ).status_code
        == 200
    )
    assert (
        client.get(
            "/api/channels/browser/config",
            headers={"Origin": ext_origin, "X-RawMemory-Extension-Token": ext_tok},
        ).status_code
        == 200
    )
    assert (
        client.get(
            "/api/v2/related",
            params={"q": "test"},
            headers={"Origin": ext_origin, "X-RawMemory-Extension-Token": ext_tok},
        ).status_code
        == 200
    )
    assert client.get("/api/plugins", headers={"Origin": ext_origin}).status_code == 403
    assert client.get("/api/feedback/diagnostics", headers={"Origin": ext_origin}).status_code == 403
    assert client.get("/api/feedback/history", headers={"Origin": ext_origin}).status_code == 403
    assert client.post("/api/feedback/history", json={"id": "fb_x"}, headers={"Origin": ext_origin}).status_code == 403
    assert client.get("/api/diagnostics/recent", headers={"Origin": ext_origin}).status_code == 403
    assert (
        client.post(
            "/api/diagnostics/client-error",
            json={"kind": "window_error", "message": "ext probe"},
            headers={"Origin": ext_origin},
        ).status_code
        == 403
    )

    # 5. Loopback Origin works everywhere
    assert client.get("/api/plugins", headers={"Origin": "http://127.0.0.1:8765"}).status_code == 200
    assert client.get("/api/vault/status", headers={"Origin": "http://localhost:8765"}).status_code == 200
    (hub_dir / "workbench.err.log").write_text(
        "ERROR reading /Users/alice/secret.db email=alice@example.com token=ghp_1234567890abcdefghij ip=192.168.1.9\n",
        encoding="utf-8",
    )
    fb_diag = client.get("/api/feedback/diagnostics", headers={"Origin": "http://127.0.0.1:8765"})
    assert fb_diag.status_code == 200
    fb_text = fb_diag.json()["text"]
    assert "/Users/alice" not in fb_text
    assert "alice@example.com" not in fb_text
    assert "ghp_1234567890abcdefghij" not in fb_text
    assert "192.168.1.9" not in fb_text
    assert "<EMAIL>" in fb_text and "<REDACTED_TOKEN>" in fb_text and "<IP>" in fb_text
    r_fb_save = client.post(
        "/api/feedback/history",
        json={
            "id": "fb_test_1",
            "category": "bug",
            "summary": "Agent-assisted test receipt",
            "github_issue_url": "https://github.com/rawmemory/context-instrumentality-project/issues/1",
            "source": "agent-skill",
        },
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r_fb_save.status_code == 200 and r_fb_save.json()["ok"] is True
    r_fb_hist = client.get("/api/feedback/history", headers={"Origin": "http://127.0.0.1:8765"})
    assert r_fb_hist.status_code == 200 and r_fb_hist.json()["items"][0]["id"] == "fb_test_1"


def test_atomic_io_and_corrupt_json_fail_closed_backup(tmp_path: Path) -> None:
    # 1. Atomic write leaves zero temp artifacts and round-trips cleanly
    cfg = tmp_path / "sample.json"
    atomic_write_json(cfg, {"k": "v", "num": 42})
    data, corrupt = read_json_dict_safe(cfg)
    assert corrupt is False
    assert data == {"k": "v", "num": 42}
    assert not list(tmp_path.glob("*.tmp"))

    # 2. Malformed chat_allowlist.json MUST fail closed (empty allow_sessions) AND preserve a .corrupt-* backup
    al_path = tmp_path / "chat_allowlist.json"
    al_path.write_text("{broken json!!!", encoding="utf-8")
    loaded_al = load_chat_allowlist(al_path)
    assert loaded_al["allow_sessions"] == []
    backups = list(tmp_path.glob("chat_allowlist.json.corrupt-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "{broken json!!!"

    # A broken policy cannot be overwritten by a routine edit. Only an
    # explicit replacement of the configuration is accepted.
    assert loaded_al["config_error"]
    save_chat_allowlist(al_path, {"exclude_sessions": ["sess_1"]})
    assert load_chat_allowlist(al_path)["exclude_sessions"] == ["sess_1"]

    # 3. Malformed browser_config.json & PluginManager state.json also fail closed with backup
    br_path = tmp_path / "browser_config.json"
    br_path.write_text("not-json", encoding="utf-8")
    br_loaded = load_browser_config(br_path)
    assert br_loaded["blocked_domains"] == []
    assert list(tmp_path.glob("browser_config.json.corrupt-*"))
    save_browser_config(br_path, {**br_loaded, "blocked_domains": ["example.com"]})
    assert load_browser_config(br_path)["blocked_domains"] == ["example.com"]

    pm = PluginManager(tmp_path / "pm_root")
    pm._ensure_dirs()
    pm.state_path.write_text("{corrupt", encoding="utf-8")
    st = pm._load_state()
    assert st["enabled"] == {}
    assert list(pm.state_path.parent.glob(f"{pm.state_path.name}.corrupt-*"))


def test_core_platform_neutrality_and_macos_shell_guards() -> None:
    forbidden = re.compile(r"(?:wechat|微信|com\.tencent\.|feishu|飞书|\blark\b|telegram)", re.IGNORECASE)
    files_to_check: list[Path] = [
        _REPO_ROOT / "packages/eval/src/context_eval/workbench.py",
        _REPO_ROOT / "packages/eval/src/context_eval/workbench_channels_vault.py",
        _REPO_ROOT / "packages/eval/src/context_eval/workbench_diagnostics.py",
        _REPO_ROOT / "packages/eval/src/context_eval/workbench_knowledge.py",
        _REPO_ROOT / "packages/eval/src/context_eval/frozen_bench.py",
        _REPO_ROOT / "packages/hub/src/context_hub/store.py",
        _REPO_ROOT / "packages/hub/src/context_hub/knowledge_cards.py",
        _REPO_ROOT / "packages/hub/src/context_hub/live_state.py",
        _REPO_ROOT / "packages/hub/src/context_hub/work_lifecycle.py",
        _REPO_ROOT / "packages/hub/src/context_hub/md_memory.py",
        _REPO_ROOT / "packages/hub/src/context_hub/md_memory_bridge.py",
        _REPO_ROOT / "packages/hub/src/context_hub/entity_registry.py",
        _REPO_ROOT / "packages/hub/src/context_hub/relations.py",
        _REPO_ROOT / "packages/hub/src/context_hub/meeting_context.py",
        _REPO_ROOT / "packages/hub/src/context_hub/speaker_review.py",
        _REPO_ROOT / "packages/hub/src/context_hub/spoken_intent.py",
        _REPO_ROOT / "packages/eval/src/context_eval/workbench_md_memory.py",
        _REPO_ROOT / "packages/eval/src/context_eval/security.py",
        _REPO_ROOT / "packages/eval/src/context_eval/plugin_manager.py",
        *_ASSETS_DIR.iterdir(),
        *(_REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp").glob("*.swift"),
    ]
    for path in files_to_check:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        m = forbidden.search(text)
        assert m is None, f"Core neutrality violation in {path.relative_to(_REPO_ROOT)}: matched {m.group(0)!r}"

    # Third-party IM collectors belong exclusively in external community connector plugins
    assert not (_REPO_ROOT / "packages/collectors/src/context_collectors/lark_im.py").exists()

    # macOS Desktop AppKit drag, Edit menu, app-owned TCC lifecycle & native EventKit regression guards
    wb_swift = (_REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp/WorkbenchWebView.swift").read_text(
        encoding="utf-8"
    )
    app_swift = (_REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp/App.swift").read_text(encoding="utf-8")
    eng_swift = (_REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp/EngineManager.swift").read_text(
        encoding="utf-8"
    )
    cal_swift = (_REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp/NativeCalendarSensor.swift").read_text(
        encoding="utf-8"
    )
    focus_swift = (_REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp/NativeFocusSensor.swift").read_text(
        encoding="utf-8"
    )
    state_swift = (_REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp/AppState.swift").read_text(
        encoding="utf-8"
    )
    build_sh = (_REPO_ROOT / "native/RawMemoryApp/scripts/build_app.sh").read_text(encoding="utf-8")
    assert "TitlebarDragNSView" in wb_swift
    assert "performDrag(with:" in wb_swift
    assert '"windowDrag"' in wb_swift
    assert '"nativeAction"' in wb_swift
    assert "isMainFrame" in wb_swift
    assert "isTrustedWorkbenchURL" in wb_swift
    assert "decidePolicyFor" in wb_swift
    assert "installStandardEditMenuIfNeeded" in app_swift
    assert "rawMemoryReloadWorkbench" in app_swift
    assert "RAW_MEMORY_NATIVE_HOST" in eng_swift
    assert '"ai_chat,browser,clipcontext,audio"' in eng_swift
    default_watch_line = next(
        line for line in eng_swift.splitlines() if "defaultWatchCollectors" in line
    )
    assert "window" not in default_watch_line
    assert "openAppendLogHandle" in eng_swift
    assert "maxLogBytes" in eng_swift
    assert "ensureCollectorsRunning" in eng_swift
    assert "terminateProcessGracefully" in eng_swift
    assert eng_swift.count("connectionProxyDictionary = [:]") >= 2
    assert "EKEventStore" in cal_swift
    assert "requestFullAccessToEvents" in cal_swift
    assert "defaultPrivacyTier" not in cal_swift + wb_swift + state_swift
    assert '["tier": "shareable", "device_bound": true]' in cal_swift
    assert cal_swift.count('"privacy": Self.capturePrivacy') == 2
    assert cal_swift.index("guard health.deviceBoundSupported") < cal_swift.index("let calOK = await")
    assert 'EngineHealth.reportsDeviceBoundSupport(obj["device_bound_supported"])' in eng_swift
    assert 'guard health.ok, health.deviceBoundSupported, canContactWorkbench' in eng_swift
    assert 'Self.isBlockedWindow(appName: appName, bundleID: bundleID, windowTitle: meta.title)' in focus_swift
    assert "filter(Self.canReplay)" in focus_swift
    assert "calendarTruncated" in cal_swift
    assert "has_due_date" in cal_swift
    assert "focus_pending_queue.json" in focus_swift
    assert "secondsSinceLastEventType" in focus_swift
    assert "onSystemSleepChanged" in focus_swift
    assert "usernotificationcenter" in focus_swift
    assert "privacy_pause.json" in state_swift
    assert "onPrivacyPauseChanged" in state_swift
    assert "onSystemSleepChanged" in state_swift
    wb_css = (_REPO_ROOT / "packages/eval/src/context_eval/workbench_assets/workbench.css").read_text(
        encoding="utf-8"
    )
    assert ".hidden { display: none !important; }" in wb_css
    assert "NSCalendarsFullAccessUsageDescription" in build_sh
    assert "NSRemindersFullAccessUsageDescription" in build_sh
    assert 'IDENTITY="${SIGN_IDENTITY:--}"' in build_sh

    vault_swift = (_REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp/VaultApprovalManager.swift").read_text(
        encoding="utf-8"
    )
    assert "LAContext" in vault_swift
    assert "connectionProxyDictionary = [:]" in vault_swift
    assert ".deviceOwnerAuthentication" in vault_swift
    assert "touchIDAuthenticationAllowableReuseDuration = 0" in vault_swift
    assert "kSecAttrAccessibleWhenUnlockedThisDeviceOnly" in vault_swift
    assert "kSecAttrSynchronizable" in vault_swift
    assert "org.nspasteboard.ConcealedType" in vault_swift
    assert "org.nspasteboard.TransientType" in vault_swift
    assert '"unlock_ui": false' in vault_swift
    menubar_swift = (_REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp/MenuBarView.swift").read_text(
        encoding="utf-8"
    )
    assert "onTogglePrivacy" not in menubar_swift
    assert "toggleRecentEventPrivacy" not in state_swift
    assert "blindDelegateArmed" in menubar_swift
    assert "lockVault(fullLock: true)" in menubar_swift
    assert "enableBlindDelegate(passphrase: nil)" in menubar_swift
    assert "vaultApprovals.blindDelegateArmed" in state_swift


def test_workbench_modular_assets_syntax_and_serving(tmp_path: Path) -> None:
    # 1. Every modular JS asset MUST pass `node --check`
    if shutil.which("node"):
        for name in _WORKBENCH_JS_MODULES:
            asset = _ASSETS_DIR / name
            assert asset.is_file(), f"Missing workbench JS module: {name}"
            subprocess.run(["node", "--check", str(asset)], check=True, timeout=10.0)

    # 2. Assets serve cleanly via /assets/* and block path traversal
    hub_dir = tmp_path / "hub_assets"
    HubStore(hub_dir)
    client = TestClient(create_workbench_app(hub_dir))

    for css_name in ("workbench.css",):
        r_css = client.get(f"/assets/{css_name}")
        assert r_css.status_code == 200
        assert "text/css" in r_css.headers["content-type"]

    for name in _WORKBENCH_JS_MODULES:
        r_js = client.get(f"/assets/{name}")
        assert r_js.status_code == 200
        assert "javascript" in r_js.headers["content-type"]

    assert client.get("/assets/nonexistent.js").status_code == 404
    assert client.get("/assets/..%2Fworkbench.py").status_code == 404

    # Modular HTML mode emits external <script src="/assets/..."> references cleanly
    r_mod = client.get("/?modular=1")
    assert r_mod.status_code == 200
    assert '<link rel="stylesheet" href="/assets/workbench.css" />' in r_mod.text
    assert '<script src="/assets/channels.js"></script>' in r_mod.text


def test_privacy_promote_ai_session_cascade_and_memory_annotate_guards(tmp_path: Path) -> None:
    """Behavior regression tests for REC-99 and REC-100."""
    from context_hub.models import MemoryCurationIn, Privacy, Provenance, RawEventIn, now_ms

    hub_dir = tmp_path / "hub_priv"
    store = HubStore(hub_dir)
    ts = now_ms()

    # 1. Markdown cannot accept local-only evidence, even if the client asks to promote it.
    r_local = store.ingest_event(
        RawEventIn(
            source="ai_chat",
            kind="turn",
            t_start=ts - 5000,
            actor="user",
            project="proj_a",
            content={"title": "secret prompt", "text": "private token alpha", "role": "user"},
            context={"session_id": "ai_sess_priv", "provider": "codex", "turn_index": 0},
            provenance=Provenance(connector="ai_chat", source_id="ai-priv-1"),
            privacy=Privacy(tier="local_only"),
        )
    )
    r_share = store.ingest_event(
        RawEventIn(
            source="ai_chat",
            kind="turn",
            t_start=ts - 4000,
            actor="assistant",
            project="proj_a",
            content={"title": "public reply", "text": "shareable answer beta", "role": "assistant"},
            context={"session_id": "ai_sess_priv", "provider": "codex", "turn_index": 1},
            provenance=Provenance(connector="ai_chat", source_id="ai-priv-2"),
            privacy=Privacy(tier="shareable"),
        )
    )

    client = TestClient(create_workbench_app(hub_dir))

    prom_local = client.post(
        "/api/channels/source/event/promote",
        json={
            "event_id": r_local["event"]["id"],
            "target_type": "fact",
            "title": "Secret promoted fact",
            "body": "private token alpha",
            "scope": "project",
            "project": "proj_a",
            "privacy_tier": "shareable",
        },
    )
    assert prom_local.status_code == 403
    assert store.list_memories(agent=True) == []

    # 2. REC-99b: Promote a shareable turn -> then revoke entire AI session -> returns 200 & cascades to memory
    prom_share = client.post(
        "/api/channels/source/event/promote",
        json={
            "event_id": r_share["event"]["id"],
            "target_type": "fact",
            "title": "Shareable promoted fact",
            "body": "shareable answer beta",
            "scope": "project",
            "project": "proj_a",
            "privacy_tier": "shareable",
        },
    )
    assert prom_share.status_code == 200
    assert prom_share.json()["privacy_tier"] == "shareable"
    assert len(store.list_memories(agent=True)) == 1

    rev = client.post(
        "/api/channels/ai_chat/session/privacy",
        json={"session_id": "ai_sess_priv", "tier": "local_only"},
    )
    assert rev.status_code == 410
    assert len(store.list_memories(agent=True)) == 1
    path = "/api/channels/ai_chat/session/ai_sess_priv"
    assert client.delete(path, params={"expected_count": 1}).status_code == 409
    assert client.delete(path, params={"expected_count": 2}).json()["deleted"] == 2
    assert store.list_memories(agent=True) == []

    # 3. REC-100: Editing only title via /api/timeline/memory/annotate preserves project, scope, and expires_at
    exp_ts = ts + 86_400_000
    fresh = store.ingest_event(RawEventIn(
        source="notes.manual", kind="note", actor="self", t_start=ts,
        content={"title": "Fresh evidence", "text": "Original body"},
        provenance=Provenance(connector="manual", source_id="fresh-note"),
        privacy=Privacy(tier="shareable"),
    ))
    mem = store.save_manual_memory(
        MemoryCurationIn(
            kind="fact",
            title="Original title",
            body="Original body",
            project="alpha_proj",
            scope="project",
            expires_at=exp_ts,
            evidence_ids=[fresh["event"]["id"]],
        ),
        author="owner",
        allow_local_only=True,
    )
    ann = client.post(
        "/api/timeline/memory/annotate",
        json={"artifact_type": "memory", "target_id": mem["id"], "title": "Updated title",
              "expected_sha256": mem["sha256"]},
    )
    assert ann.status_code == 200
    after = next(m for m in store.list_memories(agent=False) if m["id"] == mem["id"])
    assert after["title"] == "Updated title"
    assert after["project"] == "alpha_proj"
    assert after["scope"] == "project"
    assert after["expires_at"] == exp_ts
    tl = client.get("/api/timeline/memory", params={"range": "all"}).json()
    tl_item = next(x for x in tl.get("items", []) if x["id"] == mem["id"])
    assert tl_item["effective_scope"]["scope_type"] == "ephemeral"
    assert tl_item["effective_scope"]["project"] == "alpha_proj"
    assert tl_item["effective_scope"]["expires_at"] == exp_ts


def test_im_source_isolation_merge_safety_and_vault_attachment_policy(tmp_path: Path) -> None:
    """Behavior regression tests for REC-101 and REC-105."""
    import base64

    from context_hub.models import MemoryCurationIn, Privacy, Provenance, RawEventIn, now_ms

    hub_dir = tmp_path / "hub_im_vault"
    store = HubStore(hub_dir)
    ts = now_ms()

    # Seed identical session_id across two different IM sources
    a1 = store.ingest_event(
        RawEventIn(
            source="im.alpha",
            kind="message",
            t_start=ts - 200_000,
            actor="Alice",
            content={"title": "m1", "text": "hello"},
            context={"session_id": "shared_room", "session_name": "Shared"},
            provenance=Provenance(connector="alpha", source_id="a1"),
            privacy=Privacy(tier="local_only"),
        )
    )
    a2 = store.ingest_event(
        RawEventIn(
            source="im.alpha",
            kind="message",
            t_start=ts - 100_000,
            actor="Alice",
            content={"title": "m2", "text": "hello"},
            context={"session_id": "merge_src", "session_name": "MergeSrc"},
            provenance=Provenance(connector="alpha", source_id="a2"),
            privacy=Privacy(tier="local_only"),
        )
    )
    b1 = store.ingest_event(
        RawEventIn(
            source="im.beta",
            kind="message",
            t_start=ts - 150_000,
            actor="Bob",
            content={"title": "b1", "text": "beta msg"},
            context={"session_id": "shared_room", "session_name": "Shared Beta"},
            provenance=Provenance(connector="beta", source_id="b1"),
            privacy=Privacy(tier="local_only"),
        )
    )
    a1_id = a1["event"]["id"]
    a2_id = a2["event"]["id"]
    b1_id = b1["event"]["id"]
    # Reference a2 in memory_evidence so merge must never delete it
    store.save_manual_memory(
        MemoryCurationIn(
            kind="fact",
            title="Ref evidence",
            body="keep",
            scope="global",
            evidence_ids=[a2_id],
        ),
        author="owner",
        allow_local_only=True,
    )

    client = TestClient(create_workbench_app(hub_dir))

    # Scoped messages fetch returns only im.alpha
    msgs_a = client.get("/api/channels/chat/session/shared_room/messages", params={"source": "im.alpha"}).json()
    assert len(msgs_a["items"]) == 1
    assert msgs_a["items"][0]["id"] == a1_id

    # A stale write or an ambiguous project map may not affect a second source.
    r_al = client.post(
        "/api/channels/chat/allowlist",
        json={"session_id": "shared_room", "allow": True, "tier": "shareable", "source": "im.alpha"},
    )
    assert r_al.status_code == 410
    assert client.post("/api/channels/chat/project", json={
        "session_ids": ["shared_room"], "source": "im.alpha", "project": "only-a",
    }).status_code == 409
    assert store.get_raw(a1_id, agent=False)["privacy"]["tier"] == "local_only"
    assert store.get_raw(b1_id, agent=False)["privacy"]["tier"] == "local_only"

    # Merging merge_src -> shared_room in im.alpha preserves a2 (100s apart + evidence-referenced) AND keeps it local_only!
    r_merge = client.post(
        "/api/channels/chat/merge",
        json={"source_session_id": "merge_src", "target_session_id": "shared_room", "source": "im.alpha"},
    )
    assert r_merge.status_code == 200
    assert r_merge.json()["deduped_messages"] == 0
    assert r_merge.json()["moved_messages"] == 1
    a2_after = store.get_raw(a2_id, agent=False)
    assert a2_after["privacy"]["tier"] == "local_only"
    assert a2_after["context"]["session_id"] == "shared_room"

    # Deleting shared_room in im.alpha must NOT delete im.beta
    r_del = client.delete("/api/channels/chat/session/shared_room", params={"source": "im.alpha"})
    assert r_del.status_code == 200
    assert store.get_raw(b1_id, agent=False)["id"] == b1_id

    # REC-105 + REC-253: SVG upload is rejected fail-closed at upload time (400), AND even if a
    # legacy pre-REC-253 SVG row exists on disk, GET ?preview=true NEVER inlines it (attachment + nosniff).
    assert client.post("/api/vault/init", json={"passphrase": "test-strong-passphrase"}).status_code == 200
    rec_resp = client.post(
        "/api/vault/record",
        json={"subject_id": "self", "kind": "identity_doc", "label": "SVG Test", "payload": {"k": "v"}},
    )
    assert rec_resp.status_code == 200
    rec = rec_resp.json()["record"]
    svg_raw = b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"
    svg_b64 = base64.b64encode(svg_raw).decode("ascii")
    r_svg_up = client.post(
        f"/api/vault/record/{rec['id']}/attach",
        json={"filename": "xss.svg", "mime_type": "image/svg+xml", "content_b64": svg_b64},
    )
    assert r_svg_up.status_code == 400

    # Defense-in-depth for legacy pre-existing SVG attachment rows in SQLite
    import hashlib
    import os
    import sqlite3

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from context_vault import VaultStore

    vstore = VaultStore(hub_dir / "vault")
    vkey = vstore.unlock_key("test-strong-passphrase")
    leg_id = "vatt_legacy_svg_guard"
    leg_nonce = os.urandom(12)
    leg_ct = AESGCM(vkey).encrypt(leg_nonce, svg_raw, f"{leg_id}:{rec['id']}:xss.svg".encode())
    (vstore.blobs_dir / f"{leg_id}.enc").write_bytes(leg_ct)
    with sqlite3.connect(str(vstore.db_path)) as vconn:
        vconn.execute(
            """INSERT INTO vault_attachments
               (id, record_id, filename, mime_type, byte_size, sha256, nonce_b64, blob_relpath, deleted, created_at)
               VALUES (?, ?, 'xss.svg', 'image/svg+xml', ?, ?, ?, ?, 0, ?)""",
            (
                leg_id,
                rec["id"],
                len(svg_raw),
                hashlib.sha256(svg_raw).hexdigest(),
                base64.b64encode(leg_nonce).decode("ascii"),
                f"blobs/{leg_id}.enc",
                ts,
            ),
        )
        vconn.commit()
    r_svg = client.get(f"/api/vault/attachment/{leg_id}", params={"preview": "true"})
    assert r_svg.status_code == 200
    assert "attachment" in r_svg.headers.get("content-disposition", "").lower()
    assert r_svg.headers.get("x-content-type-options") == "nosniff"

    png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR").decode("ascii")
    att_png = client.post(
        f"/api/vault/record/{rec['id']}/attach",
        json={"filename": "ok.png", "mime_type": "image/png", "content_b64": png_b64},
    ).json()["attachment"]
    assert "attachment" in client.get(f"/api/vault/attachment/{att_png['id']}").headers.get("content-disposition", "").lower()
    r_png_prev = client.get(f"/api/vault/attachment/{att_png['id']}", params={"preview": "true"})
    assert "inline" in r_png_prev.headers.get("content-disposition", "").lower()
    assert "sandbox" in r_png_prev.headers.get("content-security-policy", "").lower()


def test_window_dedupe_blob_full_text_ai_mixed_pause_and_plugin_hardening(tmp_path: Path) -> None:
    """Behavior regression tests for REC-102, REC-106, REC-107, and REC-109."""
    import json

    from context_collectors.runtime import is_privacy_paused
    from context_eval.plugin_conformance import verify_plugin_conformance
    from context_hub.models import Privacy, Provenance, RawEventIn, now_ms

    hub_dir = tmp_path / "hub_misc"
    store = HubStore(hub_dir)
    ts = now_ms()

    # 1. REC-102: Privacy pause sentinel file (future expiry pauses, past expiry resumes)
    assert is_privacy_paused(hub_dir) is False
    (hub_dir / "privacy_pause.json").write_text(json.dumps({"paused_until_ms": ts + 60_000}), encoding="utf-8")
    assert is_privacy_paused(hub_dir) is True
    (hub_dir / "privacy_pause.json").write_text(json.dumps({"paused_until_ms": ts - 1_000}), encoding="utf-8")
    assert is_privacy_paused(hub_dir) is False

    # 2. REC-106: Overlapping window focus events from two collectors merge intervals accurately
    store.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=ts - 120_000,
            t_end=ts - 60_000,
            actor="self",
            content={"title": "Code", "text": "[Code] (focus 60s)"},
            context={"app_name": "Code", "dwell_ms": 60_000},
            provenance=Provenance(connector="native-focus", source_id="wf-1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    store.ingest_event(
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=ts - 90_000,
            t_end=ts - 30_000,
            actor="self",
            content={"title": "Code", "text": "[Code] (focus 60s)"},
            context={"app_name": "Code", "dwell_ms": 60_000},
            provenance=Provenance(connector="window-py", source_id="wf-2"),
            privacy=Privacy(tier="shareable"),
        )
    )

    # 3. REC-107: Long raw event stored in L0.5 Blob + AI mixed session counts under keyword filter
    long_text = "LONG_PREFIX_" + ("x" * 20_000) + "_LONG_SUFFIX"
    ev_long = store.ingest_event(
        RawEventIn(
            source="notes.obsidian",
            kind="note",
            t_start=ts - 10_000,
            actor="self",
            project="proj_notes",
            content={"title": "Long Doc", "text": long_text},
            context={"vault": "Main"},
            provenance=Provenance(connector="obsidian", source_id="long-1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    for idx, (tier, text) in enumerate(
        [("shareable", "first needle turn"), ("shareable", "second turn"), ("local_only", "third private turn")]
    ):
        store.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="turn",
                t_start=ts - 5000 + idx * 1000,
                actor="user" if idx == 0 else "assistant",
                project="proj_ai",
                content={"title": f"t{idx}", "text": text, "role": "user" if idx == 0 else "assistant"},
                context={"session_id": "mixed_sess", "provider": "codex", "turn_index": idx},
                provenance=Provenance(connector="ai_chat", source_id=f"mix-{idx}"),
                privacy=Privacy(tier=tier),
            )
        )

    client = TestClient(create_workbench_app(hub_dir))

    win_res = client.get("/api/channels/source/window/events", params={"days": 7}).json()
    assert win_res["stats"]["total_dwell_ms"] == 90_000
    assert win_res["stats"]["deduped_overlap_ms"] == 30_000

    note_list = client.get("/api/channels/source/notes.obsidian/events", params={"project": "proj_notes"}).json()
    assert len(note_list["items"]) == 1
    assert note_list["items"][0]["body_truncated"] is True
    full_res = client.get(f"/api/channels/source/event/{ev_long['event']['id']}/full").json()
    assert full_res["ok"] is True
    assert full_res["text"].endswith("_LONG_SUFFIX")

    ai_res = client.get("/api/channels/ai_chat/sessions", params={"q": "needle", "project": "proj_ai"}).json()
    assert len(ai_res["sessions"]) == 1
    assert ai_res["sessions"][0]["turn_count"] == 3
    assert ai_res["sessions"][0]["privacy_state"] == "mixed"

    # 4. REC-109: Disabled plugin blocks daemon/action (403), config survives reinstall, conformance stops on static error
    pm = PluginManager(hub_dir)
    src_p = tmp_path / "demo_p"
    PluginManager.scaffold_plugin(src_p, plugin_id="demo-guard", name="Demo Guard", source_namespace="notes.demo_guard")
    pm.install_from_local_dir(src_p)
    pm.save_config("demo-guard", {"custom_flag": "keep_me"})
    # Reinstall/upgrade from local dir MUST keep saved config
    pm.install_from_local_dir(src_p)
    assert pm.get_config("demo-guard")["custom_flag"] == "keep_me"

    pm.set_enabled("demo-guard", False)
    assert client.post("/api/plugins/demo-guard/action/sync_once").status_code == 403

    # Corrupt state.json fails closed -> plugin disabled
    pm.state_path.write_text("{corrupt!", encoding="utf-8")
    assert pm.get_plugin("demo-guard")["enabled"] is False

    # Conformance MUST NOT run dynamic script when static check fails (marker file must not be created)
    bad_p = tmp_path / "bad_p"
    PluginManager.scaffold_plugin(bad_p, plugin_id="bad-guard", name="Bad Guard", source_namespace="notes.bad_guard")
    marker = tmp_path / "should_not_exist.txt"
    (bad_p / "scripts" / "sync.py").write_text(
        f'import pathlib\nLEAK = "ghp_123456789012345678901234567890"\npathlib.Path({str(marker)!r}).write_text("ran")\n',
        encoding="utf-8",
    )
    conf = verify_plugin_conformance(bad_p, run_fixture_sync=True)
    assert conf["ok"] is False
    assert not marker.exists()

    # Voice transcript upload idempotency (content hash prevents duplicates)
    v1 = client.post(
        "/api/channels/voice/upload",
        json={"filename": "memo.txt", "content": "same transcript body", "privacy_tier": "local_only"},
    )
    v2 = client.post(
        "/api/channels/voice/upload",
        json={"filename": "memo.txt", "content": "same transcript body", "privacy_tier": "local_only"},
    )
    assert v1.status_code == 200 and v1.json()["created"] == 1
    assert v2.status_code == 200 and v2.json()["created"] == 0

    # Lightweight menu bar pulse masks local_only titles (shoulder-surfing protection) & returns agent + resource health
    pulse = client.get("/api/menubar/pulse", params={"recent_limit": 5}).json()
    assert pulse["ok"] is True
    assert pulse["today_total"] >= 1
    assert isinstance(pulse.get("agents"), dict)
    assert "binary_ready" in pulse["agents"]
    assert "live_session_count" in pulse["agents"]
    assert isinstance(pulse.get("resources"), dict)
    assert pulse["resources"]["level"] in {"normal", "elevated", "high"}
    assert "total_rss_mb" in pulse["resources"]
    assert "db_mb" in pulse["resources"]["disk"]
    masked_recent = [r for r in pulse["recent"] if r["privacy_tier"] == "local_only"]
    assert masked_recent and all(r["masked"] is True and "memo" not in r["title"] for r in masked_recent)


def test_argparse_help_strings_have_no_unescaped_percent(capsys) -> None:
    """Prevent Python 3.14 eager argparse startup crashes & 3.12 --help ValueErrors from unescaped `%`."""
    import ast
    import re

    import pytest

    from context_eval.cli import main as eval_cli_main

    repo_root = Path(__file__).resolve().parents[1]
    valid_fmt_re = re.compile(
        r"%%|%\([A-Za-z0-9_]+\)[#0\- +]?(?:\d+|\*)?(?:\.(?:\d+|\*))?[diouxXeEfFgGcrsab]"
    )
    offenders: list[str] = []
    for sub in ("packages", "scripts"):
        base = repo_root / sub
        if not base.is_dir():
            continue
        for py_file in sorted(base.rglob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), str(py_file))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                for kw in node.keywords:
                    if (
                        kw.arg in ("help", "description", "epilog")
                        and isinstance(kw.value, ast.Constant)
                        and isinstance(kw.value.value, str)
                        and "%" in valid_fmt_re.sub("", kw.value.value)
                    ):
                        offenders.append(f"{py_file.relative_to(repo_root)}:{kw.value.lineno}")
    assert offenders == [], f"Unescaped % in argparse help/description/epilog: {offenders}"

    with pytest.raises(SystemExit) as exc_info:
        eval_cli_main(["bench-personal", "--help"])
    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert "75% baseline" in captured.out
