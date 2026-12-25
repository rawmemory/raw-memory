"""Comprehensive tests for Cloud Remote MCP (OAuth 2.1 + Streamable HTTP), Connect Hub Router,
Hard Cloud Privacy Wall, Tunnel Controller, and Portable Context Brief Exporter (REC-213).
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from context_eval.workbench_connect import build_connect_router
from context_hub.knowledge_vault import KnowledgeVaultManager
from context_hub.models import (
    CurationBatchIn,
    DecisionCurationIn,
    DynamicFocusItem,
    MemoryCurationIn,
    Privacy,
    Provenance,
    RawEventIn,
    UserProfileIn,
    now_ms,
)
from context_hub.remote_mcp import (
    CLOUD_SAFE_TOOL_NAMES,
    RemoteMCPGrantStore,
    build_portable_context_brief,
    create_remote_mcp_app,
    grants_file_path,
    state_file_path,
)
from context_hub.store import HubStore
from context_vault import VaultStore, default_vault_dir

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _pkce_pair(verifier: str) -> tuple[str, str]:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _seed_mixed_privacy_hub(tmp_path: Path) -> dict[str, object]:
    """Seed shareable data, local_only secrets, Vault T1/T2/T3 records, and a Knowledge Vault."""
    hub_dir = tmp_path / "hub"
    store = HubStore(hub_dir)
    ts = now_ms()

    # 1. Shareable raw event (with a synthetic email + token to verify outbound redaction)
    ev_share = store.ingest_event(
        RawEventIn(
            source="ai_chat",
            kind="turn",
            t_start=ts - 10_000,
            actor="user",
            project="apollo",
            content={
                "title": "Apollo architecture note",
                "text": (
                    "We chose SQLite WAL plus hybrid FTS5 for Apollo. "
                    "Contact alice@example.com with token ghp_1234567890abcdefghijklmnopqrstuvwx "
                    "and path /Users/alice/apollo/repo"
                ),
            },
            provenance=Provenance(connector="ai_chat", source_id="share-1"),
            privacy=Privacy(tier="shareable"),
        )
    )["event"]
    # NOTE: raw event containing ghp_ secret gets auto-locked to local_only by secret firewall!
    # Also seed a clean shareable raw event with an email (not a hard secret) so it stays shareable.
    ev_share_clean = store.ingest_event(
        RawEventIn(
            source="ai_chat",
            kind="turn",
            t_start=ts - 9_000,
            actor="user",
            project="apollo",
            content={
                "title": "Apollo database choice",
                "text": (
                    "Apollo uses SQLite WAL for local-first reliability. "
                    "Reviewer email is dev@example.com in /Users/alice/workspace/apollo."
                ),
            },
            provenance=Provenance(connector="ai_chat", source_id="share-clean-1"),
            privacy=Privacy(tier="shareable"),
        )
    )["event"]

    # 2. Strictly local_only raw event
    ev_local = store.ingest_event(
        RawEventIn(
            source="notes.manual",
            kind="note",
            t_start=ts - 8_000,
            actor="self",
            project="apollo",
            content={
                "title": "Private journal",
                "text": "TOP_SECRET_LOCAL_ONLY_DIARY_XYZ987 private personal note",
            },
            provenance=Provenance(connector="notes", source_id="local-1"),
            privacy=Privacy(tier="local_only"),
        )
    )["event"]

    # 3. Vault source receipt event (redacted tier, source='vault' — must NEVER surface on cloud MCP)
    ev_vault_receipt = store.ingest_event(
        RawEventIn(
            source="vault",
            kind="receipt",
            t_start=ts - 7_000,
            actor="vault",
            project="apollo",
            content={
                "title": "Vault receipt",
                "text": "VAULT_RECEIPT_MARKER_NEVER_CLOUD used credential for example.com",
            },
            provenance=Provenance(connector="vault", source_id="vault-rec-1"),
            privacy=Privacy(tier="redacted"),
        )
    )["event"]

    # 4. Shareable decision + shareable durable memory
    store.commit_curation_batch(
        CurationBatchIn(
            curator_agent="test-curator",
            decisions=[
                DecisionCurationIn(
                    project="apollo",
                    topic="storage_engine",
                    statement="Apollo uses SQLite WAL with deterministic FTS5 search.",
                    authority="user_confirmed",
                    evidence_ids=[ev_share_clean["id"]],
                )
            ],
            memories=[
                MemoryCurationIn(
                    kind="preference",
                    title="Prefer concise RFC-compliant APIs",
                    body="Always return explicit HTTP status codes and structured JSON errors for Apollo.",
                    project="apollo",
                    evidence_ids=[ev_share_clean["id"]],
                )
            ],
        ),
        allow_local_only=False,
    )
    share_dec = store.list_decisions(project="apollo", agent=True)[0]
    share_mem = store.list_memories(project="apollo", agent=True)[0]

    # 5. Strictly local_only decision + local_only memory
    store.commit_curation_batch(
        CurationBatchIn(
            curator_agent="owner",
            decisions=[
                DecisionCurationIn(
                    project="apollo",
                    topic="private_compensation",
                    statement="LOCAL_ONLY_SALARY_DECISION_QWE456 confidential compensation figure.",
                    authority="user_confirmed",
                    evidence_ids=[ev_local["id"]],
                )
            ],
            memories=[
                MemoryCurationIn(
                    kind="fact",
                    title="Private health memo",
                    body="LOCAL_ONLY_MEDICAL_NOTE_ABC123 confidential checkup details.",
                    project="apollo",
                    evidence_ids=[ev_local["id"]],
                )
            ],
        ),
        allow_local_only=True,
    )
    local_dec = next(
        d for d in store.list_decisions(project="apollo", agent=False) if d["privacy_tier"] == "local_only"
    )
    local_mem = next(
        m for m in store.list_memories(project="apollo", agent=False) if m["privacy_tier"] == "local_only"
    )

    # 6. User profile
    store.upsert_user_profile(
        UserProfileIn(
            profile_key="self",
            static_traits=[
                "Prefers local-first privacy architecture",
                "Work email contact@example.com for public demos",
            ],
            dynamic_focus=[
                DynamicFocusItem(
                    project="apollo",
                    text="Shipping Remote MCP Connect Hub",
                    expires_at=ts + 7 * 86_400_000,
                )
            ],
            evidence_ids=[ev_share_clean["id"]],
            updated_by="test",
        )
    )

    # 7. Bound Knowledge Vault with a shareable concept note
    kv_dir = tmp_path / "knowledge_vault"
    (kv_dir / "wiki" / "concepts").mkdir(parents=True, exist_ok=True)
    (kv_dir / "wiki" / "concepts" / "apollo-sync.md").write_text(
        """---
title: Apollo Sync Architecture
updated: 2026-12-08
---

# Apollo Sync Architecture

