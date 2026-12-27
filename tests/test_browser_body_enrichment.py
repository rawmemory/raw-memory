"""Offline tests for SSRF-safe public article extraction & browser body enrichment (REC-246)."""

from __future__ import annotations

import io
import sqlite3
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from context_collectors.browser import (
    BrowserHistoryCollector,
    BrowserProfileSource,
    load_browser_config,
    save_browser_config,
)
from context_collectors.runtime import DirectHubSink, HubCheckpointStore, run_collector
from context_collectors.web_reader import (
    decode_html_bytes,
    extract_article_from_html,
    fetch_public_article,
    validate_public_fetch_url,
)
from context_eval.workbench import create_workbench_app
from context_hub.store import HubStore


class _FakeHeaders(dict[str, str]):
    def get(self, key: str, default: Any = None) -> Any:
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


class _FakeResponse:
    def __init__(self, body: bytes, *, status: int = 200, headers: dict[str, str] | None = None) -> None:
        self._buf = io.BytesIO(body)
        self.status = status
        self.headers = _FakeHeaders(headers or {"Content-Type": "text/html; charset=utf-8"})

    def read(self, amt: int = -1) -> bytes:
        return self._buf.read(amt)

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: Any) -> None:
        return None


class _FakeOpener:
    def __init__(self, responses: dict[str, _FakeResponse]) -> None:
        self.responses = responses
        self.requested: list[str] = []

    def open(self, req: Any, timeout: float = 6.0) -> _FakeResponse:
        url = req.full_url if hasattr(req, "full_url") else str(req)
        self.requested.append(url)
        if url not in self.responses:
            raise OSError(f"unexpected URL {url}")
        return self.responses[url]


def test_validate_public_fetch_url_blocks_ssrf_and_private_targets() -> None:
    public_dns = lambda host: ["93.184.216.34"]  # noqa: E731

    ok, reason = validate_public_fetch_url(
        "https://docs.example.org/guides/memory",
        blocked_domains=["blocked.org"],
        local_only_domains=["private.org"],
        dns_resolver=public_dns,
    )
    assert ok is True and reason == "ok"

    bad_cases = [
        ("http://docs.example.org/plain", public_dns),
        ("file:///etc/passwd", public_dns),
        ("https://user:pass@docs.example.org/a", public_dns),
        ("https://docs.example.org:8443/a", public_dns),
        ("https://127.0.0.1/api/v2/health", public_dns),
        ("https://169.254.169.254/latest/meta-data/", public_dns),
        ("https://localhost/admin", public_dns),
        ("https://printer.local/status", public_dns),
        ("https://wiki.internal/secret", public_dns),
        ("https://blocked.org/post", public_dns),
        ("https://sub.private.org/doc", public_dns),
        ("https://docs.example.org/share?token=abc123", public_dns),
        ("https://rebind.example.org/a", lambda _h: ["127.0.0.1"]),
        ("https://rebind.example.org/b", lambda _h: ["10.0.0.8"]),
        ("https://rebind.example.org/c", lambda _h: ["169.254.169.254"]),
        ("https://rebind.example.org/d", lambda _h: ["100.64.1.2"]),
        ("https://rebind.example.org/e", lambda _h: ["::ffff:127.0.0.1"]),
        ("https://rebind.example.org/f", lambda _h: ["224.0.0.1"]),
        ("https://rebind.example.org/g", lambda _h: ["ff02::1"]),
        ("https://rebind.example.org/h", lambda _h: ["64:ff9b::7f00:1"]),
        ("https://rebind.example.org/i", lambda _h: ["64:ff9b::169.254.169.254"]),
        ("https://docs.example.org/x?auth_token=abc", public_dns),
        ("https://docs.example.org/x?val=sk-proj-abcdefghijklmnopqrstuvwxyz123456", public_dns),
        ("https://" + "a" * 64 + ".example.org/longlabel", public_dns),
        ("https://docs.example.org/space in path", public_dns),
    ]
    for url, resolver in bad_cases:
        allowed, _ = validate_public_fetch_url(
            url,
            blocked_domains=["blocked.org"],
            local_only_domains=["private.org"],
            dns_resolver=resolver,
        )
        assert allowed is False, f"Expected SSRF/privacy block for {url}"


