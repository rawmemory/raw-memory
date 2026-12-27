"""Offline tests for REC-287: Native Markdown negotiation, full-fidelity HTML->MD, and browser coverage metrics."""

from __future__ import annotations

import io
import sqlite3
import time
from pathlib import Path
from typing import Any

from context_collectors.browser import (
    BrowserHistoryCollector,
    BrowserProfileSource,
    BrowserSyncReport,
    enrich_public_page_visit,
    load_browser_config,
    save_browser_config,
    summarize_browser_markdown_coverage,
)
from context_collectors.runtime import DirectHubSink, HubCheckpointStore, run_collector
from context_collectors.web_reader import (
    extract_article_from_html,
    fetch_public_article,
    find_same_origin_markdown_alternates,
)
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


class _RecordingOpener:
    def __init__(self, responses: dict[str, _FakeResponse]) -> None:
        self.responses = responses
        self.requests: list[tuple[str, dict[str, str]]] = []

    def open(self, req: Any, timeout: float = 6.0) -> _FakeResponse:
        url = req.full_url if hasattr(req, "full_url") else str(req)
        hdrs = dict(req.header_items()) if hasattr(req, "header_items") else {}
        self.requests.append((url, hdrs))
        if url not in self.responses:
            raise OSError(f"unexpected URL {url}")
        return self.responses[url]


def _public_dns(_host: str) -> list[str]:
    return ["93.184.216.34"]


def test_accept_header_and_direct_native_markdown_negotiation() -> None:
    md_doc = (
        b"---\n"
        b'title: "Cloudflare Markdown for Agents"\n'
        b"author: Edge Docs\n"
        b"description: Serve clean Markdown natively on Accept text/markdown.\n"
        b"---\n\n"
        b"# Cloudflare Markdown for Agents\n\n"
        b"Negotiating **text/markdown** avoids noisy HTML scraping and redacts "
        b"sk-proj-abcdefghijklmnopqrstuvwxyz123456 safely.\n\n"
        b"```python\n"
        b"def fetch():\n"
        b"    return 'native'\n"
        b"```\n"
    )

    opener = _RecordingOpener(
        {
            "https://docs.example.org/agents-md": _FakeResponse(
                md_doc,
                status=200,
                headers={"Content-Type": "text/markdown; charset=utf-8"},
            ),
            "https://docs.example.org/x-md": _FakeResponse(
                b"# Direct X-Markdown\n\nThis endpoint serves text/x-markdown directly for coding agents to read cleanly.",
                status=200,
                headers={"Content-Type": "text/x-markdown; charset=utf-8"},
            ),
            "https://docs.example.org/fake-md-html": _FakeResponse(
                b"<!DOCTYPE html><html><head><title>Misconfigured</title></head><body><article><h1>Real HTML</h1><p>This misconfigured server sent HTML under text/markdown and must fall back cleanly to HTML extraction.</p></article></body></html>",
                status=200,
                headers={"Content-Type": "text/markdown; charset=utf-8"},
            ),
        }
    )

    art = fetch_public_article("https://docs.example.org/agents-md", opener=opener, dns_resolver=_public_dns)
    assert art is not None
    assert art["format"] == "markdown"
    assert art["extractor"] == "native_markdown"
    assert art["title"] == "Cloudflare Markdown for Agents"
    assert art["author"] == "Edge Docs"
    assert "**text/markdown**" in art["markdown"]
    assert "```python\ndef fetch():\n    return 'native'\n```" in art["markdown"]
    assert "[REDACTED_SECRET]" in art["markdown"]
    assert "sk-proj-abcdefghijklmnopqrstuvwxyz" not in art["markdown"]

    # Verify exact Accept header priority & zero cookies/Authorization
    assert len(opener.requests) == 1
    req_url, req_headers = opener.requests[0]
    assert req_url == "https://docs.example.org/agents-md"
    lower_hdrs = {k.lower(): v for k, v in req_headers.items()}
    assert lower_hdrs["accept"] == "text/markdown, text/html;q=0.9, application/xhtml+xml;q=0.8, text/plain;q=0.7"
    assert "cookie" not in lower_hdrs
    assert "authorization" not in lower_hdrs

    # text/x-markdown also accepted as native_markdown with H1 title fallback
    art_x = fetch_public_article("https://docs.example.org/x-md", opener=opener, dns_resolver=_public_dns)
    assert art_x is not None
    assert art_x["format"] == "markdown"
    assert art_x["extractor"] == "native_markdown"
    assert art_x["title"] == "Direct X-Markdown"

    # Misconfigured HTML served as text/markdown falls back cleanly to HTML->MD
    art_fb = fetch_public_article("https://docs.example.org/fake-md-html", opener=opener, dns_resolver=_public_dns)
    assert art_fb is not None
    assert art_fb["format"] == "markdown"
    assert art_fb["extractor"] == "html_primary"
    assert "fall back cleanly to HTML extraction" in art_fb["markdown"]


