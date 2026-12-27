"""AI-First high-density, privacy-scrubbed JSONL diagnostics logger for Raw Memory.

Design goals:
- Optimized for AI agents and automated 15-minute patrol loops: compact single-line JSONL
  with dense forensic context (timestamp, version, component, event, severity, normalized
  route/signature, latency, top repo stack frames, repeat counts).
- Privacy-by-construction: every string is scrubbed before hitting disk (home paths, OS
  usernames, emails, tokens/Bearer secrets, non-loopback IPs, query/body content excluded).
- Self-bounding & resilient: atomic size rotation (default 2 MiB -> `.1` backup), mode `0o600`,
  thread-safe writes, fail-silent on I/O errors so diagnostics never crash user workflows.
- Deduplication / cooldown support so persistent environment errors (e.g. missing macOS
  Full Disk Access on a browser DB) emit full details once and roll up repeat counts instead
  of spamming megabytes of blind heartbeat lines.
"""

from __future__ import annotations

import contextlib
import errno
import getpass
import hashlib
import importlib.metadata
import json
import os
import re
import stat
import threading
import time
import traceback
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .atomic_io import read_json_dict_safe

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

DEFAULT_LOG_FILENAME = "ai_diagnostics.jsonl"
DIAGNOSTICS_CONFIG_FILENAME = "diagnostics_config.json"
TELEMETRY_COUNTERS_FILENAME = "telemetry_daily_counters.json"
DEFAULT_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB active file + 1 rotated backup
DEFAULT_MAX_READ_TAIL_BYTES = 512 * 1024  # 512 KiB bounded tail read window
DEFAULT_MAX_CRASH_REPORT_BYTES = 512 * 1024  # 512 KiB pre-decode cap for macOS .ips reports


def _write_all_fd(fd: int, data: bytes) -> None:
    view = memoryview(data)
    total = 0
    while total < len(view):
        written = os.write(fd, view[total:])
        if written <= 0:
            raise OSError(errno.EIO, "Short write on diagnostics log")
        total += written

_MCP_COUNTER_LOCK = threading.Lock()


def record_mcp_daily_counter(data_dir: Path, metric: str) -> None:
    """Increment a daily anonymous MCP integer counter (zero query/content recorded). Never raises."""
    if metric not in {"mcp_recalls", "mcp_remembers"}:
        return
    try:
        from .atomic_io import atomic_write_json, exclusive_file_lock

        root = Path(data_dir).expanduser()
        path = root / TELEMETRY_COUNTERS_FILENAME
        lock_path = root / ".telemetry_daily_counters.lock"
        today = datetime.now(UTC).strftime("%Y-%m-%d")
        with _MCP_COUNTER_LOCK, exclusive_file_lock(lock_path):
            cur, corrupt = read_json_dict_safe(path)
            if corrupt or not isinstance(cur, dict) or cur.get("day") != today:
                data: dict[str, Any] = {"day": today, "mcp_recalls": 0, "mcp_remembers": 0}
            else:
                data = {
                    "day": today,
                    "mcp_recalls": int(cur.get("mcp_recalls") or 0),
                    "mcp_remembers": int(cur.get("mcp_remembers") or 0),
                }
            data[metric] = int(data.get(metric) or 0) + 1
            atomic_write_json(path, data, mode=0o600)
    except Exception:
        return


def read_mcp_daily_counters(data_dir: Path, *, day: str | None = None) -> dict[str, int]:
    """Return today's anonymous MCP integer counters (zero on missing/corrupt/stale day)."""
    target_day = day or datetime.now(UTC).strftime("%Y-%m-%d")
    path = Path(data_dir).expanduser() / TELEMETRY_COUNTERS_FILENAME
    cur, corrupt = read_json_dict_safe(path)
    if corrupt or not isinstance(cur, dict) or cur.get("day") != target_day:
        return {"mcp_recalls": 0, "mcp_remembers": 0}
    return {
        "mcp_recalls": max(0, int(cur.get("mcp_recalls") or 0)),
        "mcp_remembers": max(0, int(cur.get("mcp_remembers") or 0)),
    }

_SECRET_KEY_RE = re.compile(
    r"(?:password|passphrase|secret|token|api[_-]?key|auth|cookie|cvv|card[_-]?num|id[_-]?num|private[_-]?key)",
    re.IGNORECASE,
)

_PACKAGE_VERSION_CACHE: str | None = None

