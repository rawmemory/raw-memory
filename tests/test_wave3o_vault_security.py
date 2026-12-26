"""Wave 3O-1 security regression tests for Vault receipt auth, boundary-safe redaction, and error scrubbing.

Covers:
  1. `/api/vault/grants/receipt` fail-closed paired extension auth (`Origin` + `X-RawMemory-Extension-Token`),
     blocking receipt forgery and `extension_online` spoofing while keeping paired extension calls working.
  2. `blind_http` (`execute_allowlisted_http_request`) overlap-margin redaction BEFORE truncation across both
     custom transports and real socket reads, preventing prefix leaks for raw/URL/Base64/UTF-8/huge secrets
     straddling `cap` and preventing shrink-shift leaks from the lookahead margin.
  3. `blind_exec` (`VaultStore.run_with_injected_secrets`) shared `_expand_redaction_needles` (raw, URL-encoded,
     Base64, URL-safe Base64, unpadded Base64, Basic Auth `secret:` / `:secret` / `user:secret`) plus bounded
     stdout/stderr capture and boundary-safe redaction BEFORE truncation.
  4. `ApiKeyProposalBroker.list_proposals` error scrubbing when `find_api_key_dedup` raises.
"""

from __future__ import annotations

import base64
import http.server
import json
import sys
import threading
from pathlib import Path
from typing import Any
from urllib.parse import quote as url_quote

import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub.store import HubStore
from context_vault.api_key_intake import ApiKeyProposalBroker
from context_vault.crypto import VaultAuthError
from context_vault.http_proxy import (
    _REDACTION_MARKER,
    _expand_redaction_needles,
    execute_allowlisted_http_request,
    redact_and_truncate_bytes,
)
from context_vault.store import DEFAULT_EXEC_MAX_OUTPUT_BYTES, VaultStore


def _synth_secret(*parts: str) -> str:
    """Build synthetic test secrets at runtime so no static secret literals exist in source."""
    return "".join(parts)


def _assert_no_partial_redaction_marker(text: str) -> None:
    """Ensure truncation never leaves a half-cut `***VAULT_REDACTED***` prefix at the trailing edge."""
    if text.endswith(_REDACTION_MARKER):
        return
    for prefix_len in range(len(_REDACTION_MARKER) - 1, 2, -1):
        prefix = _REDACTION_MARKER[:prefix_len]
        assert not text.endswith(prefix), f"Trailing edge cut inside redaction marker: {text[-32:]!r}"


# ---------------------------------------------------------------------------
# 1. `/api/vault/grants/receipt` fail-closed paired extension auth
# ---------------------------------------------------------------------------


