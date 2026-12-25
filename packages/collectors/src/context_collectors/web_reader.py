"""SSRF-hardened, privacy-gated public webpage Markdown extractor for browser visits (REC-246 / REC-287).

Design invariants:
  - Strictly public HTTPS ONLY (`https://`, standard port 443, zero embedded credentials, zero control/whitespace chars).
  - Fail-closed DNS & IP verification: every resolved address MUST be globally routable
    (blocking loopback, RFC1918, link-local/IMDS 169.254.169.254, CGNAT 100.64.0.0/10, multicast,
    reserved, unspecified, IPv4-mapped IPv6, 6to4, Teredo, and RFC 6052 NAT64 64:ff9b::/96).
  - DNS-rebinding (TOCTOU) prevention: pins the validated IP directly into the TLS socket while
    preserving SNI and hostname certificate verification (`server_hostname=host`).
  - Redirect hops are manually followed and re-validated against the full URL + DNS policy.
  - Sends zero cookies/Authorization headers, closes error sockets, enforces chunked Slowloris
    wall-clock deadline and hard byte cap.
  - Native Markdown First: negotiates `Accept: text/markdown, text/html;q=0.9, ...` and inspects
    strictly same-origin `<link rel="alternate" type="text/markdown" href="...">` links with full
    SSRF/privacy re-validation and clean fallback to full-fidelity HTML->Markdown conversion.
  - Pure stdlib Python HTML5-aware DOM parser & GFM Markdown serializer (H1-H6, bold/italic/strike/code,
    GFM tables with alignment, multi-level nested ordered/unordered/task lists, fenced code blocks
    preserving language, multi-paragraph blockquotes, absolute HTTPS link resolution, meaningful
    image filtering, UTF-8/GB18030/Big5 charset handling, and inline secret redaction).
"""

from __future__ import annotations

import contextlib
import html
import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any

from context_hub.browser_ingest import host_matches_rule
from context_hub.privacy import (
    EXTRA_SENSITIVE_URL_QUERY_KEYS,
    SENSITIVE_URL_KEY_RE,
    detect_secrets,
    sanitize_url_path,
    scrub_inline_urls,
    sensitive_url_param,
)

_MAX_EXTRACTED_CHARS = 40_000
_DEFAULT_MAX_BYTES = 1_500_000
_DEFAULT_TIMEOUT_S = 6.0
_DEFAULT_MAX_REDIRECTS = 3
_READ_CHUNK_BYTES = 16_384
_MAX_HTML_NODES = 40_000
_MAX_HTML_DEPTH = 128

_ACCEPT_HEADER = "text/markdown, text/html;q=0.9, application/xhtml+xml;q=0.8, text/plain;q=0.7"
_ALTERNATE_MD_ACCEPT_HEADER = "text/markdown, text/x-markdown;q=0.9"
_MARKDOWN_CONTENT_TYPES = frozenset({"text/markdown", "text/x-markdown"})
_ALLOWED_CONTENT_TYPES = frozenset(
    {"text/html", "application/xhtml+xml", "text/plain", "text/markdown", "text/x-markdown"}
)

_SENSITIVE_QUERY_KEYS = frozenset(
    {
        *EXTRA_SENSITIVE_URL_QUERY_KEYS,
        "token",
        "access_token",
        "id_token",
        "refresh_token",
        "auth",
        "auth_token",
        "sig",
        "signature",
        "secret",
        "client_secret",
        "key",
        "api_key",
        "apikey",
        "private_token",
        "session",
        "session_id",
        "sid",
        "ticket",
        "code",
        "password",
        "pwd",
        "invite",
        "share_token",
        "credential",
        "jwt",
        "bearer",
        "x-amz-signature",
        "x-amz-credential",
        "x-amz-security-token",
        "x-goog-signature",
    }
)
_PRIVATE_HOST_SUFFIXES = (".local", ".localhost", ".internal", ".lan", ".home", ".corp", ".intranet", ".arpa")
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_NAT64_WK_NET = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_NET = ipaddress.ip_network("64:ff9b:1::/48")

_INLINE_SECRET_RES = (
    re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{24,}\b", re.IGNORECASE),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]{10,4000}?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
)

_SKIP_TAGS = frozenset(
    {
        "script",
        "style",
        "noscript",
        "template",
        "svg",
        "iframe",
        "canvas",
        "audio",
        "video",
        "object",
        "embed",
        "form",
        "button",
        "select",
        "textarea",
        "option",
        "dialog",
        "menu",
        "head",
    }
)
_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
_AUTO_CLOSE_SAME_TAGS = frozenset({"p", "option", "dt", "dd"})
_BLOCK_CLOSES_P = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "div",
        "dl",
        "fieldset",
        "figure",
        "footer",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "ul",
    }
)
_P_CLOSE_BOUNDARY = frozenset({"body", "div", "article", "section", "main", "blockquote", "li", "td", "th", "figure"})
_BOILERPLATE_TAGS = frozenset({"nav", "footer", "aside"})
_PRIMARY_IDS = frozenset({"js_content", "main-content", "article-content", "post-content", "entry-content"})
_PRIMARY_CLASS_TOKENS = frozenset(
    {
        "rich_media_content",
        "markdown-body",
        "richcontent-inner",
        "post-richtext",
        "notion-page-content",
        "docx-editor-container",
        "article-content",
        "post-content",
        "entry-content",
    }
)
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_BLOCK_CONTAINER_TAGS = frozenset({"p", "div", "section", "article", "main", "header", "figcaption", "figure", "dl", "dt", "dd"})
_CHARSET_HEADER_RE = re.compile(r"charset\s*=\s*['\"]?([A-Za-z0-9._-]+)", re.IGNORECASE)
_META_CHARSET_RE = re.compile(
    rb"<meta[^>]+charset\s*=\s*['\"]?\s*([A-Za-z0-9._-]+)",
    re.IGNORECASE,
)
_LANG_CLASS_RE = re.compile(r"(?:^|\s)(?:language|lang)-([a-z0-9_+#.-]+)", re.IGNORECASE)
_GH_HIGHLIGHT_LANG_RE = re.compile(r"(?:^|\s)highlight-source-([a-z0-9_+#.-]+)", re.IGNORECASE)
_STYLE_TEXT_ALIGN_RE = re.compile(r"text-align\s*:\s*(left|center|right)\b", re.IGNORECASE)
_STYLE_DIM_RE = {
    "width": re.compile(r"(?:^|;)\s*width\s*:\s*(\d+(?:\.\d+)?)\s*px\b", re.IGNORECASE),
    "height": re.compile(r"(?:^|;)\s*height\s*:\s*(\d+(?:\.\d+)?)\s*px\b", re.IGNORECASE),
}
_TRACKER_IMG_FILENAME_RE = re.compile(
    r"(?:^|/)(?:1x1|0x0|spacer|blank|clear|pixel|beacon|px)\.(?:gif|png|jpe?g|webp|svg)$",
    re.IGNORECASE,
)
_DECORATIVE_ALT_WORDS = frozenset({"icon", "logo", "spacer", "pixel", "tracking", "bullet", "divider", "dot", "badge"})
_FENCE_LINE_RE = re.compile(r"^([ \t]*)(`{3,}|~{3,})(.*)$")
_LIST_LINE_RE = re.compile(r"^([ \t]*)(?:[-*+]|\d+\.)\s+")
_BLOCKQUOTE_LINE_RE = re.compile(r"^([ \t]*)>(?:\s|$)")
_TABLE_LINE_RE = re.compile(r"^\|.*\|$")
_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\n([\s\S]{1,2000}?)\n---[ \t]*(?:\n|$)")
_FRONTMATTER_KV_RE = re.compile(r"^([A-Za-z0-9_-]+)[ \t]*:[ \t]*(.*)$")
_MD_H1_RE = re.compile(r"^#[ \t]+(.+?)[ \t]*#*$")
_UNSAFE_URL_SCHEMES = frozenset({"javascript", "data", "vbscript", "file", "blob", "about"})


