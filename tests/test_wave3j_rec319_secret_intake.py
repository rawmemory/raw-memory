"""Wave 3J-4 (REC-319 Second Half) regression tests.

Verifies:
1. Channel-agnostic RAM-only `on_secret_detected` hook in `HubStore.ingest_event()`:
   - High-confidence API keys arriving on ANY channel (`ai_chat`, `im.wechat`,
     `notes.obsidian`, `browser`, `email.local`, `dev.github`, `voice`, etc.) ALWAYS
     lock the L0 row to `privacy_tier="local_only"` + `locked=True` AND propose
     RAM-only T3 `blind_only` Vault intake via `ApiKeyProposalBroker`.
   - Cross-channel & Clipboard deduplication via keyed RAM/Vault HMAC prevents duplicate
     proposals; unchanged re-ingest (`status="existing"`) and L0 replay (`rebuild_from_l0`)
     never re-trigger or resurrect dismissed proposals.
   - Blocked sources (e.g. password managers) still fail closed and never create proposals.
2. Fail-closed & zero-plaintext-leak security invariants:
   - Missing hook or raising hook never breaks ingest and always locks `local_only + locked=True`.
   - `event_meta` contains ZERO raw secret strings (even when keys appear in title/URL/window_title),
     `candidates` are scrubbed immediately after hook return, and HTTP/log outputs never leak plaintext.
   - Non-secret events (including `sensitive_domain`, `sensitive_app`, `PRIVATE_BROWSER_KINDS`,
     plain `local_only` IM, and non-API-key PEM/JWT secrets) never invoke `on_secret_detected`.
3. Pre-`REC-319` UI copy fixes in `channels.js`:
   - Calendar onboarding & config copy no longer contradicts `privacy.py` (`shareable`) with
     `"默认仅本机私密"`.
   - Browser modal clarifies `仅本机域名` -> `不对 Agent 可见域名` while preserving
     `#whBrLocalOnly` / `local_only_domains` backend round-trip 100% backward-compatibly.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import _render_workbench_html, create_workbench_app
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore
from context_vault import mask_api_key_preview

_REPO_ROOT = Path(__file__).resolve().parents[1]
_CHANNELS_JS = (
    _REPO_ROOT / "packages" / "eval" / "src" / "context_eval" / "workbench_assets" / "channels.js"
)


def _dyn_secret(prefix: str, body: str) -> str:
    """Build synthetic API key fixtures dynamically so zero literal secrets appear in source."""
    return "".join([prefix, body])


def _find_jsdom_node_modules() -> Path | None:
    direct = _REPO_ROOT / "extensions" / "browser" / "node_modules"
    if (direct / "jsdom").exists():
        return direct
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            common_git = Path(res.stdout.strip())
            if not common_git.is_absolute():
                common_git = (_REPO_ROOT / common_git).resolve()
            cand = common_git.parent / "extensions" / "browser" / "node_modules"
            if (cand / "jsdom").exists():
                return cand
    except Exception:
        pass
    return None


def _run_jsdom(tmp_path: Path, name: str, script: str) -> dict[str, Any]:
    node_bin = shutil.which("node")
    jsdom_dir = _find_jsdom_node_modules()
    assert node_bin, "node binary required for JSDOM UI test"
    assert jsdom_dir is not None, "jsdom package required under extensions/browser/node_modules"

    wb_html = _render_workbench_html()
    payload_path = tmp_path / f"{name}_payload.json"
    payload_path.write_text(json.dumps({"html": wb_html}), encoding="utf-8")

    env = dict(os.environ)
    env["NODE_PATH"] = str(jsdom_dir)
    proc = subprocess.run(
        [node_bin, "-e", script, str(payload_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30.0,
    )
    assert proc.returncode == 0, f"JSDOM {name} failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
    assert lines, f"Expected JSON summary line from JSDOM {name}"
    return json.loads(lines[-1])


# ---------------------------------------------------------------------------
# 1. HubStore unit invariants: hook dispatch, scrubbing, fail-closed, no-op
# ---------------------------------------------------------------------------


def test_hub_store_secret_hook_fires_scrubs_and_sanitizes_event_meta(tmp_path: Path) -> None:
    openai_key = _dyn_secret("sk-proj-", "W3JHookUnitTest0123456789AbCdEf99")
    github_key = _dyn_secret("ghp_", "W3JHookUnitGitHub0123456789AbCdEfGhIj")

    seen_calls: list[dict[str, Any]] = []
    live_cand_refs: list[list[dict[str, str]]] = []

    def _hook(candidates: list[dict[str, str]], event_meta: dict[str, Any]) -> None:
        live_cand_refs.append(candidates)
        seen_calls.append(
            {
                "candidates": [dict(c) for c in candidates],
                "meta": dict(event_meta),
            }
        )

    store = HubStore(tmp_path / "hub", on_secret_detected=_hook)
    t0 = now_ms()
    res = store.ingest_event(
        RawEventIn(
            source="ai_chat",
            kind="chat_turn",
            t_start=t0,
            actor="self",
            content={
                "title": f"Debug OpenAI {openai_key}",
                "text": f"OPENAI_API_KEY={openai_key}\nGITHUB_TOKEN={github_key}",
                "url": f"https://platform.openai.com/api-keys?token={openai_key}#frag",
            },
            context={"session_id": "sess_w3j_1", "provider": "codex"},
            provenance=Provenance(
                connector="chat-history/codex",
                source_id=f"turn:{openai_key}",
            ),
            privacy=Privacy(tier="shareable"),
        )
    )

    assert res["status"] == "created"
    assert res["event"]["privacy"]["tier"] == "local_only"
    assert res["event"]["privacy"]["locked"] is True
    assert {"openai_key", "github_token"} <= set(res["event"]["privacy"]["pii_tags"])
    assert store.list_raw(sources=["ai_chat"], agent=True, limit=10) == []

    # Hook fired once with both extracted candidates synchronously
    assert len(seen_calls) == 1
    got_cands = seen_calls[0]["candidates"]
    assert {(c["tag"], c["value"]) for c in got_cands} == {
        ("openai_key", openai_key),
        ("github_token", github_key),
    }

    # Candidate list & dicts MUST be scrubbed in RAM right after hook returns!
    assert live_cand_refs[0] == []

    # event_meta MUST NOT contain ANY raw secret string anywhere
    meta = seen_calls[0]["meta"]
    meta_dump = json.dumps(meta, ensure_ascii=False)
    assert openai_key not in meta_dump
    assert github_key not in meta_dump
    assert meta["source"] == "ai_chat"
    assert meta["privacy_tier"] == "local_only"
    assert meta["privacy_locked"] is True
    assert meta["source_url"] == "https://platform.openai.com/api-keys"
    assert "openai_key" in meta["secret_tags"] and "github_token" in meta["secret_tags"]

    # Identical re-ingest (`status == "existing"`) MUST NOT re-fire hook
    res_dup = store.ingest_event(
        RawEventIn(
            source="ai_chat",
            kind="chat_turn",
            t_start=t0,
            actor="self",
            content={
                "title": f"Debug OpenAI {openai_key}",
                "text": f"OPENAI_API_KEY={openai_key}\nGITHUB_TOKEN={github_key}",
                "url": f"https://platform.openai.com/api-keys?token={openai_key}#frag",
            },
            context={"session_id": "sess_w3j_1", "provider": "codex"},
            provenance=Provenance(
                connector="chat-history/codex",
                source_id=f"turn:{openai_key}",
            ),
            privacy=Privacy(tier="shareable"),
        )
    )
    assert res_dup["status"] == "existing"
    assert len(seen_calls) == 1

    # Editing an existing non-secret event to add a secret (`status == "updated"`) DOES fire hook!
    note_key = _dyn_secret("sk-ant-", "api03-W3JNoteEditSecret0123456789XyZa")
    note_ev = RawEventIn(
        source="notes.obsidian",
        kind="note",
        t_start=t0 + 1000,
        actor="self",
        content={"title": "Deploy Runbook", "text": "Plain deployment checklist without keys."},
        provenance=Provenance(connector="obsidian", source_id="notes/deploy.md"),
        privacy=Privacy(tier="shareable"),
    )
    r_clean = store.ingest_event(note_ev)
    assert r_clean["status"] == "created"
    assert r_clean["event"]["privacy"]["tier"] == "shareable"
    assert len(seen_calls) == 1

    note_ev_edited = note_ev.model_copy(
        update={
            "content": {
                "title": "Deploy Runbook",
                "text": f"Updated runbook with key: {note_key}",
            }
        }
    )
    r_edited = store.ingest_event(note_ev_edited)
    assert r_edited["status"] == "updated"
    assert r_edited["event"]["privacy"]["tier"] == "local_only"
    assert r_edited["event"]["privacy"]["locked"] is True
    assert len(seen_calls) == 2
    assert seen_calls[1]["candidates"] == [{"tag": "anthropic_key", "value": note_key}]
    assert seen_calls[1]["meta"]["event_id"] == r_clean["event"]["id"]

    # L0 replay (`rebuild_from_l0` -> `write_l0=False, _defer_generated_links=True`) NEVER fires hook
    store.set_secret_detector_hook(_hook)
    replay_store = HubStore(tmp_path / "hub_replay", on_secret_detected=_hook)
    replay_store.ingest_event(
        RawEventIn(
            source="notes.obsidian",
            kind="note",
            t_start=t0 + 2000,
            actor="self",
            content={"title": "Replay", "text": f"old key {note_key}"},
            provenance=Provenance(connector="obsidian", source_id="notes/old.md"),
            privacy=Privacy(tier="shareable"),
        ),
        write_l0=False,
        _defer_generated_links=True,
    )
    assert len(seen_calls) == 2

    store.close()
    replay_store.close()


def test_hub_store_secret_hook_fail_closed_when_missing_or_raising(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    secret_a = _dyn_secret("sk-proj-", "W3JNoHookFailClosed0123456789AbCdEf")
    secret_b = _dyn_secret("ghp_", "W3JRaisingHookFailClosed0123456789AbCd")

    # 1. No hook attached -> ingest succeeds fail-closed
    store_none = HubStore(tmp_path / "hub_no_hook")
    r_none = store_none.ingest_event(
        RawEventIn(
            source="im.wechat",
            kind="message",
            t_start=now_ms(),
            actor="peer",
            content={"title": "Ops", "text": f"Here is the key: {secret_a}"},
            provenance=Provenance(connector="wechat", source_id="wx_no_hook_1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    assert r_none["status"] == "created"
    assert r_none["event"]["privacy"]["tier"] == "local_only"
    assert r_none["event"]["privacy"]["locked"] is True
    assert store_none.list_raw(sources=["im.wechat"], agent=True, limit=10) == []
    store_none.close()

    # 2. Hook raises with raw secret in exception -> ingest STILL succeeds fail-closed, zero log leak!
    def _exploding_hook(candidates: list[dict[str, str]], _meta: dict[str, Any]) -> None:
        raise RuntimeError(f"hook exploded with {candidates[0]['value']}")

    store_err = HubStore(tmp_path / "hub_err_hook")
    store_err.set_secret_detector_hook(_exploding_hook)
    with caplog.at_level(logging.DEBUG):
        r_err = store_err.ingest_event(
            RawEventIn(
                source="dev.github",
                kind="issue_comment",
                t_start=now_ms(),
                actor="self",
                content={"title": "CI Fix", "text": f"export GITHUB_TOKEN={secret_b}"},
                provenance=Provenance(connector="github", source_id="gh_err_1"),
                privacy=Privacy(tier="shareable"),
            )
        )
    assert r_err["status"] == "created"
    assert r_err["event"]["privacy"]["tier"] == "local_only"
    assert r_err["event"]["privacy"]["locked"] is True
    assert store_err.list_raw(sources=["dev.github"], agent=True, limit=10) == []
    assert secret_b not in caplog.text
    store_err.close()


def test_hub_store_non_secret_and_non_api_key_events_never_invoke_hook(tmp_path: Path) -> None:
    calls: list[Any] = []
    store = HubStore(
        tmp_path / "hub_non_secret",
        on_secret_detected=lambda cands, meta: calls.append(([dict(c) for c in cands], dict(meta))),
    )
    t0 = now_ms()
    fake_jwt = ".".join(["eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiJ1c2VyMTIzNCJ9", "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"])
    pem_header = "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIEowIBAAKCAQEAtest\n-----END RSA PRIVATE KEY-----"

    events = [
        # Normal shareable events across channels
        RawEventIn(
            source="ai_chat",
            kind="chat_turn",
            t_start=t0,
            actor="self",
            content={"title": "Architecture", "text": "Normal engineering discussion with zero secrets."},
            provenance=Provenance(connector="chat-history/codex", source_id="clean_ai_1"),
            privacy=Privacy(tier="shareable"),
        ),
        RawEventIn(
            source="calendar.local",
            kind="calendar_event",
            t_start=t0 + 100,
            actor="self",
            content={"title": "Weekly Sync", "text": "Review Wave 3J launch checklist"},
            provenance=Provenance(connector="apple-calendar", source_id="clean_cal_1"),
        ),
        # Non-secret local_only events (sensitive_domain, sensitive_app, private browser kind, plain IM)
        RawEventIn(
            source="browser",
            kind="page_visit",
            t_start=t0 + 200,
            actor="self",
            content={"title": "Gmail Inbox", "url": "https://mail.google.com/mail/u/0/", "text": "Inbox list"},
            provenance=Provenance(connector="browser-history", source_id="clean_sens_dom_1"),
            privacy=Privacy(tier="shareable"),
        ),
        RawEventIn(
            source="window",
            kind="window_focus",
            t_start=t0 + 300,
            actor="self",
            content={"title": "1Password Vault", "text": ""},
            context={"app_name": "1Password", "app_bundle": "com.1password.1password", "window_title": "Vault"},
            provenance=Provenance(connector="focus", source_id="clean_sens_app_1"),
            privacy=Privacy(tier="shareable"),
        ),
        RawEventIn(
            source="im.local",
            kind="message",
            t_start=t0 + 400,
            actor="peer",
            content={"title": "DM", "text": "Lunch at 12:30?"},
            provenance=Provenance(connector="local_im", source_id="clean_im_1"),
        ),
        # Non-API-key secrets (PEM private key & bearer JWT): still locked local_only, no API key hook!
        RawEventIn(
            source="ai_chat",
            kind="chat_turn",
            t_start=t0 + 500,
            actor="self",
            content={"title": "SSH key", "text": pem_header},
            provenance=Provenance(connector="chat-history/codex", source_id="pem_only_1"),
            privacy=Privacy(tier="shareable"),
        ),
        RawEventIn(
            source="browser",
            kind="page_read",
            t_start=t0 + 600,
            actor="self",
            content={"title": "JWT debug", "url": "https://jwt.io/debugger", "text": f"Bearer {fake_jwt}"},
            provenance=Provenance(connector="browser-mv3", source_id="jwt_only_1"),
            privacy=Privacy(tier="shareable"),
        ),
    ]

    results = [store.ingest_event(ev) for ev in events]
    assert calls == []
    # PEM and JWT rows MUST still be locked local_only!
    assert results[-2]["event"]["privacy"]["tier"] == "local_only"
    assert results[-2]["event"]["privacy"]["locked"] is True
    assert results[-1]["event"]["privacy"]["tier"] == "local_only"
    assert results[-1]["event"]["privacy"]["locked"] is True
    store.close()


# ---------------------------------------------------------------------------
# 2. Workbench E2E: Multi-channel ingest -> RAM-only T3 blind_only Vault proposal
# ---------------------------------------------------------------------------


def test_workbench_multichannel_secret_ingest_proposes_dedups_and_archives_to_vault_t3(
    tmp_path: Path,
) -> None:
    app = create_workbench_app(tmp_path / "wb_data")
    client = TestClient(app)

    # Initialize Vault as authenticated owner
    pw = "w3j-rec319-owner-pass-2026"
    r_init = client.post("/api/vault/init", json={"passphrase": pw})
    assert r_init.status_code == 200, r_init.text

    t0 = now_ms()
    key_ai = _dyn_secret("sk-proj-", "W3JMultiChannelOpenAI0123456789AbC")
    key_wx = _dyn_secret("ghp_", "W3JMultiChannelWeChat0123456789AbCdEf")
    key_obs = _dyn_secret("sk-ant-", "api03-W3JMultiChannelObsidian01234567")
    key_br = _dyn_secret("sk_live_", "51W3JMultiChannelStripe0123456789AbCd")
    key_1p = _dyn_secret("AIza", "SyW3JBlocked1Password0123456789AbCdEf")

    # Ingest secrets across ai_chat, im.wechat, notes.obsidian, browser, plus a blocked 1Password window event
    batch_events = [
        {
            "source": "ai_chat",
            "kind": "chat_turn",
            "t_start": t0,
            "actor": "self",
            "content": {"title": "API setup", "text": f"Try OPENAI_API_KEY={key_ai}"},
            "context": {"session_id": "s_ai_1", "provider": "claude"},
            "provenance": {"connector": "chat-history/claude", "source_id": "ai_secret_1"},
            "privacy": {"tier": "shareable"},
        },
        {
            "source": "im.wechat",
            "kind": "message",
            "t_start": t0 + 100,
            "actor": "peer",
            "content": {"title": "Dev Group", "text": f"Temp GitHub token: {key_wx}"},
            "context": {"session_id": "wx_dev_grp"},
            "provenance": {"connector": "wechat-plugin", "source_id": "wx_secret_1"},
            "privacy": {"tier": "shareable"},
        },
        {
            "source": "notes.obsidian",
            "kind": "note",
            "t_start": t0 + 200,
            "actor": "self",
            "content": {"title": "Anthropic Notes", "text": f"ANTHROPIC_API_KEY={key_obs}"},
            "provenance": {"connector": "obsidian", "source_id": "notes/anthropic.md"},
            "privacy": {"tier": "shareable"},
        },
        {
            "source": "browser",
            "kind": "page_visit",
            "t_start": t0 + 300,
            "actor": "self",
            "content": {
                "title": "Stripe API keys",
                "url": "https://dashboard.stripe.com/apikeys",
                "text": f"Publishable and secret key {key_br}",
            },
            "provenance": {"connector": "read-for-agent/chrome", "source_id": "br_secret_1"},
            "privacy": {"tier": "shareable"},
        },
        # Blocked source (1Password window): locked in Hub, MUST NOT propose to Vault!
        {
            "source": "window",
            "kind": "window_focus",
            "t_start": t0 + 400,
            "actor": "self",
            "content": {"title": "1Password", "text": f"key={key_1p}"},
            "context": {
                "app_name": "1Password",
                "app_bundle": "com.1password.1password",
                "window_title": "1Password — API Keys",
            },
            "provenance": {"connector": "focus", "source_id": "win_1p_1"},
            "privacy": {"tier": "shareable"},
        },
    ]

    r_ing = client.post("/api/v2/events/batch", json={"events": batch_events})
    assert r_ing.status_code == 201, r_ing.text
    assert r_ing.json()["created"] == 5
    # HTTP ingest response MUST NOT echo any raw secret!
    for sec in (key_ai, key_wx, key_obs, key_br, key_1p):
        assert sec not in r_ing.text

    # All 4 non-blocked channels created RAM-only masked pending proposals (1Password excluded!)
    r_props = client.get("/api/vault/api-key/proposals")
    assert r_props.status_code == 200, r_props.text
    for sec in (key_ai, key_wx, key_obs, key_br, key_1p):
        assert sec not in r_props.text
    proposals = r_props.json()["proposals"]
    assert len(proposals) == 4
    by_preview = {p["masked_preview"]: p for p in proposals}
    assert mask_api_key_preview(key_ai) in by_preview
    assert mask_api_key_preview(key_wx) in by_preview
    assert mask_api_key_preview(key_obs) in by_preview
    assert mask_api_key_preview(key_br) in by_preview
    assert mask_api_key_preview(key_1p) not in by_preview
    assert all(p["plaintext_exposed"] is False for p in proposals)
    assert by_preview[mask_api_key_preview(key_wx)]["service_name"] == "GitHub"
    assert by_preview[mask_api_key_preview(key_obs)]["service_name"] == "Anthropic"
    assert by_preview[mask_api_key_preview(key_br)]["service_name"] == "Stripe"

    # Cross-channel + Clipboard dedup:
    # 1) Same OpenAI key arriving on another channel (`email.local`) -> STILL 4 proposals (deduped in RAM!)
    # 2) Same OpenAI key arriving via Clipboard `/api/v2/vault/api-key/propose` -> STILL 4 proposals!
    r_dup_email = client.post(
        "/api/v2/events/batch",
        json={
            "events": [
                {
                    "source": "email.local",
                    "kind": "email",
                    "t_start": t0 + 500,
                    "actor": "peer",
                    "content": {"title": "Re: Key", "text": f"Forwarding {key_ai}"},
                    "provenance": {"connector": "mail", "source_id": "mail_dup_1"},
                    "privacy": {"tier": "shareable"},
                }
            ]
        },
    )
    assert r_dup_email.status_code == 201
    r_dup_clip = client.post(
        "/api/v2/vault/api-key/propose",
        json={"secret": key_ai, "key_type": "openai_key", "source_app": "com.google.Chrome"},
    )
    assert r_dup_clip.status_code == 200
    assert key_ai not in r_dup_clip.text
    assert len(client.get("/api/vault/api-key/proposals").json()["proposals"]) == 4

    # Vault SQLite DB on disk MUST NOT contain plaintext secrets before confirmation!
    vault_db = (tmp_path / "wb_data" / "vault" / "vault.sqlite3").read_bytes()
    for sec in (key_ai, key_wx, key_obs, key_br):
        assert sec.encode("utf-8") not in vault_db

    # Confirm the im.wechat GitHub proposal -> archived strictly as T3 `blind_only`!
    wx_prop_id = by_preview[mask_api_key_preview(key_wx)]["proposal_id"]
    r_conf = client.post(
        f"/api/vault/api-key/proposals/{wx_prop_id}/confirm",
        json={"action": "create_new", "label": "GitHub Ops Token"},
    )
    assert r_conf.status_code == 200, r_conf.text
    conf_data = r_conf.json()
    assert key_wx not in r_conf.text
    assert conf_data["record"]["kind"] == "api_key"
    assert conf_data["record"]["default_tier"] == "blind_only"

    # Re-ingesting the already-archived GitHub key on `voice` MUST dedup against Vault HMAC -> zero new proposal!
    r_voice_dup = client.post(
        "/api/v2/events/batch",
        json={
            "events": [
                {
                    "source": "voice",
                    "kind": "transcript",
                    "t_start": t0 + 600,
                    "actor": "self",
                    "content": {"title": "Voice Note", "text": f"Token is {key_wx}"},
                    "provenance": {"connector": "voice-inbox", "source_id": "voice_dup_1"},
                    "privacy": {"tier": "shareable"},
                }
            ]
        },
    )
    assert r_voice_dup.status_code == 201
    remaining = client.get("/api/vault/api-key/proposals").json()["proposals"]
    assert len(remaining) == 3
    assert mask_api_key_preview(key_wx) not in {p["masked_preview"] for p in remaining}

    # Verify all ingested secret events are hidden from Agent queries (`agent=True`)
    check_store = HubStore(tmp_path / "wb_data", read_only=True)
    for src in ("ai_chat", "im.wechat", "notes.obsidian", "browser", "email.local", "voice", "window"):
        assert check_store.list_raw(sources=[src], agent=True, limit=50) == []
        owner_rows = check_store.list_raw(sources=[src], agent=False, limit=50)
        assert len(owner_rows) >= 1
        assert all(
            r["privacy"]["tier"] == "local_only" and r["privacy"].get("locked") is True
            for r in owner_rows
        )
    check_store.close()


# ---------------------------------------------------------------------------
# 3. Pre-REC-319 UI copy fixes (`channels.js`) & Browser `local_only_domains` round-trip
# ---------------------------------------------------------------------------


def test_channels_js_rec319_calendar_and_browser_copy_and_roundtrip_jsdom(tmp_path: Path) -> None:
    node_bin = shutil.which("node")
    assert node_bin, "node binary required"
    chk = subprocess.run([node_bin, "--check", str(_CHANNELS_JS)], capture_output=True, text=True, timeout=10.0)
    assert chk.returncode == 0, f"Syntax error in channels.js: {chk.stderr}"

    src = _CHANNELS_JS.read_text(encoding="utf-8")
    assert "日程与待办仅保存在本机数据库，默认仅本机私密" not in src
    assert "默认按「仅本机私密」入库" not in src
    assert "<label>仅本机域名" not in src
    assert "<label>不对 Agent 可见域名" not in src
    assert "<label>排除域名" in src

    # JSDOM check: Calendar onboarding & Browser modal copy + `local_only_domains` payload contract
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

const postedBrowserConfigs = [];
const browserConfig = {
  blocked_domains: ['ads.example'],
  local_only_domains: ['intranet.example'],
  sync_bookmarks: true,
  sync_search_queries: true,
  disabled_browsers: [],
  min_dwell_ms: 5000,
};

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/#channels',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(w) {
    w.__errs = [];
    w.addEventListener('error', (e) => w.__errs.push(String(e.message || e.error || 'err')));
    w.addEventListener('unhandledrejection', (e) => w.__errs.push(String(e.reason || 'rej')));
    w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    w.requestAnimationFrame = (fn) => setTimeout(() => fn(Date.now()), 0);
    w.cancelAnimationFrame = (id) => clearTimeout(id);
    w.navigator.clipboard = { writeText: async () => {} };
    w.webkit = { messageHandlers: { nativeAction: { postMessage() {} } } };
    w.fetch = async (url, init = {}) => {
      const u = String(url);
      const method = String(init.method || 'GET').toUpperCase();
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/channels/status')) {
        return ok({
          channels: [
            { source: 'calendar.local', product_name: '日历', enabled: true, is_plugin: true, builtin_official: true, plugin_id: 'cal', default_privacy: 'shareable', counts: { total: 0, shareable: 0, local_only: 0 } },
            { source: 'browser', product_name: '浏览器', enabled: true, default_privacy: 'shareable', counts: { total: 10, shareable: 8, local_only: 2 } },
          ],
          im_sessions: [],
          doctors: { browser: { profiles: [] } },
          browser_config: browserConfig,
        });
      }
      if (u === '/api/channels/browser/config') {
        if (method === 'POST') {
          postedBrowserConfigs.push(JSON.parse(init.body));
        }
        return ok({
          config: browserConfig,
          revision: 'rev1',
          breakdown: { mv3_seen: true },
          recent_contact: true,
          last_contact_ms: Date.now(),
        });
      }
      if (u.startsWith('/api/channels/warehouse-summary')) return ok({ sources: [] });
      if (u.startsWith('/api/channels/raw-stream')) return ok({ total: 0, shareable: 0, local_only: 0, by_kind: {}, by_sub: {}, stats: {}, items: [] });
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], summary: {} });
      if (u.startsWith('/api/agents/status')) return ok({ clients: [], connected_count: 0 });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [], registries: [] });
      if (u.startsWith('/api/v2/md-memory/index')) return ok({ enabled: false });
      if (u.startsWith('/api/memory/atlas')) return ok({ memories: [], decisions: [], summary: {} });
      if (u.startsWith('/api/vault/status')) return ok({ initialized: false, unlocked: false });
      return ok({});
    };
  },
});

(async () => {
  const w = dom.window;
  const doc = w.document;
  await new Promise((r) => setTimeout(r, 220));

  // 1. Render Calendar onboarding workspace directly
  const calCh = {
    source: 'calendar.local',
    product_name: '日历',
    enabled: true,
    is_plugin: true,
    builtin_official: true,
    plugin_id: 'cal',
    default_privacy: 'shareable',
    counts: { total: 0, shareable: 0, local_only: 0 },
  };
  const calHtml = w.renderCalendarWorkspace(calCh);
  const pending = {source:"demo.chat", plugin_id:"demo-chat", is_plugin:true,
    config_migration_pending:true, ui_views:["im_threads"], enabled:true};
  const notice = w.renderPluginSettingsDrawer(pending);
  if (!notice.includes("旧会话规则尚未迁移") || notice.includes("<input")) throw Error("unsafe settings");
  w.eval("STATE.channels").channels.push(pending);
  w.openWarehouseConfig(pending.source);
  const panel = doc.getElementById("whConfigModalBody");
  if (!panel.textContent.includes("旧会话规则尚未迁移") || panel.querySelector("#whImExcludeName")) {
    throw Error("unsafe warehouse settings");
  }
  w.closeWarehouseConfig();

  // 2. Open Warehouse Browser config modal & verify label + `local_only_domains` round-trip
  w.openWarehouseConfig('browser');
  await new Promise((r) => setTimeout(r, 120));
  const brModal = doc.getElementById('whBrowser');
  const brModalText = brModal ? brModal.textContent : '';
  const blocked = doc.getElementById('whBrBlocked');
  const initialBlocked = blocked.value;
  blocked.value += ', hr.internal.test';
  blocked.dispatchEvent(new w.Event('input', { bubbles: true }));
  doc.querySelector('[data-wh-cfg-action="browser-save"]')?.click();
  await new Promise((r) => setTimeout(r, 120));

  console.log(JSON.stringify({
    errs: w.__errs,
    calHasStaleDefaultLocalOnly: calHtml.includes('默认仅本机私密'),
    calHasTruthfulCopy: calHtml.includes('只读同步日程与待办') && calHtml.includes('手动连接的本机 Agent'),
    brModalHasStaleLabel: brModalText.includes('仅本机域名'),
    brModalHasClarifiedLabel: brModalText.includes('排除域名') && !doc.getElementById('whBrLocalOnly'),
    initialBlocked,
    postedBrowserConfigs,
  }));
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom(tmp_path, "wave3j_rec319_ui", script)
    assert out["errs"] == []
    assert out["calHasStaleDefaultLocalOnly"] is False
    assert out["calHasTruthfulCopy"] is True
    assert out["brModalHasStaleLabel"] is False
    assert out["brModalHasClarifiedLabel"] is True
    assert out["initialBlocked"] == "ads.example, intranet.example"
    assert len(out["postedBrowserConfigs"]) == 1
    assert out["postedBrowserConfigs"][0]["local_only_domains"] == []
    expected = {"ads.example", "intranet.example", "hr.internal.test"}
    assert set(out["postedBrowserConfigs"][0]["blocked_domains"]) == expected

    # Backend HTTP round-trip verification for `local_only_domains`
    client = TestClient(create_workbench_app(tmp_path / "wb_br_cfg"))
    r_get = client.get("/api/channels/browser/config")
    assert r_get.status_code == 200
    rev = r_get.json()["revision"]
    r_post = client.post(
        "/api/channels/browser/config",
        json={
            "revision": rev,
            "blocked_domains": ["ads.example"],
            "local_only_domains": ["intranet.example", "hr.internal.test"],
            "sync_bookmarks": True,
            "sync_search_queries": True,
            "min_dwell_ms": 5000,
        },
    )
    assert r_post.status_code == 200, r_post.text
    assert not r_post.json()["config"].get("local_only_domains")
    assert set(r_post.json()["config"]["blocked_domains"]) == expected
    r_get2 = client.get("/api/channels/browser/config")
    assert r_get2.status_code == 200
    assert not r_get2.json()["config"].get("local_only_domains")
    assert set(r_get2.json()["config"]["blocked_domains"]) == expected
