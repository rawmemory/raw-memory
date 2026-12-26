"""In-memory API Key Interception Proposal Broker, Active Tab Correlator & HMAC Dedup/Rotation Engine (REC-262).

Security & privacy invariants:
  - Candidate API keys live STRICTLY in process RAM inside mutable `bytearray` buffers with short TTLs
    (default 45s, clamped 30..60s). Zero disk persistence, zero JSONL/log output, zero retry queues.
  - Expiry, dismiss, confirm, Vault lock, or ANY write/auth failure immediately zeroizes and removes
    the secret from memory in a `finally` block without touching the clipboard or logging plaintext.
  - Source correlation follows strict priority:
      1. Native clipboard `org.chromium.source-url`
      2. MV3 browser extension Active Tab ring buffer within configurable `±1..3s` window (default 3000ms)
      3. Key prefix + foreground window title (`NativeFocusSensor` / latest window context)
  - All confirmed API keys are stored strictly as T3 `blind_only` (`kind="api_key"`), deduplicated via
    keyed `HMAC-SHA256(vault_subkey, normalized_secret)` (never unsalted SHA-256, never plaintext).
  - Public proposal views return ONLY masked previews (e.g. `sk-p...9x2a`) and non-secret metadata.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from context_hub.models import new_ulid, now_ms
from context_hub.privacy import (
    API_KEY_PROVIDER_HINTS,
    SENSITIVE_DOMAINS,
    extract_high_confidence_api_keys,
    redact_sensitive_text,
    sanitize_origin_path_url,
)

from .crypto import VaultAuthError, normalize_secret_value, zeroize_bytes
from .entities import canonicalize_origin, mask_api_key_preview, normalize_allowed_hosts
from .http_proxy import _expand_redaction_needles
from .store import VaultStore, redact_secrets

DEFAULT_PROPOSAL_TTL_SEC = 45
MIN_PROPOSAL_TTL_SEC = 30
MAX_PROPOSAL_TTL_SEC = 60

DEFAULT_CORRELATION_WINDOW_MS = 3000
MIN_CORRELATION_WINDOW_MS = 1000
MAX_CORRELATION_WINDOW_MS = 3000

MAX_ACTIVE_TAB_BUFFER = 64
MAX_ACTIVE_TAB_AGE_MS = 60_000
MAX_PENDING_PROPOSALS = 32

_PASSWORD_MANAGER_BUNDLE_PREFIXES: tuple[str, ...] = (
    "com.agilebits.onepassword",
    "com.1password.",
    "com.bitwarden.",
    "com.apple.keychainaccess",
    "com.apple.passwords",
    "com.lastpass.",
    "com.dashlane.",
    "org.keepassxc.",
    "me.proton.pass.",
    "in.sinew.enpass",
    "com.nordpass.",
    "com.keepersecurity.",
    "com.strongboxsafe.",
    "com.hicknhacksoftware.macpass",
)
_PASSWORD_MANAGER_NAME_TOKENS: tuple[str, ...] = (
    "1password",
    "bitwarden",
    "keepass",
    "keychain",
    "lastpass",
    "dashlane",
    "proton pass",
    "protonpass",
    "enpass",
    "nordpass",
    "keepersecurity",
    "keeper vault",
    "strongbox",
    "macpass",
)
_PASSWORD_MANAGER_EXACT_NAMES: frozenset[str] = frozenset(
    {"passwords", "passwords.app", "密码"}
)

_WEB_PASSWORD_MANAGER_DOMAINS: tuple[str, ...] = (
    "1password.com",
    "bitwarden.com",
    "lastpass.com",
    "dashlane.com",
    "keepersecurity.com",
    "pass.proton.me",
)

_BLOCKED_TAB_DOMAINS: tuple[str, ...] = (
    *SENSITIVE_DOMAINS,
    *_WEB_PASSWORD_MANAGER_DOMAINS,
    "localhost",
    "127.0.0.1",
    "::1",
    "accounts.google.com",
    "login.microsoftonline.com",
    "login.live.com",
    "appleid.apple.com",
    "idmsa.apple.com",
)
_GENERIC_API_KEY_TYPES: frozenset[str] = frozenset({"openai_key", "api_key", ""})
_BLOCKED_TAB_HOST_RE = re.compile(
    r"(?:^|\.)(?:bank|ebank|onlinebanking|sso|oauth|auth|signin|login)\.",
    re.IGNORECASE,
)

# Well-known developer console / API domains -> canonical service & official API hosts for `blind_http`.
_DOMAIN_SERVICE_HINTS: dict[str, dict[str, Any]] = {
    "openai.com": {
        "service_name": "OpenAI",
        "allowed_hosts": ["https://api.openai.com"],
    },
    "anthropic.com": {
        "service_name": "Anthropic",
        "allowed_hosts": ["https://api.anthropic.com"],
    },
    "claude.ai": {
        "service_name": "Anthropic",
        "allowed_hosts": ["https://api.anthropic.com"],
    },
    "github.com": {
        "service_name": "GitHub",
        "allowed_hosts": ["https://api.github.com"],
    },
    "aistudio.google.com": {
        "service_name": "Google AI Studio",
        "allowed_hosts": ["https://generativelanguage.googleapis.com"],
    },
    "console.cloud.google.com": {
        "service_name": "Google Cloud",
        "allowed_hosts": ["https://generativelanguage.googleapis.com"],
    },
    "linear.app": {
        "service_name": "Linear",
        "allowed_hosts": ["https://api.linear.app"],
    },
    "supabase.com": {
        "service_name": "Supabase",
        "allowed_hosts": ["https://api.supabase.com"],
    },
    "stripe.com": {
        "service_name": "Stripe",
        "allowed_hosts": ["https://api.stripe.com"],
    },
    "groq.com": {
        "service_name": "Groq",
        "allowed_hosts": ["https://api.groq.com"],
    },
    "huggingface.co": {
        "service_name": "Hugging Face",
        "allowed_hosts": ["https://huggingface.co", "https://api-inference.huggingface.co"],
    },
    "perplexity.ai": {
        "service_name": "Perplexity",
        "allowed_hosts": ["https://api.perplexity.ai"],
    },
    "x.ai": {
        "service_name": "xAI",
        "allowed_hosts": ["https://api.x.ai"],
    },
    "slack.com": {
        "service_name": "Slack",
        "allowed_hosts": ["https://slack.com"],
    },
    "aws.amazon.com": {
        "service_name": "AWS",
        "allowed_hosts": ["https://sts.amazonaws.com"],
    },
    "vercel.com": {
        "service_name": "Vercel",
        "allowed_hosts": ["https://api.vercel.com"],
    },
    "cloudflare.com": {
        "service_name": "Cloudflare",
        "allowed_hosts": ["https://api.cloudflare.com"],
    },
    "openrouter.ai": {
        "service_name": "OpenRouter",
        "allowed_hosts": ["https://openrouter.ai"],
    },
    "deepseek.com": {
        "service_name": "DeepSeek",
        "allowed_hosts": ["https://api.deepseek.com"],
    },
    "moonshot.cn": {
        "service_name": "Moonshot",
        "allowed_hosts": ["https://api.moonshot.cn"],
    },
    "siliconflow.cn": {
        "service_name": "SiliconFlow",
        "allowed_hosts": ["https://api.siliconflow.cn"],
    },
    "aliyun.com": {
        "service_name": "DashScope",
        "allowed_hosts": ["https://dashscope.aliyuncs.com"],
    },
    "volcengine.com": {
        "service_name": "Volcengine",
        "allowed_hosts": ["https://ark.cn-beijing.volces.com"],
    },
}

_WINDOW_TITLE_SERVICE_HINTS: list[tuple[re.Pattern[str], dict[str, Any]]] = [
    (
        re.compile(r"\bdeepseek\b", re.I),
        {"service_name": "DeepSeek", "login_url": "https://platform.deepseek.com", "allowed_hosts": ["https://api.deepseek.com"]},
    ),
    (
        re.compile(r"\bopenrouter\b", re.I),
        {"service_name": "OpenRouter", "login_url": "https://openrouter.ai", "allowed_hosts": ["https://openrouter.ai"]},
    ),
    (
        re.compile(r"\banthropic\b|\bclaude\s+console\b", re.I),
        {"service_name": "Anthropic", "login_url": "https://console.anthropic.com", "allowed_hosts": ["https://api.anthropic.com"]},
    ),
    (
        re.compile(r"\bopenai\b", re.I),
        {"service_name": "OpenAI", "login_url": "https://platform.openai.com", "allowed_hosts": ["https://api.openai.com"]},
    ),
    (
        re.compile(r"\bgithub\b", re.I),
        {"service_name": "GitHub", "login_url": "https://github.com", "allowed_hosts": ["https://api.github.com"]},
    ),
    (
        re.compile(r"\blinear\b", re.I),
        {"service_name": "Linear", "login_url": "https://linear.app", "allowed_hosts": ["https://api.linear.app"]},
    ),
    (
        re.compile(r"\bsupabase\b", re.I),
        {"service_name": "Supabase", "login_url": "https://supabase.com", "allowed_hosts": ["https://api.supabase.com"]},
    ),
    (
        re.compile(r"\bstripe\b", re.I),
        {"service_name": "Stripe", "login_url": "https://dashboard.stripe.com", "allowed_hosts": ["https://api.stripe.com"]},
    ),
    (
        re.compile(r"\bgoogle\s+ai\s+studio\b|\bgemini\b|\bgoogle\s+cloud\b", re.I),
        {"service_name": "Google Cloud / Gemini", "login_url": "https://aistudio.google.com", "allowed_hosts": ["https://generativelanguage.googleapis.com"]},
    ),
    (
        re.compile(r"\baws\b|\bamazon\s+web\s+services\b", re.I),
        {"service_name": "AWS", "login_url": "https://console.aws.amazon.com", "allowed_hosts": ["https://sts.amazonaws.com"]},
    ),
    (
        re.compile(r"\bvercel\b", re.I),
        {"service_name": "Vercel", "login_url": "https://vercel.com", "allowed_hosts": ["https://api.vercel.com"]},
    ),
    (
        re.compile(r"\bcloudflare\b", re.I),
        {"service_name": "Cloudflare", "login_url": "https://dash.cloudflare.com", "allowed_hosts": ["https://api.cloudflare.com"]},
    ),
    (
        re.compile(r"\bgroq\b", re.I),
        {"service_name": "Groq", "login_url": "https://console.groq.com", "allowed_hosts": ["https://api.groq.com"]},
    ),
    (
        re.compile(r"\bhugging\s*face\b", re.I),
        {"service_name": "Hugging Face", "login_url": "https://huggingface.co", "allowed_hosts": ["https://huggingface.co", "https://api-inference.huggingface.co"]},
    ),
    (
        re.compile(r"\bperplexity\b", re.I),
        {"service_name": "Perplexity", "login_url": "https://www.perplexity.ai", "allowed_hosts": ["https://api.perplexity.ai"]},
    ),
    (
        re.compile(r"\bxai\b|\bgrok\b", re.I),
        {"service_name": "xAI", "login_url": "https://console.x.ai", "allowed_hosts": ["https://api.x.ai"]},
    ),
    (
        re.compile(r"\bslack\b", re.I),
        {"service_name": "Slack", "login_url": "https://api.slack.com", "allowed_hosts": ["https://slack.com"]},
    ),
    (
        re.compile(r"\bmoonshot\b|\bkimi\b", re.I),
        {"service_name": "Moonshot", "login_url": "https://platform.moonshot.cn", "allowed_hosts": ["https://api.moonshot.cn"]},
    ),
    (
        re.compile(r"\bsiliconflow\b", re.I),
        {"service_name": "SiliconFlow", "login_url": "https://cloud.siliconflow.cn", "allowed_hosts": ["https://api.siliconflow.cn"]},
    ),
]

_GENERIC_SUBDOMAINS: frozenset[str] = frozenset(
    {
        "www",
        "app",
        "console",
        "platform",
        "dashboard",
        "dash",
        "portal",
        "cloud",
        "api",
        "dev",
        "developer",
        "developers",
        "docs",
        "admin",
        "account",
        "accounts",
        "my",
    }
)


def clamp_correlation_window_ms(raw_ms: int | None) -> int:
    if raw_ms is None:
        return DEFAULT_CORRELATION_WINDOW_MS
    return max(MIN_CORRELATION_WINDOW_MS, min(int(raw_ms), MAX_CORRELATION_WINDOW_MS))


def clamp_proposal_ttl_seconds(raw_sec: int | None) -> int:
    if raw_sec is None:
        return DEFAULT_PROPOSAL_TTL_SEC
    return max(MIN_PROPOSAL_TTL_SEC, min(int(raw_sec), MAX_PROPOSAL_TTL_SEC))


_NAT64_WELL_KNOWN_NET = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL_NET = ipaddress.IPv6Network("64:ff9b:1::/48")


def _is_blocked_ip(host: str) -> bool:
    clean = (host or "").strip().strip("[]").split("%", 1)[0]
    if not clean:
        return True
    try:
        addr = ipaddress.ip_address(clean)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return _is_blocked_ip(str(addr.ipv4_mapped))
        if addr in _NAT64_WELL_KNOWN_NET or addr in _NAT64_LOCAL_NET:
            return True
        if addr.sixtofour is not None and _is_blocked_ip(str(addr.sixtofour)):
            return True
        if addr.teredo is not None:
            server_ip, client_ip = addr.teredo
            if _is_blocked_ip(str(server_ip)) or _is_blocked_ip(str(client_ip)):
                return True
    return bool(
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
        or not addr.is_global
    )


def _is_web_password_manager_url(raw_url: str | None) -> bool:
    s = (raw_url or "").strip()
    if not s:
        return False
    try:
        parsed = urlsplit(s if "://" in s else f"https://{s}")
    except ValueError:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return False
    return any(host == d or host.endswith("." + d) for d in _WEB_PASSWORD_MANAGER_DOMAINS)


def is_blocked_secret_source(
    *,
    source_app: str | None = None,
    source_url: str | None = None,
    source_window_title: str | None = None,
    concealed: bool = False,
    vault_blind_copy: bool = False,
) -> bool:
    """Return True if a clipboard capture originates from a password manager, concealed pasteboard, or Vault blind_copy."""
    if concealed or vault_blind_copy:
        return True
    if _is_web_password_manager_url(source_url):
        return True
    title = str(source_window_title or "").strip().lower()
    if title and (
        any(tok in title for tok in _PASSWORD_MANAGER_NAME_TOKENS)
        or any(dom in title for dom in _WEB_PASSWORD_MANAGER_DOMAINS)
    ):
        return True
    app = str(source_app or "").strip().lower()
    if not app:
        return False
    if app in _PASSWORD_MANAGER_EXACT_NAMES:
        return True
    if any(app.startswith(prefix) for prefix in _PASSWORD_MANAGER_BUNDLE_PREFIXES):
        return True
    return any(tok in app for tok in _PASSWORD_MANAGER_NAME_TOKENS)


def is_blocked_tab_url(raw_url: str) -> bool:
    """Return True for non-HTTP(S), localhost, non-global IP, password manager, banking, or auth URLs."""
    s = (raw_url or "").strip()
    if not s:
        return True
    try:
        parsed = urlsplit(s)
    except ValueError:
        return True
    if (parsed.scheme or "").lower() not in {"http", "https"}:
        return True
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or host.endswith(".local"):
        return True
    if _is_blocked_ip(host):
        return True
    if _BLOCKED_TAB_HOST_RE.search(host):
        return True
    return any(host == d or host.endswith("." + d) for d in _BLOCKED_TAB_DOMAINS)


def _sanitize_auto_allowed_hosts(hosts: Sequence[str] | None) -> list[str]:
    """Restrict auto-derived `allowed_hosts` strictly to canonical `https://` public hosts."""
    if not hosts:
        return []
    try:
        normalized = normalize_allowed_hosts(list(hosts))
    except ValueError:
        normalized = []
        for raw in hosts:
            norm = canonicalize_origin(str(raw or ""))
            if norm and norm not in normalized:
                normalized.append(norm)
    safe: list[str] = []
    for origin in normalized:
        try:
            parsed = urlsplit(origin)
        except ValueError:
            continue
        if (parsed.scheme or "").lower() != "https":
            continue
        host = (parsed.hostname or "").lower().rstrip(".")
        if not host or host.endswith(".local") or _is_blocked_ip(host) or is_blocked_tab_url(origin):
            continue
        if origin not in safe:
            safe.append(origin)
    return sorted(safe)


def _lookup_domain_hint(hostname: str) -> dict[str, Any] | None:
    h = (hostname or "").lower().rstrip(".")
    if not h:
        return None
    # Longest matching domain suffix wins (e.g. aistudio.google.com before google.com)
    best_match: tuple[int, dict[str, Any]] | None = None
    for domain, hint in _DOMAIN_SERVICE_HINTS.items():
        if (h == domain or h.endswith("." + domain)) and (
            best_match is None or len(domain) > best_match[0]
        ):
            best_match = (len(domain), hint)
    return best_match[1] if best_match is not None else None


def _friendly_service_from_host(hostname: str) -> str:
    h = (hostname or "").lower().rstrip(".")
    if not h:
        return "API Key"
    parts = [p for p in h.split(".") if p]
    while len(parts) > 2 and parts[0] in _GENERIC_SUBDOMAINS:
        parts.pop(0)
    core = parts[0] if len(parts) >= 2 else h
    words = [w for w in re.split(r"[-_]+", core) if w]
    if not words:
        return h
    return " ".join(w.upper() if len(w) <= 2 else w.capitalize() for w in words)


def _resolve_metadata_from_url(raw_url: str, *, page_title: str = "") -> dict[str, Any] | None:
    if is_blocked_tab_url(raw_url):
        return None
    clean_url = sanitize_origin_path_url(raw_url)
    origin = canonicalize_origin(clean_url)
    if not clean_url or not origin:
        return None
    host = (urlsplit(clean_url).hostname or "").lower().rstrip(".")
    domain_hint = _lookup_domain_hint(host)
    if domain_hint is not None:
        service_name = str(domain_hint["service_name"])
        allowed_hosts = _sanitize_auto_allowed_hosts(list(domain_hint["allowed_hosts"]))
        known_domain = True
    else:
        # Fail-closed: unknown domains keep source_origin strictly for display provenance;
        # never auto-bind `allowed_hosts` until the owner explicitly confirms/enters a host.
        service_name = _friendly_service_from_host(host)
        allowed_hosts = []
        known_domain = False
    return {
        "service_name": service_name,
        "login_url": clean_url,
        "source_origin": origin,
        "allowed_hosts": allowed_hosts,
        "known_domain": known_domain,
        "page_title": page_title,
    }


def _match_window_title_hint(window_title: str) -> dict[str, Any] | None:
    title = (window_title or "").strip()
    if not title:
        return None
    for pattern, hint in _WINDOW_TITLE_SERVICE_HINTS:
        if pattern.search(title):
            return {
                "service_name": str(hint["service_name"]),
                "login_url": str(hint["login_url"]),
                "source_origin": canonicalize_origin(str(hint["login_url"])),
                "allowed_hosts": _sanitize_auto_allowed_hosts(list(hint["allowed_hosts"])),
            }
    return None


@dataclass
class ActiveTabObservation:
    origin: str
    url: str
    title: str
    observed_at_ms: int
    tab_id: int | None = None


class ActiveTabRingBuffer:
    """Thread-safe RAM-only ring buffer of sanitized browser Active Tab observations."""

    def __init__(
        self,
        *,
        maxlen: int = MAX_ACTIVE_TAB_BUFFER,
        max_age_ms: int = MAX_ACTIVE_TAB_AGE_MS,
        clock_ms: Callable[[], int] = now_ms,
    ) -> None:
        self._lock = threading.Lock()
        self._buf: deque[ActiveTabObservation] = deque(maxlen=max(8, int(maxlen)))
        self._max_age_ms = max(5_000, int(max_age_ms))
        self._clock_ms = clock_ms

    def _prune_locked(self, now_val: int) -> None:
        cutoff = now_val - self._max_age_ms
        while self._buf and self._buf[0].observed_at_ms < cutoff:
            self._buf.popleft()

    def record(
        self,
        *,
        url: str,
        origin: str | None = None,
        title: str = "",
        observed_at_ms: int | None = None,
        tab_id: int | None = None,
    ) -> ActiveTabObservation | None:
        """Sanitize and record an Active Tab observation (strips query, fragment, userinfo & secrets)."""
        raw_url = (url or "").strip() or (origin or "").strip()
        if not raw_url or is_blocked_tab_url(raw_url):
            return None
        clean_url = sanitize_origin_path_url(raw_url)
        clean_origin = canonicalize_origin(clean_url)
        if not clean_url or not clean_origin:
            return None
        clean_title, _ = redact_sensitive_text(str(title or "").strip())
        clean_title = clean_title[:200]
        now_val = int(self._clock_ms())
        if observed_at_ms is not None and int(observed_at_ms) > 0:
            # Clamp client timestamps to <= server now_val so future timestamps can never poison matching
            obs_ms = min(int(observed_at_ms), now_val)
        else:
            obs_ms = now_val
        obs = ActiveTabObservation(
            origin=clean_origin,
            url=clean_url,
            title=clean_title,
            observed_at_ms=obs_ms,
            tab_id=int(tab_id) if tab_id is not None else None,
        )
        with self._lock:
            self._prune_locked(now_val)
            self._buf.append(obs)
        return obs

    def match(
        self,
        copied_at_ms: int,
        *,
        window_ms: int = DEFAULT_CORRELATION_WINDOW_MS,
    ) -> ActiveTabObservation | None:
        """Return closest Active Tab observation strictly within `±window_ms` (clamped 1000..3000ms)."""
        clamped = clamp_correlation_window_ms(window_ms)
        target_ms = int(copied_at_ms)
        now_val = int(self._clock_ms())
        with self._lock:
            self._prune_locked(now_val)
            candidates = [
                obs for obs in self._buf if abs(obs.observed_at_ms - target_ms) <= clamped
            ]
        if not candidates:
            return None
        # Closest delta first; tie-break preferring tab observed at/before copy, then most recent.
        candidates.sort(
            key=lambda obs: (
                abs(obs.observed_at_ms - target_ms),
                0 if obs.observed_at_ms <= target_ms else 1,
                -obs.observed_at_ms,
            )
        )
        return candidates[0]

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()

    def size(self) -> int:
        with self._lock:
            return len(self._buf)


def correlate_api_key_source(
    *,
    key_type: str,
    copied_at_ms: int,
    source_url: str | None = None,
    active_tabs: ActiveTabRingBuffer | None = None,
    correlation_window_ms: int = DEFAULT_CORRELATION_WINDOW_MS,
    window_title: str | None = None,
) -> dict[str, Any]:
    """Resolve `service_name`, `login_url`, `source_origin`, `allowed_hosts`, and `correlation_source`.

    Priority order:
      1. Native clipboard `org.chromium.source-url` (`chromium_source_url`)
      2. MV3 browser extension Active Tab ring buffer within `±1..3s` (`active_tab`)
      3. Key prefix + foreground window title (`prefix_window_fallback` / `prefix_fallback`)
    """
    norm_key_type = (key_type or "").strip()
    prefix_hint = API_KEY_PROVIDER_HINTS.get(norm_key_type)
    unambiguous_provider = (
        prefix_hint is not None and norm_key_type not in _GENERIC_API_KEY_TYPES
    )
    canonical_provider_hosts = (
        _sanitize_auto_allowed_hosts(list(prefix_hint["allowed_hosts"]))
        if unambiguous_provider and prefix_hint is not None
        else []
    )

    def _finalize_url_match(resolved: dict[str, Any], corr_source: str) -> dict[str, Any]:
        if unambiguous_provider and prefix_hint is not None:
            # Unambiguous vendor key prefix ALWAYS binds `allowed_hosts` to canonical provider hosts;
            # never allow an unrelated source_url / active_tab to redirect `blind_http` to an arbitrary origin.
            resolved_hosts = list(resolved["allowed_hosts"])
            host_matches_provider = bool(
                resolved.get("known_domain")
                and resolved_hosts
                and set(resolved_hosts).intersection(canonical_provider_hosts)
            )
            svc_name = (
                resolved["service_name"]
                if host_matches_provider
                else str(prefix_hint["service_name"])
            )
            return {
                "service_name": svc_name,
                "login_url": resolved["login_url"],
                "source_origin": resolved["source_origin"],
                "allowed_hosts": list(canonical_provider_hosts),
                "correlation_source": corr_source,
                "suggested_label": f"{svc_name} API Key",
            }
        return {
            "service_name": resolved["service_name"],
            "login_url": resolved["login_url"],
            "source_origin": resolved["source_origin"],
            "allowed_hosts": _sanitize_auto_allowed_hosts(resolved["allowed_hosts"]),
            "correlation_source": corr_source,
            "suggested_label": f"{resolved['service_name']} API Key",
        }

    # Priority 1: Native clipboard org.chromium.source-url
    if source_url and source_url.strip():
        resolved = _resolve_metadata_from_url(source_url)
        if resolved is not None:
            return _finalize_url_match(resolved, "chromium_source_url")

    # Priority 2: MV3 browser extension Active Tab ring buffer within ±window_ms
    if active_tabs is not None:
        tab = active_tabs.match(copied_at_ms, window_ms=correlation_window_ms)
        if tab is not None:
            resolved = _resolve_metadata_from_url(tab.url, page_title=tab.title)
            if resolved is not None:
                return _finalize_url_match(resolved, "active_tab")

    # Priority 3: Fallback inference from Key prefix + foreground window title
    clean_title = ""
    if window_title:
        clean_title, _ = redact_sensitive_text(str(window_title).strip())
    win_hint = _match_window_title_hint(clean_title) if clean_title else None

    # For generic `sk-` keys, a specific provider in the foreground window title (e.g. DeepSeek, OpenRouter)
    # refines attribution instead of mislabeling third-party gateways as OpenAI.
    if norm_key_type == "openai_key" and win_hint is not None:
        chosen = win_hint
        corr_src = "prefix_window_fallback"
    elif prefix_hint is not None:
        chosen = {
            "service_name": str(prefix_hint["service_name"]),
            "login_url": str(prefix_hint["login_url"]),
            "source_origin": canonicalize_origin(str(prefix_hint["login_url"])),
            "allowed_hosts": _sanitize_auto_allowed_hosts(list(prefix_hint["allowed_hosts"])),
        }
        corr_src = "prefix_window_fallback" if clean_title else "prefix_fallback"
    elif win_hint is not None:
        chosen = win_hint
        corr_src = "prefix_window_fallback"
    else:
        chosen = {
            "service_name": "API Key",
            "login_url": "",
            "source_origin": "",
            "allowed_hosts": [],
        }
        corr_src = "prefix_window_fallback" if clean_title else "prefix_fallback"

    svc = chosen["service_name"]
    suggested_label = svc if svc.lower().endswith("api key") else f"{svc} API Key"
    return {
        "service_name": svc,
        "login_url": chosen["login_url"],
        "source_origin": chosen["source_origin"],
        "allowed_hosts": _sanitize_auto_allowed_hosts(chosen["allowed_hosts"]),
        "correlation_source": corr_src,
        "suggested_label": suggested_label,
    }


@dataclass
class _PendingApiKeyProposal:
    proposal_id: str
    _secret_buf: bytearray
    ram_hmac: str
    masked_preview: str
    key_type: str
    service_name: str
    suggested_label: str
    login_url: str
    source_origin: str
    allowed_hosts: list[str]
    correlation_source: str
    dedup_status: str
    conflict_mode: str
    fingerprint_checked: bool
    existing_record_id: str | None
    existing_record_label: str | None
    matching_records: list[dict[str, Any]]
    created_at_ms: int
    expires_at_ms: int
    expires_mono: float
    ttl_seconds: int
    alias: str = ""
    timer: threading.Timer | None = field(default=None, repr=False)

    def to_masked_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "status": "pending",
            "masked_preview": self.masked_preview,
            "key_type": self.key_type,
            "service_name": self.service_name,
            "suggested_label": self.suggested_label,
            "login_url": self.login_url,
            "source_origin": self.source_origin,
            "allowed_hosts": list(self.allowed_hosts),
            "correlation_source": self.correlation_source,
            "dedup_status": self.dedup_status,
            "conflict_mode": self.conflict_mode,
            "fingerprint_checked": self.fingerprint_checked,
            "existing_record_id": self.existing_record_id,
            "existing_record_label": self.existing_record_label,
            "matching_records": [dict(m) for m in self.matching_records],
            "created_at_ms": self.created_at_ms,
            "expires_at_ms": self.expires_at_ms,
            "ttl_seconds": self.ttl_seconds,
            "plaintext_exposed": False,
        }


class ApiKeyProposalBroker:
    """Short-TTL RAM-only broker for intercepted API Key Vault intake proposals."""

    def __init__(
        self,
        vault: VaultStore,
        *,
        active_tabs: ActiveTabRingBuffer | None = None,
        clock_mono: Callable[[], float] = time.monotonic,
        clock_ms: Callable[[], int] = now_ms,
        schedule_expiry_timers: bool = True,
    ) -> None:
        self.vault = vault
        self.active_tabs = active_tabs or ActiveTabRingBuffer(clock_ms=clock_ms)
        self._clock_mono = clock_mono
        self._clock_ms = clock_ms
        self._schedule_expiry_timers = schedule_expiry_timers
        self._lock = threading.Lock()
        self._ram_key = os.urandom(32)
        self._proposals: dict[str, _PendingApiKeyProposal] = {}
        self.vault.register_lock_callback(self._on_vault_lock)

    def _on_vault_lock(self) -> dict[str, int]:
        return {"cleared_proposals": self.clear_all()}

    @staticmethod
    def _scrub_entry(entry: _PendingApiKeyProposal | None) -> None:
        if entry is None:
            return
        if entry.timer is not None:
            with suppress(Exception):
                entry.timer.cancel()
            entry.timer = None
        zeroize_bytes(entry._secret_buf)

    def _purge_expired_locked(self) -> int:
        now_m = float(self._clock_mono())
        expired_ids = [pid for pid, p in self._proposals.items() if p.expires_mono <= now_m]
        for pid in expired_ids:
            entry = self._proposals.pop(pid, None)
            self._scrub_entry(entry)
        return len(expired_ids)

    def _expire_one(self, proposal_id: str) -> None:
        with self._lock:
            entry = self._proposals.get(proposal_id)
            if entry is not None and entry.expires_mono <= float(self._clock_mono()):
                self._proposals.pop(proposal_id, None)
                self._scrub_entry(entry)

    def _ram_digest(self, normalized_secret: str) -> str:
        return hmac.new(self._ram_key, normalized_secret.encode("utf-8"), hashlib.sha256).hexdigest()

    def record_active_tab(
        self,
        *,
        url: str,
        origin: str | None = None,
        title: str = "",
        observed_at_ms: int | None = None,
        tab_id: int | None = None,
    ) -> dict[str, Any]:
        obs = self.active_tabs.record(
            url=url,
            origin=origin,
            title=title,
            observed_at_ms=observed_at_ms,
            tab_id=tab_id,
        )
        if obs is None:
            return {"ok": True, "accepted": False, "reason": "blocked_or_invalid"}
        return {
            "ok": True,
            "accepted": True,
            "origin": obs.origin,
            "url": obs.url,
            "observed_at_ms": obs.observed_at_ms,
        }

    def propose(
        self,
        *,
        secret: str,
        key_type: str | None = None,
        source_url: str | None = None,
        source_app: str | None = None,
        source_window_title: str | None = None,
        copied_at_ms: int | None = None,
        concealed: bool = False,
        vault_blind_copy: bool = False,
        ttl_seconds: int | None = None,
        correlation_window_ms: int | None = None,
        master_key: bytes | None = None,
        alias: str = "",
    ) -> dict[str, Any]:
        """Accept a candidate API key strictly in memory, correlate origin, check HMAC dedup, and return masked view."""
        norm_secret = normalize_secret_value(secret)
        secret_buf = bytearray(norm_secret.encode("utf-8"))
        try:
            if not norm_secret:
                raise ValueError("Candidate API key secret must not be empty")

            if is_blocked_secret_source(
                source_app=source_app,
                source_url=source_url,
                source_window_title=source_window_title,
                concealed=concealed,
                vault_blind_copy=vault_blind_copy,
            ):
                return {
                    "ok": True,
                    "status": "ignored_blocked_source",
                    "proposal": None,
                    "plaintext_exposed": False,
                }

            if self.vault.is_recent_blind_copy(norm_secret):
                return {
                    "ok": True,
                    "status": "ignored_self_echo",
                    "proposal": None,
                    "plaintext_exposed": False,
                }

            resolved_type = (key_type or "").strip()
            if not resolved_type:
                detected = extract_high_confidence_api_keys(norm_secret, max_keys=1)
                if detected:
                    resolved_type = detected[0]["tag"]
                    # If caller passed wrapped text like "OPENAI_API_KEY=sk-...", extract the exact key token
                    extracted_val = normalize_secret_value(detected[0]["value"])
                    if extracted_val and extracted_val != norm_secret:
                        norm_secret = extracted_val
                        zeroize_bytes(secret_buf)
                        secret_buf = bytearray(norm_secret.encode("utf-8"))
                        if self.vault.is_recent_blind_copy(norm_secret):
                            return {
                                "ok": True,
                                "status": "ignored_self_echo",
                                "proposal": None,
                                "plaintext_exposed": False,
                            }
                else:
                    resolved_type = "api_key"

            masked_preview = mask_api_key_preview(norm_secret)
            cfg_win = self.vault.get_api_key_intake_config()["correlation_window_ms"]
            eff_window_ms = clamp_correlation_window_ms(
                correlation_window_ms if correlation_window_ms is not None else cfg_win
            )
            now_val = int(self._clock_ms())
            eff_copied_ms = int(copied_at_ms) if copied_at_ms is not None and int(copied_at_ms) > 0 else now_val

            corr = correlate_api_key_source(
                key_type=resolved_type,
                copied_at_ms=eff_copied_ms,
                source_url=source_url,
                active_tabs=self.active_tabs,
                correlation_window_ms=eff_window_ms,
                window_title=source_window_title,
            )

            dedup = self.vault.find_api_key_dedup(
                norm_secret,
                master_key=master_key,
                service_name=corr["service_name"],
                allowed_hosts=corr["allowed_hosts"],
                login_url=corr["login_url"],
                alias=alias,
            )

            if dedup["dedup_status"] == "duplicate":
                return {
                    "ok": True,
                    "status": "duplicate",
                    "dedup_status": "duplicate",
                    "conflict_mode": "duplicate",
                    "masked_preview": masked_preview,
                    "existing_record_id": dedup["existing_record_id"],
                    "existing_record_label": dedup["existing_record_label"],
                    "service_name": corr["service_name"],
                    "correlation_source": corr["correlation_source"],
                    "proposal": None,
                    "plaintext_exposed": False,
                }

            eff_ttl = clamp_proposal_ttl_seconds(ttl_seconds)
            now_m = float(self._clock_mono())
            expires_m = now_m + float(eff_ttl)
            expires_at_ms = now_val + eff_ttl * 1000
            ram_sig = self._ram_digest(norm_secret)

            with self._lock:
                self._purge_expired_locked()
                # Deduplicate identical pending in-RAM proposal (refresh TTL & correlation without duplicating)
                existing_pending = next(
                    (p for p in self._proposals.values() if hmac.compare_digest(p.ram_hmac, ram_sig)),
                    None,
                )
                if existing_pending is not None:
                    existing_pending.service_name = corr["service_name"]
                    existing_pending.suggested_label = corr["suggested_label"]
                    existing_pending.login_url = corr["login_url"]
                    existing_pending.source_origin = corr["source_origin"]
                    existing_pending.allowed_hosts = list(corr["allowed_hosts"])
                    existing_pending.correlation_source = corr["correlation_source"]
                    existing_pending.dedup_status = dedup["dedup_status"]
                    existing_pending.conflict_mode = dedup["conflict_mode"]
                    existing_pending.fingerprint_checked = bool(dedup["fingerprint_checked"])
                    existing_pending.existing_record_id = dedup["existing_record_id"]
                    existing_pending.existing_record_label = dedup["existing_record_label"]
                    existing_pending.matching_records = list(dedup["matching_records"])
                    existing_pending.alias = (alias or "").strip() or existing_pending.alias
                    existing_pending.expires_at_ms = expires_at_ms
                    existing_pending.expires_mono = expires_m
                    existing_pending.ttl_seconds = eff_ttl
                    if existing_pending.timer is not None:
                        with suppress(Exception):
                            existing_pending.timer.cancel()
                        existing_pending.timer = None
                    if self._schedule_expiry_timers:
                        t = threading.Timer(float(eff_ttl) + 0.05, self._expire_one, args=(existing_pending.proposal_id,))
                        t.daemon = True
                        t.start()
                        existing_pending.timer = t
                    pub = existing_pending.to_masked_dict()
                    return {
                        "ok": True,
                        "status": "pending",
                        "proposal": pub,
                        **pub,
                    }

                while len(self._proposals) >= MAX_PENDING_PROPOSALS:
                    oldest_id = min(self._proposals, key=lambda pid: self._proposals[pid].created_at_ms)
                    self._scrub_entry(self._proposals.pop(oldest_id, None))

                pid = new_ulid("vprop_")
                owned_buf = bytearray(secret_buf)
                try:
                    entry = _PendingApiKeyProposal(
                        proposal_id=pid,
                        _secret_buf=owned_buf,
                        ram_hmac=ram_sig,
                        masked_preview=masked_preview,
                        key_type=resolved_type,
                        service_name=corr["service_name"],
                        suggested_label=corr["suggested_label"],
                        login_url=corr["login_url"],
                        source_origin=corr["source_origin"],
                        allowed_hosts=list(corr["allowed_hosts"]),
                        correlation_source=corr["correlation_source"],
                        dedup_status=dedup["dedup_status"],
                        conflict_mode=dedup["conflict_mode"],
                        fingerprint_checked=bool(dedup["fingerprint_checked"]),
                        existing_record_id=dedup["existing_record_id"],
                        existing_record_label=dedup["existing_record_label"],
                        matching_records=list(dedup["matching_records"]),
                        created_at_ms=now_val,
                        expires_at_ms=expires_at_ms,
                        expires_mono=expires_m,
                        ttl_seconds=eff_ttl,
                        alias=(alias or "").strip(),
                    )
                    if self._schedule_expiry_timers:
                        t = threading.Timer(float(eff_ttl) + 0.05, self._expire_one, args=(pid,))
                        t.daemon = True
                        t.start()
                        entry.timer = t
                    self._proposals[pid] = entry
                except Exception:
                    zeroize_bytes(owned_buf)
                    raise
                pub = entry.to_masked_dict()
                return {
                    "ok": True,
                    "status": "pending",
                    "proposal": pub,
                    **pub,
                }
        except ValueError as exc:
            safe_msg = redact_secrets(str(exc), [norm_secret]) if norm_secret else str(exc)
            raise ValueError(safe_msg) from None
        except Exception as exc:  # noqa: BLE001
            safe_msg = redact_secrets(str(exc), [norm_secret]) if norm_secret else str(exc)
            raise RuntimeError(f"Failed to stage API key proposal: {safe_msg}") from None
        finally:
            zeroize_bytes(secret_buf)
            norm_secret = ""

    def has_unchecked_proposals(self) -> bool:
        """Return True only when at least one active pending proposal still requires Vault HMAC dedup."""
        with self._lock:
            self._purge_expired_locked()
            return any(not p.fingerprint_checked for p in self._proposals.values())

    def list_proposals(self, *, master_key: bytes | None = None) -> list[dict[str, Any]]:
        """List active pending API key proposals (masked previews only; lazily dedups once Vault is unlocked)."""
        to_check: list[tuple[str, str, str, list[str], str, str]] = []
        with self._lock:
            self._purge_expired_locked()
            if master_key is not None:
                for pid, p in self._proposals.items():
                    if not p.fingerprint_checked and p._secret_buf:
                        to_check.append(
                            (
                                pid,
                                p._secret_buf.decode("utf-8"),
                                p.service_name,
                                list(p.allowed_hosts),
                                p.login_url,
                                p.alias,
                            )
                        )

        # Perform SQLite/HMAC dedup checks outside the RAM broker lock
        if master_key is not None and to_check:
            sec_str = ""
            all_secrets = [item[1] for item in to_check if item[1]]
            try:
                for pid, sec_str, svc, hosts, login_url, prop_alias in to_check:
                    dedup = self.vault.find_api_key_dedup(
                        sec_str,
                        master_key=master_key,
                        service_name=svc,
                        allowed_hosts=hosts,
                        login_url=login_url,
                        alias=prop_alias,
                    )
                    sec_str = ""
                    with self._lock:
                        entry = self._proposals.get(pid)
                        if entry is None:
                            continue
                        if dedup["dedup_status"] == "duplicate":
                            self._scrub_entry(self._proposals.pop(pid, None))
                        else:
                            entry.dedup_status = dedup["dedup_status"]
                            entry.conflict_mode = dedup["conflict_mode"]
                            entry.fingerprint_checked = True
                            entry.existing_record_id = dedup["existing_record_id"]
                            entry.existing_record_label = dedup["existing_record_label"]
                            entry.matching_records = list(dedup["matching_records"])
            except KeyError as exc:
                raw_msg = str(exc.args[0]) if exc.args else str(exc)
                needles = _expand_redaction_needles({f"k{i}": s for i, s in enumerate(all_secrets)})
                safe_msg = redact_secrets(raw_msg, needles) if needles else raw_msg
                raise KeyError(safe_msg) from None
            except (VaultAuthError, ValueError, PermissionError) as exc:
                needles = _expand_redaction_needles({f"k{i}": s for i, s in enumerate(all_secrets)})
                safe_msg = redact_secrets(str(exc), needles) if needles else str(exc)
                raise type(exc)(safe_msg) from None
            except Exception as exc:  # noqa: BLE001
                needles = _expand_redaction_needles({f"k{i}": s for i, s in enumerate(all_secrets)})
                safe_msg = redact_secrets(str(exc), needles) if needles else str(exc)
                raise RuntimeError(f"Failed to deduplicate API key proposals: {safe_msg}") from None
            finally:
                sec_str = ""
                all_secrets.clear()
                to_check.clear()

        with self._lock:
            self._purge_expired_locked()
            ordered = sorted(self._proposals.values(), key=lambda p: p.created_at_ms, reverse=True)
            return [p.to_masked_dict() for p in ordered]

    def scrub_proposal(self, proposal_id: str) -> bool:
        """Immediately scrub and delete a pending proposal from memory (safe even if already absent)."""
        pid = (proposal_id or "").strip()
        with self._lock:
            self._purge_expired_locked()
            entry = self._proposals.pop(pid, None)
            if entry is None:
                return False
            self._scrub_entry(entry)
            return True

    def dismiss_proposal(self, proposal_id: str) -> dict[str, Any]:
        """Dismiss a pending proposal and immediately scrub its secret from memory."""
        pid = (proposal_id or "").strip()
        with self._lock:
            self._purge_expired_locked()
            entry = self._proposals.pop(pid, None)
            if entry is None:
                raise KeyError(f"API key proposal not found or expired: {pid}")
            self._scrub_entry(entry)
        return {
            "ok": True,
            "proposal_id": pid,
            "status": "dismissed",
            "scrubbed": True,
            "plaintext_exposed": False,
        }

    def confirm_proposal(
        self,
        proposal_id: str,
        *,
        passphrase: str | None,
        action: str = "create_new",
        target_record_id: str | None = None,
        label: str | None = None,
        service_name: str | None = None,
        allowed_hosts: Sequence[str] | None = None,
        subject_id: str = "self",
        project: str | None = None,
        tags: Sequence[str] | None = None,
        notes: str = "",
        actor: str = "workbench_owner",
    ) -> dict[str, Any]:
        """Encrypt and save (or rotate) a pending API key proposal as T3 `blind_only`.

        Guarantees immediate secret zeroization in `finally` on EVERY outcome (success, duplicate,
        Vault locked, invalid passphrase, validation error, or disk/SQLite write failure).
        """
        pid = (proposal_id or "").strip()
        with self._lock:
            self._purge_expired_locked()
            entry = self._proposals.pop(pid, None)
        if entry is None:
            raise KeyError(f"API key proposal not found or expired: {pid}")

        secret_str = ""
        payload: dict[str, Any] | None = None
        try:
            secret_str = entry._secret_buf.decode("utf-8")
            if not passphrase or not passphrase.strip():
                raise VaultAuthError("Vault is locked. Unlock with passphrase before saving API key.")
            key = self.vault.unlock_key(passphrase)

            act = (action or "create_new").strip().lower()
            if act not in {"create_new", "rotate"}:
                raise ValueError(f"Unsupported confirm action: {action!r}; expected 'create_new' or 'rotate'")

            eff_service = (service_name or entry.service_name or "API Key").strip()[:120] or "API Key"
            eff_hosts = (
                normalize_allowed_hosts(list(allowed_hosts))
                if allowed_hosts is not None
                else list(entry.allowed_hosts)
            )
            eff_label = (label or "").strip()[:200] or entry.suggested_label or f"{eff_service} API Key"

            # Always run keyed HMAC-SHA256 dedup before writing to SQLite
            dedup = self.vault.find_api_key_dedup(
                secret_str,
                master_key=key,
                service_name=eff_service,
                allowed_hosts=eff_hosts,
                login_url=entry.login_url,
                alias=eff_label,
            )
            if dedup["dedup_status"] == "duplicate":
                return {
                    "ok": True,
                    "status": "duplicate",
                    "action": act,
                    "skipped_write": True,
                    "existing_record_id": dedup["existing_record_id"],
                    "existing_record_label": dedup["existing_record_label"],
                    "masked_preview": entry.masked_preview,
                    "scrubbed": True,
                    "plaintext_exposed": False,
                }

            svc_slug = re.sub(r"[^a-z0-9]+", "-", eff_service.lower()).strip("-")
            base_tags = [t for t in [f"key_type:{entry.key_type}", f"service:{svc_slug}" if svc_slug else "", "auto_intake"] if t]
            custom_tags = [str(t).strip() for t in (tags or []) if str(t).strip()]
            payload = {
                "value": secret_str,
                "service_name": eff_service,
                "login_url": entry.login_url,
                "key_type": entry.key_type,
                "masked_preview": entry.masked_preview,
                "correlation_source": entry.correlation_source,
            }
            clean_notes = (notes or "").strip()[:400]
            if clean_notes:
                payload["notes"] = clean_notes

            if act == "rotate":
                rid = (target_record_id or entry.existing_record_id or dedup.get("existing_record_id") or "").strip()
                if not rid:
                    raise ValueError("rotate requires an existing `target_record_id`")
                existing_recs = {r["id"]: r for r in self.vault.list_records(kind="api_key")}
                target_meta = existing_recs.get(rid)
                if target_meta is None:
                    raise KeyError(f"Target API key record not found: {rid}")
                merged_hosts = (
                    eff_hosts
                    if allowed_hosts is not None
                    else sorted({*list(target_meta.get("allowed_hosts") or []), *eff_hosts})
                )
                merged_tags = sorted({*list(target_meta.get("tags") or []), *base_tags, *custom_tags})
                rot_label = (label or "").strip()[:200] or str(target_meta.get("label") or eff_label)
                meta = self.vault.put_record(
                    passphrase,
                    kind="api_key",
                    subject_id=str(target_meta.get("subject_id") or subject_id or "self"),
                    label=rot_label,
                    secret_payload=payload,
                    record_id=rid,
                    project=project if project is not None else target_meta.get("project"),
                    tags=merged_tags,
                    allowed_commands=list(target_meta.get("allowed_commands") or []),
                    allowed_hosts=merged_hosts,
                    default_tier="blind_only",
                )
                self.vault.record_audit(
                    meta["id"],
                    "api_key_rotated",
                    actor,
                    f"Rotated api_key {meta['id']} ({rot_label}, preview={entry.masked_preview}, source={entry.correlation_source})",
                )
                return {
                    "ok": True,
                    "status": "rotated",
                    "action": "rotate",
                    "record": meta,
                    "masked_preview": entry.masked_preview,
                    "scrubbed": True,
                    "plaintext_exposed": False,
                }

            merged_tags = sorted({*base_tags, *custom_tags})
            meta = self.vault.put_record(
                passphrase,
                kind="api_key",
                subject_id=(subject_id or "self").strip() or "self",
                label=eff_label,
                secret_payload=payload,
                project=project,
                tags=merged_tags,
                allowed_hosts=eff_hosts,
                default_tier="blind_only",
            )
            self.vault.record_audit(
                meta["id"],
                "api_key_captured",
                actor,
                f"Saved api_key {meta['id']} ({eff_label}, preview={entry.masked_preview}, source={entry.correlation_source})",
            )
            return {
                "ok": True,
                "status": "created",
                "action": "create_new",
                "record": meta,
                "masked_preview": entry.masked_preview,
                "scrubbed": True,
                "plaintext_exposed": False,
            }
        except KeyError as exc:
            raw_msg = str(exc.args[0]) if exc.args else str(exc)
            safe_msg = redact_secrets(raw_msg, [secret_str, passphrase or ""])
            raise KeyError(safe_msg) from None
        except (VaultAuthError, ValueError, PermissionError) as exc:
            safe_msg = redact_secrets(str(exc), [secret_str, passphrase or ""])
            raise type(exc)(safe_msg) from None
        except Exception as exc:  # noqa: BLE001
            safe_msg = redact_secrets(str(exc), [secret_str, passphrase or ""])
            raise RuntimeError(f"Failed to save API key to Vault (secret scrubbed from memory): {safe_msg}") from None
        finally:
            if payload is not None:
                payload["value"] = ""
                payload.clear()
            self._scrub_entry(entry)
            secret_str = ""

    def clear_all(self) -> int:
        """Immediately scrub and clear all pending API key proposals from RAM."""
        with self._lock:
            count = len(self._proposals)
            for entry in self._proposals.values():
                self._scrub_entry(entry)
            self._proposals.clear()
        return count

    def pending_count(self) -> int:
        with self._lock:
            self._purge_expired_locked()
            return len(self._proposals)
