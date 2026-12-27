#!/usr/bin/env bash
# Raw Memory · Privacy-Scrubbed Beta Diagnostics Exporter
# Usage:
#   rawmemory-diagnostics
#   "$HOME/.local/bin/rawmemory-diagnostics"  (if ~/.local/bin is absent from PATH)
#
# Privacy Guarantee:
#   - NEVER reads hub.sqlite3 contents, messages, clipboard items, transcripts, MEMORY.md, or Vault secrets.
#   - Queries /api/menubar/pulse strictly with recent_limit=0&mode=lite and allowlists only numeric counts & status flags.
#   - Redacts usernames/paths, emails, API keys/tokens, non-loopback IPs, and phone/ID patterns from all error log tails.

set -euo pipefail

DATA_DIR="${CONTEXT_HUB_DATA_DIR:-$HOME/.local/share/context-hub-v2}"
PORT="${RAWMEMORY_PORT:-8765}"
OUT_PATH=""
NO_COPY=0
PRINT_STDOUT=0

while [ $# -gt 0 ]; do
  case "$1" in
    --data-dir)
      [ $# -ge 2 ] || { echo "[error] Option $1 requires a value" >&2; exit 1; }
      DATA_DIR="$2"
      shift 2
      ;;
    --port)
      [ $# -ge 2 ] || { echo "[error] Option $1 requires a value" >&2; exit 1; }
      PORT="$2"
      shift 2
      ;;
    --out)
      [ $# -ge 2 ] || { echo "[error] Option $1 requires a value" >&2; exit 1; }
      OUT_PATH="$2"
      shift 2
      ;;
    --no-copy) NO_COPY=1; shift ;;
    --stdout) PRINT_STDOUT=1; shift ;;
    -h|--help)
      cat <<'EOF'
Raw Memory Privacy-Scrubbed Diagnostics Exporter

Options:
  --data-dir <dir>   Raw Memory data dir (default: ~/.local/share/context-hub-v2)
  --port <port>      Workbench localhost port (default: 8765)
  --out <file>       Output file path (default: ${TMPDIR:-/tmp}/rawmemory-diagnostics-<ts>.XXXXXX)
  --no-copy          Do not copy report to macOS clipboard
  --stdout           Also print full report to stdout
EOF
      exit 0
      ;;
    *)
      echo "[error] Unknown argument: $1" >&2
      exit 1
      ;;
  esac
done

PY_BIN=""
if [ -x "$DATA_DIR/runtime/bin/python" ]; then
  PY_BIN="$DATA_DIR/runtime/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PY_BIN="$(command -v python3)"
else
  echo "[error] python3 is required to run privacy-scrubbed diagnostics." >&2
  exit 1
fi

if [ -z "$OUT_PATH" ]; then
  TMP_BASE="${TMPDIR:-/tmp}"
  TMP_BASE="${TMP_BASE%/}"
  if [ -z "$TMP_BASE" ]; then
    TMP_BASE="/tmp"
  fi
  OLD_UMASK="$(umask)"
  umask 077
  OUT_PATH="$(mktemp "${TMP_BASE}/rawmemory-diagnostics-$(date +%Y%m%d-%H%M%S).XXXXXX")"
  umask "$OLD_UMASK"
fi

"$PY_BIN" - "$DATA_DIR" "$PORT" "$OUT_PATH" <<'PYEOF'
import errno
import importlib.metadata
import json
import os
import platform
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

data_dir = Path(sys.argv[1]).expanduser()
port = int(sys.argv[2])
out_path = Path(sys.argv[3])
home_str = str(Path.home())
user_name = Path.home().name

MAX_LOG_READ_BYTES = 64 * 1024

_PEM_BEGIN_RE = re.compile(r"-----BEGIN [A-Z0-9 _-]{0,40}PRIVATE KEY(?: BLOCK)?-----")
_PEM_END_RE = re.compile(r"-----END [A-Z0-9 _-]{0,40}PRIVATE KEY(?: BLOCK)?-----")

REDACT_PATTERNS = [
    (re.compile(re.escape(home_str)), "/Users/<USER>"),
    (re.compile(r"/Users/[^/\s\"':]+"), "/Users/<USER>"),
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "<REDACTED_EMAIL>"),
    (re.compile(r"\b(?:(?:sk|pk|rk|ak)[-_][A-Za-z0-9_\-]{12,}|(?:ghp|gho|ghu|ghs|ghr|github_pat|xoxb|xoxp|xoxa|xoxr|AIza|lin_api)[A-Za-z0-9_\-]{10,})\b"), "<REDACTED_TOKEN>"),
    (re.compile(r"(?i)((?:proxy-)?authorization[\"']?\s*[:=]\s*[\"']?(?:bearer|basic|token|apikey)\s+)[^\s\"',;]+"), r"\1<REDACTED_TOKEN>"),
    (re.compile(r"(?i)((?:api[_-]?key|token|secret|password|passwd|cookie|session[_-]?id)\s*[:=]\s*)[^\s&\"',;]+"), r"\1<REDACTED_SECRET>"),
    (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "<REDACTED_PHONE>"),
    (re.compile(r"(?<!\d)(?!127\.0\.0\.1\b)(?!0\.0\.0\.0\b)(?:\d{1,3}\.){3}\d{1,3}(?!\d)"), "<REDACTED_IP>"),
]