_USERS_PATH_RE = re.compile(r"/Users/[^/\s\"':,;)\]]+")
_HOME_PATH_RE = re.compile(r"/home/[^/\s\"':,;)\]]+")
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\Users\\[^\\\s\"':,;)\]]+")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:"
    r"(?:sk|pk|rk|ak)[-_][A-Za-z0-9_-]{12,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|(?:ghp|gho|ghu|ghs|ghr|github_pat|xox[baprs]-|AIza|lin_api|sbp_|sb_secret_|gsk_|hf_|pplx-|xai-)[A-Za-z0-9_-]{10,}"
    r"|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r")(?![A-Za-z0-9_-])"
)
_BEARER_RE = re.compile(r"(authorization\s*[:=]\s*bearer\s+)[^\s\"']+", re.IGNORECASE)
_BARE_BEARER_RE = re.compile(
    r"(\bbearer\s+)(?!(?:token|auth|header)\b)[A-Za-z0-9._~+/=-]{10,}",
    re.IGNORECASE,
)
_KV_SECRET_RE = re.compile(
    r"((?:"
    r"[\"']?\b(?:password|passphrase|passcode|secret|api[_-]?key|x[_-]?api[_-]?key|access[_-]?token|refresh[_-]?token|grant[_-]?token|extension[_-]?token|auth[_-]?token|private[_-]?key|master[_-]?key|cvv|card[_-]?num(?:ber)?|cookie)\b[\"']?\s*[:=]\s*"
    r"|[\"']\btoken\b[\"']\s*[:=]\s*"
    r"|\btoken\s*=\s*"
    r"))(?!<REDACTED(?:_TOKEN)?>)(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s\"',;&}\]]+)",
    re.IGNORECASE,
)

BUILTIN_SAFE_CONNECTOR_NAMES = frozenset({
    "ai_chat",
    "browser",
    "clipboard",
    "clipcontext",
    "window",
    "audio",
    "voice",
    "calendar",
    "obsidian",
    "github",
    "notes",
    "connector",
    "manual",
    "focus",
    "local",
    "native",
    "workbench",
    "workbench_ui",
    "frontend",
    "hub",
    "vault",
    "mcp",
    "mcp_vault",
    "dream",
    "autodream",
    "collectors",
    "collector",
    "macos_app",
    "system",
    "unknown",
    "other",
})
_PLUGIN_PATH_RE = re.compile(r"(/(?:plugins|connectors)/)([A-Za-z0-9_.-]+)", re.IGNORECASE)
_PLUGIN_KV_RE = re.compile(
    r"(\b(?:plugin|plugin_id|connector|source)\s*[:=]\s*)([A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)
_CHAT_SUBSOURCE_RE = re.compile(r"\bchat\.([A-Za-z0-9_-]+)\b", re.IGNORECASE)
_SAFE_CHAT_SUBKEYS = frozenset({"session", "sessions", "known", "dedupe", "config", "allowlist", "connector"})
_IPV4_RE = re.compile(
    r"\b(?!127\.0\.0\.1\b)(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b"
)
_WS_RE = re.compile(r"[\r\n\t]+")

# Dynamic ID normalizer for API route paths (keeps incident signatures grouped & ID-free)
_PATH_ID_SEG_RE = re.compile(
    r"^(?:"
    r"(?:mem|dec|ep|ev|diff|vrec|vpair|vreq|vgrant|vprop|fb|run|dream|sess|job)_[A-Za-z0-9_-]{4,}"
    r"|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"|[0-9a-f]{16,}"
    r"|\d+"
    r")$",
    re.IGNORECASE,
)


def package_version() -> str:
    global _PACKAGE_VERSION_CACHE
    if _PACKAGE_VERSION_CACHE is None:
        try:
            _PACKAGE_VERSION_CACHE = importlib.metadata.version("context-instrumentality")
        except Exception:
            _PACKAGE_VERSION_CACHE = "unknown"
    return _PACKAGE_VERSION_CACHE


def scrub_diagnostic_text(text: Any, *, max_len: int = 400) -> str:
    """Scrub PII, local usernames/paths, tokens, and non-loopback IPs from a diagnostic string."""
    s = str(text or "")
    if not s:
        return ""
    s = _WS_RE.sub(" ", s).strip()
    try:
        home_str = str(Path.home())
    except Exception:
        home_str = ""
    if home_str and len(home_str) > 3:
        s = s.replace(home_str, "/Users/<USER>")
    s = _USERS_PATH_RE.sub("/Users/<USER>", s)
    s = _HOME_PATH_RE.sub("/home/<USER>", s)
    s = _WIN_PATH_RE.sub(r"C:\\Users\\<USER>", s)
    try:
        cur_user = getpass.getuser() or ""
    except Exception:
        cur_user = ""
    if cur_user and len(cur_user) >= 3:
        s = re.sub(
            rf"(?<![A-Za-z0-9]){re.escape(cur_user)}(?![A-Za-z0-9])",
            "<USER>",
            s,
            flags=re.IGNORECASE,
        )
    s = _EMAIL_RE.sub("<EMAIL>", s)
    s = _TOKEN_RE.sub("<REDACTED_TOKEN>", s)
    s = _BEARER_RE.sub(r"\1<REDACTED_TOKEN>", s)
    s = _BARE_BEARER_RE.sub(r"\1<REDACTED_TOKEN>", s)
    s = _KV_SECRET_RE.sub(r"\1<REDACTED>", s)
    s = _IPV4_RE.sub("<IP>", s)
    if max_len > 0 and len(s) > max_len:
        s = s[: max_len - 1] + "…"
    return s


def scrub_third_party_connector_names(
    text: Any,
    *,
    extra_names: list[str] | tuple[str, ...] | set[str] = (),
) -> str:
    """Anonymize third-party plugin/connector identifiers to `connector` for outbound export."""
    s = str(text or "")
    if not s:
        return ""

    def _repl_path(match: re.Match[str]) -> str:
        prefix, name = match.group(1), match.group(2)
        low = name.lower()
        if low in BUILTIN_SAFE_CONNECTOR_NAMES or low in {"state.json", "registry.json", "registries", "{id}"}:
            return match.group(0)
        return f"{prefix}connector"

    def _repl_kv(match: re.Match[str]) -> str:
        prefix, name = match.group(1), match.group(2)
        if name.lower() in BUILTIN_SAFE_CONNECTOR_NAMES:
            return match.group(0)
        return f"{prefix}connector"

    def _repl_chat_sub(match: re.Match[str]) -> str:
        sub = match.group(1)
        if sub.lower() in _SAFE_CHAT_SUBKEYS:
            return match.group(0)
        return "chat.connector"

    s = _PLUGIN_PATH_RE.sub(_repl_path, s)
    s = _PLUGIN_KV_RE.sub(_repl_kv, s)
    s = _CHAT_SUBSOURCE_RE.sub(_repl_chat_sub, s)
    for raw_name in extra_names:
        name = str(raw_name or "").strip()
        if len(name) < 3 or name.lower() in BUILTIN_SAFE_CONNECTOR_NAMES:
            continue
        s = re.sub(
            rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])",
            "connector",
            s,
            flags=re.IGNORECASE,
        )
    return s


