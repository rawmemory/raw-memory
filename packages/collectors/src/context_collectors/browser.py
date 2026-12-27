"""Read for Agent — Local Multi-Browser History, Search & Bookmarks Collector.

Safely reads local Chromium-family (`History` + `Bookmarks`), Safari (`History.db`), and
Firefox/Zen (`places.sqlite`) databases via temporary snapshot copies (never locking a
running browser):
  - Multi-browser discovery: Chrome, Arc, Ego Lite / Ego, Brave, Edge, Dia, Comet, Vivaldi,
    Opera, Chromium, Safari, Firefox, and Zen (plus custom `CONTEXT_BROWSER_PATHS`).
  - WAL-aware incremental checkpoints: tracks both main SQLite file and `-wal` sidecar so
    fresh visits written while the browser stays open are captured immediately.
  - Paged catch-up: drains backlog without getting stuck on `max_events_per_source` limits.
  - High-intent extraction: filters auth/OAuth/subframe noise, extracts normalized search
    queries (`kind="search_query"`) from `keyword_search_terms` & search URLs, syncs
    Chromium bookmarks (`kind="bookmark"`), coalesces rapid duplicate visits, and applies
    built-in + user-configured domain privacy & blocklist policies.
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from context_hub.anchors import canonicalize_url, is_low_signal_feed_url
from context_hub.atomic_io import atomic_write_json, ensure_valid_tempdir
from context_hub.browser_ingest import host_matches_rule as _host_matches_rule
from context_hub.browser_ingest import load_domain_policy
from context_hub.browser_quality import preview
from context_hub.cloud_files import is_placeholder, safe_directory
from context_hub.models import RawEventIn
from context_hub.privacy import sanitize_http_url, scrub_inline_urls

from .ai_chat.web_capture import WEB_HOSTS
from .browser_settle import LateVisits
from .runtime import CheckpointBackend, HubSink, SyncReport, default_device_id
from .web_reader import fetch_public_article

_LOGGER = logging.getLogger(__name__)
MAX_BROWSER_DB_COPY_BYTES: int = 512 * 1024 * 1024  # 512 MiB cap for History DB + WAL copy
MIN_BROWSER_TMP_FREE_HEADROOM_BYTES: int = 512 * 1024 * 1024  # 512 MiB free headroom in tmp_dir
MAX_BROWSER_BOOKMARKS_BYTES: int = 64 * 1024 * 1024  # 64 MiB cap for Chromium Bookmarks JSON
_BROWSER_COPY_CHUNK_BYTES: int = 1024 * 1024
_BROWSER_BOOKMARKS_READ_CHUNK_BYTES: int = 256 * 1024


def _is_regular_non_symlink(path: Path) -> bool:
    """Return True only when `path` is a regular file (never following a final symlink)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode)


@contextmanager
def _open_regular_browser_readonly(path: Path) -> Iterator[tuple[Any, os.stat_result]]:
    """Open a regular non-symlink browser file with O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC and S_ISREG."""
    lst = os.lstat(path)
    if stat.S_ISLNK(lst.st_mode):
        raise OSError(errno.ELOOP, f"Refusing symlinked browser file: {path.name}")
    if not stat.S_ISREG(lst.st_mode):
        raise OSError(errno.EINVAL, f"Non-regular browser file: {path.name}")
    if is_placeholder(path, lst):
        raise OSError(errno.EAGAIN, "Unavailable browser file")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or not os.path.samestat(lst, st) or is_placeholder(path, st):
            raise OSError(errno.EINVAL, f"Non-regular browser file: {path.name}")
        fh = os.fdopen(fd, "rb")
        fd = -1
    finally:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)
    with fh:
        yield fh, st


def _read_regular_browser_bytes(path: Path, *, max_bytes: int) -> tuple[bytes, os.stat_result]:
    """Read a regular non-symlink browser file in bounded chunks up to `max_bytes` (+1 sentinel)."""
    cap = max(1, int(max_bytes))
    with _open_regular_browser_readonly(path) as (fh, st):
        if st.st_size > cap:
            raise ValueError(
                f"Browser file exceeds maximum allowed size ({cap} bytes): {path.name}"
            )
        chunks: list[bytes] = []
        total = 0
        while True:
            remaining = (cap + 1) - total
            if remaining <= 0:
                raise ValueError(
                    f"Browser file exceeds maximum allowed size ({cap} bytes): {path.name}"
                )
            chunk = fh.read(min(_BROWSER_BOOKMARKS_READ_CHUNK_BYTES, remaining))
            if not chunk:
                break
            total += len(chunk)
            if total > cap:
                raise ValueError(
                    f"Browser file exceeds maximum allowed size ({cap} bytes): {path.name}"
                )
            chunks.append(chunk)
        if _bookmark_signature(st) != _bookmark_signature(os.fstat(fh.fileno())):
            raise OSError("Bookmark file changed")
        return b"".join(chunks), st

_POSITION_WINDOW = 32
_CHROMIUM_EPOCH_OFFSET_MS = 11_644_473_600_000
_AI_PAGE_HOSTS = frozenset().union(*WEB_HOSTS.values())
_SAFARI_EPOCH_OFFSET_SEC = 978_307_200.0
# Upper bound for dates representable as a Python datetime (year 10,000).
_UNIX_END_MS = 253_402_300_800_000
_NATIVE_END = {
    "safari": _UNIX_END_MS // 1000 - _SAFARI_EPOCH_OFFSET_SEC,
    "chromium": (_UNIX_END_MS + _CHROMIUM_EPOCH_OFFSET_MS) * 1000,
    "firefox": _UNIX_END_MS * 1000,
}
_CHROMIUM_TRANSITION_CORE_MASK = 0xFF
_CHROMIUM_SUBFRAME_TRANSITIONS = frozenset({3, 4})  # AUTO_SUBFRAME, MANUAL_SUBFRAME

_NOISE_HOST_PREFIXES = (
    "accounts.",
    "login.",
    "signin.",
    "auth.",
    "sso.",
    "oauth.",
    "id.",
)
_NOISE_HOSTS = frozenset(
    {
        "localhost",
        "127.0.0.1",
        "0.0.0.0",
        "::1",
        "newtab",
        "extensions",
    }
)
_NOISE_PATH_MARKERS = (
    "/oauth",
    "/login",
    "/signin",
    "/sso/",
    "/callback",
    "/authorize",
    "/captcha",
)
_PASSWORD_MANAGER_HOST_PATTERNS = (
    "1password.",
    "bitwarden.",
    "lastpass.",
    "dashlane.",
    "keepersecurity.",
    "pass.proton.me",
)
_SENSITIVE_DOMAIN_SUBSTRINGS = (
    "mail.google.com",
    "outlook.live.com",
    "outlook.office",
    "outlook.office.com",
    "outlook.office365.com",
    "mail.qq.com",
    "1password.",
    "bitwarden.",
    "lastpass.",
    "dashlane.",
    "keepersecurity.",
    "pass.proton.me",
    "icloud.com",
    "alipay.com",
    "paypal.com",
    "stripe.com/dashboard",
    "dashboard.stripe.com",
    "chase.com",
    "bankofamerica.com",
    "cmbchina.com",
    "icbc.com.cn",
    "ccb.com",
    "abchina.com",
    "boc.cn",
    "mychart.",
)

# Search-engine patterns: (host_suffixes, path_prefixes, query_param_names, engine_label)
_SEARCH_ENGINES: tuple[tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], str], ...] = (
    (("google.com", "google.com.hk", "google.co.jp"), ("/search",), ("q",), "google"),
    (("bing.com",), ("/search",), ("q",), "bing"),
    (("duckduckgo.com",), ("/",), ("q",), "duckduckgo"),
    (("baidu.com",), ("/s",), ("wd", "word"), "baidu"),
    (("perplexity.ai",), ("/search",), ("q",), "perplexity"),
    (("github.com",), ("/search",), ("q",), "github"),
    (("arxiv.org",), ("/search",), ("query",), "arxiv"),
    (("youtube.com",), ("/results",), ("search_query",), "youtube"),
    (("zhihu.com",), ("/search",), ("q",), "zhihu"),
)

_DEFAULT_BROWSER_CONFIG: dict[str, Any] = {
    "blocked_domains": [],
    "local_only_domains": [],
    "disabled_browsers": [],
    "sync_bookmarks": True,
    "sync_search_queries": True,
    "min_dwell_ms": 5_000,
    "enrich_public_bodies": False,
    "max_enrich_per_sync": 15,
    "enrich_timeout_s": 6.0,
    "enrich_batch_timeout_s": 25.0,
}

_MARKDOWN_EXTRACTORS = frozenset(
    {
        "native_markdown",
        "defuddle",
        "readability",
        "readability_gfm",
        "dom_gfm",
        "spa_container",
        "dom_markdown",
        "html_primary",
        "html_body",
        "json_ld",
    }
)


def _clamp_float(val: Any, *, default: float, low: float, high: float) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    if num != num:  # NaN guard
        return default
    return max(low, min(high, num))


def default_browser_config_path(data_dir: Path | None = None) -> Path:
    root = Path(data_dir) if data_dir else (Path.home() / ".local" / "share" / "context-hub-v2")
    return root.expanduser() / "browser_config.json"


def load_browser_config(path: Path | None, *, read_only: bool = False) -> dict[str, Any]:
    cfg = {k: list(v) if isinstance(v, list) else v for k, v in _DEFAULT_BROWSER_CONFIG.items()}
    raw = load_domain_policy(path, read_only=read_only) if path else {}
    if raw.get("config_error"):
        return {**cfg, "config_error": True, "sync_bookmarks": False, "sync_search_queries": False}
    if raw:
        cfg["blocked_domains"] = sorted(
            {str(x).strip().casefold() for x in (raw.get("blocked_domains") or []) if str(x).strip()}
        )
        cfg["local_only_domains"] = sorted(
            {str(x).strip().casefold() for x in (raw.get("local_only_domains") or []) if str(x).strip()}
        )
        cfg["disabled_browsers"] = sorted(
            {str(x).strip().casefold() for x in (raw.get("disabled_browsers") or []) if str(x).strip()}
        )
        if "sync_bookmarks" in raw:
            cfg["sync_bookmarks"] = bool(raw["sync_bookmarks"])
        if "sync_search_queries" in raw:
            cfg["sync_search_queries"] = bool(raw["sync_search_queries"])
        if "min_dwell_ms" in raw:
            cfg["min_dwell_ms"] = max(0, int(raw["min_dwell_ms"]))
        if "enrich_public_bodies" in raw:
            cfg["enrich_public_bodies"] = bool(raw["enrich_public_bodies"])
        if "max_enrich_per_sync" in raw:
            cfg["max_enrich_per_sync"] = max(1, min(50, int(raw["max_enrich_per_sync"])))
        if "enrich_timeout_s" in raw:
            cfg["enrich_timeout_s"] = _clamp_float(raw["enrich_timeout_s"], default=6.0, low=1.0, high=15.0)
        if "enrich_batch_timeout_s" in raw:
            cfg["enrich_batch_timeout_s"] = _clamp_float(
                raw["enrich_batch_timeout_s"], default=25.0, low=3.0, high=60.0
            )
    return cfg