Apollo synchronizes local-first embeddings and memory snapshots safely across devices.
- Uses content-addressed blobs for immutable snapshots.
- Maintains strict separation between shareable summaries and private drafts.
""",
        encoding="utf-8",
    )
    kv_mgr = KnowledgeVaultManager(hub_dir, hub_store=store)
    kv_mgr.update_config({"vault_path": str(kv_dir), "mcp_recall_enabled": True})

    # 8. Encrypted VaultStore with T1 (agent_readable), T2 (approval_required), T3 (blind_only)
    vstore = VaultStore(default_vault_dir(hub_dir))
    passphrase = "test-vault-passphrase-2026"
    vstore.init_vault(passphrase)
    vstore.put_record(
        passphrase=passphrase,
        kind="identity",
        label="Self Profile",
        subject_id="self",
        secret_payload={
            "full_name": "Alex Rivera",
            "phone": "13800138000",
            "id_number": "T2_SECRET_ID_NUMBER_889900",
        },
    )
    vstore.put_record(
        passphrase=passphrase,
        kind="payment_card",
        label="Corporate Card",
        subject_id="self",
        secret_payload={
            "card_number": "SUPER_SECRET_VAULT_CARD_42429999",
            "cvv": "987",
            "password": "VAULT_API_SECRET_ZZZ777",
        },
    )
    store.close()

    return {
        "hub_dir": hub_dir,
        "ev_share_secret": ev_share,
        "ev_share_clean": ev_share_clean,
        "ev_local": ev_local,
        "ev_vault_receipt": ev_vault_receipt,
        "share_dec": share_dec,
        "share_mem": share_mem,
        "local_dec": local_dec,
        "local_mem": local_mem,
        "kv_dir": kv_dir,
    }


def _complete_oauth_flow(
    client: TestClient,
    *,
    client_name: str = "Claude.ai Test",
    redirect_uri: str = "https://claude.ai/api/mcp/auth_callback",
    scope: str = "memories:read knowledge:read memories:write",
    resource: str | None = None,
    verifier: str = "a" * 64,
    token_endpoint_auth_method: str = "none",
) -> dict[str, object]:
    reg = client.post(
        "/oauth/register",
        json={
            "client_name": client_name,
            "redirect_uris": [redirect_uri],
            "token_endpoint_auth_method": token_endpoint_auth_method,
            "scope": scope,
        },
    )
    assert reg.status_code == 201, reg.text
    reg_data = reg.json()
    cid = reg_data["client_id"]
    csec = reg_data.get("client_secret")

    _, challenge = _pkce_pair(verifier)
    auth_params = {
        "response_type": "code",
        "client_id": cid,
        "redirect_uri": redirect_uri,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "scope": scope,
        "state": "st_xyz_123",
    }
    if resource is not None:
        auth_params["resource"] = resource

    consent_resp = client.get("/oauth/authorize", params=auth_params)
    assert consent_resp.status_code == 200, consent_resp.text
    body = consent_resp.text
    assert "仅开放 shareable 记忆与知识库，绝不开放 local_only 原文与 Vault 敏感密钥" in body

    cid_match = re.search(r'name="consent_id" value="([^"]+)"', body)
    csrf_match = re.search(r'name="csrf_token" value="([^"]+)"', body)
    assert cid_match and csrf_match
    consent_id = cid_match.group(1)
    csrf_token = csrf_match.group(1)

    approve = client.post(
        "/oauth/authorize",
        data={
            "consent_id": consent_id,
            "csrf_token": csrf_token,
            "owner_token": client.app.state.oauth_owner_secret,
            "decision": "approve",
        },
        follow_redirects=False,
    )
    assert approve.status_code == 302, approve.text
    loc = approve.headers["location"]
    qs = parse_qs(urlparse(loc).query)
    assert qs["state"] == ["st_xyz_123"]
    code = qs["code"][0]

    tok_form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": cid,
        "code_verifier": verifier,
    }
    if csec:
        tok_form["client_secret"] = csec
    if resource is not None:
        tok_form["resource"] = resource

    tok_resp = client.post("/oauth/token", data=tok_form)
    return {
        "client_id": cid,
        "client_secret": csec,
        "code": code,
        "redirect_uri": redirect_uri,
        "verifier": verifier,
        "token_resp": tok_resp,
    }


def test_oauth21_discovery_dcr_pkce_audience_and_refresh_rotation(tmp_path: Path) -> None:
    seeded = _seed_mixed_privacy_hub(tmp_path)
    hub_dir = seeded["hub_dir"]
    assert isinstance(hub_dir, Path)

    base_holder = {"url": "https://mcp.example.test"}
    app = create_remote_mcp_app(hub_dir, public_base_url_getter=lambda: base_holder["url"])
    client = TestClient(app)

    # 1. RFC 9728 Protected Resource Metadata (both paths)
    for well_known in (
        "/.well-known/oauth-protected-resource",
        "/.well-known/oauth-protected-resource/mcp",
    ):
        r = client.get(well_known)
        assert r.status_code == 200
        d = r.json()
        assert d["resource"] == "https://mcp.example.test/mcp"
        assert d["authorization_servers"] == ["https://mcp.example.test"]
        assert d["bearer_methods_supported"] == ["header"]
        assert set(d["scopes_supported"]) == {"memories:read", "knowledge:read", "memories:write"}

    # 2. RFC 8414 Authorization Server Metadata
    r_as = client.get("/.well-known/oauth-authorization-server")
    assert r_as.status_code == 200
    as_meta = r_as.json()
    assert as_meta["issuer"] == "https://mcp.example.test"
    assert as_meta["authorization_endpoint"] == "https://mcp.example.test/oauth/authorize"
    assert as_meta["token_endpoint"] == "https://mcp.example.test/oauth/token"
    assert as_meta["registration_endpoint"] == "https://mcp.example.test/oauth/register"
    assert as_meta["code_challenge_methods_supported"] == ["S256"]
    assert "authorization_code" in as_meta["grant_types_supported"]
    assert "refresh_token" in as_meta["grant_types_supported"]

    # 3. RFC 7591 DCR validation: reject insecure/malformed redirect URIs
    for bad_uri in (
        "http://evil.example.com/callback",
        "javascript:alert(1)",
        "https://app.example.com/cb#fragment",
        "file:///etc/passwd",
    ):
        r_bad = client.post(
            "/oauth/register",
            json={"client_name": "Evil", "redirect_uris": [bad_uri]},
        )
        assert r_bad.status_code == 400
        assert r_bad.json()["error"] == "invalid_redirect_uri"

    # Loopback HTTP redirect URI is allowed per RFC 8252
    r_loop = client.post(
        "/oauth/register",
        json={"client_name": "CLI Inspector", "redirect_uris": ["http://127.0.0.1:4321/cb"]},
    )
    assert r_loop.status_code == 201
    loop_cid = r_loop.json()["client_id"]

    # 4. Reject non-S256 PKCE and verify CSRF protection on consent POST
    assert (
        client.get(
            "/oauth/authorize",
            params={
                "response_type": "code",
                "client_id": loop_cid,
                "redirect_uri": "http://127.0.0.1:4321/cb",
                "code_challenge": "plain_not_allowed_12345678901234567890123456789012",
                "code_challenge_method": "plain",
            },
        ).status_code
        == 400
    )

    _, ch_bad = _pkce_pair("b" * 50)
    consent = client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": loop_cid,
            "redirect_uri": "http://127.0.0.1:4321/cb",
            "code_challenge": ch_bad,
            "code_challenge_method": "S256",
            "resource": "https://mcp.example.test/mcp",
        },
    )
    assert consent.status_code == 200
    c_id = re.search(r'name="consent_id" value="([^"]+)"', consent.text).group(1)  # type: ignore[union-attr]
    # Wrong CSRF nonce MUST return 403
    assert (
        client.post(
            "/oauth/authorize",
            data={"consent_id": c_id, "csrf_token": "wrong-csrf", "decision": "approve"},
            follow_redirects=False,
        ).status_code
        == 403
    )

    # 5. Wrong PKCE code_verifier -> 400 invalid_grant
    _, ch_pkce = _pkce_pair("v" * 50)
    consent2 = client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": loop_cid,
            "redirect_uri": "http://127.0.0.1:4321/cb",
            "code_challenge": ch_pkce,
            "code_challenge_method": "S256",
            "resource": "https://mcp.example.test/mcp",
        },
    )
    c_id2 = re.search(r'name="consent_id" value="([^"]+)"', consent2.text).group(1)  # type: ignore[union-attr]
    csrf2 = re.search(r'name="csrf_token" value="([^"]+)"', consent2.text).group(1)  # type: ignore[union-attr]
    appr2 = client.post(
        "/oauth/authorize",
        data={
            "consent_id": c_id2,
            "csrf_token": csrf2,
            "owner_token": app.state.oauth_owner_secret,
            "decision": "approve",
        },
        follow_redirects=False,
    )
    code2 = parse_qs(urlparse(appr2.headers["location"]).query)["code"][0]
    r_wrong_pkce = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code2,
            "redirect_uri": "http://127.0.0.1:4321/cb",
            "client_id": loop_cid,
            "code_verifier": "w" * 50,
            "resource": "https://mcp.example.test/mcp",
        },
    )
    assert r_wrong_pkce.status_code == 400
    assert r_wrong_pkce.json()["error"] == "invalid_grant"

    # Mismatched RFC 8707 resource at token endpoint -> 400 invalid_target
    r_wrong_res = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code2,
            "redirect_uri": "http://127.0.0.1:4321/cb",
            "client_id": loop_cid,
            "code_verifier": "v" * 50,
            "resource": "https://different-aud.example.test/mcp",
        },
    )
    assert r_wrong_res.status_code == 400
    assert r_wrong_res.json()["error"] == "invalid_target"

    # 6. Happy-path OAuth 2.1 flow with PKCE S256 & confidential client
    flow = _complete_oauth_flow(
        client,
        resource="https://mcp.example.test/mcp",
        verifier="k" * 64,
        token_endpoint_auth_method="client_secret_post",
    )
    tok_resp = flow["token_resp"]
    assert tok_resp.status_code == 200  # type: ignore[union-attr]
    tok_data = tok_resp.json()  # type: ignore[union-attr]
    access_1 = tok_data["access_token"]
    refresh_1 = tok_data["refresh_token"]
    assert tok_data["token_type"] == "Bearer"
    assert tok_data["expires_in"] == 3600

    # Auth code replay MUST fail
    replay = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": flow["code"],
            "redirect_uri": flow["redirect_uri"],
            "client_id": flow["client_id"],
            "client_secret": flow["client_secret"],
            "code_verifier": flow["verifier"],
            "resource": "https://mcp.example.test/mcp",
        },
    )
    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_grant"

    # Disk persistence MUST NEVER store plaintext tokens or client_secret
    grants_disk_text = grants_file_path(hub_dir).read_text(encoding="utf-8")
    assert access_1 not in grants_disk_text
    assert refresh_1 not in grants_disk_text
    assert str(flow["client_secret"]) not in grants_disk_text

    # Access token works on POST /mcp when audience matches
    ping_ok = client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {access_1}"},
        json={"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}},
    )
    assert ping_ok.status_code == 200
    assert ping_ok.json()["result"] == {}

    # 7. RFC 8707 audience mismatch -> 401 with WWW-Authenticate resource_metadata
    base_holder["url"] = "https://other-host.example.test"
    aud_fail = client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {access_1}"},
        json={"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}},
    )
    assert aud_fail.status_code == 401
    assert 'resource_metadata="https://other-host.example.test/.well-known/oauth-protected-resource"' in (
        aud_fail.headers.get("www-authenticate") or ""
    )
    # Restore expected audience
    base_holder["url"] = "https://mcp.example.test"

    # 8. Refresh token rotation: old access + old refresh invalidated immediately
    ref_resp = client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_1,
            "client_id": flow["client_id"],
            "client_secret": flow["client_secret"],
            "resource": "https://mcp.example.test/mcp",
        },
    )
    assert ref_resp.status_code == 200, ref_resp.text
    ref_data = ref_resp.json()
    access_2 = ref_data["access_token"]
    refresh_2 = ref_data["refresh_token"]
    assert access_2 != access_1
    assert refresh_2 != refresh_1

    # Old access token now gets 401
    assert (
        client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {access_1}"},
            json={"jsonrpc": "2.0", "id": 3, "method": "ping", "params": {}},
        ).status_code
        == 401
    )
    # Old refresh token reuse fails with 400 invalid_grant
    assert (
        client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_1,
                "client_id": flow["client_id"],
                "client_secret": flow["client_secret"],
            },
        ).status_code
        == 400
    )
    # New rotated access token succeeds
    assert (
        client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {access_2}"},
            json={"jsonrpc": "2.0", "id": 4, "method": "ping", "params": {}},
        ).status_code
        == 200
    )


def test_streamable_http_mcp_hard_cloud_privacy_wall_and_rate_limit(tmp_path: Path) -> None:
    seeded = _seed_mixed_privacy_hub(tmp_path)
    hub_dir = seeded["hub_dir"]
    assert isinstance(hub_dir, Path)

    grant_store = RemoteMCPGrantStore(hub_dir)
    read_token, read_grant = grant_store.create_static_grant(
        label="Grok Bot",
        client_preset="grok",
        scopes=["memories:read", "knowledge:read"],
    )
    write_token, _write_grant = grant_store.create_static_grant(
        label="Claude Cloud",
        client_preset="claude_ai",
        scopes=["memories:read", "knowledge:read", "memories:write"],
    )

    app = create_remote_mcp_app(
        hub_dir,
        public_base_url_getter=lambda: "https://cloud.example.test",
        rate_limit_per_minute=40,
    )
    client = TestClient(app)

    # 1. Isolation: Workbench & Vault endpoints MUST NOT exist on the Remote MCP app
    for forbidden_path in ("/api/vault/status", "/api/plugins", "/api/v1/connect/overview", "/api/channels/status"):
        assert client.get(forbidden_path).status_code == 404

    # 2. Missing auth -> 401 with RFC 9728 WWW-Authenticate header
    unauth = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}})
    assert unauth.status_code == 401
    assert "resource_metadata=" in (unauth.headers.get("www-authenticate") or "")

    headers_read = {"Authorization": f"Bearer {read_token}"}
    headers_write = {"Authorization": f"Bearer {write_token}"}

    # 3. MCP initialize + notifications/initialized + tools/list
    init_r = client.post(
        "/mcp",
        headers=headers_read,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-11-25", "capabilities": {}},
        },
    )
    assert init_r.status_code == 200
    assert init_r.json()["result"]["protocolVersion"] == "2025-11-25"
    assert init_r.headers.get("mcp-session-id")

    notif_r = client.post(
        "/mcp",
        headers=headers_read,
        json={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
    )
    assert notif_r.status_code == 202

    tools_r = client.post(
        "/mcp",
        headers=headers_read,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    assert tools_r.status_code == 200
    tool_names = {t["name"] for t in tools_r.json()["result"]["tools"]}
    assert tool_names == CLOUD_SAFE_TOOL_NAMES
    assert "vault_read" not in tool_names
    assert "vault_request" not in tool_names
    assert "consolidate_memory" not in tool_names

    # Direct invocation of vault_read / vault_request MUST be blocked
    for blocked_tool in ("vault_read", "vault_request"):
        r_blk = client.post(
            "/mcp",
            headers=headers_write,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": blocked_tool, "arguments": {"subject": "self"}},
            },
        )
        assert r_blk.status_code == 200
        res = r_blk.json()["result"]
        assert res["isError"] is True
        assert res["structuredContent"]["blocked"] is True

    # 4. recall_memory returns shareable memories/decisions/knowledge AND ZERO local_only/Vault secrets!
    recall_r = client.post(
        "/mcp",
        headers=headers_read,
        json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "recall_memory", "arguments": {"query": "Apollo", "project": "apollo"}},
        },
    )
    assert recall_r.status_code == 200
    recall_res = recall_r.json()["result"]
    assert recall_res["isError"] is False
    recall_dump = json.dumps(recall_res["structuredContent"], ensure_ascii=False)
    assert "SQLite WAL" in recall_dump
    assert "Apollo Sync Architecture" in recall_dump
    # HARD PRIVACY PROOF: zero local_only, zero Vault T2/T3, zero Vault receipts, zero local paths!
    for forbidden_secret in (
        "TOP_SECRET_LOCAL_ONLY_DIARY_XYZ987",
        "LOCAL_ONLY_MEDICAL_NOTE_ABC123",
        "LOCAL_ONLY_SALARY_DECISION_QWE456",
        "SUPER_SECRET_VAULT_CARD_42429999",
        "VAULT_API_SECRET_ZZZ777",
        "T2_SECRET_ID_NUMBER_889900",
        "13800138000",
        "VAULT_RECEIPT_MARKER_NEVER_CLOUD",
        "dev@example.com",
        "/Users/alice",
        str(seeded["kv_dir"]),
    ):
        assert forbidden_secret not in recall_dump, f"PRIVACY LEAK: {forbidden_secret} found in recall_memory!"

    # 5. expand_evidence rejects ALL local_only & vault IDs cleanly, and redacts shareable snippets
    for priv_id in (
        seeded["ev_local"]["id"],  # type: ignore[index]
        seeded["ev_share_secret"]["id"],  # type: ignore[index]
        seeded["ev_vault_receipt"]["id"],  # type: ignore[index]
        seeded["local_dec"]["id"],  # type: ignore[index]
        seeded["local_mem"]["id"],  # type: ignore[index]
    ):
        r_exp_priv = client.post(
            "/mcp",
            headers=headers_read,
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "expand_evidence", "arguments": {"id": priv_id}},
            },
        )
        assert r_exp_priv.status_code == 200
        exp_res = r_exp_priv.json()["result"]
        assert exp_res["isError"] is True
        assert exp_res["structuredContent"]["privacy_boundary"] is True

    r_exp_ok = client.post(
        "/mcp",
        headers=headers_read,
        json={
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "expand_evidence", "arguments": {"id": seeded["ev_share_clean"]["id"]}},  # type: ignore[index]
        },
    )
    assert r_exp_ok.status_code == 200
    exp_ok = r_exp_ok.json()["result"]
    assert exp_ok["isError"] is False
    exp_ok_dump = json.dumps(exp_ok["structuredContent"], ensure_ascii=False)
    assert "SQLite WAL" in exp_ok_dump
    assert "dev@example.com" not in exp_ok_dump
    assert "/Users/alice" not in exp_ok_dump

    # 6. search_knowledge_vault returns note summary without local filesystem paths
    kv_r = client.post(
        "/mcp",
        headers=headers_read,
        json={
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "search_knowledge_vault", "arguments": {"query": "Apollo Sync"}},
        },
    )
    assert kv_r.status_code == 200
    kv_payload = kv_r.json()["result"]["structuredContent"]
    assert len(kv_payload["hits"]) >= 1
    assert "abs_path" not in kv_payload["hits"][0]
    assert "vault_path" not in kv_payload

    # 7. remember enforces memories:write scope AND secret firewall
    rem_denied = client.post(
        "/mcp",
        headers=headers_read,
        json={
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {
                "name": "remember",
                "arguments": {
                    "title": "Blocked write",
                    "body": "Should fail without scope",
                    "source_quote": "Remember this without write scope",
                },
            },
        },
    )
    assert rem_denied.json()["result"]["isError"] is True

    rem_secret = client.post(
        "/mcp",
        headers=headers_write,
        json={
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {
                "name": "remember",
                "arguments": {
                    "title": "Secret key",
                    "body": "sk-proj-1234567890abcdefghijklmnop",
                    "source_quote": "my key is sk-proj-1234567890abcdefghijklmnop",
                },
            },
        },
    )
    assert rem_secret.json()["result"]["isError"] is True
    assert rem_secret.json()["result"]["structuredContent"]["blocked"] is True

    rem_ok = client.post(
        "/mcp",
        headers=headers_write,
        json={
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "remember",
                "arguments": {
                    "title": "Use TypeScript strict mode",
                    "body": "Enable strict TypeScript compiler checks for Apollo UI.",
                    "project": "apollo",
                    "source_quote": "Please remember: always enable strict TypeScript checks in Apollo.",
                },
            },
        },
    )
    assert rem_ok.json()["result"]["isError"] is False
    assert rem_ok.json()["result"]["structuredContent"]["memory"]["privacy_tier"] == "shareable"

    # 8. resources/list & resources/read (context://now)
    res_list = client.post(
        "/mcp",
        headers=headers_read,
        json={"jsonrpc": "2.0", "id": 11, "method": "resources/list", "params": {}},
    )
    assert res_list.json()["result"]["resources"][0]["uri"] == "context://now"

    res_read = client.post(
        "/mcp",
        headers=headers_read,
        json={
            "jsonrpc": "2.0",
            "id": 12,
            "method": "resources/read",
            "params": {"uri": "context://now"},
        },
    )
    assert res_read.status_code == 200
    now_text = res_read.json()["result"]["contents"][0]["text"]
    assert "TOP_SECRET_LOCAL_ONLY_DIARY_XYZ987" not in now_text
    assert "SUPER_SECRET_VAULT_CARD_42429999" not in now_text

    # 9. Verify instant revocation takes effect immediately
    assert grant_store.revoke_grant(read_grant["id"]) is True
    revoked_call = client.post(
        "/mcp",
        headers=headers_read,
        json={"jsonrpc": "2.0", "id": 13, "method": "ping", "params": {}},
    )
    assert revoked_call.status_code == 401

    # 10. Rate limiting: tight limit triggers HTTP 429 with Retry-After
    rl_token, _ = grant_store.create_static_grant(label="Burst Bot")
    rl_app = create_remote_mcp_app(hub_dir, rate_limit_per_minute=3)
    rl_client = TestClient(rl_app)
    for idx in range(3):
        ok = rl_client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {rl_token}"},
            json={"jsonrpc": "2.0", "id": idx, "method": "ping", "params": {}},
        )
        assert ok.status_code == 200
    throttled = rl_client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {rl_token}"},
        json={"jsonrpc": "2.0", "id": 99, "method": "ping", "params": {}},
    )
    assert throttled.status_code == 429
    assert int(throttled.headers["retry-after"]) >= 1


def test_connect_router_live_server_lifecycle_and_portable_brief(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded = _seed_mixed_privacy_hub(tmp_path)
    hub_dir = seeded["hub_dir"]
    assert isinstance(hub_dir, Path)

    # Create a fake home with one detected local agent directory (Cursor)
    fake_home = tmp_path / "home"
    (fake_home / ".cursor").mkdir(parents=True, exist_ok=True)

    app = FastAPI()
    app.include_router(build_connect_router(hub_dir, home_dir=fake_home))
    client = TestClient(app)

    # 1. GET /api/v1/connect/overview matches exact shared contract
    ov = client.get("/api/v1/connect/overview")
    assert ov.status_code == 200
    ov_data = ov.json()
    assert ov_data["ok"] is True
    assert ov_data["sources"]["active_count"] >= 2
    source_ids = {it["id"]: it for it in ov_data["sources"]["items"]}
    assert source_ids["knowledge_vault"]["count"] >= 1
    assert source_ids["vault_t1"]["count"] >= 1
    assert ov_data["local"]["detected_count"] >= 1
    assert ov_data["remote"]["running"] is False
    preset_map = {p["id"]: p for p in ov_data["cloud_presets"]}
    assert set(preset_map.keys()) >= {"grok", "meta_muse", "claude_ai", "chatgpt", "instinct", "custom"}
    assert preset_map["grok"]["setup_url"] == "https://grok.com/connectors"
    assert preset_map["claude_ai"]["setup_url"] == "https://claude.ai/settings/connectors"
    assert preset_map["chatgpt"]["setup_url"] == "https://chatgpt.com/#settings/Connectors"

    # 2. POST /api/v1/connect/local/install-all installs detected client & is idempotent
    inst1 = client.post("/api/v1/connect/local/install-all", json={"profile": "compact"})
    assert inst1.status_code == 200
    assert "cursor" in inst1.json()["installed_ids"]
    inst2 = client.post("/api/v1/connect/local/install-all", json={"profile": "compact"})
    assert inst2.status_code == 200
    assert inst2.json()["installed_count"] == 0

    # 3. Validation errors on start (bad custom URL & missing cloudflared binary)
    assert (
        client.post(
            "/api/v1/connect/remote/start",
            json={"tunnel_mode": "custom", "custom_public_url": "http://insecure.example.com"},
        ).status_code
        == 400
    )
    monkeypatch.setattr(
        "context_hub.remote_mcp.detect_tunnel_binaries",
        lambda: {"cloudflared": None, "tailscale": None},
    )
    assert (
        client.post(
            "/api/v1/connect/remote/start",
            json={"tunnel_mode": "cloudflared", "port": 0},
        ).status_code
        == 400
    )

    # 4. Live end-to-end Remote MCP start (ephemeral port), real HTTP MCP calls, audit, revoke, stop!
    try:
        start_r = client.post(
            "/api/v1/connect/remote/start",
            json={"tunnel_mode": "none", "port": 0},
        )
        assert start_r.status_code == 200, start_r.text
        st = start_r.json()["status"]
        assert st["running"] is True
        assert st["port"] > 0
        base_url = st["public_url"]
        assert st["mcp_endpoint_url"] == f"{base_url}/mcp"

        # State file written atomically for menubar_pulse
        disk_state = json.loads(state_file_path(hub_dir).read_text(encoding="utf-8"))
        assert disk_state["running"] is True
        assert disk_state["enabled"] is True
        assert disk_state["public_url"] == base_url

        # Mint per-agent static token via Workbench Connect API
        tok_r = client.post(
            "/api/v1/connect/remote/token",
            json={
                "label": "Grok Live Test",
                "client_preset": "grok",
                "scopes": ["memories:read", "knowledge:read"],
            },
        )
        assert tok_r.status_code == 200
        tok_data = tok_r.json()
        live_token = tok_data["token"]
        grant_id = tok_data["grant"]["id"]
        assert tok_data["mcp_endpoint_url"] == f"{base_url}/mcp"
        assert "token_hash" not in tok_data["grant"]
        assert live_token not in grants_file_path(hub_dir).read_text(encoding="utf-8")

        # Hit the REAL live isolated uvicorn server over loopback HTTP
        with httpx.Client(timeout=5.0, trust_env=False) as hc:
            wk = hc.get(f"{base_url}/.well-known/oauth-protected-resource")
            assert wk.status_code == 200
            assert wk.json()["resource"] == f"{base_url}/mcp"

            # Workbench API MUST NOT be exposed on the isolated port
            assert hc.get(f"{base_url}/api/vault/status").status_code == 404

            # Real recall_memory call
            live_recall = hc.post(
                f"{base_url}/mcp",
                headers={"Authorization": f"Bearer {live_token}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "recall_memory", "arguments": {"query": "SQLite WAL"}},
                },
            )
            assert live_recall.status_code == 200
            live_dump = json.dumps(live_recall.json(), ensure_ascii=False)
            assert "SQLite WAL" in live_dump
            assert "TOP_SECRET_LOCAL_ONLY_DIARY_XYZ987" not in live_dump
            assert "SUPER_SECRET_VAULT_CARD_42429999" not in live_dump

            # Audit log captured the call WITHOUT storing raw query string
            aud_r = client.get("/api/v1/connect/remote/audit?limit=10")
            assert aud_r.status_code == 200
            entries = aud_r.json()["items"]
            assert any(e["grant_id"] == grant_id and e["tool"] == "recall_memory" for e in entries)
            assert "SQLite WAL" not in json.dumps(entries, ensure_ascii=False)

            # Revoke grant -> immediate 401 on live server
            rev_r = client.delete(f"/api/v1/connect/remote/grants/{grant_id}")
            assert rev_r.status_code == 200
            assert rev_r.json()["revoked_id"] == grant_id

            after_rev = hc.post(
                f"{base_url}/mcp",
                headers={"Authorization": f"Bearer {live_token}"},
                json={"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}},
            )
            assert after_rev.status_code == 401
    finally:
        stop_r = client.post("/api/v1/connect/remote/stop")
        assert stop_r.status_code == 200
        assert stop_r.json()["status"]["running"] is False

    disk_after_stop = json.loads(state_file_path(hub_dir).read_text(encoding="utf-8"))
    assert disk_after_stop["running"] is False
    assert disk_after_stop["public_url"] == ""

    # 5. Portable Context Brief Exporter (compact 1.5k, full 4k, AGENTS.md, zero privacy leak!)
    brief_compact = client.post(
        "/api/v1/connect/brief/export",
        json={"preset": "compact", "target_agent": "instinct", "format": "markdown"},
    )
    assert brief_compact.status_code == 200
    bc = brief_compact.json()
    assert bc["ok"] is True
    assert bc["scrubbed"] is True
    assert bc["approx_tokens"] <= 1500
    md = bc["markdown"]
    assert "Portable Context Brief (Instinct)" in md
    assert "SQLite WAL" in md
    assert "Apollo Sync Architecture" in md
    assert "Prefers local-first privacy architecture" in md
    for forbidden_secret in (
        "TOP_SECRET_LOCAL_ONLY_DIARY_XYZ987",
        "LOCAL_ONLY_MEDICAL_NOTE_ABC123",
        "LOCAL_ONLY_SALARY_DECISION_QWE456",
        "SUPER_SECRET_VAULT_CARD_42429999",
        "VAULT_API_SECRET_ZZZ777",
        "T2_SECRET_ID_NUMBER_889900",
        "13800138000",
        "contact@example.com",
        "dev@example.com",
        "/Users/alice",
        str(seeded["kv_dir"]),
    ):
        assert forbidden_secret not in md, f"BRIEF PRIVACY LEAK: {forbidden_secret}"

    # Verify compact vs full token budgeting with many memories
    store = HubStore(hub_dir)
    ev_id = str(seeded["ev_share_clean"]["id"])  # type: ignore[index]
    for i in range(45):
        store.save_manual_memory(
            MemoryCurationIn(
                kind="fact",
                title=f"Apollo architecture milestone {i:02d}",
                body=f"Detailed shareable engineering note {i:02d} covering distributed indexing, query planning, and WAL compaction.",
                project="apollo",
                evidence_ids=[ev_id],
            ),
            author="owner",
            allow_local_only=False,
        )
    store.close()

    b_1500 = build_portable_context_brief(hub_dir, preset="compact", target_agent="instinct")
    b_4000 = build_portable_context_brief(hub_dir, preset="full", format="agents_md")
    assert b_1500["approx_tokens"] <= 1500
    assert b_4000["approx_tokens"] <= 4000
    assert b_4000["approx_tokens"] > b_1500["approx_tokens"]
    assert b_4000["markdown"].startswith("# AGENTS.md")
    assert "TOP_SECRET_LOCAL_ONLY_DIARY_XYZ987" not in b_4000["markdown"]


def test_tunnel_modes_corrupt_fail_closed_scope_and_workbench_security(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    from context_eval.workbench import create_workbench_app
    from context_hub.remote_mcp import RemoteMCPController

    seeded = _seed_mixed_privacy_hub(tmp_path)
    hub_dir = seeded["hub_dir"]
    assert isinstance(hub_dir, Path)

    # 1. Corrupt remote_mcp_grants.json fails closed & creates .corrupt-* backup
    gpath = grants_file_path(hub_dir)
    gpath.write_text("{corrupt-json!!!", encoding="utf-8")
    gstore = RemoteMCPGrantStore(hub_dir)
    assert gstore.active_grants_count() == 0
    assert list(hub_dir.glob("remote_mcp_grants.json.corrupt-*"))
    grant, err = gstore.authenticate_bearer("rmtk_anything")
    assert grant is None and err == "invalid_token"

    # 2. Scope isolation: memories:read WITHOUT knowledge:read blocks search_knowledge_vault
    #    and omits knowledge_vault from recall_memory; GET/DELETE /mcp enforce Bearer auth
    mem_only_tok, _ = gstore.create_static_grant(
        label="Read-Only Memory Bot",
        scopes=["memories:read"],
    )
    app_iso = create_remote_mcp_app(hub_dir, public_base_url_getter=lambda: "https://iso.example.test")
    c_iso = TestClient(app_iso)

    assert c_iso.get("/mcp").status_code == 401
    assert c_iso.delete("/mcp").status_code == 401
    hdrs = {"Authorization": f"Bearer {mem_only_tok}"}
    assert c_iso.get("/mcp", headers=hdrs).status_code == 405
    assert c_iso.delete("/mcp", headers=hdrs).status_code == 204

    kv_denied = c_iso.post(
        "/mcp",
        headers=hdrs,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "search_knowledge_vault", "arguments": {"query": "Apollo"}},
        },
    )
    assert kv_denied.json()["result"]["isError"] is True
    assert "knowledge:read" in kv_denied.json()["result"]["structuredContent"]["error"]

    rec_no_kv = c_iso.post(
        "/mcp",
        headers=hdrs,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "recall_memory", "arguments": {"query": "Apollo"}},
        },
    )
    assert rec_no_kv.json()["result"]["isError"] is False
    assert "knowledge_vault" not in rec_no_kv.json()["result"]["structuredContent"]

    # 3. OAuth consent deny redirects with access_denied
    reg = c_iso.post(
        "/oauth/register",
        json={"client_name": "Denied Bot", "redirect_uris": ["https://denied.example.test/cb"]},
    )
    cid = reg.json()["client_id"]
    _, chal = _pkce_pair("d" * 50)
    cg = c_iso.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": cid,
            "redirect_uri": "https://denied.example.test/cb",
            "code_challenge": chal,
            "code_challenge_method": "S256",
            "state": "deny_state",
        },
    )
    con_id = re.search(r'name="consent_id" value="([^"]+)"', cg.text).group(1)  # type: ignore[union-attr]
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', cg.text).group(1)  # type: ignore[union-attr]
    denied = c_iso.post(
        "/oauth/authorize",
        data={"consent_id": con_id, "csrf_token": csrf, "decision": "deny"},
        follow_redirects=False,
    )
    assert denied.status_code == 302
    deny_qs = parse_qs(urlparse(denied.headers["location"]).query)
    assert deny_qs["error"] == ["access_denied"]
    assert deny_qs["state"] == ["deny_state"]

    # 4. Custom HTTPS tunnel mode & simulated cloudflared tunnel lifecycle + clean termination
    ctrl = RemoteMCPController(hub_dir)
    try:
        st_custom = ctrl.start(
            tunnel_mode="custom",
            custom_public_url="https://mcp.custom-domain.test/",
            port=0,
        )
        assert st_custom["running"] is True
        assert st_custom["public_url"] == "https://mcp.custom-domain.test"
        assert st_custom["mcp_endpoint_url"] == "https://mcp.custom-domain.test/mcp"
        with httpx.Client(timeout=5.0, trust_env=False) as hc:
            r_wk = hc.get(f"http://127.0.0.1:{st_custom['port']}/.well-known/oauth-protected-resource")
            assert r_wk.status_code == 200
            assert r_wk.json()["resource"] == "https://mcp.custom-domain.test/mcp"
    finally:
        ctrl.stop()
    assert ctrl.status()["running"] is False

    # Simulated cloudflared executable that prints a trycloudflare.com URL to stderr and sleeps
    fake_cf = tmp_path / "fake_cloudflared.sh"
    fake_cf.write_text(
        "#!/bin/sh\n"
        f'exec "{sys.executable}" -c '
        '"import sys, time; '
        "sys.stderr.write('2026-12-08 INF |  https://demo-tunnel-test123.trycloudflare.com  |\\n'); "
        'sys.stderr.flush(); time.sleep(30)"\n',
        encoding="utf-8",
    )
    fake_cf.chmod(0o755)
    monkeypatch.setattr(
        "context_hub.remote_mcp.detect_tunnel_binaries",
        lambda: {"cloudflared": str(fake_cf), "tailscale": None},
    )
    try:
        st_cf = ctrl.start(tunnel_mode="cloudflared", port=0)
        assert st_cf["running"] is True
        assert st_cf["public_url"] == "https://demo-tunnel-test123.trycloudflare.com"
        assert st_cf["mcp_endpoint_url"] == "https://demo-tunnel-test123.trycloudflare.com/mcp"
        child = ctrl._tunnel_proc
        assert child is not None and child.poll() is None
    finally:
        ctrl.stop()
    assert child is not None and child.poll() is not None

    # 5. Connect router mounted inside Workbench respects LocalhostSecurityMiddleware
    wb_app = create_workbench_app(hub_dir)
    wb_app.include_router(build_connect_router(hub_dir))
    wb_client = TestClient(wb_app)
    assert wb_client.get("/api/v1/connect/remote/status", headers={"Origin": "http://127.0.0.1:8765"}).status_code == 200
    assert wb_client.delete("/api/v1/connect/remote/grants/rmg_missing").status_code == 404
    for bad_origin in ("https://evil.example.com", "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "null"):
        assert wb_client.get("/api/v1/connect/overview", headers={"Origin": bad_origin}).status_code == 403
        assert (
            wb_client.post(
                "/api/v1/connect/remote/token",
                json={"label": "Evil"},
                headers={"Origin": bad_origin},
            ).status_code
            == 403
        )
        assert (
            wb_client.post(
                "/api/v1/connect/brief/export",
                json={"preset": "compact"},
                headers={"Origin": bad_origin},
            ).status_code
            == 403
        )


def test_cloud_agent_compat_hardening_oauth_sse_batch_and_tunnel_429(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify OAuth discovery fallbacks, RFC 6749 client_secret_basic, Streamable HTTP SSE/batch,
    and friendly Cloudflare 429 rate-limit diagnostics.
    """
    import sys

    from context_hub.remote_mcp import (
        MAX_JSONRPC_BATCH_SIZE,
        RemoteMCPController,
        _parse_basic_client_auth,
    )

    seeded = _seed_mixed_privacy_hub(tmp_path)
    hub_dir = seeded["hub_dir"]
    assert isinstance(hub_dir, Path)

    app = create_remote_mcp_app(
        hub_dir,
        public_base_url_getter=lambda: "https://compat.example.test",
    )
    client = TestClient(app)

    # 1. OAuth 2.1 Discovery Fallbacks (RFC 8414 + /mcp + OIDC) & client_secret_basic advertisement
    base_meta = client.get("/.well-known/oauth-authorization-server")
    assert base_meta.status_code == 200
    expected_meta = base_meta.json()
    assert expected_meta["token_endpoint_auth_methods_supported"] == [
        "none",
        "client_secret_post",
        "client_secret_basic",
    ]
    for fallback_path in (
        "/.well-known/oauth-authorization-server/mcp",
        "/.well-known/openid-configuration",
    ):
        r_fb = client.get(fallback_path)
        assert r_fb.status_code == 200, fallback_path
        assert r_fb.json() == expected_meta

    # 2. OAuth /oauth/token client_secret_basic (RFC 6749 §2.3.1 URL-unescaped Basic auth)
    assert _parse_basic_client_auth(
        "Basic " + base64.b64encode(b"my+client%3Aid:sec%2Bret%3D1").decode("ascii")
    ) == ("my client:id", "sec+ret=1", True)

    reg_basic = client.post(
        "/oauth/register",
        json={
            "client_name": "ChatGPT Connector Test",
            "redirect_uris": ["https://chatgpt.com/connector_platform_oauth_redirect"],
            "token_endpoint_auth_method": "client_secret_basic",
        },
    )
    assert reg_basic.status_code == 201, reg_basic.text
    reg_b_data = reg_basic.json()
    cid = reg_b_data["client_id"]
    csec = reg_b_data["client_secret"]
    assert cid and csec
    assert csec not in grants_file_path(hub_dir).read_text(encoding="utf-8")

    verifier, challenge = _pkce_pair("m" * 64)
    redir = "https://chatgpt.com/connector_platform_oauth_redirect"
    cg = client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": cid,
            "redirect_uri": redir,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "scope": "memories:read knowledge:read",
            "state": "basic_state",
            "resource": "https://compat.example.test/mcp",
        },
    )
    assert cg.status_code == 200
    con_id = re.search(r'name="consent_id" value="([^"]+)"', cg.text).group(1)  # type: ignore[union-attr]
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', cg.text).group(1)  # type: ignore[union-attr]
    appr = client.post(
        "/oauth/authorize",
        data={
            "consent_id": con_id,
            "csrf_token": csrf,
            "owner_token": app.state.oauth_owner_secret,
            "decision": "approve",
        },
        follow_redirects=False,
    )
    assert appr.status_code == 302
    code = parse_qs(urlparse(appr.headers["location"]).query)["code"][0]

    # Malformed Basic header -> 401 invalid_client
    r_bad_b64 = client.post(
        "/oauth/token",
        headers={"Authorization": "Basic !!!invalid!!!"},
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redir,
            "code_verifier": verifier,
        },
    )
    assert r_bad_b64.status_code == 401
    assert r_bad_b64.json()["error"] == "invalid_client"

    # Wrong client_secret in Basic header -> 401 invalid_client
    wrong_basic = base64.b64encode(f"{cid}:wrong_secret".encode()).decode("ascii")
    r_wrong_sec = client.post(
        "/oauth/token",
        headers={"Authorization": f"Basic {wrong_basic}"},
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redir,
            "code_verifier": verifier,
        },
    )
    assert r_wrong_sec.status_code == 401
    assert r_wrong_sec.json()["error"] == "invalid_client"
    assert "basic" in (r_wrong_sec.headers.get("www-authenticate") or "").lower()

    # Empty secret in Basic header for confidential client -> 401 invalid_client
    empty_sec_basic = base64.b64encode(f"{cid}:".encode()).decode("ascii")
    r_empty_sec = client.post(
        "/oauth/token",
        headers={"Authorization": f"Basic {empty_sec_basic}"},
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redir,
            "code_verifier": verifier,
        },
    )
    assert r_empty_sec.status_code == 401
    assert r_empty_sec.json()["error"] == "invalid_client"

    # Conflicting client_id between Basic header and body -> 401 invalid_client
    r_conflict = client.post(
        "/oauth/token",
        headers={"Authorization": f"Basic {empty_sec_basic}"},
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redir,
            "client_id": "rmc_different_client",
            "code_verifier": verifier,
        },
    )
    assert r_conflict.status_code == 401
    assert r_conflict.json()["error"] == "invalid_client"

    # Valid URL-percent-escaped Basic auth (with no client_id/client_secret in form body) -> 200!
    escaped_cid = cid.replace("_", "%5F")
    escaped_csec = csec.replace("_", "%5F")
    ok_basic = base64.b64encode(f"{escaped_cid}:{escaped_csec}".encode()).decode("ascii")
    r_tok = client.post(
        "/oauth/token",
        headers={"Authorization": f"Basic {ok_basic}"},
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redir,
            "code_verifier": verifier,
            "resource": "https://compat.example.test/mcp",
        },
    )
    assert r_tok.status_code == 200, r_tok.text
    tok_json = r_tok.json()
    access_tok = tok_json["access_token"]
    refresh_tok = tok_json["refresh_token"]

    # Refresh token rotation also accepts Authorization: Basic (and rejects wrong secret)
    r_ref_bad = client.post(
        "/oauth/token",
        headers={"Authorization": f"Basic {wrong_basic}"},
        data={"grant_type": "refresh_token", "refresh_token": refresh_tok},
    )
    assert r_ref_bad.status_code == 401

    r_ref_ok = client.post(
        "/oauth/token",
        headers={"Authorization": f"Basic {ok_basic}"},
        data={"grant_type": "refresh_token", "refresh_token": refresh_tok},
    )
    assert r_ref_ok.status_code == 200, r_ref_ok.text
    access_tok = r_ref_ok.json()["access_token"]

    # 3. Streamable HTTP (2025-03-26 / 2025-06-18) SSE Framing & JSON-RPC Batch Support on POST /mcp
    bearer_hdr = {"Authorization": f"Bearer {access_tok}"}

    # 3a. Accept: text/event-stream (without application/json or */*) -> SSE framing + Mcp-Session-Id preserved
    sse_init = client.post(
        "/mcp",
        headers={**bearer_hdr, "Accept": "text/event-stream"},
        json={
            "jsonrpc": "2.0",
            "id": 101,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}},
        },
    )
    assert sse_init.status_code == 200
    assert sse_init.headers["content-type"].startswith("text/event-stream")
    assert sse_init.headers.get("mcp-session-id")
    assert sse_init.text.startswith("event: message\ndata: ")
    assert sse_init.text.endswith("\n\n")
    sse_data_line = next(line for line in sse_init.text.splitlines() if line.startswith("data: "))
    sse_payload = json.loads(sse_data_line[6:])
    assert sse_payload["id"] == 101
    assert sse_payload["result"]["protocolVersion"] == "2025-06-18"

    # Accept: text/event-stream with application/json;q=0 -> still SSE
    sse_q0 = client.post(
        "/mcp",
        headers={**bearer_hdr, "Accept": "text/event-stream, application/json;q=0"},
        json={"jsonrpc": "2.0", "id": 102, "method": "ping", "params": {}},
    )
    assert sse_q0.status_code == 200
    assert sse_q0.headers["content-type"].startswith("text/event-stream")
    assert json.loads(sse_q0.text.split("data: ", 1)[1].strip()) == {"jsonrpc": "2.0", "id": 102, "result": {}}

    # Accept including application/json, */*, or empty -> standard application/json
    for json_accept in ("application/json, text/event-stream", "text/event-stream, */*", "application/json", ""):
        hdr = {**bearer_hdr, "Accept": json_accept} if json_accept else dict(bearer_hdr)
        r_j = client.post(
            "/mcp",
            headers=hdr,
            json={"jsonrpc": "2.0", "id": 103, "method": "ping", "params": {}},
        )
        assert r_j.status_code == 200
        assert r_j.headers["content-type"].startswith("application/json")
        assert r_j.json() == {"jsonrpc": "2.0", "id": 103, "result": {}}

    # 3b. JSON-RPC 2.0 batch arrays
    # All notifications -> 202 Accepted
    r_batch_notif = client.post(
        "/mcp",
        headers=bearer_hdr,
        json=[
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}},
        ],
    )
    assert r_batch_notif.status_code == 202
    assert r_batch_notif.text == ""

    # Mixed batch (notification + ping + tools/list + invalid item) -> JSON array with 3 responses
    r_batch_mixed = client.post(
        "/mcp",
        headers=bearer_hdr,
        json=[
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": "b1", "method": "ping", "params": {}},
            {"jsonrpc": "2.0", "id": "b2", "method": "tools/list", "params": {}},
            {"not_jsonrpc": True},
        ],
    )
    assert r_batch_mixed.status_code == 200
    assert r_batch_mixed.headers["content-type"].startswith("application/json")
    batch_items = r_batch_mixed.json()
    assert isinstance(batch_items, list) and len(batch_items) == 3
    assert batch_items[0] == {"jsonrpc": "2.0", "id": "b1", "result": {}}
    assert {t["name"] for t in batch_items[1]["result"]["tools"]} == CLOUD_SAFE_TOOL_NAMES
    assert batch_items[2]["error"]["code"] == -32600

    # Batch with Accept: text/event-stream -> valid SSE message frames
    r_batch_sse = client.post(
        "/mcp",
        headers={**bearer_hdr, "Accept": "text/event-stream"},
        json=[
            {"jsonrpc": "2.0", "id": "s1", "method": "ping", "params": {}},
            {"jsonrpc": "2.0", "id": "s2", "method": "ping", "params": {}},
        ],
    )
    assert r_batch_sse.status_code == 200
    assert r_batch_sse.headers["content-type"].startswith("text/event-stream")
    sse_events = [
        json.loads(line[6:]) for line in r_batch_sse.text.splitlines() if line.startswith("data: ")
    ]
    assert sse_events == [
        {"jsonrpc": "2.0", "id": "s1", "result": {}},
        {"jsonrpc": "2.0", "id": "s2", "result": {}},
    ]

    # Empty batch & oversized batch -> 400 Invalid Request (-32600)
    r_empty_batch = client.post("/mcp", headers=bearer_hdr, json=[])
    assert r_empty_batch.status_code == 400
    assert r_empty_batch.json()["error"]["code"] == -32600

    oversized = [{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in range(MAX_JSONRPC_BATCH_SIZE + 1)]
    r_big_batch = client.post("/mcp", headers=bearer_hdr, json=oversized)
    assert r_big_batch.status_code == 400
    assert r_big_batch.json()["error"]["code"] == -32600

    # 4. Friendly Cloudflare Quick Tunnel 429 rate-limit error message
    expected_429_msg = (
        "Cloudflare 临时隧道触发频率限制（429），请等待 1–2 分钟后重试，或切换为 Tailscale Funnel / 自定义 HTTPS 域名。"
    )
    for idx, err_line in enumerate(
        (
            '2026-12-08 ERR failed to request quick Tunnel: Post "https://api.trycloudflare.com/tunnel": status 429',
            "2026-12-08 ERR Tunnelstore request failed: Too Many Requests",
            "2026-12-08 ERR quick tunnel rate limit exceeded",
        )
    ):
        helper_py = tmp_path / f"fake_cf_429_{idx}.py"
        helper_py.write_text(
            "import sys\n"
            "sys.stderr.write('2026-12-08 INF Thank you for trying Cloudflare Tunnel.\\n')\n"
            "sys.stderr.write('2026-12-08 INF Requesting new quick Tunnel on trycloudflare.com...\\n')\n"
            f"sys.stderr.write({(err_line + '\\n')!r})\n"
            "sys.stderr.flush()\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        fake_cf_429 = tmp_path / f"fake_cf_429_{idx}.sh"
        fake_cf_429.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{helper_py}"\n',
            encoding="utf-8",
        )
        fake_cf_429.chmod(0o755)
        monkeypatch.setattr(
            "context_hub.remote_mcp.detect_tunnel_binaries",
            lambda p=str(fake_cf_429): {"cloudflared": p, "tailscale": None},
        )
        ctrl = RemoteMCPController(hub_dir)
        with pytest.raises(RuntimeError) as exc_info:
            ctrl.start(tunnel_mode="cloudflared", port=0)
        assert str(exc_info.value) == expected_429_msg
        assert "Thank you for trying Cloudflare Tunnel" not in str(exc_info.value)
        st = ctrl.status()
        assert st["running"] is False
        assert st["last_error"] == expected_429_msg

    # Non-429 cloudflared failure still surfaces diagnostic tail cleanly
    helper_other_py = tmp_path / "fake_cf_other.py"
    helper_other_py.write_text(
        "import sys\n"
        "sys.stderr.write('2026-12-08 ERR failed to dial edge: network unreachable\\n')\n"
        "sys.stderr.flush()\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    fake_cf_other = tmp_path / "fake_cf_other.sh"
    fake_cf_other.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{helper_other_py}"\n',
        encoding="utf-8",
    )
    fake_cf_other.chmod(0o755)
    monkeypatch.setattr(
        "context_hub.remote_mcp.detect_tunnel_binaries",
        lambda: {"cloudflared": str(fake_cf_other), "tailscale": None},
    )
    ctrl_other = RemoteMCPController(hub_dir)
    with pytest.raises(RuntimeError, match="network unreachable"):
        ctrl_other.start(tunnel_mode="cloudflared", port=0)


def test_remote_mcp_and_connect_hub_platform_neutrality() -> None:
    guards_src = (_REPO_ROOT / "tests" / "test_engineering_guards.py").read_text(encoding="utf-8")
    pat_match = re.search(r'forbidden\s*=\s*re\.compile\(r"([^"]+)"', guards_src)
    assert pat_match is not None
    forbidden = re.compile(pat_match.group(1), re.IGNORECASE)
    for rel in (
        "packages/hub/src/context_hub/remote_mcp.py",
        "packages/eval/src/context_eval/workbench_connect.py",
    ):
        text = (_REPO_ROOT / rel).read_text(encoding="utf-8")
        m = forbidden.search(text)
        assert m is None, f"Core neutrality violation in {rel}: matched {m.group(0)!r}"