def scrub_diagnostic_value(val: Any, *, max_str: int = 300, max_items: int = 20, _depth: int = 0) -> Any:
    """Recursively scrub arbitrary diagnostic metadata payloads."""
    if _depth >= 4:
        return scrub_diagnostic_text(val, max_len=max_str)
    if val is None or isinstance(val, (bool, int, float)):
        return val
    if isinstance(val, str):
        return scrub_diagnostic_text(val, max_len=max_str)
    if isinstance(val, (list, tuple)):
        return [
            scrub_diagnostic_value(item, max_str=max_str, max_items=max_items, _depth=_depth + 1)
            for item in list(val)[:max_items]
        ]
    if isinstance(val, dict):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(val.items()):
            if idx >= max_items:
                break
            raw_k = str(k or "")
            clean_k = scrub_diagnostic_text(k, max_len=64)
            if _SECRET_KEY_RE.search(clean_k) or _SECRET_KEY_RE.search(raw_k):
                if isinstance(v, str) and _TOKEN_RE.fullmatch(v.strip()):
                    out[clean_k] = "<REDACTED_TOKEN>"
                else:
                    out[clean_k] = "<REDACTED>"
            else:
                out[clean_k] = scrub_diagnostic_value(
                    v, max_str=max_str, max_items=max_items, _depth=_depth + 1
                )
        return out
    return scrub_diagnostic_text(val, max_len=max_str)


def normalize_api_path(path: str) -> str:
    """Normalize dynamic path IDs into `{id}` so incident signatures group cleanly."""
    clean = str(path or "/").split("?", 1)[0]
    parts = clean.split("/")
    norm: list[str] = []
    for seg in parts:
        if seg and _PATH_ID_SEG_RE.match(seg):
            norm.append("{id}")
        else:
            norm.append(seg)
    return "/".join(norm) or "/"


def diagnostics_config_path(data_dir: Path) -> Path:
    return Path(data_dir).expanduser() / DIAGNOSTICS_CONFIG_FILENAME


def is_local_verbose_enabled(data_dir: Path) -> bool:
    """Return True only when the local owner explicitly opted in to verbose local diagnostics.

    Default for all users is False (strict privacy scrubbing). Malformed config files fail
    closed to False and preserve a `.corrupt-*` backup via `read_json_dict_safe`.
    """
    env_raw = os.environ.get("RAWMEMORY_DIAGNOSTICS_FULL", "").strip().lower()
    if env_raw in {"1", "true", "yes", "on"}:
        return True
    if env_raw in {"0", "false", "no", "off"}:
        return False
    cfg, corrupt = read_json_dict_safe(diagnostics_config_path(data_dir))
    if corrupt or not isinstance(cfg, dict):
        return False
    return cfg.get("local_verbose") is True