def redact_inline_secrets(text: str) -> str:
    out = scrub_inline_urls(text)
    for pat in _INLINE_SECRET_RES:
        out = pat.sub("[REDACTED_SECRET]", out)
    return out


def _is_ip_globally_routable(raw_ip: str) -> bool:
    try:
        ip = ipaddress.ip_address(raw_ip.split("%", 1)[0])
    except ValueError:
        return False

    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _is_ip_globally_routable(str(ip.ipv4_mapped))
        if ip.sixtofour is not None:
            return _is_ip_globally_routable(str(ip.sixtofour))
        if ip.teredo is not None:
            srv, cli = ip.teredo
            return _is_ip_globally_routable(str(srv)) and _is_ip_globally_routable(str(cli))
        if ip in _NAT64_LOCAL_NET:
            return False
        if ip in _NAT64_WK_NET:
            embedded_v4 = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
            return _is_ip_globally_routable(str(embedded_v4))

    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET:
        return False
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return False
    return bool(ip.is_global)


def _default_dns_resolver(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr and isinstance(sockaddr[0], str) and sockaddr[0] not in ips:
            ips.append(sockaddr[0])
    return ips


def _origin_tuple_https(url: str) -> tuple[str, str, int] | None:
    raw = (url or "").strip()
    if not raw or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in raw):
        return None
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        return None
    if parsed.scheme.lower() != "https":
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    eff_port = 443 if port is None else port
    if eff_port != 443:
        return None
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return None
    return ("https", host, eff_port)


def _is_same_origin_https(base_url: str, candidate_url: str) -> bool:
    base_orig = _origin_tuple_https(base_url)
    cand_orig = _origin_tuple_https(candidate_url)
    return base_orig is not None and cand_orig is not None and base_orig == cand_orig


def _validate_and_resolve_public_url(
    url: str,
    *,
    blocked_domains: list[str] | tuple[str, ...] | set[str] | None = None,
    local_only_domains: list[str] | tuple[str, ...] | set[str] | None = None,
    sensitive_substrings: tuple[str, ...] = (),
    noise_hosts: frozenset[str] = frozenset(),
    noise_host_prefixes: tuple[str, ...] = (),
    noise_path_markers: tuple[str, ...] = (),
    dns_resolver: Callable[[str], list[str]] | None = None,
) -> tuple[bool, str, list[str]]:
    raw = (url or "").strip()
    if not raw or len(raw) > 2048:
        return False, "invalid_url", []
    if any(ord(c) <= 0x20 or ord(c) == 0x7F for c in raw):
        return False, "control_or_whitespace_in_url", []
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        return False, "parse_error", []

    if parsed.scheme.lower() != "https":
        return False, "https_only", []
    if parsed.username is not None or parsed.password is not None:
        return False, "credentials_forbidden", []
    try:
        port = parsed.port
    except ValueError:
        return False, "invalid_port", []
    if port not in (None, 443):
        return False, "non_standard_port", []

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or "." not in host or len(host) > 253:
        return False, "non_public_host", []
    if any(not lbl or len(lbl) > 63 for lbl in host.split(".")):
        return False, "invalid_host_label", []
    if host in noise_hosts or any(host.endswith(sfx) for sfx in _PRIVATE_HOST_SUFFIXES):
        return False, "private_or_noise_host", []
    if any(host.startswith(pref) for pref in noise_host_prefixes):
        return False, "auth_host", []

    try:
        ipaddress.ip_address(host)
        return False, "ip_literal_forbidden", []
    except ValueError:
        pass

    low_url = raw.lower()
    raw_path = urllib.parse.urlsplit(raw).path
    if sanitize_url_path(raw_path) != raw_path or "[redacted]" in urllib.parse.unquote(raw_path).lower():
        return False, "credentials_in_path", []
    path = (parsed.path or "").lower()
    if any(marker in path for marker in noise_path_markers):
        return False, "auth_or_noise_path", []
    if any(sub in low_url for sub in sensitive_substrings):
        return False, "sensitive_domain", []

    def _matches_domain(domain_list: list[str] | tuple[str, ...] | set[str] | None) -> bool:
        return any(host_matches_rule(host, d) for d in domain_list or ())

    if _matches_domain(blocked_domains):
        return False, "blocked_domain", []
    if _matches_domain(local_only_domains):
        return False, "local_only_domain", []

    for qk, qv in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
        kl = qk.strip().lower()
        if kl in _SENSITIVE_QUERY_KEYS or SENSITIVE_URL_KEY_RE.search(kl) or sensitive_url_param(qk, qv):
            return False, "sensitive_query_param", []
        if qv and detect_secrets(qv):
            return False, "secret_in_query_value", []

    resolver = dns_resolver or _default_dns_resolver
    try:
        ips = resolver(host)
    except (OSError, UnicodeError):
        return False, "dns_failed", []
    if not ips:
        return False, "dns_empty", []
    if not all(_is_ip_globally_routable(ip) for ip in ips):
        return False, "non_global_ip", []

    return True, "ok", list(ips)


def validate_public_fetch_url(
    url: str,
    *,
    blocked_domains: list[str] | tuple[str, ...] | set[str] | None = None,
    local_only_domains: list[str] | tuple[str, ...] | set[str] | None = None,
    sensitive_substrings: tuple[str, ...] = (),
    noise_hosts: frozenset[str] = frozenset(),
    noise_host_prefixes: tuple[str, ...] = (),
    noise_path_markers: tuple[str, ...] = (),
    dns_resolver: Callable[[str], list[str]] | None = None,
) -> tuple[bool, str]:
    """Verify URL is strictly public HTTPS, privacy-allowed, and resolves only to global IPs."""
    ok, reason, _ = _validate_and_resolve_public_url(
        url,
        blocked_domains=blocked_domains,
        local_only_domains=local_only_domains,
        sensitive_substrings=sensitive_substrings,
        noise_hosts=noise_hosts,
        noise_host_prefixes=noise_host_prefixes,
        noise_path_markers=noise_path_markers,
        dns_resolver=dns_resolver,
    )
    return ok, reason


def decode_html_bytes(raw_bytes: bytes, content_type: str = "") -> str:
    """Decode HTML/Markdown bytes honoring Content-Type, <meta charset>, UTF-8, and GB18030 without mojibake."""
    if not raw_bytes:
        return ""
    candidates: list[str] = []

    def _add_enc(raw_enc: str) -> None:
        norm = raw_enc.strip().lower().replace("_", "-")
        if not norm:
            return
        if norm in {"gb2312", "gbk", "cp936", "x-gbk"}:
            norm = "gb18030"
        elif norm in {"utf8"}:
            norm = "utf-8"
        if norm not in candidates:
            candidates.append(norm)

    hm = _CHARSET_HEADER_RE.search(content_type or "")
    if hm:
        _add_enc(hm.group(1))
    mm = _META_CHARSET_RE.search(raw_bytes[:4096])
    if mm:
        with contextlib.suppress(UnicodeDecodeError):
            _add_enc(mm.group(1).decode("ascii"))
    for fallback in ("utf-8-sig", "gb18030", "big5"):
        _add_enc(fallback)

    for enc in candidates:
        try:
            return raw_bytes.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def _count_words(text: str) -> int:
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    latin = len(re.findall(r"[A-Za-z0-9_]+", re.sub(r"[\u4e00-\u9fff]+", " ", text)))
    return cjk + latin