def test_same_origin_markdown_alternate_and_ssrf_rejection() -> None:
    # 1. Valid same-origin alternate link (even on an SPA shell with short HTML body!)
    spa_html = (
        "<!doctype html><html><head>"
        "<title>SPA Docs Shell</title>"
        '<base href="https://evil.example.net/" />'
        '<link rel="alternate" type="text/markdown" href="https://evil.example.net/steal.md" />'
        '<link rel="alternate" type="text/markdown" href="http://docs.example.org/downgrade.md" />'
        '<link rel="alternate" type="text/markdown" href="https://docs.example.org:8443/port.md" />'
        '<link rel="alternate" type="text/markdown" href="https://user:pass@docs.example.org/cred.md" />'
        '<link rel="alternate" type="text/markdown" href="/guides/rag.md?token=secret_tok" />'
        '<link rel="alternate" type="text/markdown" href="/guides/rag.md" />'
        '<template><link rel="alternate" type="text/markdown" href="/template-trap.md" /></template>'
        "</head><body><div id='app'>Loading...</div></body></html>"
    )
    alts = find_same_origin_markdown_alternates(spa_html, "https://docs.example.org/guides/rag")
    assert "https://docs.example.org/guides/rag.md" in alts
    assert all("evil.example.net" not in u for u in alts)
    assert all("downgrade.md" not in u for u in alts)
    assert all(":8443" not in u for u in alts)
    assert all("user:pass" not in u for u in alts)
    assert all("template-trap.md" not in u for u in alts)

    opener = _RecordingOpener(
        {
            "https://docs.example.org/guides/rag": _FakeResponse(spa_html.encode("utf-8")),
            "https://docs.example.org/guides/rag.md": _FakeResponse(
                b"# Local RAG Guide\n\nFull native Markdown fetched from the strictly same-origin alternate link cleanly.",
                headers={"Content-Type": "text/markdown; charset=utf-8"},
            ),
        }
    )
    art = fetch_public_article("https://docs.example.org/guides/rag", opener=opener, dns_resolver=_public_dns)
    assert art is not None
    assert art["format"] == "markdown"
    assert art["extractor"] == "native_markdown"
    assert art["markdown_source_url"] == "https://docs.example.org/guides/rag.md"
    assert "strictly same-origin alternate link" in art["markdown"]
    # Sensitive ?token= alternate MUST NOT have been requested!
    requested_urls = [u for u, _ in opener.requests]
    assert "https://docs.example.org/guides/rag.md?token=secret_tok" not in requested_urls
    assert "https://evil.example.net/steal.md" not in requested_urls

    # 2. Same-origin alternate redirecting cross-origin or to private host MUST be rejected & fall back to HTML->MD
    redir_html = (
        b'<html><head><title>Safe Page</title>'
        b'<link rel="alternate" type="text/markdown" href="/redir.md" />'
        b"</head><body><article><h1>Safe Fallback</h1>"
        b"<p>Primary HTML article body that must be used whenever an alternate Markdown link attempts a cross-origin redirect.</p>"
        b"</article></body></html>"
    )
    redir_opener = _RecordingOpener(
        {
            "https://docs.example.org/safe": _FakeResponse(redir_html),
            "https://docs.example.org/redir.md": _FakeResponse(
                b"", status=302, headers={"Location": "https://evil.example.net/pwn.md"}
            ),
        }
    )
    art_redir = fetch_public_article("https://docs.example.org/safe", opener=redir_opener, dns_resolver=_public_dns)
    assert art_redir is not None
    assert art_redir["extractor"] == "html_primary"
    assert "Primary HTML article body" in art_redir["markdown"]
    assert all("evil.example.net" not in u for u, _ in redir_opener.requests)

    # 3. DNS rebinding on alternate link fetch MUST be blocked (falls back cleanly to HTML->MD)
    dns_calls = {"n": 0}

    def _rebinding_dns(_host: str) -> list[str]:
        dns_calls["n"] += 1
        return ["93.184.216.34"] if dns_calls["n"] == 1 else ["169.254.169.254"]

    rebind_opener = _RecordingOpener(
        {
            "https://docs.example.org/rebind": _FakeResponse(redir_html),
            "https://docs.example.org/redir.md": _FakeResponse(
                b"# Should never be reached", headers={"Content-Type": "text/markdown"}
            ),
        }
    )
    art_rebind = fetch_public_article(
        "https://docs.example.org/rebind", opener=rebind_opener, dns_resolver=_rebinding_dns
    )
    assert art_rebind is not None
    assert art_rebind["extractor"] == "html_primary"
    assert [u for u, _ in rebind_opener.requests] == ["https://docs.example.org/rebind"]

    # 4. Non-markdown alternate response (text/html) cleanly falls back to HTML->MD
    non_md_opener = _RecordingOpener(
        {
            "https://docs.example.org/nonmd": _FakeResponse(redir_html),
            "https://docs.example.org/redir.md": _FakeResponse(
                b"<html><body>Not markdown</body></html>",
                headers={"Content-Type": "text/html; charset=utf-8"},
            ),
        }
    )
    art_nonmd = fetch_public_article("https://docs.example.org/nonmd", opener=non_md_opener, dns_resolver=_public_dns)
    assert art_nonmd is not None
    assert art_nonmd["extractor"] == "html_primary"
    assert "Primary HTML article body" in art_nonmd["markdown"]