def scrub_secrets_only(text: Any, *, max_len: int = 800) -> str:
    """Redact hard secrets (tokens, Bearer headers, passwords) while preserving local paths/IDs.

    Used strictly inside local-only `ai_diagnostics.jsonl` when `local_verbose=True`.
    """
    s = str(text or "")
    if not s:
        return ""
    s = _WS_RE.sub(" ", s).strip()
    s = _TOKEN_RE.sub("<REDACTED_TOKEN>", s)
    s = _BEARER_RE.sub(r"\1<REDACTED_TOKEN>", s)
    s = _BARE_BEARER_RE.sub(r"\1<REDACTED_TOKEN>", s)
    s = _KV_SECRET_RE.sub(r"\1<REDACTED>", s)
    if max_len > 0 and len(s) > max_len:
        s = s[: max_len - 1] + "…"
    return s


def scrub_secrets_only_value(val: Any, *, max_str: int = 600, max_items: int = 24, _depth: int = 0) -> Any:
    """Recursively redact only hard secrets & secret-named keys for local-verbose diagnostics."""
    if _depth >= 4:
        return scrub_secrets_only(val, max_len=max_str)
    if val is None or isinstance(val, (bool, int, float)):
        return val
    if isinstance(val, str):
        return scrub_secrets_only(val, max_len=max_str)
    if isinstance(val, (list, tuple)):
        return [
            scrub_secrets_only_value(item, max_str=max_str, max_items=max_items, _depth=_depth + 1)
            for item in list(val)[:max_items]
        ]
    if isinstance(val, dict):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(val.items()):
            if idx >= max_items:
                break
            clean_k = scrub_secrets_only(k, max_len=64)
            if _SECRET_KEY_RE.search(clean_k):
                out[clean_k] = "<REDACTED>"
            else:
                out[clean_k] = scrub_secrets_only_value(
                    v, max_str=max_str, max_items=max_items, _depth=_depth + 1
                )
        return out
    return scrub_secrets_only(val, max_len=max_str)


def scrub_stack_text(
    text: Any,
    *,
    max_len: int = 3200,
    max_lines: int = 24,
    secrets_only: bool = False,
) -> str:
    """Scrub a multi-line stack trace while preserving frame boundaries."""
    raw = str(text or "")
    if not raw.strip():
        return ""
    scrub_line = (
        (lambda s: scrub_secrets_only(s, max_len=280))
        if secrets_only
        else (lambda s: scrub_diagnostic_text(s, max_len=240))
    )
    cleaned_lines: list[str] = []
    for ln in raw.replace("\r\n", "\n").replace("\r", "\n").splitlines():
        trimmed = ln.strip()
        if not trimmed:
            continue
        cleaned_lines.append(scrub_line(trimmed))
        if len(cleaned_lines) >= max(1, int(max_lines)):
            break
    joined = "\n".join(cleaned_lines)
    if max_len > 0 and len(joined) > max_len:
        joined = joined[: max_len - 1] + "…"
    return joined


