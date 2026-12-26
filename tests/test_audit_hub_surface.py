"""Comprehensive TDD regression suite for Lane 3B (Hub External & Agent Surfaces) audit fixes.

Covers all confirmed P0, P1, P2, and P3 findings across:
- remote_mcp.py, mcp_server.py, api.py, cli.py
- knowledge_cards.py, knowledge_vault.py
- mobile_sync.py, mobile_bridge.py, mobile_export.py, mobile_feedback.py, agent_memory_import.py
- diagnostics_log.py, context_exchange.py, browser_context.py, context_brief.py, todo_attention.py,
  todo_review.py, todo_dispatch.py
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import http.server
import json
import re
import sqlite3
import stat
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from context_hub import (
    agent_pause,
    browser_context,
    cli,
    context_brief,
    context_exchange,
    diagnostics_log,
    knowledge_cards,
    knowledge_vault,
    mcp_server,
    mobile_bridge,
    mobile_export,
    mobile_feedback,
    mobile_sync,
    remote_mcp,
    todo_dispatch,
    todo_review,
)
from context_hub.agent_memory_import import import_agent_memories
from context_hub.api import _load_or_create_token, create_app, seed_demo_data
from context_hub.context_stream import RawContext
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.md_memory_bridge import memory_root_dir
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


def _pkce(verifier: str) -> tuple[str, str]:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _init_md_memory(data_dir: Path) -> MarkdownMemoryStore:
    ms = MarkdownMemoryStore(memory_root_dir(data_dir))
    ms.reindex_toc()
    return ms


def _seed_shareable_raw(store: HubStore, raw_id: str, text: str, *, project: str = "apollo") -> str:
    res = store.ingest_event(
        RawEventIn(
            id=raw_id,
            source="ai_chat",
            kind="chat_turn",
            t_start=now_ms() - 10_000,
            actor="self",
            project=project,
            content={"title": f"Note {raw_id}", "text": text},
            context={"role": "user", "session_id": f"sess_{raw_id}"},
            provenance=Provenance(connector="ai_chat", source_id=raw_id),
            privacy=Privacy(tier="shareable"),
        )
    )
    return str(res["event"]["id"])


# ===========================================================================
# 1. P0-4 & P1-7 — Remote MCP OAuth 2.1 Auth, Scope Escalation, CSRF, CORS, Refresh Auth
# ===========================================================================


def test_p0_4_and_p1_7_remote_mcp_oauth_owner_auth_scope_csrf_cors_and_refresh(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    store = HubStore(hub_dir)
    _seed_shareable_raw(store, "ev_oauth_1", "Apollo uses SQLite WAL.")
    store.close()

    app = remote_mcp.create_remote_mcp_app(
        hub_dir,
        public_base_url_getter=lambda: "https://tunnel.example.test",
    )
    client = TestClient(app)

    # Register a confidential client with ONLY memories:read scope
    reg = client.post(
        "/oauth/register",
        json={
            "client_name": "Scoped Client",
            "redirect_uris": ["https://client.example.test/cb"],
            "token_endpoint_auth_method": "client_secret_post",
            "scope": "memories:read",
        },
    )
    assert reg.status_code == 201
    cid = reg.json()["client_id"]
    csec = reg.json()["client_secret"]
    verifier, challenge = _pkce("z" * 64)

    # 1. Scope escalation MUST be rejected with 400 invalid_scope
    r_esc = client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": cid,
            "redirect_uri": "https://client.example.test/cb",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "scope": "memories:read knowledge:read memories:write",
        },
    )
    assert r_esc.status_code == 400
    assert r_esc.json()["error"] == "invalid_scope"

    # 2. Wildcard CORS MUST NOT apply to /oauth/authorize, while metadata endpoints still have it
    r_wk = client.get("/.well-known/oauth-protected-resource", headers={"Origin": "https://app.example"})
    assert r_wk.headers.get("access-control-allow-origin") == "*"

    r_auth_opt = client.options("/oauth/authorize", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r_auth_opt.headers

    r_get = client.get(
        "/oauth/authorize",
        headers={"Origin": "https://evil.example"},
        params={
            "response_type": "code",
            "client_id": cid,
            "redirect_uri": "https://client.example.test/cb",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "scope": "memories:read",
            "state": "st1",
        },
    )
    assert r_get.status_code == 200
    assert "access-control-allow-origin" not in r_get.headers
    assert 'name="owner_token"' in r_get.text

    con_id = re.search(r'name="consent_id" value="([^"]+)"', r_get.text).group(1)  # type: ignore[union-attr]
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', r_get.text).group(1)  # type: ignore[union-attr]

    # 3. Missing rm_oauth_csrf cookie MUST fail closed with 403 (even with valid csrf_token & owner_token)
    no_cookie_client = TestClient(app)
    r_nocookie = no_cookie_client.post(
        "/oauth/authorize",
        data={
            "consent_id": con_id,
            "csrf_token": csrf,
            "owner_token": app.state.oauth_owner_secret,
            "decision": "approve",
        },
        follow_redirects=False,
    )
    assert r_nocookie.status_code == 403
    assert r_nocookie.json()["error"] == "csrf_mismatch"

    # 4. Cross-origin POST /oauth/authorize MUST fail with 403
    r_xorigin = client.post(
        "/oauth/authorize",
        headers={"Origin": "https://evil.example"},
        data={
            "consent_id": con_id,
            "csrf_token": csrf,
            "owner_token": app.state.oauth_owner_secret,
            "decision": "approve",
        },
        follow_redirects=False,
    )
    assert r_xorigin.status_code == 403

    # 5. Unauthenticated POST /oauth/authorize approval (missing or wrong owner_token) MUST return 401
    r_no_owner = client.post(
        "/oauth/authorize",
        data={"consent_id": con_id, "csrf_token": csrf, "decision": "approve"},
        follow_redirects=False,
    )
    assert r_no_owner.status_code == 401
    assert r_no_owner.json()["error"] == "unauthorized_owner"

    r_bad_owner = client.post(
        "/oauth/authorize",
        data={
            "consent_id": con_id,
            "csrf_token": csrf,
            "owner_token": "wrong-owner-secret",
            "decision": "approve",
        },
        follow_redirects=False,
    )
    assert r_bad_owner.status_code == 401

    # 6. Valid CSRF cookie + valid owner_token approves and issues single-use authorization code
    r_ok = client.post(
        "/oauth/authorize",
        data={
            "consent_id": con_id,
            "csrf_token": csrf,
            "owner_token": app.state.oauth_owner_secret,
            "decision": "approve",
        },
        follow_redirects=False,
    )
    assert r_ok.status_code == 302
    code = parse_qs(urlparse(r_ok.headers["location"]).query)["code"][0]

    tok = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": "https://client.example.test/cb",
            "client_id": cid,
            "client_secret": csec,
            "code_verifier": verifier,
        },
    )
    assert tok.status_code == 200
    refresh_tok = tok.json()["refresh_token"]

    # 7. P1-7: Confidential client refresh_token MUST reject omitted client_id / client_secret with 401!
    r_ref_bypass = client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": refresh_tok},
    )
    assert r_ref_bypass.status_code == 401
    assert r_ref_bypass.json()["error"] == "invalid_client"

    # Valid confidential client credentials STILL succeed (token wasn't consumed by failed bypass)
    r_ref_ok = client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_tok,
            "client_id": cid,
            "client_secret": csec,
        },
    )
    assert r_ref_ok.status_code == 200
    assert r_ref_ok.json()["access_token"] != tok.json()["access_token"]


# ===========================================================================
# 2. P0-5 & P3 — Standalone Hub API LocalhostSecurityMiddleware, Token 0o600, Neutral Seed
# ===========================================================================


def test_p0_5_and_p3_standalone_api_localhost_security_token_mode_and_neutral_seed(tmp_path: Path) -> None:
    app = create_app(tmp_path)
    client = TestClient(app)

    # Token files created with 0o600 via atomic_write_text
    for name in ("owner", "agent"):
        tok_path = tmp_path / f"{name}.token"
        assert tok_path.is_file()
        assert stat.S_IMODE(tok_path.stat().st_mode) == 0o600
    _ = _load_or_create_token(tmp_path, "extra_tok")
    assert stat.S_IMODE((tmp_path / "extra_tok.token").stat().st_mode) == 0o600

    # DNS Rebinding: non-loopback Host header MUST be rejected with 403
    assert client.get("/api/v2/health", headers={"Host": "evil.com:8741"}).status_code == 403
    assert client.get("/api/v2/events", headers={"Host": "attacker.local:8741"}).status_code == 403
    assert client.post("/api/v2/demo/seed", headers={"Host": "evil.com:8741"}).status_code == 403

    # Origin: null and external Origin MUST be rejected with 403 (even preflightless POST & OPTIONS)
    for bad_origin in ("null", "https://evil.example", "http://evil.example:8741"):
        assert client.get("/api/v2/events", headers={"Origin": bad_origin}).status_code == 403
        assert client.post("/api/v2/demo/seed", headers={"Origin": bad_origin}).status_code == 403
        assert client.post("/api/v2/maintenance/rebuild", headers={"Origin": bad_origin}).status_code == 403
        opt = client.options("/api/v2/events", headers={"Origin": bad_origin})
        assert opt.status_code == 403
        assert "access-control-allow-origin" not in opt.headers

    # Extension origin restricted strictly to minimal capture/ingest endpoints (never owner read/admin!)
    ext_origin = "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    assert client.get("/api/v2/health", headers={"Origin": ext_origin}).status_code == 200
    assert (
        client.options(
            "/api/v2/events/batch",
            headers={"Origin": ext_origin, "Access-Control-Request-Method": "POST"},
        ).status_code
        in (200, 204)
    )
    assert (
        client.options(
            "/api/v2/events",
            headers={"Origin": ext_origin, "Access-Control-Request-Method": "POST"},
        ).status_code
        in (200, 204)
    )
    opt_get_events = client.options(
        "/api/v2/events",
        headers={"Origin": ext_origin, "Access-Control-Request-Method": "GET"},
    )
    assert opt_get_events.status_code == 403
    assert "access-control-allow-origin" not in opt_get_events.headers
    for blocked_method, blocked_path in (
        ("GET", "/api/v2/events"),
        ("OPTIONS", "/api/v2/events"),
        ("GET", "/api/v2/markdown"),
        ("GET", "/api/v2/markdown/file?path=MEMORY.md"),
        ("GET", "/api/v1/dream/config"),
        ("POST", "/api/v1/dream/run-now"),
        ("GET", "/api/v2/privacy/rules"),
        ("GET", "/api/v2/related"),
    ):
        resp = client.request(blocked_method, blocked_path, headers={"Origin": ext_origin})
        assert resp.status_code == 403, f"Expected 403 for extension {blocked_method} {blocked_path}"
        assert "access-control-allow-origin" not in resp.headers

    # P3: Neutralized seed_demo_data has zero hardcoded WeChat strings
    res = seed_demo_data(app.state.store)
    assert res["seeded"]["created"] == 5
    dumped = json.dumps(app.state.store.list_raw(limit=20, agent=False), ensure_ascii=False).lower()
    assert "wechat" not in dumped
    assert "微信" not in dumped


# ===========================================================================
# 3. P0-7 & P1-11 & P2/P3 — Knowledge Cards & Knowledge Vault Security / Visibility / Blobs
# ===========================================================================


def test_p0_7_and_p1_11_knowledge_cards_local_only_gate_openai_compat_redaction_blobs_and_md_mirror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_dir = tmp_path / "hub_kc_audit"
    store = HubStore(hub_dir)
    now = now_ms()

    # 1. Local-only episode with secret + vault.* event + expired event + ambient voice
    local_ev = store.ingest_event(
        RawEventIn(
            source="ai_chat",
            kind="turn",
            t_start=now - 60 * 60_000,
            t_end=now - 59 * 60_000,
            actor="self",
            project="apollo",
            content={
                "title": "私密复盘讨论",
                "text": "核心结论：把私密架构讨论仅留在本机处理，切勿发送到任何云端模型。测试密钥 ghp_1234567890abcdefghijklmnopqrstuvwx 绝不能明文落库。",
            },
            context={"session_id": "sess_priv", "role": "user"},
            provenance=Provenance(connector="ai_chat", source_id="kc_priv_1"),
            privacy=Privacy(tier="local_only"),
        )
    )
    priv_ep_id = str(local_ev["episode_id"])

    # vault.subsource event (must be excluded even though source != 'vault')
    ev_vault_sub = store.ingest_event(
        RawEventIn(
            source="vault.audit",
            kind="receipt",
            t_start=now - 58 * 60_000,
            actor="vault",
            project="apollo",
            content={"title": "Vault sub-event", "text": "VAULT_SUB_SECRET_MUST_NOT_APPEAR"},
            provenance=Provenance(connector="vault", source_id="kc_vsub_1"),
            privacy=Privacy(tier="shareable"),
        )
    )["event"]["id"]

    # Expired event (valid_until in the past)
    ev_expired = store.ingest_event(
        RawEventIn(
            source="browser",
            kind="article",
            t_start=now - 55 * 60_000,
            actor="self",
            project="apollo",
            content={"title": "Expired deep read", "text": "Expired article content " * 40},
            provenance=Provenance(connector="browser-mv3", source_id="kc_exp_1"),
            privacy=Privacy(tier="shareable"),
            valid_until=now - 10_000,
        )
    )["event"]["id"]

    # Unverified automatic ambient voice
    ev_ambient = store.ingest_event(
        RawEventIn(
            source="voice",
            kind="transcript",
            t_start=now - 54 * 60_000,
            actor="self",
            project="apollo",
            content={"title": "TV broadcast", "text": "欢迎收看本期节目，各位观众朋友们记得点赞关注评论区留言！" * 10},
            context={"capture_mode": "always_on", "speaker_assessment": "ambient_media"},
            provenance=Provenance(connector="audio", source_id="kc_amb_1"),
            privacy=Privacy(tier="shareable"),
        )
    )["event"]["id"]

    # Long shareable browser article (>1024 chars) compacted via slim-index
    long_body = ("架构洞察：本地索引与内容寻址分离。" * 40) + " TAIL_BLOB_NEEDLE_9988 " + ("核心原则：优先零拷贝读。" * 20)
    ev_long_web = store.ingest_event(
        RawEventIn(
            source="browser",
            kind="article",
            t_start=now - 50 * 60_000,
            actor="self",
            project="apollo",
            content={"title": "Long Architecture Article", "text": long_body},
            provenance=Provenance(connector="browser-mv3", source_id="kc_long_web_1"),
            privacy=Privacy(tier="shareable"),
        )
    )["event"]["id"]
    store.compact_l1_index(dry_run=False)

    kstore = knowledge_cards.KnowledgeCardStore(hub_dir, hub_store=store)

    # Verify visibility gates & slim-index blob resolution
    hub_conn = kstore._connect_hub_ro()
    assert hub_conn is not None
    try:
        assert kstore._load_hub_events_for_raw_item(hub_conn, ev_vault_sub, allow_local_only=True)[1] == []
        assert kstore._load_hub_events_for_raw_item(hub_conn, ev_expired, allow_local_only=True)[1] == []
        assert kstore._load_hub_events_for_voice_cluster(hub_conn, ev_ambient, allow_local_only=True)[1] == []
        _, web_events = kstore._load_hub_events_for_raw_item(hub_conn, ev_long_web, allow_local_only=False)
        assert len(web_events) == 1
        assert "TAIL_BLOB_NEEDLE_9988" in web_events[0]["body_text"]
    finally:
        hub_conn.close()

    # browser_min_chars=800 (>512 preview) MUST still discover compacted blob-backed article
    knowledge_cards.save_knowledge_config(hub_dir, {"browser_min_chars": 800})
    cands = kstore.list_candidate_contexts(limit=20, include_drafted=True)
    assert any(c.get("raw_id") == ev_long_web for c in cands)
    assert not any(c.get("raw_id") == ev_expired for c in cands)
    assert not any(c.get("voice_cluster_id") == ev_ambient for c in cands)

    # P0-7: Local-only safety gate MUST NEVER invoke cloud CLI runners when allow_local_only=True
    cli_called: list[str] = []
    monkeypatch.setattr(
        knowledge_cards,
        "detect_dream_runners",
        lambda *_a, **_kw: {
            "runners": [{"kind": "claude", "tier": "cli", "ready": True, "executable": "/bin/claude"}]
        },
    )
    monkeypatch.setattr(
        knowledge_cards,
        "_run_subprocess_with_pgkill",
        lambda argv, **_kw: (cli_called.append(argv[0]) or (0, "{}", "", False)),
    )
    obj_blocked, kind_blocked, _ = kstore._invoke_cli_json(
        "local_only secret prompt", runner_mode="auto", allow_local_only=True
    )
    assert obj_blocked is None
    assert kind_blocked == "privacy_blocked"
    assert cli_called == []

    # P0-7: Loopback openai_compat invocation works for local_only AND rejects non-loopback URLs
    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            body = json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {"worthy": True, "title": "Loopback Card", "conclusion": "Local ok", "items": []}
                                )
                            }
                        }
                    ]
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        from context_hub.dream_runner import save_dream_config

        save_dream_config(
            hub_dir,
            {"openai_compat": {"base_url": f"http://127.0.0.1:{port}/v1", "model": "local-qwen"}},
        )
        obj_oai, kind_oai, _ = kstore._invoke_cli_json(
            "extract local card", runner_mode="openai_compat", allow_local_only=True
        )
        assert kind_oai == "openai_compat"
        assert obj_oai is not None and obj_oai["title"] == "Loopback Card"

        # Non-loopback openai_compat MUST be blocked when allow_local_only=True
        save_dream_config(
            hub_dir,
            {"openai_compat": {"base_url": "https://api.openai.com/v1", "model": "gpt-4o"}},
        )
        obj_remote, kind_remote, _ = kstore._invoke_cli_json(
            "extract local card", runner_mode="openai_compat", allow_local_only=True
        )
        assert obj_remote is None and kind_remote == "privacy_blocked"
    finally:
        server.shutdown()
        server.server_close()

    # P1-11: Deterministic extraction & persistence + Markdown archive redact secrets!
    det_card = kstore.generate_card_for_source(
        episode_id=priv_ep_id, trigger_reason="manual", use_runner=False, allow_local_only=True
    )
    assert det_card["ok"] is True
    card_dump = json.dumps(det_card["card"], ensure_ascii=False)
    assert "ghp_1234567890abcdefghijklmnopqrstuvwx" not in card_dump

    # P1-10: _promote_to_ai_memory mirrors into <data_dir>/memory/ when Markdown-First is active
    ms = _init_md_memory(hub_dir)
    web_card_res = kstore.generate_card_for_source(
        raw_id=ev_long_web, trigger_reason="manual", use_runner=False, allow_local_only=False
    )
    assert web_card_res["ok"] is True
    promoted_ids = kstore._promote_to_ai_memory(str(web_card_res["card"]["id"]))
    assert promoted_ids
    assert any(c.project == "apollo" for c in ms.list_cards())

    # P1-10 (cross-lane dedup): if commit_curation_batch already mirrored created_ids into memory/,
    # _promote_to_ai_memory MUST NOT write a duplicate card or append a bogus second ID.
    cards_before = list(ms.list_cards())
    orig_commit = store.commit_curation_batch

    def _mirroring_commit(batch, *, allow_local_only=False):
        res = orig_commit(batch, allow_local_only=allow_local_only)
        for did in res.get("committed", {}).get("decisions") or []:
            ms.upsert_card(
                title="Pre-mirrored Decision",
                body="Mirrored by commit_curation_batch",
                kind="decision",
                scope="project",
                project="apollo",
                evidence_ids=[ev_long_web],
                card_id=str(did),
                reindex=True,
            )
        return res

    monkeypatch.setattr(store, "commit_curation_batch", _mirroring_commit)
    promoted_dedup = kstore._promote_to_ai_memory(str(web_card_res["card"]["id"]))
    assert len(promoted_dedup) == 1
    assert ms.get_card(promoted_dedup[0]) is not None
    assert len(ms.list_cards()) == len(cards_before) + 1

    # P3: Neutralized browser suffix regex contains zero third-party media brand names
    pat = knowledge_cards._BROWSER_SITE_SUFFIX_RE.pattern
    for brand in ("Threads", "小宇宙", "bilibili", "哔哩哔哩", "知乎", "Product Hunt"):
        assert brand not in pat

    # P2 (L11): ensure_valid_tempdir heals vanished TMPDIR before TemporaryDirectory in _invoke_cli_json
    vanished = tmp_path / "vanished_tmp"
    monkeypatch.setenv("TMPDIR", str(vanished))
    monkeypatch.setattr(
        knowledge_cards,
        "_run_subprocess_with_pgkill",
        lambda *_a, **_kw: (0, json.dumps({"title": "ok"}), "", False),
    )
    monkeypatch.setattr(knowledge_cards, "_build_cli_invocation", lambda kind, **_kw: ([kind], "p"))
    obj_healed, chosen_healed, _ = kstore._invoke_cli_json("hi", runner_mode="claude", allow_local_only=False)
    assert chosen_healed == "claude" and obj_healed == {"title": "ok"}

    store.close()


def test_p0_7_and_p2_knowledge_vault_local_only_block_gemini_readonly_and_0o600_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_dir = tmp_path / "hub_kv_audit"
    vault_dir = tmp_path / "vault_audit"
    store = HubStore(hub_dir)
    ev = store.ingest_event(
        RawEventIn(
            source="ai_chat",
            kind="turn",
            t_start=now_ms() - 60_000,
            actor="self",
            content={"title": "Private topic", "text": "LOCAL_ONLY_VAULT_LEAK_TEST"},
            provenance=Provenance(connector="ai_chat", source_id="kv_lo_1"),
            privacy=Privacy(tier="local_only"),
        )
    )
    vm = knowledge_vault.KnowledgeVaultManager(hub_dir, hub_store=store)
    vm.init_vault_skeleton(str(vault_dir))

    # P0-7: Staging local_only into Vault MUST fail closed!
    with pytest.raises(ValueError, match="privacy_blocked"):
        vm.stage_context_to_vault(episode_id=str(ev["episode_id"]), allow_local_only=True)

    # P0-7: Even if a local_only file already exists in raw/rawmemory/, trigger_vault_agent refuses cloud CLI!
    lo_file = vault_dir / "raw" / "rawmemory" / "2026-12-25-private.md"
    lo_file.write_text("---\ntitle: Private\nprivacy_tier: local_only\n---\nSecret\n", encoding="utf-8")
    trig = vm.trigger_vault_agent(action="ingest", target_paths=["raw/rawmemory/2026-12-25-private.md"])
    assert trig["ok"] is False and trig["error"] == "privacy_blocked"

    # P2: gemini lint honors read_only=True
    argv_ro, _ = knowledge_vault._build_vault_cli_invocation(
        "gemini", executable="/bin/gemini", prompt_text="lint", timeout_seconds=60, read_only=True
    )
    assert "--sandbox" in argv_ro and "--approval-mode" in argv_ro and "plan" in argv_ro

    # P2: vault_trigger_runs.jsonl created with 0o600
    vm._append_trigger_run({"day": "2026-12-25", "action": "lint", "llm_called": False})
    assert stat.S_IMODE(vm.runs_path.stat().st_mode) == 0o600
    store.close()


# ===========================================================================
# 4. P1-6 — Clean-Room agent_pause.py Enforcement Across All 5 Surfaces
# ===========================================================================


def test_p1_6_agent_pause_enforced_across_all_5_surfaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hub_dir = tmp_path / "hub_pause"
    store = HubStore(hub_dir)
    ev_id = _seed_shareable_raw(store, "ev_pause_1", "CANARY_PAUSE_DATA_777 Apollo decision.")
    store.commit_curation_batch(
        CurationBatchIn(
            curator_agent="owner",
            decisions=[
                DecisionCurationIn(
                    project="apollo",
                    topic="arch",
                    statement="CANARY_PAUSE_DECISION_777",
                    authority="user_confirmed",
                    evidence_ids=[ev_id],
                )
            ],
            memories=[
                MemoryCurationIn(
                    kind="preference",
                    title="CANARY_PAUSE_MEMORY_777",
                    body="Always keep secrets out of paused reads.",
                    project="apollo",
                    evidence_ids=[ev_id],
                )
            ],
        ),
        allow_local_only=False,
    )
    ep_id = store.list_episodes(limit=1)[0]["id"]

    # Activate Clean-Room Agent Pause
    (hub_dir / agent_pause.PAUSE_SNAPSHOT_FILENAME).write_text('{"paused": true}', encoding="utf-8")

    # Surface 1: MCP Server (`consolidate_memory` queue/status/lifecycle/lint)
    mcp = mcp_server.build_mcp_server(store, profile="compact")
    for act in ("queue", "status", "lifecycle", "lint"):
        _, res = asyncio.run(mcp.call_tool("consolidate_memory", {"action": act}))
        assert res.get("paused") is True, f"MCP consolidate_memory({act}) bypassed pause: {res}"
        assert "CANARY_PAUSE" not in json.dumps(res)

    # Surface 2: Hub HTTP API (all 13 agent-readable routes when role == "agent")
    api_app = create_app(hub_dir)
    api_client = TestClient(api_app)
    agent_hdr = {"Authorization": f"Bearer {api_app.state.agent_token}"}
    for path in (
        "/api/v2/events",
        f"/api/v2/events/{ev_id}",
        f"/api/v2/events/{ev_id}/content",
        "/api/v2/episodes",
        f"/api/v2/episodes/{ep_id}",
        "/api/v2/projects",
        "/api/v2/projects/apollo/state",
        "/api/v2/decisions",
        "/api/v2/memories",
        "/api/v2/search?q=CANARY_PAUSE",
        f"/api/v2/related?id={ev_id}",
        "/api/v2/context-pack?q=CANARY_PAUSE",
        "/api/v2/curation/queue",
    ):
        r = api_client.get(path, headers=agent_hdr)
        assert r.status_code == 200, f"{path} failed: {r.text}"
        body = r.json()
        assert body.get("paused") is True, f"API {path} bypassed agent_pause: {body}"
        assert "CANARY_PAUSE" not in r.text

    # Surface 3: Remote MCP (recall_memory auto/recent/project, unpinned expand_evidence, search_knowledge_vault, context://now)
    gstore = remote_mcp.RemoteMCPGrantStore(hub_dir)
    tok, grant = gstore.create_static_grant(label="Cloud", scopes=["memories:read", "knowledge:read"])
    for tool_name, args in (
        ("recall_memory", {"scope": "auto", "query": "CANARY_PAUSE"}),
        ("recall_memory", {"scope": "recent"}),
        ("recall_memory", {"scope": "project", "project": "apollo"}),
        ("expand_evidence", {"id": ev_id}),
        ("search_knowledge_vault", {"query": "apollo"}),
    ):
        payload, is_err, status_str, cnt = remote_mcp._execute_cloud_tool(hub_dir, grant, tool_name, args)
        assert status_str == "paused" and payload.get("paused") is True and cnt == 0 and not is_err
        assert "CANARY_PAUSE" not in json.dumps(payload)

    rm_app = remote_mcp.create_remote_mcp_app(hub_dir, public_base_url_getter=lambda: "https://rm.test")
    rm_client = TestClient(rm_app)
    res_now = rm_client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {tok}"},
        json={"jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {"uri": "context://now"}},
    )
    assert res_now.status_code == 200
    now_payload = json.loads(res_now.json()["result"]["contents"][0]["text"])
    assert now_payload.get("paused") is True and "CANARY_PAUSE" not in json.dumps(now_payload)

    # Surface 4: Mobile Bridge & Mobile Sync (skip inbox tasks & never call runner while paused)
    bridge_dir = tmp_path / "AgentBridge"
    (bridge_dir / "inbox").mkdir(parents=True)
    (bridge_dir / "outbox").mkdir(parents=True)
    (bridge_dir / "inbox" / "task_pause_1.json").write_text(
        json.dumps({"task_id": "task_pause_1", "prompt": "What is CANARY_PAUSE?"}),
        encoding="utf-8",
    )
    runner_called: list[str] = []
    b_res = mobile_bridge.process_mobile_agent_inbox(
        store,
        bridge_dir,
        runner=lambda p, _pack: (runner_called.append(p) or "reply"),
    )
    assert b_res.get("skipped") == "agent_paused"
    assert runner_called == []
    assert not (bridge_dir / "outbox" / "task_pause_1.json").exists()

    # Mobile Sync also enforces agent_pause (never dispatches inbox runner when paused)
    mob_out_pause = tmp_path / "MobileSyncPausedOut"
    mob_bridge_pause = tmp_path / "MobileSyncPausedBridge"
    (mob_bridge_pause / "inbox").mkdir(parents=True)
    (mob_bridge_pause / "outbox").mkdir(parents=True)
    (mob_bridge_pause / "inbox" / "task_sync_pause.json").write_text(
        json.dumps({"task_id": "task_sync_pause", "prompt": "What is CANARY_PAUSE?"}),
        encoding="utf-8",
    )
    (hub_dir / "mobile_sync.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "enabled": True,
                "output_dir": str(mob_out_pause),
                "bridge_dir": str(mob_bridge_pause),
                "agent": "claude",
                "max_days": 30,
            }
        ),
        encoding="utf-8",
    )
    sync_paused_res = mobile_sync.sync_if_enabled(store)
    assert sync_paused_res is not None
    assert sync_paused_res.get("skipped") == "agent_paused"
    assert not (mob_bridge_pause / "outbox" / "task_sync_pause.json").exists()

    # Surface 5: CLI `remember --dry-run` honors agent_pause AND SQLite fallback redacts secrets when unpaused
    rc = cli.main(
        [
            "--data-dir",
            str(hub_dir),
            "remember",
            "CANARY_PAUSE_MEMORY_777",
            "--body",
            "Always keep secrets out of paused reads.",
            "--quote",
            "remember this",
            "--dry-run",
            "--json",
        ]
    )
    assert rc == 0
    out_paused = json.loads(capsys.readouterr().out)
    assert out_paused.get("paused") is True
    assert "CANARY_PAUSE" not in json.dumps(out_paused)

    # Unpause -> CLI remember --dry-run SQLite fallback MUST redact sensitive values in output
    (hub_dir / agent_pause.PAUSE_SNAPSHOT_FILENAME).unlink()
    rc2 = cli.main(
        [
            "--data-dir",
            str(hub_dir),
            "remember",
            "Secret note",
            "--body",
            "token ghp_1234567890abcdefghijklmnopqrstuvwx email dev@example.com",
            "--quote",
            "user email dev@example.com",
            "--dry-run",
            "--json",
        ]
    )
    assert rc2 == 0
    out_redacted = capsys.readouterr().out
    assert "ghp_1234567890abcdefghijklmnopqrstuvwx" not in out_redacted
    assert "dev@example.com" not in out_redacted

    store.close()
    api_app.state.store.close()


# ===========================================================================
# 5. P1-8 — diagnostics_log.py Strict Mode & Export Key-Based Redaction
# ===========================================================================


def test_p1_8_diagnostics_log_secret_key_redaction_strict_and_export(tmp_path: Path) -> None:
    raw_extra = {
        "password": "my-plain-password",
        "cvv": "842",
        "passphrase": "correct horse battery staple",
        "api_key": "custom-unprefixed-key-value",
        "safe_metric": 42,
    }
    strict = diagnostics_log.scrub_diagnostic_value(raw_extra)
    for k in ("password", "cvv", "passphrase", "api_key"):
        assert strict[k] == "<REDACTED>"
    assert strict["safe_metric"] == 42

    exported = diagnostics_log._scrub_event_for_export({"kind": "err", **raw_extra, "extra": raw_extra})
    for k in ("password", "cvv", "passphrase", "api_key"):
        assert exported[k] == "<REDACTED>"
        assert exported["extra"][k] == "<REDACTED>"

    # End-to-end emit() in default strict mode never writes secret values to disk
    dlog = diagnostics_log.DiagnosticsLogger(tmp_path, component="test")
    dlog.emit("auth_check", detail="checked", extra=raw_extra)
    lines = [ln for ln in dlog.log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 1
    rec = json.loads(lines[0])
    for k in ("password", "cvv", "passphrase", "api_key"):
        assert rec[k] == "<REDACTED>"
    assert rec["safe_metric"] == 42
    # Strip volatile timestamp fields before checking the 3-digit CVV substring so
    # epoch-ms / ISO-ms values containing "842" never cause ~1% nondeterministic flakes.
    stable_disk = json.dumps(
        {k: v for k, v in rec.items() if k not in {"ts", "ts_ms"}},
        ensure_ascii=False,
    )
    for leaked in ("my-plain-password", "842", "correct horse battery staple", "custom-unprefixed-key-value"):
        assert leaked not in stable_disk


# ===========================================================================
# 6. P1-10 — Markdown-First Wiring Across Remote MCP, API, Full MCP, Mobile, Agent Import
# ===========================================================================


def test_p1_10_markdown_first_no_retraction_leak_across_surfaces(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_md"
    store = HubStore(hub_dir)
    ev_id = _seed_shareable_raw(store, "ev_md_1", "Apollo uses Rust for indexing and Python for control.")

    # Legacy SQLite memory AND decision that will be archived in Markdown Lens (stale in SQLite!)
    store.save_manual_memory(
        MemoryCurationIn(
            kind="fact",
            title="STALE_SQLITE_RETRACTED_CARD",
            body="RETRACTED_BODY_MUST_NEVER_LEAK_TO_MOBILE_OR_CLOUD",
            project="apollo",
            evidence_ids=[ev_id],
        ),
        author="owner",
    )
    store.commit_curation_batch(
        CurationBatchIn(
            curator_agent="owner",
            decisions=[
                DecisionCurationIn(
                    project="apollo",
                    topic="Legacy SQLite Decision",
                    statement="STALE_SQLITE_DECISION_MUST_NOT_LEAK",
                    authority="user_confirmed",
                    evidence_ids=[ev_id],
                )
            ],
        ),
        allow_local_only=False,
    )

    # Activate Markdown-First with 1 active card + 1 archived card + 1 active decision + 1 archived decision
    ms = _init_md_memory(hub_dir)
    active_card = ms.upsert_card(
        title="Active Markdown Preference",
        body="ACTIVE_MD_CARD_BODY_VISIBLE_EVERYWHERE",
        kind="preference",
        scope="project",
        project="apollo",
        evidence_ids=[ev_id],
        reindex=True,
    )
    retracted_card = ms.upsert_card(
        title="Archived Markdown Card",
        body="ARCHIVED_MD_CARD_MUST_NOT_LEAK",
        kind="fact",
        scope="project",
        project="apollo",
        evidence_ids=[ev_id],
        reindex=True,
    )
    ms.archive_card(retracted_card.rel_path, status="archived")
    ms.upsert_card(
        title="Active Markdown Decision",
        body="ACTIVE_MD_DECISION_VISIBLE_IN_API",
        kind="decision",
        scope="project",
        project="apollo",
        evidence_ids=[ev_id],
        reindex=True,
    )
    archived_decision = ms.upsert_card(
        title="Archived Markdown Decision",
        body="ARCHIVED_MD_DECISION_MUST_NOT_LEAK",
        kind="decision",
        scope="project",
        project="apollo",
        evidence_ids=[ev_id],
        reindex=True,
    )
    ms.archive_card(archived_decision.rel_path, status="archived")

    # 1. Remote MCP recall_memory, expand_evidence, remember, build_portable_context_brief
    gstore = remote_mcp.RemoteMCPGrantStore(hub_dir)
    _, grant = gstore.create_static_grant(label="Cloud", scopes=["memories:read", "memories:write"])
    rec_payload, is_err, _, _ = remote_mcp._execute_cloud_tool(
        hub_dir, grant, "recall_memory", {"query": "Apollo", "project": "apollo"}
    )
    assert not is_err
    rec_dump = json.dumps(rec_payload, ensure_ascii=False)
    assert "ACTIVE_MD_CARD_BODY_VISIBLE_EVERYWHERE" in rec_dump
    assert "RETRACTED_BODY_MUST_NEVER_LEAK_TO_MOBILE_OR_CLOUD" not in rec_dump
    assert "ARCHIVED_MD_CARD_MUST_NOT_LEAK" not in rec_dump

    exp_ok, exp_err, _, _ = remote_mcp._execute_cloud_tool(
        hub_dir, grant, "expand_evidence", {"id": active_card.id}
    )
    assert not exp_err and "ACTIVE_MD_CARD_BODY_VISIBLE_EVERYWHERE" in json.dumps(exp_ok)

    exp_arch, exp_arch_err, _, _ = remote_mcp._execute_cloud_tool(
        hub_dir, grant, "expand_evidence", {"id": retracted_card.id}
    )
    assert exp_arch_err is True

    rem_res, rem_err, _, _ = remote_mcp._execute_cloud_tool(
        hub_dir,
        grant,
        "remember",
        {
            "title": "Cloud Written MD Card",
            "body": "Written through cloud MCP directly into memory/.",
            "project": "apollo",
            "source_quote": "Remember to save cloud writes into Markdown-First memory.",
        },
    )
    assert not rem_err and rem_res.get("storage") == "markdown-first"
    assert any(c.title == "Cloud Written MD Card" for c in ms.list_cards())

    brief = remote_mcp.build_portable_context_brief(hub_dir, project="apollo", store=store)
    assert "ACTIVE_MD_CARD_BODY_VISIBLE_EVERYWHERE" in brief["markdown"]
    assert "RETRACTED_BODY_MUST_NEVER_LEAK_TO_MOBILE_OR_CLOUD" not in brief["markdown"]
    assert "ARCHIVED_MD_CARD_MUST_NOT_LEAK" not in brief["markdown"]

    # 2. Hub HTTP API (/api/v2/decisions, /api/v2/memories, /api/v2/context-pack, /api/v2/markdown, /api/v2/markdown/file)
    store.entity_registry.upsert_project("apollo", display_name="Apollo", aliases=["apo-alias"])
    api_app = create_app(hub_dir)
    api_client = TestClient(api_app)
    dec_r = api_client.get("/api/v2/decisions", params={"project": "apo-alias"}).json()
    assert dec_r.get("storage") == "markdown-first"
    dec_dump = json.dumps(dec_r, ensure_ascii=False)
    assert "ACTIVE_MD_DECISION_VISIBLE_IN_API" in dec_dump
    assert "STALE_SQLITE_DECISION_MUST_NOT_LEAK" not in dec_dump
    assert "ARCHIVED_MD_DECISION_MUST_NOT_LEAK" not in dec_dump
    # Agent role hides decision whose underlying evidence is private
    ev_priv_dec = store.ingest_event(
        RawEventIn(
            id="ev_priv_dec_1",
            source="ai_chat",
            kind="turn",
            t_start=now_ms(),
            actor="self",
            project="apollo",
            content={"title": "Private", "text": "PRIVATE_DECISION_EVIDENCE"},
            provenance=Provenance(connector="ai_chat", source_id="priv_dec_1"),
            privacy=Privacy(tier="local_only"),
        )
    )["event"]["id"]
    ms.upsert_card(
        title="Private Ev Decision",
        body="PRIVATE_EV_DECISION_HIDDEN_FROM_AGENT",
        kind="decision",
        scope="project",
        project="apollo",
        evidence_ids=[ev_priv_dec],
        reindex=True,
    )
    agent_dec_r = api_client.get(
        "/api/v2/decisions",
        params={"project": "apollo"},
        headers={"Authorization": f"Bearer {api_app.state.agent_token}"},
    ).json()
    assert "PRIVATE_EV_DECISION_HIDDEN_FROM_AGENT" not in json.dumps(agent_dec_r, ensure_ascii=False)
    assert "ACTIVE_MD_DECISION_VISIBLE_IN_API" in json.dumps(agent_dec_r, ensure_ascii=False)

    mem_r = api_client.get("/api/v2/memories").json()
    mem_dump = json.dumps(mem_r, ensure_ascii=False)
    assert "ACTIVE_MD_CARD_BODY_VISIBLE_EVERYWHERE" in mem_dump
    assert "RETRACTED_BODY_MUST_NEVER_LEAK_TO_MOBILE_OR_CLOUD" not in mem_dump
    md_list = api_client.get("/api/v2/markdown").json()
    assert md_list["storage"] == "markdown-first"
    assert any(it["path"] == "MEMORY.md" for it in md_list["items"])
    md_file = api_client.get("/api/v2/markdown/file", params={"path": "MEMORY.md"})
    assert md_file.status_code == 200 and "Active Markdown Preference" in md_file.text

    # 3. Full MCP get_context_pack resolves project alias before calling recall_markdown_memory
    full_mcp = mcp_server.build_mcp_server(store, profile="full")
    _, full_pack = asyncio.run(full_mcp.call_tool("get_context_pack", {"project": "apo-alias"}))
    md_cards = (full_pack.get("markdown_memory") or {}).get("cards") or []
    assert any(c["title"] == "Active Markdown Preference" for c in md_cards)

    # 4. Mobile export reads Markdown-First and NEVER leaks archived/stale SQLite cards
    mob_out = tmp_path / "MobileOut"
    exp_mob = mobile_export.export_mobile_snapshot(store, mob_out)
    assert exp_mob["ok"] is True
    mob_json = (mob_out / "memory_v2.json").read_text(encoding="utf-8")
    mob_md = (mob_out / "MEMORY.md").read_text(encoding="utf-8")
    assert "ACTIVE_MD_CARD_BODY_VISIBLE_EVERYWHERE" in mob_json
    assert "RETRACTED_BODY_MUST_NEVER_LEAK_TO_MOBILE_OR_CLOUD" not in mob_json
    assert "RETRACTED_BODY_MUST_NEVER_LEAK_TO_MOBILE_OR_CLOUD" not in mob_md
    assert "ARCHIVED_MD_CARD_MUST_NOT_LEAK" not in mob_json

    # 4b. Mobile bridge grounded pack uses Markdown-First and never leaks archived/stale SQLite cards
    mb_dir = tmp_path / "MobileBridgeMD"
    (mb_dir / "inbox").mkdir(parents=True)
    (mb_dir / "outbox").mkdir(parents=True)
    (mb_dir / "inbox" / "task_md_1.json").write_text(
        json.dumps({"task_id": "task_md_1", "prompt": "Apollo preferences", "project": "apollo"}),
        encoding="utf-8",
    )
    seen_packs: list[dict] = []
    mb_res = mobile_bridge.process_mobile_agent_inbox(
        store,
        mb_dir,
        runner=lambda _p, pack: (seen_packs.append(pack) or "Apollo uses Rust."),
    )
    assert mb_res["completed"] == 1 and seen_packs
    pack_dump = json.dumps(seen_packs[0], ensure_ascii=False)
    assert "ACTIVE_MD_CARD_BODY_VISIBLE_EVERYWHERE" in pack_dump
    assert "RETRACTED_BODY_MUST_NEVER_LEAK_TO_MOBILE_OR_CLOUD" not in pack_dump
    assert "ARCHIVED_MD_CARD_MUST_NOT_LEAK" not in pack_dump

    # 5. Mobile feedback _remember writes into Markdown-First
    bridge_dir = tmp_path / "MobileFeedbackBridge"
    (bridge_dir / "remember_queue").mkdir(parents=True)
    (bridge_dir / "remember_queue" / "req_md_1.json").write_text(
        json.dumps(
            {
                "request_id": "req_md_1",
                "title": "Mobile Quick Note MD",
                "body": "Saved from mobile companion into Markdown-First.",
                "source_quote": "Remember this mobile quick note.",
            }
        ),
        encoding="utf-8",
    )
    fb_res = mobile_feedback.process_mobile_feedback_queues(store, bridge_dir)
    assert fb_res["remembered"] == 1
    assert any(c.title == "Mobile Quick Note MD" for c in ms.list_cards())

    # 6. agent_memory_import mirrors into Markdown-First
    fake_home = tmp_path / "fake_home"
    claude_mem = fake_home / ".claude" / "projects" / "-Users-dev-apollo" / "memory"
    claude_mem.mkdir(parents=True)
    (claude_mem / "MEMORY.md").write_text(
        "# Apollo Notes\n\n- **Imported Rule**: Always run benchmarks before merging.\n",
        encoding="utf-8",
    )
    from context_hub.agent_memory_import import discover_agent_memories

    scan = discover_agent_memories(store, home_dir=fake_home)
    src_keys = [s["source_key"] for s in scan["sources"]]
    assert src_keys
    imp = import_agent_memories(store, source_keys=src_keys, authorized=True, home_dir=fake_home)
    assert imp["summary"]["added"] >= 1
    added_results = [r for r in imp["results"] if r.get("status") == "added"]
    assert added_results
    imported_mem_id = str(added_results[0]["memory_id"])
    imported_md_card = ms.get_card(imported_mem_id)
    assert imported_md_card is not None and imported_md_card.id == imported_mem_id
    matching_benchmark_cards = [c for c in ms.list_cards() if "benchmarks" in c.body]
    assert len(matching_benchmark_cards) == 1

    store.close()
    api_app.state.store.close()


# ===========================================================================
# 7. P1-15 & P3 — Mobile Bridge SF_DATALESS / .icloud Withdrawal & Atomic Receipt Ordering
# ===========================================================================


def test_p1_15_and_p3_mobile_bridge_evicted_withdrawal_and_receipt_ordering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_dir = tmp_path / "hub_mb"
    store = HubStore(hub_dir)
    ev_id = _seed_shareable_raw(store, "ev_mb_1", "Apollo launch date is Friday.")
    bridge_dir = tmp_path / "AgentBridge"
    (bridge_dir / "inbox").mkdir(parents=True)
    (bridge_dir / "outbox").mkdir(parents=True)
    (bridge_dir / "inbox" / "task_evict_1.json").write_text(
        json.dumps({"task_id": "task_evict_1", "prompt": "Apollo launch date"}),
        encoding="utf-8",
    )
    res1 = mobile_bridge.process_mobile_agent_inbox(store, bridge_dir)
    assert res1["completed"] == 1
    out_file = bridge_dir / "outbox" / "task_evict_1.json"
    assert out_file.is_file()

    # Downgrade underlying evidence -> stale reply MUST be withdrawn even if file is SF_DATALESS!
    store.update_raw_privacy(ev_id, "local_only")
    monkeypatch.setattr(mobile_bridge, "is_placeholder", lambda _p, _info: True)
    res2 = mobile_bridge.process_mobile_agent_inbox(store, bridge_dir, max_tasks=0)
    assert res2["withdrawn"] == 1
    withdrawn_doc = json.loads(out_file.read_text(encoding="utf-8"))
    assert withdrawn_doc["status"] == "withdrawn"

    # Also test legacy `.task.json.icloud` stub withdrawal when materialized file was evicted
    ev_id2 = _seed_shareable_raw(store, "ev_mb_2", "Apollo beta milestone details.")
    monkeypatch.setattr(mobile_bridge, "is_placeholder", lambda _p, _info: False)
    (bridge_dir / "inbox" / "task_stub_2.json").write_text(
        json.dumps({"task_id": "task_stub_2", "prompt": "Apollo beta milestone"}),
        encoding="utf-8",
    )
    assert mobile_bridge.process_mobile_agent_inbox(store, bridge_dir)["completed"] == 1
    out_file2 = bridge_dir / "outbox" / "task_stub_2.json"
    out_file2.unlink()
    (bridge_dir / "outbox" / ".task_stub_2.json.icloud").write_bytes(b"icloud-stub")
    store.update_raw_privacy(ev_id2, "local_only")
    res3 = mobile_bridge.process_mobile_agent_inbox(store, bridge_dir, max_tasks=0)
    assert res3["withdrawn"] == 1
    assert json.loads(out_file2.read_text(encoding="utf-8"))["status"] == "withdrawn"

    # P3: Receipt write failure MUST NOT leave an untracked outbox JSON file on disk
    _seed_shareable_raw(store, "ev_mb_3", "Apollo deployment checklist.")
    (bridge_dir / "inbox" / "task_dbfail_3.json").write_text(
        json.dumps({"task_id": "task_dbfail_3", "prompt": "Apollo deployment checklist"}),
        encoding="utf-8",
    )
    with store._tx(True) as conn:
        conn.execute(
            """CREATE TRIGGER fail_receipt_insert BEFORE INSERT ON mobile_response_receipts
               BEGIN SELECT RAISE(ABORT, 'simulated db error'); END"""
        )
    res_fail = mobile_bridge.process_mobile_agent_inbox(store, bridge_dir)
    assert res_fail["ok"] is False
    assert not (bridge_dir / "outbox" / "task_dbfail_3.json").exists()
    store.close()


# ===========================================================================
# 8. P1-16 — context_exchange.around() Timestamp-Tie Barrier Safety
# ===========================================================================


def test_p1_16_context_exchange_around_never_jumps_tied_barrier_by_id(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub_ex")
    stream = RawContext(store)
    t0 = now_ms() - 60_000

    def _put(raw_id: str, t_ms: int, role: str, *, tier: str = "shareable", turn_index: int | None = None) -> str:
        store.ingest_event(
            RawEventIn(
                id=raw_id,
                source="ai_chat",
                kind="chat_turn",
                t_start=t_ms,
                actor="self" if role == "user" else "helper",
                project="apollo",
                content={"text": f"msg {raw_id}"},
                context={"role": role, "session_id": "s1", "turn_index": turn_index},
                provenance=Provenance(connector="c1", source_id=raw_id),
                privacy=Privacy(tier=tier),  # type: ignore[arg-type]
            )
        )
        return raw_id

    _put("ev_a", t0 + 100, "user")
    _put("ev_b", t0 + 200, "user")  # anchor
    # Tied privacy barrier with lexicographically larger ID ('ev_z' > 'ev_b')
    _put("ev_z", t0 + 200, "user", tier="local_only", turn_index=0)

    stamp_b = stream.expand("ev_b")["stamp"]
    res = context_exchange.around(stream, "ev_b", stamp_b, radius=3)
    assert res["before"] == "boundary"
    assert res["after"] == "boundary"
    assert [it["id"] for it in res["items"]] == ["ev_b"]

    # Also test visible unordered sibling sharing anchor timestamp
    store2 = HubStore(tmp_path / "hub_ex2")
    stream2 = RawContext(store2)
    for rid, tm in (("ev_a", t0 + 100), ("ev_b", t0 + 200), ("ev_z", t0 + 200), ("ev_y", t0 + 300)):
        store2.ingest_event(
            RawEventIn(
                id=rid,
                source="ai_chat",
                kind="chat_turn",
                t_start=tm,
                actor="self",
                project="apollo",
                content={"text": f"msg {rid}"},
                context={"role": "user", "session_id": "s2"},
                provenance=Provenance(connector="c1", source_id=rid),
                privacy=Privacy(tier="shareable"),
            )
        )
    res2 = context_exchange.around(stream2, "ev_b", stream2.expand("ev_b")["stamp"], radius=3)
    assert res2["before"] == "unordered"
    assert res2["after"] == "unordered"
    assert [it["id"] for it in res2["items"]] == ["ev_b"]

    store.close()
    store2.close()


# ===========================================================================
# 9. P0-9 Surface Side — slim-index Blobs in browser_context, context_brief, mobile_export
# ===========================================================================


def test_p0_9_slim_index_blobs_browser_context_superseded_ticket_and_mobile_voice(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_blobs"
    store = HubStore(hub_dir)
    now = now_ms()

    # 1. browser_context: 1215-char content_note selection compacted by slim-index
    long_sel = ("A" * 600) + " TAIL_MARKER_BROWSER_77 " + ("B" * 591)
    assert len(long_sel) == 1215
    note_url = "https://docs.example.test/essay"
    store.ingest_event(
        RawEventIn(
            id="ev_bnote_1",
            source="browser",
            kind="content_note",
            t_start=now - 20_000,
            t_end=now - 20_000,
            actor="self",
            content={
                "title": "Deep Essay",
                "text": long_sel,
                "url": note_url,
                "url_norm": note_url,
            },
            context={
                "capture_method": "mv3",
                "engine": "chromium",
                "duration_source": "foreground",
                "profile_ref": "profile",
                "visit_id": "visit",
                "page_ref": "page",
                "capture_seq": 1,
                "parent_source_id": "mv3:visit",
                "curation_tier": "raw",
                "scroll_depth": 0,
                "dwell_ms": 500,
                "word_count": 200,
                "content_observed_at_ms": now - 20_000,
                "truncated": False,
                "note_target": "selection",
                "content_source": "selection",
                "action": "note",
                "action_source": "extension_command",
            },
            provenance=Provenance(connector="browser-mv3", source_id="mv3:visit#note-1", locator=note_url),
            privacy=Privacy(tier="shareable"),
        )
    )

    # 2. context_brief._superseded_ticket: unrelated long turn after slim-index MUST NOT suppress earlier ticket
    store.ingest_event(
        RawEventIn(
            id="ev_ask_ticket",
            source="ai_chat",
            kind="chat_turn",
            t_start=now - 10_000,
            actor="self",
            project="paper-kites",
            content={"title": "FERN-42 帮我安排布展。", "text": "FERN-42 帮我安排布展。"},
            context={"role": "user", "origin": "user", "session_id": "sess_ask"},
            provenance=Provenance(connector="ai_chat", source_id="ask_ticket_1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    store.ingest_event(
        RawEventIn(
            id="ev_unrelated_long",
            source="ai_chat",
            kind="chat_turn",
            t_start=now - 5_000,
            actor="self",
            project="paper-kites",
            content={"title": "Unrelated long note", "text": "Completely unrelated long essay about gardening. " * 40},
            context={"role": "user", "origin": "user", "session_id": "sess_other"},
            provenance=Provenance(connector="ai_chat", source_id="unrelated_long_1"),
            privacy=Privacy(tier="shareable"),
        )
    )

    # 3. mobile_export: voice recording >1024 chars with speaker_evidence span past char 512
    voice_prefix = "".join(
        f"第{i}条项目讨论记录：确认后端存储索引、客户端同步策略与发布时间表。"
        for i in range(1, 40)
    )
    assert len(voice_prefix) > 1100
    voice_quote = "我决定周五下午三点正式确认交付路线图"
    voice_text = voice_prefix + voice_quote + "。"
    q_start = voice_text.index(voice_quote)
    q_end = q_start + len(voice_quote)
    assert q_start > 512
    store.ingest_event(
        RawEventIn(
            id="ev_voice_long",
            source="voice",
            kind="transcript",
            t_start=now - 30_000,
            t_end=now - 25_000,
            actor="self",
            content={"title": "Long voice note", "text": voice_text},
            context={
                "capture_mode": "always_on",
                "transcript_status": "human_verified",
            },
            provenance=Provenance(connector="audio", source_id="v_long_1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    with store._tx(True) as conn:
        conn.execute(
            """UPDATE raw_events
               SET event_json = json_set(
                   event_json,
                   '$.context.speaker_assessment', 'personal_note',
                   '$.context.verified_at_ms', ?,
                   '$.context.speaker_evidence', json(?)
               )
               WHERE id = ?""",
            (now - 20_000, json.dumps([[q_start, q_end]]), "ev_voice_long"),
        )

    # Run slim-index compaction!
    store.compact_l1_index(dry_run=False)
    with store.read_snapshot() as conn:
        vrow = conn.execute(
            "SELECT body_text, body_blob_sha256 FROM raw_events WHERE id=?", ("ev_voice_long",)
        ).fetchone()
        assert vrow["body_blob_sha256"] is not None
        assert len(vrow["body_text"] or "") <= 512

    # Assert browser_context preserves full text, search past 512, and truncated=True
    db = sqlite3.connect(store.db_path, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        listed = browser_context.list_objects(db, q="TAIL_MARKER_BROWSER_77")
        assert len(listed["items"]) == 1
        assert listed["items"][0]["truncated"] is True
        oid = listed["items"][0]["id"]
        detail = browser_context.object_detail(db, oid)
        assert detail is not None
        note_hist = [h for h in detail["history"] if h["kind"] == "content_note"]
        assert len(note_hist) == 1
        assert len(note_hist[0]["text"]) == 1215
        assert "TAIL_MARKER_BROWSER_77" in note_hist[0]["text"]
    finally:
        db.close()

    # Assert context_brief AND todo_attention still surface FERN-42 despite unrelated compacted turn
    brief = context_brief.build_brief(store, project="paper-kites")
    assert any(it["id"] == "ev_ask_ticket" for it in brief["items"])
    with store.read_snapshot() as conn:
        raw_ask = conn.execute("SELECT * FROM raw_events WHERE id=?", ("ev_ask_ticket",)).fetchone()
        assert not context_brief._superseded_ticket(conn, raw_ask, "FERN-42 帮我安排布展。", now, blobs=store.blobs)

    # Also test todo_attention.recent_reviews with an agent reply + unrelated compacted turn
    store.ingest_event(
        RawEventIn(
            id="ev_reply_ticket",
            source="ai_chat",
            kind="chat_turn",
            t_start=now - 8_000,
            actor="assistant",
            project="paper-kites",
            content={"title": "reply", "text": "FERN-42 已经安排好了，请确认。"},
            context={"role": "assistant", "origin": "assistant", "session_id": "sess_ask"},
            provenance=Provenance(connector="ai_chat", source_id="reply_ticket_1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    from context_hub.todo_attention import recent_reviews
    from context_hub.todo_board import TodoBoard

    att = recent_reviews(TodoBoard(store), project="paper-kites", snapshot=True)
    assert att["items"], f"todo_attention falsely suppressed ticket via unrelated blob: {att}"

    # Now add a compacted turn that ACTUALLY mentions FERN-42 past char 512 -> MUST suppress!
    store.ingest_event(
        RawEventIn(
            id="ev_actual_supersede",
            source="ai_chat",
            kind="chat_turn",
            t_start=now - 1_000,
            actor="self",
            project="paper-kites",
            content={
                "title": "Followup",
                "text": ("Preface words about unrelated things. " * 25) + " FERN-42 不用帮我安排了。",
            },
            context={"role": "user", "origin": "user", "session_id": "sess_sup"},
            provenance=Provenance(connector="ai_chat", source_id="actual_sup_1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    store.compact_l1_index(dry_run=False)
    brief_after = context_brief.build_brief(store, project="paper-kites")
    assert not any(it["id"] == "ev_ask_ticket" for it in brief_after["items"])

    # Assert mobile_export still exports the >1024-char compacted verified voice note
    mob_out = tmp_path / "mob_voice"
    mob_res = mobile_export.export_mobile_snapshot(store, mob_out)
    assert mob_res["ok"] is True
    assert mob_res["stats"]["timeline_days"] >= 1
    timeline_files = list((mob_out / "timeline").glob("*.json"))
    assert any(voice_quote in fp.read_text(encoding="utf-8") for fp in timeline_files)

    store.close()


# ===========================================================================
# 10. P2 & P3 — Remote MCP Hardening, Mobile Sync Lock/L6, Mobile Export MAX,
#               Todo Review "hold", Todo Dispatch sqlite3.Error, CLI Store Close
# ===========================================================================


def test_p2_remote_mcp_int_params_cold_start_empty_project_cloudflared_and_tailscale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cold_dir = tmp_path / "cold_hub"
    gstore = remote_mcp.RemoteMCPGrantStore(cold_dir)
    tok, _ = gstore.create_static_grant(label="ColdBot", scopes=["memories:read", "knowledge:read"])
    app = remote_mcp.create_remote_mcp_app(cold_dir, public_base_url_getter=lambda: "https://cold.test")
    client = TestClient(app)
    hdr = {"Authorization": f"Bearer {tok}"}

    # 1. Non-integer tool args -> JSON-RPC -32602 (HTTP 200, NEVER HTTP 500)
    r_bad_int = client.post(
        "/mcp",
        headers=hdr,
        json={
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "recall_memory", "arguments": {"minutes": "not-an-int"}},
        },
    )
    assert r_bad_int.status_code == 200
    assert r_bad_int.json()["error"]["code"] == -32602

    r_bool_int = client.post(
        "/mcp",
        headers=hdr,
        json={
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "search_knowledge_vault", "arguments": {"limit": True}},
        },
    )
    assert r_bool_int.status_code == 200
    assert r_bool_int.json()["error"]["code"] == -32602

    # 2. Cold start (no hub.sqlite3) + project="" for scope="brief" -> clean 200 empty brief
    assert not (cold_dir / "hub.sqlite3").exists()
    r_brief = client.post(
        "/mcp",
        headers=hdr,
        json={
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {"name": "recall_memory", "arguments": {"scope": "brief", "project": ""}},
        },
    )
    assert r_brief.status_code == 200
    assert r_brief.json()["result"]["isError"] is False
    assert r_brief.json()["result"]["structuredContent"]["items"] == []

    # 3. _start_cloudflared redirects stdout to DEVNULL (prevents 64KiB pipe deadlock)
    seen_popen_kwargs: list[dict] = []

    class _FakeProc:
        def __init__(self) -> None:
            self.stderr = iter(["https://ok-demo.trycloudflare.com\n"])
            self.stdout = None
            self.stdin = None

        def poll(self) -> int | None:
            return None

        def terminate(self) -> None:
            return

        def wait(self, timeout: float = 1.0) -> int:
            return 0

    def _fake_popen(argv, **kwargs):
        seen_popen_kwargs.append(kwargs)
        return _FakeProc()

    monkeypatch.setattr(remote_mcp.subprocess, "Popen", _fake_popen)
    ctrl = remote_mcp.RemoteMCPController(cold_dir)
    url = ctrl._start_cloudflared("/bin/cloudflared", 8766, timeout_s=2.0)
    assert url == "https://ok-demo.trycloudflare.com"
    assert seen_popen_kwargs[0]["stdout"] == subprocess.DEVNULL
    ctrl._terminate_tunnel_locked()

    # 4. Tailscale Funnel startup failure tears down funnel even when self._running is False!
    ts_cmds: list[list[str]] = []

    def _fake_ts_run(cmd, **_kw):
        ts_cmds.append(cmd)
        if "funnel" in cmd and "--bg" in cmd:
            # Succeeds on funnel --bg, emits no ts.net URL
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "status" in cmd:
            # Fails to resolve DNSName -> triggers exception before self._running = True
            return SimpleNamespace(returncode=1, stdout="", stderr="status failed")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(remote_mcp, "detect_tunnel_binaries", lambda: {"cloudflared": None, "tailscale": "/bin/ts"})
    monkeypatch.setattr(remote_mcp.subprocess, "run", _fake_ts_run)
    ctrl_ts = remote_mcp.RemoteMCPController(cold_dir)
    with pytest.raises(RuntimeError, match="could not determine"):
        ctrl_ts.start(tunnel_mode="tailscale", port=0)
    assert any("off" in cmd and "funnel" in cmd for cmd in ts_cmds)


def test_p2_p3_mobile_sync_lock_corrupt_backup_export_max_todo_hold_dispatch_and_cli_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. mobile_sync: DreamRunLock uses mobile_sync.lock.guard (not dream.lock.guard) & _settings backs up corrupt JSON
    hub_dir = tmp_path / "hub_ms"
    store = HubStore(hub_dir)
    (hub_dir / "mobile_sync.json").write_text("{bad-json!!!", encoding="utf-8")
    with pytest.raises(ValueError):
        mobile_sync._settings(hub_dir)
    assert list(hub_dir.glob("mobile_sync.json.corrupt-*"))

    created_locks: list[object] = []
    orig_lock_cls = mobile_sync.DreamRunLock

    def _capture_lock(*args, **kwargs):
        lk = orig_lock_cls(*args, **kwargs)
        created_locks.append(lk)
        return lk

    monkeypatch.setattr(mobile_sync, "DreamRunLock", _capture_lock)
    (hub_dir / "mobile_sync.json").unlink()
    mobile_sync.sync_if_enabled(store)
    assert created_locks
    assert created_locks[0].lock_path.name == "mobile_sync.lock"  # type: ignore[attr-defined]
    assert created_locks[0]._guard.name == "mobile_sync.lock.guard"  # type: ignore[attr-defined]

    # 2. mobile_export: MAX(transcript_edited_at_ms, evidence_edited_at_ms) catches newer evidence_edited_at_ms
    now = now_ms()
    ev_ed = store.ingest_event(
        RawEventIn(
            id="ev_kc_ed_1",
            source="ai_chat",
            kind="turn",
            t_start=now - 60_000,
            actor="self",
            project="apollo",
            content={"title": "Edited note", "text": "核心结论：采用本地索引分离架构。"},
            context={
                "transcript_edited_at_ms": now - 50_000,  # OLDER than archived_at
                "evidence_edited_at_ms": now - 1_000,  # NEWER than archived_at!
            },
            provenance=Provenance(connector="ai_chat", source_id="ed_1"),
            privacy=Privacy(tier="shareable"),
        )
    )["event"]["id"]
    kstore = knowledge_cards.KnowledgeCardStore(hub_dir, hub_store=store)
    kc_res = kstore.generate_card_for_source(raw_id=ev_ed, trigger_reason="manual", use_runner=False)
    assert kc_res["ok"] is True
    cid = kc_res["card"]["id"]
    with kstore._tx(True) as kconn:
        kconn.execute("UPDATE knowledge_cards SET status='archived', updated_at=? WHERE id=?", (now - 10_000, cid))
    with store.read_snapshot() as hconn:
        loaded_cards = mobile_export._load_shareable_knowledge_cards(hub_dir, hconn)
    assert not any(c["id"] == cid for c in loaded_cards)

    # 3. todo_review: Review.page(group="hold") accepted without 400 error
    from context_hub.todo_board import TodoBoard

    todos = TodoBoard(store)
    rev = todo_review.Review(todos)
    page = rev.page(group="hold")
    assert "items" in page and "counts" in page

    # 4. todo_dispatch: Handoffs._finish catches sqlite3.Error around record_result
    from context_hub.session_host import Receipt
    from context_hub.todo_model import Attempt, Board, Task

    fake_attempt = Attempt(
        dispatch="disp_1",
        pid=1234,
        version=1,
        created=now,
        target_id="ev_1",
        target_stamp="a" * 64,
        host="codex",
        fresh=False,
        thread="th1",
        prompt_hash="b" * 64,
        target_fingerprint="c" * 64,
        cursor="c1",
        status="running",
        accepted=True,
        updated=now,
        premises={},
    )
    fake_task = Task(
        id="t_1",
        version=1,
        attempts=[fake_attempt],
    )
    fake_board = Board(schema_version=1, since_ms=0, as_of_ms=now, cursor="c1", tasks={"t_1": fake_task})

    class _FakeFile:
        def change(self):
            class _Ctx:
                def __enter__(self_inner):
                    return fake_board

                def __exit__(self_inner, *_a):
                    return False

            return _Ctx()

    class _FakeTodos:
        file = _FakeFile()
        stream = SimpleNamespace(current=lambda _p, excerpt=1: {})

        def detail(self, _tid, task=None):
            return {"unavailable": False, "project": "apollo"}

    handoffs = todo_dispatch.Handoffs.__new__(todo_dispatch.Handoffs)
    handoffs.hub = store
    handoffs.todos = _FakeTodos()  # type: ignore[assignment]
    monkeypatch.setattr(todo_dispatch, "premises_current", lambda *_a, **_kw: True)
    monkeypatch.setattr(todo_dispatch, "watermark", lambda *_a, **_kw: None)

    def _boom(*_a, **_kw):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(todo_dispatch, "record_result", _boom)
    rcpt = Receipt(dispatch="disp_1", status="returned", accepted=True, thread="th1", reason="ok", artifact="done")
    handoffs._finish("t_1", rcpt)
    assert fake_attempt.status == "unknown"
    assert fake_attempt.reason == "result_unavailable"

    # 5. cli.py: HubStore.close() called on CLI commands (e.g. status, dream-status)
    closed_count = 0
    orig_close = HubStore.close

    def _spy_close(self_store):
        nonlocal closed_count
        closed_count += 1
        return orig_close(self_store)

    monkeypatch.setattr(HubStore, "close", _spy_close)
    assert cli.main(["--data-dir", str(hub_dir), "status"]) == 0
    assert cli.main(["--data-dir", str(hub_dir), "dream-status"]) == 0
    assert closed_count >= 2

    store.close()


# ===========================================================================
# 11. Follow-up Gap #2 — Reverse Markdown-First in context_brief._decisions
# ===========================================================================


def test_followup_gap2_reverse_md_first_context_brief_reads_markdown_decisions(tmp_path: Path) -> None:
    from context_hub.md_memory import MarkdownMemoryStore
    from context_hub.models import CurationBatchIn

    hub_dir = tmp_path / "hub_gap2_brief"
    store = HubStore(hub_dir)
    try:
        ms = MarkdownMemoryStore(hub_dir / "memory")
        ms.reindex_toc()
        now = now_ms()

        ev_ok = store.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="chat_turn",
                t_start=now - 120_000,
                actor="self",
                project="apollo",
                content={"title": "Apollo decision", "text": "Use local SQLite WAL with zero bundled keys."},
                context={"role": "user", "session_id": "s_brief_g2"},
                provenance=Provenance(connector="test", source_id="bg2-ok"),
                privacy=Privacy(tier="shareable"),
            )
        )["event"]["id"]
        ev_priv = store.ingest_event(
            RawEventIn(
                source="notes.manual",
                kind="note",
                t_start=now - 110_000,
                actor="self",
                project="apollo",
                content={"title": "Private", "text": "PRIVATE_BRIEF_EVIDENCE_999"},
                provenance=Provenance(connector="test", source_id="bg2-priv"),
                privacy=Privacy(tier="local_only"),
            )
        )["event"]["id"]

        # Seed a SQLite decision (mirrored to memory/), then archive it directly in MarkdownMemoryStore
        dec_sql_id = store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="test",
                decisions=[
                    {
                        "project": "apollo",
                        "topic": "Archived Brief Decision",
                        "statement": "ARCHIVED_BRIEF_DEC_HIDDEN_888",
                        "evidence_ids": [ev_ok],
                    }
                ],
            )
        )["committed"]["decisions"][0]
        ms.archive_card(dec_sql_id, reason="Owner archived in Markdown Lens")

        # Create active manual Markdown decision card + expired + private-cited cards
        live_card = ms.upsert_card(
            title="Manual Brief Decision",
            body="MANUAL_MD_BRIEF_DECISION_V1: Keep all release builds ad-hoc signed.",
            kind="decision",
            project="apollo",
            as_of="2026-12-20",
            evidence_ids=[ev_ok],
        )
        ms.upsert_card(
            title="Expired Brief Decision",
            body="EXPIRED_MD_BRIEF_DECISION_HIDDEN_111",
            kind="decision",
            project="apollo",
            as_of="2026-12-20",
            expires_at="2020-01-01",
            evidence_ids=[ev_ok],
        )
        ms.upsert_card(
            title="Private Brief Decision",
            body="PRIVATE_MD_BRIEF_DECISION_HIDDEN_222",
            kind="decision",
            project="apollo",
            as_of="2026-12-20",
            evidence_ids=[ev_priv],
        )

        brief1 = context_brief.build_brief(store, project="apollo", max_tokens=2000)
        dec_titles_1 = [it["title"] for it in brief1["items"] if it["type"] == "decision"]
        assert any("MANUAL_MD_BRIEF_DECISION_V1" in t for t in dec_titles_1)
        assert not any("ARCHIVED_BRIEF_DEC_HIDDEN_888" in t for t in dec_titles_1)
        assert not any("EXPIRED_MD_BRIEF_DECISION_HIDDEN_111" in t for t in dec_titles_1)
        assert not any("PRIVATE_MD_BRIEF_DECISION_HIDDEN_222" in t for t in dec_titles_1)

        # Hand-edit the Markdown card on disk -> brief immediately reflects the updated text
        card_path = ms.root / live_card.rel_path
        card_path.write_text(
            card_path.read_text(encoding="utf-8").replace(
                "MANUAL_MD_BRIEF_DECISION_V1", "MANUAL_MD_BRIEF_DECISION_EDITED_V2"
            ),
            encoding="utf-8",
        )
        brief2 = context_brief.build_brief(store, project="apollo", max_tokens=2000)
        dec_titles_2 = [it["title"] for it in brief2["items"] if it["type"] == "decision"]
        assert any("MANUAL_MD_BRIEF_DECISION_EDITED_V2" in t for t in dec_titles_2)
        assert not any("MANUAL_MD_BRIEF_DECISION_V1" in t for t in dec_titles_2)

        # Bug #1 regression: default today's local `as_of` is included; future `as_of` is excluded
        from datetime import date, timedelta

        ms.upsert_card(
            title="Today Default AsOf Decision",
            body="TODAY_LOCAL_ASOF_DECISION_VISIBLE_333",
            kind="decision",
            project="apollo",
            evidence_ids=[ev_ok],
        )
        ms.upsert_card(
            title="Future AsOf Decision",
            body="FUTURE_ASOF_DECISION_HIDDEN_444",
            kind="decision",
            project="apollo",
            as_of=(date.today() + timedelta(days=2)).isoformat(),
            evidence_ids=[ev_ok],
        )
        brief_today = context_brief.build_brief(store, project="apollo", max_tokens=2000)
        titles_today = [it["title"] for it in brief_today["items"] if it["type"] == "decision"]
        assert any("TODAY_LOCAL_ASOF_DECISION_VISIBLE_333" in t for t in titles_today)
        assert not any("FUTURE_ASOF_DECISION_HIDDEN_444" in t for t in titles_today)

        # Bug #2 regression: SQLite decisions with non-user_confirmed authority must NOT bypass via owner/manual author
        store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="owner",
                decisions=[
                    {
                        "project": "apollo",
                        "topic": "Observed Owner Decision",
                        "statement": "OBSERVED_AUTHORITY_BYPASS_HIDDEN_555",
                        "authority": "observed",
                        "evidence_ids": [ev_ok],
                    },
                    {
                        "project": "apollo",
                        "topic": "Assistant Suggested Decision",
                        "statement": "ASSISTANT_SUGGESTED_BYPASS_HIDDEN_666",
                        "authority": "assistant_suggested",
                        "evidence_ids": [ev_ok],
                    },
                ],
            )
        )
        brief_auth = context_brief.build_brief(store, project="apollo", max_tokens=2000)
        titles_auth = [it["title"] for it in brief_auth["items"] if it["type"] == "decision"]
        assert not any("OBSERVED_AUTHORITY_BYPASS_HIDDEN_555" in t for t in titles_auth)
        assert not any("ASSISTANT_SUGGESTED_BYPASS_HIDDEN_666" in t for t in titles_auth)

        # Bug #3 regression: newest-first ordering prevents alphabetical eviction of newer decisions past 5-item cap
        hub_ord = tmp_path / "hub_gap2_brief_ord"
        store_ord = HubStore(hub_ord)
        try:
            ms_ord = MarkdownMemoryStore(hub_ord / "memory")
            ms_ord.reindex_toc()
            ev_o = store_ord.ingest_event(
                RawEventIn(
                    source="ai_chat",
                    kind="chat_turn",
                    t_start=now - 60_000,
                    actor="self",
                    project="apollo",
                    content={"title": "Order", "text": "Ordering test evidence."},
                    context={"role": "user", "session_id": "s_ord"},
                    provenance=Provenance(connector="test", source_id="ord-1"),
                    privacy=Privacy(tier="shareable"),
                )
            )["event"]["id"]
            for idx, prefix in enumerate(("aaa", "bbb", "ccc", "ddd", "eee")):
                ms_ord.upsert_card(
                    title=f"{prefix}_old_decision",
                    body=f"OLD_DEC_{prefix.upper()}",
                    kind="decision",
                    project="apollo",
                    as_of=f"2026-12-{10 + idx:02d}",
                    evidence_ids=[ev_o],
                )
            ms_ord.upsert_card(
                title="zzz_newest_decision",
                body="ZZZ_NEWEST_DECISION_MUST_WIN",
                kind="decision",
                project="apollo",
                as_of="2026-12-15",
                evidence_ids=[ev_o],
            )
            brief_ord = context_brief.build_brief(store_ord, project="apollo", max_tokens=2000)
            ord_titles = [it["title"] for it in brief_ord["items"] if it["type"] == "decision"]
            assert len(ord_titles) == 5
            assert ord_titles[0] == "ZZZ_NEWEST_DECISION_MUST_WIN"
            assert "OLD_DEC_AAA" not in ord_titles
        finally:
            store_ord.close()
    finally:
        store.close()


# ===========================================================================
# 12. Follow-up Gap #3 — execute_recall Unified Budget & <= 50-line Alignment
# ===========================================================================


def test_followup_gap3_execute_recall_unified_budget_and_50_line_alignment(tmp_path: Path) -> None:
    from context_hub import curation_rules, knowledge_vault, mcp_server
    from context_hub.markdown_sync import estimate_text_tokens
    from context_hub.md_memory import MarkdownMemoryStore
    from context_hub.models import CurationBatchIn

    # 1. Verify MEMORY.md <= 200 lines cap alignment (Wave 3A raised cap from 50 to 200)
    assert "<= 200 lines" in mcp_server.MCP_INSTRUCTIONS
    assert "<= 50 lines" not in mcp_server.MCP_INSTRUCTIONS
    assert "≤ 200 lines" in curation_rules.ALWAYS_ON_MEMORY_RULE
    assert "≤ 50 lines" not in curation_rules.ALWAYS_ON_MEMORY_RULE
    assert "200 行" in curation_rules._FALLBACK_RULES
    assert "50 行" not in curation_rules._FALLBACK_RULES
    assert "≤200 行" in curation_rules.build_curator_prompt()
    assert "≤50 行" not in curation_rules.build_curator_prompt()
    assert "≤200 行" in curation_rules.build_dream_prompt()
    assert "≤50 行" not in curation_rules.build_dream_prompt()

    # 2. Verify execute_recall allocates a single unified max_tokens budget (no double-spend!)
    hub_dir = tmp_path / "hub_gap3_budget"
    store = HubStore(hub_dir)
    try:
        ms = MarkdownMemoryStore(hub_dir / "memory")
        ms.reindex_toc()
        now = now_ms()

        # Populate rich SQLite events, memories, decisions, live_context, markdown_memory, and knowledge_vault
        ev_ids: list[str] = []
        for i in range(10):
            ev_id = store.ingest_event(
                RawEventIn(
                    source="ai_chat",
                    kind="chat_turn",
                    t_start=now - (10 - i) * 60_000,
                    actor="self",
                    project="apollo",
                    content={
                        "title": f"Architecture note {i}",
                        "text": f"Apollo architecture design discussion topic {i} " + ("details " * 40),
                    },
                    context={"role": "user", "session_id": f"s_b_{i}"},
                    provenance=Provenance(connector="test", source_id=f"b3-{i}"),
                    privacy=Privacy(tier="shareable"),
                )
            )["event"]["id"]
            ev_ids.append(ev_id)

        # Upcoming live_context items
        for i in range(6):
            store.ingest_event(
                RawEventIn(
                    source="calendar.local",
                    kind="calendar_event",
                    t_start=now + (i + 1) * 3_600_000,
                    t_end=now + (i + 2) * 3_600_000,
                    valid_until=now + (i + 3) * 3_600_000,
                    actor="self",
                    project="apollo",
                    content={"title": f"Architecture sync meeting {i} " + ("agenda " * 15), "text": "Meeting"},
                    context={"state": "confirmed"},
                    provenance=Provenance(connector="cal", source_id=f"cal-b3-{i}"),
                    privacy=Privacy(tier="shareable"),
                )
            )

        store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="test",
                decisions=[
                    {
                        "project": "apollo",
                        "topic": f"Architecture decision {i}",
                        "statement": f"Apollo architecture decision statement {i} " + ("rationale " * 25),
                        "evidence_ids": [ev_ids[i]],
                    }
                    for i in range(5)
                ],
                memories=[
                    {
                        "title": f"Architecture preference {i}",
                        "body": f"Apollo architecture workflow body {i} " + ("guidance " * 30),
                        "kind": "preference",
                        "project": "apollo",
                        "evidence_ids": [ev_ids[i]],
                    }
                    for i in range(6)
                ],
            )
        )

        # Also configure a local knowledge vault with matching wiki pages
        kv_dir = tmp_path / "kv_vault"
        kv_dir.mkdir()
        for i in range(4):
            (kv_dir / f"apollo_architecture_{i}.md").write_text(
                f"---\ntitle: Apollo Architecture Guide {i}\ncategory: topic\n---\n\n"
                + ("Apollo architecture deep dive notes and implementation patterns. " * 25),
                encoding="utf-8",
            )
        kvm = knowledge_vault.KnowledgeVaultManager(hub_dir, hub_store=store)
        kvm.update_config({"vault_path": str(kv_dir), "mcp_recall_enabled": True})

        for budget in (300, 500, 1000):
            res_auto = mcp_server.execute_recall(
                store, query="Apollo architecture", project="apollo", scope="auto", max_tokens=budget
            )
            assert res_auto.get("max_tokens") == budget
            assert res_auto.get("approx_tokens", 0) <= budget
            md_toks = (
                estimate_text_tokens(json.dumps(res_auto["markdown_memory"], ensure_ascii=False, separators=(",", ":")))
                if res_auto.get("markdown_memory")
                else 0
            )
            live_toks = (
                estimate_text_tokens(json.dumps(res_auto["live_context"], ensure_ascii=False, separators=(",", ":")))
                if res_auto.get("live_context")
                else 0
            )
            kv_toks = (
                estimate_text_tokens(json.dumps(res_auto["knowledge_vault"], ensure_ascii=False, separators=(",", ":")))
                if res_auto.get("knowledge_vault")
                else 0
            )
            rendered_toks = estimate_text_tokens(str(res_auto.get("rendered_markdown") or ""))
            combined_content_toks = rendered_toks + md_toks + live_toks + kv_toks
            assert combined_content_toks <= budget, (
                f"auto recall double-spent budget {budget}: rendered={rendered_toks} + "
                f"md={md_toks} + live={live_toks} + kv={kv_toks} = {combined_content_toks}"
            )
            if res_auto.get("project_profiles"):
                assert res_auto.get("project_profile") == res_auto["project_profiles"][0]
            if budget >= 1000:
                assert (res_auto.get("markdown_memory") or {}).get("cards"), (
                    "budget=1000 recall should retain markdown_memory cards"
                )
                has_pack_content = bool(
                    res_auto.get("memories")
                    or res_auto.get("active_decisions")
                    or res_auto.get("raw_evidence")
                )
                assert has_pack_content, "budget=1000 recall should retain SQLite pack content"

            res_recent = mcp_server.execute_recall(store, scope="recent", max_tokens=budget)
            toks_recent = estimate_text_tokens(json.dumps(res_recent, ensure_ascii=False, separators=(",", ":")))
            assert toks_recent <= budget, f"recent recall exceeded budget {budget}: got {toks_recent} tokens"

        # Populate 15 distinct episodes in `apollo` to verify `scope="project"` budgets recent_episodes & retains markdown_memory
        for i in range(15):
            ev_ep_id = store.ingest_event(
                RawEventIn(
                    source="ai_chat",
                    kind="chat_turn",
                    t_start=now - (40 - i) * 3_600_000,
                    actor="self",
                    project="apollo",
                    content={
                        "title": f"Apollo milestone episode {i}",
                        "text": f"Apollo project episode {i} architectural summary " + ("milestone " * 20),
                    },
                    context={"role": "user", "session_id": f"s_proj_ep_{i}"},
                    provenance=Provenance(connector="test", source_id=f"b3-proj-ep-{i}"),
                    privacy=Privacy(tier="shareable"),
                )
            )["event"]["id"]
            if i == 0:
                ms.upsert_card(
                    title="Apollo Project Canonical Rule",
                    body="CANONICAL_MD_PROJECT_CARD_999: Keep local recall strictly bounded.",
                    kind="preference",
                    project="apollo",
                    evidence_ids=[ev_ep_id],
                )

        for proj_budget in (300, 1000):
            res_proj = mcp_server.execute_recall(
                store, project="apollo", scope="project", max_tokens=proj_budget
            )
            toks_proj = estimate_text_tokens(json.dumps(res_proj, ensure_ascii=False, separators=(",", ":")))
            assert toks_proj <= proj_budget, f"project recall exceeded budget {proj_budget}: got {toks_proj} tokens"
            if proj_budget >= 1000:
                mm = res_proj.get("markdown_memory") or {}
                assert mm.get("cards"), "scope='project' at budget=1000 must retain markdown_memory cards"
    finally:
        store.close()