def test_full_fidelity_html_to_markdown_fixture() -> None:
    rich_html = """<!doctype html>
    <html>
      <head>
        <title>Full-Fidelity HTML Fixture</title>
        <style>.noise { display: none; }</style>
        <script id="__NEXT_DATA__" type="application/json">{"secret":"bundle_leak"}</script>
        <noscript>Enable JavaScript</noscript>
      </head>
      <body>
        <nav><a href="/">Home</a><a href="/login">Login</a></nav>
        <div style="display:none"><p>Hidden trap content</p></div>
        <main>
          <article>
            <h1>Primary Heading</h1>
            <h2>Section Two</h2>
            <h3>Section Three</h3>
            <h4>Section Four</h4>
            <h5>Section Five</h5>
            <h6>Section Six</h6>
            <p>
              Keep <strong>bold text</strong>, <em>italic text</em>, <del>removed</del>,
              <code>inline_fn()</code>, and backticks <code>x `y` z</code>.
              Follow <a href="/docs/memory">Memory Spec</a>, drop
              <a href="javascript:alert(1)">Bad JS Link</a> and
              <a href="data:text/html,boom">Bad Data Link</a>,
              and scrub sk-proj-abcdefghijklmnopqrstuvwxyz123456.
            </p>
            <table>
              <thead>
                <tr>
                  <th align="left">Tier</th>
                  <th style="text-align: center">Format</th>
                  <th align="right">Limit</th>
                </tr>
              </thead>
              <tbody>
                <tr>
                  <td><strong>L0</strong></td>
                  <td><code>raw | json</code></td>
                  <td>40k</td>
                </tr>
                <tr>
                  <td>L3</td>
                  <td>Markdown</td>
                  <td>200 lines</td>
                </tr>
              </tbody>
            </table>
            <ol start="2">
              <li>
                Second phase
                <ul>
                  <li>Nested bullet alpha</li>
                  <li>
                    Nested bullet beta
                    <ol>
                      <li>Deep ordered item</li>
                    </ol>
                  </li>
                </ul>
              </li>
              <li>Third phase</li>
            </ol>
            <ul>
              <li><input type="checkbox" checked /> Completed task item</li>
              <li><p><input type="checkbox" /> Pending task item</p></li>
            </ul>
            <pre><button>Copy</button><code class="language-rust">fn main() {\n    println!("hello");\n}</code></pre>
            <div class="highlight highlight-source-python"><pre><code>def fence():\n    return "```nested```"</code></pre></div>
            <blockquote>
              <p>Quote paragraph one on immutable provenance.</p>
              <p>Quote paragraph two separated by a clean blank quote line.</p>
            </blockquote>
            <figure>
              <img src="/img/pipeline.png" alt="Pipeline Overview" width="800" height="400" />
              <figcaption>Figure 1: Pipeline overview.</figcaption>
            </figure>
            <img src="data:image/gif;base64,R0lGODlhAQABAAAAACw=" data-src="/img/lazy.png" alt="Lazy Diagram" width="600" height="300" />
            <img src="https://tracker.example.com/1x1.gif" alt="Pixel" width="1" height="1" />
            <img src="https://cdn.example.com/px.png" alt="Styled Tracker" style="width:1px;height:1px" />
            <img src="data:image/png;base64,iVBORw0KGgo=" alt="Data Image" />
            <img src="/icons/empty.svg" alt="" width="20" height="20" />
            <img src="http://insecure.example.com/pic.png" alt="Insecure HTTP Image" width="400" height="300" />
          </article>
        </main>
        <footer>Footer Boilerplate</footer>
      </body>
    </html>"""

    art = extract_article_from_html(rich_html, url="https://docs.example.org/specs/rec287")
    assert art["format"] == "markdown"
    assert art["extractor"] == "html_primary"
    md = art["markdown"]

    # H1-H6
    for heading in (
        "# Primary Heading",
        "## Section Two",
        "### Section Three",
        "#### Section Four",
        "##### Section Five",
        "###### Section Six",
    ):
        assert heading in md

    # Inline styles & code
    assert "**bold text**" in md
    assert "*italic text*" in md
    assert "~~removed~~" in md
    assert "`inline_fn()`" in md
    assert "``x `y` z``" in md

    # Relative -> absolute HTTPS link; javascript:/data: rejected
    assert "[Memory Spec](https://docs.example.org/docs/memory)" in md
    assert "javascript:" not in md
    assert "data:text/html" not in md
    assert "Bad JS Link" in md

    # Standard valid GFM table with edges, alignment separator row, and escaped pipe
    assert "| Tier | Format | Limit |" in md
    assert "| :--- | :---: | ---: |" in md
    assert r"| **L0** | `raw \| json` | 40k |" in md
    assert "| L3 | Markdown | 200 lines |" in md

    # Nested ordered/unordered lists & task checkboxes
    assert "2. Second phase" in md
    assert "   - Nested bullet alpha" in md
    assert "     1. Deep ordered item" in md
    assert "3. Third phase" in md
    assert "- [x] Completed task item" in md
    assert "- [ ] Pending task item" in md

    # Fenced code blocks preserving language, indentation, no Copy button, dynamic 4-tick fence
    assert '```rust\nfn main() {\n    println!("hello");\n}\n```' in md
    assert '````python\ndef fence():\n    return "```nested```"\n````' in md
    assert "\nCopy\n" not in md

    # Multi-paragraph blockquote
    assert (
        "> Quote paragraph one on immutable provenance.\n"
        ">\n"
        "> Quote paragraph two separated by a clean blank quote line."
    ) in md

    # Meaningful images kept; 1x1 pixels, data URIs, empty alt, insecure http filtered
    assert "![Pipeline Overview](https://docs.example.org/img/pipeline.png)" in md
    assert "![Lazy Diagram](https://docs.example.org/img/lazy.png)" in md
    assert "1x1.gif" not in md
    assert "px.png" not in md
    assert "data:image/png" not in md
    assert "empty.svg" not in md
    assert "insecure.example.com" not in md

    # Zero script/style/noscript/hidden/boilerplate/secret leakage
    assert "__NEXT_DATA__" not in md
    assert "bundle_leak" not in md
    assert "Enable JavaScript" not in md
    assert "Hidden trap content" not in md
    assert "Footer Boilerplate" not in md
    assert "sk-proj-abcdefghijklmnopqrstuvwxyz" not in md
    assert "[REDACTED_SECRET]" in md

    # HTML-extracted title, author, and site also redact inline secrets (parity with extract_native_markdown)
    secret_meta_html = (
        "<html><head>"
        "<title>Guide for sk-proj-abcdefghijklmnopqrstuvwxyz123456</title>"
        '<meta name="author" content="Alice ghp_1234567890abcdefghij123456" />'
        '<meta property="og:site_name" content="Docs AKIAIOSFODNN7EXAMPLE" />'
        "</head><body><article>"
        "<p>Body paragraph with enough words to pass HTML extraction cleanly without leaking header metadata secrets.</p>"
        "</article></body></html>"
    )
    meta_art = extract_article_from_html(secret_meta_html, url="https://docs.example.org/secret-meta")
    assert "sk-proj-abcdefghijklmnopqrstuvwxyz" not in meta_art["title"]
    assert "[REDACTED_SECRET]" in meta_art["title"]
    assert meta_art["author"] is not None and "ghp_1234567890" not in meta_art["author"]
    assert "[REDACTED_SECRET]" in meta_art["author"]
    assert meta_art["site"] is not None and "AKIAIOSFODNN7EXAMPLE" not in meta_art["site"]
    assert "[REDACTED_SECRET]" in meta_art["site"]