def test_w3o_vault_grants_receipt_enforces_paired_extension_auth(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_receipt_auth"
    HubStore(hub_dir)
    pw = _synth_secret("w3o-", "owner-", "passphrase-2026")
    vault = VaultStore(hub_dir / "vault")
    vault.init_vault(pw)
    card_num = _synth_secret("4242", "4242", "4242", "9876")
    rec = vault.put_record(
        pw,
        kind="payment_card",
        subject_id="self",
        label="Corporate Test Card",
        secret_payload={
            "brand": "Visa",
            "cardholder_name": "TEST OWNER",
            "card_number": card_num,
            "expiry_month": "11",
            "expiry_year": "2031",
            "cvv": "731",
        },
        allowed_hosts=["https://checkout.example.com"],
    )

    ext_origin = "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    other_ext_origin = "chrome-extension://bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

    # Phase A: Unpaired Vault -> unauthenticated/unpaired receipt attempts MUST fail closed 403
    app_unpaired = create_workbench_app(hub_dir)
    client_unpaired = TestClient(app_unpaired)
    req_unpaired = client_unpaired.post(
        "/api/vault/requests",
        json={
            "mode": "blind_grant",
            "record_id": rec["id"],
            "fields": ["card_number", "cvv"],
            "target_origin": "https://checkout.example.com/pay",
            "purpose": "Pay invoice",
            "agent_name": "agent-probe",
        },
    ).json()["request"]
    dec_unpaired = client_unpaired.post(
        f"/api/vault/requests/{req_unpaired['id']}/decide",
        json={"approve": True, "passphrase": pw},
    ).json()
    unpaired_grant_id = dec_unpaired["grant_id"]

    receipt_payload = {
        "grant_id": unpaired_grant_id,
        "bound_origin": "https://checkout.example.com",
        "filled_fields": ["card_number"],
        "skipped_fields": ["cvv"],
        "actor": "forged_caller",
    }
    for headers in (
        {},
        {"Origin": "http://127.0.0.1:8765"},
        {"Origin": ext_origin},
    ):
        r = client_unpaired.post("/api/vault/grants/receipt", headers=headers, json=receipt_payload)
        assert r.status_code == 403, f"Expected 403 for unpaired receipt headers={headers!r}, got {r.status_code}"

    # Verify unpaired grant state and extension_online were NOT mutated
    st_unpaired = client_unpaired.get(f"/api/vault/grants/{unpaired_grant_id}/status").json()
    assert st_unpaired["status"] == "issued"
    assert st_unpaired["filled_fields"] == []
    vault_st_unpaired = client_unpaired.get("/api/vault/status").json()["extension_pairing"]
    assert vault_st_unpaired["paired"] is False
    assert vault_st_unpaired["online"] is False
    assert not any(a["action"] == "blind_grant_filled" for a in vault.list_audit_log(limit=50))

    # Pair extension once (persists extension_pairing.json on disk)
    p_start = client_unpaired.post(
        "/api/vault/extension/pair/start",
        headers={"Origin": ext_origin},
        json={"label": "Read for Agent"},
    ).json()
    assert (
        client_unpaired.post(
            "/api/vault/extension/pair/approve",
            json={"pair_id": p_start["pair_id"], "approve": True, "passphrase": pw},
        ).status_code
        == 200
    )
    ext_token = client_unpaired.post(
        "/api/vault/extension/pair/claim",
        headers={"Origin": ext_origin},
        json={"pair_id": p_start["pair_id"]},
    ).json()["extension_token"]
    assert ext_token

    # Phase B: Fresh Workbench instance (simulating restart: paired on disk, extension_online=False)
    app = create_workbench_app(hub_dir)
    client = TestClient(app)
    v_before = client.get("/api/vault/status").json()["extension_pairing"]
    assert v_before["paired"] is True
    assert v_before["online"] is False
    assert v_before["last_seen_ms"] == 0

    req = client.post(
        "/api/vault/requests",
        json={
            "mode": "blind_grant",
            "record_id": rec["id"],
            "fields": ["card_number", "cvv"],
            "target_origin": "https://checkout.example.com/pay",
            "purpose": "Pay invoice after restart",
            "agent_name": "agent-probe",
        },
    ).json()["request"]
    dec = client.post(
        f"/api/vault/requests/{req['id']}/decide",
        json={"approve": True, "passphrase": pw},
    ).json()
    grant_id = dec["grant_id"]
    forged_body = {
        "grant_id": grant_id,
        "bound_origin": "https://checkout.example.com",
        "filled_fields": ["card_number"],
        "skipped_fields": ["cvv"],
        "actor": "forged_local_agent",
    }

    # Every forged combination MUST fail closed with 403 and NEVER spoof extension_online or mutate state
    forged_header_sets = [
        {},  # no origin, no token
        {"Origin": "http://127.0.0.1:8765"},  # loopback origin, no token
        {"Origin": ext_origin},  # paired origin, missing token (the exact #423 bypass!)
        {"Origin": ext_origin, "X-RawMemory-Extension-Token": ""},  # empty token
        {"Origin": ext_origin, "X-RawMemory-Extension-Token": "wrong-token-value"},  # bad token
        {"Origin": other_ext_origin, "X-RawMemory-Extension-Token": ext_token},  # mismatched ext origin
        {"X-RawMemory-Extension-Token": ext_token},  # valid token without ext origin
    ]
    for hdrs in forged_header_sets:
        resp = client.post("/api/vault/grants/receipt", headers=hdrs, json=forged_body)
        assert resp.status_code == 403, f"Expected 403 for forged headers={hdrs!r}, got {resp.status_code}"

    # Verify zero spoofing / zero state or audit mutation
    v_after_forgeries = client.get("/api/vault/status").json()["extension_pairing"]
    assert v_after_forgeries["online"] is False
    assert v_after_forgeries["last_seen_ms"] == 0
    g_after_forgeries = client.get(f"/api/vault/grants/{grant_id}/status").json()
    assert g_after_forgeries["status"] == "issued"
    assert g_after_forgeries["filled_fields"] == []
    assert not any(a["action"] == "blind_grant_filled" for a in vault.list_audit_log(limit=50))

    # Legitimate paired extension receipt (paired Origin + valid X-RawMemory-Extension-Token) succeeds 200
    paired_headers = {"Origin": ext_origin, "X-RawMemory-Extension-Token": ext_token}
    ok_resp = client.post(
        "/api/vault/grants/receipt",
        headers=paired_headers,
        json={
            "grant_id": grant_id,
            "bound_origin": "https://checkout.example.com",
            "filled_fields": ["card_number", "cvv"],
            "skipped_fields": [],
            "actor": "mv3_blind_fill",
        },
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["status"] == "filled"

    v_after_ok = client.get("/api/vault/status").json()["extension_pairing"]
    assert v_after_ok["online"] is True
    assert v_after_ok["last_seen_ms"] > 0
    g_after_ok = client.get(f"/api/vault/grants/{grant_id}/status").json()
    assert g_after_ok["status"] == "filled"
    assert g_after_ok["filled_fields"] == ["card_number", "cvv"]
    assert card_num not in json.dumps(g_after_ok)
    assert any(a["action"] == "blind_grant_filled" for a in vault.list_audit_log(limit=50))


# ---------------------------------------------------------------------------
# 2. `blind_http` truncation-boundary secret redaction (transport + live socket)
# ---------------------------------------------------------------------------


def test_w3o_blind_http_truncation_boundary_redacts_straddling_secrets_zero_prefix_leak(
    tmp_path: Path,
) -> None:
    pw = _synth_secret("w3o-", "http-", "passphrase-2026")
    vault = VaultStore(tmp_path / "vault_http")
    vault.init_vault(pw)

    # Include characters that produce distinct URL-encoded, standard Base64 (+, /, =), and URL-safe Base64 (-, _)
    secret = _synth_secret("rmtok_", "W3O_Boundary+Secret/Val!98765432")
    raw_bytes = secret.encode("utf-8")
    url_enc = url_quote(secret, safe="")
    b64_std = base64.b64encode(raw_bytes).decode("ascii")
    b64_url = base64.urlsafe_b64encode(raw_bytes).decode("ascii")
    b64_unpadded = b64_std.rstrip("=")
    assert url_enc != secret
    assert b64_std != b64_url or b64_std != b64_unpadded

    rec = vault.put_record(
        pw,
        kind="api_key",
        label="Boundary HTTP Key",
        secret_payload={"value": secret},
        allowed_hosts=["https://api.example.com"],
    )

    cap = 1024

    # 2A. Every variant deliberately straddling byte `cap` starting at `cap - 8` MUST leak ZERO prefix!
    for label, variant in (
        ("raw", secret),
        ("url_encoded", url_enc),
        ("b64_std", b64_std),
        ("b64_urlsafe", b64_url),
        ("b64_unpadded", b64_unpadded),
    ):
        payload = (b"A" * (cap - 8)) + variant.encode("utf-8") + (b"Z" * 256)

        def _transport(
            _method: str,
            _url: str,
            _headers: dict[str, str],
            _body: bytes | None,
            _timeout: float,
            _payload: bytes = payload,
        ) -> tuple[int, dict[str, str], bytes]:
            return 200, {"Content-Type": "text/plain"}, _payload

        res = execute_allowlisted_http_request(
            vault,
            pw,
            url="https://api.example.com/v1/echo",
            headers={"Authorization": "Bearer {{K}}"},
            secret_bindings={"K": rec["id"]},
            max_response_bytes=cap,
            transport=_transport,
        )
        body = res["body"]
        assert res["body_truncated"] is True, f"{label}: expected body_truncated=True"
        assert len(body.encode("utf-8")) <= cap, f"{label}: exceeded cap"
        assert variant not in body, f"{label}: full variant leaked"
        assert variant[:8] not in body, f"{label}: 8-char prefix leaked across cap boundary"
        assert variant[:4] not in body, f"{label}: 4-char prefix leaked across cap boundary"
        _assert_no_partial_redaction_marker(body)

    # 2B. Secret straddling `cap` starting at `cap - 24` keeps the full intact redaction marker <= cap
    payload_marker_fits = (b"B" * (cap - 24)) + raw_bytes + (b"Y" * 200)
    res_marker = execute_allowlisted_http_request(
        vault,
        pw,
        url="https://api.example.com/v1/echo",
        headers={"Authorization": "Bearer {{K}}"},
        secret_bindings={"K": rec["id"]},
        max_response_bytes=cap,
        transport=lambda *_a: (200, {"Content-Type": "text/plain"}, payload_marker_fits),
    )
    assert res_marker["body_truncated"] is True
    assert len(res_marker["body"].encode("utf-8")) <= cap
    assert _REDACTION_MARKER in res_marker["body"]
    assert secret[:4] not in res_marker["body"]
    _assert_no_partial_redaction_marker(res_marker["body"])

    # 2C. Real HTTP socket path (`transport=None`) reads `cap + overlap_margin + 1` so boundary secret is caught!
    class _BoundaryHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            data = (b"S" * (cap - 8)) + raw_bytes + (b"T" * 512)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    srv = http.server.HTTPServer(("127.0.0.1", 0), _BoundaryHandler)
    port = srv.server_address[1]
    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()
    try:
        local_rec = vault.put_record(
            pw,
            kind="api_key",
            label="Local Socket Test Key",
            secret_payload={"value": secret},
            allowed_hosts=[f"http://127.0.0.1:{port}"],
        )
        res_sock = execute_allowlisted_http_request(
            vault,
            pw,
            url=f"http://127.0.0.1:{port}/echo",
            headers={"Authorization": "Bearer {{K}}"},
            secret_bindings={"K": local_rec["id"]},
            max_response_bytes=cap,
            allow_insecure_http=True,
            allow_private_network=True,
            transport=None,
        )
        assert res_sock["ok"] is True
        assert res_sock["body_truncated"] is True
        assert len(res_sock["body"].encode("utf-8")) <= cap
        assert secret[:8] not in res_sock["body"]
        assert secret[:4] not in res_sock["body"]
        _assert_no_partial_redaction_marker(res_sock["body"])
    finally:
        srv.shutdown()
        srv.server_close()
        srv_thread.join(timeout=2.0)

    # 2D. Shrink-shift defense: earlier long secrets shrink head by >160 bytes, while another secret starts
    #     near the end of the lookahead margin (clipped by window). ZERO bytes of the margin secret may enter output!
    long_secret = _synth_secret("LONGTOK_", "0123456789" * 9, "_END")  # 102 bytes (shrinks 82 bytes per hit)
    assert len(long_secret) == 102
    needles_long = _expand_redaction_needles({"L": long_secret})
    # Two occurrences inside `[0, cap)` shrink by 164 bytes; third occurrence starts at byte `cap + 120`,
    # where `cap + overlap_margin` cuts it in half!
    shrink_payload = (
        long_secret.encode("utf-8")
        + long_secret.encode("utf-8")
        + (b"M" * (cap - 2 * len(long_secret)))
        + (b"N" * 120)
        + long_secret.encode("utf-8")
    )
    redacted_shrink, trunc_shrink = redact_and_truncate_bytes(shrink_payload, cap=cap, needles=needles_long)
    assert trunc_shrink is True
    assert len(redacted_shrink.encode("utf-8")) <= cap
    assert redacted_shrink.count(_REDACTION_MARKER) == 2
    assert long_secret[:8] not in redacted_shrink
    assert "N" not in redacted_shrink  # nothing from past byte `cap` leaked back into output
    _assert_no_partial_redaction_marker(redacted_shrink)

    # 2E. Multi-byte UTF-8 secret straddling byte `cap` and ultra-long (>4096 bytes) secret straddling `cap`
    utf8_secret = _synth_secret("秘钥令牌_", "测试边界值_987654")
    utf8_payload = (b"u" * (cap - 5)) + utf8_secret.encode("utf-8") + (b"v" * 128)
    redacted_utf8, trunc_utf8 = redact_and_truncate_bytes(
        utf8_payload,
        cap=cap,
        needles=_expand_redaction_needles({"U": utf8_secret}),
    )
    assert trunc_utf8 is True
    assert len(redacted_utf8.encode("utf-8")) <= cap
    assert "\ufffd" not in redacted_utf8
    assert utf8_secret[:3] not in redacted_utf8

    huge_secret = _synth_secret("HUGESEC_", "abcdefghij" * 500)  # 5008 bytes > 4096 overlap cap
    huge_payload = (b"h" * (cap - 8)) + huge_secret.encode("utf-8") + (b"z" * 128)
    redacted_huge, trunc_huge = redact_and_truncate_bytes(
        huge_payload,
        cap=cap,
        needles=_expand_redaction_needles({"H": huge_secret}),
    )
    assert trunc_huge is True
    assert len(redacted_huge.encode("utf-8")) <= cap
    assert huge_secret[:8] not in redacted_huge
    _assert_no_partial_redaction_marker(redacted_huge)

    # 2F. >4096B multi-byte UTF-8 secret (3-byte CJK & 4-byte emoji) straddling `cap` across all shifts 1..19,
    #     both with trailing bytes (> window_limit) and clipped cleanly at exact `window_limit` (cap + 4096)
    huge_utf8 = _synth_secret("秘钥", "边界测试") * 250  # 4500 UTF-8 bytes > 4096
    assert len(huge_utf8.encode("utf-8")) == 4500
    huge_utf8_bytes = huge_utf8.encode("utf-8")
    huge_utf8_needles = _expand_redaction_needles({"U": huge_utf8})
    for shift in range(1, 20):
        full_payload = (b"X" * (cap - shift)) + huge_utf8_bytes + (b"Y" * 100)
        for sample in (full_payload, full_payload[: cap + 4096]):
            red_u, tr_u = redact_and_truncate_bytes(sample, cap=cap, needles=huge_utf8_needles)
            assert tr_u is True, f"shift={shift}: expected truncated"
            assert len(red_u.encode("utf-8")) <= cap, f"shift={shift}: exceeded cap"
            assert "\ufffd" not in red_u, f"shift={shift}: corrupted utf-8"
            assert "秘" not in red_u and "钥" not in red_u, f"shift={shift}: leaked CJK prefix {red_u[-24:]!r}"
            _assert_no_partial_redaction_marker(red_u)

    huge_emoji = _synth_secret("🔐", "🗝", "🔒", "🔑") * 260  # 4160 UTF-8 bytes (4-byte codepoints)
    assert len(huge_emoji.encode("utf-8")) == 4160
    huge_emoji_bytes = huge_emoji.encode("utf-8")
    huge_emoji_needles = _expand_redaction_needles({"E": huge_emoji})
    for shift in range(1, 17):
        epayload = (b"E" * (cap - shift)) + huge_emoji_bytes + (b"F" * 64)
        red_e, tr_e = redact_and_truncate_bytes(epayload, cap=cap, needles=huge_emoji_needles)
        assert tr_e is True
        assert len(red_e.encode("utf-8")) <= cap
        assert "\ufffd" not in red_e
        assert "🔐" not in red_e and "🗝" not in red_e, f"emoji shift={shift}: leaked prefix"
        _assert_no_partial_redaction_marker(red_e)

    # 2G. 4093..4096B edge secrets (where trimming 1..3 trailing UTF-8 bytes at window_limit could clip end)
    for pad_ascii in (0, 1, 2, 3):
        edge_utf8 = ("A" * pad_ascii) + ("秘" * 1364) + "Z"  # 4093..4096 UTF-8 bytes
        assert 4093 <= len(edge_utf8.encode("utf-8")) <= 4096
        edge_bytes = edge_utf8.encode("utf-8")
        edge_needles = _expand_redaction_needles({"G": edge_utf8})
        for shift in range(1, 10):
            # Follow directly with a 3-byte char so byte `cap + 4096` lands mid-codepoint
            ep = (b"W" * (cap - shift)) + edge_bytes + ("中" * 40).encode("utf-8")
            red_g, tr_g = redact_and_truncate_bytes(ep, cap=cap, needles=edge_needles)
            assert tr_g is True
            assert len(red_g.encode("utf-8")) <= cap
            assert "\ufffd" not in red_g
            assert "秘" not in red_g, f"edge_len={len(edge_bytes)} shift={shift}: leaked prefix"
            _assert_no_partial_redaction_marker(red_g)


# ---------------------------------------------------------------------------
# 3. `blind_exec` Base64/URL/Basic-Auth redaction & bounded output at boundary
# ---------------------------------------------------------------------------


def test_w3o_blind_exec_redacts_encoded_variants_and_bounds_output_at_boundary(tmp_path: Path) -> None:
    pw = _synth_secret("w3o-", "exec-", "passphrase-2026")
    vault = VaultStore(tmp_path / "vault_exec")
    vault.init_vault(pw)

    secret = _synth_secret("exectok_", "W3O+Slash/Bang!2026?Key")
    raw_bytes = secret.encode("utf-8")
    url_enc = url_quote(secret, safe="")
    b64_std = base64.b64encode(raw_bytes).decode("ascii")
    b64_url = base64.urlsafe_b64encode(raw_bytes).decode("ascii")
    b64_unpadded = b64_std.rstrip("=")
    b64_basic_user = base64.b64encode(raw_bytes + b":").decode("ascii")
    b64_basic_pass = base64.b64encode(b":" + raw_bytes).decode("ascii")
    b64_basic_named = base64.b64encode(b"devuser:" + raw_bytes).decode("ascii")

    rec = vault.put_record(
        pw,
        kind="api_key",
        label="Exec Test Key",
        secret_payload={"value": secret},
        allowed_commands=[Path(sys.executable).name],
    )

    # 3A. Echo raw + URL-encoded + standard/URL-safe/unpadded Base64 + curl-style Basic auth to BOTH stdout & stderr
    echo_script = (
        "import base64, os, sys; from urllib.parse import quote; "
        "s = os.environ['W3O_SECRET']; b = s.encode('utf-8'); "
        "lines = [\n"
        "  'RAW=' + s,\n"
        "  'URL=' + quote(s, safe=''),\n"
        "  'B64=' + base64.b64encode(b).decode('ascii'),\n"
        "  'B64U=' + base64.urlsafe_b64encode(b).decode('ascii'),\n"
        "  'B64NP=' + base64.b64encode(b).decode('ascii').rstrip('='),\n"
        "  'BASIC1=Authorization: Basic ' + base64.b64encode(b + b':').decode('ascii'),\n"
        "  'BASIC2=Authorization: Basic ' + base64.b64encode(b':' + b).decode('ascii'),\n"
        "  'BASIC3=Authorization: Basic ' + base64.b64encode(b'devuser:' + b).decode('ascii'),\n"
        "  'DONE_OK',\n"
        "]; "
        "txt = '\\n'.join(lines) + '\\n'; "
        "sys.stdout.write(txt); sys.stderr.write(txt)"
    )
    res_variants = vault.run_with_injected_secrets(
        pw,
        env_bindings={"W3O_SECRET": rec["id"]},
        command=[sys.executable, "-c", echo_script],
    )
    assert res_variants["returncode"] == 0
    assert res_variants["truncated"] is False
    assert res_variants["stdout_truncated"] is False
    assert res_variants["stderr_truncated"] is False
    for stream_name in ("stdout", "stderr"):
        out = res_variants[stream_name]
        assert "DONE_OK" in out
        assert _REDACTION_MARKER in out
        for leaked in (
            secret,
            url_enc,
            b64_std,
            b64_url,
            b64_unpadded,
            b64_basic_user,
            b64_basic_pass,
            b64_basic_named,
        ):
            assert leaked not in out, f"{stream_name} leaked variant {leaked!r}"

    # 3B. Huge stdout & stderr are bounded to default cap (64 KiB) with truncated indicators
    huge_script = (
        "import sys; "
        "sys.stdout.write('O' * (256 * 1024)); "
        "sys.stderr.write('E' * (256 * 1024))"
    )
    res_huge = vault.run_with_injected_secrets(
        pw,
        env_bindings={"W3O_SECRET": rec["id"]},
        command=[sys.executable, "-c", huge_script],
    )
    assert res_huge["returncode"] == 0
    assert res_huge["truncated"] is True
    assert res_huge["stdout_truncated"] is True
    assert res_huge["stderr_truncated"] is True
    assert len(res_huge["stdout"].encode("utf-8")) <= DEFAULT_EXEC_MAX_OUTPUT_BYTES
    assert len(res_huge["stderr"].encode("utf-8")) <= DEFAULT_EXEC_MAX_OUTPUT_BYTES

    # 3C. Secret straddling `max_output_bytes` boundary (starting at `cap - 8`) on BOTH stdout (raw) and stderr (b64)
    cap = 1024
    boundary_script = (
        "import base64, os, sys; "
        "s = os.environ['W3O_SECRET']; "
        "b64 = base64.b64encode(s.encode('utf-8')).decode('ascii'); "
        f"cap = {cap}; "
        "sys.stdout.write('P' * (cap - 8) + s + 'Q' * 512); "
        "sys.stderr.write('R' * (cap - 8) + b64 + 'S' * 512)"
    )
    res_bound = vault.run_with_injected_secrets(
        pw,
        env_bindings={"W3O_SECRET": rec["id"]},
        command=[sys.executable, "-c", boundary_script],
        max_output_bytes=cap,
    )
    assert res_bound["returncode"] == 0
    assert res_bound["truncated"] is True
    assert res_bound["stdout_truncated"] is True
    assert res_bound["stderr_truncated"] is True
    assert len(res_bound["stdout"].encode("utf-8")) <= cap
    assert len(res_bound["stderr"].encode("utf-8")) <= cap
    assert secret[:8] not in res_bound["stdout"]
    assert secret[:4] not in res_bound["stdout"]
    assert b64_std[:8] not in res_bound["stderr"]
    assert b64_std[:6] not in res_bound["stderr"]
    _assert_no_partial_redaction_marker(res_bound["stdout"])
    _assert_no_partial_redaction_marker(res_bound["stderr"])


# ---------------------------------------------------------------------------
# 4. `ApiKeyProposalBroker.list_proposals` error scrubbing
# ---------------------------------------------------------------------------


def test_w3o_api_key_intake_list_proposals_scrubs_secrets_on_dedup_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pw = _synth_secret("w3o-", "intake-", "passphrase-2026")
    vault = VaultStore(tmp_path / "vault_intake")
    vault.init_vault(pw)
    master_key = vault.unlock_key(pw)

    broker = ApiKeyProposalBroker(vault, schedule_expiry_timers=False)
    sec_1 = _synth_secret("sk-ant-", "api03-W3OListDedupCrashSecret0123456")
    sec_2 = _synth_secret("sk-proj-", "W3OSecondPendingSecret9876543210abcd")
    b64_1 = base64.b64encode(sec_1.encode("utf-8")).decode("ascii")

    # Stage both proposals while Vault is locked (`master_key=None`) so `fingerprint_checked=False`
    p1 = broker.propose(secret=sec_1, source_url="https://console.anthropic.com/settings/keys")
    p2 = broker.propose(secret=sec_2, source_url="https://platform.openai.com/api-keys")
    assert p1["ok"] is True and p2["ok"] is True
    assert broker.has_unchecked_proposals() is True

    orig_dedup = vault.find_api_key_dedup

    # Verify RuntimeError, ValueError, KeyError, VaultAuthError, and PermissionError ALL scrub raw & encoded secrets
    for exc_cls, expected_cls in (
        (RuntimeError, RuntimeError),
        (ValueError, ValueError),
        (KeyError, KeyError),
        (VaultAuthError, VaultAuthError),
        (PermissionError, PermissionError),
    ):

        def _boom_dedup(*_args: Any, _cls: type[Exception] = exc_cls, **_kwargs: Any) -> Any:
            raise _cls(f"dedup failed raw={sec_1} b64={b64_1} other={sec_2}")

        monkeypatch.setattr(vault, "find_api_key_dedup", _boom_dedup)
        with pytest.raises(expected_cls) as exc_info:
            broker.list_proposals(master_key=master_key)
        msg = str(exc_info.value)
        assert sec_1 not in msg, f"{exc_cls.__name__} leaked sec_1"
        assert b64_1 not in msg, f"{exc_cls.__name__} leaked b64_1"
        assert sec_2 not in msg, f"{exc_cls.__name__} leaked sec_2"
        assert _REDACTION_MARKER in msg
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__suppress_context__ is True

    # Restoring normal dedup allows list_proposals to complete cleanly with masked previews only
    monkeypatch.setattr(vault, "find_api_key_dedup", orig_dedup)
    listed = broker.list_proposals(master_key=master_key)
    assert len(listed) == 2
    dumped = json.dumps(listed, ensure_ascii=False)
    assert sec_1 not in dumped
    assert sec_2 not in dumped
    assert broker.has_unchecked_proposals() is False