def compact_traceback_frames(
    exc: BaseException,
    *,
    max_frames: int = 16,
    scrub: bool = True,
    max_chain_depth: int = 2,
) -> list[str]:
    """Return compact `file:line:func` frames prioritizing repo frames and exception chains."""
    repo_pkgs = ("context_hub", "context_eval", "context_collectors", "context_vault")
    repo_markers = ("context_hub/", "context_eval/", "context_collectors/", "context_vault/")

    def _format_tb(cur_exc: BaseException, budget: int) -> list[str]:
        tb = traceback.extract_tb(cur_exc.__traceback__)
        if not tb:
            return []
        repo_frames = [f for f in tb if any(pkg in f.filename for pkg in repo_pkgs)]
        if repo_frames and len(repo_frames) >= min(budget, len(tb)):
            chosen = repo_frames[-budget:]
        elif repo_frames:
            # Keep repo frames plus immediate leaf frames so external root causes remain visible.
            chosen_ids = {id(f) for f in repo_frames[-budget:]}
            for leaf in tb[-min(4, budget):]:
                chosen_ids.add(id(leaf))
            chosen = [f for f in tb if id(f) in chosen_ids][-budget:]
        else:
            chosen = tb[-budget:]
        out: list[str] = []
        for frame in chosen:
            fname = (
                scrub_diagnostic_text(frame.filename, max_len=200)
                if scrub
                else scrub_secrets_only(frame.filename, max_len=260)
            )
            if scrub:
                for marker in repo_markers:
                    idx = fname.find(marker)
                    if idx != -1:
                        fname = fname[idx:]
                        break
            out.append(f"{fname}:{frame.lineno}:{frame.name}")
        return out

    chain: list[BaseException] = []
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen and len(chain) <= max_chain_depth:
        seen.add(id(cur))
        chain.append(cur)
        nxt = cur.__cause__ if cur.__cause__ is not None else (
            None if cur.__suppress_context__ else cur.__context__
        )
        cur = nxt

    cap = max(1, int(max_frames))
    if len(chain) == 1:
        return _format_tb(chain[0], cap)

    combined: list[str] = []
    per_budget = max(4, cap // len(chain))
    # Present root cause first, followed by outer wrappers.
    for idx, item in enumerate(reversed(chain)):
        if idx > 0:
            combined.append(f"<handled by {type(item).__name__}>")
        combined.extend(_format_tb(item, per_budget))
    return combined[-cap:]


def collect_recent_macos_crash_reports(
    *,
    max_reports: int = 2,
    max_age_hours: float = 48.0,
    reports_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Extract scrubbed crash summaries from recent macOS Raw Memory `.ips` reports."""
    if reports_dir is None:
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return []
        reports_dir = Path.home() / "Library" / "Logs" / "DiagnosticReports"
    if not reports_dir.is_dir():
        return []
    cutoff_s = time.time() - max(1.0, float(max_age_hours)) * 3600.0
    candidates: list[tuple[float, Path]] = []
    read_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        for p in reports_dir.iterdir():
            if p.suffix.lower() != ".ips":
                continue
            low = p.name.lower()
            if not (low.startswith("rawmemory") or low.startswith("raw memory")):
                continue
            try:
                lst = p.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(lst.st_mode):
                continue
            mtime = lst.st_mtime
            if mtime >= cutoff_s:
                candidates.append((mtime, p))
    except OSError:
        return []

    candidates.sort(key=lambda pair: pair[0], reverse=True)
    summaries: list[dict[str, Any]] = []
    for _, path in candidates[: max(1, int(max_reports))]:
        fd = -1
        try:
            fd = os.open(path, read_flags)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                continue
            with os.fdopen(fd, "rb") as fp:
                fd = -1
                raw_bytes = fp.read(DEFAULT_MAX_CRASH_REPORT_BYTES)
        except OSError:
            continue
        finally:
            if fd >= 0:
                os.close(fd)
        raw = raw_bytes.decode("utf-8", errors="replace")
        lines = raw.splitlines()
        if not lines:
            continue
        header: dict[str, Any] = {}
        body: dict[str, Any] = {}
        try:
            header = json.loads(lines[0])
            body_text = "\n".join(lines[1:]).strip()
            if body_text:
                body = json.loads(body_text)
        except Exception:
            continue
        if not isinstance(body, dict):
            continue
        exc_info = body.get("exception") if isinstance(body.get("exception"), dict) else {}
        term = body.get("termination") if isinstance(body.get("termination"), dict) else {}
        faulting = body.get("faultingThread")
        threads = body.get("threads") if isinstance(body.get("threads"), list) else []
        used_images = body.get("usedImages") if isinstance(body.get("usedImages"), list) else []
        frames_out: list[str] = []
        if isinstance(faulting, int) and 0 <= faulting < len(threads):
            t_obj = threads[faulting]
            if isinstance(t_obj, dict) and isinstance(t_obj.get("frames"), list):
                for fr in t_obj["frames"][:16]:
                    if not isinstance(fr, dict):
                        continue
                    img_idx = fr.get("imageIndex")
                    img_name = ""
                    if isinstance(img_idx, int) and 0 <= img_idx < len(used_images):
                        img_obj = used_images[img_idx]
                        if isinstance(img_obj, dict):
                            img_name = str(img_obj.get("name") or "")
                    sym = str(fr.get("symbol") or fr.get("symbolLocation") or "")
                    src_file = str(fr.get("sourceFile") or "")
                    src_line = fr.get("sourceLine")
                    loc = f"{src_file}:{src_line}" if src_file and src_line else ""
                    parts = [p for p in (img_name, sym, loc) if p]
                    if parts:
                        frames_out.append(scrub_diagnostic_text(" · ".join(parts), max_len=200))
        summaries.append(
            {
                "file": scrub_diagnostic_text(path.name, max_len=120),
                "timestamp": scrub_diagnostic_text(header.get("timestamp") or body.get("captureTime") or "", max_len=48),
                "app_version": scrub_diagnostic_text(header.get("app_version") or "", max_len=32),
                "exception": scrub_diagnostic_text(
                    f"{exc_info.get('type', '')} {exc_info.get('signal', '')}".strip(),
                    max_len=120,
                ),
                "termination": scrub_diagnostic_text(
                    f"{term.get('namespace', '')} {term.get('indicator', '')} {term.get('byProc', '')}".strip(),
                    max_len=200,
                ),
                "frames": frames_out,
            }
        )
    return summaries


def make_signature(*parts: Any) -> str:
    """Create a short stable signature string for incident grouping."""
    joined = "|".join(scrub_diagnostic_text(p, max_len=120) for p in parts if str(p or "").strip())
    if not joined:
        return "unknown"
    digest = hashlib.sha1(joined.encode("utf-8")).hexdigest()[:8]
    prefix = joined[:72]
    return f"{prefix}#{digest}"


def diagnostics_log_path(data_dir: Path) -> Path:
    return Path(data_dir).expanduser() / "logs" / DEFAULT_LOG_FILENAME


class DiagnosticsLogger:
    """Thread-safe, size-rotated, privacy-scrubbed AI-First JSONL logger."""

    def __init__(
        self,
        data_dir: Path,
        *,
        component: str = "hub",
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> None:
        self.data_dir = Path(data_dir).expanduser()
        self.log_path = diagnostics_log_path(self.data_dir)
        self.component = scrub_diagnostic_text(component, max_len=32) or "hub"
        self.max_bytes = max(32 * 1024, int(max_bytes))
        self._lock = threading.Lock()
        self._dedup_state: dict[str, dict[str, Any]] = {}
        self._verbose_cache: tuple[float, bool] | None = None

    def is_verbose(self) -> bool:
        """Check whether local-only owner verbose diagnostics mode is active (cached 5s)."""
        now_mono = time.monotonic()
        cached = self._verbose_cache
        if cached is not None and (now_mono - cached[0]) < 5.0:
            return cached[1]
        enabled = is_local_verbose_enabled(self.data_dir)
        self._verbose_cache = (now_mono, enabled)
        return enabled

    def _rotate_locked(self, fd: int, *, next_write_bytes: int = 0) -> bool:
        """Rotate `self.log_path` -> `.1` while holding `self._lock` and cross-process `flock(fd)`."""
        cur_size = os.fstat(fd).st_size
        if cur_size <= 0:
            return False
        if cur_size < self.max_bytes and (next_write_bytes <= 0 or (cur_size + next_write_bytes) <= self.max_bytes):
            return False
        backup = self.log_path.with_name(self.log_path.name + ".1")
        try:
            bst = backup.lstat()
        except FileNotFoundError:
            bst = None
        if bst is not None and not stat.S_ISREG(bst.st_mode):
            raise OSError(errno.EINVAL, "Diagnostics log backup target is not a regular file")
        os.replace(self.log_path, backup)
        return True

    def _rotate_if_needed(self) -> None:
        flags = (
            os.O_WRONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        fd = -1
        locked = False
        try:
            fd = os.open(self.log_path, flags)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
                locked = True
            path_st = self.log_path.lstat()
            if not stat.S_ISREG(path_st.st_mode) or not os.path.samestat(st, path_st):
                return
            self._rotate_locked(fd)
        except OSError:
            pass
        finally:
            if locked and fcntl is not None and fd >= 0:
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
            if fd >= 0:
                os.close(fd)

    def emit(
        self,
        event: str,
        *,
        severity: str = "info",
        component: str | None = None,
        signature: str | None = None,
        detail: str = "",
        dur_ms: float | None = None,
        extra: dict[str, Any] | None = None,
        force_strict_scrub: bool = False,
    ) -> dict[str, Any] | None:
        """Append one high-density JSONL record (strictly scrubbed by default). Never raises."""
        now_s = time.time()
        ts_ms = int(now_s * 1000)
        ts_iso = datetime.fromtimestamp(now_s, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        comp = scrub_diagnostic_text(component or self.component, max_len=32) or self.component
        ev = scrub_diagnostic_text(event, max_len=48) or "event"
        sev = severity if severity in {"debug", "info", "warn", "error"} else "info"
        verbose = False if force_strict_scrub else self.is_verbose()

        record: dict[str, Any] = {
            "ts": ts_iso,
            "ts_ms": ts_ms,
            "ver": package_version(),
            "comp": comp,
            "ev": ev,
            "sev": sev,
        }
        if verbose:
            record["mode"] = "local_verbose"
        if signature:
            record["sig"] = scrub_diagnostic_text(signature, max_len=120)
        if dur_ms is not None:
            record["dur_ms"] = round(float(dur_ms), 1)
        if detail:
            record["detail"] = (
                scrub_secrets_only(detail, max_len=700)
                if verbose
                else scrub_diagnostic_text(detail, max_len=360)
            )
        if extra:
            extra_copy = dict(extra)
            raw_stack = extra_copy.pop("stack", None)
            raw_frames = extra_copy.pop("frames", None)
            clean_extra = scrub_secrets_only_value(extra_copy) if verbose else scrub_diagnostic_value(extra_copy)
            if isinstance(clean_extra, dict):
                for k, v in clean_extra.items():
                    if k not in record and v is not None and v != "" and v != [] and v != {}:
                        record[k] = v
            if raw_stack:
                cleaned_stack = scrub_stack_text(
                    raw_stack,
                    max_len=4800 if verbose else 3200,
                    max_lines=32 if verbose else 24,
                    secrets_only=verbose,
                )
                if cleaned_stack:
                    record["stack"] = cleaned_stack
            if isinstance(raw_frames, (list, tuple)) and raw_frames:
                frame_cap = 28 if verbose else 20
                cleaned_frames = [
                    (scrub_secrets_only(f, max_len=260) if verbose else scrub_diagnostic_text(f, max_len=220))
                    for f in list(raw_frames)[:frame_cap]
                    if str(f or "").strip()
                ]
                if cleaned_frames:
                    record["frames"] = cleaned_frames

        encoded = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_APPEND
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        try:
            with self._lock:
                self.log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                for _attempt in range(8):
                    fd = os.open(self.log_path, flags, 0o600)
                    locked = False
                    try:
                        st = os.fstat(fd)
                        if not stat.S_ISREG(st.st_mode):
                            raise OSError(errno.EINVAL, "Diagnostics log target is not a regular file")
                        if fcntl is not None:
                            fcntl.flock(fd, fcntl.LOCK_EX)
                            locked = True
                        try:
                            path_st = self.log_path.lstat()
                        except FileNotFoundError:
                            continue
                        if not stat.S_ISREG(path_st.st_mode):
                            raise OSError(errno.EINVAL, "Diagnostics log target is not a regular file")
                        if not os.path.samestat(st, path_st):
                            continue
                        if hasattr(os, "fchmod") and stat.S_IMODE(st.st_mode) != 0o600:
                            with contextlib.suppress(OSError):
                                os.fchmod(fd, 0o600)
                        if self._rotate_locked(fd, next_write_bytes=len(encoded)):
                            continue
                        _write_all_fd(fd, encoded)
                        break
                    finally:
                        if locked and fcntl is not None:
                            with contextlib.suppress(OSError):
                                fcntl.flock(fd, fcntl.LOCK_UN)
                        os.close(fd)
                else:
                    return None
        except OSError:
            return None
        return record

    def emit_deduped(
        self,
        dedup_key: str,
        event: str,
        *,
        cooldown_seconds: float = 900.0,
        severity: str = "warn",
        component: str | None = None,
        signature: str | None = None,
        detail: str = "",
        dur_ms: float | None = None,
        extra: dict[str, Any] | None = None,
        force_strict_scrub: bool = False,
    ) -> dict[str, Any] | None:
        """Emit immediately on first sighting, then roll up repeats until `cooldown_seconds` elapses."""
        now_mono = time.monotonic()
        key = f"{component or self.component}:{event}:{dedup_key}"
        with self._lock:
            state = self._dedup_state.get(key)
            if state is not None and (now_mono - state["last_emitted"]) < cooldown_seconds:
                state["suppressed"] += 1
                return None
            suppressed = 0
            if state is not None:
                suppressed = int(state["suppressed"])
            self._dedup_state[key] = {"last_emitted": now_mono, "suppressed": 0}
            if len(self._dedup_state) > 512:
                oldest = sorted(self._dedup_state.items(), key=lambda kv: kv[1]["last_emitted"])[:128]
                for old_k, _ in oldest:
                    self._dedup_state.pop(old_k, None)

        merged_extra = dict(extra or {})
        if suppressed > 0:
            merged_extra["suppressed_repeats"] = suppressed
        return self.emit(
            event,
            severity=severity,
            component=component,
            signature=signature,
            detail=detail,
            dur_ms=dur_ms,
            extra=merged_extra,
            force_strict_scrub=force_strict_scrub,
        )


def read_recent_diagnostics(
    data_dir: Path,
    *,
    since_minutes: int | None = 60,
    limit: int = 80,
    severity: str | None = None,
    component: str | None = None,
    max_tail_bytes: int = DEFAULT_MAX_READ_TAIL_BYTES,
) -> list[dict[str, Any]]:
    """Read recent scrubbed JSONL diagnostic events via bounded tail-seek (newest first)."""
    path = diagnostics_log_path(data_dir)
    cutoff_ms = (
        int(time.time() * 1000) - max(1, int(since_minutes)) * 60_000
        if since_minutes is not None and since_minutes > 0
        else 0
    )
    cap = max(1, min(500, int(limit)))
    tail_cap = max(1, int(max_tail_bytes))
    sev_filter = (severity or "").strip().lower()
    comp_filter = (component or "").strip().lower()

    read_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = -1
    try:
        fd = os.open(path, read_flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return []
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            truncated = False
            if st.st_size > tail_cap:
                fh.seek(st.st_size - tail_cap)
                truncated = True
            raw = fh.read(tail_cap)
    except OSError:
        return []
    finally:
        if fd >= 0:
            os.close(fd)

    if truncated:
        nl = raw.find(b"\n")
        raw = raw[nl + 1 :] if nl != -1 else b""
    raw_lines = raw.decode("utf-8", errors="replace").splitlines()

    out: list[dict[str, Any]] = []
    for raw in reversed(raw_lines):
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        ts_ms = int(obj.get("ts_ms") or 0)
        if cutoff_ms and ts_ms < cutoff_ms:
            break
        if sev_filter and str(obj.get("sev") or "").lower() != sev_filter:
            continue
        if comp_filter and str(obj.get("comp") or "").lower() != comp_filter:
            continue
        out.append(obj)
        if len(out) >= cap:
            break
    return out


def scrub_jsonl_line_for_export(line: str, *, max_len: int = 1600) -> str:
    """Force-scrub a raw JSONL diagnostics line (even if recorded under local_verbose) before export."""
    raw = str(line or "").strip()
    if not raw:
        return ""
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            cleaned = _scrub_event_for_export(obj)
            return scrub_diagnostic_text(
                json.dumps(cleaned, ensure_ascii=False, separators=(",", ":")),
                max_len=max_len,
            )
    except json.JSONDecodeError:
        pass
    return scrub_diagnostic_text(raw, max_len=max_len)


def _scrub_event_for_export(ev: dict[str, Any]) -> dict[str, Any]:
    """Strip local-verbose-only fields and enforce full privacy scrubbing before export."""
    cleaned: dict[str, Any] = {}
    for k, v in ev.items():
        if k in {"raw_path", "q_params", "mode"}:
            continue
        if _SECRET_KEY_RE.search(str(k or "")):
            if isinstance(v, str) and _TOKEN_RE.fullmatch(v.strip()):
                cleaned[k] = "<REDACTED_TOKEN>"
            else:
                cleaned[k] = "<REDACTED>"
            continue
        if k == "stack" and isinstance(v, str):
            s_clean = scrub_stack_text(v, max_len=3200, max_lines=24, secrets_only=False)
            if s_clean:
                cleaned[k] = s_clean
        elif k == "frames" and isinstance(v, list):
            f_clean = [scrub_diagnostic_text(f, max_len=220) for f in v[:20] if str(f or "").strip()]
            if f_clean:
                cleaned[k] = f_clean
        else:
            cleaned[k] = scrub_diagnostic_value(v)
    return cleaned


def summarize_recent_incidents(
    data_dir: Path,
    *,
    since_minutes: int = 60,
    limit_events: int = 120,
    limit_incidents: int = 25,
    severity: str | None = None,
    component: str | None = None,
    scrub_for_export: bool = False,
) -> dict[str, Any]:
    """Aggregate recent warnings/errors/slow operations by signature for Agent patrol loops."""
    raw_events = read_recent_diagnostics(
        data_dir,
        since_minutes=since_minutes,
        limit=limit_events,
        severity=severity,
        component=component,
    )
    events = [_scrub_event_for_export(e) for e in raw_events] if scrub_for_export else raw_events
    grouped: dict[str, dict[str, Any]] = {}
    sev_counts = {"error": 0, "warn": 0, "info": 0, "debug": 0}
    for ev in events:
        sev = str(ev.get("sev") or "info")
        sev_counts[sev] = sev_counts.get(sev, 0) + 1
        sig = str(ev.get("sig") or f"{ev.get('comp')}:{ev.get('ev')}:{ev.get('path') or ''}")
        dur = float(ev["dur_ms"]) if isinstance(ev.get("dur_ms"), (int, float)) else 0.0
        repeats = 1 + int(ev.get("suppressed_repeats") or 0)
        bucket = grouped.get(sig)
        if bucket is None:
            entry: dict[str, Any] = {
                "sig": sig,
                "comp": ev.get("comp"),
                "ev": ev.get("ev"),
                "sev": sev,
                "count": repeats,
                "max_dur_ms": round(dur, 1) if dur else None,
                "last_ts": ev.get("ts"),
                "first_ts": ev.get("ts"),
                "latest_detail": ev.get("detail") or "",
                "path": ev.get("path"),
                "status": ev.get("status"),
            }
            for fk in ("exc", "frames", "stack", "source", "lineno", "colno", "tab"):
                val = ev.get(fk)
                if val is not None and val != "" and val != []:
                    entry[fk] = val
            grouped[sig] = entry
        else:
            bucket["count"] += repeats
            if dur and (bucket["max_dur_ms"] is None or dur > bucket["max_dur_ms"]):
                bucket["max_dur_ms"] = round(dur, 1)
            bucket["first_ts"] = ev.get("ts")
            if sev == "error":
                bucket["sev"] = "error"
            for fk in ("exc", "frames", "stack", "source", "lineno", "colno", "tab"):
                if fk not in bucket:
                    val = ev.get(fk)
                    if val is not None and val != "" and val != []:
                        bucket[fk] = val

    sev_rank = {"error": 0, "warn": 1, "info": 2, "debug": 3}
    incidents = sorted(
        grouped.values(),
        key=lambda item: (sev_rank.get(str(item.get("sev")), 9), -int(item.get("count") or 0)),
    )[: max(1, min(100, int(limit_incidents)))]

    return {
        "schema": "rawmemory-ai-diagnostics/v1",
        "window_minutes": since_minutes,
        "log_file": scrub_diagnostic_text(str(diagnostics_log_path(data_dir)), max_len=200),
        "total_events": len(events),
        "severity_counts": sev_counts,
        "incident_count": len(incidents),
        "incidents": incidents,
        "events": events[:50],
    }