def test_fetch_public_article_revalidates_redirects_and_decodes_gb18030() -> None:
    gb_html = (
        '<html><head><meta charset="gbk"><title>本地记忆架构</title>'
        "<style>body{color:red}</style>"
        "<script>window.__NEXT_DATA__={secret:'noise'};</script></head>"
        "<body><nav>首页 登录</nav>"
        '<div style="display:none"><div>嵌套隐藏陷阱</div></div>'
        "<article><h1>本地记忆架构</h1>"
        "<p>本地优先记忆引擎保留不可变原始日志，确保每一条长期记忆都可以回溯到真实证据来源，避免模型幻觉污染。</p>"
        "<p>请勿泄漏密钥 sk-proj-abcdefghijklmnopqrstuvwxyz123456 到公开记录中。</p>"
        "</article><footer>版权所有</footer></body></html>"
    ).encode("gb18030")

    opener = _FakeOpener(
        {
            "https://example.org/start": _FakeResponse(
                b"", status=302, headers={"Location": "https://example.org/article"}
            ),
            "https://example.org/article": _FakeResponse(
                gb_html, status=200, headers={"Content-Type": "text/html"}
            ),
            "https://example.org/evil-redir": _FakeResponse(
                b"", status=302, headers={"Location": "https://internal.corp/secret"}
            ),
        }
    )
    public_dns = lambda _h: ["93.184.216.34"]  # noqa: E731

    article = fetch_public_article("https://example.org/start", opener=opener, dns_resolver=public_dns)
    assert article is not None
    assert article["extractor"] == "html_primary"
    assert "本地优先记忆引擎保留不可变原始日志" in article["markdown"]
    assert "\ufffd" not in article["markdown"]
    assert "嵌套隐藏陷阱" not in article["markdown"]
    assert "__NEXT_DATA__" not in article["markdown"]
    assert "首页 登录" not in article["markdown"]
    assert "[REDACTED_SECRET]" in article["markdown"]
    assert "sk-proj-abcdefghijklmnopqrstuvwxyz" not in article["markdown"]

    # Redirect to private/internal host MUST be blocked before opening hop 2
    blocked = fetch_public_article("https://example.org/evil-redir", opener=opener, dns_resolver=public_dns)
    assert blocked is None
    assert "https://internal.corp/secret" not in opener.requested


def test_decode_html_and_json_ld_fallback() -> None:
    html_bytes = '<meta charset="gb2312"><p>中文正文测试内容无乱码</p>'.encode("gb18030")
    decoded = decode_html_bytes(html_bytes)
    assert "中文正文测试内容无乱码" in decoded and "\ufffd" not in decoded

    ld_html = (
        '<html><head><title>News</title><script type="application/ld+json">'
        '{"@type":"Article","headline":"Deep Dive","author":{"name":"Author X"},'
        '"articleBody":"This structured JSON-LD article body supplies full readable prose even when the page shell requires JavaScript hydration."}'
        "</script></head><body><div>Loading...</div></body></html>"
    )
    art = extract_article_from_html(ld_html, url="https://news.example.org/deep-dive")
    assert art["extractor"] == "json_ld"
    assert art["title"] == "Deep Dive"
    assert art["author"] == "Author X"
    assert "structured JSON-LD article body" in art["markdown"]

    # HTML5 optional closing tags (<head>, <li>, <option>, <p>) & <svg><title> MUST NOT drop body or pollute title
    html5_optional = (
        "<html><head><title>Real Page Title</title>"
        "<body>"
        "<svg><title>Menu Icon</title></svg>"
        "<nav><ul><li>Home<li>About</nav>"
        "<form><select><option>EN<option>ZH</select></form>"
        '<div style="display:none"><p>Hidden A<p>Hidden B</div>'
        "<article><p>First real paragraph with enough length to be extracted cleanly as primary content without being swallowed by unclosed nav or head tags."
        "<p>Second paragraph after optional closing tag.</article>"
        "</body></html>"
    )
    art5 = extract_article_from_html(html5_optional, url="https://docs.example.org/html5")
    assert art5["title"] == "Real Page Title"
    assert "Menu Icon" not in art5["title"]
    assert "First real paragraph" in art5["markdown"]
    assert "Second paragraph" in art5["markdown"]
    assert "Hidden A" not in art5["markdown"]
    assert "Home" not in art5["markdown"]


