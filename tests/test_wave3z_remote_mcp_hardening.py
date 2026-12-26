"""Wave 3Z-2 comprehensive regression & adversarial hardening tests for Remote MCP.

Covers `#713` Section 2A findings:
  - P0-R1: Unauthenticated DCR flood rate limit, proxy IP spoofing resistance, MAX_OAUTH_CLIENTS
           cap + active-grant-preserving LRU eviction + 429 reject, MAX_REDIRECT_URIS=10,
           and streamed 64 KiB body cap (413 before json.loads).
  - P1-R2: Streamed body size caps (413 before parsing) on /oauth/authorize (32 KiB),
           /oauth/token (32 KiB), and /mcp (256 KiB); per-IP rate limits on /oauth/authorize,
           /oauth/token, and pre-auth /mcp invalid-token floods; mtime/inode-cached
           RemoteMCPGrantStore reads; memory-bounded SlidingWindowRateLimiter.
  - P1-R3: HTTPS `secure=True` on `rm_oauth_csrf` and `rm_oauth_owner` cookies across HTTPS
           scheme, X-Forwarded-Proto, custom Host, and live HTTPS tunnel servers, while keeping
           local HTTP TestClient flows working cleanly.
  - P1-R4: Hardened `remote_mcp_audit.jsonl` (`O_NOFOLLOW`, `0o600` at creation, `S_ISREG`,
           `flock`, 4 MiB `.1` rotation, FIFO/symlink fail-closed) and bounded tail-seek reads.
  - P1-R5: Orphaned `cloudflared` tunnel prevention via Workbench `_lifespan` `finally:`
           calling `_shutdown_all_controllers()` within bounded grace budget (< 1.5s),
           even when a child ignores SIGTERM or shutdown raises.

100% synthetic test data only — zero static secret literals.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub import remote_mcp
from context_hub.remote_mcp import (
    MAX_DCR_BODY_BYTES,
    MAX_MCP_BODY_BYTES,
    MAX_OAUTH_AUTHORIZE_BODY_BYTES,
    MAX_OAUTH_TOKEN_BODY_BYTES,
    MAX_REDIRECT_URIS,
    RemoteMCPGrantStore,
    SlidingWindowRateLimiter,
    append_remote_audit,
    audit_file_path,
    create_remote_mcp_app,
    get_remote_mcp_controller,
    grants_file_path,
    read_remote_audit,
)


def _pkce_pair(seed: str) -> tuple[str, str]:
    verifier = seed.ljust(48, "x")[:64]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _stream_chunks(total_bytes: int, *, chunk_size: int = 4096):
    remaining = total_bytes
    chunk = b"a" * chunk_size
    while remaining > 0:
        n = min(remaining, chunk_size)
        yield chunk[:n]
        remaining -= n


def _authorize_and_mint_oauth(
    client: TestClient,
    *,
    client_id: str,
    redirect_uri: str,
    verifier: str,
    headers: dict[str, str] | None = None,
) -> dict[str, str]:
    _, challenge = _pkce_pair(verifier)
    req_hdrs = dict(headers or {})
    r_get = client.get(
        "/oauth/authorize",
        headers=req_hdrs,
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "w3z_st",
        },
    )
    assert r_get.status_code == 200, r_get.text
    con_id = re.search(r'name="consent_id" value="([^"]+)"', r_get.text).group(1)  # type: ignore[union-attr]
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', r_get.text).group(1)  # type: ignore[union-attr]
    r_post = client.post(
        "/oauth/authorize",
        headers=req_hdrs,
        data={
            "consent_id": con_id,
            "csrf_token": csrf,
            "owner_token": client.app.state.oauth_owner_secret,
            "decision": "approve",
        },
        follow_redirects=False,
    )
    assert r_post.status_code == 302, r_post.text
    code = parse_qs(urlparse(r_post.headers["location"]).query)["code"][0]
    r_tok = client.post(
        "/oauth/token",
        headers=req_hdrs,
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    assert r_tok.status_code == 200, r_tok.text
    return r_tok.json()


# ---------------------------------------------------------------------------
# P0-R1: DCR Rate Limit, Proxy IP Anti-Spoofing, Client/URI Caps & 413 Body Cap
# ---------------------------------------------------------------------------


def test_p0_r1_dcr_rate_limit_proxy_anti_spoofing_and_uri_caps(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_dcr"
    app = create_remote_mcp_app(
        hub_dir,
        public_base_url_getter=lambda: "https://mcp.example.test",
    )
    client = TestClient(app)

    # 1. Default per-IP rate limit (10 / 15 min) on POST /oauth/register
    for i in range(10):
        r = client.post(
            "/oauth/register",
            headers={"X-Forwarded-For": "203.0.113.10"},
            json={
                "client_name": f"Client {i}",
                "redirect_uris": ["https://client.example.test/cb"],
            },
        )
        assert r.status_code == 201, f"Attempt {i}: {r.status_code} {r.text}"

    # 11th request from same IP -> 429 + Retry-After
    r_11 = client.post(
        "/oauth/register",
        headers={"X-Forwarded-For": "203.0.113.10"},
        json={
            "client_name": "Flood Client",
            "redirect_uris": ["https://client.example.test/cb"],
        },
    )
    assert r_11.status_code == 429
    assert r_11.json()["error"] == "too_many_requests"
    assert int(r_11.headers["retry-after"]) >= 1

    # Rotating spoofed leftmost X-Forwarded-For prefix MUST NOT bypass rate limit
    r_spoof_xff = client.post(
        "/oauth/register",
        headers={"X-Forwarded-For": "198.51.100.77, 203.0.113.10"},
        json={
            "client_name": "Spoofed XFF",
            "redirect_uris": ["https://client.example.test/cb"],
        },
    )
    assert r_spoof_xff.status_code == 429

    # Rotating forged CF-Connecting-IP (with or without forged CF-Ray / CF-Visitor) on
    # non-Cloudflare proxies (Tailscale Funnel / custom proxy) MUST NOT bypass rate limit!
    for spoof_headers in (
        {"X-Forwarded-For": "203.0.113.10", "CF-Connecting-IP": "198.51.100.88"},
        {"X-Forwarded-For": "203.0.113.10", "CF-Ray": "forged-ray", "CF-Connecting-IP": "198.51.100.89"},
        {
            "X-Forwarded-For": "203.0.113.10",
            "CF-Visitor": '{"scheme":"https"}',
            "CF-Connecting-IP": "198.51.100.90",
        },
        {"X-Real-IP": "203.0.113.10", "CF-Connecting-IP": "198.51.100.91"},
        {"X-Real-IP": "203.0.113.10", "CF-Ray": "forged-ray", "CF-Connecting-IP": "198.51.100.92"},
    ):
        r_spoof_cf = client.post(
            "/oauth/register",
            headers=spoof_headers,
            json={
                "client_name": "Spoofed CF",
                "redirect_uris": ["https://client.example.test/cb"],
            },
        )
        assert r_spoof_cf.status_code == 429, f"Bypass with headers={spoof_headers}: {r_spoof_cf.status_code}"

    # Distinct IP succeeds cleanly via X-Forwarded-For
    r_other = client.post(
        "/oauth/register",
        headers={"X-Forwarded-For": "198.51.100.42"},
        json={
            "client_name": "Legit Distinct IP Client",
            "redirect_uris": [f"https://c{i}.example.test/cb" for i in range(MAX_REDIRECT_URIS)],
        },
    )
    assert r_other.status_code == 201
    assert len(r_other.json()["redirect_uris"]) == MAX_REDIRECT_URIS

    # Tailscale Funnel mode MUST ignore forged CF-* headers; cloudflared / *.trycloudflare.com MUST honor CF-Connecting-IP
    app_ts = create_remote_mcp_app(
        tmp_path / "hub_dcr_ts",
        public_base_url_getter=lambda: "https://my-mac.tail1234.ts.net",
        tunnel_mode_getter=lambda: "tailscale",
        dcr_rate_limit=2,
    )
    c_ts = TestClient(app_ts)
    for idx in range(2):
        assert (
            c_ts.post(
                "/oauth/register",
                headers={"X-Forwarded-For": "203.0.113.99"},
                json={"client_name": f"TS {idx}", "redirect_uris": ["https://client.example.test/cb"]},
            ).status_code
            == 201
        )
    for forged_cf in (
        {"X-Forwarded-For": "203.0.113.99", "CF-Ray": "x", "CF-Connecting-IP": "198.51.100.1"},
        {"X-Forwarded-For": "203.0.113.99", "CF-Visitor": '{"scheme":"https"}', "CF-Connecting-IP": "198.51.100.2"},
    ):
        assert (
            c_ts.post(
                "/oauth/register",
                headers=forged_cf,
                json={"client_name": "TS Forged CF", "redirect_uris": ["https://client.example.test/cb"]},
            ).status_code
            == 429
        )

    for cf_kwargs in (
        {"tunnel_mode_getter": lambda: "cloudflared", "public_base_url_getter": lambda: "https://custom.example.test"},
        {"public_base_url_getter": lambda: "https://demo-tunnel.trycloudflare.com"},
    ):
        app_cf = create_remote_mcp_app(tmp_path / f"hub_dcr_cf_{len(cf_kwargs)}", dcr_rate_limit=1, **cf_kwargs)
        c_cf = TestClient(app_cf)
        assert (
            c_cf.post(
                "/oauth/register",
                headers={"CF-Connecting-IP": "203.0.113.50", "X-Forwarded-For": "10.0.0.1"},
                json={"client_name": "CF A", "redirect_uris": ["https://client.example.test/cb"]},
            ).status_code
            == 201
        )
        assert (
            c_cf.post(
                "/oauth/register",
                headers={"CF-Connecting-IP": "203.0.113.50", "X-Forwarded-For": "10.0.0.2"},
                json={"client_name": "CF A2", "redirect_uris": ["https://client.example.test/cb"]},
            ).status_code
            == 429
        )
        assert (
            c_cf.post(
                "/oauth/register",
                headers={"CF-Connecting-IP": "198.51.100.51", "X-Forwarded-For": "10.0.0.1"},
                json={"client_name": "CF B", "redirect_uris": ["https://client.example.test/cb"]},
            ).status_code
            == 201
        )

    # 2. Exceeding MAX_REDIRECT_URIS (11) or per-URI length (> 2048) or oversized grant/response types -> 400
    r_many_uris = client.post(
        "/oauth/register",
        headers={"X-Forwarded-For": "198.51.100.43"},
        json={
            "client_name": "Too Many URIs",
            "redirect_uris": [f"https://c{i}.example.test/cb" for i in range(MAX_REDIRECT_URIS + 1)],
        },
    )
    assert r_many_uris.status_code == 400
    assert r_many_uris.json()["error"] == "invalid_redirect_uri"

    r_long_uri = client.post(
        "/oauth/register",
        headers={"X-Forwarded-For": "198.51.100.43"},
        json={
            "client_name": "Long URI",
            "redirect_uris": ["https://long.example.test/" + ("a" * 2040)],
        },
    )
    assert r_long_uri.status_code == 400
    assert r_long_uri.json()["error"] == "invalid_redirect_uri"

    r_many_gtypes = client.post(
        "/oauth/register",
        headers={"X-Forwarded-For": "198.51.100.43"},
        json={
            "client_name": "Bad Grant Types",
            "redirect_uris": ["https://ok.example.test/cb"],
            "grant_types": [f"g{i}" for i in range(9)],
        },
    )
    assert r_many_gtypes.status_code == 400
    assert r_many_gtypes.json()["error"] == "invalid_client_metadata"


def test_p0_r1_dcr_max_clients_eviction_and_active_grant_protection(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_max_clients"
    app = create_remote_mcp_app(
        hub_dir,
        public_base_url_getter=lambda: "https://mcp.example.test",
        max_oauth_clients=3,
        dcr_rate_limit=50,
        authorize_rate_limit=50,
        token_rate_limit=50,
    )
    client = TestClient(app)
    redir = "https://client.example.test/cb"

    # Register C1 and give it an active OAuth grant so it MUST be protected from eviction
    c1 = client.post("/oauth/register", json={"client_name": "Active C1", "redirect_uris": [redir]}).json()
    _authorize_and_mint_oauth(client, client_id=c1["client_id"], redirect_uri=redir, verifier="v1" * 30)

    # Register unused C2 and C3 (total = 3 == max_oauth_clients)
    time.sleep(0.005)
    c2 = client.post("/oauth/register", json={"client_name": "Unused C2", "redirect_uris": [redir]}).json()
    time.sleep(0.005)
    c3 = client.post("/oauth/register", json={"client_name": "Unused C3", "redirect_uris": [redir]}).json()

    # Register C4 -> evicts oldest unused (C2), preserves active C1 and newer C3!
    r_c4 = client.post("/oauth/register", json={"client_name": "New C4", "redirect_uris": [redir]})
    assert r_c4.status_code == 201, r_c4.text
    c4 = r_c4.json()

    on_disk = json.loads(grants_file_path(hub_dir).read_text(encoding="utf-8"))["clients"]
    assert len(on_disk) == 3
    assert c1["client_id"] in on_disk
    assert c2["client_id"] not in on_disk
    assert c3["client_id"] in on_disk
    assert c4["client_id"] in on_disk

    # Now give active grants to C3 and C4 too -> all 3 slots hold active grants!
    _authorize_and_mint_oauth(client, client_id=c3["client_id"], redirect_uri=redir, verifier="v3" * 30)
    _authorize_and_mint_oauth(client, client_id=c4["client_id"], redirect_uri=redir, verifier="v4" * 30)

    # Registering C5 MUST fail closed with 429 too_many_clients (never evicting active grants)
    r_c5 = client.post("/oauth/register", json={"client_name": "Overflow C5", "redirect_uris": [redir]})
    assert r_c5.status_code == 429
    assert r_c5.json()["error"] == "too_many_clients"
    assert int(r_c5.headers["retry-after"]) >= 1
    on_disk_after = json.loads(grants_file_path(hub_dir).read_text(encoding="utf-8"))["clients"]
    assert set(on_disk_after.keys()) == {c1["client_id"], c3["client_id"], c4["client_id"]}


def test_p0_r1_and_p1_r2_streamed_body_caps_413_before_parsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_dir = tmp_path / "hub_413"
    grant_store = RemoteMCPGrantStore(hub_dir)
    valid_token, _ = grant_store.create_static_grant(label="Cap Tester")
    app = create_remote_mcp_app(
        hub_dir,
        public_base_url_getter=lambda: "https://mcp.example.test",
        dcr_rate_limit=50,
        authorize_rate_limit=50,
        token_rate_limit=50,
    )
    client = TestClient(app)

    json_loads_calls = 0
    orig_loads = remote_mcp.json.loads

    def _spy_loads(*args, **kwargs):
        nonlocal json_loads_calls
        json_loads_calls += 1
        return orig_loads(*args, **kwargs)

    monkeypatch.setattr(remote_mcp.json, "loads", _spy_loads)

    # 1. POST /oauth/register > 64 KiB (declared + chunked stream) -> 413 without calling json.loads
    json_loads_calls = 0
    big_dcr = b'{"client_name":"' + (b"x" * (MAX_DCR_BODY_BYTES + 1024)) + b'"}'
    r_dcr = client.post("/oauth/register", content=big_dcr, headers={"Content-Type": "application/json"})
    assert r_dcr.status_code == 413
    r_dcr_stream = client.post(
        "/oauth/register",
        content=_stream_chunks(MAX_DCR_BODY_BYTES + 8192),
        headers={"Content-Type": "application/json"},
    )
    assert r_dcr_stream.status_code == 413
    # Assert BEFORE calling r_dcr.json() (which itself invokes stdlib json.loads)
    assert json_loads_calls == 0
    assert r_dcr.json()["error"] == "payload_too_large"

    # 2. POST /oauth/authorize > 32 KiB (form, JSON, and chunked stream) -> 413 without json.loads
    json_loads_calls = 0
    big_auth = b"decision=deny&pad=" + (b"y" * (MAX_OAUTH_AUTHORIZE_BODY_BYTES + 512))
    r_auth_form = client.post(
        "/oauth/authorize",
        content=big_auth,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert r_auth_form.status_code == 413
    r_auth_json = client.post(
        "/oauth/authorize",
        content=b'{"pad":"' + (b"y" * (MAX_OAUTH_AUTHORIZE_BODY_BYTES + 512)) + b'"}',
        headers={"Content-Type": "application/json"},
    )
    assert r_auth_json.status_code == 413
    r_auth_stream = client.post(
        "/oauth/authorize",
        content=_stream_chunks(MAX_OAUTH_AUTHORIZE_BODY_BYTES + 4096),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert r_auth_stream.status_code == 413
    assert json_loads_calls == 0

    # 3. POST /oauth/token > 32 KiB (form, JSON, and chunked stream) -> 413 without json.loads
    json_loads_calls = 0
    big_tok = b"grant_type=authorization_code&pad=" + (b"z" * (MAX_OAUTH_TOKEN_BODY_BYTES + 512))
    r_tok_form = client.post(
        "/oauth/token",
        content=big_tok,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert r_tok_form.status_code == 413
    r_tok_json = client.post(
        "/oauth/token",
        content=b'{"pad":"' + (b"z" * (MAX_OAUTH_TOKEN_BODY_BYTES + 512)) + b'"}',
        headers={"Content-Type": "application/json"},
    )
    assert r_tok_json.status_code == 413
    r_tok_stream = client.post(
        "/oauth/token",
        content=_stream_chunks(MAX_OAUTH_TOKEN_BODY_BYTES + 4096),
        headers={"Content-Type": "application/json"},
    )
    assert r_tok_stream.status_code == 413
    assert json_loads_calls == 0

    # 4. POST /mcp > 256 KiB (declared + chunked stream) -> 413 JSON-RPC -32600 without json.loads
    # Warm grant store cache once before asserting zero json.loads calls on 413.
    warm = client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {valid_token}"},
        json={"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}},
    )
    assert warm.status_code == 200

    json_loads_calls = 0
    big_mcp = b'{"jsonrpc":"2.0","id":2,"method":"ping","pad":"' + (b"m" * (MAX_MCP_BODY_BYTES + 1024)) + b'"}'
    r_mcp = client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {valid_token}", "Content-Type": "application/json"},
        content=big_mcp,
    )
    assert r_mcp.status_code == 413
    r_mcp_stream = client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {valid_token}", "Content-Type": "application/json"},
        content=_stream_chunks(MAX_MCP_BODY_BYTES + 8192),
    )
    assert r_mcp_stream.status_code == 413
    # Assert BEFORE calling r_mcp.json() (which itself invokes stdlib json.loads)
    assert json_loads_calls == 0
    assert r_mcp.json()["error"]["code"] == -32600


# ---------------------------------------------------------------------------
# P1-R2: Authorize/Token/Pre-Auth MCP Rate Limits & mtime-Cached Grant Store
# ---------------------------------------------------------------------------


def test_p1_r2_authorize_token_preauth_mcp_rate_limits_and_grant_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_dir = tmp_path / "hub_rl"
    ext_store = RemoteMCPGrantStore(hub_dir)
    valid_token, grant_meta = ext_store.create_static_grant(label="Cache Bot")

    app = create_remote_mcp_app(
        hub_dir,
        public_base_url_getter=lambda: "https://mcp.example.test",
        authorize_rate_limit=3,
        token_rate_limit=3,
        mcp_auth_fail_rate_limit=4,
    )
    client = TestClient(app)

    # 1. POST /oauth/authorize per-IP rate limit protects owner_token brute-force
    for _ in range(3):
        r = client.post(
            "/oauth/authorize",
            headers={"X-Forwarded-For": "203.0.113.21"},
            data={"consent_id": "missing", "csrf_token": "x", "decision": "approve"},
        )
        assert r.status_code == 403
    r_auth_429 = client.post(
        "/oauth/authorize",
        headers={"X-Forwarded-For": "203.0.113.21"},
        data={"consent_id": "missing", "csrf_token": "x", "decision": "approve"},
    )
    assert r_auth_429.status_code == 429
    assert int(r_auth_429.headers["retry-after"]) >= 1

    # 2. POST /oauth/token per-IP rate limit protects client_secret/refresh/code brute-force
    for _ in range(3):
        r = client.post(
            "/oauth/token",
            headers={"X-Forwarded-For": "203.0.113.22"},
            data={"grant_type": "refresh_token", "refresh_token": "bad_tok"},
        )
        assert r.status_code == 400
    r_tok_429 = client.post(
        "/oauth/token",
        headers={"X-Forwarded-For": "203.0.113.22"},
        data={"grant_type": "refresh_token", "refresh_token": "bad_tok"},
    )
    assert r_tok_429.status_code == 429
    assert int(r_tok_429.headers["retry-after"]) >= 1

    # 3. Pre-auth /mcp invalid-token flood rate limit + mtime-cached grant store reads
    # Reset grant store cache so attempt #1 performs the single initial disk read and #2..#4 hit cache
    app.state.grant_store._cached_sig = None
    app.state.grant_store._cached_doc = None

    disk_reads = 0
    orig_read = remote_mcp.read_json_dict_safe

    def _spy_read(*args, **kwargs):
        nonlocal disk_reads
        disk_reads += 1
        return orig_read(*args, **kwargs)

    monkeypatch.setattr(remote_mcp, "read_json_dict_safe", _spy_read)

    auth_calls = 0
    orig_auth = app.state.grant_store.authenticate_bearer

    def _spy_auth(*args, **kwargs):
        nonlocal auth_calls
        auth_calls += 1
        return orig_auth(*args, **kwargs)

    monkeypatch.setattr(app.state.grant_store, "authenticate_bearer", _spy_auth)

    # 4 invalid Bearer attempts from IP A -> 4x 401, ONLY 1 disk read (cached on attempts 2..4!)
    for idx in range(4):
        r = client.post(
            "/mcp",
            headers={
                "X-Forwarded-For": "203.0.113.23",
                "Authorization": f"Bearer invalid_tok_{idx}",
            },
            json={"jsonrpc": "2.0", "id": idx, "method": "ping"},
        )
        assert r.status_code == 401
    assert auth_calls == 4
    assert disk_reads == 1, f"Expected 1 cached disk read, got {disk_reads}"

    # Attempts 5..10 from IP A (including GET/DELETE/POST) -> 429 BEFORE authenticate_bearer!
    for method in ("POST", "GET", "DELETE"):
        r_blk = client.request(
            method,
            "/mcp",
            headers={
                "X-Forwarded-For": "203.0.113.23",
                "Authorization": f"Bearer {valid_token}",
            },
        )
        assert r_blk.status_code == 429
        assert int(r_blk.headers["retry-after"]) >= 1
    assert auth_calls == 4, "Blocked IP must not invoke authenticate_bearer"
    assert disk_reads == 1

    # Legitimate IP B still succeeds cleanly (and cache still hits!)
    r_ok = client.post(
        "/mcp",
        headers={
            "X-Forwarded-For": "198.51.100.99",
            "Authorization": f"Bearer {valid_token}",
        },
        json={"jsonrpc": "2.0", "id": 10, "method": "ping"},
    )
    assert r_ok.status_code == 200

    # External revocation via separate RemoteMCPGrantStore MUST invalidate cache immediately!
    reads_before_revoke = disk_reads
    assert ext_store.revoke_grant(grant_meta["id"]) is True
    r_rev = client.post(
        "/mcp",
        headers={
            "X-Forwarded-For": "198.51.100.99",
            "Authorization": f"Bearer {valid_token}",
        },
        json={"jsonrpc": "2.0", "id": 11, "method": "ping"},
    )
    assert r_rev.status_code == 401
    assert r_rev.json()["error_description"] == "token_revoked"
    assert disk_reads > reads_before_revoke

    # 4. SlidingWindowRateLimiter stays memory-bounded under rotating-IP floods
    limiter = SlidingWindowRateLimiter(max_requests=5, window_seconds=60.0, max_keys=32)
    for i in range(200):
        limiter.check_and_record(f"ip-{i}")
    assert len(limiter._buckets) <= 32


# ---------------------------------------------------------------------------
# P1-R3: HTTPS Cookie `secure=True` Across HTTPS/Tunnel Modes + HTTP Compat
# ---------------------------------------------------------------------------


def test_p1_r3_https_cookies_secure_flag_and_local_http_compat(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_cookies"
    redir = "https://claude.ai/api/mcp/auth_callback"

    # 1. Direct HTTPS TestClient -> both rm_oauth_csrf and rm_oauth_owner carry Secure + HttpOnly + SameSite=strict
    app_https = create_remote_mcp_app(
        hub_dir,
        public_base_url_getter=lambda: "https://mcp.example.test",
    )
    c_https = TestClient(app_https, base_url="https://mcp.example.test")
    reg = c_https.post("/oauth/register", json={"client_name": "HTTPS Bot", "redirect_uris": [redir]}).json()
    _, chal = _pkce_pair("h" * 50)
    r_get = c_https.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": reg["client_id"],
            "redirect_uri": redir,
            "code_challenge": chal,
            "code_challenge_method": "S256",
        },
    )
    assert r_get.status_code == 200
    csrf_cookie_hdr = r_get.headers.get("set-cookie") or ""
    assert "rm_oauth_csrf=" in csrf_cookie_hdr
    assert "secure" in csrf_cookie_hdr.lower()
    assert "httponly" in csrf_cookie_hdr.lower()
    assert "samesite=strict" in csrf_cookie_hdr.lower()

    con_id = re.search(r'name="consent_id" value="([^"]+)"', r_get.text).group(1)  # type: ignore[union-attr]
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', r_get.text).group(1)  # type: ignore[union-attr]
    r_post = c_https.post(
        "/oauth/authorize",
        data={
            "consent_id": con_id,
            "csrf_token": csrf,
            "owner_token": app_https.state.oauth_owner_secret,
            "decision": "approve",
        },
        follow_redirects=False,
    )
    assert r_post.status_code == 302
    owner_cookie_hdr = r_post.headers.get("set-cookie") or ""
    assert "rm_oauth_owner=" in owner_cookie_hdr
    assert "secure" in owner_cookie_hdr.lower()
    assert "httponly" in owner_cookie_hdr.lower()
    assert "samesite=strict" in owner_cookie_hdr.lower()

    # 2. X-Forwarded-Proto: https sets Secure on both cookies (even over HTTP TestClient)
    c_fwd = TestClient(app_https)
    r_fwd_get = c_fwd.get(
        "/oauth/authorize",
        headers={"X-Forwarded-Proto": "https"},
        params={
            "response_type": "code",
            "client_id": reg["client_id"],
            "redirect_uri": redir,
            "code_challenge": chal,
            "code_challenge_method": "S256",
        },
    )
    assert r_fwd_get.status_code == 200
    assert "secure" in (r_fwd_get.headers.get("set-cookie") or "").lower()
    con_id2 = re.search(r'name="consent_id" value="([^"]+)"', r_fwd_get.text).group(1)  # type: ignore[union-attr]
    csrf2 = re.search(r'name="csrf_token" value="([^"]+)"', r_fwd_get.text).group(1)  # type: ignore[union-attr]
    r_fwd_post = c_fwd.post(
        "/oauth/authorize",
        headers={"X-Forwarded-Proto": "https", "Cookie": f"rm_oauth_csrf={csrf2}"},
        data={
            "consent_id": con_id2,
            "csrf_token": csrf2,
            "owner_token": app_https.state.oauth_owner_secret,
            "decision": "approve",
        },
        follow_redirects=False,
    )
    assert r_fwd_post.status_code == 302
    assert "secure" in (r_fwd_post.headers.get("set-cookie") or "").lower()

    # 3. Configured HTTPS public tunnel URL with real Host header sets Secure even without X-Forwarded-Proto
    r_host = c_fwd.get(
        "/oauth/authorize",
        headers={"Host": "mcp.example.test"},
        params={
            "response_type": "code",
            "client_id": reg["client_id"],
            "redirect_uri": redir,
            "code_challenge": chal,
            "code_challenge_method": "S256",
        },
    )
    assert r_host.status_code == 200
    assert "secure" in (r_host.headers.get("set-cookie") or "").lower()

    # 4. Local loopback HTTP mode (no HTTPS) omits Secure and completes full OAuth flow cleanly
    app_http = create_remote_mcp_app(
        hub_dir,
        public_base_url_getter=lambda: "http://127.0.0.1:8766",
    )
    c_http = TestClient(app_http)
    r_http_get = c_http.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": reg["client_id"],
            "redirect_uri": redir,
            "code_challenge": chal,
            "code_challenge_method": "S256",
        },
    )
    assert r_http_get.status_code == 200
    assert "secure" not in (r_http_get.headers.get("set-cookie") or "").lower()
    tokens_http = _authorize_and_mint_oauth(
        c_http, client_id=reg["client_id"], redirect_uri=redir, verifier="l" * 50
    )
    assert tokens_http["access_token"]

    # 5. Live loopback server in custom HTTPS tunnel mode sets Secure even without X-Forwarded-Proto
    ctrl = get_remote_mcp_controller(hub_dir)
    try:
        st = ctrl.start(
            tunnel_mode="custom",
            custom_public_url="https://custom-tunnel.example.test",
            port=0,
        )
        with httpx.Client(timeout=5.0, trust_env=False) as hc:
            r_live = hc.get(
                f"http://127.0.0.1:{st['port']}/oauth/authorize",
                params={
                    "response_type": "code",
                    "client_id": reg["client_id"],
                    "redirect_uri": redir,
                    "code_challenge": chal,
                    "code_challenge_method": "S256",
                },
            )
            assert r_live.status_code == 200
            assert "secure" in (r_live.headers.get("set-cookie") or "").lower()
    finally:
        ctrl.stop()


# ---------------------------------------------------------------------------
# P1-R4: Hardened `remote_mcp_audit.jsonl` (O_NOFOLLOW, 0o600, flock, Rotation, Tail-Seek)
# ---------------------------------------------------------------------------


def test_p1_r4_audit_log_0600_flock_symlink_fifo_rotation_and_tail_seek(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_audit"
    apath = audit_file_path(hub_dir)

    # 1. Concurrent appends under flock create mode 0o600 file with zero corrupt/interleaved lines
    def _write_one(idx: int) -> None:
        append_remote_audit(
            hub_dir,
            grant_id=f"rmg_{idx:03d}",
            agent_label=f"Agent {idx}",
            tool="recall_memory",
            status="ok",
            latency_ms=1.5,
            result_count=idx,
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_write_one, range(80)))

    assert stat.S_IMODE(apath.stat().st_mode) == 0o600
    raw_lines = apath.read_text(encoding="utf-8").splitlines()
    assert len(raw_lines) == 80
    for line in raw_lines:
        parsed = json.loads(line)
        assert parsed["tool"] == "recall_memory"
    assert len(read_remote_audit(hub_dir, limit=100)) == 80

    # 2. Bounded rotation (keeps at most 1 `.1` copy, mode 0o600 on both files)
    rot_dir = tmp_path / "hub_audit_rot"
    rot_path = audit_file_path(rot_dir)
    rot_bak = rot_path.with_name(f"{rot_path.name}.1")
    for i in range(40):
        append_remote_audit(
            rot_dir,
            grant_id=f"rmg_rot_{i:03d}",
            agent_label="Rotation Tester Agent With Padding Label",
            tool="recall_memory",
            status="ok",
            latency_ms=2.0,
            result_count=i,
            max_bytes=2048,
        )
    assert rot_path.is_file() and rot_bak.is_file()
    assert not rot_path.with_name(f"{rot_path.name}.2").exists()
    assert stat.S_IMODE(rot_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(rot_bak.stat().st_mode) == 0o600
    assert rot_path.stat().st_size <= 2048
    recent_rot = read_remote_audit(rot_dir, limit=10)
    assert recent_rot[0]["grant_id"] == "rmg_rot_039"

    # 3. Symlink target MUST fail closed on both append and read
    sym_dir = tmp_path / "hub_audit_sym"
    sym_dir.mkdir(parents=True, exist_ok=True)
    decoy = tmp_path / "decoy_audit.jsonl"
    decoy.write_text('{"ts_ms":1,"grant_id":"poison","tool":"evil","status":"ok"}\n', encoding="utf-8")
    sym_path = audit_file_path(sym_dir)
    sym_path.symlink_to(decoy)
    assert read_remote_audit(sym_dir, limit=10) == []
    with pytest.raises(OSError):
        append_remote_audit(
            sym_dir,
            grant_id="rmg_sym",
            agent_label="Sym",
            tool="recall_memory",
            status="ok",
            latency_ms=1.0,
        )
    assert len(decoy.read_text(encoding="utf-8").splitlines()) == 1

    # 4. FIFO (named pipe) MUST fail closed immediately without blocking
    if hasattr(os, "mkfifo"):
        fifo_dir = tmp_path / "hub_audit_fifo"
        fifo_dir.mkdir(parents=True, exist_ok=True)
        fifo_path = audit_file_path(fifo_dir)
        os.mkfifo(fifo_path)
        t0 = time.monotonic()
        assert read_remote_audit(fifo_dir, limit=10) == []
        with pytest.raises(OSError):
            append_remote_audit(
                fifo_dir,
                grant_id="rmg_fifo",
                agent_label="Fifo",
                tool="recall_memory",
                status="ok",
                latency_ms=1.0,
            )
        assert (time.monotonic() - t0) < 1.0

    # 5. Bounded tail-seek reading skips old prefix bytes beyond max_tail_bytes
    tail_dir = tmp_path / "hub_audit_tail"
    tail_dir.mkdir(parents=True, exist_ok=True)
    tail_path = audit_file_path(tail_dir)
    old_rec = json.dumps(
        {
            "ts_ms": 1,
            "grant_id": "OLD_HEAD_RECORD_MUST_NOT_BE_READ",
            "agent_label": "Old",
            "tool": "recall_memory",
            "status": "ok",
            "latency_ms": 1.0,
            "result_count": 0,
        }
    )
    pad_rec = json.dumps(
        {
            "ts_ms": 2,
            "grant_id": "pad",
            "agent_label": "P" * 70,
            "tool": "recall_memory",
            "status": "ok",
            "latency_ms": 1.0,
            "result_count": 0,
        }
    )
    fresh_rec = json.dumps(
        {
            "ts_ms": 999999,
            "grant_id": "FRESH_TAIL_RECORD",
            "agent_label": "New",
            "tool": "expand_evidence",
            "status": "ok",
            "latency_ms": 1.2,
            "result_count": 1,
        }
    )
    # Build > 300 KiB file so default 256 KiB tail seek skips the head record
    filler_count = (300 * 1024) // (len(pad_rec) + 1) + 10
    with tail_path.open("w", encoding="utf-8") as fh:
        fh.write(old_rec + "\n")
        for _ in range(filler_count):
            fh.write(pad_rec + "\n")
        fh.write(fresh_rec + "\n")
    os.chmod(tail_path, 0o600)

    tail_rows = read_remote_audit(tail_dir, limit=200)
    assert tail_rows[0]["grant_id"] == "FRESH_TAIL_RECORD"
    assert all(r["grant_id"] != "OLD_HEAD_RECORD_MUST_NOT_BE_READ" for r in tail_rows)
    # Tight explicit max_tail_bytes also stays bounded
    small_tail = read_remote_audit(tail_dir, limit=200, max_tail_bytes=1024)
    assert small_tail[0]["grant_id"] == "FRESH_TAIL_RECORD"
    assert len(small_tail) < 20


# ---------------------------------------------------------------------------
# P1-R5: Orphaned Tunnel Prevention on Workbench `_lifespan` Shutdown
# ---------------------------------------------------------------------------


def test_p1_r5_workbench_lifespan_shutdown_terminates_tunnel_before_sigkill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_dir = tmp_path / "hub_shutdown"

    # 1. Child that IGNORES SIGTERM must still be SIGKILL'd cleanly in < 1.5s when Workbench exits!
    stubborn_cf = tmp_path / "stubborn_cloudflared.sh"
    stubborn_cf.write_text(
        "#!/bin/sh\n"
        f'exec "{sys.executable}" -c '
        '"import signal, sys, time; '
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "sys.stderr.write('2026-12-27 INF |  https://w3z-shutdown-test.trycloudflare.com  |\\n'); "
        'sys.stderr.flush(); time.sleep(30)"\n',
        encoding="utf-8",
    )
    stubborn_cf.chmod(0o755)
    monkeypatch.setattr(
        "context_hub.remote_mcp.detect_tunnel_binaries",
        lambda: {"cloudflared": str(stubborn_cf), "tailscale": None},
    )

    ctrl = get_remote_mcp_controller(hub_dir)
    wb_app = create_workbench_app(hub_dir)
    child = None
    t_exit = 0.0
    try:
        with TestClient(wb_app):
            st = ctrl.start(tunnel_mode="cloudflared", port=0)
            assert st["running"] is True
            assert st["public_url"] == "https://w3z-shutdown-test.trycloudflare.com"
            child = ctrl._tunnel_proc
            assert child is not None and child.poll() is None
            t0 = time.monotonic()
        t_exit = time.monotonic() - t0
        assert child is not None and child.poll() is not None, "Tunnel child leaked after Workbench shutdown!"
        assert ctrl.status()["running"] is False
        assert t_exit < 1.45, f"Workbench shutdown took {t_exit:.2f}s (exceeds 1.5s EngineManager grace)"
    finally:
        if child is not None and child.poll() is None:
            child.kill()
            child.wait(timeout=2.0)
        ctrl.stop()

    # 2. Shutdown resilience: exception in _shutdown_all_controllers MUST NOT break lifespan teardown
    called: list[str] = []

    def _boom() -> None:
        called.append("shutdown_attempted")
        raise RuntimeError("simulated tunnel cleanup failure")

    monkeypatch.setattr(remote_mcp, "_shutdown_all_controllers", _boom)
    wb_app2 = create_workbench_app(hub_dir)
    with TestClient(wb_app2):
        pass
    assert called == ["shutdown_attempted"]