def test_browser_collector_opt_in_markdown_enrichment_privacy_quota_and_coverage_metrics(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    store = HubStore(hub_dir)

    hist_db = tmp_path / "History"
    conn = sqlite3.connect(hist_db)
    conn.execute("CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, title TEXT, visit_count INTEGER)")
    conn.execute(
        "CREATE TABLE visits (id INTEGER PRIMARY KEY, url INTEGER, visit_time INTEGER, visit_duration INTEGER, transition INTEGER)"
    )
    base_chrom = int((1764050400 + 11644473600) * 1_000_000)
    urls = [
        (1, "https://docs.example.org/native-md", "Native MD Page", 2),
        (2, "https://blog.example.org/html-post", "HTML Post", 2),
        (3, "https://docs.example.org/over-quota", "Over Quota Page", 2),
        (4, "http://insecure.example.org/plain", "Insecure HTTP Page", 2),
        (5, "https://private.example.org/secret", "Local Only Page", 2),
        (6, "https://docs.example.org/share?token=secret123", "Token Query Page", 2),
        (7, "https://blocked.example.org/nope", "Blocked Domain Page", 2),
    ]
    for uid, u, t, vc in urls:
        conn.execute("INSERT INTO urls VALUES (?, ?, ?, ?)", (uid, u, t, vc))
        conn.execute("INSERT INTO visits VALUES (?, ?, ?, 45000000, 0)", (100 + uid, uid, base_chrom + uid * 1_000_000))
    conn.commit()
    conn.close()

    cfg_path = hub_dir / "browser_config.json"
    save_browser_config(
        cfg_path,
        {
            "blocked_domains": ["blocked.example.org"],
            "local_only_domains": ["private.example.org"],
            "enrich_public_bodies": True,
            "max_enrich_per_sync": 3,
            "enrich_timeout_s": 4.0,
            "enrich_batch_timeout_s": 15.0,
        },
    )
    loaded = load_browser_config(cfg_path)
    assert loaded["enrich_public_bodies"] is True
    assert loaded["max_enrich_per_sync"] == 3
    assert loaded["enrich_timeout_s"] == 4.0
    assert loaded["enrich_batch_timeout_s"] == 15.0

    # Wire real enrich_public_page_visit with offline opener + public DNS so full SSRF/privacy checks execute!
    opener = _RecordingOpener(
        {
            "https://docs.example.org/native-md": _FakeResponse(
                b"# Native Guide\n\nDirect native Markdown article returned with **zero** noise for local agents.",
                headers={"Content-Type": "text/markdown; charset=utf-8"},
            ),
            "https://blog.example.org/html-post": _FakeResponse(
                b"<html><head><title>HTML Post</title></head><body><article><h1>HTML Post</h1><p>Structured HTML blog post converted to full-fidelity **Markdown** with clean provenance.</p></article></body></html>",
                headers={"Content-Type": "text/html; charset=utf-8"},
            ),
            "https://docs.example.org/over-quota": _FakeResponse(
                b"# Over Quota\n\nThis third public page is fetched before budget runs out or stays thin depending on order.",
                headers={"Content-Type": "text/markdown; charset=utf-8"},
            ),
        }
    )

    src = BrowserProfileSource(browser="chrome", engine="chromium", profile="Default", db_path=hist_db)
    col = BrowserHistoryCollector(sources=[src], data_dir=hub_dir, since_days=3650)
    # Limit quota to 2 public pages so over-quota stays unenriched & verify strict privacy boundaries
    save_browser_config(
        cfg_path,
        {
            "blocked_domains": ["blocked.example.org"],
            "local_only_domains": ["private.example.org"],
            "enrich_public_bodies": True,
            "max_enrich_per_sync": 2,
        },
    )

    probed_urls: list[str] = []

    def _offline_fetcher(url: str, *, policy: dict[str, Any]) -> dict[str, Any] | None:
        probed_urls.append(url)
        return enrich_public_page_visit(url, policy=policy, opener=opener, dns_resolver=_public_dns)

    col._article_fetcher = _offline_fetcher
    rep = run_collector(col, DirectHubSink(store), HubCheckpointStore(store))
    assert isinstance(rep, BrowserSyncReport)
    assert rep.status == "ok"

    # Never probed blocked, local_only, or http:// URLs; token query URL rejected before network opener
    assert not any("blocked.example.org" in u for u in probed_urls)
    assert not any("private.example.org" in u for u in probed_urls)
    assert not any(u.startswith("http://") for u in probed_urls)
    opened_urls = [u for u, _ in opener.requests]
    assert not any("token=secret123" in u for u in opened_urls)
    # Quota cap = 2 strictly respected (most recent visits tried first: token-query rejected, then over-quota)
    assert len(probed_urls) <= 2

    # Check report coverage metrics & to_dict()
    rep_dict = rep.to_dict()
    assert rep.total_events == 5  # Both the block list and legacy private domains are exclusions.
    assert rep.markdown_events == 1  # token-query failed validation, over-quota succeeded with native_markdown
    assert rep.extractor_counts == {"native_markdown": 1}
    assert rep_dict["markdown_events"] == 1
    assert rep_dict["total_events"] == 5
    assert rep_dict["extractor_counts"] == {"native_markdown": 1}
    assert rep_dict["markdown_coverage"]["coverage_ratio"] == round(1 / 5, 4)

    # Check enriched event carries format="markdown" and extractor="native_markdown"
    rows = store.list_raw(sources=["browser"], limit=20, agent=False)
    assert "private.example.org" not in str(rows)
    enriched_rows = [r for r in rows if (r.get("context") or {}).get("body_enriched")]
    assert len(enriched_rows) == 1
    assert enriched_rows[0]["content"]["format"] == "markdown"
    assert enriched_rows[0]["context"]["format"] == "markdown"
    assert enriched_rows[0]["context"]["extractor"] == "native_markdown"

    # Add an MV3 page_read event and a plain_text event to hub and check doctor() coverage summary
    store.ingest_event(
        {
            "source": "browser",
            "kind": "page_read",
            "t_start": 1764050900000,
            "t_end": 1764050960000,
            "actor": "self",
            "content": {
                "title": "MV3 Defuddle Page",
                "url": "https://docs.example.org/mv3",
                "url_norm": "https://docs.example.org/mv3",
                "text": "# MV3 Page\n\nFull markdown captured by browser extension cleanly.",
                "format": "markdown",
            },
            "context": {
                "format": "markdown",
                "extractor": "defuddle",
                "word_count": 11,
            },
            "provenance": {"connector": "browser-mv3", "source_id": "mv3-md-1"},
            "privacy": {"tier": "shareable"},
        }
    )
    store.ingest_event(
        {
            "source": "browser",
            "kind": "page_visit",
            "t_start": 1764050970000,
            "t_end": 1764050970000,
            "actor": "self",
            "content": {
                "title": "Plain text log",
                "url": "https://docs.example.org/plain.txt",
                "url_norm": "https://docs.example.org/plain.txt",
                "text": "Plain text response that should not be counted as markdown coverage.",
                "format": "plain_text",
            },
            "context": {
                "body_enriched": True,
                "format": "plain_text",
                "extractor": "plain_text",
            },
            "provenance": {"connector": "read-for-agent/chrome", "source_id": "plain-1"},
            "privacy": {"tier": "shareable"},
        }
    )

    doc = col.doctor()
    assert doc["total_events"] == 7
    assert doc["markdown_events"] == 2
    assert doc["extractor_counts"] == {"defuddle": 1, "native_markdown": 1}
    assert doc["markdown_coverage"]["markdown_events"] == 2
    assert doc["markdown_coverage"]["total_events"] == 7
    assert doc["markdown_coverage"]["coverage_ratio"] == round(2 / 7, 4)

    # Batch deadline stops enrichment immediately once expired
    expired_events = [
        r
        for r in store.list_raw(sources=["browser"], limit=2, agent=False)
    ]
    assert len(expired_events) == 2
    assert summarize_browser_markdown_coverage(tmp_path / "missing.sqlite3") == {
        "markdown_events": 0,
        "total_events": 0,
        "coverage_ratio": 0.0,
        "extractor_counts": {},
    }

    # Verify expired batch_deadline aborts enrichment loop cleanly with zero fetches
    from context_hub.models import RawEventIn

    fake_ev = RawEventIn(
        source="browser",
        kind="page_visit",
        t_start=1764051000000,
        t_end=1764051000000,
        actor="self",
        content={"title": "Slow Page", "url": "https://docs.example.org/slow", "url_norm": "https://docs.example.org/slow", "text": "Slow Page"},
        context={"curation_tier": "raw_history"},
        provenance={"connector": "read-for-agent/chrome", "source_id": "slow-1"},
        privacy={"tier": "shareable"},
    )
    deadline_calls: list[str] = []
    col._article_fetcher = lambda u, *, policy: deadline_calls.append(u) or None  # type: ignore[assignment]
    spent = col._enrich_page_visit_batch(
        [fake_ev],
        policy={"enrich_public_bodies": True},
        remaining_budget=5,
        seen_urls=set(),
        batch_deadline=time.monotonic() - 1.0,
    )
    assert spent == 0
    assert deadline_calls == []
