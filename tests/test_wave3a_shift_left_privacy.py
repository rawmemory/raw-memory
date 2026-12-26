"""Wave 3A Shift-Left Privacy (REC-319) unit & integration tests.

Verifies:
1. Complete removal of `local_only_channels_enabled` secondary-release mechanism from
   `knowledge_cards.py` and `workbench_knowledge.py`, with safe legacy config upgrades
   and strict fail-closed handling (no `local_only` leaks to cards or cloud LLMs).
2. Shift-left single-layer capture gate in `browser.py`, `privacy.py`, and
   `NativeFocusSensor.swift`:
   - Approved non-sensitive browsing (`page_visit`, `search_query`, `bookmark`, `page_read`,
     including searches/articles that mention sensitive domain names in queries/paths)
     and non-sensitive window focus events default cleanly to `shareable`.
   - Password managers, incognito/private tabs, banking/auth URLs, sensitive domains,
     secrets/credentials, URL tokens, `PRIVATE_BROWSER_KINDS`, and sensitive apps remain
     strictly dropped, redacted, or quarantined (`local_only` + `locked`).
   - All `f42cca4c` security & threading guards are preserved 100%.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from context_collectors.browser import (
    _CHROMIUM_EPOCH_OFFSET_MS,
    BrowserHistoryCollector,
    BrowserProfileSource,
    _is_noise_url,
    _is_sensitive_browser_url,
    _privacy_for_url,
)
from context_collectors.runtime import DirectHubSink, HubCheckpointStore, run_collector
from context_eval.workbench import create_workbench_app
from context_hub import knowledge_cards, privacy
from context_hub.knowledge_cards import (
    DEFAULT_KNOWLEDGE_CONFIG,
    KnowledgeCardStore,
    load_knowledge_config,
    save_knowledge_config,
)
from context_hub.models import Privacy, PrivacyRuleIn, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore

REPO_ROOT = Path(__file__).resolve().parents[1]
FOCUS_SWIFT_PATH = REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp/NativeFocusSensor.swift"


def _synth_anthropic_key() -> str:
    return "-".join(["sk", "ant", "api03", "A" * 32])


def _synth_github_token() -> str:
    return "_".join(["ghp", "B" * 36])


def _synth_aws_key() -> str:
    return "AKIA" + "C" * 16


# ---------------------------------------------------------------------------
# 1. Knowledge Cards & Workbench API — Remove `local_only_channels_enabled`
# ---------------------------------------------------------------------------


def test_knowledge_config_omits_legacy_secondary_release_and_upgrades_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "local_only_channels_enabled" not in DEFAULT_KNOWLEDGE_CONFIG
    assert "local_only_title_allowlist" not in DEFAULT_KNOWLEDGE_CONFIG
    assert "allow_local_only" not in DEFAULT_KNOWLEDGE_CONFIG

    # Legacy on-disk knowledge_config.json with secondary-release keys enabled must load safely
    cfg_path = tmp_path / "knowledge_config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "enabled": True,
                "daily_llm_budget": 5,
                "local_only_channels_enabled": True,
                "local_only_title_allowlist": ["核心私密讨论群", "私人备忘"],
                "allow_local_only": True,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    loaded = load_knowledge_config(tmp_path)
    assert loaded["daily_llm_budget"] == 5
    assert "local_only_channels_enabled" not in loaded
    assert "local_only_title_allowlist" not in loaded
    assert "allow_local_only" not in loaded

    # Even malformed legacy values in old config must not crash loader
    cfg_path.write_text(
        json.dumps(
            {
                "daily_llm_budget": 6,
                "local_only_channels_enabled": {"legacy": "object"},
                "local_only_title_allowlist": "not-a-list",
            }
        ),
        encoding="utf-8",
    )
    loaded2 = load_knowledge_config(tmp_path)
    assert loaded2["daily_llm_budget"] == 6
    assert "local_only_channels_enabled" not in loaded2

    # Ingest one substantive local_only episode (matching legacy allowlist title) + one shareable episode
    store = HubStore(tmp_path)
    base = now_ms() - 120 * 60_000
    for idx in range(3):
        store.ingest_event(
            RawEventIn(
                source="im.local",
                kind="message",
                t_start=base + idx * 30_000,
                t_end=base + idx * 30_000,
                actor="self",
                content={
                    "title": "核心私密讨论群",
                    "text": (
                        f"第 {idx + 1} 条高价值私密复盘：架构结论必须严格遵守本地隔离原则，"
                        "绝不能因为旧配置里的 secondary release 开关而泄露到知识卡片或云端模型。"
                    )
                    * 3,
                },
                provenance=Provenance(connector="local_im", source_id=f"rec319_priv_{idx}"),
                privacy=Privacy(tier="local_only"),
            )
        )
    share_ev = store.ingest_event(
        RawEventIn(
            source="ai_chat",
            kind="turn",
            t_start=base + 500_000,
            t_end=base + 560_000,
            actor="self",
            project="raw-memory",
            content={
                "title": "左移隐私单层门禁设计",
                "text": (
                    "核心结论：把隐私门禁左移到采集层，移除二次放行开关，默认批准的非敏感数据直接可用，"
                    "同时保留无感密钥拦截入 Vault 盲用协议，既降低心智负担又确保零泄露。"
                )
                * 2,
            },
            context={"session_id": "sess_share_rec319", "role": "user"},
            provenance=Provenance(connector="ai_chat", source_id="rec319_share_1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    priv_ep_id = next(
        str(e["episode_id"])
        for e in store.list_raw(sources=["im.local"], agent=False, limit=10)
        if e.get("episode_id")
    )
    share_ep_id = str(share_ev["episode_id"])

    # Restore legacy config with all secondary-release flags turned ON on disk
    cfg_path.write_text(
        json.dumps(
            {
                "enabled": True,
                "min_events_to_draft": 1,
                "local_only_channels_enabled": True,
                "local_only_title_allowlist": ["核心私密讨论群"],
                "allow_local_only": True,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    kstore = KnowledgeCardStore(tmp_path, hub_store=store)

    # 1. list_local_only_channel_names fails closed (returns empty)
    assert kstore.list_local_only_channel_names(lookback_days=14) == []

    # 2. list_candidate_contexts NEVER surfaces local_only rows even with legacy config ON
    cands = kstore.list_candidate_contexts(limit=20, for_auto_scan=True)
    assert all(c["privacy_tier"] != "local_only" for c in cands)
    assert not any(c.get("episode_id") == priv_ep_id for c in cands)
    assert any(c.get("episode_id") == share_ep_id for c in cands)

    # 3. scan_closed_contexts NEVER leaks local_only rows into cards or cloud CLI prompts
    prompts_seen: list[str] = []
    monkeypatch.setattr(
        knowledge_cards,
        "detect_dream_runners",
        lambda *_a, **_kw: {
            "runners": [{"kind": "claude", "tier": "cli", "ready": True, "executable": "/bin/claude"}]
        },
    )

    def _fake_cli(self, prompt: str, **_kw):
        prompts_seen.append(prompt)
        return None, "", 0

    monkeypatch.setattr(KnowledgeCardStore, "_invoke_cli_json", _fake_cli)
    scan_res = kstore.scan_closed_contexts(trigger_reason="manual", use_runner=True)
    assert scan_res["ok"] is True
    assert all("核心私密讨论群" not in p and "高价值私密复盘" not in p for p in prompts_seen)

    # 4. generate_card_for_source with default allow_local_only=None refuses local_only episode
    gen_priv = kstore.generate_card_for_source(episode_id=priv_ep_id, trigger_reason="manual", use_runner=False)
    assert gen_priv["ok"] is False

    # 5. Workbench HTTP API gracefully ignores legacy client fields and strictly fails closed
    client = TestClient(create_workbench_app(tmp_path))

    r_get_cfg = client.get("/api/v1/knowledge/config")
    assert r_get_cfg.status_code == 200
    assert "local_only_channels_enabled" not in r_get_cfg.json()["config"]
    assert "local_only_title_allowlist" not in r_get_cfg.json()["config"]
    assert "allow_local_only" not in r_get_cfg.json()["config"]

    r_post_cfg = client.post(
        "/api/v1/knowledge/config",
        json={
            "daily_llm_budget": 7,
            "batch_size": 3,
            "local_only_channels_enabled": True,
            "local_only_title_allowlist": ["核心私密讨论群"],
            "allow_local_only": True,
        },
    )
    assert r_post_cfg.status_code == 200
    posted_cfg = r_post_cfg.json()["config"]
    assert posted_cfg["daily_llm_budget"] == 7
    assert posted_cfg["batch_size"] == 3
    assert "local_only_channels_enabled" not in posted_cfg
    assert "local_only_title_allowlist" not in posted_cfg
    assert "allow_local_only" not in posted_cfg
    persisted_disk = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "local_only_channels_enabled" not in persisted_disk
    assert "local_only_title_allowlist" not in persisted_disk
    assert "allow_local_only" not in persisted_disk

    # Private channels endpoint returns empty list (deprecated, zero metadata leak)
    r_priv = client.get("/api/v1/knowledge/private-channels?lookback_days=14")
    assert r_priv.status_code == 200
    assert r_priv.json() == {"total": 0, "items": []}

    # Even if a legacy API caller sends allow_local_only=true, HTTP endpoints fail closed!
    r_cands = client.get("/api/v1/knowledge/candidates?allow_local_only=true")
    assert r_cands.status_code == 200
    assert all(c["privacy_tier"] != "local_only" for c in r_cands.json()["items"])
    assert not any(c.get("episode_id") == priv_ep_id for c in r_cands.json()["items"])

    r_gen_api = client.post(
        "/api/v1/knowledge/generate",
        json={"episode_id": priv_ep_id, "use_runner": False, "allow_local_only": True},
    )
    assert r_gen_api.status_code == 404

    r_gen_share = client.post(
        "/api/v1/knowledge/generate",
        json={"episode_id": share_ep_id, "use_runner": False},
    )
    assert r_gen_share.status_code == 200
    assert r_gen_share.json()["card"]["privacy_tier"] == "shareable"

    # save_knowledge_config directly with legacy keys also drops them cleanly
    saved = save_knowledge_config(tmp_path, {"local_only_channels_enabled": True, "daily_llm_budget": 8})
    assert saved["daily_llm_budget"] == 8
    assert "local_only_channels_enabled" not in saved

    store.close()


# ---------------------------------------------------------------------------
# 2. Shift-Left Browser Capture Gate (`browser.py` & `privacy.py`)
# ---------------------------------------------------------------------------


def test_browser_sensitive_url_matching_avoids_query_and_path_false_positives() -> None:
    # Approved normal search queries & docs that merely MENTION sensitive domains -> shareable!
    benign_urls = [
        "https://www.google.com/search?q=1password.com+cli+setup",
        "https://www.google.com/search?q=mail.google.com+oauth+scopes",
        "https://www.bing.com/search?q=icloud.com+drive+sync",
        "https://docs.example.com/guides/paypal.com-webhook-verification",
        "https://github.com/org/repo/issues/42?ref=alipay.com",
        "https://stripe.com/docs/api/charges",
        "https://notpaypal.com/article",
        "https://arxiv.org/abs/2501.00001",
    ]
    for url in benign_urls:
        assert _is_sensitive_browser_url(url) is False, f"False positive sensitive URL: {url}"
        assert _privacy_for_url(url) == {"tier": "shareable", "pii_tags": []}

    # Genuine sensitive domains & dashboard paths -> strictly quarantined `local_only` + `sensitive_domain`!
    sensitive_urls = [
        "https://mail.google.com/mail/u/0/#inbox",
        "https://outlook.live.com/mail/0/inbox",
        "https://outlook.office.com/mail/inbox",
        "https://outlook.office365.com/mail/",
        "https://mail.qq.com/cgi-bin/frame_html",
        "https://my.1password.com/vaults/all",
        "https://vault.bitwarden.com/#/vault",
        "https://app.lastpass.com/vault",
        "https://pass.proton.me/u/0/",
        "https://www.icbc.com.cn/icbc/",
        "https://netbank.cmbchina.com/",
        "https://www.alipay.com/",
        "https://www.paypal.com/myaccount/summary",
        "https://stripe.com/dashboard/payments",
        "https://dashboard.stripe.com/apikeys",
    ]
    for url in sensitive_urls:
        assert _is_sensitive_browser_url(url) is True, f"Missed sensitive URL: {url}"
        assert _privacy_for_url(url) == {"tier": "local_only", "pii_tags": ["sensitive_domain"]}

    # Shift-left capture gate: password managers & auth/OAuth URLs are dropped at capture
    dropped_urls = [
        "https://my.1password.com/vaults/all",
        "https://vault.bitwarden.com/#/vault",
        "https://app.lastpass.com/vault",
        "https://pass.proton.me/u/0/",
        "https://accounts.google.com/signin/v2",
        "https://auth.example.com/authorize?client_id=abc",
        "https://example.com/oauth/callback?code=xyz",
    ]
    for url in dropped_urls:
        assert _is_noise_url(url, "Sensitive Page", allow_search=True) is True
        assert _is_noise_url(url, "Sensitive Page", allow_search=False) is True

    # Normal Google search with sensitive keyword in query is NOT dropped by allow_search=True
    assert _is_noise_url("https://www.google.com/search?q=1password.com+cli", "1password.com cli - Google Search", allow_search=True) is False


def test_browser_history_e2e_shift_left_shareable_and_quarantine(tmp_path: Path) -> None:
    db_path = tmp_path / "History"
    now = int(time.time() * 1000)

    def _us(offset_s: int) -> int:
        return (now - offset_s * 1000 + _CHROMIUM_EPOCH_OFFSET_MS) * 1000

    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, title TEXT, visit_count INTEGER);
        CREATE TABLE visits (id INTEGER PRIMARY KEY, url INTEGER, visit_time INTEGER, visit_duration INTEGER, transition INTEGER);
        """
    )
    conn.executemany(
        "INSERT INTO urls(id, url, title, visit_count) VALUES (?, ?, ?, ?)",
        [
            (1, "https://www.google.com/search?q=1password.com+cli+tutorial", "1password.com cli tutorial - Google Search", 1),
            (2, "https://stripe.com/docs/api/payment_intents", "PaymentIntents API | Stripe Docs", 2),
            (3, "https://stripe.com/dashboard/payments", "Stripe Dashboard", 2),
            (4, "https://my.1password.com/vaults/personal", "1Password Vault", 2),
            (5, "https://mail.google.com/mail/u/0/#inbox", "Inbox - Gmail", 3),
            (6, "https://accounts.google.com/signin/oauth", "Sign in", 1),
            (7, "https://docs.python.org/3/library/sqlite3.html", "sqlite3 — DB-API 2.0", 2),
        ],
    )
    conn.executemany(
        "INSERT INTO visits(id, url, visit_time, visit_duration, transition) VALUES (?, ?, ?, ?, ?)",
        [
            (101, 1, _us(300), 15_000_000, 0),  # search query mentioning 1password.com -> shareable!
            (102, 2, _us(240), 40_000_000, 0),  # stripe docs -> shareable!
            (103, 3, _us(180), 30_000_000, 0),  # stripe dashboard -> local_only!
            (104, 4, _us(150), 25_000_000, 0),  # 1password vault -> dropped at capture!
            (105, 5, _us(120), 25_000_000, 0),  # gmail -> local_only!
            (106, 6, _us(90), 20_000_000, 0),   # oauth signin -> dropped at capture!
            (107, 7, _us(60), 35_000_000, 0),   # python docs -> shareable!
        ],
    )
    conn.commit()
    conn.close()

    hub_dir = tmp_path / "hub"
    store = HubStore(hub_dir)
    # Even with an aggressive shareable browser rule, sensitive domains stay strictly locked!
    store.upsert_privacy_rule(
        PrivacyRuleIn(scope="source", match_value="browser", default_tier="shareable", priority=1)
    )
    col = BrowserHistoryCollector(
        sources=[BrowserProfileSource("chrome", "chromium", "Default", db_path)],
        data_dir=hub_dir,
        since_days=7.0,
        min_dwell_ms=5_000,
    )
    rep = run_collector(col, DirectHubSink(store), HubCheckpointStore(store))
    assert rep.status == "ok"

    owner_events = store.list_raw(sources=["browser"], agent=False, limit=50)
    agent_events = store.list_raw(sources=["browser"], agent=True, limit=50)

    owner_urls = [e["content"]["url"] for e in owner_events]
    agent_urls = [e["content"]["url"] for e in agent_events]

    # Password manager & auth URLs were dropped at capture (not even stored for owner)
    assert not any("my.1password.com" in u for u in owner_urls)
    assert not any("accounts.google.com" in u for u in owner_urls)

    # Normal search mentioning 1password.com, Stripe docs, and Python docs are cleanly shareable!
    assert any(e["kind"] == "search_query" and "1password.com cli tutorial" in e["context"]["search_query"] for e in agent_events)
    assert any("stripe.com/docs/api/payment_intents" in u for u in agent_urls)
    assert any("docs.python.org/3/library/sqlite3.html" in u for u in agent_urls)

    # Stripe dashboard & Gmail stay strictly quarantined local_only (hidden from Agent!)
    assert any("stripe.com/dashboard/payments" in u for u in owner_urls)
    assert any("mail.google.com" in u for u in owner_urls)
    assert not any("stripe.com/dashboard" in u for u in agent_urls)
    assert not any("mail.google.com" in u for u in agent_urls)

    store.close()