def _looks_like_html_document(text: str) -> bool:
    head = (text or "").lstrip()[:256].lower()
    return head.startswith(("<!doctype html", "<html", "<head", "<body"))


def normalize_markdown_text(raw: str) -> str:
    """Normalize Markdown while preserving fenced code blocks, nested list indents, blockquotes, and GFM tables."""
    text = (raw or "").replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    for ln in text.split("\n"):
        if in_fence:
            out.append(ln.rstrip())
            fm = _FENCE_LINE_RE.match(ln)
            if fm and fm.group(2)[0] == fence_char and len(fm.group(2)) >= fence_len and not fm.group(3).strip():
                in_fence = False
                fence_char = ""
                fence_len = 0
            continue

        fm = _FENCE_LINE_RE.match(ln)
        if fm:
            in_fence = True
            fence_char = fm.group(2)[0]
            fence_len = len(fm.group(2))
            lead = fm.group(1).replace("\t", "  ")
            info = fm.group(3).strip()
            out.append(f"{lead}{fm.group(2)}{info}")
            continue

        expanded = ln.replace("\t", "  ").rstrip()
        if not expanded.strip():
            if out and out[-1] != "":
                out.append("")
            continue

        if _LIST_LINE_RE.match(expanded):
            lead_len = len(expanded) - len(expanded.lstrip(" "))
            body = re.sub(r"[ \t]{2,}", " ", expanded[lead_len:])
            clean = (" " * lead_len) + body
            out.append(clean)
            continue

        if _BLOCKQUOTE_LINE_RE.match(expanded):
            lead_len = len(expanded) - len(expanded.lstrip(" "))
            clean = (" " * lead_len) + expanded[lead_len:].rstrip()
            out.append(clean)
            continue

        stripped = expanded.strip()
        if _TABLE_LINE_RE.match(stripped):
            out.append(stripped)
            continue

        # Preserve indented continuation lines belonging to a list item (even after a blank line)
        prev_non_empty = next((x for x in reversed(out) if x), "")
        if expanded.startswith("  ") and prev_non_empty and (
            _LIST_LINE_RE.match(prev_non_empty) or prev_non_empty.startswith("  ")
        ):
            lead_len = len(expanded) - len(expanded.lstrip(" "))
            body = re.sub(r"[ \t]{2,}", " ", expanded[lead_len:])
            out.append((" " * lead_len) + body)
            continue

        clean = re.sub(r"[ \t]{2,}", " ", stripped)
        is_structural = bool(
            clean.startswith(("#", ">", "|", "---", "***", "___")) or _LIST_LINE_RE.match(clean)
        )
        if not is_structural and out and out[-1] == clean and len(clean) < 80:
            continue
        out.append(clean)

    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def _parse_frontmatter(raw: str) -> tuple[dict[str, str], str]:
    m = _FRONTMATTER_RE.match(raw)
    if not m:
        return {}, raw
    block = m.group(1)
    meta: dict[str, str] = {}
    matched_lines = 0
    for line in block.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        kvm = _FRONTMATTER_KV_RE.match(s)
        if not kvm:
            continue
        matched_lines += 1
        key = kvm.group(1).strip().lower()
        val = kvm.group(2).strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1].strip()
        if val and key not in meta:
            meta[key] = val
    if matched_lines == 0:
        return {}, raw
    return meta, raw[m.end() :]


def _first_markdown_heading(md: str) -> str:
    in_fence = False
    for ln in md.splitlines():
        s = ln.strip()
        if s.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = _MD_H1_RE.match(s)
        if m:
            return m.group(1).strip()
    return ""


def _summarize_markdown(md: str, fallback: str = "") -> str:
    if fallback.strip():
        return redact_inline_secrets(fallback.strip()).replace("\n", " ")[:280].strip()
    for para in md.split("\n\n"):
        cleaned = para.strip()
        if not cleaned or cleaned.startswith(("```", "~~~", "|")):
            continue
        plain = re.sub(r"^#+\s+", "", cleaned).strip()
        if len(plain) >= 24:
            return redact_inline_secrets(plain).replace("\n", " ")[:280].strip()
    return redact_inline_secrets(md).replace("\n", " ")[:280].strip()


def extract_native_markdown(
    raw_markdown: str,
    *,
    url: str = "",
    fallback_title: str = "",
    fallback_summary: str = "",
    fallback_author: str | None = None,
    fallback_site: str | None = None,
) -> dict[str, Any] | None:
    """Normalize and redact a native `text/markdown` document."""
    if not raw_markdown or _looks_like_html_document(raw_markdown):
        return None
    text = raw_markdown.replace("\r\n", "\n").replace("\r", "\n")
    fm, body = _parse_frontmatter(text)
    normalized = normalize_markdown_text(body)
    redacted = redact_inline_secrets(normalized)
    safe_md = redacted[:_MAX_EXTRACTED_CHARS].strip()
    if len(safe_md) < 40:
        return None

    heading_title = _first_markdown_heading(safe_md)
    title = (
        fm.get("title")
        or heading_title
        or fallback_title
        or url
    ).strip()[:220]
    author = fm.get("author") or fallback_author or None
    site = fm.get("site") or fm.get("site_name") or fallback_site or None
    desc = fm.get("description") or fm.get("summary") or fallback_summary or ""

    return {
        "title": redact_inline_secrets(title)[:220],
        "markdown": safe_md,
        "truncated": len(redacted) > _MAX_EXTRACTED_CHARS,
        "summary": _summarize_markdown(safe_md, desc),
        "author": redact_inline_secrets(author) if author else None,
        "site": redact_inline_secrets(site) if site else None,
        "format": "markdown",
        "extractor": "native_markdown",
        "word_count": _count_words(safe_md),
    }


@dataclass(slots=True)
class _HtmlNode:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    text: str = ""
    children: list[_HtmlNode] = field(default_factory=list)