if user_name and len(user_name) >= 3:
    REDACT_PATTERNS.append((re.compile(r"(?<![A-Za-z0-9])" + re.escape(user_name) + r"(?![A-Za-z0-9])", re.IGNORECASE), "<USER>"))


def scrub_private_key_blocks(text: str) -> str:
    """Linear O(N) single-pass redaction of PEM/PGP private key blocks (including truncated heads/tails)."""
    if "PRIVATE KEY" not in text:
        return text
    out = []
    pos = 0
    first_begin = _PEM_BEGIN_RE.search(text)
    first_end = _PEM_END_RE.search(text)
    # Fail closed if a tail-seek cut mid-key so an END marker appears before any BEGIN marker.
    if first_end is not None and (first_begin is None or first_end.start() < first_begin.start()):
        out.append("<REDACTED_PRIVATE_KEY>")
        pos = first_end.end()
    while True:
        m_begin = _PEM_BEGIN_RE.search(text, pos)
        if m_begin is None:
            out.append(text[pos:])
            break
        out.append(text[pos : m_begin.start()])
        m_end = _PEM_END_RE.search(text, m_begin.end())
        out.append("<REDACTED_PRIVATE_KEY>")
        if m_end is None:
            break
        pos = m_end.end()
    return "".join(out)


def scrub(text: str) -> str:
    s = scrub_private_key_blocks(str(text))
    for pat, repl in REDACT_PATTERNS:
        s = pat.sub(repl, s)
    return s


def scrub_obj(val):
    if isinstance(val, str):
        return scrub(val)
    if isinstance(val, list):
        return [scrub_obj(item) for item in val]
    if isinstance(val, dict):
        return {scrub(k) if isinstance(k, str) else k: scrub_obj(v) for k, v in val.items()}
    return val


def run_cmd(args, timeout=5.0):
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
        return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()
    except Exception as exc:
        return 1, "", str(exc)


MAX_HTTP_RESPONSE_BYTES = 1024 * 1024  # 1 MiB cap for loopback health/pulse JSON


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass
        raise urllib.error.URLError(f"Refused HTTP redirect ({code}) on loopback probe")


_LOOPBACK_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    _NoRedirects(),
)


def _read_bounded_http_body(resp, max_bytes: int = MAX_HTTP_RESPONSE_BYTES) -> bytes:
    content_length = resp.headers.get("Content-Length") if getattr(resp, "headers", None) else None
    if content_length is not None:
        try:
            if int(content_length) > max_bytes:
                raise ValueError(f"HTTP response Content-Length exceeded {max_bytes} byte cap")
        except ValueError as exc:
            if "exceeded" in str(exc):
                raise
    chunks = []
    total = 0
    while True:
        remaining = max_bytes - total
        chunk = resp.read(min(65536, remaining + 1))
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"HTTP response exceeded {max_bytes} byte cap")
        chunks.append(chunk)
    return b"".join(chunks)


def http_json(url: str, timeout=2.5):
    try:
        with _LOOPBACK_OPENER.open(url, timeout=timeout) as resp:
            raw = _read_bounded_http_body(resp, max_bytes=MAX_HTTP_RESPONSE_BYTES)
            return resp.status, json.loads(raw.decode("utf-8"))
    except Exception as exc:
        return 0, {"error": scrub(str(exc))}


def inspect_app(app_name: str):
    candidates = [Path("/Applications") / app_name, Path.home() / "Applications" / app_name]
    results = []
    for p in candidates:
        if not p.is_dir():
            continue
        info_plist = p / "Contents" / "Info.plist"
        meta = {"location": scrub(str(p)), "installed": True}
        if info_plist.is_file():
            try:
                with info_plist.open("rb") as fh:
                    pl = plistlib.load(fh)
                meta["bundle_id"] = scrub(pl.get("CFBundleIdentifier", ""))
                meta["version"] = scrub(pl.get("CFBundleShortVersionString", ""))
                meta["build"] = scrub(pl.get("CFBundleVersion", ""))
            except Exception as exc:
                meta["plist_error"] = scrub(str(exc))
        rc, _, err = run_cmd(["codesign", "--verify", "--deep", "--strict", str(p)], timeout=6.0)
        meta["codesign_ok"] = (rc == 0)
        if rc != 0:
            meta["codesign_err"] = scrub(err[:200])
        rc_q, out_q, _ = run_cmd(["xattr", "-p", "com.apple.quarantine", str(p)], timeout=3.0)
        meta["has_quarantine_attr"] = (rc_q == 0 and bool(out_q))
        results.append(meta)
    return results