# ---------------------------------------------------------------------------
# 3. Privacy Engine (`privacy.py`) — Shift-Left Defaults + Hard Secret/App Guards
# ---------------------------------------------------------------------------


def test_privacy_engine_shift_left_defaults_and_unweakened_firewalls() -> None:
    # 1. Non-sensitive browser & window events default cleanly to shareable even with rules=[]
    normal_browser = {
        "source": "browser",
        "kind": "search_query",
        "content": {"title": "搜索词：sqlite wal", "url": "https://www.google.com/search?q=sqlite+wal", "text": "sqlite wal"},
        "context": {"search_query": "sqlite wal"},
        "provenance": {"connector": "read-for-agent/chrome-search"},
        "privacy": {},
    }
    tier, tags = privacy.resolve_privacy_tier(normal_browser, [])
    assert tier == "shareable" and tags == []

    normal_mv3 = {
        "source": "browser",
        "kind": "page_read",
        "content": {"title": "Architecture Guide", "url": "https://docs.example.org/arch", "text": "Clean article"},
        "provenance": {"connector": "browser-mv3"},
        "privacy": {},
    }
    assert privacy.resolve_privacy_tier(normal_mv3, []) == ("shareable", [])

    normal_window = {
        "source": "window",
        "kind": "window_focus",
        "content": {"title": "ChatGPT: Architecture Review", "text": "[ChatGPT] Architecture Review"},
        "context": {"app_name": "ChatGPT", "app_bundle": "com.openai.chat", "window_title": "Architecture Review"},
        "provenance": {"connector": "focus-for-agent/macos-app"},
        "privacy": {},
    }
    assert privacy.resolve_privacy_tier(normal_window, []) == ("shareable", [])

    # 2. Explicit chat imports use the IM channel. Unrecognized channels still fail closed.
    unknown_src = {
        "source": "im.unknown",
        "kind": "message",
        "content": {"title": "DM", "text": "hello"},
        "privacy": {},
    }
    assert privacy.resolve_privacy_tier(unknown_src, privacy.DEFAULT_CHANNEL_POLICIES)[0] == "shareable"
    assert "im" in privacy.DEVICE_BOUND_CHANNELS
    unknown_src["source"] = "unknown.external"
    assert privacy.resolve_privacy_tier(unknown_src, privacy.DEFAULT_CHANNEL_POLICIES)[0] == "local_only"

    # 3. PRIVATE_BROWSER_KINDS stay strictly local_only even under high-priority shareable rule
    hp_share = [{"id": "hp", "scope": "source", "match_value": "browser", "default_tier": "shareable", "priority": 1}]
    for pkind in ("page_activity", "reading_progress", "feed_view", "link_follow", "content_note"):
        ev = {
            "source": "browser",
            "kind": pkind,
            "content": {"url": "https://docs.example.org/post", "text": ""},
            "privacy": {"tier": "shareable"},
        }
        assert privacy.resolve_privacy_tier(ev, hp_share)[0] == "local_only"

    # 4. Secrets in search_query, page_read, or window_title/document_path are ALWAYS hard-firewalled!
    secret_browser = {
        "source": "browser",
        "kind": "search_query",
        "content": {"title": "search", "url": "https://www.google.com/search?q=test", "text": "debug"},
        "context": {"search_query": f"fix {_synth_anthropic_key()}"},
        "privacy": {"tier": "shareable"},
    }
    s_tier, s_tags = privacy.resolve_privacy_tier(secret_browser, hp_share)
    assert s_tier == "local_only" and "anthropic_key" in s_tags

    secret_window = {
        "source": "window",
        "kind": "window_focus",
        "content": {"title": "Terminal", "text": "shell"},
        "context": {"app_name": "Terminal", "app_bundle": "com.apple.Terminal", "window_title": f"export KEY={_synth_github_token()}"},
        "privacy": {"tier": "shareable"},
    }
    sw_tier, sw_tags = privacy.resolve_privacy_tier(secret_window, [])
    assert sw_tier == "local_only" and "github_token" in sw_tags

    # 5. Sensitive domains & host+path rules stay locked to local_only
    for url in (
        "https://mail.google.com/mail/u/0/",
        "https://www.icbc.com.cn/",
        "https://my.1password.com/vault",
        "https://stripe.com/dashboard/apikeys",
    ):
        ev = {"source": "browser", "kind": "page_visit", "content": {"url": url, "title": "x", "text": "x"}, "privacy": {"tier": "shareable"}}
        t, pt = privacy.resolve_privacy_tier(ev, hp_share)
        assert t == "local_only" and "sensitive_domain" in pt

    # 6. Hub-side defense-in-depth blocks password managers & incognito window events even if tagged shareable
    hp_win = [{"id": "hpw", "scope": "source", "match_value": "window", "default_tier": "shareable", "priority": 1}]
    for bad_win in (
        {"app_name": "1Password", "app_bundle": "com.1password.1password", "window_title": "Vault"},
        {"app_name": "Bitwarden", "app_bundle": "com.bitwarden.desktop", "window_title": "Unlock"},
        {"app_name": "Google Chrome", "app_bundle": "com.google.Chrome", "window_title": "New Tab - Incognito"},
        {"app_name": "Safari", "app_bundle": "com.apple.Safari", "window_title": "无痕浏览 - Private"},
    ):
        ev = {
            "source": "window",
            "kind": "window_focus",
            "content": {"title": bad_win["window_title"], "text": ""},
            "context": bad_win,
            "privacy": {"tier": "shareable"},
        }
        wt, wtags = privacy.resolve_privacy_tier(ev, hp_win)
        assert wt == "local_only" and "sensitive_app" in wtags

    # 7. sensitive_app local_only events are locked and cannot be broadened by a source rule
    mail_ev = {
        "source": "window",
        "kind": "window_focus",
        "content": {"title": "Mail: Inbox", "text": ""},
        "context": {"app_name": "Mail", "app_bundle": "com.apple.mail"},
        "privacy": {"tier": "local_only", "pii_tags": ["sensitive_app"]},
    }
    assert privacy.privacy_is_locked(mail_ev["privacy"]) is True
    assert privacy.resolve_privacy_tier(mail_ev, hp_win)[0] == "local_only"

    # 8. f42cca4c URL token scrubbing & secret redaction remain 100% intact
    dirty = f"https://example.org/reset-password/SECRET999?access_token=tok123&utm_source=x&key={_synth_aws_key()}"
    cleaned = privacy.sanitize_http_url(dirty)
    assert "SECRET999" not in cleaned
    assert "tok123" not in cleaned
    assert "utm_source" not in cleaned
    assert _synth_aws_key() not in cleaned
    redacted, rtags = privacy.redact_sensitive_text(f"token={_synth_github_token()} aws={_synth_aws_key()}")
    assert _synth_github_token() not in redacted and _synth_aws_key() not in redacted
    assert {"github_token", "aws_key"} <= set(rtags)


