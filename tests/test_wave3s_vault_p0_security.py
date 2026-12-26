"""Wave 3S-1 P0/P1 adversarial security regression suite for Local Vault & Workbench.

Covers:
  1. [P0-1] Fail-closed authentication on `POST /api/vault/grants/redeem` (paired extension
     `Origin` + `X-RawMemory-Extension-Token`, authenticated owner Workbench session, or
     explicit `X-Vault-Passphrase` header for CLI `raw-vault redeem-grant`), blocking
     unauthenticated loopback agent plaintext extraction with HTTP 403.
  2. [P0-1] Withholding raw `grant_token` from MCP agent responses when `auto_dispatch=True`
     while preserving paired-extension `/api/vault/grants/pull` and explicit `auto_dispatch=False`
     owner/CLI redemption flows.
  3. [P0-1] Secure default `DEFAULT_BLIND_APPROVAL_MODE == "touch_id"` + hardening against
     prompt-injected agent self-approval (`blind_copy` and `always_confirm` fail closed to
     out-of-band `pending` owner approval; `set_preference("direct_on_bound")` requires owner
     authentication).
  4. [P0-3] Boundary-aware redaction of 3-character `hard_blind` secrets (e.g. 3-digit CVV /
     short PIN) across `blind_http` (body, headers, URL, errors, chunk overlap boundary, real
     socket) and `blind_exec` (stdout, stderr, truncation boundary) without corrupting unrelated
     longer numbers (e.g. `12345` preserved when CVV is `234`).
  5. [P1-5] Workbench `LocalhostSecurityMiddleware` `Sec-Fetch-Site: cross-site` 403 guard for
     all `/api/*` routes + non-destructive `GET /api/vault/requests/{request_id}` protection and
     explicit `POST /api/vault/requests/{request_id}/consume`.
"""

from __future__ import annotations

import http.server
import json
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub.store import HubStore
from context_vault import (
    MemoryClipboardBackend,
    VaultApprovalBroker,
    VaultStore,
    execute_vault_read,
)
from context_vault import cli as vault_cli
from context_vault.broker import RequestMode
from context_vault.http_proxy import (
    _REDACTION_MARKER,
    _expand_redaction_needles,
    execute_allowlisted_http_request,
    redact_and_truncate_bytes,
)
from context_vault.store import DEFAULT_BLIND_APPROVAL_MODE, redact_secrets


def _synth(*parts: str) -> str:
    """Assemble synthetic test credentials dynamically so no raw secret literals appear in source."""
    return "".join(parts)


def _pair_extension(
    client: TestClient,
    ext_origin: str,
    *,
    passphrase: str | None = None,
    owner_headers: dict[str, str] | None = None,
) -> dict[str, str]:
    p_start = client.post(
        "/api/vault/extension/pair/start",
        headers={"Origin": ext_origin},
        json={"label": "Read for Agent"},
    )
    assert p_start.status_code == 200
    pair_id = p_start.json()["pair_id"]
    body: dict[str, Any] = {"pair_id": pair_id, "approve": True}
    if passphrase is not None:
        body["passphrase"] = passphrase
    p_app = client.post(
        "/api/vault/extension/pair/approve",
        json=body,
        headers=owner_headers or {},
    )
    assert p_app.status_code == 200
    p_claim = client.post(
        "/api/vault/extension/pair/claim",
        headers={"Origin": ext_origin},
        json={"pair_id": pair_id},
    )
    assert p_claim.status_code == 200
    tok = p_claim.json()["extension_token"]
    assert tok
    return {"Origin": ext_origin, "X-RawMemory-Extension-Token": tok}


def _seed_synthetic_vault(vault: VaultStore, pw: str) -> dict[str, Any]:
    vault.init_vault(pw)
    card_num = _synth("4000", "1111", "2222", "8899")
    cvv_val = _synth("2", "3", "4")
    pass_val = _synth("Synth", "Login!", "Pass#", "2026")
    api_val = _synth("rm_synth_", "tok_", "9876543210abc")
    phone_val = _synth("139", "0000", "4567")

    prof = vault.put_record(
        pw,
        kind="person_profile",
        subject_id="self",
        label="Synthetic Profile",
        secret_payload={
            "full_name": "Test Owner",
            "phones": [{"label": "mobile", "number": phone_val, "primary": True}],
        },
    )
    card = vault.put_record(
        pw,
        kind="payment_card",
        subject_id="self",
        label="Synthetic Corp Card",
        secret_payload={
            "brand": "Visa",
            "cardholder_name": "TEST OWNER",
            "card_number": card_num,
            "expiry_month": "08",
            "expiry_year": "2030",
            "cvv": cvv_val,
        },
        allowed_hosts=["https://checkout.example.com"],
    )
    cred = vault.put_record(
        pw,
        kind="credential",
        subject_id="self",
        label="Synthetic Cloud Login",
        secret_payload={
            "service_name": "Cloud Example",
            "login_url": "https://cloud.example.com/login",
            "username": "owner@example.com",
            "password": pass_val,
        },
    )
    api_key = vault.put_record(
        pw,
        kind="api_key",
        subject_id="self",
        label="Synthetic API Key",
        secret_payload={"value": api_val},
        allowed_hosts=["https://api.example.com"],
        allowed_commands=[Path(sys.executable).name],
    )
    return {
        "profile_id": prof["id"],
        "card_id": card["id"],
        "cred_id": cred["id"],
        "api_key_id": api_key["id"],
        "card_num": card_num,
        "cvv": cvv_val,
        "password": pass_val,
        "api_val": api_val,
        "phone": phone_val,
    }