def save_browser_config(
    path: Path, config: dict[str, Any], *, existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    normalized = {
        "blocked_domains": sorted(
            {str(x).strip().casefold() for x in (config.get("blocked_domains") or []) if str(x).strip()}
        ),
        "local_only_domains": sorted(
            {str(x).strip().casefold() for x in (config.get("local_only_domains") or []) if str(x).strip()}
        ),
        "disabled_browsers": sorted(
            {str(x).strip().casefold() for x in (config.get("disabled_browsers") or []) if str(x).strip()}
        ),
        "sync_bookmarks": bool(config.get("sync_bookmarks", True)),
        "sync_search_queries": bool(config.get("sync_search_queries", True)),
        "min_dwell_ms": max(0, int(config.get("min_dwell_ms", 5_000))),
        "enrich_public_bodies": bool(config.get("enrich_public_bodies", False)),
        "max_enrich_per_sync": max(1, min(50, int(config.get("max_enrich_per_sync", 15)))),
        "enrich_timeout_s": _clamp_float(config.get("enrich_timeout_s"), default=6.0, low=1.0, high=15.0),
        "enrich_batch_timeout_s": _clamp_float(
            config.get("enrich_batch_timeout_s"), default=25.0, low=3.0, high=60.0
        ),
    }
    # Keep forward-compatible fields on partial API updates, never return them to clients.
    atomic_write_json(target, {**(existing or {}), **normalized}, mode=0o600)
    return normalized


@dataclass(slots=True)
class BrowserProfileSource:
    browser: str  # "chrome" | "arc" | "ego-lite" | "brave" | "edge" | "dia" | "comet" | "vivaldi" | "opera" | "safari" | "firefox" | "zen"
    engine: str  # "chromium" | "safari" | "firefox"
    profile: str
    db_path: Path
    bookmarks_path: Path | None = None

    profile_ref: str = field(init=False)

    def __post_init__(self) -> None:
        # Bind aliases of the same local profile without exposing the path.
        try:
            db = self.db_path.resolve()
        except (OSError, RuntimeError):
            db = self.db_path.absolute()
        key = f"{self.engine}:{self.browser}:{db}"
        self.profile_ref = hashlib.sha256(key.encode()).hexdigest()[:24]

    @property
    def source_key(self) -> str:
        return f"browser:{self.browser}:{self.profile}:{self.db_path}"


def _discover_chromium_profiles(base: Path) -> list[Path]:
    """Return profile directories inside a Chromium user-data root (Default, Profile *, Guest excluded)."""
    if not base.is_dir():
        return []
    dirs: list[Path] = []
    if _is_regular_non_symlink(base / "History"):
        dirs.append(base)
    default_dir = base / "Default"
    if default_dir.is_dir():
        dirs.append(default_dir)
    for child in sorted(base.glob("Profile *")):
        if child.is_dir():
            dirs.append(child)
    # Deduplicate preserving order
    seen: set[Path] = set()
    unique: list[Path] = []
    for d in dirs:
        try:
            rp = d.resolve()
        except OSError:
            rp = d
        if rp not in seen:
            seen.add(rp)
            unique.append(d)
    return unique


def discover_browser_sources(
    home: Path | None = None,
    extra_paths: list[Path] | None = None,
) -> list[BrowserProfileSource]:
    """Discover readable local Chromium-family, Safari, and Firefox/Zen SQLite databases."""
    root = Path(home or Path.home()).expanduser()
    chromium_candidates: list[tuple[str, Path]] = [
        ("chrome", root / "Library/Application Support/Google/Chrome"),
        ("arc", root / "Library/Application Support/Arc/User Data"),
        ("ego-lite", root / "Library/Application Support/Citro Labs/ego lite"),
        ("ego", root / "Library/Application Support/Citro Labs/ego"),
        ("brave", root / "Library/Application Support/BraveSoftware/Brave-Browser"),
        ("edge", root / "Library/Application Support/Microsoft Edge"),
        ("dia", root / "Library/Application Support/Dia/User Data"),
        ("comet", root / "Library/Application Support/Comet/User Data"),
        ("vivaldi", root / "Library/Application Support/Vivaldi"),
        ("opera", root / "Library/Application Support/com.operasoftware.Opera"),
        ("chromium", root / "Library/Application Support/Chromium"),
        # Linux paths for cross-platform support
        ("chrome", root / ".config/google-chrome"),
        ("brave", root / ".config/BraveSoftware/Brave-Browser"),
        ("edge", root / ".config/microsoft-edge"),
        ("vivaldi", root / ".config/vivaldi"),
        ("chromium", root / ".config/chromium"),
    ]

    # Optional user-specified Chromium/Firefox/Safari paths via env or arg
    env_paths = os.environ.get("CONTEXT_BROWSER_PATHS", "").strip()
    custom_roots: list[Path] = list(extra_paths or [])
    if env_paths:
        for raw in env_paths.split(os.pathsep):
            if raw.strip():
                custom_roots.append(Path(raw.strip()).expanduser())
    for cpath in custom_roots:
        base = cpath.parent if cpath.name == "History" and _is_regular_non_symlink(cpath) else cpath
        chromium_candidates.append((base.name.lower().replace(" ", "-") or "custom", base))

    found: list[BrowserProfileSource] = []
    seen_dbs: set[Path] = set()

    for browser, base in chromium_candidates:
        for pdir in _discover_chromium_profiles(base):
            db = pdir / "History"
            if not _is_regular_non_symlink(db):
                continue
            try:
                resolved = db.resolve()
            except OSError:
                resolved = db
            if resolved in seen_dbs:
                continue
            seen_dbs.add(resolved)
            bm = pdir / "Bookmarks"
            found.append(
                BrowserProfileSource(
                    browser=browser,
                    engine="chromium",
                    profile=pdir.name if pdir != base else "Default",
                    db_path=db,
                    bookmarks_path=bm if _is_regular_non_symlink(bm) else None,
                )
            )

    safari_db = root / "Library/Safari/History.db"
    if _is_regular_non_symlink(safari_db):
        seen_dbs.add(safari_db.resolve())
        found.append(
            BrowserProfileSource(
                browser="safari",
                engine="safari",
                profile="Default",
                db_path=safari_db,
            )
        )

    firefox_roots: list[tuple[str, Path]] = [
        ("firefox", root / "Library/Application Support/Firefox/Profiles"),
        ("zen", root / "Library/Application Support/zen/Profiles"),
        ("firefox", root / ".mozilla/firefox"),
    ]
    for browser, fbase in firefox_roots:
        if not fbase.is_dir():
            continue
        for pdir in sorted(fbase.iterdir()):
            if not pdir.is_dir():
                continue
            places = pdir / "places.sqlite"
            if _is_regular_non_symlink(places):
                try:
                    resolved = places.resolve()
                except OSError:
                    resolved = places
                if resolved in seen_dbs:
                    continue
                seen_dbs.add(resolved)
                found.append(
                    BrowserProfileSource(
                        browser=browser,
                        engine="firefox",
                        profile=pdir.name,
                        db_path=places,
                    )
                )

    # Explicit paths may be a profile directory or its SQLite file. Use
    # built-in names so a user cannot accidentally bypass a disabled browser.
    for custom in custom_roots:
        for filename, engine in (("places.sqlite", "firefox"), ("History.db", "safari")):
            db = custom if custom.name == filename else custom / filename
            if not _is_regular_non_symlink(db) or db.resolve() in seen_dbs:
                continue
            seen_dbs.add(db.resolve())
            found.append(BrowserProfileSource(engine, engine, db.parent.name, db))
    return found


def _chromium_us_to_unix_ms(webkit_us: int) -> int:
    if webkit_us <= 0:
        return 0
    return (webkit_us // 1000) - _CHROMIUM_EPOCH_OFFSET_MS


def _safari_sec_to_unix_ms(mac_sec: float) -> int:
    if mac_sec <= 0:
        return 0
    return int((mac_sec + _SAFARI_EPOCH_OFFSET_SEC) * 1000)


def _firefox_us_to_unix_ms(unix_us: int) -> int:
    if unix_us <= 0:
        return 0
    return unix_us // 1000


def extract_search_query(url: str) -> tuple[str, str] | None:
    """If `url` is a search-engine results page, return `(engine, query_text)`."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"}:
        return None
    host = (parsed.hostname or "").casefold().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    path = (parsed.path or "/").casefold()
    params = parse_qs(parsed.query)
    for host_suffixes, paths, keys, engine in _SEARCH_ENGINES:
        if not any(host == h or host.endswith("." + h) for h in host_suffixes):
            continue
        if paths and not any(path == p or path.startswith(p + "/") for p in paths):
            continue
        for k in keys:
            vals = params.get(k)
            if vals:
                q = " ".join(vals[0].split()).strip()
                if len(q) >= 2:
                    return engine, q[:240]
    return None


def _host_matches_sensitive_pattern(host: str, path: str, pattern: str) -> bool:
    """Match sensitive domain/path rules strictly against URL host (and optional path prefix), never query strings."""
    if not host or not pattern:
        return False
    if "/" in pattern:
        dom, _, prefix = pattern.partition("/")
        if not (host == dom or host.endswith("." + dom)):
            return False
        want = "/" + prefix.strip("/")
        return path == want or path.startswith(want + "/")
    if pattern.endswith("."):
        return host.startswith(pattern) or ("." + pattern) in host
    if pattern == "outlook.office":
        return host == "outlook.office.com" or host.startswith("outlook.office.") or host.startswith("outlook.office365.")
    return host == pattern or host.endswith("." + pattern)


def _is_sensitive_browser_url(url: str) -> bool:
    """Return True when URL's host (or explicit host/path rule) belongs to a sensitive domain."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return True
    host = (parsed.hostname or "").casefold().rstrip(".")
    if not host:
        return True
    path = (parsed.path or "/").casefold()
    return any(_host_matches_sensitive_pattern(host, path, pat) for pat in _SENSITIVE_DOMAIN_SUBSTRINGS)


def _is_noise_url(
    url: str, title: str, *, blocked_domains: list[str] | None = None, allow_search: bool = False,
) -> bool:
    try:
        parsed = urlparse(url)
        _ = parsed.port  # Invalid ports must not pass URL validation.
    except ValueError:
        return True
    if parsed.scheme not in {"http", "https"} or parsed.username is not None or "\\" in parsed.netloc:
        return True
    host = (parsed.hostname or "").casefold().rstrip(".")
    if host in _AI_PAGE_HOSTS:
        # Chat titles and thread URLs must follow the separate opt-in policy.
        return True
    if not host or "%" in host or any(c.isspace() for c in host) or host in _NOISE_HOSTS or host.endswith(".local"):
        return True
    if any(host.startswith(pref) for pref in _NOISE_HOST_PREFIXES):
        return True
    # Shift-left capture gate: drop password manager vault URLs at capture rather than storing them.
    if any(_host_matches_sensitive_pattern(host, "", pat) for pat in _PASSWORD_MANAGER_HOST_PATTERNS):
        return True
    if blocked_domains and any(_host_matches_rule(host, rule) for rule in blocked_domains):
        return True
    path_low = (parsed.path or "").casefold()
    if any(marker in path_low for marker in _NOISE_PATH_MARKERS):
        return True
    if allow_search:
        return False
    # Drop raw SERP pages from regular page_visit stream (captured separately as search_query)
    if host in {"www.google.com", "google.com", "www.bing.com", "bing.com", "www.baidu.com", "baidu.com"} and path_low in {
        "/search",
        "/s",
        "/url",
    }:
        return True
    return not title.strip()


def _privacy_for_url(url: str, *, local_only_domains: list[str] | None = None) -> dict[str, Any]:
    if _is_sensitive_browser_url(url):
        return {"tier": "local_only", "pii_tags": ["sensitive_domain"]}
    if local_only_domains:
        host = (urlparse(url).hostname or "").casefold().rstrip(".")
        if host and any(_host_matches_rule(host, rule) for rule in local_only_domains):
            return {"tier": "local_only", "pii_tags": ["user_local_only_domain"]}
    return {"tier": "shareable", "pii_tags": []}


def _page_visit_signal_meta(
    url_norm: str,
    *,
    base_attention: float,
    dwell_ms: int = 0,
) -> tuple[float, str, bool]:
    """Compute `(attention, curation_tier, is_low_signal_feed)` for a browser `page_visit`."""
    if is_low_signal_feed_url(url_norm):
        return min(base_attention, 0.12), "low_signal", True
    tier = "auto_curated" if dwell_ms >= 30_000 else "raw_history"
    return base_attention, tier, False


def _db_freshness_signature(db_path: Path) -> dict[str, int] | None:
    """Combine main DB + WAL sidecar stats; fail closed (None) if `-wal` stat errors."""
    st = os.lstat(db_path)
    if stat.S_ISLNK(st.st_mode):
        raise OSError(errno.ELOOP, f"Refusing symlinked browser database: {db_path.name}")
    if not stat.S_ISREG(st.st_mode):
        raise OSError(errno.EINVAL, f"Non-regular browser database: {db_path.name}")
    wal = Path(f"{db_path}-wal")
    wal_ino = 0
    wal_size = 0
    wal_mtime = 0
    try:
        wst = os.stat(wal, follow_symlinks=False)
        if not stat.S_ISREG(wst.st_mode):
            return None
        if wst.st_size > 0:
            wal_ino = wst.st_ino
            wal_size = wst.st_size
            wal_mtime = wst.st_mtime_ns
    except FileNotFoundError:
        pass
    except OSError:
        return None
    return {
        "inode": st.st_ino,
        "file_size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "wal_ino": wal_ino,
        "wal_size": wal_size,
        "wal_mtime_ns": wal_mtime,
    }


def _snapshot_sqlite_run(
    db_path: Path,
    fn: Any,
    *,
    meta: dict[str, Any] | None = None,
    snapshot: sqlite3.Connection | None = None,
    max_db_bytes: int | None = None,
    min_free_headroom_bytes: int | None = None,
) -> Any:
    """Snapshot regular files only with size + free-disk guards and deterministic temp cleanup."""
    if snapshot is not None:
        return fn(snapshot)

    eff_max_bytes = max(
        1, int(MAX_BROWSER_DB_COPY_BYTES if max_db_bytes is None else max_db_bytes)
    )
    eff_headroom = max(
        0,
        int(
            MIN_BROWSER_TMP_FREE_HEADROOM_BYTES
            if min_free_headroom_bytes is None
            else min_free_headroom_bytes
        ),
    )

    ensure_valid_tempdir()
    db_before = os.lstat(db_path)
    if stat.S_ISLNK(db_before.st_mode):
        raise OSError(errno.ELOOP, "Non-regular browser database (symlink)")
    if not stat.S_ISREG(db_before.st_mode):
        raise OSError(errno.EINVAL, "Non-regular browser database")
    wal_side = Path(f"{db_path}-wal")
    wal_size = 0
    try:
        wal_before = os.lstat(wal_side)
        if stat.S_ISREG(wal_before.st_mode):
            wal_size = max(0, wal_before.st_size)
    except OSError:
        wal_size = 0

    source_bytes = max(0, db_before.st_size) + wal_size
    if source_bytes > eff_max_bytes:
        _LOGGER.warning(
            "Skipping browser DB snapshot: source size (%d bytes) exceeds limit (%d bytes)",
            source_bytes,
            eff_max_bytes,
        )
        raise OSError(
            errno.EFBIG,
            f"Browser database size ({source_bytes} bytes) exceeds snapshot limit ({eff_max_bytes} bytes)",
        )

    tmp_dir = Path(tempfile.gettempdir())
    free_bytes = shutil.disk_usage(tmp_dir).free
    required_free = source_bytes + eff_headroom
    if free_bytes < required_free:
        _LOGGER.warning(
            "Skipping browser DB snapshot: insufficient temp disk space (%d < %d bytes required)",
            free_bytes,
            required_free,
        )
        raise OSError(
            errno.ENOSPC,
            f"Insufficient free space in temp dir for browser DB snapshot ({free_bytes} < {required_free} bytes)",
        )

    def copy_regular(src: Path, dest: Path, *, remaining_budget: int) -> int:
        before = os.lstat(src)
        if stat.S_ISLNK(before.st_mode):
            raise OSError(errno.ELOOP, "Non-regular browser database (symlink)")
        if not stat.S_ISREG(before.st_mode) or is_placeholder(src, before):
            raise OSError(errno.EINVAL, "Non-regular browser database")
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        fd = os.open(src, flags)
        try:
            actual = os.fstat(fd)
            if not stat.S_ISREG(actual.st_mode) or not os.path.samestat(before, actual):
                raise OSError(errno.EINVAL, "Browser database replaced")
            reader = os.fdopen(fd, "rb")
            fd = -1
        finally:
            if fd >= 0:
                with suppress(OSError):
                    os.close(fd)
        copied = 0
        with reader, dest.open("xb") as writer:
            while True:
                to_read = min(_BROWSER_COPY_CHUNK_BYTES, remaining_budget - copied + 1)
                chunk = reader.read(to_read)
                if not chunk:
                    break
                copied += len(chunk)
                if copied > remaining_budget:
                    raise OSError(
                        errno.EFBIG,
                        f"Browser database exceeded snapshot copy budget ({eff_max_bytes} bytes)",
                    )
                writer.write(chunk)
        return copied

    with tempfile.TemporaryDirectory(prefix="raw-mem-browser-") as td:
        tmp_db = Path(td) / "history.sqlite3"
        tmp_wal = Path(f"{tmp_db}-wal")
        tmp_shm = Path(f"{tmp_db}-shm")
        conn: sqlite3.Connection | None = None
        try:
            copied_db = copy_regular(db_path, tmp_db, remaining_budget=eff_max_bytes)
            try:
                copy_regular(
                    wal_side,
                    tmp_wal,
                    remaining_budget=max(0, eff_max_bytes - copied_db),
                )
            except FileNotFoundError:
                pass
            except OSError as exc:
                tmp_wal.unlink(missing_ok=True)
                if exc.errno in {errno.EFBIG, errno.ENOSPC} or meta is None:
                    raise
                meta["wal_copy_failed"] = True
            conn = sqlite3.connect(tmp_db.absolute().as_uri() + "?mode=ro", uri=True, timeout=5)
            conn.row_factory = sqlite3.Row
            return fn(conn)
        finally:
            if conn is not None:
                with suppress(sqlite3.Error):
                    conn.close()
            for tmp_file in (tmp_wal, tmp_shm, tmp_db):
                with suppress(OSError):
                    tmp_file.unlink(missing_ok=True)


def _visit_rows(
    conn: sqlite3.Connection,
    engine: str,
    sql: str,
    since: int | float,
    limit: int,
    meta: dict[str, Any] | None,
) -> list[sqlite3.Row]:
    """Check the last native row before trusting a high ID after history deletion or DB replacement."""
    after_id = int((meta or {}).get("last_visit_id") or 0)
    if after_id and meta and not meta.get("wal_copy_failed") and not meta.get("fixed_snapshot"):
        table, stamp = {
            "chromium": ("visits", "visit_time"),
            "safari": ("history_visits", "visit_time"),
            "firefox": ("moz_historyvisits", "visit_date"),
        }[engine]
        # A deleted final visit is not a reset. Require evidence of ID
        # reuse even if the entire tail disappeared between two syncs.
        rows = conn.execute(
            f"SELECT id, {stamp} FROM {table} WHERE id<=? ORDER BY id DESC LIMIT ?",
            (after_id, _POSITION_WINDOW),
        ).fetchall()
        tail_start = rows[-1][0] if len(rows) == _POSITION_WINDOW else None
        saved = meta.get("positions") or {}
        if len(rows) == _POSITION_WINDOW and saved and saved.get(str(rows[0][0])) != rows[0][1]:
            # A changed tail can indicate a partial or a full restart. Probe
            # the retained head even when the tail overlaps a changed ID.
            head = tuple(islice(saved, _POSITION_WINDOW))
            slots = ",".join("?" for _ in head)
            rows.extend(conn.execute(
                f"SELECT id, {stamp} FROM {table} WHERE id<? AND id IN ({slots}) ORDER BY id DESC",
                (rows[-1][0], *head),
            ))
        anchor = meta.get("anchor_raw")
        high = meta.get("last_visit_raw") or anchor
        earliest_change = None
        shared = 0
        if not rows and not conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
            earliest_change = (0, f"empty:{after_id}:{anchor}")
        for vid, value in rows:
            if not isinstance(value, (int, float)) or not 0 < value < _NATIVE_END[engine]:
                continue
            prev = saved.get(str(vid), anchor if vid == after_id else None)
            if prev == value:
                shared = vid
                break
            # An inode change can just be compaction of the same history.
            # Only a changed witness or a new timestamp proves ID reuse.
            if prev is not None or (isinstance(high, (int, float)) and value > high):
                earliest_change = (vid, f"{vid}:{value}")
        if earliest_change:
            first_id, identity = earliest_change
            if first_id == tail_start and first_id > shared + 1 and saved and isinstance(high, (int, float)):
                # A contiguous suffix of newly dated IDs can exceed the tail
                # window. Stop at the first unproven row, even after a file
                # replacement. This probe never runs on an ordinary append.
                prior = conn.execute(
                    f"""SELECT id FROM {table} WHERE id>? AND id<?
                        AND (typeof({stamp}) NOT IN ('integer','real') OR {stamp}<=? OR {stamp}>=?)
                        ORDER BY id DESC LIMIT 1""",
                    (shared, first_id, high, _NATIVE_END[engine]),
                ).fetchone()
                start = prior[0] if prior else shared
                earlier = conn.execute(
                    f"SELECT id, {stamp} FROM {table} WHERE id>? AND id<? ORDER BY id LIMIT 1",
                    (start, first_id),
                ).fetchone()
                if earlier:
                    first_id, identity = earlier[0], f"{earlier[0]}:{earlier[1]}"
            meta["reset"] = hashlib.sha256(identity.encode()).hexdigest()[:16]
            after_id = shared
            if first_id and saved:
                # A gap between windows is not proof of reuse. Replaying that
                # gap under a fresh identity would undo prior owner controls.
                after_id = max(shared, first_id - 1)
            # With a legacy checkpoint, ordinary expiry may have removed all
            # comparable records. Keep its time floor across subsequent pages.
            if not shared and rows and not saved and high:
                since = max(since, high)
                meta["legacy_floor_raw"] = since
            # The old high still covers the surviving prefix, including IDs
            # outside the two windows. Do not lower it to a backdated tail.
            meta["preserve_high"] = bool(after_id or meta.get("legacy_floor_raw"))
            # A second tail replacement must still recognize the shared
            # prefix. Re-emitting it under a fresh generation defeats deletes.
            survivors = {key: value for key, value in saved.items() if int(key) <= shared}
            boundary = next((value for vid, value in rows if vid == after_id), None)
            meta.update(last_visit_id=after_id, anchor_raw=boundary, positions=survivors)
    return conn.execute(sql, (since, after_id, limit)).fetchall()


def _chromium_page_id(src: BrowserProfileSource, visit_id: int, url_norm: str) -> str:
    """Identity of an individual navigation, independent of batch grouping."""
    return hashlib.sha256(f"{src.browser}:{src.profile}:{visit_id}:{url_norm}".encode()).hexdigest()[:24]


def _history_page_ref(profile_ref: str, url: str) -> str:
    # The original route may include a fragment that canonical URLs cannot retain.
    return "hist-" + hashlib.sha256(f"{profile_ref}:{url}".encode()).hexdigest()[:24]


def _history_context(src: BrowserProfileSource, row: sqlite3.Row, url: str, *, dwell_ms: int = 0) -> dict[str, Any]:
    """History establishes navigation, never a focused interval, user action or DOM snapshot."""
    return {
        "browser": src.browser,
        "engine": src.engine,
        "profile": src.profile,
        "profile_ref": src.profile_ref,
        "scheme": urlparse(url).scheme,
        "visit_id": int(row["visit_id"]),
        "page_ref": _history_page_ref(src.profile_ref, url),
        "capture_method": "history",
        "content_source": "metadata_only",
        "duration_source": "visit_duration" if dwell_ms > 0 else "unknown",
        # Hub sanitization canonicalizes HTTP, www, fragments and query parameters.
        # A sanitized address is unsuitable for a later fetch if the original was different.
        "refetch_blocked": url != sanitize_http_url(url) or not url.startswith("https://"),
        "domain": (urlparse(url).hostname or "").casefold().rstrip("."),
    }


def _record_visit(meta: dict[str, Any] | None, row: sqlite3.Row, engine: str) -> bool:
    stamp = row["visit_time"]
    # Keep malformed native epochs out of the Unix-millisecond watermark.
    valid = isinstance(stamp, (int, float)) and 0 < stamp < _NATIVE_END[engine]
    if meta is not None:
        # Advance even on a filtered row. SQLite ids break timestamp ties and
        # also catch newly inserted visits with older timestamps.
        meta["last_visit_id"] = int(row["visit_id"])
        meta["anchor_raw"] = stamp if valid else None
        if valid:
            positions = meta.setdefault("positions", {})
            positions[str(row["visit_id"])] = stamp
            # Preserve low-ID witnesses for an in-place restart alongside
            # the rolling tail, using only native IDs and timestamps.
            if len(positions) > 2 * _POSITION_WINDOW:
                positions.pop(next(islice(positions, _POSITION_WINDOW, None)))
        meta["rows_scanned"] = meta.get("rows_scanned", 0) + 1
        if not valid:
            meta["invalid_times"] = meta.get("invalid_times", 0) + 1
    return valid


def _search_event(
    src: BrowserProfileSource, url: str, history: dict[str, Any], t_start: int,
    *, local_only_domains: list[str], device_id: str,
    dwell_ms: int = 0, keyword: str = "", annotation: str = "",
    retry_aliases: dict[str, str] | None = None,
) -> RawEventIn | None:
    """A search URL or history annotation is evidence of a visit, not a typed input."""
    parsed = extract_search_query(url)
    # A visit-level annotation is more specific than a keyword shared by all
    # visits to the URL. A short, unusable field must not mask valid evidence.
    if parsed:
        origin, term = "url", parsed[1]
    elif len(annotation) >= 2:
        origin, term = "content_annotations", annotation
    elif retry_aliases is None and len(keyword) >= 2:
        # A URL-level term cannot establish which visit settled later.
        origin, term = "keyword_search_terms", keyword
    else:
        return None
    engine = parsed[0] if parsed else (urlparse(url).hostname or "search")
    # A URL-level keyword can be attached to many visits. Keep evidence of
    # each navigation without attributing typing or intent to the owner.
    label = {"url": "网址中的搜索词", "keyword_search_terms": "网址关联词", "content_annotations": "访问标注词"}[origin]
    # Keep the original keyword-based identity on replay so a better
    # annotation cannot bypass a deletion or prior audience restriction.
    identity_term = keyword if not parsed and len(keyword) >= 2 else term

    def source_id(value: str) -> str:
        key = f"{engine}:{value.casefold()}:{t_start // 86_400_000}"
        daily = hashlib.sha256(f"search:{src.browser}:{src.profile}:{key}".encode()).hexdigest()[:24]
        # A day can contain multiple visits. Keep the prefix for legacy controls.
        return f"{daily}:v{history['visit_id']}"

    sid = source_id(identity_term)
    if retry_aliases is not None and identity_term != term:
        # Previous releases used the annotation alone for a retry. Check
        # that old identity as well before releasing the whole visit.
        retry_aliases[sid] = source_id(term)
    url_norm = canonicalize_url(url)
    return RawEventIn(
        source="browser",
        kind="search_query",
        t_start=t_start,
        t_end=t_start + min(dwell_ms, 600_000),
        actor="self",
        device_id=device_id,
        attention=0.65 if parsed else 0.12,
        content={
            "title": f"{label}：{term}"[:240], "url": url, "url_norm": url_norm,
            "text": f"[{engine}] {label}：{term}", "summary": f"{engine} 的{label}：{term}",
        },
        context={
            **history,
            "search_engine": engine,
            "dwell_ms": dwell_ms,
            "search_query": term,
            "search_source": origin,
            "curation_tier": "auto_curated" if parsed else "low_signal",
        },
        provenance={
            "connector": f"read-for-agent/{src.browser}-search", "source_id": sid, "locator": url_norm,
        },
        privacy=_privacy_for_url(url, local_only_domains=local_only_domains),
    )


def _bookmark_stat(path: Path) -> os.stat_result:
    if not safe_directory(path.parent):
        raise OSError("Unsafe bookmark directory")
    st = path.lstat()
    if stat.S_ISLNK(st.st_mode):
        raise OSError(errno.ELOOP, "Symlinked bookmark file")
    if not stat.S_ISREG(st.st_mode) or is_placeholder(path, st):
        raise OSError(errno.EINVAL, "Unavailable bookmark file")
    return st


def _bookmark_signature(st: os.stat_result) -> tuple[int, ...]:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _parse_chromium_bookmarks(
    bookmarks_path: Path,
    *,
    browser: str,
    profile: str,
    device_id: str,
    blocked_domains: list[str],
    local_only_domains: list[str],
    profile_ref: str,
    max_bookmarks: int | None = None,
    root_names: set[str] | None = None,
    namespace: str = "",
    requested: set[str] | None = None,
    max_bytes: int | None = None,
) -> list[RawEventIn]:
    """Parse Chromium `Bookmarks` JSON into high-intent `kind='bookmark'` RawEventIn records."""
    before = _bookmark_stat(bookmarks_path)
    eff_max_bytes = max(
        1, int(MAX_BROWSER_BOOKMARKS_BYTES if max_bytes is None else max_bytes)
    )
    raw_bytes, bm_stat = _read_regular_browser_bytes(bookmarks_path, max_bytes=eff_max_bytes)
    if _bookmark_signature(before) != _bookmark_signature(bm_stat):
        raise OSError("Bookmark file replaced")
    raw = json.loads(raw_bytes.decode("utf-8"))
    roots = raw.get("roots") if isinstance(raw, dict) else None
    if not isinstance(roots, dict) or not roots:
        raise ValueError("Incomplete bookmark roots")

    items: list[tuple[int, str, str, str, str, str]] = []

    def _walk(node: Any, folder_parts: list[str]) -> None:
        if not isinstance(node, dict):
            raise ValueError("Invalid bookmark node")
        ntype = node.get("type")
        if ntype == "url":
            if not isinstance(node.get("url"), str) or not node["url"].strip():
                raise ValueError("Incomplete bookmark URL")
            url = node["url"].strip()
            title = str(node.get("name") or "").strip()
            if not url or _is_noise_url(url, title, blocked_domains=blocked_domains):
                return
            try:
                added_us = int(node.get("date_added") or 0)
            except (TypeError, ValueError):
                added_us = 0
            t_ms = _chromium_us_to_unix_ms(added_us)
            time_source = "bookmark_date_added" if t_ms > 0 else "file_mtime"
            if t_ms <= 0:
                t_ms = before.st_mtime_ns // 1_000_000
            bm_id = str(node.get("guid") or node.get("id") or "")
            items.append((t_ms, bm_id, title, url, " / ".join(folder_parts), time_source))
        elif ntype in {"folder", None} and isinstance(node.get("children"), list):
            name = str(node.get("name") or "").strip()
            next_parts = [*folder_parts, name] if name else folder_parts
            for child in node["children"]:
                _walk(child, next_parts)
        else:
            raise ValueError("Incomplete bookmark folder")

    for root_name, root_node in roots.items():
        if not isinstance(root_node, dict) or not isinstance(root_node.get("children"), list):
            raise ValueError("Incomplete bookmark root")
        _walk(root_node, [] if root_node.get("name") else [str(root_name)])

    if root_names is not None:
        root_names.update(roots)
    # Keep most recently added bookmarks up to cap
    items.sort(key=lambda x: x[0], reverse=True)
    events: list[RawEventIn] = []
    seen_ids: set[str] = set()
    for t_ms, bm_id, title, url, folder, time_source in items[:max_bookmarks]:
        url_norm = canonicalize_url(url)
        sid = hashlib.sha256(f"bm:{browser}:{profile}:{bm_id or url_norm}:{url_norm}".encode()).hexdigest()[:24]
        if sid in seen_ids:
            raise ValueError("Ambiguous bookmark identity")
        seen_ids.add(sid)
        if requested is not None and _scoped_id(sid, namespace) not in requested:
            continue
        host = (urlparse(url_norm).hostname or "").casefold()
        events.append(
            RawEventIn(
                source="browser",
                kind="bookmark",
                t_start=t_ms,
                t_end=t_ms,
                actor="self",
                device_id=device_id,
                attention=0.85,
                content={
                    "title": title[:240],
                    "url": url,
                    "url_norm": url_norm,
                    "text": f"[Bookmark · {folder}] {title}\n{url_norm}" if folder else f"[Bookmark] {title}\n{url_norm}",
                    "summary": f"收藏书签：{title} ({host})" + (f" · {folder}" if folder else ""),
                },
                context={
                    "browser": browser,
                    "profile": profile,
                    "domain": host,
                    "folder": folder,
                    "engine": "chromium",
                    "profile_ref": profile_ref,
                    "page_ref": _history_page_ref(profile_ref, url),
                    "capture_method": "history",
                    "content_source": "metadata_only",
                    "time_source": time_source,
                    "curation_tier": "auto_curated",
                },
                provenance={
                    "connector": f"read-for-agent/{browser}-bookmarks",
                    "source_id": sid,
                    "locator": url_norm,
                },
                privacy=_privacy_for_url(url, local_only_domains=local_only_domains),
            )
        )
    return events


def _is_permission_error(exc: BaseException) -> bool:
    """Detect macOS TCC / OS permission denials (EPERM / EACCES) separately from runtime corruption."""
    return isinstance(exc, PermissionError) or getattr(exc, "errno", None) in (errno.EPERM, errno.EACCES)


@dataclass
class BrowserSyncReport(SyncReport):
    """SyncReport extended with browser Markdown extraction coverage metrics."""

    markdown_events: int = 0
    total_events: int = 0
    extractor_counts: dict[str, int] = field(default_factory=dict)
    profiles: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = super().to_dict()
        ratio = round(self.markdown_events / self.total_events, 4) if self.total_events > 0 else 0.0
        counts = dict(sorted(self.extractor_counts.items()))
        data["profiles"] = self.profiles
        data["has_gaps"] = self.status != "ok" or self.skipped_errors > 0 or any(
            p["status"] not in {"caught_up", "unchanged"} or p.get("invalid_times") for p in self.profiles
        )
        data["markdown_events"] = self.markdown_events
        data["total_events"] = self.total_events
        data["extractor_counts"] = counts
        data["markdown_coverage"] = {
            "markdown_events": self.markdown_events,
            "total_events": self.total_events,
            "coverage_ratio": ratio,
            "extractor_counts": counts,
        }
        return data


def _markdown_body(kind: str, content: dict, context: dict) -> bool:
    """A format label on a saved note, description or empty page is not body evidence."""
    if not isinstance(content, dict) or not isinstance(context, dict) or not isinstance(content.get("text"), str):
        return False
    if context.get("content_source") not in (
        None, "public_refetch", "dom", "native_document", "embedded_markdown", "alternate_markdown", "json_ld",
    ):
        return False
    fmt = str(content.get("format") or context.get("format") or "").strip().lower()
    extractor = context.get("extractor")
    if (fmt and fmt != "markdown") or extractor in ("meta_description", "plain_text"):
        return False
    # Legacy producers did not always set a format. Length alone tells us
    # nothing about the representation they saved.
    if not fmt and not (isinstance(extractor, str) and extractor in _MARKDOWN_EXTRACTORS):
        return False
    return bool(preview(kind, context, content)[1])


def summarize_browser_markdown_coverage(hub_db_path: Path | None) -> dict[str, Any]:
    """Inspect live page records only. A history receipt alone proves no body."""
    empty = dict(markdown_events=0, total_events=0, coverage_ratio=0.0, extractor_counts={})
    if hub_db_path is None or not _is_regular_non_symlink(hub_db_path):
        return empty
    total_events = markdown_events = 0
    extractor_counts: dict[str, int] = {}
    try:
        uri = hub_db_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as conn:
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA busy_timeout = 2000")
            rows = conn.execute(
                """SELECT kind, event_json FROM raw_events
                   WHERE deleted = 0 AND source = 'browser'
                   AND kind IN ('page_visit', 'page_read', 'page_pin')
                   AND (valid_until IS NULL OR valid_until > ?)""",
                (time.time_ns() // 1_000_000,),
            )
            for kind, raw in rows:
                total_events += 1
                try:
                    event = json.loads(raw)
                except (TypeError, ValueError, RecursionError):
                    continue
                if not isinstance(event, dict):
                    continue
                context = event.get("context", {})
                if _markdown_body(kind, event.get("content", {}), context):
                    markdown_events += 1
                    ext = str(context.get("extractor") or "").strip()
                    if ext:
                        extractor_counts[ext] = extractor_counts.get(ext, 0) + 1
    except sqlite3.Error:
        return empty
    return {
        "markdown_events": markdown_events,
        "total_events": total_events,
        "coverage_ratio": round(markdown_events / total_events, 4) if total_events else 0.0,
        "extractor_counts": dict(sorted(extractor_counts.items())),
    }


def enrich_public_page_visit(
    url: str,
    *,
    policy: dict[str, Any],
    timeout_s: float | None = None,
    opener: Any | None = None,
    dns_resolver: Any | None = None,
) -> dict[str, Any] | None:
    """Safely fetch and extract Markdown article body for a public HTTPS browser visit."""
    if policy.get("config_error") or "#" in url:
        # A fragment-based route cannot be reconstructed by a public HTTP GET.
        return None
    eff_timeout = _clamp_float(
        timeout_s if timeout_s is not None else policy.get("enrich_timeout_s"),
        default=6.0,
        low=1.0,
        high=15.0,
    )
    return fetch_public_article(
        url,
        blocked_domains=policy.get("blocked_domains") or [],
        local_only_domains=policy.get("local_only_domains") or [],
        sensitive_substrings=_SENSITIVE_DOMAIN_SUBSTRINGS,
        noise_hosts=_NOISE_HOSTS,
        noise_host_prefixes=_NOISE_HOST_PREFIXES,
        noise_path_markers=_NOISE_PATH_MARKERS,
        timeout_s=eff_timeout,
        same_origin_only=True,
        opener=opener,
        dns_resolver=dns_resolver,
    )


def attach_public_article(
    content: dict[str, Any], context: dict[str, Any], article: dict[str, Any] | None,
) -> bool:
    """Attach a later, public representation without rewriting the observed page title."""
    if not article or not isinstance(article.get("markdown"), str) or article.get("extractor") == "meta_description":
        return False
    # Check the prospective body before changing a title/URL receipt or
    # replacing an earlier article. A later fetch can hit a loading screen.
    candidate = {"title": content.get("title"), "text": article["markdown"]}
    if not preview("page_visit", {"content_source": "public_refetch"}, candidate)[1]:
        return False
    final_url = str(article.get("final_url") or content["url"])
    fmt = str(article.get("format") or "markdown")
    content.pop("body_blob_sha256", None)
    content.update(text=article["markdown"], format=fmt)
    for name in ("summary", "author", "site"):
        if article.get(name):
            content[name] = article[name]
        else:
            content.pop(name, None)
    context.update(
        body_enriched=True,
        content_source="public_refetch",
        content_observed_at_ms=article.get("content_observed_at_ms") or time.time_ns() // 1_000_000,
        content_redirected=final_url != content["url"],
        content_source_url=sanitize_http_url(final_url),
        truncated=bool(article.get("truncated")),
        format=fmt,
        extractor=article.get("extractor") or "html_body",
        word_count=int(article.get("word_count") or 0),
    )
    context.pop("markdown_source_url", None)
    if article.get("markdown_source_url"):
        context["markdown_source_url"] = sanitize_http_url(article["markdown_source_url"])
    return True


_SYNC_READ_CTX: ContextVar[tuple[int | float | None, dict[str, Any] | None]] = ContextVar(
    "raw_memory_browser_sync_read_ctx",
    default=(None, None),
)


def _scoped_id(source_id: str, namespace: str) -> str:
    if not namespace:
        return source_id
    daily = re.fullmatch(r"([0-9a-f]{24})(:v-?[0-9]+)", source_id)
    base, suffix = daily.groups() if daily else (source_id, "")
    return hashlib.sha256(f"{namespace}:{base}".encode()).hexdigest()[:24] + suffix


def _scope_events(events: list[RawEventIn], namespace: str) -> None:
    """Preserve historical IDs for the original profile, scope only collisions."""
    for ev in events:
        if namespace:
            ev.provenance.source_id = _scoped_id(ev.provenance.source_id, namespace)
        # Keep unredacted URLs transient, including in offline spool and plain text.
        normalized = ev.content.get("url_norm")
        if normalized:
            safe = sanitize_http_url(normalized)
            ev.content["url"] = ev.content["url_norm"] = ev.provenance.locator = safe
            for bag in (ev.content, ev.context):
                for key in ("title", "text", "summary", "folder", "search_query"):
                    value = bag.get(key)
                    if isinstance(value, str):
                        bag[key] = scrub_inline_urls(value.replace(normalized, safe))


def _bookmark_digest(*values: Any) -> str:
    encoded = json.dumps(values, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()[:24]


def _bookmark_proof(ctx: dict, title: str, tier: str, stamp: int) -> list[str]:
    return [
        ctx["page_ref"], _bookmark_digest(ctx["folder"]),
        _bookmark_digest(title, tier, stamp if ctx["time_source"] == "bookmark_date_added" else None),
    ]


def _bookmark_delta(
    src: BrowserProfileSource, events: list[RawEventIn], before: dict[str, Any] | None, mtime_ns: int,
    *, observed: int, resumed: bool, pending: set[str],
) -> tuple[list[RawEventIn], dict[str, list[str]]]:
    """Compare complete snapshots, never infer a user action from the baseline.

    Checkpoints keep references and fingerprints only. A removal references
    the original bookmark; it must not resurrect its archived text or URL.
    """
    after: dict[str, list[str]] = {}
    emitted: list[RawEventIn] = []
    for ev in events:
        key = ev.provenance.source_id
        ctx = ev.context
        after[key] = _bookmark_proof(ctx, ev.content["title"], ev.privacy.tier, ev.t_start)
        if before is None or after[key] != before.get(key):
            emitted.append(ev)
    if before is None:
        return emitted, after
    for key in sorted(before.keys() | after.keys()):
        old, new = before.get(key), after.get(key)
        if old == new or (resumed and key in pending and new is None):
            continue
        if old is None:
            change = "added"
        elif new is None:
            change = "removed"
        elif old[1] != new[1]:
            change = "moved"
        else:
            change = "edited"
        # A full snapshot after a pause only establishes present-day state.
        # Do not invent a move, removal or click in an unobserved interval.
        if resumed and old and new:
            continue
        page = (new or old)[0]
        if resumed:
            evidence = {"bookmark_state": "present" if new else "absent", "time_source": "snapshot_resume"}
        else:
            evidence = {"bookmark_change": change, "time_source": "snapshot_diff"}
        emitted.append(RawEventIn(
            source="browser", kind="bookmark_reconcile" if resumed else "bookmark_change",
            t_start=observed, t_end=observed,
            device_id=default_device_id(), actor="unknown",
            content={"title": "恢复同步时的书签状态" if resumed else "浏览器书签变化", "text": ""},
            context={
                "browser": src.browser, "engine": "chromium", "profile_ref": src.profile_ref,
                "page_ref": page, "capture_method": "history", "content_source": "metadata_only",
                "bookmark_ref": key, **evidence,
                "curation_tier": "raw",
            },
            provenance={
                "connector": f"read-for-agent/{src.browser}-bookmarks",
                "source_id": ("resume-" if resumed else "delta-") + _bookmark_digest(
                    src.profile_ref, key, mtime_ns, old, new,
                ),
            },
            privacy={"tier": "shareable", "device_bound": True, "locked": True},
        ))
    return emitted, after


class BrowserHistoryCollector:
    """Read for Agent local Chromium/Safari/Firefox collector implementing `Collector`."""

    name = "browser"
    source = "browser"

    def __init__(
        self,
        *,
        sources: list[BrowserProfileSource] | None = None,
        home: Path | None = None,
        since_days: float | None = None,
        min_dwell_ms: int | None = None,
        max_events_per_source: int = 2000,
        bookmark_import_limit: int | None = None,
        data_dir: Path | None = None,
        include_bookmarks: bool | None = None,
        include_searches: bool | None = None,
        read_only_config: bool = False,
    ):
        self._explicit_sources = sources
        self._home = home
        self._data_dir = data_dir
        self._config_path = default_browser_config_path(data_dir)
        self._read_only_config = read_only_config
        cfg = self._load_policy()
        self._min_dwell_override = min_dwell_ms
        self._include_bookmarks = include_bookmarks
        self._include_searches = include_searches
        self._explicit_window = since_days is not None
        self.since_days = 14.0 if since_days is None else since_days
        self.min_dwell_ms = max(0, min_dwell_ms if min_dwell_ms is not None else int(cfg["min_dwell_ms"]))
        self.max_events_per_source = max(1, max_events_per_source)
        # Only the background watcher pages old bookmark snapshots. An explicit
        # one-shot sync may finish the import, including a previous watch backlog.
        self.bookmark_import_limit = None if bookmark_import_limit is None else max(1, bookmark_import_limit)
        self.include_bookmarks = (
            bool(include_bookmarks) if include_bookmarks is not None else bool(cfg["sync_bookmarks"])
        )
        self.include_searches = (
            bool(include_searches) if include_searches is not None else bool(cfg["sync_search_queries"])
        )
        self._article_fetcher = enrich_public_page_visit

    def _enrich_page_visit_batch(
        self,
        events: list[RawEventIn],
        *,
        policy: dict[str, Any],
        remaining_budget: int,
        seen_urls: set[str],
        batch_deadline: float | None = None,
    ) -> int:
        if policy.get("config_error") or remaining_budget <= 0 or not policy.get("enrich_public_bodies"):
            return 0
        used = 0
        # Prioritize most recent visits on multi-day catch-up batches
        for ev in reversed(events):
            if used >= remaining_budget:
                break
            if batch_deadline is not None and time.monotonic() > batch_deadline:
                break
            if ev.kind != "page_visit":
                continue
            if ev.context.get("incognito") is True:
                continue
            tier = (ev.privacy or {}).get("tier") if isinstance(ev.privacy, dict) else getattr(ev.privacy, "tier", None)
            if tier != "shareable":
                continue
            if ev.context.get("curation_tier") == "low_signal":
                continue
            # Validate original raw URL first so http://, credentials, or ?token= params are NEVER stripped away!
            fetch_url = str(ev.content.get("url") or "").strip()
            if fetch_url in seen_urls or "#" in fetch_url or not fetch_url.lower().startswith("https://"):
                continue
            if self._load_policy() != policy:
                break
            seen_urls.add(fetch_url)
            used += 1
            try:
                article = self._article_fetcher(fetch_url, policy=policy)
            except Exception:
                continue
            attach_public_article(ev.content, ev.context, article)
        return used

    def _load_policy(self) -> dict[str, Any]:
        return load_browser_config(self._config_path, read_only=self._read_only_config)

    def _sources(self) -> list[BrowserProfileSource]:
        cfg = self._load_policy()
        sources = self._explicit_sources if self._explicit_sources is not None else discover_browser_sources(self._home)
        disabled = set(cfg.get("disabled_browsers") or [])
        profiles: dict[str, BrowserProfileSource] = {}
        for src in sources:
            if src.browser.casefold() not in disabled:
                profiles.setdefault(src.profile_ref, src)
        return list(profiles.values())

    def doctor(self) -> dict[str, Any]:
        srcs = self._sources()
        details: list[dict[str, Any]] = []
        readable = 0
        for src in srcs:
            ok = False
            err = None
            mtime_ms = 0
            try:
                with _open_regular_browser_readonly(src.db_path) as (fh, st):
                    mtime_ms = st.st_mtime_ns // 1_000_000
                    wal = Path(f"{src.db_path}-wal")
                    with suppress(OSError):
                        wst = os.lstat(wal)
                        if stat.S_ISREG(wst.st_mode) and wst.st_size > 0:
                            mtime_ms = max(mtime_ms, wst.st_mtime_ns // 1_000_000)
                    ok = fh.read(16) == b"SQLite format 3\x00"
                if ok:
                    readable += 1
                else:
                    err = "Invalid SQLite history header"
            except OSError as exc:
                err = str(exc)
            bookmarks_available = False
            if src.bookmarks_path:
                with suppress(OSError):
                    bookmarks_available = _bookmark_stat(src.bookmarks_path).st_size <= MAX_BROWSER_BOOKMARKS_BYTES
            details.append(
                {
                    "browser": src.browser,
                    "engine": src.engine,
                    "profile": src.profile,
                    "profile_ref": src.profile_ref,
                    "path": str(src.db_path),
                    "bookmarks_available": bookmarks_available,
                    "last_modified_ms": mtime_ms,
                    "readable": ok,
                    "error": err,
                }
            )
        details.sort(key=lambda d: (not d["readable"], -d["last_modified_ms"]))
        cfg = self._load_policy()
        hub_db = self._config_path.parent / "hub.sqlite3"
        coverage = summarize_browser_markdown_coverage(hub_db)
        return {
            "collector": self.name,
            "source": self.source,
            "available": readable > 0 and not cfg.get("config_error"),
            "readable_profiles": readable,
            "profiles": details,
            "config": cfg,
            "markdown_coverage": coverage,
            "markdown_events": coverage["markdown_events"],
            "total_events": coverage["total_events"],
            "extractor_counts": coverage["extractor_counts"],
        }

    def _read_chromium(
        self,
        src: BrowserProfileSource,
        since_ms: int,
        *,
        policy: dict[str, Any],
        since_raw: int | float | None = None,
        group_visits: bool = True,
        meta: dict[str, Any] | None = None,
        snapshot: sqlite3.Connection | None = None,
    ) -> tuple[list[RawEventIn], int, bool]:
        ctx_raw, ctx_meta = _SYNC_READ_CTX.get()
        if since_raw is None:
            since_raw = ctx_raw
        if meta is None:
            meta = ctx_meta
        since_us = (
            max(0, int(since_raw))
            if isinstance(since_raw, int) and not isinstance(since_raw, bool)
            else max(0, (since_ms + _CHROMIUM_EPOCH_OFFSET_MS) * 1000)
        )
        blocked_domains = list(policy.get("blocked_domains") or [])
        local_only_domains = list(policy.get("local_only_domains") or [])
        late: LateVisits | None = (meta or {}).get("late_visits")

        def _query(conn: sqlite3.Connection) -> tuple[list[sqlite3.Row], dict[int, str], bool]:
            visit_cols = {
                r[1] for r in conn.execute("PRAGMA table_info(visits)").fetchall()
            }
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            duration_expr = "COALESCE(v.visit_duration, 0)" if "visit_duration" in visit_cols else "0"
            origin_expr = "COALESCE(v.originator_cache_guid, '') != ''" if "originator_cache_guid" in visit_cols else "NULL"
            has_transition = "transition" in visit_cols
            trans_expr = "COALESCE(v.transition, 0) AS transition" if has_transition else "0 AS transition"
            # An optional search table can be absent or have a different
            # schema. It must never suppress the underlying navigation.
            annotation = "''"
            ann_join = ""
            group_by = ""
            if self.include_searches and "content_annotations" in tables:
                columns = conn.execute("PRAGMA table_info(content_annotations)").fetchall()
                if {"visit_id", "search_terms"} <= {col[1] for col in columns}:
                    annotation = "ca.search_terms"
                    ann_join = "LEFT JOIN content_annotations ca ON ca.visit_id = v.id"
                    id_type = next(col[2] for col in columns if col[1] == "visit_id")
                    if id_type != "INTEGER":
                        # Distinct text keys such as "1" and "1.0" can both
                        # equal a single integer visit. Resolve the join once
                        # on the native index instead of scanning annotations
                        # per visit. A cast would also accept malformed IDs.
                        ann_join = """LEFT JOIN (
                            SELECT matched.id AS visit_id, a.search_terms
                            FROM content_annotations a JOIN visits matched ON matched.id = a.visit_id
                        ) ca ON ca.visit_id = v.id"""
                    if id_type != "INTEGER" or [col[1] for col in columns if col[5]] != ["visit_id"]:
                        group_by = "GROUP BY v.id"

            fields = f"""
                SELECT v.id AS visit_id,
                       u.id AS url_id,
                       u.url AS url,
                       u.title AS title,
                       u.visit_count AS visit_count,
                       v.visit_time AS visit_time,
                       {duration_expr} AS visit_duration_us,
                       {origin_expr} AS synced_visit,
                       {trans_expr},
            """
            source = f"FROM visits v JOIN urls u ON u.id = v.url {ann_join}"
            # Never split a visit across pages or pick one of several
            # annotations. Late lookup independently rejects duplicate rows.
            term = f"CASE WHEN COUNT(*)=1 THEN {annotation} END" if group_by else annotation
            sql = f"""{fields} {term} AS ann_search_terms {source}
                WHERE v.visit_time > ? AND v.id > ?
                {group_by}
                ORDER BY v.id ASC
                LIMIT ?
            """
            # Fetch in a generous window so filtered bounces/subframes don't starve real visits
            fetch_limit = max(self.max_events_per_source * 4, 2000) + 1
            rows = _visit_rows(conn, src.engine, sql, since_us, fetch_limit, meta)
            has_more_rows = len(rows) > fetch_limit - 1
            if has_more_rows:
                rows = rows[:-1]
            if late and meta:
                if meta.get("reset"):
                    late.pending.clear()
                    late.annotations.clear()
                    late.retries.clear()
                    late.policy = None
                else:
                    select = f"{fields} {annotation} AS ann_search_terms {source}"
                    # Consume the previous bounded queue before new empty
                    # rows can evict retries already settled in this snapshot.
                    now_us = time.time_ns() // 1000 + _CHROMIUM_EPOCH_OFFSET_MS * 1000
                    rows = late.lookup(
                        conn, select, meta["last_visit_id"], rows, now_us,
                        unique_annotations=bool(ann_join and not group_by and has_transition
                                                and "originator_cache_guid" in visit_cols),
                    ) + rows
            kw_map: dict[int, str] = {}
            if (self.include_searches and "keyword_search_terms" in tables and rows
                    and {"url_id", "term"} <= {col[1] for col in conn.execute("PRAGMA table_info(keyword_search_terms)")}):
                url_ids = list({int(r["url_id"]) for r in rows})
                for idx in range(0, len(url_ids), 400):
                    chunk = url_ids[idx : idx + 400]
                    ph = ",".join("?" for _ in chunk)
                    for kr in conn.execute(
                        f"SELECT url_id, term FROM keyword_search_terms WHERE url_id IN ({ph})",
                        chunk,
                    ).fetchall():
                        term = kr["term"].strip() if isinstance(kr["term"], str) else ""
                        if term:
                            # Several providers may attach different terms to the
                            # same URL. A visit cannot disambiguate those rows.
                            uid = int(kr["url_id"])
                            if kw_map.setdefault(uid, term) != term:
                                kw_map[uid] = ""
            return rows, kw_map, has_more_rows

        rows, kw_map, has_more_rows = _snapshot_sqlite_run(src.db_path, _query, meta=meta, snapshot=snapshot)
        events: list[RawEventIn] = []
        max_ms = 0
        max_raw = since_us
        device_id = default_device_id()
        truncated = False

        # Do not coalesce distinct routes, intervening navigations, or synced and local visits.
        previous: RawEventIn | None = None

        for r in rows:
            if len(events) >= self.max_events_per_source:
                truncated = True
                break
            prev, previous = previous, None
            key = str(r["visit_id"])
            retry = late is not None and key in late.retries
            annotation_only = retry and late is not None and key in late.annotations
            if retry and late and meta:
                prev = None  # Never coalesce a delayed row with a later navigation.
                meta["retried"] = True
                if not isinstance(r["visit_time"], int) or r["visit_time"] <= since_us:
                    late.pending.pop(key, None)
                    late.annotations.pop(key, None)
                    continue
                at = _chromium_us_to_unix_ms(r["visit_time"])
                if annotation_only:
                    if not late.annotation_ready(r, at, has_keyword=r["url_id"] in kw_map):
                        continue
                elif not (expected := late.pending.pop(key, None)) or not late.matches(r, at, expected):
                    continue
            elif not _record_visit(meta, r, src.engine):
                continue
            raw_us = int(r["visit_time"])
            t_start = _chromium_us_to_unix_ms(raw_us)
            if t_start <= 0:
                continue
            max_ms = max(max_ms, t_start)
            max_raw = max(max_raw, raw_us)

            trans_core = int(r["transition"] or 0) & _CHROMIUM_TRANSITION_CORE_MASK
            if trans_core in _CHROMIUM_SUBFRAME_TRANSITIONS:
                continue

            url = str(r["url"] or "").strip()
            title = str(r["title"] or "").strip()
            if _is_noise_url(url, title, blocked_domains=blocked_domains, allow_search=True):
                continue
            dwell_ms = max(0, int(r["visit_duration_us"] or 0) // 1000)
            history = _history_context(src, r, url, dwell_ms=dwell_ms)
            if r["synced_visit"] is not None:
                history["synced_visit"] = bool(r["synced_visit"])
            visit_count = int(r["visit_count"] or 1)

            search = None
            if self.include_searches:
                search = _search_event(
                    src, url, history, t_start, local_only_domains=local_only_domains,
                    device_id=device_id, dwell_ms=dwell_ms,
                    keyword=kw_map.get(int(r["url_id"]), ""),
                    retry_aliases=meta.setdefault("retry_aliases", {}) if retry and meta else None,
                    annotation=r["ann_search_terms"].strip() if isinstance(r["ann_search_terms"], str) else "",
                )
                if search:
                    events.append(search)
            elif extract_search_query(url):
                continue

            if annotation_only:
                continue  # The page has already been delivered. Never edit or resend it.
            short = 0 < dwell_ms < self.min_dwell_ms and visit_count < 3
            if (late and not search and (not title or short)
                    and _privacy_for_url(url, local_only_domains=local_only_domains)["tier"] == "shareable"):
                late.remember(r, t_start)
            if _is_noise_url(url, title, blocked_domains=blocked_domains):
                continue
            # Filter sub-threshold bounce hops unless revisited repeatedly
            if short:
                if meta is not None and not retry:
                    meta["filtered_short"] = meta.get("filtered_short", 0) + 1
                continue

            url_norm = canonicalize_url(url)
            if (
                group_visits and prev is not None
                and prev.content["url"] == url
                and 0 <= t_start - prev.t_start <= 120_000
                and prev.context.get("synced_visit") == history.get("synced_visit")
                and len(prev.context.get("visits", ())) < 32
            ):
                visits = prev.context.setdefault("visits", [{
                    "visit_id": prev.context["visit_id"],
                    "t_start": prev.t_start,
                    "dwell_ms": prev.context["dwell_ms"],
                }])
                visits.append({"visit_id": history["visit_id"], "t_start": t_start, "dwell_ms": dwell_ms})
                if meta is not None:
                    meta["grouped_visits"] = meta.get("grouped_visits", 0) + 1
                merged_dwell = prev.context["dwell_ms"] + dwell_ms
                prev.context["dwell_ms"] = merged_dwell
                prev.context["duration_source"] = "visit_duration" if merged_dwell else "unknown"
                # The gap between two visits is not time spent viewing the page.
                if merged_dwell >= 30_000 and prev.context.get("curation_tier") != "low_signal":
                    prev.context["curation_tier"] = "auto_curated"
                previous = prev
                continue

            host = (urlparse(url_norm).hostname or "").casefold()
            base_att = min(1.0, round(0.35 + min(dwell_ms, 180_000) / 300_000 + min(visit_count, 5) * 0.05, 3))
            attention, curation_tier, is_low_sig = _page_visit_signal_meta(
                url_norm, base_attention=base_att, dwell_ms=dwell_ms
            )
            source_id = _chromium_page_id(src, r["visit_id"], url_norm)
            summary = f"{title} ({host})" + (f" · dwell {dwell_ms // 1000}s" if dwell_ms >= 1000 else "")
            ctx: dict[str, Any] = {
                **history,
                "dwell_ms": dwell_ms,
                "visit_count": visit_count,
                "curation_tier": curation_tier,
            }
            if is_low_sig:
                ctx["low_signal_reason"] = "feed_homepage"
            ev = RawEventIn(
                source="browser",
                kind="page_visit",
                t_start=t_start,
                t_end=t_start + max(0, min(dwell_ms, 3_600_000)),
                actor="self",
                device_id=device_id,
                attention=attention,
                content={
                    "title": title[:240],
                    "url": url,
                    "url_norm": url_norm,
                    "text": f"{title}\n{url_norm}",
                    "summary": summary,
                },
                context=ctx,
                provenance={
                    "connector": f"read-for-agent/{src.browser}",
                    "source_id": source_id,
                    "locator": url_norm,
                },
                privacy=_privacy_for_url(url, local_only_domains=local_only_domains),
            )
            if late and not retry and not search and r["url_id"] not in kw_map and ev.privacy.tier == "shareable":
                late.stage_page(r, t_start)
            previous = None if retry else ev
            events.append(ev)

        if meta is not None:
            meta["last_visit_raw"] = max_raw
        return events, max_ms, (truncated or has_more_rows)

    def _read_safari(
        self,
        src: BrowserProfileSource,
        since_ms: int,
        *,
        policy: dict[str, Any],
        since_raw: int | float | None = None,
        meta: dict[str, Any] | None = None,
        snapshot: sqlite3.Connection | None = None,
    ) -> tuple[list[RawEventIn], int, bool]:
        ctx_raw, ctx_meta = _SYNC_READ_CTX.get()
        if since_raw is None:
            since_raw = ctx_raw
        if meta is None:
            meta = ctx_meta
        since_mac_sec = (
            max(0.0, float(since_raw))
            if isinstance(since_raw, (int, float)) and not isinstance(since_raw, bool)
            else max(0.0, (since_ms / 1000.0) - _SAFARI_EPOCH_OFFSET_SEC)
        )
        blocked_domains = list(policy.get("blocked_domains") or [])
        local_only_domains = list(policy.get("local_only_domains") or [])
        sql = """
            SELECT v.id AS visit_id,
                   i.url AS url,
                   COALESCE(v.title, '') AS title,
                   i.visit_count AS visit_count,
                   v.visit_time AS visit_time
            FROM history_visits v
            JOIN history_items i ON i.id = v.history_item
            WHERE v.visit_time > ? AND v.id > ?
            ORDER BY v.id ASC
            LIMIT ?
        """
        fetch_limit = self.max_events_per_source * 3 + 1
        rows = _snapshot_sqlite_run(
            src.db_path, lambda conn: _visit_rows(conn, src.engine, sql, since_mac_sec, fetch_limit, meta),
            meta=meta, snapshot=snapshot,
        )
        has_more_rows = len(rows) > fetch_limit - 1
        if has_more_rows:
            rows = rows[:-1]

        events: list[RawEventIn] = []
        max_ms = 0
        max_raw = since_mac_sec
        device_id = default_device_id()
        truncated = False

        for r in rows:
            if len(events) >= self.max_events_per_source:
                truncated = True
                break
            if not _record_visit(meta, r, src.engine):
                continue
            raw_sec = float(r["visit_time"] or 0.0)
            t_start = _safari_sec_to_unix_ms(raw_sec)
            if t_start <= 0:
                continue
            max_ms = max(max_ms, t_start)
            max_raw = max(max_raw, raw_sec)
            url = str(r["url"] or "").strip()
            title = str(r["title"] or "").strip()
            visit_count = int(r["visit_count"] or 1)
            if _is_noise_url(url, title, blocked_domains=blocked_domains, allow_search=True):
                continue
            history = _history_context(src, r, url)
            if self.include_searches:
                search = _search_event(
                    src, url, history, t_start,
                    local_only_domains=local_only_domains, device_id=device_id,
                )
                if search:
                    events.append(search)
            elif extract_search_query(url):
                continue
            if _is_noise_url(url, title, blocked_domains=blocked_domains):
                continue

            url_norm = canonicalize_url(url)
            host = (urlparse(url_norm).hostname or "").casefold()
            base_att = min(1.0, round(0.4 + min(visit_count, 5) * 0.06, 3))
            attention, curation_tier, is_low_sig = _page_visit_signal_meta(
                url_norm, base_attention=base_att
            )
            source_id = hashlib.sha256(
                f"safari:{r['visit_id']}:{url_norm}".encode()
            ).hexdigest()[:24]
            ctx: dict[str, Any] = {
                **history,
                "visit_count": visit_count,
                "curation_tier": curation_tier,
            }
            if is_low_sig:
                ctx["low_signal_reason"] = "feed_homepage"
            events.append(
                RawEventIn(
                    source="browser",
                    kind="page_visit",
                    t_start=t_start,
                    t_end=t_start,
                    actor="self",
                    device_id=device_id,
                    attention=attention,
                    content={
                        "title": title[:240],
                        "url": url,
                        "url_norm": url_norm,
                        "text": f"{title}\n{url_norm}",
                        "summary": f"{title} ({host})",
                    },
                    context=ctx,
                    provenance={
                        "connector": "read-for-agent/safari",
                        "source_id": source_id,
                        "locator": url_norm,
                    },
                    privacy=_privacy_for_url(url, local_only_domains=local_only_domains),
                )
            )

        if meta is not None:
            meta["last_visit_raw"] = max_raw
        return events, max_ms, (truncated or has_more_rows)

    def _read_firefox(
        self,
        src: BrowserProfileSource,
        since_ms: int,
        *,
        policy: dict[str, Any],
        since_raw: int | float | None = None,
        meta: dict[str, Any] | None = None,
        snapshot: sqlite3.Connection | None = None,
    ) -> tuple[list[RawEventIn], int, bool]:
        ctx_raw, ctx_meta = _SYNC_READ_CTX.get()
        if since_raw is None:
            since_raw = ctx_raw
        if meta is None:
            meta = ctx_meta
        since_us = (
            max(0, int(since_raw))
            if isinstance(since_raw, int) and not isinstance(since_raw, bool)
            else max(0, since_ms * 1000)
        )
        blocked_domains = list(policy.get("blocked_domains") or [])
        local_only_domains = list(policy.get("local_only_domains") or [])
        sql = """
            SELECT v.id AS visit_id,
                   p.url AS url,
                   COALESCE(p.title, '') AS title,
                   COALESCE(p.visit_count, 1) AS visit_count,
                   v.visit_date AS visit_time
            FROM moz_historyvisits v
            JOIN moz_places p ON p.id = v.place_id
            WHERE v.visit_date > ? AND v.id > ?
            ORDER BY v.id ASC
            LIMIT ?
        """
        fetch_limit = self.max_events_per_source * 3 + 1
        rows = _snapshot_sqlite_run(
            src.db_path, lambda conn: _visit_rows(conn, src.engine, sql, since_us, fetch_limit, meta),
            meta=meta, snapshot=snapshot,
        )
        has_more_rows = len(rows) > fetch_limit - 1
        if has_more_rows:
            rows = rows[:-1]

        events: list[RawEventIn] = []
        max_ms = 0
        max_raw = since_us
        device_id = default_device_id()
        truncated = False

        for r in rows:
            if len(events) >= self.max_events_per_source:
                truncated = True
                break
            if not _record_visit(meta, r, src.engine):
                continue
            raw_us = int(r["visit_time"] or 0)
            t_start = _firefox_us_to_unix_ms(raw_us)
            if t_start <= 0:
                continue
            max_ms = max(max_ms, t_start)
            max_raw = max(max_raw, raw_us)
            url = str(r["url"] or "").strip()
            title = str(r["title"] or "").strip()
            visit_count = int(r["visit_count"] or 1)
            if _is_noise_url(url, title, blocked_domains=blocked_domains, allow_search=True):
                continue
            history = _history_context(src, r, url)
            if self.include_searches:
                search = _search_event(
                    src, url, history, t_start,
                    local_only_domains=local_only_domains, device_id=device_id,
                )
                if search:
                    events.append(search)
            elif extract_search_query(url):
                continue
            if _is_noise_url(url, title, blocked_domains=blocked_domains):
                continue

            url_norm = canonicalize_url(url)
            host = (urlparse(url_norm).hostname or "").casefold()
            base_att = min(1.0, round(0.4 + min(visit_count, 5) * 0.06, 3))
            attention, curation_tier, is_low_sig = _page_visit_signal_meta(
                url_norm, base_attention=base_att
            )
            source_id = hashlib.sha256(
                f"{src.browser}:{src.profile}:{r['visit_id']}:{url_norm}".encode()
            ).hexdigest()[:24]
            ctx: dict[str, Any] = {
                **history,
                "visit_count": visit_count,
                "curation_tier": curation_tier,
            }
            if is_low_sig:
                ctx["low_signal_reason"] = "feed_homepage"
            events.append(
                RawEventIn(
                    source="browser",
                    kind="page_visit",
                    t_start=t_start,
                    t_end=t_start,
                    actor="self",
                    device_id=device_id,
                    attention=attention,
                    content={
                        "title": title[:240],
                        "url": url,
                        "url_norm": url_norm,
                        "text": f"{title}\n{url_norm}",
                        "summary": f"{title} ({host})",
                    },
                    context=ctx,
                    provenance={
                        "connector": f"read-for-agent/{src.browser}",
                        "source_id": source_id,
                        "locator": url_norm,
                    },
                    privacy=_privacy_for_url(url, local_only_domains=local_only_domains),
                )
            )

        if meta is not None:
            meta["last_visit_raw"] = max_raw
        return events, max_ms, (truncated or has_more_rows)

    def _sync_bookmarks(
        self,
        src: BrowserProfileSource,
        sink: HubSink,
        checkpoints: CheckpointBackend,
        report: SyncReport,
        *,
        policy: dict[str, Any],
        namespace: str,
        profile: dict[str, Any],
    ) -> None:
        if not src.bookmarks_path:
            return
        bm_key = f"browser_bookmarks:{src.browser}:{src.profile}:{src.bookmarks_path}"
        cp = checkpoints.get(self.name, bm_key)
        if not self.include_bookmarks:
            prior = (cp or {}).get("cursor") or {}
            if prior.get("state") is not None and not prior.get("paused"):
                # Hashes only. Retain scope and roots to reject partial or policy-filtered baselines.
                checkpoints.put(self.name, bm_key, cursor={**prior, "paused": True})
            return
        try:
            bst = _bookmark_stat(src.bookmarks_path)
        except FileNotFoundError:
            return
        except OSError as exc:
            report.skipped_errors += 1
            report.errors.append(f"{src.browser}:{src.profile}:bookmarks: {type(exc).__name__}")
            return
        cursor = (cp or {}).get("cursor") or {}
        signature = _bookmark_digest(policy.get("blocked_domains"), policy.get("local_only_domains"),
                                     namespace, src.profile_ref)
        state = cursor.get("state") if cursor.get("scope") == signature else None
        pending = cursor.get("pending", [])
        if (not isinstance(state, dict) or len(state) != cursor.get("bookmarks")
                or not isinstance(pending, list)
                or not all(isinstance(k, str) and k in state for k in pending)):
            state = None
        budget = self.bookmark_import_limit
        if budget is not None:
            budget = max(0, budget - sum(p.get("bookmarks_imported", 0) for p in report.profiles))
        requested = None
        if (
            state is not None and cp and not cursor.get("paused")
            and cp.get("inode") == bst.st_ino
            and cp.get("file_size") == bst.st_size
            and cp.get("mtime_ns") == bst.st_mtime_ns
            and cursor.get("ctime_ns", bst.st_ctime_ns) == bst.st_ctime_ns
        ):
            if not pending:
                return
            if budget == 0:
                profile["bookmarks_pending"] = len(pending)
                if profile["status"] in {"caught_up", "unchanged"}:
                    profile["status"] = "backlog"
                return
            # The source generation is unchanged. Only build events for this page.
            requested = set(pending[:budget])
        root_names: set[str] = set()
        try:
            bm_events = _parse_chromium_bookmarks(
                src.bookmarks_path,
                root_names=root_names,
                namespace=namespace,
                requested=requested,
                browser=src.browser,
                profile=src.profile,
                profile_ref=src.profile_ref,
                device_id=default_device_id(),
                blocked_domains=list(policy.get("blocked_domains") or []),
                local_only_domains=list(policy.get("local_only_domains") or []),
            )
            latest = _bookmark_stat(src.bookmarks_path)
            if _bookmark_signature(bst) != _bookmark_signature(latest):
                raise ValueError("Bookmark file changed while reading")
        except (OSError, ValueError, RecursionError, TypeError) as exc:
            report.skipped_errors += 1
            report.errors.append(f"{src.browser}:{src.profile}:bookmarks: {type(exc).__name__}")
            return
        # A detached account or partial root set is not a batch of removals.
        # Use the new snapshot as a baseline when its scope changes.
        roots_digest = _bookmark_digest(sorted(root_names))
        if cursor.get("roots") != roots_digest:
            state = None
        if state is not None and not all(
            re.fullmatch(r"[a-f0-9]{24}", k) and isinstance(v, list) and len(v) == 3
            and all(isinstance(d, str) and re.fullmatch(r"(?:hist-)?[a-f0-9]{24}", d) for d in v)
            for k, v in state.items()
        ):
            state = None
        last = cursor.get("observed_ms")
        observed = int(time.time() * 1000)
        if type(last) is int and 0 < last <= observed + 60_000:
            observed = max(observed, last + 1)
        _scope_events(bm_events, namespace)
        snapshots = bm_events
        if requested is not None:
            # A partial page must never be compared as a complete snapshot.
            if state is None or {row.provenance.source_id for row in snapshots} != requested:
                report.skipped_errors += 1
                report.errors.append("Bookmark source no longer matches its import checkpoint")
                return
            bm_events, after = [], state
        else:
            bm_events, after = _bookmark_delta(
                src, snapshots, state, bst.st_mtime_ns, observed=observed,
                resumed=bool(cursor.get("paused")), pending=set(pending) if state else set(),
            )
        # Track the complete source separately from what has already reached the
        # Hub. Changes go first. Re-read pending snapshots from the current file,
        # never from stale plaintext or a positional offset in a reordered tree.
        if state is None:
            pending = list(after)
            bm_events = []
        elif pending:
            pending = [k for k in pending if k in after and after[k] == state[k]]
        if pending:
            by_id = {item.provenance.source_id: item for item in snapshots}
            count = len(pending) if budget is None else min(budget, len(pending))
            bm_events.extend(by_id[k] for k in pending[:count])
            pending = pending[count:]
            profile["bookmarks_imported"] = count
            profile["bookmarks_pending"] = len(pending)
            if pending and profile["status"] in {"caught_up", "unchanged"}:
                profile["status"] = "backlog"
        if bm_events:
            for offset in range(0, len(bm_events), self.max_events_per_source):
                if self._load_policy() != policy:
                    report.skipped_errors += 1
                    report.errors.append("Browser policy changed during bookmark sync. Retry required.")
                    return
                batch = bm_events[offset:offset + self.max_events_per_source]
                res = sink.emit_batch(self.name, batch)
                if not report.complete(res, len(batch)):
                    report.status = "degraded"
                    report.skipped_errors += 1
                    report.errors.append("Incomplete bookmark delivery receipt. Retry required.")
                    return
                report.events_emitted += len(batch)
                profile["events_emitted"] += len(batch)
                report.add_receipt(res)
        checkpoints.put(
            self.name,
            bm_key,
            inode=bst.st_ino,
            file_size=bst.st_size,
            mtime_ns=bst.st_mtime_ns,
            cursor={"bookmarks": len(after), "scope": signature, "roots": roots_digest,
                    "state": after, "pending": pending, "observed_ms": observed, "ctime_ns": bst.st_ctime_ns},
        )

    def sync(self, sink: HubSink, checkpoints: CheckpointBackend) -> BrowserSyncReport:
        report = BrowserSyncReport(collector=self.name, source=self.source)
        default_since_ms = int((time.time() - self.since_days * 86_400.0) * 1000)
        latest_watermark_ms = 0
        policy = self._load_policy()
        if policy.get("config_error"):
            report.status = "degraded"
            report.message = "Browser policy is unreadable or invalid. Collection paused."
            return report
        # Long-lived services must honor a user's latest opt-out without a restart.
        self.include_bookmarks = self._include_bookmarks is not False and policy["sync_bookmarks"]
        self.include_searches = self._include_searches is not False and policy["sync_search_queries"]
        if self._min_dwell_override is None:
            self.min_dwell_ms = policy["min_dwell_ms"]
        config_sig = hashlib.sha1(
            json.dumps(policy, sort_keys=True).encode("utf-8")
        ).hexdigest()[:12]

        permission_skipped: list[str] = []
        readable_sources = 0
        enrich_budget = int(policy.get("max_enrich_per_sync", 15)) if policy.get("enrich_public_bodies") else 0
        batch_timeout_s = _clamp_float(policy.get("enrich_batch_timeout_s"), default=25.0, low=3.0, high=60.0)
        enrich_deadline = time.monotonic() + batch_timeout_s
        enriched_urls: set[str] = set()

        sources = self._sources()
        for src in sources:
            profile = {
                "browser": src.browser,
                "engine": src.engine,
                "profile_ref": src.profile_ref,
                "status": "unreadable",
                "rows_scanned": 0,
                "events_emitted": 0,
            }
            report.profiles.append(profile)
            report.sources_scanned += 1
            try:
                sig = _db_freshness_signature(src.db_path)
            except OSError as exc:
                if _is_permission_error(exc):
                    profile["status"] = "permission_denied"
                    permission_skipped.append(f"{src.browser}:{src.profile}: {exc}")
                else:
                    report.skipped_errors += 1
                    report.errors.append(f"{src.browser}:{src.profile}: {exc}")
                continue

            cp = checkpoints.get(self.name, src.source_key)
            cursor = (cp or {}).get("cursor") or {}
            # A display name alone is not unique across profile roots. Assign
            # its old ID sequence once, preferring a pre-existing checkpoint.
            label = f"{src.browser}:{src.profile}" if src.engine != "safari" else "safari"
            owner_key = f"browser_profile_owner:{label}"
            owner = (checkpoints.get(self.name, owner_key) or {}).get("cursor", {}).get("profile_ref")
            if not owner:
                peers = [
                    other for other in sources if other.browser == src.browser
                    and (other.profile == src.profile or src.engine == "safari")
                ]
                owner = next(
                    (other.profile_ref for other in peers if checkpoints.get(self.name, other.source_key)),
                    src.profile_ref,
                )
                checkpoints.put(self.name, owner_key, cursor={"profile_ref": owner})
            namespace = "" if src.profile_ref == owner else src.profile_ref
            if cp and cp.get("inode") and sig and cp["inode"] != sig["inode"]:
                profile["database_replaced"] = True
            observed_ms = int(cursor.get("observed_ms") or 0)
            has_backlog = bool(cursor.get("has_more"))
            unchanged = (
                sig is not None
                and cp is not None
                and not has_backlog
                and cp.get("inode") == sig["inode"]
                and cp.get("file_size") == sig["file_size"]
                and cp.get("mtime_ns") == sig["mtime_ns"]
                and int(cursor.get("wal_ino") or 0) == sig["wal_ino"]
                and int(cursor.get("wal_size") or 0) == sig["wal_size"]
                and int(cursor.get("wal_mtime_ns") or 0) == sig["wal_mtime_ns"]
                and str(cursor.get("config_sig") or config_sig) == config_sig
            )
            if unchanged:
                report.sources_unchanged += 1
                readable_sources += 1
                profile["status"] = "unchanged"
                latest_watermark_ms = max(latest_watermark_ms, observed_ms)
                self._sync_bookmarks(src, sink, checkpoints, report, policy=policy, namespace=namespace, profile=profile)
                continue

            since_ms = int(cursor.get("last_visit_ms") or default_since_ms)
            raw_cursor = cursor.get("last_visit_raw")
            orig_raw: int | float | None = (
                raw_cursor
                if isinstance(raw_cursor, (int, float)) and not isinstance(raw_cursor, bool)
                else None
            )
            # Time is a lower bound only. Native visit IDs provide stable pagination
            # when many visits share a timestamp or arrive out of chronological order.
            # Legacy checkpoints without an id retain their exact raw time boundary.
            after_id = int(cursor.get("last_visit_id") or 0)
            anchor_raw = cursor.get("anchor_raw")
            generation = cursor.get("generation", "")
            # JSON checkpoint keys are sorted lexically. Restore ID order
            # before evicting positions from the middle of the window.
            saved = cursor.get("positions") or {}
            positions = {key: saved[key] for key in sorted(saved, key=int)}
            floor_ms = default_since_ms if after_id else since_ms
            floor_raw = None if after_id else orig_raw
            if has_backlog:
                floor_ms = int(cursor.get("floor_ms") or floor_ms)
                floor_raw = cursor.get("floor_raw", floor_raw)
            elif after_id and not self._explicit_window:
                # A watcher can sleep longer than its initial lookback. The
                # ID cursor also distinguishes tied timestamps on resumption.
                floor_ms = min(floor_ms, since_ms - 1)
            if self._explicit_window and floor_ms < default_since_ms:
                floor_ms, floor_raw = default_since_ms, None
            # Drain up to 4 pages in one sync pass so large histories catch up cleanly
            pages_run = 0
            has_more = True
            cur_since = since_ms
            cur_raw = orig_raw
            profile_failed = False
            late = None
            if (src.engine == "chromium" and sig and not profile.get("database_replaced")
                    and not policy.get("enrich_public_bodies")):
                late = LateVisits.local(
                    sink, checkpoints, self._config_path, cursor.get("pending_visits"),
                    src.profile_ref, sig["inode"], namespace, generation, policy,
                    self.include_searches, self.min_dwell_ms, self.since_days,
                    annotations=cursor.get("pending_annotations"),
                )

            while has_more and pages_run < 4:
                pages_run += 1
                page_meta: dict[str, Any] = {
                    "last_visit_id": after_id,
                    "anchor_raw": anchor_raw,
                    "positions": positions,
                    "last_visit_raw": cur_raw,
                    "late_visits": late,
                }
                ctx_tok = _SYNC_READ_CTX.set((floor_raw, page_meta))
                try:
                    if src.engine == "chromium":
                        events, max_ms, has_more = self._read_chromium(
                            src, floor_ms, policy=policy
                        )
                    elif src.engine == "firefox":
                        events, max_ms, has_more = self._read_firefox(
                            src, floor_ms, policy=policy
                        )
                    else:
                        events, max_ms, has_more = self._read_safari(
                            src, floor_ms, policy=policy
                        )
                except (OSError, sqlite3.Error, ValueError, OverflowError) as exc:
                    # e.g. macOS Full Disk Access not granted for Safari/History.db, or low disk / oversized DB
                    if _is_permission_error(exc):
                        profile["status"] = "permission_denied"
                        permission_skipped.append(f"{src.browser}:{src.profile}: {exc}")
                    else:
                        if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                            profile["status"] = "skipped_low_disk"
                        elif isinstance(exc, OSError) and exc.errno == errno.EFBIG:
                            profile["status"] = "skipped_oversized_db"
                        else:
                            profile["status"] = "query_failed"
                        report.skipped_errors += 1
                        report.errors.append(f"{src.browser}:{src.profile}: {exc}")
                    profile_failed = True
                    break
                finally:
                    _SYNC_READ_CTX.reset(ctx_tok)

                if page_meta.get("reset"):
                    generation = page_meta["reset"]
                    profile["visit_ids_reused"] = True
                    after_id = 0
                    floor_raw = page_meta.get("legacy_floor_raw", floor_raw)
                    if not page_meta.get("preserve_high"):
                        cur_since, cur_raw = floor_ms, floor_raw
                observed_ms = max(observed_ms, max_ms)
                anchor_raw = page_meta.get("anchor_raw")
                positions = page_meta["positions"]
                profile["rows_scanned"] += page_meta.get("rows_scanned", 0)
                for key in ("filtered_short", "grouped_visits"):
                    profile[key] = profile.get(key, 0) + page_meta.get(key, 0)
                if page_meta.get("invalid_times"):
                    profile["invalid_times"] = profile.get("invalid_times", 0) + page_meta["invalid_times"]
                if page_meta.get("wal_copy_failed"):
                    # The main file may predate a privacy deletion in the WAL.
                    # Do not emit its stale rows or advance this profile.
                    profile["status"] = "wal_unreadable"
                    profile_failed = True
                    break

                if events:
                    if enrich_budget > 0:
                        spent = self._enrich_page_visit_batch(
                            events,
                            policy=policy,
                            remaining_budget=enrich_budget,
                            seen_urls=enriched_urls,
                            batch_deadline=enrich_deadline,
                        )
                        enrich_budget = max(0, enrich_budget - spent)
                    if self._load_policy() != policy:
                        profile["status"] = "policy_changed"
                        profile_failed = True
                        report.skipped_errors += 1
                        report.errors.append("Browser policy changed during sync. Retry required.")
                        break
                    _scope_events(events, namespace + generation)
                    if late and (late.retries or late.new_pages):
                        aliases = {
                            _scoped_id(sid, namespace + generation): _scoped_id(old, namespace + generation)
                            for sid, old in page_meta.get("retry_aliases", {}).items()
                        }
                        res = late.emit(sink, self.name, events, aliases)
                    else:
                        res = sink.emit_batch(self.name, events)
                    if not report.complete(res, len(events)):
                        report.status = "degraded"
                        profile["status"] = "incomplete_receipt"
                        report.skipped_errors += 1
                        report.errors.append("Incomplete browser delivery receipt. Retry required.")
                        profile_failed = True
                        break
                    for ev in events:
                        if ev.kind in {"page_visit", "page_read", "page_pin"}:
                            report.total_events += 1
                            if _markdown_body(ev.kind, ev.content, ev.context):
                                report.markdown_events += 1
                                ext = str(ev.context.get("extractor") or "").strip()
                                if ext:
                                    report.extractor_counts[ext] = report.extractor_counts.get(ext, 0) + 1
                    report.events_emitted += len(events)
                    profile["events_emitted"] += len(events)
                    report.add_receipt(res)

                new_raw = page_meta.get("last_visit_raw")
                raw_advanced = (
                    isinstance(new_raw, (int, float))
                    and not isinstance(new_raw, bool)
                    and (cur_raw is None or new_raw > cur_raw)
                )
                next_id = int(page_meta["last_visit_id"])
                if next_id <= after_id and max_ms <= cur_since and not raw_advanced and not page_meta.get("retried"):
                    has_more = False
                after_id = next_id
                cur_since = max(cur_since, max_ms)
                if raw_advanced:
                    cur_raw = new_raw

                # Commit each acknowledged page so a later failed page cannot
                # discard the generation assigned when native visit IDs rewound.
                signature = sig or {}
                cursor_payload: dict[str, Any] = {
                    "observed_ms": observed_ms,
                    "last_visit_ms": cur_since,
                    "last_visit_id": after_id,
                    "anchor_raw": anchor_raw,
                    "generation": generation,
                    "positions": positions,
                    "wal_ino": signature.get("wal_ino", -1),
                    "wal_size": signature.get("wal_size", -1),
                    "wal_mtime_ns": signature.get("wal_mtime_ns", -1),
                    "has_more": has_more,
                    "config_sig": config_sig,
                }
                if has_more:
                    cursor_payload.update(floor_ms=floor_ms, floor_raw=floor_raw)
                if late and late.pending:
                    cursor_payload["pending_visits"] = late.pending
                if late and (annotations := late.bounded_annotations()):
                    cursor_payload["pending_annotations"] = annotations
                if cur_raw is not None:
                    cursor_payload["last_visit_raw"] = cur_raw
                if sig is not None or cursor_payload != cursor:
                    checkpoints.put(
                        self.name, src.source_key,
                        inode=signature.get("inode", 0),
                        file_size=signature.get("file_size", 0),
                        mtime_ns=signature.get("mtime_ns", 0),
                        cursor=cursor_payload,
                    )

            if profile_failed:
                continue

            readable_sources += 1
            latest_watermark_ms = max(latest_watermark_ms, observed_ms)
            profile["status"] = "backlog" if has_more else "caught_up"
            if sig is None:
                profile["status"] = "wal_unreadable"
            self._sync_bookmarks(src, sink, checkpoints, report, policy=policy, namespace=namespace, profile=profile)

        if permission_skipped and readable_sources == 0:
            report.skipped_errors += len(permission_skipped)
            report.errors.extend(permission_skipped)

        if latest_watermark_ms > 0:
            report.watermark = str(latest_watermark_ms)
        if report.sources_scanned == 0:
            report.status = "unconfigured"
            report.message = "No Chromium, Safari, or Firefox History DB found"
        elif (
            report.skipped_errors > 0
            and report.created == 0
            and report.existing == 0
            and report.sources_unchanged == 0
        ):
            report.status = "degraded"
            report.message = "; ".join(report.errors[:3])
        return report