class _PublicArticleHTMLParser(HTMLParser):
    """Stdlib HTML5-aware DOM parser extracting primary content, clean tree, meta, alternate links, and JSON-LD."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.root = _HtmlNode(tag="#root")
        self.body_node: _HtmlNode | None = None
        self.title_chunks: list[str] = []
        self.h1_chunks: list[str] = []
        self.meta: dict[str, str] = {}
        self.base_href: str = ""
        self.markdown_alternate_hrefs: list[str] = []
        self.json_ld_raw: list[str] = []

        # Stack of (tag_name, node_or_None, is_skip_owner)
        self._stack: list[tuple[str, _HtmlNode | None, bool]] = [("#root", self.root, False)]
        self._skip_count = 0
        self._node_count = 0
        self.truncated = False
        self._in_title = False
        self._title_done = False
        self._in_h1 = False
        self._in_json_ld = False
        self._json_ld_buf: list[str] = []

    @staticmethod
    def _is_hidden_attrs(attrs: dict[str, str]) -> bool:
        if "hidden" in attrs:
            return True
        if attrs.get("aria-hidden", "").strip().lower() == "true":
            return True
        style = attrs.get("style", "").lower()
        return bool(style and (re.search(r"display\s*:\s*none", style) or re.search(r"visibility\s*:\s*hidden", style)))

    def _current_node(self) -> _HtmlNode | None:
        for _, node, _ in reversed(self._stack):
            if node is not None:
                return node
        return self.root

    def _push(self, tag: str, node: _HtmlNode | None, is_skip: bool) -> None:
        if len(self._stack) >= _MAX_HTML_DEPTH:
            self.truncated = True
            return
        self._stack.append((tag, node, is_skip))
        if is_skip:
            self._skip_count += 1

    def _pop_one(self) -> tuple[str, _HtmlNode | None, bool] | None:
        if len(self._stack) <= 1:
            return None
        tag, node, is_skip = self._stack.pop()
        if is_skip:
            self._skip_count = max(0, self._skip_count - 1)
        if tag == "h1":
            self._in_h1 = False
        return tag, node, is_skip

    def _pop_to_tag(self, target: str) -> bool:
        for idx in range(len(self._stack) - 1, 0, -1):
            if self._stack[idx][0] == target:
                while len(self._stack) > idx:
                    self._pop_one()
                return True
        return False

    def _auto_close_within(self, targets: frozenset[str], boundaries: frozenset[str]) -> None:
        for idx in range(len(self._stack) - 1, 0, -1):
            tg = self._stack[idx][0]
            if tg in targets:
                while len(self._stack) > idx:
                    self._pop_one()
                return
            if tg in boundaries:
                return

    def handle_starttag(self, tag: str, raw_attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attrs = {k.lower(): (v or "") for k, v in raw_attrs}

        inside_non_head_skip = any(
            (is_skip or tg in _SKIP_TAGS) and tg != "head" for tg, _, is_skip in self._stack
        )

        if t == "meta":
            if inside_non_head_skip:
                return
            key = (attrs.get("property") or attrs.get("name") or "").strip().lower()
            val = attrs.get("content", "").strip()
            if key and val and key not in self.meta:
                self.meta[key] = html.unescape(val)
            return

        if t == "base":
            if inside_non_head_skip:
                return
            href = html.unescape(attrs.get("href", "")).strip()
            if href and not self.base_href:
                self.base_href = href
            return

        if t == "link":
            if inside_non_head_skip:
                return
            rel_tokens = {tok.strip().lower() for tok in attrs.get("rel", "").split() if tok.strip()}
            ltype = attrs.get("type", "").split(";", 1)[0].strip().lower()
            href = html.unescape(attrs.get("href", "")).strip()
            if (
                "alternate" in rel_tokens
                and ltype in _MARKDOWN_CONTENT_TYPES
                and href
                and href not in self.markdown_alternate_hrefs
                and len(self.markdown_alternate_hrefs) < 8
            ):
                self.markdown_alternate_hrefs.append(href)
            return

        if t == "body":
            self._pop_to_tag("head")
            self._in_title = False
            node = _HtmlNode(tag="body", attrs=attrs)
            if self.body_node is None:
                self.body_node = node
            parent = self._current_node()
            if parent is not None and self._node_count < _MAX_HTML_NODES:
                parent.children.append(node)
                self._node_count += 1
            self._push("body", node, False)
            return

        # HTML5 implicit close rules (scoped to boundaries so nested lists/tables never collapse outer nodes)
        if t in _AUTO_CLOSE_SAME_TAGS and self._stack[-1][0] == t:
            self._pop_one()
        elif t == "li":
            self._auto_close_within(frozenset({"li"}), frozenset({"ul", "ol", "menu", "body"}))
        elif t in {"td", "th"}:
            self._auto_close_within(frozenset({"td", "th"}), frozenset({"tr", "table", "body"}))
        elif t == "tr":
            self._auto_close_within(frozenset({"tr"}), frozenset({"table", "thead", "tbody", "tfoot", "body"}))
        elif t in _BLOCK_CLOSES_P:
            self._auto_close_within(frozenset({"p"}), _P_CLOSE_BOUNDARY)

        if t in _VOID_TAGS:
            if self._skip_count > 0 or self._is_hidden_attrs(attrs):
                return
            if t == "input" and attrs.get("type", "").strip().lower() != "checkbox":
                return
            if t in {"br", "hr", "img", "input"}:
                parent = self._current_node()
                if parent is not None and self._node_count < _MAX_HTML_NODES:
                    parent.children.append(_HtmlNode(tag=t, attrs=attrs))
                    self._node_count += 1
            return

        if t == "title":
            if not inside_non_head_skip and not self._title_done:
                self._in_title = True
            self._push("title", None, False)
            return

        if t == "script":
            if attrs.get("type", "").strip().lower().startswith("application/ld+json"):
                self._in_json_ld = True
                self._json_ld_buf = []
            self._push("script", None, True)
            return

        if self._skip_count > 0:
            self._push(t, None, False)
            return

        if t in _SKIP_TAGS or self._is_hidden_attrs(attrs):
            self._push(t, None, True)
            return

        node = _HtmlNode(tag=t, attrs=attrs)
        parent = self._current_node()
        if parent is not None and self._node_count < _MAX_HTML_NODES:
            parent.children.append(node)
            self._node_count += 1
        self._push(t, node, False)
        if t == "h1" and not self.h1_chunks:
            self._in_h1 = True

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _VOID_TAGS:
            return
        if t == "title":
            if self._in_title:
                self._in_title = False
                self._title_done = True
            self._pop_to_tag("title")
            return
        if t == "script" and self._in_json_ld:
            self._in_json_ld = False
            raw = "".join(self._json_ld_buf).strip()
            if raw and len(raw) <= 400_000:
                self.json_ld_raw.append(raw)
            self._json_ld_buf = []
            self._pop_to_tag("script")
            return
        self._pop_to_tag(t)

    def handle_data(self, data: str) -> None:
        if self._in_json_ld:
            self._json_ld_buf.append(data)
            return
        if self._in_title:
            self.title_chunks.append(data)
            return
        if self._skip_count > 0:
            return
        if self._in_h1:
            self.h1_chunks.append(data)
        parent = self._current_node()
        if parent is not None and self._node_count < _MAX_HTML_NODES:
            parent.children.append(_HtmlNode(tag="#text", text=data))
            self._node_count += 1

    def handle_entityref(self, name: str) -> None:
        self.handle_data(html.unescape(f"&{name};"))

    def handle_charref(self, name: str) -> None:
        self.handle_data(html.unescape(f"&#{name};"))


def _is_primary_container_node(node: _HtmlNode) -> bool:
    if node.tag in {"article", "main"}:
        return True
    if node.attrs.get("role", "").strip().lower() == "main":
        return True
    if node.attrs.get("itemprop", "").strip().lower() == "articlebody":
        return True
    if node.attrs.get("id", "").strip().lower() in _PRIMARY_IDS:
        return True
    classes = {c.strip().lower() for c in node.attrs.get("class", "").split() if c.strip()}
    return bool(classes & _PRIMARY_CLASS_TOKENS)


def _find_top_primary_nodes(root: _HtmlNode) -> list[_HtmlNode]:
    found: list[_HtmlNode] = []

    def _walk(node: _HtmlNode) -> None:
        if node.tag in _BOILERPLATE_TAGS:
            return
        if _is_primary_container_node(node):
            found.append(node)
            return
        for ch in node.children:
            if ch.tag != "#text":
                _walk(ch)

    _walk(root)
    return found


def _resolve_effective_base_url(page_url: str, base_href: str) -> str:
    clean_page = (page_url or "").strip()
    if not base_href:
        return clean_page
    try:
        resolved = urllib.parse.urljoin(clean_page, base_href) if clean_page else base_href
        parsed = urllib.parse.urlparse(resolved)
        if parsed.scheme.lower() in {"https", "http"} and parsed.hostname:
            return resolved
    except ValueError:
        pass
    return clean_page


def _resolve_safe_url(raw_href: str, base_url: str, *, https_only: bool = False) -> str | None:
    href = html.unescape(raw_href or "").strip()
    if not href or href.startswith("#"):
        return None
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in href):
        return None
    # Check explicit scheme before urljoin so javascript:/data: never slip through
    colon_idx = href.find(":")
    if colon_idx > 0 and all(ch.isalnum() or ch in "+-." for ch in href[:colon_idx]):
        scheme_raw = href[:colon_idx].lower()
        if scheme_raw in _UNSAFE_URL_SCHEMES:
            return None
    try:
        resolved = urllib.parse.urljoin(base_url, href) if base_url else href
        parsed = urllib.parse.urlparse(resolved)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if https_only:
        if scheme != "https":
            return None
    elif scheme not in {"https", "http"}:
        return None
    if not parsed.hostname:
        return None
    # Strip embedded credentials cleanly
    netloc = parsed.hostname
    if ":" in netloc and not netloc.startswith("["):
        netloc = f"[{netloc}]"
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is not None and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
        netloc = f"{netloc}:{port}"
    rebuilt = urllib.parse.urlunparse((scheme, netloc, parsed.path, parsed.params, parsed.query, parsed.fragment))
    return rebuilt.replace(" ", "%20").replace("(", "%28").replace(")", "%29")


def _parse_px_dimension(attrs: dict[str, str], key: str) -> float | None:
    raw = attrs.get(key, "").strip().lower()
    if raw:
        m = re.match(r"^(\d+(?:\.\d+)?)(?:px)?$", raw)
        if m:
            with contextlib.suppress(ValueError):
                return float(m.group(1))
    style = attrs.get("style", "")
    if style:
        sm = _STYLE_DIM_RE[key].search(style)
        if sm:
            with contextlib.suppress(ValueError):
                return float(sm.group(1))
    return None


def _render_image_node(node: _HtmlNode, base_url: str) -> str:
    role = node.attrs.get("role", "").strip().lower()
    if role in {"presentation", "none"}:
        return ""
    alt = re.sub(r"\s+", " ", html.unescape(node.attrs.get("alt", ""))).strip()
    if len(alt) < 2:
        return ""
    w = _parse_px_dimension(node.attrs, "width")
    h = _parse_px_dimension(node.attrs, "height")
    if (w is not None and w <= 3) or (h is not None and h <= 3):
        return ""
    if w is not None and h is not None and w <= 24 and h <= 24:
        return ""

    src = (node.attrs.get("src") or "").strip()
    if not src or src.lower().startswith("data:"):
        for lazy_attr in ("data-src", "data-original", "data-lazy-src"):
            cand = (node.attrs.get(lazy_attr) or "").strip()
            if cand and not cand.lower().startswith("data:"):
                src = cand
                break
    safe_src = _resolve_safe_url(src, base_url, https_only=True)
    if not safe_src:
        return ""
    parsed_src = urllib.parse.urlparse(safe_src)
    if _TRACKER_IMG_FILENAME_RE.search(parsed_src.path or ""):
        return ""
    if alt.lower() in _DECORATIVE_ALT_WORDS and (w is None or w < 48) and (h is None or h < 48):
        return ""
    clean_alt = redact_inline_secrets(alt).replace("[", r"\[").replace("]", r"\]")[:200]
    return f"![{clean_alt}]({safe_src})"


def _wrap_inline_marker(marker: str, inner: str) -> str:
    if not inner or not inner.strip():
        return inner
    lead = inner[: len(inner) - len(inner.lstrip())]
    trail = inner[len(inner.rstrip()) :]
    core = inner.strip()
    if not core:
        return inner
    return f"{lead}{marker}{core}{marker}{trail}"


def _format_inline_code(raw: str) -> str:
    cleaned = re.sub(r"\s+", " ", raw).strip()
    if not cleaned:
        return ""
    max_run = max((len(m.group(0)) for m in re.finditer(r"`+", cleaned)), default=0)
    fence = "`" * (max_run + 1)
    if cleaned.startswith("`") or cleaned.endswith("`"):
        return f"{fence} {cleaned} {fence}"
    return f"{fence}{cleaned}{fence}"


def _collect_raw_text(node: _HtmlNode) -> str:
    if node.tag == "#text":
        return node.text
    if node.tag == "br":
        return "\n"
    return "".join(_collect_raw_text(ch) for ch in node.children)


def _detect_code_lang(pre_node: _HtmlNode, ancestor_classes: tuple[str, ...]) -> str:
    candidates: list[_HtmlNode] = []
    for ch in pre_node.children:
        if ch.tag == "code":
            candidates.append(ch)
            break
    candidates.append(pre_node)

    for el in candidates:
        for attr in ("data-lang", "data-language", "data-code-language"):
            val = el.attrs.get(attr, "").strip()
            if val and re.match(r"^[A-Za-z0-9_+#.-]{1,32}$", val):
                return val.lower()
        cls = el.attrs.get("class", "")
        if cls:
            m = _LANG_CLASS_RE.search(cls)
            if m:
                return m.group(1).lower()
            gm = _GH_HIGHLIGHT_LANG_RE.search(cls)
            if gm:
                return gm.group(1).lower()

    for cls in reversed(ancestor_classes):
        gm = _GH_HIGHLIGHT_LANG_RE.search(cls)
        if gm:
            return gm.group(1).lower()
        m = _LANG_CLASS_RE.search(cls)
        if m:
            return m.group(1).lower()
    return ""


def _extract_leading_checkbox(li_node: _HtmlNode) -> tuple[bool | None, _HtmlNode | None]:
    """Find a leading `<input type='checkbox'>` inside `<li>` (directly or inside leading `<p>`/`<label>`)."""
    for ch in li_node.children:
        if ch.tag == "#text":
            if ch.text.strip():
                return None, None
            continue
        if ch.tag == "input" and ch.attrs.get("type", "").strip().lower() == "checkbox":
            return ("checked" in ch.attrs), ch
        if ch.tag in {"p", "label", "span", "div"}:
            for sub in ch.children:
                if sub.tag == "#text":
                    if sub.text.strip():
                        return None, None
                    continue
                if sub.tag == "input" and sub.attrs.get("type", "").strip().lower() == "checkbox":
                    return ("checked" in sub.attrs), sub
                return None, None
        return None, None
    return None, None


def _cell_alignment(cell: _HtmlNode) -> str:
    align = cell.attrs.get("align", "").strip().lower()
    if align in {"left", "center", "right"}:
        return align
    style = cell.attrs.get("style", "")
    if style:
        m = _STYLE_TEXT_ALIGN_RE.search(style)
        if m:
            return m.group(1).lower()
    return ""


def _collect_table_rows(table_node: _HtmlNode) -> tuple[list[_HtmlNode], bool]:
    """Collect direct `<tr>` rows belonging to `table_node` (skipping nested tables)."""
    rows: list[_HtmlNode] = []
    has_th = False

    def _visit(node: _HtmlNode) -> None:
        nonlocal has_th
        for ch in node.children:
            if ch.tag == "tr":
                rows.append(ch)
                if any(c.tag == "th" for c in ch.children):
                    has_th = True
            elif ch.tag in {"thead", "tbody", "tfoot"}:
                _visit(ch)

    _visit(table_node)
    return rows, has_th


def _render_node_to_markdown(
    root: _HtmlNode,
    *,
    base_url: str = "",
    strip_boilerplate: bool = True,
) -> str:
    consumed_checkboxes: set[int] = set()

    def _render_children(node: _HtmlNode, ancestors: tuple[str, ...]) -> str:
        parts: list[str] = []
        cls = node.attrs.get("class", "")
        next_anc = (*ancestors, cls) if cls else ancestors
        for ch in node.children:
            piece = _render(ch, next_anc)
            if piece:
                parts.append(piece)
        return "".join(parts)

    def _render_table(table_node: _HtmlNode, ancestors: tuple[str, ...]) -> str:
        rows, has_th = _collect_table_rows(table_node)
        role = table_node.attrs.get("role", "").strip().lower()
        if role in {"presentation", "none"} and not has_th:
            return f"\n\n{_render_children(table_node, ancestors).strip()}\n\n"
        if not rows:
            return ""

        parsed_rows: list[list[tuple[str, str]]] = []
        for tr in rows:
            cells: list[tuple[str, str]] = []
            for cell in tr.children:
                if cell.tag not in {"td", "th"}:
                    continue
                raw_cell = _render_children(cell, ancestors)
                lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw_cell.replace("\r\n", "\n").split("\n")]
                cell_text = "<br>".join(ln for ln in lines if ln)
                cell_text = re.sub(r"(?<!\\)\|", r"\\|", cell_text)
                cells.append((cell_text, _cell_alignment(cell)))
            if cells:
                parsed_rows.append(cells)

        if not parsed_rows or all(not txt for r in parsed_rows for txt, _ in r):
            return ""

        col_count = max(len(r) for r in parsed_rows)
        header = parsed_rows[0] + [("", "")] * (col_count - len(parsed_rows[0]))
        aligns: list[str] = []
        for idx in range(col_count):
            al = header[idx][1]
            if not al and len(parsed_rows) > 1 and idx < len(parsed_rows[1]):
                al = parsed_rows[1][idx][1]
            if al == "left":
                aligns.append(":---")
            elif al == "center":
                aligns.append(":---:")
            elif al == "right":
                aligns.append("---:")
            else:
                aligns.append("---")

        md_lines = [
            "| " + " | ".join(txt for txt, _ in header) + " |",
            "| " + " | ".join(aligns) + " |",
        ]
        for row in parsed_rows[1:]:
            padded = row + [("", "")] * (col_count - len(row))
            md_lines.append("| " + " | ".join(txt for txt, _ in padded) + " |")
        return "\n\n" + "\n".join(md_lines) + "\n\n"

    def _render_list(list_node: _HtmlNode, indent: str, ancestors: tuple[str, ...]) -> str:
        ordered = list_node.tag == "ol"
        start = 1
        if ordered:
            raw_start = list_node.attrs.get("start", "").strip()
            if raw_start.isdigit() and int(raw_start) > 0:
                start = int(raw_start)

        cls = list_node.attrs.get("class", "")
        next_anc = (*ancestors, cls) if cls else ancestors
        lines: list[str] = []
        idx = start

        for ch in list_node.children:
            if ch.tag == "#text":
                continue
            if ch.tag in {"ul", "ol"}:
                nested = _render_list(ch, indent + "  ", next_anc)
                if nested:
                    lines.append(nested)
                continue
            if ch.tag != "li":
                rendered = _render(ch, next_anc).strip()
                if rendered:
                    lines.append(f"{indent}{rendered}")
                continue

            checked, cb_node = _extract_leading_checkbox(ch)
            if cb_node is not None:
                consumed_checkboxes.add(id(cb_node))

            if checked is not None:
                marker = "- [x] " if checked else "- [ ] "
                child_indent = indent + "  "
            elif ordered:
                marker = f"{idx}. "
                idx += 1
                child_indent = indent + (" " * len(marker))
            else:
                marker = "- "
                child_indent = indent + "  "

            text_parts: list[str] = []
            nested_blocks: list[str] = []
            for item_ch in ch.children:
                if item_ch.tag in {"ul", "ol"}:
                    sub = _render_list(item_ch, child_indent, next_anc)
                    if sub:
                        nested_blocks.append(sub)
                else:
                    piece = _render(item_ch, next_anc)
                    if piece:
                        text_parts.append(piece)

            item_body = normalize_markdown_text("".join(text_parts))
            if item_body:
                body_lines = item_body.split("\n")
                lines.append(f"{indent}{marker}{body_lines[0]}")
                for extra in body_lines[1:]:
                    lines.append(f"{child_indent}{extra}" if extra.strip() else "")
            elif nested_blocks or checked is not None:
                lines.append(f"{indent}{marker}".rstrip())

            lines.extend(nested_blocks)

        result = "\n".join(lines).strip("\n")
        if not result:
            return ""
        return f"\n\n{result}\n\n" if not indent else result

    def _render(node: _HtmlNode, ancestors: tuple[str, ...]) -> str:
        t = node.tag
        if t == "#text":
            return re.sub(r"\s+", " ", node.text)
        if t == "#root":
            return _render_children(node, ancestors)
        if strip_boilerplate and t in _BOILERPLATE_TAGS:
            return ""
        if t == "input":
            if id(node) in consumed_checkboxes:
                return ""
            return ""
        if t == "br":
            return "\n"
        if t == "hr":
            return "\n\n---\n\n"
        if t == "img":
            return _render_image_node(node, base_url)
        if t == "pre":
            raw_code = _collect_raw_text(node).replace("\r\n", "\n").replace("\r", "\n")
            raw_code = raw_code.strip("\n")
            if not raw_code.strip():
                return ""
            lang = _detect_code_lang(node, ancestors)
            max_ticks = max((len(m.group(0)) for m in re.finditer(r"`+", raw_code)), default=0)
            fence = "`" * max(3, max_ticks + 1)
            return f"\n\n{fence}{lang}\n{raw_code.rstrip()}\n{fence}\n\n"
        if t == "code":
            return _format_inline_code(_collect_raw_text(node))
        if t == "table":
            return _render_table(node, ancestors)
        if t in {"ul", "ol"}:
            return _render_list(node, "", ancestors)

        inner = _render_children(node, ancestors)
        if t in {"strong", "b"}:
            return _wrap_inline_marker("**", inner)
        if t in {"em", "i"}:
            return _wrap_inline_marker("*", inner)
        if t in {"del", "s", "strike"}:
            return _wrap_inline_marker("~~", inner)
        if t == "a":
            label = re.sub(r"\s+", " ", inner).strip()
            if not label:
                return ""
            safe_href = _resolve_safe_url(node.attrs.get("href", ""), base_url, https_only=False)
            if safe_href and safe_href != label and len(label) <= 240:
                lead = " " if inner[:1].isspace() else ""
                trail = " " if inner[-1:].isspace() else ""
                return f"{lead}[{label}]({safe_href}){trail}"
            return inner

        trimmed = inner.strip()
        if not trimmed:
            return ""

        if t in _HEADING_TAGS:
            level = int(t[1])
            single = re.sub(r"\s+", " ", trimmed).strip()
            return f"\n\n{'#' * level} {single}\n\n"
        if t == "blockquote":
            norm_inner = normalize_markdown_text(trimmed)
            if not norm_inner:
                return ""
            bq_lines = [f"> {ln}" if ln.strip() else ">" for ln in norm_inner.split("\n")]
            return "\n\n" + "\n".join(bq_lines) + "\n\n"
        if t in _BLOCK_CONTAINER_TAGS:
            return f"\n\n{trimmed}\n\n"
        return inner

    return normalize_markdown_text(_render(root, ()))


def _extract_json_ld_body(raw_blocks: list[str]) -> dict[str, str] | None:
    best: dict[str, str] | None = None
    best_len = 0

    def _visit(node: Any) -> None:
        nonlocal best, best_len
        if isinstance(node, list):
            for it in node:
                _visit(it)
            return
        if not isinstance(node, dict):
            return
        raw_body = node.get("articleBody") or node.get("text")
        if isinstance(raw_body, str):
            clean = re.sub(r"\s+", " ", html.unescape(raw_body)).strip()
            if len(clean) > best_len:
                best_len = len(clean)
                author_val = node.get("author")
                author = ""
                if isinstance(author_val, str):
                    author = author_val.strip()
                elif isinstance(author_val, dict):
                    author = str(author_val.get("name") or "").strip()
                best = {
                    "title": str(node.get("headline") or "").strip(),
                    "body": clean,
                    "description": str(node.get("description") or "").strip(),
                    "author": author,
                }
        if isinstance(node.get("@graph"), list):
            _visit(node["@graph"])

    for raw in raw_blocks[:8]:
        with contextlib.suppress(ValueError):
            _visit(json.loads(raw))
    return best if (best and best_len >= 60) else None


def find_same_origin_markdown_alternates(html_text: str, page_url: str) -> list[str]:
    """Return strictly same-origin HTTPS `<link rel='alternate' type='text/markdown'>` URLs."""
    if not _origin_tuple_https(page_url):
        return []
    parser = _PublicArticleHTMLParser()
    parser.feed(html_text)
    parser.close()
    return _filter_same_origin_alternates(parser.markdown_alternate_hrefs, page_url)


def _filter_same_origin_alternates(raw_hrefs: list[str], page_url: str) -> list[str]:
    if not _origin_tuple_https(page_url):
        return []
    out: list[str] = []
    for href in raw_hrefs:
        if not href:
            continue
        try:
            resolved = urllib.parse.urljoin(page_url, href)
        except ValueError:
            continue
        if resolved == page_url:
            continue
        if not _is_same_origin_https(page_url, resolved):
            continue
        if resolved not in out:
            out.append(resolved)
    return out


def _extract_article_from_parsed(parser: _PublicArticleHTMLParser, *, url: str = "") -> dict[str, Any]:
    doc_title = html.unescape(" ".join("".join(parser.title_chunks).split())).strip()
    h1_title = html.unescape(" ".join("".join(parser.h1_chunks).split())).strip()
    og_title = parser.meta.get("og:title") or parser.meta.get("twitter:title") or ""
    meta_desc = (
        parser.meta.get("og:description")
        or parser.meta.get("description")
        or parser.meta.get("twitter:description")
        or ""
    )
    author = parser.meta.get("author") or parser.meta.get("article:author") or ""
    site = parser.meta.get("og:site_name") or ""

    base_url = _resolve_effective_base_url(url, parser.base_href)
    content_root = parser.body_node if parser.body_node is not None else parser.root
    primary_nodes = _find_top_primary_nodes(content_root)
    primary_parts = [
        _render_node_to_markdown(pnode, base_url=base_url, strip_boilerplate=True)
        for pnode in primary_nodes
    ]
    primary_md = normalize_markdown_text("\n\n".join(p for p in primary_parts if p))
    body_md = _render_node_to_markdown(content_root, base_url=base_url, strip_boilerplate=True)
    ld = _extract_json_ld_body(parser.json_ld_raw)

    chosen = ""
    extractor = "dom_fallback"
    if len(primary_md) >= 80:
        chosen = primary_md
        extractor = "html_primary"
    elif ld and len(ld["body"]) >= 80:
        chosen = ld["body"]
        extractor = "json_ld"
        if not author and ld.get("author"):
            author = ld["author"]
    elif len(body_md) >= 40:
        chosen = body_md
        extractor = "html_body"
    elif len(meta_desc) >= 40:
        chosen = meta_desc
        extractor = "meta_description"
    else:
        chosen = primary_md or body_md or meta_desc

    redacted = redact_inline_secrets(chosen)
    safe_md = redacted[:_MAX_EXTRACTED_CHARS].strip()
    raw_title = (
        (ld["title"] if ld and ld.get("title") and extractor == "json_ld" else "")
        or (og_title if len(og_title) >= 4 else "")
        or doc_title
        or h1_title
        or url
    )
    title = redact_inline_secrets(raw_title)[:220]
    summary = _summarize_markdown(safe_md, meta_desc)

    return {
        "title": title,
        "markdown": safe_md,
        "truncated": parser.truncated or parser._node_count >= _MAX_HTML_NODES or len(redacted) > _MAX_EXTRACTED_CHARS,
        "summary": summary,
        "author": redact_inline_secrets(author) if author else None,
        "site": redact_inline_secrets(site) if site else None,
        "format": "markdown",
        "extractor": extractor,
        "word_count": _count_words(safe_md),
    }


def extract_article_from_html(html_text: str, *, url: str = "") -> dict[str, Any]:
    """Extract full-fidelity GFM Markdown article & metadata from raw HTML without leaking scripts/styles."""
    parser = _PublicArticleHTMLParser()
    parser.feed(html_text)
    parser.close()
    return _extract_article_from_parsed(parser, url=url)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection pinned to pre-validated global IP(s) to eliminate DNS rebinding TOCTOU."""

    def __init__(self, host: str, *args: Any, pinned_ips: list[str], **kwargs: Any) -> None:
        super().__init__(host, *args, **kwargs)
        self._pinned_ips = pinned_ips

    def connect(self) -> None:
        last_err: OSError | None = None
        for ip in self._pinned_ips:
            raw_sock: socket.socket | None = None
            try:
                raw_sock = socket.create_connection((ip, self.port), self.timeout, self.source_address)
                self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
                return
            except OSError as exc:
                if raw_sock is not None:
                    with contextlib.suppress(OSError):
                        raw_sock.close()
                last_err = exc
            except BaseException:
                if raw_sock is not None:
                    with contextlib.suppress(OSError):
                        raw_sock.close()
                raise
        raise last_err or OSError("Failed to connect to validated public IP")


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, pinned_ips: list[str]) -> None:
        super().__init__(context=ssl.create_default_context())
        self._pinned_ips = pinned_ips

    def https_open(self, req: Any) -> Any:
        pinned = self._pinned_ips

        def _factory(host: str, **kwargs: Any) -> _PinnedHTTPSConnection:
            return _PinnedHTTPSConnection(host, pinned_ips=pinned, **kwargs)

        return self.do_open(_factory, req)


