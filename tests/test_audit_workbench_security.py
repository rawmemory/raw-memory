"""Regression tests for Lane 2 (Workbench API, UI, Plugins & Ecosystem) Audit Fixes.

Covers:
  - P0-3: Vault owner-session auth enforcement across all unlocked & state-mutating endpoints + JS headers.
  - P1-4: LocalhostSecurityMiddleware outermost ordering (OPTIONS preflight), paired extension checks,
          and agent_pause enforcement on GET /api/v2/related.
  - P1-5: Community plugin manifest.config_file confinement strictly inside plugin_configs/ + symlink rejection.
  - P1-10: Markdown-First read/write parity across Workbench search, timeline, today pulse, onboarding,
           nudges, and promotion/distill flows (zero archived/deleted leaks).
  - P2-5: test_mcp_stdio_handshake unbuffered binary os.read burst handling (no select+TextIOWrapper deadlock).
  - P2-6: L6 corrupt-JSON backup & atomic writes + L11 stale TMPDIR self-healing.
  - P2-7/8: plugins/context-hub deep-links & metadata, context-curator SKILL.md cap consistency, legacy web/ retirement.
  - P3-9/10/11: voice core_sources counting, https://github.com/ feedback URL guard, core neutrality.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from context_eval import agent_connect
from context_eval.app_update import _read_cache
from context_eval.plugin_manager import ConnectorManifest, PluginManager
from context_eval.ui_nudges import _collect_local_value_signals
from context_eval.workbench import create_workbench_app
from context_eval.workbench_dream import compute_today_pulse
from context_eval.workbench_feed_diffs import _load_review_state
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.md_memory_bridge import memory_root_dir
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _pair_extension(
    client: TestClient,
    ext_origin: str,
    *,
    passphrase: str | None = None,
    owner_headers: dict[str, str] | None = None,
) -> str:
    r_start = client.post(
        "/api/vault/extension/pair/start",
        json={"label": "Read for Agent"},
        headers={"Origin": ext_origin},
    )
    assert r_start.status_code == 200
    pair_id = r_start.json()["pair_id"]
    body: dict[str, object] = {"pair_id": pair_id, "approve": True}
    if passphrase is not None:
        body["passphrase"] = passphrase
    r_app = client.post(
        "/api/vault/extension/pair/approve",
        json=body,
        headers=owner_headers or {},
    )
    assert r_app.status_code == 200
    r_claim = client.post(
        "/api/vault/extension/pair/claim",
        json={"pair_id": pair_id},
        headers={"Origin": ext_origin},
    )
    assert r_claim.status_code == 200
    return str(r_claim.json()["extension_token"])


# ---------------- P0-3: Vault Owner-Session Auth ----------------


def test_p0_3_vault_owner_session_auth_blocks_unauthenticated_local_callers(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_p0_3"
    HubStore(hub_dir)
    app = create_workbench_app(hub_dir)
    owner = TestClient(app)
    unauth = TestClient(app)
    pw = "OwnerVaultPassphrase!2026"

    # Initialize Vault as owner (issues rm_vault_owner cookie + owner_token)
    r_init = owner.post("/api/vault/init", json={"passphrase": pw})
    assert r_init.status_code == 200
    owner_token = r_init.json()["owner_token"]
    assert owner_token

    # Seed T3 payment card and T2 person profile via authenticated owner session
    r_card = owner.post(
        "/api/vault/record",
        json={
            "kind": "payment_card",
            "subject_id": "self",
            "label": "Corp Visa",
            "allowed_hosts": ["https://checkout.example.com"],
            "payload": {
                "brand": "Visa",
                "cardholder_name": "ALICE ZHANG",
                "card_number": "4111111111119999",
                "cvv": "789",
                "expiry_month": "08",
                "expiry_year": "2029",
            },
        },
    )
    assert r_card.status_code == 200
    card_id = r_card.json()["record"]["id"]

    r_prof = owner.post(
        "/api/vault/record",
        json={
            "kind": "person_profile",
            "subject_id": "self",
            "label": "Owner Profile",
            "payload": {
                "full_name": "Alice Zhang",
                "phones": [{"label": "mobile", "number": "13800138000", "primary": True}],
            },
        },
    )
    assert r_prof.status_code == 200

    # Pair an extension, create a pending vault request, and propose an API key
    ext_origin = "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    _pair_extension(owner, ext_origin)

    r_req = unauth.post(
        "/api/vault/requests",
        json={
            "mode": "scoped_fields",
            "subject_id": "self",
            "fields": ["phones"],
            "purpose": "Need phone number",
        },
    )
    assert r_req.status_code == 200
    req_id = r_req.json()["request"]["id"]

    fake_key = "sk_live_" + "TestOwnerAuthGuard0123456789AbCd"
    r_prop = unauth.post("/api/v2/vault/api-key/propose", json={"secret": fake_key})
    assert r_prop.status_code == 200
    prop_id = r_prop.json()["proposal_id"]

    # While Vault is UNLOCKED, a separate local process / AI agent WITHOUT owner cookie or token
    # MUST get 403 on ALL 6 formerly `_require_unlocked()` endpoints AND zero plaintext leaks!
    for method, url, kwargs in [
        ("GET", f"/api/vault/record/{card_id}", {}),
        ("GET", "/api/vault/autofill/self?masked=false", {}),
        (
            "POST",
            "/api/vault/record",
            {"json": {"kind": "note", "subject_id": "self", "label": "Injected", "payload": {"value": "x"}}},
        ),
        ("DELETE", f"/api/vault/record/{card_id}", {}),
        ("POST", "/api/vault/sync-tiers", {}),
        ("POST", "/api/vault/sync-receipts", {}),
    ]:
        resp = unauth.request(method, url, **kwargs)
        assert resp.status_code == 403, f"Unauthenticated {method} {url} returned {resp.status_code}"
        assert "4111111111119999" not in resp.text
        assert "13800138000" not in resp.text

    # Unauthenticated local caller MUST also get 403 on ALL 7 policy/state-mutating endpoints!
    for method, url, kwargs in [
        ("POST", "/api/vault/policy/field", {"json": {"field_key": "phones", "tier": "approval_required"}}),
        ("POST", f"/api/vault/record/{card_id}/tier", {"json": {"field_key": "card_number", "tier": "approval_required"}}),
        ("POST", f"/api/vault/record/{card_id}/allowed-hosts", {"json": {"allowed_hosts": []}}),
        ("DELETE", "/api/vault/extension/pair", {}),
        ("POST", f"/api/vault/api-key/proposals/{prop_id}/dismiss", {}),
        ("POST", f"/api/vault/requests/{req_id}/decide", {"json": {"approve": False}}),
        ("POST", f"/api/vault/requests/{req_id}/decide", {"json": {"approve": True}}),
        ("POST", "/api/vault/blind-delegate/disarm", {}),
    ]:
        resp = unauth.request(method, url, **kwargs)
        assert resp.status_code == 403, f"Unauthenticated {method} {url} returned {resp.status_code}"

    # Verify authenticated owner via X-Vault-Owner-Token header (without cookie) succeeds on all endpoints
    hdr_client = TestClient(app)
    tok_hdrs = {"X-Vault-Owner-Token": owner_token}
    assert hdr_client.get(f"/api/vault/record/{card_id}", headers=tok_hdrs).status_code == 200
    r_af = hdr_client.get("/api/vault/autofill/self?masked=false", headers=tok_hdrs)
    assert r_af.status_code == 200 and r_af.json()["phones"][0]["number"] == "13800138000"
    assert hdr_client.post("/api/vault/sync-tiers", headers=tok_hdrs).status_code == 200
    assert hdr_client.post("/api/vault/sync-receipts", headers=tok_hdrs).status_code == 200
    assert (
        hdr_client.post(
            "/api/vault/policy/field",
            json={"field_key": "phones", "tier": "approval_required"},
            headers=tok_hdrs,
        ).status_code
        == 200
    )
    assert (
        hdr_client.post(
            f"/api/vault/record/{card_id}/allowed-hosts",
            json={"allowed_hosts": []},
            headers=tok_hdrs,
        ).status_code
        == 200
    )
    assert (
        hdr_client.post(
            f"/api/vault/requests/{req_id}/decide",
            json={"approve": False},
            headers=tok_hdrs,
        ).status_code
        == 200
    )
    assert (
        hdr_client.post(
            f"/api/vault/api-key/proposals/{prop_id}/dismiss",
            headers=tok_hdrs,
        ).status_code
        == 200
    )
    assert hdr_client.delete("/api/vault/extension/pair", headers=tok_hdrs).status_code == 200
    assert hdr_client.post("/api/vault/blind-delegate/disarm", headers=tok_hdrs).status_code == 200
    assert hdr_client.delete(f"/api/vault/record/{card_id}", headers=tok_hdrs).status_code == 200

    # Verify vault.js sends owner headers & credentials: "same-origin" on loadAutofillPreview,
    # guards both approve and deny paths against locked/reauth state, and surfaces auth errors on dismiss/revoke.
    vault_js = (
        _REPO_ROOT / "packages/eval/src/context_eval/workbench_assets/vault.js"
    ).read_text(encoding="utf-8")
    af_idx = vault_js.index("/api/vault/autofill/")
    af_snippet = vault_js[af_idx : af_idx + 220]
    assert "_vaultOwnerHeaders()" in af_snippet
    assert 'credentials: "same-origin"' in af_snippet

    pair_idx = vault_js.index("async function approveExtensionPairing(")
    pair_snip = vault_js[pair_idx : pair_idx + 450]
    assert "(!STATE.vault.unlocked || _needsVaultOwnerReauth(STATE.vault))" in pair_snip
    assert "if (approve &&" not in pair_snip

    dec_idx = vault_js.index("async function decideVaultRequest(")
    dec_snip = vault_js[dec_idx : dec_idx + 450]
    assert "(!STATE.vault.unlocked || _needsVaultOwnerReauth(STATE.vault))" in dec_snip
    assert "if (approve &&" not in dec_snip

    rev_idx = vault_js.index("async function revokeExtensionPairing(")
    rev_snip = vault_js[rev_idx : rev_idx + 450]
    assert "_localizeVaultError(j.detail" in rev_snip

    dis_idx = vault_js.index("async function dismissVaultApiKeyProposal(")
    dis_snip = vault_js[dis_idx : dis_idx + 700]
    assert "r.status === 401 || r.status === 403" in dis_snip
    assert "请先解锁资料库后再忽略候选 API Key" in dis_snip


# ---------------- P1-4: CORS Order, Paired Extension & Agent Pause ----------------


def test_p1_4_cors_middleware_order_paired_extension_and_agent_pause(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_p1_4"
    store = HubStore(hub_dir)
    store.ingest_event(
        RawEventIn(
            source="browser",
            kind="page_visit",
            t_start=now_ms() - 1000,
            actor="self",
            content={
                "title": "Orion Architecture Spec",
                "text": "Orion distributed scheduler design notes.",
                "url": "https://docs.example.com/orion",
            },
            provenance=Provenance(connector="browser-mv3", source_id="mv3-orion-1"),
            privacy=Privacy(tier="shareable"),
        )
    )

    client = TestClient(create_workbench_app(hub_dir))
    unpaired_ext = "chrome-extension://bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    paired_ext = "chrome-extension://cccccccccccccccccccccccccccccccc"

    # 1. LocalhostSecurityMiddleware is OUTERMOST: OPTIONS preflight on /api/vault/* is 403 with NO ACAO!
    r_opt_vault = client.options(
        "/api/vault/status",
        headers={"Origin": unpaired_ext, "Access-Control-Request-Method": "GET"},
    )
    assert r_opt_vault.status_code == 403
    assert "access-control-allow-origin" not in {k.lower() for k in r_opt_vault.headers}

    # OPTIONS preflight for disallowed method on shared path (/api/channels/browser/config POST) -> 403
    r_opt_post = client.options(
        "/api/channels/browser/config",
        headers={"Origin": unpaired_ext, "Access-Control-Request-Method": "POST"},
    )
    assert r_opt_post.status_code == 403

    # OPTIONS preflight for allowlisted endpoint (/api/v2/related GET) -> 200 with ACAO
    r_opt_ok = client.options(
        "/api/v2/related",
        headers={"Origin": unpaired_ext, "Access-Control-Request-Method": "GET"},
    )
    assert r_opt_ok.status_code == 200
    assert r_opt_ok.headers.get("access-control-allow-origin") == unpaired_ext

    # 2. Unpaired extension MUST be blocked (403) on /api/v2/related, /api/channels/browser/config, /api/v2/events/revoke
    assert client.get("/api/v2/related", params={"text": "Orion"}, headers={"Origin": unpaired_ext}).status_code == 403
    assert client.get("/api/channels/browser/config", headers={"Origin": unpaired_ext}).status_code == 403
    assert (
        client.post(
            "/api/v2/events/revoke",
            json={"source": "browser", "connector": "browser-mv3", "source_id": "mv3-orion-1"},
            headers={"Origin": unpaired_ext},
        ).status_code
        == 403
    )

    # 3. Pair extension -> succeeds with valid X-RawMemory-Extension-Token; rogue origin still 403
    ext_tok = _pair_extension(client, paired_ext)
    good_hdrs = {"Origin": paired_ext, "X-RawMemory-Extension-Token": ext_tok}
    rogue_hdrs = {"Origin": unpaired_ext, "X-RawMemory-Extension-Token": ext_tok}

    assert client.get("/api/channels/browser/config", headers=rogue_hdrs).status_code == 403
    assert client.get("/api/channels/browser/config", headers=good_hdrs).status_code == 200

    r_rel_live = client.get("/api/v2/related", params={"text": "Orion"}, headers=good_hdrs)
    related_body = {"url": "https://example.org/story", "limit": 10}
    assert client.post("/api/v2/related", json=related_body, headers=good_hdrs).status_code == 200
    assert client.post("/api/v2/related", json=related_body, headers=rogue_hdrs).status_code == 403
    assert client.post("/api/v2/related", json=related_body, headers={"Origin": paired_ext}).status_code == 403
    # Extension service workers can omit Origin on a GET. A missing origin
    # must never be treated as an owner request from a paired client.
    for hdrs in ({"X-RawMemory-Extension-Token": ext_tok}, {"Sec-Fetch-Site": "none", "Sec-Fetch-Mode": "cors"}):
        assert client.get("/api/v2/related", params=related_body, headers=hdrs).status_code == 403
        assert client.get("/api/channels/browser/config", headers=hdrs).status_code == 403
    assert client.get("/api/channels/browser/config", headers={
        "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors",
    }).status_code == 200
    assert r_rel_live.status_code == 200
    assert len(r_rel_live.json()["items"]) >= 1

    # 4. Enforce agent_paused(root) on GET /api/v2/related -> returns paused=True, items=[]
    (hub_dir / "agent_pause_snapshot.json").write_text(json.dumps({"paused": True}), encoding="utf-8")
    r_rel_paused_ext = client.get("/api/v2/related", params={"text": "Orion"}, headers=good_hdrs)
    paused_post = client.post("/api/v2/related", json=related_body, headers=good_hdrs).json()
    assert paused_post["paused"] is True and not paused_post["items"]
    assert r_rel_paused_ext.status_code == 200
    assert r_rel_paused_ext.json()["paused"] is True
    assert r_rel_paused_ext.json()["items"] == []

    r_rel_paused_local = client.get("/api/v2/related", params={"text": "Orion"})
    assert r_rel_paused_local.status_code == 200
    assert r_rel_paused_local.json()["paused"] is True
    assert r_rel_paused_local.json()["items"] == []

    # 5. Paired extension can revoke its browser-mv3 event
    r_rev = client.post(
        "/api/v2/events/revoke",
        json={"source": "browser", "connector": "browser-mv3", "source_id": "mv3-orion-1"},
        headers=good_hdrs,
    )
    assert r_rev.status_code == 200 and r_rev.json()["deleted"] is True


# ---------------- P1-5: Plugin manifest.config_file Confinement ----------------


def test_p1_5_plugin_config_file_confined_to_plugin_configs_and_blocks_symlinks(tmp_path: Path) -> None:
    base_manifest = {
        "id": "demo-plugin",
        "name": "Demo Plugin",
        "version": "1.0.0",
        "source_namespace": "demo.plugin",
    }

    # 1. ConnectorManifest rejects any config_file outside plugin_configs/
    for bad_cfg in (
        "browser_config.json",
        "privacy_pause.json",
        "plugins/plugins_state.json",
        "../outside.json",
        "/etc/passwd",
        "plugin_configs",
        "plugin_configs/../browser_config.json",
        "plugin_configs/./demo.json",
        "plugin_configs\\demo.json",
    ):
        with pytest.raises(ValueError):
            ConnectorManifest.model_validate({**base_manifest, "config_file": bad_cfg})

    # Safe paths inside plugin_configs/ are accepted
    ok_m = ConnectorManifest.model_validate({**base_manifest, "config_file": "plugin_configs/demo-plugin.json"})
    assert ok_m.config_file == "plugin_configs/demo-plugin.json"

    # 2. validate_plugin_dir rejects escaping config_file
    evil_dir = tmp_path / "evil_plugin"
    evil_dir.mkdir()
    (evil_dir / "manifest.json").write_text(
        json.dumps({**base_manifest, "config_file": "browser_config.json"}),
        encoding="utf-8",
    )
    val = PluginManager.validate_plugin_dir(evil_dir)
    assert val["ok"] is False

    # 3. Symlink inside plugin_configs/ pointing to ../browser_config.json MUST be rejected (HTTP 400)
    hub_dir = tmp_path / "hub_p1_5"
    HubStore(hub_dir)
    browser_cfg = hub_dir / "browser_config.json"
    browser_cfg.write_text(json.dumps({"blocked_domains": ["secret.bank.example"]}), encoding="utf-8")

    good_src = tmp_path / "good_plugin"
    good_src.mkdir()
    (good_src / "manifest.json").write_text(json.dumps(base_manifest), encoding="utf-8")

    pm = PluginManager(hub_dir)
    pm.install_from_local_dir(good_src)
    (hub_dir / "plugin_configs").mkdir(parents=True, exist_ok=True)
    sym_cfg = hub_dir / "plugin_configs" / "demo-plugin.json"
    sym_cfg.symlink_to(browser_cfg)

    with pytest.raises(ValueError, match="symlink"):
        pm.resolve_config_path(ConnectorManifest.model_validate(base_manifest))

    client = TestClient(create_workbench_app(hub_dir))
    assert client.get("/api/plugins/demo-plugin/config").status_code == 400
    assert (
        client.post(
            "/api/plugins/demo-plugin/config",
            json={"config": {"blocked_domains": []}},
        ).status_code
        == 400
    )
    # browser_config.json MUST remain untouched
    assert json.loads(browser_cfg.read_text(encoding="utf-8")) == {"blocked_domains": ["secret.bank.example"]}


# ---------------- P1-10: Markdown-First Workbench Read/Write Parity ----------------


def test_p1_10_markdown_first_workbench_read_write_parity_and_no_archived_leak(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_p1_10"
    store = HubStore(hub_dir)
    ms = MarkdownMemoryStore(memory_root_dir(hub_dir))
    ms.reindex_toc()

    # Seed a stale SQLite-only memory to verify Markdown-First surfaces do NOT leak SQLite ghosts!
    raw_seed = store.ingest_event(
        RawEventIn(
            source="notes.manual",
            kind="note",
            t_start=now_ms() - 5000,
            actor="self",
            project="proj-alpha",
            content={"title": "Stale SQLite Seed", "text": "Legacy SQLite ghost text"},
            provenance=Provenance(connector="manual", source_id="seed-1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    raw_id = raw_seed["event"]["id"]

    app = create_workbench_app(hub_dir)
    client = TestClient(app)

    # 1. Create a card in Memory Atlas (Markdown-First)
    r_create = client.post(
        "/api/v2/md-memory/cards",
        json={
            "title": "Prefer Bun for Local Tooling",
            "body": "Always use Bun when running lightweight frontend scripts in proj-alpha.",
            "kind": "preference",
            "project": "proj-alpha",
            "evidence_ids": [raw_id],
        },
    )
    assert r_create.status_code == 201
    card = r_create.json()["card"]
    card_id = card["id"]

    # 2. Card MUST immediately appear in ⌘K search, timeline, today pulse, onboarding, and nudges!
    r_cmd = client.get("/api/command/search", params={"q": "Bun"})
    assert r_cmd.status_code == 200
    assert any(it["id"] == card_id for it in r_cmd.json()["items"])

    r_tl = client.get("/api/timeline/memory", params={"range": "all", "kind": "all"})
    assert r_tl.status_code == 200
    tl_data = r_tl.json()
    assert any(it["id"] == card_id for it in tl_data["items"])
    assert tl_data["summary"]["memories_active"] >= 1

    r_pulse = client.get("/api/v1/today/pulse")
    assert r_pulse.status_code == 200
    pulse = r_pulse.json()
    assert pulse["recall"]["active_memories"] >= 1
    assert any(it["id"] == card_id for it in pulse["echoes"])
    assert any(it["id"] == card_id for it in pulse["recent_memories"])
    assert any(it["id"] == card_id for it in pulse["recent_feed"])

    r_ob = client.get("/api/v1/onboarding/state")
    assert r_ob.status_code == 200
    assert r_ob.json()["summary"]["active_memories"] >= 1
    assert r_ob.json()["completed"] is True

    signals = _collect_local_value_signals(hub_dir, store)
    assert signals["active_memories"] >= 1

    # 3. Archive the card -> MUST disappear from ALL 5 read surfaces (including cached today pulse!)
    r_arch = client.post(
        "/api/v2/md-memory/card/archive",
        json={"card_id_or_path": card_id, "status": "archived", "reason": "No longer used",
              "expected_sha256": card["sha256"]},
    )
    assert r_arch.status_code == 200

    assert all(it["id"] != card_id for it in client.get("/api/command/search", params={"q": "Bun"}).json()["items"])
    assert all(it["id"] != card_id for it in client.get("/api/timeline/memory", params={"range": "all"}).json()["items"])
    pulse_after = client.get("/api/v1/today/pulse").json()
    assert all(it["id"] != card_id for it in pulse_after["echoes"])
    assert all(it["id"] != card_id for it in pulse_after["recent_memories"])
    assert all(it["id"] != card_id for it in pulse_after["recent_feed"])
    assert pulse_after["recall"]["active_memories"] == 0
    assert client.get("/api/v1/onboarding/state").json()["summary"]["active_memories"] == 0
    assert _collect_local_value_signals(hub_dir, store)["active_memories"] == 0

    # 4. Owner actions write shareable cards directly to MarkdownMemoryStore.
    # 4a. POST /api/timeline/memory/create
    r_tl_new = client.post(
        "/api/timeline/memory/create",
        json={
            "target_type": "preference",
            "title": "Timeline Mirrored Rule",
            "body": "Keep SQL queries parameterized across all endpoints.",
            "project": "proj-alpha",
            "scope": "project",
            "privacy_tier": "shareable",
        },
    )
    assert r_tl_new.status_code == 200
    assert r_tl_new.json().get("md_card_id") == r_tl_new.json()["id"]

    # 4b. POST /api/channels/source/event/promote
    r_prom = client.post(
        "/api/channels/source/event/promote",
        json={
            "event_id": raw_id,
            "target_type": "fact",
            "title": "Promoted Channel Insight",
            "body": "Channel promotion should immediately populate Memory Atlas.",
            "project": "proj-alpha",
            "scope": "project",
            "privacy_tier": "shareable",
        },
    )
    assert r_prom.status_code == 200
    assert r_prom.json().get("md_card_id") == r_prom.json()["id"]

    # 4c. POST /api/channels/chat/distill
    r_dist = client.post(
        "/api/channels/chat/distill",
        json={
            "items": [
                {
                    "target_type": "decision",
                    "title": "Distilled Architecture Decision",
                    "body": "Adopt pure-Markdown Memory Atlas as default Workbench memory view.",
                    "project": "proj-alpha",
                    "scope": "project",
                    "privacy_tier": "shareable",
                    "evidence_ids": [raw_id],
                }
            ]
        },
    )
    assert r_dist.status_code == 200
    assert r_dist.json()["created"][0].get("md_card_id") == r_dist.json()["created"][0]["id"]

    # 4d. local_only promotion MUST NOT leak into shared MarkdownMemoryStore (not even as archived stubs)
    with store._tx(False) as conn:
        raw_before = conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0]
    r_priv = client.post(
        "/api/timeline/memory/create",
        json={
            "target_type": "manual",
            "title": "Private Local Only Secret Note",
            "body": "Never enter shared storage or silently change visibility.",
            "scope": "global",
            "privacy_tier": "local_only",
        },
    )
    assert r_priv.status_code == 403
    assert "受保护" in r_priv.json()["detail"]

    r_priv_prom = client.post(
        "/api/channels/source/event/promote",
        json={
            "event_id": raw_id,
            "target_type": "fact",
            "title": "Local Only Promoted Event",
            "body": "Reject even when the source event is shareable.",
            "project": "proj-alpha",
            "scope": "project",
            "privacy_tier": "local_only",
        },
    )
    assert r_priv_prom.status_code == 403
    assert "受保护" in r_priv_prom.json()["detail"]
    with store._tx(False) as conn:
        assert conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0] == raw_before
        for table in ("memories", "decisions", "memories_fts", "decisions_fts"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0

    # One card per successful action. Private submissions leave no active or archived stubs.
    md_cards = client.get("/api/v2/md-memory/cards").json()["items"]
    assert len(md_cards) == 3
    md_by_id = {c["id"]: c for c in md_cards}
    assert set(md_by_id.keys()) == {
        r_tl_new.json()["id"],
        r_prom.json()["id"],
        r_dist.json()["created"][0]["id"],
    }
    assert all(not c["rel_path"].endswith("_2.md") for c in md_cards)
    md_titles = {c["title"] for c in md_cards}
    assert md_titles == {
        "Timeline Mirrored Rule",
        "Promoted Channel Insight",
        "Distilled Architecture Decision",
    }
    all_disk_cards = ms.list_cards(include_archived=True)
    assert {c.id for c in all_disk_cards} == set(md_by_id) | {card_id}

    # 5. compute_today_pulse MUST chunk > 1000 evidence IDs across active Markdown cards (no SQLite 999-var limit crash)
    many_ev_ids = [raw_id]
    with store.batch_write():
        for i in range(1050):
            raw = store.ingest_event(RawEventIn(
                source="notes.manual", kind="note", t_start=now_ms(), actor="self",
                content={"title": "Chunk test", "text": f"Additional note {i}"},
                provenance=Provenance(connector="manual", source_id=f"chunk-{i}"),
                privacy=Privacy(tier="shareable"),
            ))
            many_ev_ids.append(raw["event"]["id"])
    ms.upsert_card(
        title="High Evidence Volume Card",
        body="References more than 1000 evidence IDs to verify SQLite IN-clause chunking.",
        kind="fact",
        project="proj-alpha",
        evidence_ids=many_ev_ids,
        reindex=True,
    )
    with store._tx(False) as conn:
        big_pulse = compute_today_pulse(conn, data_dir=hub_dir)
    hi_item = next(it for it in big_pulse["recent_feed"] if it["title"] == "High Evidence Volume Card")
    assert hi_item["evidence_count"] == len(many_ev_ids)
    assert hi_item["primary_source"] == "notes.manual"


# ---------------- P2-5: MCP stdio handshake burst buffering ----------------


def test_p2_5_mcp_stdio_handshake_burst_replies_no_select_buffering_deadlock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Emit all 3 JSON-RPC replies in one write() burst and block on stdin; must finish well under timeout."""
    fake_mcp = tmp_path / "fake_mcp_burst.py"
    fake_mcp.write_text(
        "\n".join(
            [
                "import json, sys",
                "for _ in range(4):",
                "    sys.stdin.readline()",
                "burst = '\\n'.join([",
                "    json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': {'protocolVersion': '2024-11-05', 'serverInfo': {'name': 'raw-memory'}}}),",
                "    json.dumps({'jsonrpc': '2.0', 'id': 2, 'result': {'tools': [{'name': 'recall_memory'}, {'name': 'remember'}]}}),",
                "    json.dumps({'jsonrpc': '2.0', 'id': 3, 'result': {'resources': []}}),",
                "]) + '\\n'",
                "sys.stdout.write(burst)",
                "sys.stdout.flush()",
                "# Stay open waiting on stdin (triggers select+TextIOWrapper deadlock if buffered!)",
                "sys.stdin.read()",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        agent_connect,
        "resolve_mcp_command",
        lambda data_dir, profile="compact": (sys.executable, [str(fake_mcp)], True),
    )

    t0 = time.monotonic()
    res = agent_connect.test_mcp_stdio_handshake(tmp_path, profile="compact", timeout_s=4.0)
    elapsed = time.monotonic() - t0
    assert res["ok"] is True, res
    assert res["tool_count"] == 2
    assert res["tool_names"] == ["recall_memory", "remember"]
    assert elapsed < 2.5, f"Handshake stalled for {elapsed:.2f}s (buffering deadlock regression)"


# ---------------- P2-6: L6 Corrupt JSON Backup, Atomic Writes & L11 Tempdir ----------------


def test_p2_6_l6_corrupt_json_backups_atomic_writes_and_l11_tempdir_healing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. workbench_feed_diffs._load_review_state backs up corrupt JSON
    hub_dir = tmp_path / "hub_l6"
    store = HubStore(hub_dir)
    review_path = hub_dir / "today_review_state.json"
    review_path.write_text("{corrupt-review-json", encoding="utf-8")
    loaded_review = _load_review_state(store)
    assert loaded_review == {"acknowledged_through_ms": 0, "acknowledged_ids": []}
    assert list(hub_dir.glob("today_review_state.json.corrupt-*"))

    # 2. app_update._read_cache backs up corrupt JSON
    cache_path = hub_dir / "update_check_cache.json"
    cache_path.write_text("{corrupt-cache-json", encoding="utf-8")
    loaded_cache = _read_cache(hub_dir)
    assert loaded_cache == {}
    assert list(hub_dir.glob("update_check_cache.json.corrupt-*"))

    # 3. workbench.py uses atomic_write_json for personal_bench_v1_result.json
    wb_src = (_REPO_ROOT / "packages/eval/src/context_eval/workbench.py").read_text(encoding="utf-8")
    assert "atomic_write_json(p_res_path, data)" in wb_src
    assert "p_res_path.write_text(" not in wb_src

    # 4. L11: workbench_ai_capture self-heals stale TMPDIR before TemporaryDirectory
    stale_tmp = tmp_path / "vanished_tmpdir_l11"
    monkeypatch.setenv("TMPDIR", str(stale_tmp))
    monkeypatch.setattr(tempfile, "tempdir", str(stale_tmp))
    client = TestClient(create_workbench_app(hub_dir))
    r_arc = client.post(
        "/api/channels/ai_chat/archive/coverage",
        content=b"[]",
        headers={"Content-Type": "application/octet-stream"},
    )
    # Must NOT fail with 500 FileNotFoundError on stale TMPDIR
    assert r_arc.status_code != 500
    assert os.environ.get("TMPDIR") != str(stale_tmp)
    assert Path(tempfile.gettempdir()).is_dir()


# ---------------- P2-7 & P2-8: Ecosystem Manifests, Skills & Web Deprecation ----------------


def test_p2_7_p2_8_plugin_manifest_deeplinks_curator_skill_and_web_readme() -> None:
    # Validate the plugin's destinations against the actual view markup.
    # The JSDOM test exercises route restoration for each of these links.
    html = (_REPO_ROOT / "packages/eval/src/context_eval/workbench_assets/index.html").read_text(encoding="utf-8")
    valid_tabs = set(re.findall(r'<section\b[^>]*\bid="tab-([^"]+)"', html))

    plugin_json = json.loads((_REPO_ROOT / "plugins/context-hub/plugin.json").read_text(encoding="utf-8"))
    assert "7-tool compact JIT MCP" in plugin_json["description"]
    assert "<=200-line" in plugin_json["description"]
    assert plugin_json["deeplinks"]
    for name, route in plugin_json["deeplinks"].items():
        tab = route.removeprefix("/#/").split("/")[0].split("?")[0]
        assert tab in valid_tabs, f"Dead deeplink {name!r}: {route!r} not in valid tabs {sorted(valid_tabs)}"

    mcp_raw = (_REPO_ROOT / "plugins/context-hub/mcp.json").read_text(encoding="utf-8")
    assert "<PATH_TO_CONTEXT_INSTRUMENTALITY_REPO>" not in mcp_raw
    assert ":8765" in mcp_raw

    readme_raw = (_REPO_ROOT / "plugins/context-hub/README.md").read_text(encoding="utf-8")
    assert "--port 8741" not in readme_raw
    assert "--port 8765" in readme_raw

    recall_skill = (_REPO_ROOT / "plugins/context-hub/skills/context-recall/SKILL.md").read_text(encoding="utf-8")
    for dead in ("/#/timeline", "/#/episodes/", "/#/projects/", "/#/artifacts/", "/#/curator"):
        assert dead not in recall_skill

    repo_curator = (_REPO_ROOT / "skills/context-curator/SKILL.md").read_text(encoding="utf-8")
    bundled_curator = (
        _REPO_ROOT / "packages/hub/src/context_hub/bundled_skills/context-curator/SKILL.md"
    ).read_text(encoding="utf-8")
    assert repo_curator == bundled_curator
    assert "硬上限 `<= 200` 行" in repo_curator
    assert "硬上限 `<= 50` 行" not in repo_curator

    # Legacy Phase 2 React/Vite SPA (`web/`) has been retired in favor of workbench_assets/
    assert not (_REPO_ROOT / "web").exists()


# ---------------- P3-9, P3-10, P3-11: Voice Count, Feedback URL & Core Neutrality ----------------


def test_p3_9_10_11_voice_visibility_feedback_url_and_core_neutrality(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_p3"
    store = HubStore(hub_dir)
    store.ingest_event(
        RawEventIn(
            source="voice",
            kind="transcript",
            t_start=now_ms() - 2000,
            actor="self",
            content={"title": "Voice Note", "text": "Voice recording counted as core source."},
            provenance=Provenance(connector="record-for-agent", source_id="voice-p3-1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    snap = agent_connect.build_agent_visibility_snapshot(hub_dir)
    assert snap["raw_shareable"] == 1
    assert snap["connector_shareable"] == 0

    # P3-10: record_feedback_history strictly accepts https://github.com/ ONLY
    client = TestClient(create_workbench_app(hub_dir))
    r_http = client.post(
        "/api/feedback/history",
        json={
            "id": "fb_http_blocked",
            "category": "bug",
            "summary": "Arbitrary HTTP URL must be dropped",
            "github_issue_url": "http://evil.example/phish",
            "source": "in-app",
        },
    )
    assert r_http.status_code == 200
    assert r_http.json()["item"]["github_issue_url"] == ""

    r_gh = client.post(
        "/api/feedback/history",
        json={
            "id": "fb_gh_ok",
            "category": "bug",
            "summary": "Valid GitHub HTTPS URL",
            "github_issue_url": "https://github.com/rawmemory/raw-memory/issues/99",
            "source": "in-app",
        },
    )
    assert r_gh.status_code == 200
    assert r_gh.json()["item"]["github_issue_url"] == "https://github.com/rawmemory/raw-memory/issues/99"

    core_js = (
        _REPO_ROOT / "packages/eval/src/context_eval/workbench_assets/core.js"
    ).read_text(encoding="utf-8")
    assert "safeExternalUrl(res.githubIssueUrl)" in core_js
    assert "safeExternalUrl(h.github_issue_url)" in core_js
    assert "https://github.com/rawmemory/raw-memory/issues/new" in core_js

    # P3-11: Zero residual WeChat-specific identifiers or UI strings in core Workbench Python/JS/CSS
    residual_re = re.compile(
        r"(?:wx_art_|wx_surface_|公众号|wxSurface|wxFeeds|wxSelectedFeedId|wxMidList|wxPaste|wx-article-body)"
    )
    eval_root = _REPO_ROOT / "packages/eval/src/context_eval"
    for p in [*eval_root.glob("*.py"), *(eval_root / "workbench_assets").iterdir()]:
        if not p.is_file():
            continue
        m = residual_re.search(p.read_text(encoding="utf-8"))
        assert m is None, f"Residual platform identifier in {p.relative_to(_REPO_ROOT)}: {m.group(0)!r}"