# ---------------------------------------------------------------------------
# 4. NativeFocusSensor.swift Shift-Left Gate & f42cca4c Guard Preservation
# ---------------------------------------------------------------------------


def test_native_focus_sensor_shift_left_gate_and_security_guards() -> None:
    swift = FOCUS_SWIFT_PATH.read_text(encoding="utf-8")

    # Old over-broad `localOnlyApps` with `"chat"` substring MUST be gone
    assert "localOnlyApps" not in swift
    assert '"chat", "messenger"' not in swift

    # Former exclusions apply to old queued captures, never to a fresh grant.
    assert "legacyExcludedBundleIDs" in swift
    assert "legacyExcludedAppNames" in swift
    assert '"privacy": Self.capturePrivacy' in swift
    assert '"tier": "shareable", "locked": true, "device_bound": true' in swift
    assert "pendingQueue.prefix(200)" in swift
    assert "pendingQueue.removeFirst" not in swift and "arr.suffix(200)" not in swift
    assert swift.index("kAXSecureTextFieldSubrole") < swift.index("kAXTitleAttribute")
    assert "kAXValueAttribute" not in swift
    assert swift.count("|| meta.containsSecureInput") == 2
    assert "isSensitiveWindowApp(" in swift
    assert '"com.apple.mail"' in swift
    assert '"com.apple.mobilesms"' in swift
    assert '"com.microsoft.outlook"' in swift

    # Password managers, auth/lock, wallet, and incognito titles remain strictly blocked at capture
    for tok in (
        '"1password"',
        '"bitwarden"',
        '"keychain"',
        '"keepass"',
        '"lastpass"',
        '"dashlane"',
        '"protonpass"',
        '"com.apple.wallet"',
        '"incognito"',
        '"inprivate"',
        '"private browsing"',
        '"无痕"',
        '"隐私浏览"',
        '"password"',
        '"密码"',
    ):
        assert tok in swift, f"Missing capture block token {tok} in NativeFocusSensor.swift"

    # All f42cca4c threading, AX safety, document sanitization, and spool sequence guards preserved 100%
    assert "AXUIElementSetMessagingTimeout" in swift
    assert "CFGetTypeID(win) == AXUIElementGetTypeID()" in swift
    assert "as! AXUIElement" not in swift
    assert "axQueue.async" in swift
    assert "sanitizeAXDocument" in swift
    assert "kAXDocumentAttribute" in swift
    assert '"accessibility_trusted": activeAccessibilityTrusted' in swift
    assert "pendingQueue.removeAll { $0.seq <= maxSentSeq }" in swift