def _read_response_bounded(resp: Any, *, max_bytes: int, deadline: float) -> bytes | None:
    chunks: list[bytes] = []
    total = 0
    while total < max_bytes:
        if time.monotonic() > deadline:
            return None
        chunk = resp.read(min(_READ_CHUNK_BYTES, max_bytes - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def _safe_bounded_get(
    url: str,
    *,
    accept: str,
    deadline: float,
    timeout_s: float,
    max_bytes: int,
    max_redirects: int,
    allowed_media: frozenset[str],
    require_same_origin_of: str | None = None,
    blocked_domains: list[str] | tuple[str, ...] | set[str] | None = None,
    local_only_domains: list[str] | tuple[str, ...] | set[str] | None = None,
    sensitive_substrings: tuple[str, ...] = (),
    noise_hosts: frozenset[str] = frozenset(),
    noise_host_prefixes: tuple[str, ...] = (),
    noise_path_markers: tuple[str, ...] = (),
    opener: Any | None = None,
    dns_resolver: Callable[[str], list[str]] | None = None,
) -> tuple[str, str, str, str, bool] | None:
    """Bounded, IP-pinned GET returning final URL, media, content type, text and byte-limit flag."""
    current = (url or "").strip()

    for _ in range(max_redirects + 1):
        if time.monotonic() > deadline:
            return None
        if require_same_origin_of is not None and not _is_same_origin_https(require_same_origin_of, current):
            return None
        ok, _reason, pinned_ips = _validate_and_resolve_public_url(
            current,
            blocked_domains=blocked_domains,
            local_only_domains=local_only_domains,
            sensitive_substrings=sensitive_substrings,
            noise_hosts=noise_hosts,
            noise_host_prefixes=noise_host_prefixes,
            noise_path_markers=noise_path_markers,
            dns_resolver=dns_resolver,
        )
        if not ok or not pinned_ips:
            return None

        http_opener = opener or urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _PinnedHTTPSHandler(pinned_ips),
            _NoRedirectHandler(),
        )
        req = urllib.request.Request(
            current,
            headers={
                "User-Agent": "RawMemory-ReadForAgent/0.5 (+local-first reader)",
                "Accept": accept,
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
            method="GET",
        )
        try:
            rem_timeout = max(0.5, min(timeout_s, deadline - time.monotonic()))
            with http_opener.open(req, timeout=rem_timeout) as resp:
                status = int(getattr(resp, "status", 200) or 200)
                if 300 <= status < 400:
                    loc = resp.headers.get("Location") if hasattr(resp, "headers") else None
                    if not loc:
                        return None
                    current = urllib.parse.urljoin(current, loc)
                    continue
                if status != 200:
                    return None
                ctype = str(resp.headers.get("Content-Type") or "") if hasattr(resp, "headers") else ""
                media = ctype.split(";", 1)[0].strip().lower()
                if media and media not in allowed_media:
                    return None
                if not media and allowed_media == _MARKDOWN_CONTENT_TYPES:
                    # Alternate Markdown fetch requires explicit Markdown Content-Type
                    return None
                raw_bytes = _read_response_bounded(resp, max_bytes=max_bytes, deadline=deadline)
                if raw_bytes is None:
                    return None
                text = decode_html_bytes(raw_bytes, ctype)
                # At the limit, be conservative without making another read past the budget.
                return current, media, ctype, text, len(raw_bytes) >= max_bytes
        except urllib.error.HTTPError as exc:
            with contextlib.closing(exc):
                if 300 <= exc.code < 400:
                    loc = exc.headers.get("Location") if exc.headers else None
                    if not loc:
                        return None
                    current = urllib.parse.urljoin(current, loc)
                    continue
                return None
        except (OSError, ValueError, UnicodeError, urllib.error.URLError, http.client.HTTPException):
            return None
    return None


def fetch_public_article(
    url: str,
    *,
    blocked_domains: list[str] | tuple[str, ...] | set[str] | None = None,
    local_only_domains: list[str] | tuple[str, ...] | set[str] | None = None,
    sensitive_substrings: tuple[str, ...] = (),
    noise_hosts: frozenset[str] = frozenset(),
    noise_host_prefixes: tuple[str, ...] = (),
    noise_path_markers: tuple[str, ...] = (),
    timeout_s: float = _DEFAULT_TIMEOUT_S,
    max_bytes: int = _DEFAULT_MAX_BYTES,
    max_redirects: int = _DEFAULT_MAX_REDIRECTS,
    same_origin_only: bool = False,
    opener: Any | None = None,
    dns_resolver: Callable[[str], list[str]] | None = None,
) -> dict[str, Any] | None:
    """Safely fetch and extract a public HTTPS article as Markdown (native Markdown first, then HTML->MD)."""
    deadline = time.monotonic() + max(1.0, timeout_s * 1.5)
    fetched = _safe_bounded_get(
        url,
        accept=_ACCEPT_HEADER,
        deadline=deadline,
        timeout_s=timeout_s,
        max_bytes=max_bytes,
        max_redirects=max_redirects,
        allowed_media=_ALLOWED_CONTENT_TYPES,
        require_same_origin_of=url if same_origin_only else None,
        blocked_domains=blocked_domains,
        local_only_domains=local_only_domains,
        sensitive_substrings=sensitive_substrings,
        noise_hosts=noise_hosts,
        noise_host_prefixes=noise_host_prefixes,
        noise_path_markers=noise_path_markers,
        opener=opener,
        dns_resolver=dns_resolver,
    )
    if fetched is None:
        return None
    final_url, media, _ctype, text, byte_limit = fetched

    # 1. Direct native Markdown negotiation response (`text/markdown` / `text/x-markdown`)
    if media in _MARKDOWN_CONTENT_TYPES:
        native = extract_native_markdown(text, url=final_url)
        if native is not None:
            native["final_url"] = final_url
            native["truncated"] |= byte_limit
            return native
        # Misconfigured server sent HTML under text/markdown -> fall through to HTML extractor
        if not _looks_like_html_document(text):
            return None

    # 2. Plain text response
    if media == "text/plain":
        redacted = redact_inline_secrets(text)
        safe = redacted[:_MAX_EXTRACTED_CHARS].strip()
        if len(safe) < 40:
            return None
        return {
            "title": final_url,
            "markdown": safe,
            "truncated": byte_limit or len(redacted) > _MAX_EXTRACTED_CHARS,
            "summary": safe.replace("\n", " ")[:280],
            "author": None,
            "site": None,
            "format": "plain_text",
            "extractor": "plain_text",
            "word_count": _count_words(safe),
            "final_url": final_url,
        }

    # 3. Parse HTML once for both metadata/HTML->MD and same-origin alternate Markdown discovery
    parser = _PublicArticleHTMLParser()
    parser.feed(text)
    parser.close()
    html_article = _extract_article_from_parsed(parser, url=final_url)

    # 4. Try strictly same-origin `<link rel="alternate" type="text/markdown" href="...">`
    alt_urls = _filter_same_origin_alternates(parser.markdown_alternate_hrefs, final_url)
    for alt_url in alt_urls[:2]:
        if time.monotonic() > deadline:
            break
        alt_res = _safe_bounded_get(
            alt_url,
            accept=_ALTERNATE_MD_ACCEPT_HEADER,
            deadline=deadline,
            timeout_s=min(timeout_s, 4.0),
            max_bytes=max_bytes,
            max_redirects=min(max_redirects, 2),
            allowed_media=_MARKDOWN_CONTENT_TYPES,
            require_same_origin_of=final_url,
            blocked_domains=blocked_domains,
            local_only_domains=local_only_domains,
            sensitive_substrings=sensitive_substrings,
            noise_hosts=noise_hosts,
            noise_host_prefixes=noise_host_prefixes,
            noise_path_markers=noise_path_markers,
            opener=opener,
            dns_resolver=dns_resolver,
        )
        if alt_res is None:
            continue
        alt_final_url, alt_media, _alt_ctype, alt_text, alt_limit = alt_res
        if alt_media not in _MARKDOWN_CONTENT_TYPES:
            continue
        native = extract_native_markdown(
            alt_text,
            url=final_url,
            fallback_title=str(html_article.get("title") or ""),
            fallback_summary=str(html_article.get("summary") or ""),
            fallback_author=html_article.get("author"),
            fallback_site=html_article.get("site"),
        )
        if native is not None:
            native["final_url"] = final_url
            native["markdown_source_url"] = alt_final_url
            native["truncated"] |= alt_limit
            return native

    if len(html_article["markdown"]) < 40:
        return None
    html_article["final_url"] = final_url
    html_article["truncated"] |= byte_limit
    return html_article