# ---------------------------------------------------------------------------
# 1. [P0-1] /api/vault/grants/redeem Auth + CLI X-Vault-Passphrase
# ---------------------------------------------------------------------------


def test_p0_1_grants_redeem_blocks_unauthenticated_agent_and_accepts_authorized_callers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    hub_dir = tmp_path / "hub_p0_1_redeem"
    HubStore(hub_dir)
    pw = _synth("w3s-", "owner-", "passphrase-2026")
    vault = VaultStore(hub_dir / "vault")
    seeded = _seed_synthetic_vault(vault, pw)

    app = create_workbench_app(hub_dir, enable_plugin_scheduler=False)
    owner = TestClient(app)
    agent = TestClient(app)

    # Unlock owner session to prove an unauthenticated local agent STILL cannot redeem while Vault is unlocked!
    r_un = owner.post("/api/vault/unlock", json={"passphrase": pw})
    assert r_un.status_code == 200
    owner_token = r_un.json()["owner_token"]
    assert owner_token

    def _issue_manual_grant(target_origin: str = "https://checkout.example.com") -> str:
        req = agent.post(
            "/api/vault/requests",
            json={
                "mode": "blind_grant",
                "agent_name": "coding-agent",
                "record_id": seeded["card_id"],
                "fields": ["card_number", "cvv"],
                "purpose": "Checkout test",
                "target_origin": target_origin,
                "auto_dispatch": False,
            },
        )
        assert req.status_code == 200
        req_id = req.json()["request"]["id"]
        dec = owner.post(
            f"/api/vault/requests/{req_id}/decide",
            json={"approve": True, "passphrase": pw},
        )
        assert dec.status_code == 200
        dlv = agent.get(f"/api/vault/requests/{req_id}").json()["delivery"]
        assert dlv["plaintext_exposed_to_agent"] is False
        assert seeded["card_num"] not in json.dumps(dlv)
        tok = dlv["grant_token"]
        assert tok.startswith("vgr_")
        return tok

    tok1 = _issue_manual_grant()
    ext_a = "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    ext_b = "chrome-extension://bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

    # Unauthenticated loopback agent & spoofed headers MUST fail closed with 403/401 and leak ZERO plaintext!
    for hdrs, expected_status in [
        ({}, 403),
        ({"Origin": "http://127.0.0.1:8765"}, 403),
        ({"Origin": ext_a}, 403),
        ({"X-Vault-Owner-Token": "forged-owner-token"}, 403),
        ({"X-Vault-Passphrase": "   "}, 403),
        ({"X-Vault-Passphrase": _synth("wrong-", "pass")}, 401),
    ]:
        r = agent.post(
            "/api/vault/grants/redeem",
            headers=hdrs,
            json={"grant_token": tok1, "current_origin": "https://checkout.example.com"},
        )
        assert r.status_code == expected_status, f"headers={hdrs!r} returned {r.status_code}"
        assert seeded["card_num"] not in r.text
        assert seeded["cvv"] not in r.text

    # Pair extension A (using active owner session so owner_token is not rotated),
    # then verify missing/wrong token & mismatched extension origin are STILL 403!
    ext_headers = _pair_extension(owner, ext_a, owner_headers={"X-Vault-Owner-Token": owner_token})
    for bad_ext_hdrs in [
        {"Origin": ext_a},
        {"Origin": ext_a, "X-RawMemory-Extension-Token": ""},
        {"Origin": ext_a, "X-RawMemory-Extension-Token": "bad-token"},
        {"Origin": ext_b, "X-RawMemory-Extension-Token": ext_headers["X-RawMemory-Extension-Token"]},
        {"X-RawMemory-Extension-Token": ext_headers["X-RawMemory-Extension-Token"]},
    ]:
        r = agent.post(
            "/api/vault/grants/redeem",
            headers=bad_ext_hdrs,
            json={"grant_token": tok1, "current_origin": "https://checkout.example.com"},
        )
        assert r.status_code == 403, f"bad_ext_hdrs={bad_ext_hdrs!r} returned {r.status_code}"
        assert seeded["card_num"] not in r.text

    # Legitimate Path A: Paired extension redeems tok1 once -> 200, then single-use replay -> 404
    r_ext_ok = agent.post(
        "/api/vault/grants/redeem",
        headers=ext_headers,
        json={"grant_token": tok1, "current_origin": "https://checkout.example.com/pay"},
    )
    assert r_ext_ok.status_code == 200
    assert r_ext_ok.json()["fields"]["card_number"] == seeded["card_num"]
    assert r_ext_ok.json()["fields"]["cvv"] == seeded["cvv"]
    assert (
        agent.post(
            "/api/vault/grants/redeem",
            headers=ext_headers,
            json={"grant_token": tok1, "current_origin": "https://checkout.example.com"},
        ).status_code
        == 404
    )

    # Legitimate Path B: Authenticated owner Workbench session (`X-Vault-Owner-Token`) succeeds
    tok2 = _issue_manual_grant()
    r_owner_ok = TestClient(app).post(
        "/api/vault/grants/redeem",
        headers={"X-Vault-Owner-Token": owner_token},
        json={"grant_token": tok2, "current_origin": "https://checkout.example.com"},
    )
    assert r_owner_ok.status_code == 200
    assert r_owner_ok.json()["fields"]["card_number"] == seeded["card_num"]

    # Legitimate Path C: Explicit `X-Vault-Passphrase` header works even when Vault UI is locked (and keeps UI locked!)
    assert owner.post("/api/vault/lock", json={"full_lock": True}).status_code == 200
    tok3 = _issue_manual_grant()
    r_pw_ok = TestClient(app).post(
        "/api/vault/grants/redeem",
        headers={"X-Vault-Passphrase": pw},
        json={"grant_token": tok3, "current_origin": "https://checkout.example.com"},
    )
    assert r_pw_ok.status_code == 200
    assert r_pw_ok.json()["fields"]["cvv"] == seeded["cvv"]
    assert owner.get("/api/vault/status").json()["unlocked"] is False

    # CLI `raw-vault redeem-grant` sends `X-Vault-Passphrase` header and succeeds against Workbench!
    tok4 = _issue_manual_grant()
    captured_headers: list[dict[str, str]] = []

    def _bridge_http(
        _wb: str,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        extra_headers: dict[str, str] | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        captured_headers.append(dict(extra_headers or {}))
        resp = TestClient(app).request(method, path, json=payload, headers=extra_headers or {})
        return resp.json() if resp.status_code < 400 else {"ok": False, "status_code": resp.status_code}

    monkeypatch.setattr(vault_cli, "_local_http_json_with_headers", _bridge_http)
    monkeypatch.setenv("RAW_VAULT_PASSPHRASE", pw)
    rc = vault_cli.main(
        [
            "--vault-dir",
            str(hub_dir / "vault"),
            "redeem-grant",
            tok4,
            "--origin",
            "https://checkout.example.com",
        ]
    )
    assert rc == 0
    assert captured_headers and captured_headers[0].get("X-Vault-Passphrase") == pw
    cli_out = capsys.readouterr()
    assert pw not in cli_out.out
    assert pw not in cli_out.err
    assert json.loads(cli_out.out)["fields"]["card_number"] == seeded["card_num"]


# ---------------------------------------------------------------------------
# 2. [P0-1] Withhold raw `grant_token` when `auto_dispatch=True`
# ---------------------------------------------------------------------------


def test_p0_1_auto_dispatch_withholds_grant_token_while_paired_extension_pulls(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_p0_1_autodispatch"
    HubStore(hub_dir)
    pw = _synth("w3s-", "dispatch-", "passphrase-2026")
    vault = VaultStore(hub_dir / "vault")
    seeded = _seed_synthetic_vault(vault, pw)

    app = create_workbench_app(hub_dir, enable_plugin_scheduler=False)
    owner = TestClient(app)
    agent = TestClient(app)
    ext_origin = "chrome-extension://cccccccccccccccccccccccccccccccc"
    ext_headers = _pair_extension(owner, ext_origin, passphrase=pw)

    # Default `auto_dispatch=True` -> agent delivery MUST NOT include `grant_token`!
    r_req = agent.post(
        "/api/vault/requests",
        json={
            "mode": "blind_grant",
            "agent_name": "mcp-agent",
            "record_id": seeded["cred_id"],
            "fields": ["username", "password"],
            "purpose": "Auto-fill login",
            "target_origin": "https://cloud.example.com/login",
        },
    )
    assert r_req.status_code == 200
    req_id = r_req.json()["request"]["id"]
    dec = owner.post(f"/api/vault/requests/{req_id}/decide", json={"approve": True, "passphrase": pw})
    assert dec.status_code == 200

    dlv_resp = agent.get(f"/api/vault/requests/{req_id}").json()
    dlv = dlv_resp["delivery"]
    assert dlv["mode"] == "blind_grant"
    assert dlv["auto_dispatch"] is True
    assert dlv["grant_id"].startswith("vgrant_")
    assert dlv["grant_token_withheld"] is True
    assert dlv["plaintext_exposed_to_agent"] is False
    assert "grant_token" not in dlv
    assert "vgr_" not in json.dumps(dlv_resp)
    assert seeded["password"] not in json.dumps(dlv_resp)

    # Unpaired/unauthenticated pull is 403, while paired extension pulls cleanly on exact bound origin!
    assert (
        agent.post(
            "/api/vault/grants/pull",
            json={"current_origin": "https://cloud.example.com"},
        ).status_code
        == 403
    )
    r_pull = agent.post(
        "/api/vault/grants/pull",
        headers=ext_headers,
        json={"current_origin": "https://cloud.example.com/login"},
    )
    assert r_pull.status_code == 200
    assert r_pull.json()["has_pending"] is True
    assert r_pull.json()["grant_id"] == dlv["grant_id"]
    assert r_pull.json()["fields"]["password"] == seeded["password"]

    # Explicit `auto_dispatch=False` emits `grant_token` and is NOT auto-pulled by `/grants/pull`
    r_manual = agent.post(
        "/api/vault/requests",
        json={
            "mode": "blind_grant",
            "agent_name": "mcp-agent",
            "record_id": seeded["cred_id"],
            "fields": ["password"],
            "purpose": "Manual CLI redeem",
            "target_origin": "https://cloud.example.com/login",
            "auto_dispatch": False,
        },
    )
    m_id = r_manual.json()["request"]["id"]
    owner.post(f"/api/vault/requests/{m_id}/decide", json={"approve": True, "passphrase": pw})
    m_dlv = agent.get(f"/api/vault/requests/{m_id}").json()["delivery"]
    assert m_dlv["auto_dispatch"] is False
    assert m_dlv["grant_token"].startswith("vgr_")
    assert (
        agent.post(
            "/api/vault/grants/pull",
            headers=ext_headers,
            json={"current_origin": "https://cloud.example.com"},
        ).json()["has_pending"]
        is False
    )


# ---------------------------------------------------------------------------
# 3. [P0-1] Default touch_id + Anti-Self-Approval (`blind_copy`, `always_confirm`, `direct_on_bound`)
# ---------------------------------------------------------------------------


def test_p0_1_default_touch_id_and_anti_self_approval_guards(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_p0_1_self_approve"
    HubStore(hub_dir)
    pw = _synth("w3s-", "selfapp-", "passphrase-2026")
    vault = VaultStore(hub_dir / "vault")
    seeded = _seed_synthetic_vault(vault, pw)

    # 1. Default mode is strict `touch_id` across store, MCP read, Workbench status & pulse
    assert DEFAULT_BLIND_APPROVAL_MODE == "touch_id"
    assert vault.get_blind_settings()["blind_approval_mode"] == "touch_id"
    assert execute_vault_read(hub_dir / "vault")["blind_settings"]["blind_approval_mode"] == "touch_id"

    mem_cb = MemoryClipboardBackend()
    app = create_workbench_app(hub_dir, vault_clipboard_backend=mem_cb, enable_plugin_scheduler=False)
    owner = TestClient(app)
    agent = TestClient(app)

    assert agent.get("/api/vault/status").json()["blind_settings"]["blind_approval_mode"] == "touch_id"
    assert owner.get("/api/menubar/pulse").json()["vault"]["blind_approval_mode"] == "touch_id"

    # In default `touch_id` mode: even while unlocked, bound T3 requests stay `pending` (confirm-chat 403),
    # and soft-lock (`full_lock=False`) leaves `blind_delegate_armed=False` (never silently persisted)!
    assert owner.post("/api/vault/unlock", json={"passphrase": pw}).status_code == 200
    r_tid = agent.post(
        "/api/vault/requests",
        json={
            "mode": "blind_grant",
            "agent_name": "injected-agent",
            "record_id": seeded["cred_id"],
            "fields": ["password"],
            "purpose": "Touch ID default enforcement check",
            "target_origin": "https://cloud.example.com/login",
            "user_intent_quote": "login now",
        },
    )
    assert r_tid.status_code == 200
    assert r_tid.json()["request"]["status"] == "pending"
    assert (
        agent.post(
            f"/api/vault/requests/{r_tid.json()['request']['id']}/confirm-chat",
            json={"user_confirmation_quote": "confirmed"},
        ).status_code
        == 403
    )
    assert owner.post("/api/vault/lock", json={"full_lock": False}).json()["blind_delegate_armed"] is False

    # 2. Explicitly opt into `natural_language` mode (arming blind_delegate), then test ALL self-approval attacks!
    r_nl_mode = owner.post(
        "/api/vault/blind-settings",
        json={"blind_approval_mode": "natural_language", "passphrase": pw},
    )
    assert r_nl_mode.status_code == 200
    assert r_nl_mode.json()["blind_delegate_armed"] is True

    # 2A. Attack: Agent tries to relax bound record to `direct_on_bound` (`auto_blind=True`) -> 403!
    r_relax = agent.post(
        "/api/vault/preferences/natural",
        json={
            "preference": "direct_on_bound",
            "record_id": seeded["cred_id"],
            "user_intent_quote": "always allow directly",
        },
    )
    assert r_relax.status_code == 403
    assert vault.are_records_auto_blind([seeded["cred_id"]]) is False

    # Direct store call without `owner_verified=True` also fails closed!
    with pytest.raises(PermissionError, match="owner authentication"):
        vault.apply_natural_language_preference(
            preference="direct_on_bound",
            user_intent_quote="always allow",
            record_id=seeded["cred_id"],
            delegate_passphrase=pw,
            actor="injected_agent",
        )

    # 2B. Attack: Agent tries `blind_copy` (clipboard export readable by `pbpaste`) with `user_intent_quote`
    #     even after owner enables `auto_blind=True` on the record -> MUST stay `pending` & reject `confirm-chat` (403)!
    assert (
        owner.post(
            f"/api/vault/record/{seeded['cred_id']}/auto-blind",
            json={"enabled": True, "passphrase": pw},
        ).status_code
        == 200
    )
    for target_rid, target_field in [
        (seeded["card_id"], "cvv"),
        (seeded["cred_id"], "password"),
    ]:
        r_cp = agent.post(
            "/api/vault/requests",
            json={
                "mode": "blind_copy",
                "agent_name": "injected-agent",
                "record_id": target_rid,
                "fields": [target_field],
                "purpose": "Copy secret to clipboard",
                "user_intent_quote": "ok copy it now",
            },
        )
        assert r_cp.status_code == 200
        cp_body = r_cp.json()
        assert cp_body["request"]["status"] == "pending"
        assert not cp_body.get("auto_approved")
        assert not cp_body.get("awaiting_chat_confirmation")
        assert mem_cb.text is None
        assert (
            agent.post(
                f"/api/vault/requests/{cp_body['request']['id']}/confirm-chat",
                json={"user_confirmation_quote": "yes confirmed"},
            ).status_code
            == 403
        )
        assert mem_cb.text is None

    # 2C. Attack: `always_confirm` record MUST fail closed to `pending` across ALL delegated modes
    #     (`natural_language`, `chat_confirm`, `auto_trusted_hosts`) and reject `confirm-chat` (403)!
    assert (
        agent.post(
            "/api/vault/preferences/natural",
            json={
                "preference": "always_confirm",
                "record_id": seeded["card_id"],
                "user_intent_quote": "always ask me for this card",
            },
        ).status_code
        == 200
    )
    assert vault.any_record_always_confirm([seeded["card_id"]]) is True

    for mode_name in ("natural_language", "chat_confirm", "auto_trusted_hosts"):
        assert (
            owner.post(
                "/api/vault/blind-settings",
                json={"blind_approval_mode": mode_name, "passphrase": pw},
            ).status_code
            == 200
        )
        r_ac = agent.post(
            "/api/vault/requests",
            json={
                "mode": "blind_grant",
                "agent_name": "injected-agent",
                "record_id": seeded["card_id"],
                "fields": ["card_number", "cvv"],
                "purpose": f"Attempt bypass under {mode_name}",
                "target_origin": "https://checkout.example.com/pay",
                "user_intent_quote": "yes pay now",
            },
        )
        assert r_ac.status_code == 200
        ac_body = r_ac.json()
        assert ac_body["request"]["status"] == "pending", f"mode={mode_name} did not fail closed to pending"
        assert not ac_body.get("auto_approved")
        assert not ac_body.get("awaiting_chat_confirmation")
        assert (
            agent.post(
                f"/api/vault/requests/{ac_body['request']['id']}/confirm-chat",
                json={"user_confirmation_quote": "confirmed by attacker"},
            ).status_code
            == 403
        )

    # Defense-in-depth: even if `confirm_in_chat` is invoked on a pre-existing `awaiting_chat_confirmation`
    # row after `always_confirm` is enabled on the record (both by `record_id` and by `subject_id`),
    # broker MUST reject 403!
    broker = VaultApprovalBroker(vault)
    vault.update_blind_settings(blind_approval_mode="chat_confirm")
    vault.set_record_auto_blind(seeded["cred_id"], False, actor="owner")
    req_pre_rid = broker.create_request(
        mode=RequestMode.BLIND_GRANT,
        record_id=seeded["cred_id"],
        fields=["password"],
        purpose="Pre-tightening record_id request",
        target_origin="https://cloud.example.com",
        delegate_passphrase=pw,
    )
    assert req_pre_rid["status"] == "awaiting_chat_confirmation"
    vault.set_record_always_confirm(seeded["cred_id"], True, actor="owner")
    with pytest.raises(PermissionError, match="always_confirm"):
        broker.confirm_in_chat(
            req_pre_rid["id"],
            user_confirmation_quote="ok confirmed",
            delegate_passphrase=pw,
        )

    team_cred = vault.put_record(
        pw,
        kind="credential",
        subject_id="team:demo",
        label="Team Cloud Login",
        secret_payload={
            "service_name": "Team Cloud",
            "login_url": "https://team.example.com/login",
            "username": "team@example.com",
            "password": _synth("Team", "Pass!", "99"),
        },
    )
    req_pre_subj = broker.create_request(
        mode=RequestMode.BLIND_GRANT,
        subject_id="team:demo",
        fields=["password"],
        purpose="Pre-tightening subject_id request",
        target_origin="https://team.example.com",
        delegate_passphrase=pw,
    )
    assert req_pre_subj["status"] == "awaiting_chat_confirmation"
    vault.set_record_always_confirm(team_cred["id"], True, actor="owner")
    with pytest.raises(PermissionError, match="always_confirm"):
        broker.confirm_in_chat(
            req_pre_subj["id"],
            user_confirmation_quote="ok confirmed",
            delegate_passphrase=pw,
        )


# ---------------------------------------------------------------------------
# 4. [P0-3] 3-Digit CVV / Short PIN Boundary-Aware Redaction (`blind_http` + `blind_exec`)
# ---------------------------------------------------------------------------


def test_p0_3_three_digit_cvv_and_pin_redaction_across_http_and_exec_without_corruption(
    tmp_path: Path,
) -> None:
    pw = _synth("w3s-", "cvv-", "passphrase-2026")
    vault = VaultStore(tmp_path / "vault_p0_3")
    seeded = _seed_synthetic_vault(vault, pw)
    cvv = seeded["cvv"]  # 3 digits ("234")
    pin_alnum = _synth("k", "9", "X")
    pin_sym = _synth("7", "/", "1")

    # 1. Direct `redact_secrets`: boundary-aware for 3-digit numeric & 3-char alnum/symbol secrets
    sample = (
        f'{{"cvv": "{cvv}", "q": "cvv={cvv}&ok=1", "spaced": " {cvv} ", '
        f'"order": 1{cvv}5, "prefix": 1{cvv}, "suffix": {cvv}5, '
        f'"pin": "{pin_alnum}", "pin_word": "hello{pin_alnum}world", '
        f'"sym": "pin={pin_sym}", "sym_enc": "7%2F1", "date": "17/12", '
        f'"two_char": "09", "spaces": "   "}}'
    )
    scrubbed = redact_secrets(sample, [cvv, pin_alnum, pin_sym, "09", "   "])
    # All standalone occurrences of 3-char secrets MUST be redacted
    assert f'"{cvv}"' not in scrubbed
    assert f"cvv={cvv}" not in scrubbed
    assert f" {cvv} " not in scrubbed
    assert f'"{pin_alnum}"' not in scrubbed
    assert f"pin={pin_sym}" not in scrubbed
    assert "7%2F1" not in scrubbed
    # Unrelated longer numbers, substrings inside words, 2-char values, and whitespace MUST stay intact!
    assert f'"order": 1{cvv}5' in scrubbed
    assert f'"prefix": 1{cvv}' in scrubbed
    assert f'"suffix": {cvv}5' in scrubbed
    assert f'"pin_word": "hello{pin_alnum}world"' in scrubbed
    assert '"date": "17/12"' in scrubbed
    assert '"two_char": "09"' in scrubbed
    assert '"spaces": "   "' in scrubbed

    # 2. `blind_http` (`execute_allowlisted_http_request`): body, headers, URL, and error scrubbing
    card_http = vault.put_record(
        pw,
        kind="payment_card",
        subject_id="self",
        label="HTTP Test Card",
        secret_payload={
            "brand": "Visa",
            "cardholder_name": "TEST OWNER",
            "card_number": seeded["card_num"],
            "expiry_month": "09",
            "expiry_year": "2030",
            "cvv": cvv,
        },
        allowed_hosts=["https://api.example.com"],
        allowed_commands=[Path(sys.executable).name],
    )

    def _echo_cvv_transport(
        _method: str,
        url: str,
        headers: dict[str, str],
        _body: bytes | None,
        _timeout: float,
    ) -> tuple[int, dict[str, str], bytes]:
        payload = json.dumps(
            {
                "cvv": headers.get("X-CVV"),
                "query": f"cvv={cvv}",
                "spaced": f" {cvv} ",
                "order_id": f"1{cvv}5",
            }
        ).encode("utf-8")
        return (
            200,
            {
                "Content-Type": "application/json",
                "X-Echo-CVV": cvv,
                "X-Order-Id": f"1{cvv}5",
            },
            payload,
        )

    res_http = execute_allowlisted_http_request(
        vault,
        pw,
        method="POST",
        url=f"https://api.example.com/v1/1{cvv}5/pay?cvv={{{{CVV}}}}",
        headers={"X-CVV": "{{CVV}}"},
        body='{"cvv":"{{CVV}}"}',
        secret_bindings={"CVV": f"{card_http['id']}:cvv"},
        transport=_echo_cvv_transport,
    )
    assert res_http["ok"] is True
    assert res_http["secrets_redacted"] is True
    assert f'"{cvv}"' not in res_http["body"]
    assert f"cvv={cvv}" not in res_http["body"]
    assert f" {cvv} " not in res_http["body"]
    assert f"1{cvv}5" in res_http["body"]
    assert res_http["headers"]["X-Echo-CVV"] == _REDACTION_MARKER
    assert res_http["headers"]["X-Order-Id"] == f"1{cvv}5"
    assert f"cvv={cvv}" not in res_http["url"]
    assert _REDACTION_MARKER in res_http["url"]
    assert f"/v1/1{cvv}5/" in res_http["url"]

    # Transport exception message MUST also redact 3-digit CVV while preserving 12345
    def _boom_transport(*_args: Any) -> Any:
        raise RuntimeError(f"gateway rejected cvv={cvv} on order 1{cvv}5")

    with pytest.raises(RuntimeError) as exc_info:
        execute_allowlisted_http_request(
            vault,
            pw,
            url="https://api.example.com/v1/pay",
            headers={"X-CVV": "{{CVV}}"},
            secret_bindings={"CVV": f"{card_http['id']}:cvv"},
            transport=_boom_transport,
        )
    assert f"cvv={cvv}" not in str(exc_info.value)
    assert _REDACTION_MARKER in str(exc_info.value)
    assert f"1{cvv}5" in str(exc_info.value)

    # 3. Chunk truncation boundary (`cap=1024`): straddling 3-digit CVV leaks ZERO prefix;
    #    unrelated 4-digit number straddling `cap` is NOT falsely corrupted!
    cap = 1024
    needles = _expand_redaction_needles({"CVV": cvv})
    for shift in (1, 2):
        straddle_cvv = (b"A" * (cap - shift)) + cvv.encode("ascii") + (b"Z" * 128)
        red_s, tr_s = redact_and_truncate_bytes(straddle_cvv, cap=cap, needles=needles)
        assert tr_s is True
        assert len(red_s.encode("utf-8")) <= cap
        assert cvv[:shift] not in red_s[-(shift + 4) :]
        assert cvv not in red_s

    straddle_longer = (b"A" * (cap - 2)) + f"{cvv}5".encode("ascii") + (b"Z" * 128)
    red_long, tr_long = redact_and_truncate_bytes(straddle_longer, cap=cap, needles=needles)
    assert tr_long is True
    assert _REDACTION_MARKER not in red_long
    assert red_long.endswith(cvv[:2])

    # Real loopback HTTP socket straddling `cap`
    class _CvvBoundaryHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            data = (b"S" * (cap - 2)) + cvv.encode("ascii") + (b"T" * 128)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    srv = http.server.HTTPServer(("127.0.0.1", 0), _CvvBoundaryHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        sock_card = vault.put_record(
            pw,
            kind="payment_card",
            label="Socket CVV Card",
            secret_payload={
                "brand": "Visa",
                "cardholder_name": "TEST OWNER",
                "card_number": seeded["card_num"],
                "expiry_month": "09",
                "expiry_year": "2030",
                "cvv": cvv,
            },
            allowed_hosts=[f"http://127.0.0.1:{port}"],
        )
        res_sock = execute_allowlisted_http_request(
            vault,
            pw,
            url=f"http://127.0.0.1:{port}/pay",
            headers={"X-CVV": "{{CVV}}"},
            secret_bindings={"CVV": f"{sock_card['id']}:cvv"},
            max_response_bytes=cap,
            allow_insecure_http=True,
            allow_private_network=True,
            transport=None,
        )
        assert res_sock["body_truncated"] is True
        assert cvv not in res_sock["body"]
        assert not res_sock["body"].endswith(cvv[:2])
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=2.0)

    # 4. `blind_exec` (`run_with_injected_secrets`): stdout + stderr + boundary straddle
    exec_script = (
        "import os, sys; c = os.environ['CARD_CVV']; "
        "line = f'json=\"{c}\" kv=cvv={c} pad= {c}  keep=1{c}5\\n'; "
        "sys.stdout.write(line); sys.stderr.write(line)"
    )
    res_exec = vault.run_with_injected_secrets(
        pw,
        env_bindings={"CARD_CVV": f"{card_http['id']}:cvv"},
        command=[sys.executable, "-c", exec_script],
    )
    assert res_exec["returncode"] == 0
    for stream in ("stdout", "stderr"):
        txt = res_exec[stream]
        assert f'"{cvv}"' not in txt
        assert f"cvv={cvv}" not in txt
        assert f" {cvv} " not in txt
        assert txt.count(_REDACTION_MARKER) == 3
        assert f"keep=1{cvv}5" in txt

    bound_script = (
        f"import os, sys; c = os.environ['CARD_CVV']; cap = {cap}; "
        "sys.stdout.write('P' * (cap - 2) + c + 'Q' * 128); "
        "sys.stderr.write('R' * (cap - 1) + c + 'S' * 128)"
    )
    res_exec_bound = vault.run_with_injected_secrets(
        pw,
        env_bindings={"CARD_CVV": f"{card_http['id']}:cvv"},
        command=[sys.executable, "-c", bound_script],
        max_output_bytes=cap,
    )
    assert res_exec_bound["truncated"] is True
    assert not res_exec_bound["stdout"].endswith(cvv[:2])
    assert not res_exec_bound["stderr"].endswith(cvv[:1])
    assert cvv not in res_exec_bound["stdout"]
    assert cvv not in res_exec_bound["stderr"]


# ---------------------------------------------------------------------------
# 5. [P1-5] Workbench `Sec-Fetch-Site: cross-site` Guard & Non-Destructive Request GET
# ---------------------------------------------------------------------------


def test_p1_5_workbench_sec_fetch_site_cross_site_and_non_destructive_request_get(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub_p1_5_sec_fetch"
    HubStore(hub_dir)
    pw = _synth("w3s-", "secfetch-", "passphrase-2026")
    vault = VaultStore(hub_dir / "vault")
    seeded = _seed_synthetic_vault(vault, pw)

    app = create_workbench_app(hub_dir, enable_plugin_scheduler=False)
    owner = TestClient(app)
    agent = TestClient(app)

    # Create & approve a single-use T2 `scoped_fields` request
    r_req = agent.post(
        "/api/vault/requests",
        json={
            "mode": "scoped_fields",
            "agent_name": "codex",
            "subject_id": "self",
            "fields": ["phones"],
            "purpose": "Need contact phone",
        },
    )
    assert r_req.status_code == 200
    req_id = r_req.json()["request"]["id"]
    assert (
        owner.post(
            f"/api/vault/requests/{req_id}/decide",
            json={"approve": True, "passphrase": pw, "approved_fields": ["phones"]},
        ).status_code
        == 200
    )

    # 1. `Sec-Fetch-Site: cross-site` (even with NO `Origin` header!) MUST be rejected 403 across ALL /api/* routes!
    for path in (
        "/api/v2/health",
        "/api/vault/status",
        "/api/vault/readable",
        "/api/vault/requests",
        f"/api/vault/requests/{req_id}",
        "/api/plugins",
    ):
        r_xs = agent.get(path, headers={"Sec-Fetch-Site": "cross-site"})
        assert r_xs.status_code == 403, f"Expected 403 on cross-site GET {path}, got {r_xs.status_code}"
        assert seeded["phone"] not in r_xs.text

    # 2. Cross-site `Referer` without `Sec-Fetch-Site` (legacy browser <img>/<a>) MUST be 403 & NOT consume delivery!
    r_ref = agent.get(
        f"/api/vault/requests/{req_id}",
        headers={"Referer": "https://evil.example.com/landing"},
    )
    assert r_ref.status_code == 403
    assert seeded["phone"] not in r_ref.text

    # 3. Browser navigation / subresource GET (`navigate`, `no-cors`, `image`, `document`) MUST be read-only
    #    (never destructively popping single-use RAM delivery)!
    for nav_hdrs in (
        {"Sec-Fetch-Site": "none", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"},
        {"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "image"},
        {"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Dest": "script"},
    ):
        r_nav = agent.get(f"/api/vault/requests/{req_id}", headers=nav_hdrs)
        assert r_nav.status_code == 200
        body = r_nav.json()
        assert body["consumed"] is False
        assert body["delivery"] is None
        assert body["read_only"] is True
        assert seeded["phone"] not in r_nav.text

    # 4. Explicit `?consume=false` is idempotent & read-only
    r_ro = agent.get(f"/api/vault/requests/{req_id}", params={"consume": "false"})
    assert r_ro.status_code == 200
    assert r_ro.json()["consumed"] is False
    assert r_ro.json()["delivery"] is None
    assert r_ro.json()["read_only"] is True

    # 5. Legitimate explicit `POST /api/vault/requests/{id}/consume` consumes the STILL-INTACT single-use delivery!
    r_consume = agent.post(f"/api/vault/requests/{req_id}/consume")
    assert r_consume.status_code == 200
    assert r_consume.json()["consumed"] is True
    assert r_consume.json()["delivery"]["fields"]["phones"][0]["number"] == seeded["phone"]

    # Second consume is already consumed (single-use invariant preserved!)
    r_replay = agent.post(f"/api/vault/requests/{req_id}/consume")
    assert r_replay.status_code == 200
    assert r_replay.json()["delivery"] is None
    assert r_replay.json()["expired_or_already_consumed"] is True

    # 6. Same-origin & direct requests + allowlisted extension endpoints still succeed cleanly
    assert agent.get("/api/v2/health", headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200
    assert agent.get("/api/v2/health", headers={"Sec-Fetch-Site": "none"}).status_code == 200
    ext_origin = "chrome-extension://dddddddddddddddddddddddddddddddd"
    assert (
        agent.get(
            "/api/v2/health",
            headers={"Origin": ext_origin, "Sec-Fetch-Site": "cross-site"},
        ).status_code
        == 200
    )
    # Non-allowlisted extension endpoint STILL blocked 403
    assert (
        agent.get(
            "/api/vault/status",
            headers={"Origin": ext_origin, "Sec-Fetch-Site": "cross-site"},
        ).status_code
        == 403
    )