def test_browser_collector_opt_in_enrichment_and_workbench_endpoint(tmp_path: Path, monkeypatch: Any) -> None:
    hub_dir = tmp_path / "hub"
    store = HubStore(hub_dir)

    # Create synthetic Chromium History DB with one public article & one local_only visit
    hist_db = tmp_path / "History"
    conn = sqlite3.connect(hist_db)
    conn.execute("CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, title TEXT, visit_count INTEGER)")
    conn.execute(
        "CREATE TABLE visits (id INTEGER PRIMARY KEY, url INTEGER, visit_time INTEGER, visit_duration INTEGER, transition INTEGER)"
    )
    now_chrom = int((1764050400 + 11644473600) * 1_000_000)
    conn.execute("INSERT INTO urls VALUES (1, 'https://docs.example.org/local-first', 'Local First Guide', 2)")
    conn.execute("INSERT INTO urls VALUES (2, 'https://private.example.org/memo', 'Private Memo', 2)")
    conn.execute("INSERT INTO visits VALUES (10, 1, ?, 45000000, 0)", (now_chrom,))
    conn.execute("INSERT INTO visits VALUES (11, 2, ?, 45000000, 0)", (now_chrom + 1_000_000,))
    conn.commit()
    conn.close()

    cfg_path = hub_dir / "browser_config.json"
    save_browser_config(
        cfg_path,
        {
            "local_only_domains": ["private.example.org"],
            "enrich_public_bodies": False,
        },
    )
    assert load_browser_config(cfg_path)["enrich_public_bodies"] is False

    # 1. Default sync (enrich_public_bodies=False): zero network fetches, title+URL only
    fetched_urls: list[str] = []

    def _fake_fetcher(url: str, *, policy: dict[str, Any], **_kw: Any) -> dict[str, Any] | None:
        fetched_urls.append(url)
        return {
            "title": "Local First Guide (Full)",
            "markdown": "A" * 340 + " full article body extracted safely for local memory recall.",
            "summary": "Full article summary",
            "extractor": "html_primary",
            "word_count": 62,
        }

    src = BrowserProfileSource(browser="chrome", engine="chromium", profile="Default", db_path=hist_db)
    col = BrowserHistoryCollector(sources=[src], data_dir=hub_dir, since_days=3650)
    col._article_fetcher = _fake_fetcher
    run_collector(col, DirectHubSink(store), HubCheckpointStore(store))
    assert fetched_urls == []

    # 2. Workbench breakdown shows history_only_visits and rejects extension Origin on /enrich
    import context_eval.workbench_channels_vault as wcv

    monkeypatch.setattr(wcv, "enrich_public_page_visit", _fake_fetcher)
    client = TestClient(create_workbench_app(hub_dir))

    cfg_resp = client.get("/api/channels/browser/config")
    assert cfg_resp.status_code == 200
    assert cfg_resp.json()["breakdown"]["history_only_visits"] == 1
    assert cfg_resp.json()["breakdown"]["body_captured_visits"] == 0

    ext_origin = "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    assert client.post("/api/channels/browser/enrich", json={"limit": 5}, headers={"Origin": ext_origin}).status_code == 403

    # 3. Loopback on-demand /api/channels/browser/enrich upgrades ONLY the public shareable visit in place
    en_resp = client.post(
        "/api/channels/browser/enrich",
        json={"limit": 5},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert en_resp.status_code == 200
    payload = en_resp.json()
    assert payload["attempted"] == 1
    assert payload["enriched"] == 1
    assert fetched_urls == ["https://docs.example.org/local-first"]

    rows = store.list_raw(sources=["browser"], limit=10, agent=False)
    assert len(rows) == 1
    assert "private.example.org" not in str(rows)
    pub_row = next(r for r in rows if r["privacy"]["tier"] == "shareable")
    assert pub_row["context"]["body_enriched"] is True
    assert "full article body extracted safely" in pub_row["body_text"]

    cfg_after = client.get("/api/channels/browser/config").json()["breakdown"]
    assert cfg_after["body_captured_visits"] == 1
    assert cfg_after["history_only_visits"] == 0

    # 4. POST /api/channels/browser/config omitting enrich_public_bodies preserves existing setting
    save_browser_config(cfg_path, {"enrich_public_bodies": True, "max_enrich_per_sync": 9})
    r_cfg_save = client.post(
        "/api/channels/browser/config",
        json={"blocked_domains": ["ads.example.org"]},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r_cfg_save.status_code == 200
    assert r_cfg_save.json()["config"]["enrich_public_bodies"] is True
    assert r_cfg_save.json()["config"]["max_enrich_per_sync"] == 9

    # 5. raw_id path: valid page_visit enriches cleanly, missing raw_id -> 404, excerpt/page_pin -> 400
    r_missing = client.post(
        "/api/channels/browser/enrich",
        json={"raw_id": "ev_nonexistent_id"},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r_missing.status_code == 404

    pin_res = store.ingest_event(
        {
            "source": "browser",
            "kind": "page_pin",
            "t_start": 1764050500000,
            "t_end": 1764050500000,
            "actor": "self",
            "content": {"title": "Pinned", "url": "https://docs.example.org/pin", "text": "[用户批注] keep this"},
            "provenance": {"connector": "browser-mv3", "source_id": "pin-1"},
            "privacy": {"tier": "shareable"},
        }
    )
    r_pin = client.post(
        "/api/channels/browser/enrich",
        json={"raw_id": pin_res["event"]["id"]},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r_pin.status_code == 400

    # Valid raw_id page_visit succeeds cleanly
    r_raw = client.post(
        "/api/channels/browser/enrich",
        json={"raw_id": pub_row["id"]},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r_raw.status_code == 200 and r_raw.json()["enriched"] == 1