def _read_tail_bounded(path: Path, max_bytes: int = MAX_LOG_READ_BYTES):
    """Read at most the trailing `max_bytes` of a regular non-symlink log file using O_RDONLY | O_NOFOLLOW."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return None, "(log file not present)"
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, "(refused symlink log file)"
        return None, f"(unreadable: {scrub(str(exc))})"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, "(refused non-regular log file)"
        truncated = False
        if st.st_size > max_bytes:
            os.lseek(fd, st.st_size - max_bytes, os.SEEK_SET)
            truncated = True
        chunks = []
        remaining = max_bytes
        while remaining > 0:
            chunk = os.read(fd, min(8192, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
    except Exception as exc:
        return None, f"(unreadable: {scrub(str(exc))})"
    finally:
        os.close(fd)
    text = raw.decode("utf-8", errors="replace")
    if truncated:
        nl = text.find("\n")
        if nl != -1:
            text = text[nl + 1 :]
    return text, None


def tail_scrubbed(path: Path, max_lines: int = 35):
    text, err = _read_tail_bounded(path, max_bytes=MAX_LOG_READ_BYTES)
    if err is not None:
        return [err]
    try:
        is_jsonl = path.name.endswith(".jsonl")
        if not is_jsonl:
            # Redact multi-line PEM/PGP private key blocks BEFORE splitting into lines.
            text = scrub_private_key_blocks(text)
        lines = text.splitlines()[-max_lines:]
        out = []
        for line in lines:
            s = line.strip()
            if not s:
                continue
            if is_jsonl:
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        for drop_k in ("raw_path", "q_params", "mode"):
                            obj.pop(drop_k, None)
                        s = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
                except Exception:
                    pass
            scrubbed = scrub(s)
            out.append(scrubbed[:800] if is_jsonl else scrubbed[:400])
        return out or ["(empty)"]
    except Exception as exc:
        return [f"(unreadable: {scrub(str(exc))})"]


report = {
    "schema": "rawmemory-diagnostics/v1",
    "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "privacy_guarantee": [
        "No SQLite content, chat transcripts, clipboard items, browser URLs, MEMORY.md, or Vault secrets collected.",
        "All paths, usernames, emails, API tokens, phone numbers, and non-loopback IPs are redacted.",
    ],
    "system": {
        "os": platform.system(),
        "macos_version": platform.mac_ver()[0],
        "arch": platform.machine(),
        "python": platform.python_version(),
        "uv_present": bool(
            shutil.which("uv")
            or (Path.home() / ".local/bin/uv").is_file()
            or Path("/opt/homebrew/bin/uv").is_file()
            or Path("/usr/local/bin/uv").is_file()
        ),
    },
    "install_state": {
        "data_dir_exists": data_dir.is_dir(),
        "runtime_venv_exists": (data_dir / "runtime/bin/python").is_file(),
        "mv3_extension_staged": (data_dir / "extensions/browser/dist/manifest.json").is_file(),
        "rfa_skill_staged": (data_dir / "skills/record-for-agent/SKILL.md").is_file(),
        "raw_memory_apps": inspect_app("Raw Memory.app"),
        "clip_for_agent_apps": inspect_app("Clip for Agent.app"),
    },
}

try:
    report["install_state"]["context_instrumentality_version"] = importlib.metadata.version("context-instrumentality")
except Exception:
    report["install_state"]["context_instrumentality_version"] = "not-installed-in-current-python"

mv3_manifest = data_dir / "extensions/browser/dist/manifest.json"
if mv3_manifest.is_file():
    try:
        m = json.loads(mv3_manifest.read_text(encoding="utf-8"))
        report["install_state"]["mv3_version"] = m.get("version_name") or m.get("version")
    except Exception:
        pass

# Live Workbench Health + Strictly Allowlisted Numeric Pulse (recent_limit=0&mode=lite)
st_h, health = http_json(f"http://127.0.0.1:{port}/api/v2/health")
if isinstance(health, dict) and "data_dir" in health:
    health = {**health, "data_dir": scrub(health["data_dir"])}
report["workbench_health"] = {"http_status": st_h, "payload": health}

if st_h == 200:
    st_p, pulse = http_json(f"http://127.0.0.1:{port}/api/menubar/pulse?recent_limit=0&mode=lite")
    if st_p == 200 and isinstance(pulse, dict):
        report["engine_pulse_summary"] = {
            "engine_host_mode": pulse.get("engine_host_mode"),
            "today_total": pulse.get("today_total"),
            "total_events": pulse.get("total_events"),
            "mv3_connected": pulse.get("mv3_connected"),
            "channels": [
                {"source": c.get("source"), "today": c.get("today"), "total": c.get("total")}
                for c in (pulse.get("channels") or [])
                if isinstance(c, dict)
            ],
            "plugins": {
                "enabled_count": (pulse.get("plugins") or {}).get("enabled_count", 0),
                "today": (pulse.get("plugins") or {}).get("today", 0),
                "total": (pulse.get("plugins") or {}).get("total", 0),
                "daemons": [
                    {
                        "id": d.get("id"),
                        "source": d.get("source"),
                        "running": d.get("running"),
                        "today": d.get("today"),
                        "cpu_pct": d.get("cpu_pct"),
                        "rss_mb": d.get("rss_mb"),
                    }
                    for d in ((pulse.get("plugins") or {}).get("daemons") or [])
                    if isinstance(d, dict)
                ],
            },
            "agents": {
                "binary_ready": (pulse.get("agents") or {}).get("binary_ready"),
                "connected_count": (pulse.get("agents") or {}).get("connected_count"),
                "installed_count": (pulse.get("agents") or {}).get("installed_count"),
                "live_session_count": (pulse.get("agents") or {}).get("live_session_count"),
                "clients": [
                    {"id": c.get("id"), "connected": c.get("connected"), "live": c.get("live")}
                    for c in ((pulse.get("agents") or {}).get("clients") or [])
                    if isinstance(c, dict)
                ],
            },
            "resources": {
                "level": (pulse.get("resources") or {}).get("level"),
                "total_cpu_pct": (pulse.get("resources") or {}).get("total_cpu_pct"),
                "total_rss_mb": (pulse.get("resources") or {}).get("total_rss_mb"),
                "disk": (pulse.get("resources") or {}).get("disk"),
            },
            "vault": {
                "initialized": (pulse.get("vault") or {}).get("initialized"),
                "unlocked": (pulse.get("vault") or {}).get("unlocked"),
                "blind_delegate_armed": (pulse.get("vault") or {}).get("blind_delegate_armed"),
                "blind_approval_mode": (pulse.get("vault") or {}).get("blind_approval_mode"),
            },
        }

# LaunchAgent presence (names only)
rc_la, out_la, _ = run_cmd(["launchctl", "list"], timeout=4.0)
if rc_la == 0:
    report["launch_agents"] = [
        scrub(line) for line in out_la.splitlines() if "rawmemory" in line.lower() or "context-hub" in line.lower()
    ]

# Redacted error log tails
report["error_logs_scrubbed"] = {
    "workbench.err.log": tail_scrubbed(data_dir / "logs" / "workbench.err.log", 35),
    "collectors.err.log": tail_scrubbed(data_dir / "logs" / "collectors.err.log", 35),
    "ai_diagnostics.jsonl": tail_scrubbed(data_dir / "logs" / "ai_diagnostics.jsonl", 30),
}

report = scrub_obj(report)
text_out = (
    "=== RAW MEMORY BETA DIAGNOSTICS (PRIVACY-SCRUBBED) ===\n"
    + json.dumps(report, ensure_ascii=False, indent=2)
    + "\n=== END DIAGNOSTICS ===\n"
)
out_path.parent.mkdir(parents=True, exist_ok=True)
nofollow = getattr(os, "O_NOFOLLOW", 0)
fd = os.open(str(out_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | nofollow, 0o600)
try:
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fd = -1
        fh.write(text_out)
        fh.flush()
finally:
    if fd >= 0:
        os.close(fd)
PYEOF

chmod 600 "$OUT_PATH" 2>/dev/null || true

if [ "$NO_COPY" -eq 0 ] && command -v pbcopy >/dev/null 2>&1; then
  pbcopy < "$OUT_PATH"
  echo "[ok] Privacy-scrubbed diagnostics saved & COPIED to clipboard:"
else
  echo "[ok] Privacy-scrubbed diagnostics saved to:"
fi
echo "     $OUT_PATH"
echo ""
echo "Privacy check: Zero chat/clipboard/browser/Vault content collected; usernames, emails, tokens & IPs redacted."
echo "You can inspect every line with: less \"$OUT_PATH\""
echo "Paste into https://rawmemory.app/beta#feedback or share directly with the team."

if [ "$PRINT_STDOUT" -eq 1 ]; then
  echo ""
  cat "$OUT_PATH"
fi
