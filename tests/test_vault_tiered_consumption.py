"""End-to-end tests for Local 3-Tier Vault Consumption (T1 Agent-Readable, T2 Approval, T3 Blind Exec & Origin-Bound Blind Grants)."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub.mcp_server import build_mcp_server
from context_hub.store import HubStore
from context_vault import VaultAuthError, VaultStore, build_vault_mcp_server
from context_vault.store import redact_secrets


def _seed_tiered_vault(vault: VaultStore, pw: str) -> dict[str, str]:
    vault.init_vault(pw)
    prof = vault.put_record(
        pw,
        kind="person_profile",
        subject_id="self",
        label="本人基础资料",
        secret_payload={
            "full_name": "示例用户",
            "legal_name_en": "Sample User",
            "birth_date": "1993-04-15",
            "phones": [{"label": "主力", "number": "13800138999", "country_code": "+86", "primary": True}],
            "emails": [{"label": "工作", "address": "sample@example.com", "primary": True}],
            "addresses": [
                {
                    "label": "账单地址",
                    "full_address": "深圳市南山区科技园示例路 100 号",
                    "country": "CN",
                    "city": "Shenzhen",
                    "postal_code": "518057",
                    "primary": True,
                }
            ],
            "bank_accounts": [
                {
                    "label": "收款主账户",
                    "bank_name": "Example Bank",
                    "account_name": "Sample User",
                    "account_number": "6222020000123456789",
                }
            ],
        },
    )
    id_doc = vault.put_record(
        pw,
        kind="identity_doc",
        subject_id="self",
        label="本人身份证",
        secret_payload={
            "doc_type": "cn_id_card",
            "holder_name": "示例用户",
            "doc_number": "44030119930415123X",
            "address": "深圳市福田区户籍路 1 号",
        },
    )
    card = vault.put_record(
        pw,
        kind="payment_card",
        subject_id="self",
        label="海外商务卡",
        secret_payload={
            "brand": "Visa",
            "cardholder_name": "SAMPLE USER",
            "card_number": "4242424242429876",
            "expiry_month": "09",
            "expiry_year": "2029",
            "cvv": "731",
            "billing_address": "100 Example Rd, Shenzhen 518057",
        },
    )
    cred = vault.put_record(
        pw,
        kind="credential",
        subject_id="self",
        label="测试站点登录",
        secret_payload={
            "service_name": "Example Cloud",
            "login_url": "https://cloud.example.com/login",
            "username": "sample@example.com",
            "password": "UltraSecretPassword!2026",
            "totp_secret": "JBSWY3DPEHPK3PXP",
        },
    )
    api_key = vault.put_record(
        pw,
        kind="api_key",
        subject_id="self",
        label="Python Test Key",
        secret_payload={"value": "sk-test-BLIND_EXEC_ONLY_999999"},
        allowed_commands=[Path(sys.executable).name],
    )
    return {
        "profile": prof["id"],
        "id_doc": id_doc["id"],
        "card": card["id"],
        "cred": cred["id"],
        "api_key": api_key["id"],
    }


def test_t1_agent_readable_projection_policy_and_hard_blind_invariants(tmp_path: Path) -> None:
    pw = "local-master-passphrase-v05"
    vault = VaultStore(tmp_path / "vault")
    ids = _seed_tiered_vault(vault, pw)

    # 1. Default policy: standard personal info (name, phone, email, address, birthday) works WITHOUT passphrase,
    #    while privacy/financial identifiers (ID doc_number, bank_accounts) & secrets stay strictly hidden!
    res = vault.read_agent_readable(subject_id="self")
    assert res["initialized"] is True
    assert res["needs_projection_sync"] is False
    rf = res["readable_fields"]
    assert rf["full_name"] == "示例用户"
    assert rf["legal_name_en"] == "Sample User"
    assert rf["birth_date"] == "1993-04-15"
    assert rf["phones"][0]["number"] == "13800138999"
    assert rf["addresses"][0]["postal_code"] == "518057"
    assert rf["emails"][0]["address"] == "sample@example.com"

    # Privacy & secret plaintext MUST NOT appear in direct-read output OR raw SQLite bytes!
    # Strip millisecond timestamps and random ULIDs before substring checks so 3-digit CVV ("731")
    # cannot randomly collide with epoch ms or generated record IDs.
    import re

    dumped = re.sub(r'"(?:updated_at|created_at|ts_ms)":\s*\d+', '"ts":0', json.dumps(res, ensure_ascii=False))
    dumped = re.sub(r'"record_id":\s*"vault_[0-9A-Z]+"', '"record_id":"vault_ID"', dumped)
    raw_db_bytes = vault.db_path.read_bytes()
    for forbidden in (
        "44030119930415123X",
        "6222020000123456789",
        "4242424242429876",
        "731",
        "UltraSecretPassword!2026",
        "JBSWY3DPEHPK3PXP",
        "sk-test-BLIND_EXEC_ONLY_999999",
    ):
        assert forbidden not in dumped
        if len(forbidden) > 3:
            assert forbidden.encode("utf-8") not in raw_db_bytes
    assert b'"cvv"' not in raw_db_bytes

    # Catalog still advertises non-secret field keys & safe hints (e.g. last4)
    card_cat = next(c for c in res["catalog"] if c["record_id"] == ids["card"])
    card_num_meta = next(f for f in card_cat["fields"] if f["field_key"] == "card_number")
    assert card_num_meta["tier"] == "blind_only"
    assert card_num_meta["hard_blind"] is True
    assert "9876" in card_num_meta["hint"]

    # 2. Hard-blind fields can NEVER be promoted to agent_readable
    with pytest.raises(ValueError):
        vault.set_global_field_tier("card_number", "agent_readable", passphrase=pw)
    with pytest.raises(ValueError):
        vault.set_global_field_tier("cvv", "agent_readable", passphrase=pw)
    with pytest.raises(ValueError):
        vault.set_global_field_tier("password", "agent_readable", passphrase=pw)
    with pytest.raises(ValueError):
        vault.set_record_field_tier(ids["card"], "card_number", "agent_readable", passphrase=pw)

    # 3. Promoting privacy field `bank_accounts` -> agent_readable requires passphrase; once promoted it is readable
    with pytest.raises(VaultAuthError):
        vault.set_global_field_tier("bank_accounts", "agent_readable", passphrase=None)
    vault.set_global_field_tier("bank_accounts", "agent_readable", passphrase=pw)
    res_promoted = vault.read_agent_readable(subject_id="self")
    assert res_promoted["readable_fields"]["bank_accounts"][0]["account_number"] == "6222020000123456789"

    # 4. Tightening personal field `phones` -> approval_required works WITHOUT passphrase and purges projection!
    vault.set_record_field_tier(ids["profile"], "phones", "approval_required", passphrase=None)
    res_tight = vault.read_agent_readable(subject_id="self")
    assert "phones" not in res_tight["readable_fields"]
    assert "13800138999" not in json.dumps(res_tight, ensure_ascii=False)


def test_workbench_approval_broker_anti_self_approval_and_origin_bound_blind_grants(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_v05"
    HubStore(hub_dir)
    pw = "owner-vault-secret-2026"
    vault = VaultStore(hub_dir / "vault")
    ids = _seed_tiered_vault(vault, pw)

    app = create_workbench_app(hub_dir)
    owner_client = TestClient(app)
    agent_client = TestClient(app)  # Separate client with NO owner cookie or token!

    # 1. Even while Vault is LOCKED, `/api/vault/readable` returns personal info (name, phone, address),
    #    while privacy identifiers (`doc_number`, `bank_accounts`) stay hidden!
    r_t1 = agent_client.get("/api/vault/readable", params={"subject": "self"})
    assert r_t1.status_code == 200
    assert r_t1.json()["readable_fields"]["legal_name_en"] == "Sample User"
    assert r_t1.json()["readable_fields"]["phones"][0]["number"] == "13800138999"
    assert "44030119930415123X" not in r_t1.text
    assert "6222020000123456789" not in r_t1.text

    # 2. T3 `blind_only` fields are HARD-BLOCKED from `scoped_fields` plaintext request!
    r_bad_t3 = agent_client.post(
        "/api/vault/requests",
        json={
            "mode": "scoped_fields",
            "agent_name": "rogue-agent",
            "record_id": ids["card"],
            "fields": ["card_number", "cvv"],
            "purpose": "Try to read raw card",
        },
    )
    assert r_bad_t3.status_code == 403
    assert "blind_only" in r_bad_t3.json()["detail"]

    # 3. T2 `scoped_fields` request -> unauthenticated Agent CANNOT self-approve (403)!
    r_req = agent_client.post(
        "/api/vault/requests",
        json={
            "mode": "scoped_fields",
            "agent_name": "codex",
            "subject_id": "self",
            "fields": ["phones", "doc_number"],
            "purpose": "Fill billing phone on Vercel checkout",
            "target_origin": "https://vercel.com/billing",
        },
    )
    assert r_req.status_code == 200
    req_id = r_req.json()["request"]["id"]
    assert r_req.json()["request"]["target_origin"] == "https://vercel.com"

    # Unlock Vault on owner_client, then test that agent_client STILL cannot self-approve!
    r_un = owner_client.post("/api/vault/unlock", json={"passphrase": pw})
    assert r_un.status_code == 200
    owner_tok = r_un.json()["owner_token"]
    assert owner_tok
    # `/api/vault/status` MUST NOT leak owner_token
    assert "owner_token" not in agent_client.get("/api/vault/status").json()

    r_self_approve = agent_client.post(
        f"/api/vault/requests/{req_id}/decide",
        json={"approve": True, "approved_fields": ["phones", "doc_number"]},
    )
    assert r_self_approve.status_code == 403

    # Owner approves ONLY `phones` (unchecking `doc_number`!)
    r_ok_dec = owner_client.post(
        f"/api/vault/requests/{req_id}/decide",
        headers={"X-Vault-Owner-Token": owner_tok},
        json={"approve": True, "approved_fields": ["phones"]},
    )
    assert r_ok_dec.status_code == 200
    assert r_ok_dec.json()["request"]["status"] == "approved"

    # Agent fetches single-use delivery: receives ONLY `phones`, NEVER `doc_number`
    r_del = agent_client.get(f"/api/vault/requests/{req_id}")
    assert r_del.status_code == 200
    assert r_del.json()["consumed"] is True
    delivery = r_del.json()["delivery"]
    assert delivery["fields"]["phones"][0]["number"] == "13800138999"
    assert "doc_number" not in delivery["fields"]

    # Second fetch is already consumed (single-use!)
    r_del2 = agent_client.get(f"/api/vault/requests/{req_id}")
    assert r_del2.json()["delivery"] is None
    assert r_del2.json()["expired_or_already_consumed"] is True

    # 4. T3 `blind_grant` for Payment Card: Agent gets ONLY opaque grant metadata, NEVER card number or CVV!
    #    Use auto_dispatch=False here to test explicit token-redemption & phishing-burn contracts.
    r_bg = agent_client.post(
        "/api/vault/requests",
        json={
            "mode": "blind_grant",
            "agent_name": "antigravity",
            "record_id": ids["card"],
            "fields": ["cardholder_name", "card_number", "expiry_month", "expiry_year", "cvv"],
            "purpose": "Blind-fill checkout payment card",
            "target_origin": "https://vercel.com/team/billing",
            "auto_dispatch": False,
        },
    )
    assert r_bg.status_code == 200
    bg_req_id = r_bg.json()["request"]["id"]

    # Owner approves using passphrase (simulating native macOS Touch ID Keychain approval)
    r_bg_app = agent_client.post(
        f"/api/vault/requests/{bg_req_id}/decide",
        json={"approve": True, "passphrase": pw, "decider": "native_macos_owner"},
    )
    assert r_bg_app.status_code == 200
    grant_id = r_bg_app.json()["grant_id"]

    # Agent receives opaque grant_token ONLY (zero card digits or CVV!)
    r_bg_del = agent_client.get(f"/api/vault/requests/{bg_req_id}")
    bg_delivery = r_bg_del.json()["delivery"]
    assert bg_delivery["plaintext_exposed_to_agent"] is False
    assert bg_delivery["bound_origin"] == "https://vercel.com"
    grant_token = bg_delivery["grant_token"]
    assert grant_token.startswith("vgr_")
    assert "fields" not in bg_delivery
    assert "4242424242429876" not in json.dumps(bg_delivery)
    bg_non_ephemeral = {
        k: v
        for k, v in bg_delivery.items()
        if k not in {"expires_at", "created_at", "grant_token", "grant_id", "content_id"}
    }
    assert "731" not in json.dumps(bg_non_ephemeral)

    # Owner-only concealed peek works with passphrase (rejected without owner auth)
    assert agent_client.post(f"/api/vault/grants/{grant_id}/owner-peek", json={}).status_code == 403
    r_peek = owner_client.post(f"/api/vault/grants/{grant_id}/owner-peek", json={"passphrase": pw})
    assert r_peek.status_code == 200
    assert r_peek.json()["fields"]["card_number"] == "4242424242429876"

    # Unauthenticated agent & unpaired extension MUST be rejected (403) on /api/vault/grants/redeem
    ext_origin = "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    assert (
        agent_client.post(
            "/api/vault/grants/redeem",
            json={"grant_token": grant_token, "current_origin": "https://vercel.com"},
        ).status_code
        == 403
    )
    assert (
        agent_client.post(
            "/api/vault/grants/redeem",
            headers={"Origin": ext_origin},
            json={"grant_token": grant_token, "current_origin": "https://vercel.com"},
        ).status_code
        == 403
    )

    # Pair MV3 browser extension once so paired-extension redeem & phishing defense are verified end-to-end
    p_start = agent_client.post(
        "/api/vault/extension/pair/start",
        headers={"Origin": ext_origin},
        json={"label": "Read for Agent"},
    ).json()
    assert (
        owner_client.post(
            "/api/vault/extension/pair/approve",
            json={"pair_id": p_start["pair_id"], "approve": True, "passphrase": pw},
        ).status_code
        == 200
    )
    ext_tok = agent_client.post(
        "/api/vault/extension/pair/claim",
        headers={"Origin": ext_origin},
        json={"pair_id": p_start["pair_id"]},
    ).json()["extension_token"]
    ext_headers = {"Origin": ext_origin, "X-RawMemory-Extension-Token": ext_tok}

    # Phishing Defense: wrong origin is BLOCKED (403) AND permanently revokes the grant!
    r_phish = agent_client.post(
        "/api/vault/grants/redeem",
        headers=ext_headers,
        json={"grant_token": grant_token, "current_origin": "https://evil-vercel.com"},
    )
    assert r_phish.status_code == 403
    # Subsequent redeem on legitimate origin MUST fail because the grant was burned!
    r_burned = agent_client.post(
        "/api/vault/grants/redeem",
        headers=ext_headers,
        json={"grant_token": grant_token, "current_origin": "https://vercel.com"},
    )
    assert r_burned.status_code == 404

    # Fresh blind_grant redeemed on exact bound origin from paired MV3 extension succeeds ONCE, then replays 404!
    r_bg2 = agent_client.post(
        "/api/vault/requests",
        json={
            "mode": "blind_grant",
            "agent_name": "antigravity",
            "record_id": ids["cred"],
            "fields": ["username", "password"],
            "purpose": "Blind-fill login",
            "target_origin": "https://cloud.example.com",
            "auto_dispatch": False,
        },
    )
    bg2_id = r_bg2.json()["request"]["id"]
    owner_client.post(f"/api/vault/requests/{bg2_id}/decide", json={"approve": True, "passphrase": pw})
    tok2 = agent_client.get(f"/api/vault/requests/{bg2_id}").json()["delivery"]["grant_token"]

    r_red = agent_client.post(
        "/api/vault/grants/redeem",
        headers=ext_headers,
        json={"grant_token": tok2, "current_origin": "https://cloud.example.com/signin"},
    )
    assert r_red.status_code == 200
    assert r_red.json()["fields"]["password"] == "UltraSecretPassword!2026"
    # Single-use replay rejected
    assert (
        agent_client.post(
            "/api/vault/grants/redeem",
            headers=ext_headers,
            json={"grant_token": tok2, "current_origin": "https://cloud.example.com"},
        ).status_code
        == 404
    )
    # Extension origin is STILL blocked from `/api/vault/status` and `/api/vault/readable`!
    assert agent_client.get("/api/vault/status", headers={"Origin": ext_origin}).status_code == 403
    assert agent_client.get("/api/vault/readable", headers={"Origin": ext_origin}).status_code == 403

    # 5. T3 `blind_exec` injects secret into subprocess env and redacts stdout before returning to Agent!
    r_ex = agent_client.post(
        "/api/vault/requests",
        json={
            "mode": "blind_exec",
            "agent_name": "claude_code",
            "purpose": "Run key length smoke test",
            "env_bindings": {"MY_SECRET": ids["api_key"]},
            "command": [sys.executable, "-c", "import os; v=os.environ['MY_SECRET']; print('OK', len(v), v)"],
        },
    )
    assert r_ex.status_code == 200
    ex_id = r_ex.json()["request"]["id"]
    assert owner_client.post(f"/api/vault/requests/{ex_id}/decide", json={"approve": True, "passphrase": pw}).status_code == 200
    ex_del = agent_client.get(f"/api/vault/requests/{ex_id}").json()["delivery"]
    assert ex_del["returncode"] == 0
    assert "***VAULT_REDACTED***" in ex_del["stdout"]
    assert "sk-test-BLIND_EXEC_ONLY_999999" not in ex_del["stdout"]

    # 6. Locking Vault immediately wipes any unredeemed active blind grants
    r_bg3 = agent_client.post(
        "/api/vault/requests",
        json={
            "mode": "blind_grant",
            "record_id": ids["card"],
            "fields": ["card_number"],
            "purpose": "Lock wipe test",
            "target_origin": "https://vercel.com",
            "auto_dispatch": False,
        },
    )
    bg3_id = r_bg3.json()["request"]["id"]
    owner_client.post(f"/api/vault/requests/{bg3_id}/decide", json={"approve": True, "passphrase": pw})
    tok3 = agent_client.get(f"/api/vault/requests/{bg3_id}").json()["delivery"]["grant_token"]
    r_lock = owner_client.post("/api/vault/lock")
    assert r_lock.status_code == 200
    assert r_lock.json()["revoked"]["cleared_grants"] >= 1
    assert (
        agent_client.post(
            "/api/vault/grants/redeem",
            headers=ext_headers,
            json={"grant_token": tok3, "current_origin": "https://vercel.com"},
        ).status_code
        == 404
    )

    # 7. Blocking wait_seconds wakes immediately when owner approves in another thread
    def _delayed_approve(target_req_id: str) -> None:
        time.sleep(0.15)
        owner_client.post(
            f"/api/vault/requests/{target_req_id}/decide",
            json={"approve": True, "passphrase": pw, "approved_fields": ["phones"]},
        )

    r_wait_create = agent_client.post(
        "/api/vault/requests",
        json={
            "mode": "scoped_fields",
            "subject_id": "self",
            "fields": ["phones"],
            "purpose": "Blocking wake test",
        },
    )
    w_id = r_wait_create.json()["request"]["id"]
    t = threading.Thread(target=_delayed_approve, args=(w_id,), daemon=True)
    t.start()
    t0 = time.monotonic()
    r_waited = agent_client.get(f"/api/vault/requests/{w_id}", params={"wait_seconds": 5})
    elapsed = time.monotonic() - t0
    t.join(timeout=2.0)
    assert r_waited.status_code == 200
    assert r_waited.json()["consumed"] is True
    assert r_waited.json()["delivery"]["fields"]["phones"][0]["number"] == "13800138999"
    assert elapsed < 3.0

    # 8. MenuBar pulse includes vault pending & lock summary
    pulse = owner_client.get("/api/menubar/pulse").json()
    assert "vault" in pulse
    assert pulse["vault"]["initialized"] is True


def test_unified_and_standalone_vault_mcp_tools(tmp_path: Path) -> None:
    hub = HubStore(tmp_path)
    pw = "mcp-vault-passphrase"
    vault = VaultStore(tmp_path / "vault")
    _seed_tiered_vault(vault, pw)

    hub_mcp = build_mcp_server(hub, profile="compact")
    vault_mcp = build_vault_mcp_server(tmp_path / "vault")

    async def _run():
        # Unified Raw Memory MCP reads T1 directly even when Vault is locked & Workbench offline
        _, res = await hub_mcp.call_tool("vault_read", {"subject": "self"})
        assert res["readable_fields"]["full_name"] == "示例用户"
        assert res["readable_fields"]["addresses"][0]["postal_code"] == "518057"
        assert "4242424242429876" not in json.dumps(res, ensure_ascii=False)

        # Standalone raw-vault MCP exposes the exact same 2 tools
        v_tools = {t.name for t in await vault_mcp.list_tools()}
        assert v_tools == {"vault_read", "vault_request"}
        _, v_res = await vault_mcp.call_tool("vault_read", {"subject": "self"})
        assert v_res["readable_fields"]["legal_name_en"] == "Sample User"
        assert v_res["blind_settings"]["blind_approval_mode"] == "touch_id"

    asyncio.run(_run())


def test_redact_secrets_card_formats_and_url_encoding() -> None:
    raw = (
        "plain=4242424242429876 "
        "spaced=4242 4242 4242 9876 "
        "dashed=4242-4242-4242-9876 "
        "enc=UltraSecret%212026 "
        "short=731"
    )
    redacted = redact_secrets(raw, ["4242424242429876", "UltraSecret!2026"])
    assert "4242424242429876" not in redacted
    assert "4242 4242 4242 9876" not in redacted
    assert "4242-4242-4242-9876" not in redacted
    assert "UltraSecret%212026" not in redacted
    assert redacted.count("***VAULT_REDACTED***") == 4


def test_locked_blind_delegate_chat_confirm_and_auto_trusted_hosts(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_v051"
    HubStore(hub_dir)
    pw = "owner-vault-v051-secret"
    vault = VaultStore(hub_dir / "vault")
    ids = _seed_tiered_vault(vault, pw)

    app = create_workbench_app(hub_dir)
    owner = TestClient(app)
    agent = TestClient(app)

    # 1. Arm blind_delegate WITHOUT unlocking plaintext UI (`unlock_ui=False`)
    r_arm = owner.post("/api/vault/blind-delegate/arm", json={"passphrase": pw, "unlock_ui": False})
    assert r_arm.status_code == 200
    assert r_arm.json()["blind_delegate_armed"] is True
    assert r_arm.json()["unlocked"] is False

    # Plaintext Vault routes MUST remain strictly locked (403) even when blind_delegate is armed!
    assert owner.get("/api/vault/autofill/self").status_code == 403
    assert owner.get(f"/api/vault/record/{ids['card']}").status_code == 403

    # MenuBar pulse & status reflect locked UI + armed blind delegate + strict touch_id default
    st = agent.get("/api/vault/status").json()
    assert st["unlocked"] is False
    assert st["blind_delegate_armed"] is True
    assert st["blind_settings"]["blind_approval_mode"] == "touch_id"
    pulse = owner.get("/api/menubar/pulse").json()
    assert pulse["vault"]["unlocked"] is False
    assert pulse["vault"]["blind_delegate_armed"] is True
    assert pulse["vault"]["blind_approval_mode"] == "touch_id"

    # 2. Switch explicitly to strict `touch_id` mode: T3 request stays `pending` and `/confirm-chat` is rejected (403)
    assert (
        owner.post(
            "/api/vault/blind-settings",
            json={"blind_approval_mode": "touch_id", "passphrase": pw},
        ).status_code
        == 200
    )
    r_tid = agent.post(
        "/api/vault/requests",
        json={
            "mode": "blind_grant",
            "agent_name": "antigravity",
            "record_id": ids["card"],
            "fields": ["card_number", "cvv"],
            "purpose": "Touch ID gate check",
            "target_origin": "https://vercel.com",
        },
    )
    assert r_tid.status_code == 200
    assert r_tid.json()["request"]["status"] == "pending"
    tid_id = r_tid.json()["request"]["id"]
    assert (
        agent.post(
            f"/api/vault/requests/{tid_id}/confirm-chat",
            json={"user_confirmation_quote": "确认使用尾号 9876"},
        ).status_code
        == 403
    )

    # 3. Unauthenticated Agent CANNOT change blind settings (403); Owner CAN with passphrase
    assert (
        agent.post("/api/vault/blind-settings", json={"blind_approval_mode": "chat_confirm"}).status_code
        == 403
    )
    r_set_chat = owner.post(
        "/api/vault/blind-settings",
        json={"blind_approval_mode": "chat_confirm", "passphrase": pw},
    )
    assert r_set_chat.status_code == 200
    assert r_set_chat.json()["blind_approval_mode"] == "chat_confirm"

    # 4. In `chat_confirm` mode, T2 plaintext `scoped_fields` MUST STILL stay `pending` (never chat_confirm!)
    r_t2 = agent.post(
        "/api/vault/requests",
        json={
            "mode": "scoped_fields",
            "subject_id": "self",
            "fields": ["phones"],
            "purpose": "Read phone number",
        },
    )
    assert r_t2.status_code == 200
    assert r_t2.json()["request"]["status"] == "pending"
    t2_id = r_t2.json()["request"]["id"]
    assert (
        agent.post(
            f"/api/vault/requests/{t2_id}/confirm-chat",
            json={"user_confirmation_quote": "确认读取手机号"},
        ).status_code
        == 403
    )

    # 5. In `chat_confirm` mode (with Vault UI still LOCKED!):
    #    - Unbound origin MUST fail closed to `pending` (owner approval required; confirm-chat rejected 403)
    #    - Once owner binds `https://vercel.com` to `ids["card"]`, T3 `blind_grant` enters 2-step chat confirmation!
    r_cc_unbound = agent.post(
        "/api/vault/requests",
        json={
            "mode": "blind_grant",
            "agent_name": "antigravity",
            "record_id": ids["card"],
            "fields": ["cardholder_name", "card_number", "expiry_month", "expiry_year", "cvv"],
            "purpose": "Vercel Pro checkout (first time)",
            "target_origin": "https://vercel.com/billing",
        },
    )
    assert r_cc_unbound.status_code == 200
    assert r_cc_unbound.json()["request"]["status"] == "pending"
    assert (
        agent.post(
            f"/api/vault/requests/{r_cc_unbound.json()['request']['id']}/confirm-chat",
            json={"user_confirmation_quote": "确认", "trust_origin": True},
        ).status_code
        == 403
    )
    # Owner explicitly binds `https://vercel.com` to this card record
    assert (
        owner.post(
            f"/api/vault/record/{ids['card']}/allowed-hosts",
            json={"allowed_hosts": ["https://vercel.com"], "passphrase": pw},
        ).status_code
        == 200
    )

    r_cc = agent.post(
        "/api/vault/requests",
        json={
            "mode": "blind_grant",
            "agent_name": "antigravity",
            "record_id": ids["card"],
            "fields": ["cardholder_name", "card_number", "expiry_month", "expiry_year", "cvv"],
            "purpose": "Vercel Pro checkout",
            "target_origin": "https://vercel.com/billing",
            "auto_dispatch": False,
        },
    )
    assert r_cc.status_code == 200
    cc_body = r_cc.json()
    assert cc_body["awaiting_chat_confirmation"] is True
    assert cc_body["request"]["status"] == "awaiting_chat_confirmation"
    assert "https://vercel.com" in cc_body["confirmation_prompt"]
    import re

    cc_body_scrubbed = re.sub(
        r'"(?:updated_at|created_at|expires_at|ts_ms)":\s*\d+',
        '"ts":0',
        json.dumps(cc_body, ensure_ascii=False),
    )
    cc_body_scrubbed = re.sub(r'"(?:id|record_id|grant_id|grant_token)":\s*"[A-Za-z0-9_-]+"', '"id":"ID"', cc_body_scrubbed)
    assert "4242424242429876" not in cc_body_scrubbed
    assert "731" not in cc_body_scrubbed

    cc_id = cc_body["request"]["id"]
    # confirm-chat MUST NOT promote trust_origin without explicit owner approval (403)
    assert (
        agent.post(
            f"/api/vault/requests/{cc_id}/confirm-chat",
            json={"user_confirmation_quote": "确认", "trust_origin": True},
        ).status_code
        == 403
    )
    r_cc_ok = agent.post(
        f"/api/vault/requests/{cc_id}/confirm-chat",
        json={"user_confirmation_quote": "确认，用尾号 9876 盲填 Vercel 结账页"},
    )
    assert r_cc_ok.status_code == 200
    cc_del = r_cc_ok.json()["delivery"]
    assert cc_del["plaintext_exposed_to_agent"] is False
    assert cc_del["grant_token"].startswith("vgr_")
    assert cc_del["bound_origin"] == "https://vercel.com"
    assert "4242424242429876" not in json.dumps(cc_del)
    cc_del_non_ephemeral = {
        k: v
        for k, v in cc_del.items()
        if k not in {"expires_at", "created_at", "grant_token", "grant_id", "content_id"}
    }
    assert "731" not in json.dumps(cc_del_non_ephemeral)

    # Unauthenticated agent MUST NOT redeem its own grant token (403); owner-passphrase header succeeds on exact origin
    assert (
        agent.post(
            "/api/vault/grants/redeem",
            json={"grant_token": cc_del["grant_token"], "current_origin": "https://vercel.com/team/billing"},
        ).status_code
        == 403
    )
    r_red = owner.post(
        "/api/vault/grants/redeem",
        headers={"X-Vault-Passphrase": pw},
        json={"grant_token": cc_del["grant_token"], "current_origin": "https://vercel.com/team/billing"},
    )
    assert r_red.status_code == 200
    assert r_red.json()["fields"]["card_number"] == "4242424242429876"

    # 6. T3 `blind_exec` in `chat_confirm` mode: unallowlisted command fails closed to `pending`,
    #    and explicit owner approval executes & redacts space/dash-grouped card digits cleanly
    r_ex_cc = agent.post(
        "/api/vault/requests",
        json={
            "mode": "blind_exec",
            "agent_name": "antigravity",
            "purpose": "Verify formatted card redaction",
            "env_bindings": {"CARD_NUM": f"{ids['card']}:card_number"},
            "command": [
                sys.executable,
                "-c",
                (
                    "import os; c=os.environ['CARD_NUM']; "
                    "print('RAW', c, 'SP', ' '.join([c[i:i+4] for i in range(0,16,4)]), "
                    "'DASH', '-'.join([c[i:i+4] for i in range(0,16,4)]))"
                ),
            ],
        },
    )
    assert r_ex_cc.status_code == 200
    assert r_ex_cc.json()["request"]["status"] == "pending"
    ex_cc_id = r_ex_cc.json()["request"]["id"]
    assert (
        owner.post(
            f"/api/vault/requests/{ex_cc_id}/decide",
            json={"approve": True, "passphrase": pw},
        ).status_code
        == 200
    )
    r_ex_ok = agent.get(f"/api/vault/requests/{ex_cc_id}")
    assert r_ex_ok.status_code == 200
    ex_stdout = r_ex_ok.json()["delivery"]["stdout"]
    assert "4242424242429876" not in ex_stdout
    assert "4242 4242 4242 9876" not in ex_stdout
    assert "4242-4242-4242-9876" not in ex_stdout
    assert ex_stdout.count("***VAULT_REDACTED***") == 3

    # 7. Switch to `auto_trusted_hosts`: allowlisted origin auto-approves immediately while Vault is LOCKED!
    assert (
        owner.post(
            "/api/vault/blind-settings",
            json={"blind_approval_mode": "auto_trusted_hosts", "passphrase": pw},
        ).status_code
        == 200
    )
    r_auto = agent.post(
        "/api/vault/requests",
        json={
            "mode": "blind_grant",
            "agent_name": "antigravity",
            "record_id": ids["card"],
            "fields": ["card_number", "cvv"],
            "purpose": "Repeat Vercel checkout",
            "target_origin": "https://vercel.com/pro",
        },
    )
    assert r_auto.status_code == 200
    auto_json = r_auto.json()
    assert auto_json["auto_approved"] is True
    assert auto_json["consumed"] is True
    assert auto_json["delivery"]["plaintext_exposed_to_agent"] is False
    assert auto_json["delivery"]["grant_id"].startswith("vgrant_")
    assert "grant_token" not in auto_json["delivery"]
    assert auto_json["delivery"]["grant_token_withheld"] is True
    assert "4242424242429876" not in json.dumps(auto_json)

    # Unknown origin MUST fail closed to `pending` (never auto-approved!)
    r_unk = agent.post(
        "/api/vault/requests",
        json={
            "mode": "blind_grant",
            "agent_name": "antigravity",
            "record_id": ids["card"],
            "fields": ["card_number"],
            "purpose": "Unknown merchant",
            "target_origin": "https://unknown-merchant.example.com/pay",
        },
    )
    assert r_unk.status_code == 200
    assert r_unk.json()["request"]["status"] == "pending"
    assert r_unk.json()["delivery"] is None

    # Owner approves unknown merchant with `trust_origin=True`, scoping it to `ids["card"]` allowed_hosts (NOT global!)
    unk_id = r_unk.json()["request"]["id"]
    assert (
        owner.post(
            f"/api/vault/requests/{unk_id}/decide",
            json={"approve": True, "passphrase": pw, "trust_origin": True},
        ).status_code
        == 200
    )
    assert vault.is_origin_bound_for_records("https://unknown-merchant.example.com", [ids["card"]]) is True
    assert vault.is_origin_bound_for_records("https://unknown-merchant.example.com", [ids["cred"]]) is False
    assert "https://unknown-merchant.example.com" not in owner.get("/api/vault/blind-settings").json()["trusted_hosts"]

    # Allowlisted `blind_exec` command auto-approves in `auto_trusted_hosts` mode; unallowlisted stays `pending`
    r_auto_ex = agent.post(
        "/api/vault/requests",
        json={
            "mode": "blind_exec",
            "agent_name": "claude_code",
            "purpose": "Allowlisted python exec",
            "env_bindings": {"API_K": ids["api_key"]},
            "command": [sys.executable, "-c", "import os; print('KEY:', os.environ['API_K'])"],
        },
    )
    assert r_auto_ex.status_code == 200
    assert r_auto_ex.json()["auto_approved"] is True
    assert "***VAULT_REDACTED***" in r_auto_ex.json()["delivery"]["stdout"]
    assert "sk-test-BLIND_EXEC_ONLY_999999" not in r_auto_ex.json()["delivery"]["stdout"]

    r_unallowed_ex = agent.post(
        "/api/vault/requests",
        json={
            "mode": "blind_exec",
            "agent_name": "claude_code",
            "purpose": "Unallowlisted echo command",
            "env_bindings": {"API_K": ids["api_key"]},
            "command": ["/bin/echo", "hello"],
        },
    )
    assert r_unallowed_ex.status_code == 200
    assert r_unallowed_ex.json()["request"]["status"] == "pending"

    # 8. Soft lock (`full_lock=False`) preserves blind delegate; full lock (`full_lock=True`) disarms it!
    r_soft = owner.post("/api/vault/lock", json={"full_lock": False})
    assert r_soft.status_code == 200
    assert r_soft.json()["unlocked"] is False
    assert r_soft.json()["blind_delegate_armed"] is True

    r_hard = owner.post("/api/vault/lock", json={"full_lock": True})
    assert r_hard.status_code == 200
    assert r_hard.json()["unlocked"] is False
    assert r_hard.json()["blind_delegate_armed"] is False

    # After full lock, even trusted host fails closed back to `pending` (requires Touch ID / passphrase)
    r_after_hard = agent.post(
        "/api/vault/requests",
        json={
            "mode": "blind_grant",
            "agent_name": "antigravity",
            "record_id": ids["card"],
            "fields": ["card_number"],
            "purpose": "After full lock",
            "target_origin": "https://vercel.com",
        },
    )
    assert r_after_hard.status_code == 200
    assert r_after_hard.json()["request"]["status"] == "pending"


def test_per_record_auto_blind_icon_toggle_preserves_zero_plaintext(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_per_item_icon"
    HubStore(hub_dir)
    pw = "owner-icon-toggle-2026"
    vault = VaultStore(hub_dir / "vault")
    ids = _seed_tiered_vault(vault, pw)

    app = create_workbench_app(hub_dir)
    owner = TestClient(app)
    agent = TestClient(app)

    # 1. Default: card requires confirmation (`auto_blind == False`)
    st0 = owner.get("/api/vault/status").json()
    card_meta = next(r for r in st0["records"] if r["id"] == ids["card"])
    assert card_meta["auto_blind"] is False
    assert st0["auto_blind_records"] == []

    # Unauthenticated Agent CANNOT toggle auto_blind ON (403)
    assert agent.post(f"/api/vault/record/{ids['card']}/auto-blind", json={"enabled": True}).status_code == 403

    # 2. Owner unlocks, selects strict `touch_id` mode, and flips the single icon on the payment card -> auto_blind=True
    r_un = owner.post("/api/vault/unlock", json={"passphrase": pw})
    assert r_un.status_code == 200
    owner_tok = r_un.json()["owner_token"]
    assert (
        owner.post(
            "/api/vault/blind-settings",
            headers={"X-Vault-Owner-Token": owner_tok},
            json={"blind_approval_mode": "touch_id"},
        ).status_code
        == 200
    )

    r_on = owner.post(
        f"/api/vault/record/{ids['card']}/auto-blind",
        headers={"X-Vault-Owner-Token": owner_tok},
        json={"enabled": True},
    )
    assert r_on.status_code == 200
    assert r_on.json()["record"]["auto_blind"] is True
    assert ids["card"] in r_on.json()["auto_blind_records"]
    assert r_on.json()["blind_delegate_armed"] is True

    # 3. Even after Owner locks Vault UI (`full_lock=False`), that opted-in card works ONLY on bound origins (fail-closed when allowed_hosts is empty)!
    assert owner.post("/api/vault/lock", json={"full_lock": False}).status_code == 200
    assert owner.get("/api/vault/autofill/self").status_code == 403  # Plaintext UI strictly locked

    # Plaintext `scoped_fields` on the card is STILL HARD-BLOCKED (403)!
    assert (
        agent.post(
            "/api/vault/requests",
            json={
                "mode": "scoped_fields",
                "record_id": ids["card"],
                "fields": ["card_number", "cvv"],
                "purpose": "Try plaintext read",
            },
        ).status_code
        == 403
    )

    # Empty allowed_hosts fails closed to `pending` even when auto_blind=True!
    r_bg_unbound = agent.post(
        "/api/vault/requests",
        json={
            "mode": "blind_grant",
            "agent_name": "antigravity",
            "record_id": ids["card"],
            "fields": ["card_number", "cvv"],
            "purpose": "Checkout before binding host",
            "target_origin": "https://checkout.example.com",
        },
    )
    assert r_bg_unbound.status_code == 200
    assert r_bg_unbound.json()["request"]["status"] == "pending"

    # Once owner binds `https://checkout.example.com` to the card, `blind_grant` auto-approves immediately with ZERO plaintext!
    assert (
        owner.post(
            f"/api/vault/record/{ids['card']}/allowed-hosts",
            json={"allowed_hosts": ["https://checkout.example.com"], "passphrase": pw},
        ).status_code
        == 200
    )
    r_bg = agent.post(
        "/api/vault/requests",
        json={
            "mode": "blind_grant",
            "agent_name": "antigravity",
            "record_id": ids["card"],
            "fields": ["card_number", "cvv"],
            "purpose": "Checkout with opted-in card",
            "target_origin": "https://checkout.example.com",
        },
    )
    assert r_bg.status_code == 200
    bg_json = r_bg.json()
    assert bg_json["auto_approved"] is True
    assert bg_json["delivery"]["plaintext_exposed_to_agent"] is False
    assert bg_json["delivery"]["grant_id"].startswith("vgrant_")
    assert "grant_token" not in bg_json["delivery"]
    assert bg_json["delivery"]["grant_token_withheld"] is True
    assert "4242424242429876" not in json.dumps(bg_json)
    assert "fields" not in bg_json["delivery"]
    assert all(
        str(v) != "731"
        for k, v in bg_json["delivery"].items()
        if k not in {"grant_token", "grant_id", "expires_at"}
    )

    # Other secret records (`cred`) that were NOT toggled still require confirmation (`pending`)!
    r_cred = agent.post(
        "/api/vault/requests",
        json={
            "mode": "blind_grant",
            "agent_name": "antigravity",
            "record_id": ids["cred"],
            "fields": ["username", "password"],
            "purpose": "Login without auto_blind",
            "target_origin": "https://cloud.example.com",
        },
    )
    assert r_cred.status_code == 200
    assert r_cred.json()["request"]["status"] == "pending"

    # 4. Flipping the card icon back OFF works even while locked and immediately restores confirmation gate!
    r_off = owner.post(f"/api/vault/record/{ids['card']}/auto-blind", json={"enabled": False})
    assert r_off.status_code == 200
    assert r_off.json()["record"]["auto_blind"] is False
    assert r_off.json()["blind_delegate_armed"] is False

    r_bg_locked = agent.post(
        "/api/vault/requests",
        json={
            "mode": "blind_grant",
            "agent_name": "antigravity",
            "record_id": ids["card"],
            "fields": ["card_number"],
            "purpose": "After flipping icon back to confirm",
            "target_origin": "https://checkout.example.com",
        },
    )
    assert r_bg_locked.status_code == 200
    assert r_bg_locked.json()["request"]["status"] == "pending"


def test_natural_language_default_intent_chat_fallback_unbound_guard_and_preferences(
    tmp_path: Path,
) -> None:
    """Hardened natural-language blind mode UX + fail-closed security floor:
    1) New Vault defaults to strict `touch_id`; owner can explicitly opt into `natural_language` mode.
    2) Credentials auto-bind `login_url` origin into `allowed_hosts`.
    3) Bound target + `user_intent_quote` -> instant auto-approve (zero popup, zero plaintext, `grant_token` withheld on `auto_dispatch=True`).
    4) Bound target WITHOUT `user_intent_quote` -> `awaiting_chat_confirmation` -> `confirm-chat` works for non-`always_confirm` records.
    5) Unbound / phishing origin EVEN WITH `user_intent_quote` -> fails closed to `pending` AND `confirm-chat` is 403!
    6) Plaintext T2 `scoped_fields` ALWAYS stays `pending` and blocks `confirm-chat` (403).
    7) Natural-language tightening (`always_confirm`, `strict_touch_id`) succeeds; `always_confirm` fails closed to out-of-band `pending`
       (never `confirm-chat`); relaxing `direct_on_bound` (`auto_blind=True`) requires explicit owner auth, never agent delegation!
    """
    hub_dir = tmp_path / "hub_nl_default"
    HubStore(hub_dir)
    pw = "owner-nl-mode-2026"
    vault = VaultStore(hub_dir / "vault")
    ids = _seed_tiered_vault(vault, pw)

    # Credential `login_url` ("https://cloud.example.com/login") was auto-bound into `allowed_hosts`
    cred_meta = next(r for r in vault.list_records() if r["id"] == ids["cred"])
    assert "https://cloud.example.com" in cred_meta["allowed_hosts"]

    app = create_workbench_app(hub_dir)
    owner = TestClient(app)
    agent = TestClient(app)

    # New Vault starts in strict `touch_id` mode (soft-lock keeps blind_delegate_armed=False);
    # owner explicitly opts into `natural_language` with passphrase, then soft-locks UI (`full_lock=False`)
    # so plaintext UI is locked (403) while blind use works seamlessly.
    assert owner.get("/api/vault/status").json()["blind_settings"]["blind_approval_mode"] == "touch_id"
    r_un = owner.post("/api/vault/unlock", json={"passphrase": pw})
    assert r_un.status_code == 200
    assert owner.post("/api/vault/lock", json={"full_lock": False}).json()["blind_delegate_armed"] is False
    r_opt_nl = owner.post(
        "/api/vault/blind-settings",
        json={"blind_approval_mode": "natural_language", "passphrase": pw},
    )
    assert r_opt_nl.status_code == 200
    assert r_opt_nl.json()["blind_delegate_armed"] is True
    assert owner.post("/api/vault/lock", json={"full_lock": False}).json()["blind_delegate_armed"] is True
    assert owner.get("/api/vault/autofill/self").status_code == 403

    # 1. Bound origin + explicit user natural-language intent -> instant zero-popup auto-approve (grant_token withheld)!
    r_nl = agent.post(
        "/api/vault/requests",
        json={
            "mode": "blind_grant",
            "agent_name": "antigravity",
            "record_id": ids["cred"],
            "fields": ["username", "password"],
            "purpose": "Sign in to Cloud Example",
            "target_origin": "https://cloud.example.com/login",
            "user_intent_quote": "帮我用保存的 Cloud Example 账号登进去",
        },
    )
    assert r_nl.status_code == 200
    nl_body = r_nl.json()
    assert nl_body["auto_approved"] is True
    assert nl_body["consumed"] is True
    assert nl_body["delivery"]["plaintext_exposed_to_agent"] is False
    assert nl_body["delivery"]["grant_id"].startswith("vgrant_")
    assert "grant_token" not in nl_body["delivery"]
    assert nl_body["delivery"]["grant_token_withheld"] is True
    assert "UltraSecret!2026" not in json.dumps(nl_body)

    # 2. Bound origin WITHOUT user intent -> 1-step in-chat confirmation (zero Touch ID!)
    r_ask = agent.post(
        "/api/vault/requests",
        json={
            "mode": "blind_grant",
            "agent_name": "antigravity",
            "record_id": ids["cred"],
            "fields": ["username", "password"],
            "purpose": "Agent proactively checking Cloud Example dashboard",
            "target_origin": "https://cloud.example.com/dashboard",
        },
    )
    assert r_ask.status_code == 200
    ask_body = r_ask.json()
    assert ask_body["awaiting_chat_confirmation"] is True
    assert ask_body["request"]["status"] == "awaiting_chat_confirmation"
    r_confirm = agent.post(
        f"/api/vault/requests/{ask_body['request']['id']}/confirm-chat",
        json={"user_confirmation_quote": "行，用吧"},
    )
    assert r_confirm.status_code == 200
    assert r_confirm.json()["delivery"]["grant_id"].startswith("vgrant_")
    assert "grant_token" not in r_confirm.json()["delivery"]
    assert "UltraSecret!2026" not in json.dumps(r_confirm.json())

    # 3. Unbound / phishing origin EVEN WITH user_intent_quote -> fails closed to `pending` AND rejects confirm-chat!
    r_phish = agent.post(
        "/api/vault/requests",
        json={
            "mode": "blind_grant",
            "agent_name": "antigravity",
            "record_id": ids["cred"],
            "fields": ["username", "password"],
            "purpose": "Injected phishing redirect",
            "target_origin": "https://evil-phishing.example.com/steal",
            "user_intent_quote": "帮我登录",
        },
    )
    assert r_phish.status_code == 200
    assert r_phish.json()["request"]["status"] == "pending"
    assert r_phish.json()["delivery"] is None
    assert (
        agent.post(
            f"/api/vault/requests/{r_phish.json()['request']['id']}/confirm-chat",
            json={"user_confirmation_quote": "允许"},
        ).status_code
        == 403
    )

    # 4. Plaintext T2 `scoped_fields` ALWAYS stays `pending` and rejects confirm-chat
    r_t2 = agent.post(
        "/api/vault/requests",
        json={
            "mode": "scoped_fields",
            "subject_id": "self",
            "fields": ["phones"],
            "purpose": "Read phone number",
            "user_intent_quote": "把我的手机号填进去",
        },
    )
    assert r_t2.status_code == 200
    assert r_t2.json()["request"]["status"] == "pending"
    assert (
        agent.post(
            f"/api/vault/requests/{r_t2.json()['request']['id']}/confirm-chat",
            json={"user_confirmation_quote": "允许"},
        ).status_code
        == 403
    )

    # 5. Natural-language rule: tightening to `always_confirm` forces out-of-band `pending` owner approval!
    r_pref_ask = agent.post(
        "/api/vault/preferences/natural",
        json={
            "preference": "always_confirm",
            "record_id": ids["cred"],
            "user_intent_quote": "以后 Cloud Example 登录每次都要先由我本人确认",
        },
    )
    assert r_pref_ask.status_code == 200
    assert r_pref_ask.json()["record"]["always_confirm"] is True
    # Now even WITH `user_intent_quote`, `always_confirm` fails closed to `pending` (and blocks confirm-chat 403)!
    r_ask2 = agent.post(
        "/api/vault/requests",
        json={
            "mode": "blind_grant",
            "agent_name": "antigravity",
            "record_id": ids["cred"],
            "fields": ["username", "password"],
            "purpose": "Login after always_confirm",
            "target_origin": "https://cloud.example.com/login",
            "user_intent_quote": "用我的 Cloud Example 账号登录",
        },
    )
    assert r_ask2.status_code == 200
    assert r_ask2.json()["request"]["status"] == "pending"
    assert not r_ask2.json().get("awaiting_chat_confirmation")
    assert (
        agent.post(
            f"/api/vault/requests/{r_ask2.json()['request']['id']}/confirm-chat",
            json={"user_confirmation_quote": "允许"},
        ).status_code
        == 403
    )

    # 6. Natural-language rule: unauthenticated agent MUST NEVER relax `direct_on_bound` (`auto_blind=True`)!
    #    Even after owner clears `always_confirm`, `/api/vault/preferences/natural` with `direct_on_bound` stays 403;
    #    owner must authenticate out-of-band via `/api/vault/record/{id}/auto-blind` (while STILL blocking phishing!).
    r_pref_unbound = agent.post(
        "/api/vault/preferences/natural",
        json={
            "preference": "direct_on_bound",
            "record_id": ids["card"],
            "user_intent_quote": "以后这张卡直接用",
        },
    )
    assert r_pref_unbound.status_code == 403

    r_pref_blocked_by_ac = agent.post(
        "/api/vault/preferences/natural",
        json={
            "preference": "direct_on_bound",
            "record_id": ids["cred"],
            "user_intent_quote": "以后 Cloud Example 官网直接用，别每次问我",
        },
    )
    assert r_pref_blocked_by_ac.status_code == 403

    # Owner clears `always_confirm`, then verifies agent STILL cannot self-relax via `/preferences/natural` (403)
    assert (
        owner.post(
            f"/api/vault/record/{ids['cred']}/always-confirm",
            json={"enabled": False, "passphrase": pw},
        ).status_code
        == 200
    )
    r_pref_agent_blocked = agent.post(
        "/api/vault/preferences/natural",
        json={
            "preference": "direct_on_bound",
            "record_id": ids["cred"],
            "user_intent_quote": "以后 Cloud Example 官网直接用，别每次问我",
        },
    )
    assert r_pref_agent_blocked.status_code == 403
    assert vault.are_records_auto_blind([ids["cred"]]) is False

    # Owner explicitly enables `auto_blind=True` via owner-authenticated endpoint
    r_owner_auto = owner.post(
        f"/api/vault/record/{ids['cred']}/auto-blind",
        json={"enabled": True, "passphrase": pw},
    )
    assert r_owner_auto.status_code == 200
    assert r_owner_auto.json()["record"]["auto_blind"] is True
    assert r_owner_auto.json()["record"]["always_confirm"] is False

    # Bound origin auto-approves even without user_intent_quote
    r_direct = agent.post(
        "/api/vault/requests",
        json={
            "mode": "blind_grant",
            "agent_name": "antigravity",
            "record_id": ids["cred"],
            "fields": ["username", "password"],
            "purpose": "Routine Cloud Example check",
            "target_origin": "https://cloud.example.com/settings",
        },
    )
    assert r_direct.status_code == 200
    assert r_direct.json()["auto_approved"] is True

    # CRITICAL: Even with `auto_blind=True`, phishing origin on a host-bound credential STILL stays `pending`!
    r_direct_phish = agent.post(
        "/api/vault/requests",
        json={
            "mode": "blind_grant",
            "agent_name": "antigravity",
            "record_id": ids["cred"],
            "fields": ["username", "password"],
            "purpose": "Phishing test on auto_blind bound credential",
            "target_origin": "https://evil-phishing.example.com/login",
        },
    )
    assert r_direct_phish.status_code == 200
    assert r_direct_phish.json()["request"]["status"] == "pending"

    # 7. Natural-language tightening to `strict_touch_id` works, and blocks subsequent `direct_on_bound`!
    r_strict = agent.post(
        "/api/vault/preferences/natural",
        json={
            "preference": "strict_touch_id",
            "user_intent_quote": "切到严格 Touch ID 模式",
        },
    )
    assert r_strict.status_code == 200
    assert r_strict.json()["blind_settings"]["blind_approval_mode"] == "touch_id"
    assert (
        agent.post(
            "/api/vault/preferences/natural",
            json={
                "preference": "direct_on_bound",
                "record_id": ids["cred"],
                "user_intent_quote": "改回直接用",
            },
        ).status_code
        == 403
    )


def test_vault_blind_delegate_disarmed_by_owner_flag_tracks_explicit_lock_vs_cold_start(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub_blind_disarm_state"
    HubStore(hub_dir)
    pw = "OwnerVaultPassphrase!2026"
    client = TestClient(create_workbench_app(hub_dir))

    # Initialize & verify fresh engine starts with disarmed_by_owner=False
    r_init = client.post(
        "/api/vault/init",
        json={"passphrase": pw},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r_init.status_code == 200

    # Simulate a fresh cold-boot Workbench process on the already-initialized Vault
    cold_client = TestClient(create_workbench_app(hub_dir))
    st0 = cold_client.get("/api/vault/status").json()
    assert st0["initialized"] is True
    assert st0["blind_delegate_armed"] is False
    assert st0["blind_delegate_disarmed_by_owner"] is False

    w0 = cold_client.get("/api/vault/requests/wait?since_seq=0&timeout_seconds=0").json()
    assert w0["blind_delegate_armed"] is False
    assert w0["blind_delegate_disarmed_by_owner"] is False

    # Arm blind delegate (UI stays locked)
    r_arm = cold_client.post(
        "/api/vault/blind-delegate/arm",
        json={"passphrase": pw, "unlock_ui": False},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r_arm.status_code == 200
    assert r_arm.json()["blind_delegate_armed"] is True
    assert r_arm.json()["blind_delegate_disarmed_by_owner"] is False

    # Regular lock (full_lock=False) keeps blind delegate armed and disarmed_by_owner=False
    r_lock = cold_client.post(
        "/api/vault/lock",
        json={"full_lock": False},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r_lock.status_code == 200
    assert r_lock.json()["blind_delegate_armed"] is True
    assert r_lock.json()["blind_delegate_disarmed_by_owner"] is False

    # Explicit full_lock=True disarms and marks disarmed_by_owner=True so native app won't auto-rearm
    r_full = cold_client.post(
        "/api/vault/lock",
        json={"full_lock": True},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r_full.status_code == 200
    assert r_full.json()["blind_delegate_armed"] is False
    assert r_full.json()["blind_delegate_disarmed_by_owner"] is True
    w_full = cold_client.get("/api/vault/requests/wait?since_seq=0&timeout_seconds=0").json()
    assert w_full["blind_delegate_disarmed_by_owner"] is True

    # Re-arm resets disarmed_by_owner=False; explicit /disarm sets it back to True
    r_rearm = cold_client.post(
        "/api/vault/blind-delegate/arm",
        json={"passphrase": pw, "unlock_ui": False},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r_rearm.status_code == 200
    assert r_rearm.json()["blind_delegate_disarmed_by_owner"] is False

    # Unauthenticated /disarm MUST be rejected with 403; authenticated owner /disarm sets disarmed_by_owner=True
    assert (
        cold_client.post(
            "/api/vault/blind-delegate/disarm",
            headers={"Origin": "http://127.0.0.1:8765"},
        ).status_code
        == 403
    )
    r_disarm = cold_client.post(
        "/api/vault/blind-delegate/disarm",
        json={"passphrase": pw},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r_disarm.status_code == 200
    assert r_disarm.json()["blind_delegate_armed"] is False
    assert r_disarm.json()["blind_delegate_disarmed_by_owner"] is True

    # Explicit unlock resets disarmed_by_owner=False
    r_un = cold_client.post(
        "/api/vault/unlock",
        json={"passphrase": pw},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r_un.status_code == 200
    assert r_un.json()["blind_delegate_disarmed_by_owner"] is False

