"""Isolated encrypted SQLite store, tiered local projection, encrypted document attachments, autofill engine & receipts."""

from __future__ import annotations

import base64
import errno
import hashlib
import hmac
import json
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Literal

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from context_hub.models import RawEventIn, new_ulid, now_ms
from context_hub.store import HubStore

from .attachments import (
    MAX_ATTACHMENT_BYTES,
    apply_text_watermark,
    detect_and_validate_attachment_mime,
    parse_image_dimensions,
    secure_wipe_file,
    secure_wipe_tree,
    transcode_image_for_clipboard,
    validate_attachment_filename,
    validate_request_id,
)
from .clipboard import (
    CONCEALED_UTIS,
    ClipboardBackend,
    default_clipboard_backend,
    schedule_clipboard_clear,
)
from .crypto import (
    DEFAULT_KDF_PARAMS,
    NONCE_LEN,
    SCRYPT_N,
    SCRYPT_P,
    SCRYPT_R,
    VaultAuthError,
    compute_secret_fingerprint,
    decrypt_payload,
    derive_master_key,
    encrypt_payload,
    generate_salt,
    make_verifier,
    normalize_secret_value,
    parse_kdf_params,
    verify_key,
)
from .entities import (
    DEFAULT_FIELD_TIERS,
    VALID_ACCESS_TIERS,
    AccessTier,
    attachment_slot_label,
    canonicalize_origin,
    extract_record_fields_with_tiers,
    field_display_label,
    is_hard_blind_field,
    mask_field_preview,
    merge_autofill_bundle,
    normalize_allowed_hosts,
    normalize_attachment_access_tier,
    normalize_attachment_slot,
    resolve_field_tier,
    resolve_record_field_value,
)
from .http_proxy import (
    HttpTransport,
    _expand_redaction_needles,
    _redaction_overlap_margin,
    execute_allowlisted_http_request,
    redact_and_truncate_bytes,
    redact_text_with_needles,
)

DEFAULT_BLIND_APPROVAL_MODE: str = "touch_id"
VALID_BLIND_APPROVAL_MODES: frozenset[str] = frozenset(
    {"natural_language", "touch_id", "chat_confirm", "auto_trusted_hosts"}
)
DEFAULT_EXEC_TIMEOUT_SEC: float = 30.0
MIN_EXEC_TIMEOUT_SEC: float = 1.0
MAX_EXEC_TIMEOUT_SEC: float = 120.0
DEFAULT_EXEC_MAX_OUTPUT_BYTES: int = 64 * 1024
MIN_EXEC_MAX_OUTPUT_BYTES: int = 1024
MAX_EXEC_MAX_OUTPUT_BYTES: int = 1024 * 1024

_ATTACHMENT_BLOB_CRYPTO_OVERHEAD: int = 64
MAX_ATTACHMENT_BLOB_BYTES: int = MAX_ATTACHMENT_BYTES + _ATTACHMENT_BLOB_CRYPTO_OVERHEAD

VAULT_AUDIT_MAX_ROWS: int = 5_000
VAULT_AUDIT_RETENTION_DAYS: int = 90
VAULT_AUDIT_PRUNE_EVERY_WRITES: int = 64
VAULT_AUDIT_PRUNE_MIN_INTERVAL_SEC: float = 60.0

VAULT_REQUEST_TERMINAL_RETENTION_DAYS: int = 7
VAULT_REQUEST_APPROVED_RETENTION_DAYS: int = 30
VAULT_REQUEST_MAX_TERMINAL_ROWS: int = 2_000
VAULT_REQUEST_PRUNE_EVERY_WRITES: int = 64
VAULT_REQUEST_PRUNE_MIN_INTERVAL_SEC: float = 60.0

_SAFE_EXEC_INHERIT_ENV_NAMES: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "LANG",
        "TMPDIR",
        "TERM",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "TZ",
        "COLORTERM",
        "NO_COLOR",
    }
)
_SAFE_EXEC_INHERIT_ENV_PREFIXES: tuple[str, ...] = ("LC_",)

_EXEC_ENV_VAR_RE = re.compile(r"^[A-Z_][A-Z0-9_]{0,127}$")
_BLOCKED_EXEC_ENV_NAMES: frozenset[str] = frozenset(
    {
        "PATH",
        "IFS",
        "ENV",
        "BASH_ENV",
        "SHELLOPTS",
        "BASHOPTS",
        "PS4",
        "CDPATH",
        "GLOBIGNORE",
        "TMPDIR",
        "TEMP",
        "TMP",
        "HOME",
        "USER",
        "SHELL",
        "NODE_OPTIONS",
        "NODE_PATH",
        "RUBYOPT",
        "RUBYLIB",
        "PERL5OPT",
        "PERL5LIB",
        "PERLLIB",
        "PERL_HASH_SEED",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "FTP_PROXY",
        "SSLKEYLOGFILE",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        "GIT_SSH",
        "GIT_SSH_COMMAND",
        "GIT_EXEC_PATH",
        "GIT_TEMPLATE_DIR",
        "GIT_EXTERNAL_DIFF",
        "GIT_ASKPASS",
        "SSH_ASKPASS",
        "EDITOR",
        "VISUAL",
        "PAGER",
        "LESSOPEN",
        "LESSCLOSE",
        "JAVA_TOOL_OPTIONS",
        "JDK_JAVA_OPTIONS",
        "_JAVA_OPTIONS",
        "CLASSPATH",
        "GCONV_PATH",
        "HOSTALIASES",
        "LOCALDOMAIN",
        "RES_OPTIONS",
        "ZDOTDIR",
        "FPATH",
        "PROMPT_COMMAND",
        "OPENSSL_CONF",
        "OPENSSL_ENGINES",
        "OPENSSL_MODULES",
        "CURL_HOME",
        "NETRC",
    }
)
_BLOCKED_EXEC_ENV_PREFIXES: tuple[str, ...] = (
    "DYLD_",
    "LD_",
    "PYTHON",
    "BASH_FUNC_",
    "GIT_CONFIG_",
)
_TRUSTED_SYSTEM_BIN_DIRS: tuple[str, ...] = (
    "/usr/bin",
    "/bin",
    "/usr/sbin",
    "/sbin",
    "/opt/homebrew/bin",
    "/usr/local/bin",
)


def validate_exec_env_var_name(name: str) -> str:
    """Strictly validate an environment variable name for `blind_exec` (fail-closed)."""
    raw = str(name)
    if not _EXEC_ENV_VAR_RE.match(raw):
        raise ValueError(
            f"Invalid environment variable name {name!r}; expected uppercase identifier matching ^[A-Z_][A-Z0-9_]*$"
        )
    if raw in _BLOCKED_EXEC_ENV_NAMES or any(raw.startswith(pfx) for pfx in _BLOCKED_EXEC_ENV_PREFIXES):
        raise PermissionError(
            f"Environment variable {raw!r} is blocked from `blind_exec` secret injection (fail-closed)"
        )
    return raw


def build_sanitized_exec_env(
    injected: Mapping[str, str],
    *,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a minimal allowlisted child environment for `blind_exec` (strips host secrets/DYLD/LD/PYTHON)."""
    src = os.environ if base_env is None else base_env
    child_env: dict[str, str] = {}
    for k, v in src.items():
        if k in _SAFE_EXEC_INHERIT_ENV_NAMES or (
            any(k.startswith(pfx) for pfx in _SAFE_EXEC_INHERIT_ENV_PREFIXES)
            and _EXEC_ENV_VAR_RE.match(k)
        ):
            child_env[k] = v
    if "PATH" not in child_env:
        fallback_path = _trusted_system_bin_path() or os.defpath
        if fallback_path:
            child_env["PATH"] = fallback_path
    child_env.update(injected)
    return child_env


def _terminate_process_group(
    proc: subprocess.Popen[bytes],
    *,
    use_process_group: bool,
) -> None:
    """Force-kill the entire child process group on POSIX (or child process) and reap it."""
    if use_process_group and hasattr(os, "killpg"):
        with suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    with suppress(ProcessLookupError, OSError):
        proc.kill()
    with suppress(Exception):
        proc.wait(timeout=5.0)


def _is_world_writable_or_temp_dir(dir_path: Path) -> bool:
    """Return True if `dir_path` is world-writable or inside a temporary directory."""
    try:
        resolved = Path(os.path.realpath(str(dir_path)))
    except OSError:
        return True
    temp_roots = {
        Path("/tmp"),
        Path("/private/tmp"),
        Path("/var/tmp"),
        Path("/private/var/tmp"),
    }
    with suppress(OSError):
        temp_roots.add(Path(os.path.realpath(tempfile.gettempdir())))
    for candidate in (dir_path, resolved):
        for troot in temp_roots:
            if candidate == troot or troot in candidate.parents:
                return True
        try:
            st = os.stat(str(candidate))
        except OSError:
            return True
        if not stat.S_ISDIR(st.st_mode):
            return True
        if bool(st.st_mode & stat.S_IWOTH):
            return True
    return False


def _trusted_system_bin_path() -> str:
    dirs: list[str] = []
    for raw_dir in _TRUSTED_SYSTEM_BIN_DIRS:
        p = Path(raw_dir)
        if p.is_dir() and not _is_world_writable_or_temp_dir(p):
            dirs.append(raw_dir)
    return os.pathsep.join(dirs)


def _is_executable_regular_file(path_str: str) -> bool:
    if not path_str:
        return False
    try:
        st = os.stat(path_str)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and os.access(path_str, os.X_OK)


def resolve_allowlisted_command(command0: str, allowed_cmds: Sequence[str]) -> str | None:
    """Verify `command0` strictly satisfies `allowed_cmds` without basename spoofing.

    - Bare allowlist names (e.g. `"curl"`) resolve ONLY via trusted non-world-writable system
      binary directories (or the exact current `sys.executable` interpreter when its name is
      explicitly allowlisted) — never `/tmp` or arbitrary user-writable directories.
    - Absolute path allowlist entries require an exact `os.path.realpath` match.
    """
    raw_cmd = str(command0 or "").strip()
    if not raw_cmd or "\x00" in raw_cmd or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_cmd):
        return None
    if not allowed_cmds:
        return None

    has_sep = ("/" in raw_cmd) or ("\\" in raw_cmd)
    trusted_path = _trusted_system_bin_path()
    cur_py_real = os.path.realpath(sys.executable) if sys.executable else ""
    cur_py_names = {
        n
        for n in (
            Path(sys.executable).name if sys.executable else "",
            Path(cur_py_real).name if cur_py_real else "",
        )
        if n
    }
    cur_py_trusted = bool(
        cur_py_real
        and _is_executable_regular_file(cur_py_real)
        and not _is_world_writable_or_temp_dir(Path(cur_py_real).parent)
    )

    for raw_entry in allowed_cmds:
        entry = str(raw_entry or "").strip()
        if not entry or "\x00" in entry:
            continue
        if os.path.isabs(entry):
            entry_real = os.path.realpath(entry)
            if not _is_executable_regular_file(entry_real):
                continue
            if has_sep:
                cand_real = os.path.realpath(raw_cmd)
                if cand_real == entry_real and _is_executable_regular_file(cand_real):
                    return cand_real
            else:
                if trusted_path:
                    resolved = shutil.which(raw_cmd, path=trusted_path)
                    if resolved and os.path.realpath(resolved) == entry_real:
                        return entry_real
            continue

        # Reject relative paths in allowlist (fail-closed)
        if "/" in entry or "\\" in entry or entry in {".", ".."}:
            continue

        sys_bin = shutil.which(entry, path=trusted_path) if trusted_path else None
        sys_bin_real = os.path.realpath(sys_bin) if sys_bin else ""
        if sys_bin_real and (
            not _is_executable_regular_file(sys_bin_real)
            or _is_world_writable_or_temp_dir(Path(sys_bin_real).parent)
        ):
            sys_bin_real = ""

        py_match_real = cur_py_real if (cur_py_trusted and entry in cur_py_names) else ""

        if has_sep:
            if _is_world_writable_or_temp_dir(Path(raw_cmd).parent):
                continue
            cand_real = os.path.realpath(raw_cmd)
            if not _is_executable_regular_file(cand_real):
                continue
            if _is_world_writable_or_temp_dir(Path(cand_real).parent):
                continue
            if sys_bin_real and cand_real == sys_bin_real:
                return cand_real
            if py_match_real and cand_real == py_match_real:
                return cand_real
        else:
            if raw_cmd != entry:
                continue
            if sys_bin_real:
                return sys_bin_real
            if py_match_real:
                return py_match_real

    return None

VaultRecordKind = Literal[
    "person_profile",
    "company_entity",
    "identity_doc",
    "business_license",
    "api_key",
    "credential",
    "address",
    "payment_card",
    "note",
]

_VAULT_SCHEMA = """
CREATE TABLE IF NOT EXISTS vault_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vault_records (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    subject_id TEXT NOT NULL DEFAULT 'self',
    label TEXT NOT NULL,
    project TEXT,
    tags_json TEXT NOT NULL DEFAULT '[]',
    allowed_commands_json TEXT NOT NULL DEFAULT '[]',
    allowed_hosts_json TEXT NOT NULL DEFAULT '[]',
    default_tier TEXT,
    field_tiers_json TEXT NOT NULL DEFAULT '{}',
    secret_fingerprint TEXT NOT NULL DEFAULT '',
    nonce_b64 TEXT NOT NULL,
    ciphertext_b64 TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    deleted INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vault_subject ON vault_records(subject_id, deleted, updated_at DESC);

CREATE TABLE IF NOT EXISTS vault_attachments (
    id TEXT PRIMARY KEY,
    record_id TEXT NOT NULL REFERENCES vault_records(id) ON DELETE CASCADE,
    slot TEXT NOT NULL DEFAULT 'custom',
    label TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    filename TEXT NOT NULL,
    mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    width INTEGER,
    height INTEGER,
    byte_size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    nonce_b64 TEXT NOT NULL,
    blob_relpath TEXT NOT NULL,
    aad_legacy_filename TEXT,
    access_tier TEXT NOT NULL DEFAULT 'approval_required',
    deleted INTEGER NOT NULL DEFAULT 0,
    deleted_at INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_vault_att_rec ON vault_attachments(record_id, deleted);

CREATE TABLE IF NOT EXISTS vault_tier_policy (
    field_key TEXT PRIMARY KEY,
    tier TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

-- Materialized T1 (`agent_readable`) fields ONLY. Never stores T2/T3 plaintext!
CREATE TABLE IF NOT EXISTS vault_agent_readable (
    record_id TEXT NOT NULL REFERENCES vault_records(id) ON DELETE CASCADE,
    subject_id TEXT NOT NULL,
    record_kind TEXT NOT NULL,
    record_label TEXT NOT NULL,
    field_key TEXT NOT NULL,
    field_label TEXT NOT NULL,
    value_json TEXT NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (record_id, field_key)
);
CREATE INDEX IF NOT EXISTS idx_vault_t1_subject ON vault_agent_readable(subject_id, updated_at DESC);

-- Non-secret structural catalog of field keys, tiers & safe masked hints (available while locked).
CREATE TABLE IF NOT EXISTS vault_field_catalog (
    record_id TEXT NOT NULL REFERENCES vault_records(id) ON DELETE CASCADE,
    subject_id TEXT NOT NULL,
    record_kind TEXT NOT NULL,
    field_key TEXT NOT NULL,
    field_label TEXT NOT NULL,
    tier TEXT NOT NULL,
    hard_blind INTEGER NOT NULL DEFAULT 0,
    hint TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (record_id, field_key)
);
CREATE INDEX IF NOT EXISTS idx_vault_cat_subject ON vault_field_catalog(subject_id, record_id);

-- Durable audit & state table for Agent access requests (stores metadata ONLY, zero secret values).
CREATE TABLE IF NOT EXISTS vault_access_requests (
    id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    agent_name TEXT NOT NULL DEFAULT 'agent',
    subject_id TEXT,
    record_id TEXT,
    requested_fields_json TEXT NOT NULL DEFAULT '[]',
    approved_fields_json TEXT NOT NULL DEFAULT '[]',
    purpose TEXT NOT NULL DEFAULT '',
    target_origin TEXT NOT NULL DEFAULT '',
    env_bindings_json TEXT NOT NULL DEFAULT '{}',
    command_json TEXT NOT NULL DEFAULT '[]',
    request_params_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    decision_note TEXT NOT NULL DEFAULT '',
    decider TEXT NOT NULL DEFAULT '',
    grant_id TEXT,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    decided_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_vault_req_status ON vault_access_requests(status, created_at DESC);

CREATE TABLE IF NOT EXISTS vault_audit (
    id TEXT PRIMARY KEY,
    record_id TEXT,
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vault_audit_created ON vault_audit(created_at DESC, id DESC);
"""


def default_vault_dir(data_dir: Path | None = None) -> Path:
    root = Path(data_dir) if data_dir else (Path.home() / ".local" / "share" / "context-hub-v2")
    return root.expanduser() / "vault"


def redact_secrets(text: str, secrets_values: Sequence[str]) -> str:
    """Replace literal, spaced/dashed card-formatted, URL-encoded, and boundary-safe 3-char occurrences of injected secrets."""
    return redact_text_with_needles(text, secrets_values)


class VaultStore:
    """Per-record AES-256-GCM encrypted personal & company identity/document/secret vault with 3-tier consumption."""

    def __init__(self, vault_dir: Path | None = None):
        self.vault_dir = Path(vault_dir or default_vault_dir()).expanduser()
        self.vault_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.blobs_dir = self.vault_dir / "blobs"
        self.blobs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.ephemeral_deliveries_dir = self.vault_dir / "ephemeral_deliveries"
        self._lock_callbacks: list[Callable[[], Any]] = []
        self._blind_copy_lock = threading.Lock()
        self._blind_copy_key = os.urandom(32)
        self._recent_blind_copies: dict[str, float] = {}
        self._retention_lock = threading.Lock()
        self._audit_writes_since_prune: int = 0
        self._last_audit_prune_mono: float = 0.0
        self._req_writes_since_prune: int = 0
        self._last_req_prune_mono: float = 0.0
        self.db_path = self.vault_dir / "vault.sqlite3"
        conn = sqlite3.connect(str(self.db_path), timeout=15, isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.executescript(_VAULT_SCHEMA)
            self._migrate(conn)
        finally:
            conn.close()
        with suppress(OSError):
            self.db_path.chmod(0o600)

    def register_lock_callback(self, callback: Callable[[], Any]) -> None:
        if callback not in self._lock_callbacks:
            self._lock_callbacks.append(callback)

    def sweep_ephemeral_deliveries(self, *, request_id: str | None = None) -> int:
        """Securely overwrite and remove decrypted temporary delivery directories (never follows symlinks)."""
        root = self.ephemeral_deliveries_dir
        if root.is_symlink():
            with suppress(OSError):
                root.unlink(missing_ok=True)
            return 0
        if request_id is not None:
            safe_rid = validate_request_id(request_id)
            target = root / safe_rid
            if target.parent != root:
                raise ValueError(f"Invalid Vault request_id path: {request_id!r}")
            if target.is_symlink():
                with suppress(OSError):
                    target.unlink(missing_ok=True)
                return 1
            if not target.exists():
                return 0
            secure_wipe_tree(target)
            return 1
        if not root.exists():
            return 0
        wiped_dirs = 0
        for child in list(root.iterdir()):
            if child.is_symlink():
                with suppress(OSError):
                    child.unlink(missing_ok=True)
                wiped_dirs += 1
            elif child.is_dir():
                secure_wipe_tree(child)
                wiped_dirs += 1
            else:
                secure_wipe_file(child)
                wiped_dirs += 1
        with suppress(OSError):
            root.rmdir()
        return wiped_dirs

    def lock(self) -> dict[str, Any]:
        """Immediately wipe all active ephemeral deliveries (RAM callbacks + decrypted temp files)."""
        with self._blind_copy_lock:
            self._recent_blind_copies.clear()
        callback_results: list[Any] = []
        for cb in list(self._lock_callbacks):
            with suppress(Exception):
                callback_results.append(cb())
        wiped_dirs = self.sweep_ephemeral_deliveries()
        merged: dict[str, Any] = {
            "cleared_deliveries": 0,
            "cleared_grants": 0,
            "cleared_proposals": 0,
            "wiped_ephemeral_dirs": wiped_dirs,
        }
        for res in callback_results:
            if isinstance(res, dict):
                merged["cleared_deliveries"] += int(res.get("cleared_deliveries", 0))
                merged["cleared_grants"] += int(res.get("cleared_grants", 0))
                merged["cleared_proposals"] += int(res.get("cleared_proposals", 0))
                merged["wiped_ephemeral_dirs"] += int(res.get("wiped_ephemeral_dirs", 0))
        return merged

    def record_blind_copy_fingerprint(self, secret_value: str, *, ttl_seconds: float = 60.0) -> None:
        """Record an ephemeral RAM-only HMAC digest of a Vault blind_copy value to prevent clipboard loops."""
        normalized = normalize_secret_value(secret_value)
        if not normalized:
            return
        digest = hmac.new(self._blind_copy_key, normalized.encode("utf-8"), hashlib.sha256).hexdigest()
        now_m = time.monotonic()
        keep_sec = max(60.0, min(float(ttl_seconds) + 30.0, 600.0))
        with self._blind_copy_lock:
            expired = [k for k, exp in self._recent_blind_copies.items() if exp <= now_m]
            for k in expired:
                self._recent_blind_copies.pop(k, None)
            self._recent_blind_copies[digest] = now_m + keep_sec

    def is_recent_blind_copy(self, secret_value: str) -> bool:
        """Return True if `secret_value` matches a recent Vault blind_copy output."""
        normalized = normalize_secret_value(secret_value)
        if not normalized:
            return False
        digest = hmac.new(self._blind_copy_key, normalized.encode("utf-8"), hashlib.sha256).hexdigest()
        now_m = time.monotonic()
        with self._blind_copy_lock:
            expired = [k for k, exp in self._recent_blind_copies.items() if exp <= now_m]
            for k in expired:
                self._recent_blind_copies.pop(k, None)
            return any(hmac.compare_digest(existing, digest) for existing in self._recent_blind_copies)

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(vault_records)").fetchall()}
        if "subject_id" not in cols:
            conn.execute("ALTER TABLE vault_records ADD COLUMN subject_id TEXT NOT NULL DEFAULT 'self'")
        if "default_tier" not in cols:
            conn.execute("ALTER TABLE vault_records ADD COLUMN default_tier TEXT")
        if "field_tiers_json" not in cols:
            conn.execute("ALTER TABLE vault_records ADD COLUMN field_tiers_json TEXT NOT NULL DEFAULT '{}'")
        if "secret_fingerprint" not in cols:
            conn.execute("ALTER TABLE vault_records ADD COLUMN secret_fingerprint TEXT NOT NULL DEFAULT ''")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_vault_secret_fp ON vault_records(kind, secret_fingerprint, deleted)"
        )
        req_cols = {row[1] for row in conn.execute("PRAGMA table_info(vault_access_requests)").fetchall()}
        if "request_params_json" not in req_cols:
            conn.execute("ALTER TABLE vault_access_requests ADD COLUMN request_params_json TEXT NOT NULL DEFAULT '{}'")
        att_cols = {row[1] for row in conn.execute("PRAGMA table_info(vault_attachments)").fetchall()}
        if "slot" not in att_cols:
            conn.execute("ALTER TABLE vault_attachments ADD COLUMN slot TEXT NOT NULL DEFAULT 'custom'")
        if "label" not in att_cols:
            conn.execute("ALTER TABLE vault_attachments ADD COLUMN label TEXT NOT NULL DEFAULT ''")
        if "note" not in att_cols:
            conn.execute("ALTER TABLE vault_attachments ADD COLUMN note TEXT NOT NULL DEFAULT ''")
        if "width" not in att_cols:
            conn.execute("ALTER TABLE vault_attachments ADD COLUMN width INTEGER")
        if "height" not in att_cols:
            conn.execute("ALTER TABLE vault_attachments ADD COLUMN height INTEGER")
        if "access_tier" not in att_cols:
            conn.execute(
                "ALTER TABLE vault_attachments ADD COLUMN access_tier TEXT NOT NULL DEFAULT 'approval_required'"
            )
        if "deleted" not in att_cols:
            conn.execute("ALTER TABLE vault_attachments ADD COLUMN deleted INTEGER NOT NULL DEFAULT 0")
        if "deleted_at" not in att_cols:
            conn.execute("ALTER TABLE vault_attachments ADD COLUMN deleted_at INTEGER")
        if "updated_at" not in att_cols:
            conn.execute("ALTER TABLE vault_attachments ADD COLUMN updated_at INTEGER")
        if "aad_legacy_filename" not in att_cols:
            conn.execute("ALTER TABLE vault_attachments ADD COLUMN aad_legacy_filename TEXT")
        conn.execute("UPDATE vault_attachments SET updated_at = created_at WHERE updated_at IS NULL")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_vault_audit_created ON vault_audit(created_at DESC, id DESC)"
        )

    @contextmanager
    def _tx(self, write: bool = False):
        conn = sqlite3.connect(str(self.db_path), timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def is_initialized(self) -> bool:
        with self._tx(False) as conn:
            row = conn.execute("SELECT value FROM vault_meta WHERE key='salt_b64'").fetchone()
            return row is not None

    def init_vault(self, passphrase: str) -> dict[str, Any]:
        if self.is_initialized():
            raise ValueError("Vault is already initialized")
        salt = generate_salt()
        key = derive_master_key(passphrase, salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P)
        verifier = make_verifier(key)
        now = now_ms()
        with self._tx(True) as conn:
            conn.execute(
                "INSERT INTO vault_meta(key, value) VALUES ('salt_b64', ?)",
                (base64.b64encode(salt).decode("ascii"),),
            )
            conn.execute(
                "INSERT INTO vault_meta(key, value) VALUES ('verifier_b64', ?)",
                (verifier,),
            )
            conn.execute(
                "INSERT INTO vault_meta(key, value) VALUES ('kdf_params_json', ?)",
                (json.dumps(DEFAULT_KDF_PARAMS, separators=(",", ":")),),
            )
            conn.execute(
                "INSERT INTO vault_meta(key, value) VALUES ('created_at', ?)",
                (str(now),),
            )
            self._audit(conn, None, "init", "owner", "Initialized AES-256-GCM vault", now)
        return {"initialized": True, "vault_path": str(self.db_path)}

    def unlock_key(self, passphrase: str) -> bytes:
        with self._tx(False) as conn:
            salt_row = conn.execute("SELECT value FROM vault_meta WHERE key='salt_b64'").fetchone()
            ver_row = conn.execute(
                "SELECT value FROM vault_meta WHERE key='verifier_b64'"
            ).fetchone()
            kdf_row = conn.execute(
                "SELECT value FROM vault_meta WHERE key='kdf_params_json'"
            ).fetchone()
        if salt_row is None or ver_row is None:
            raise VaultAuthError("Vault is not initialized. Run `raw-vault init` first.")
        salt = base64.b64decode(salt_row["value"].encode("ascii"))
        n, r, p = parse_kdf_params(str(kdf_row["value"]) if kdf_row is not None else None)
        key = derive_master_key(passphrase, salt, n=n, r=r, p=p)
        verify_key(key, ver_row["value"])
        return key

    def _should_prune_audit(self) -> bool:
        now_m = time.monotonic()
        with self._retention_lock:
            self._audit_writes_since_prune += 1
            if (
                self._last_audit_prune_mono == 0.0
                or self._audit_writes_since_prune >= VAULT_AUDIT_PRUNE_EVERY_WRITES
                or (now_m - self._last_audit_prune_mono) >= VAULT_AUDIT_PRUNE_MIN_INTERVAL_SEC
            ):
                self._audit_writes_since_prune = 0
                self._last_audit_prune_mono = now_m
                return True
        return False

    @staticmethod
    def _prune_audit_log_in_tx(
        conn: sqlite3.Connection,
        *,
        max_rows: int | None = None,
        retention_days: int | None = None,
        now_ts_ms: int | None = None,
    ) -> int:
        ts = now_ms() if now_ts_ms is None else int(now_ts_ms)
        eff_max = max(1, int(VAULT_AUDIT_MAX_ROWS if max_rows is None else max_rows))
        eff_days = max(1, int(VAULT_AUDIT_RETENTION_DAYS if retention_days is None else retention_days))
        cutoff_ms = ts - eff_days * 86_400 * 1000
        deleted = 0
        cur_age = conn.execute("DELETE FROM vault_audit WHERE created_at < ?", (cutoff_ms,))
        deleted += max(0, cur_age.rowcount)
        cur_cap = conn.execute(
            """DELETE FROM vault_audit
               WHERE id IN (
                   SELECT id FROM vault_audit
                   ORDER BY created_at DESC, id DESC
                   LIMIT -1 OFFSET ?
               )""",
            (eff_max,),
        )
        deleted += max(0, cur_cap.rowcount)
        return deleted

    def prune_audit_log(
        self,
        *,
        max_rows: int | None = None,
        retention_days: int | None = None,
        now_ts_ms: int | None = None,
    ) -> int:
        """Prune `vault_audit` rows older than `retention_days` and keep at most `max_rows` latest rows."""
        eff_max = VAULT_AUDIT_MAX_ROWS if max_rows is None else max_rows
        eff_days = VAULT_AUDIT_RETENTION_DAYS if retention_days is None else retention_days
        with self._tx(True) as conn:
            deleted = self._prune_audit_log_in_tx(
                conn,
                max_rows=eff_max,
                retention_days=eff_days,
                now_ts_ms=now_ts_ms,
            )
        with self._retention_lock:
            self._audit_writes_since_prune = 0
            self._last_audit_prune_mono = time.monotonic()
        return deleted

    def _should_prune_access_requests(self, *, write_increment: int = 0) -> bool:
        now_m = time.monotonic()
        with self._retention_lock:
            self._req_writes_since_prune += max(0, int(write_increment))
            if (
                self._last_req_prune_mono == 0.0
                or self._req_writes_since_prune >= VAULT_REQUEST_PRUNE_EVERY_WRITES
                or (now_m - self._last_req_prune_mono) >= VAULT_REQUEST_PRUNE_MIN_INTERVAL_SEC
            ):
                self._req_writes_since_prune = 0
                self._last_req_prune_mono = now_m
                return True
        return False

    @staticmethod
    def _prune_access_requests_in_tx(
        conn: sqlite3.Connection,
        *,
        terminal_retention_days: int | None = None,
        approved_retention_days: int | None = None,
        max_terminal_rows: int | None = None,
        now_ts_ms: int | None = None,
    ) -> int:
        ts = now_ms() if now_ts_ms is None else int(now_ts_ms)
        eff_term_days = max(
            1,
            int(
                VAULT_REQUEST_TERMINAL_RETENTION_DAYS
                if terminal_retention_days is None
                else terminal_retention_days
            ),
        )
        eff_app_days = max(
            1,
            int(
                VAULT_REQUEST_APPROVED_RETENTION_DAYS
                if approved_retention_days is None
                else approved_retention_days
            ),
        )
        eff_max = max(
            1,
            int(
                VAULT_REQUEST_MAX_TERMINAL_ROWS
                if max_terminal_rows is None
                else max_terminal_rows
            ),
        )
        term_cutoff = ts - eff_term_days * 86_400 * 1000
        approved_cutoff = ts - eff_app_days * 86_400 * 1000
        deleted = 0
        # Prune expired requests whose expiry or decision is older than retention cutoff
        cur_exp = conn.execute(
            """DELETE FROM vault_access_requests
               WHERE status = 'expired'
                 AND MIN(COALESCE(decided_at, created_at), COALESCE(expires_at, created_at)) < ?""",
            (term_cutoff,),
        )
        deleted += max(0, cur_exp.rowcount)
        # Prune denied / used terminal requests older than retention cutoff
        cur_term = conn.execute(
            """DELETE FROM vault_access_requests
               WHERE status IN ('denied', 'used')
                 AND COALESCE(decided_at, created_at) < ?""",
            (term_cutoff,),
        )
        deleted += max(0, cur_term.rowcount)
        # Prune old approved requests (ephemeral RAM deliveries expire in minutes; permanent log is in vault_audit)
        cur_app = conn.execute(
            """DELETE FROM vault_access_requests
               WHERE status = 'approved'
                 AND COALESCE(decided_at, created_at) < ?""",
            (approved_cutoff,),
        )
        deleted += max(0, cur_app.rowcount)
        # Bound total retained terminal rows so request floods cannot grow SQLite unboundedly
        cur_cap = conn.execute(
            """DELETE FROM vault_access_requests
               WHERE id IN (
                   SELECT id FROM vault_access_requests
                   WHERE status NOT IN ('pending', 'awaiting_chat_confirmation')
                   ORDER BY created_at DESC, id DESC
                   LIMIT -1 OFFSET ?
               )""",
            (eff_max,),
        )
        deleted += max(0, cur_cap.rowcount)
        return deleted

    def prune_access_requests(
        self,
        *,
        terminal_retention_days: int | None = None,
        approved_retention_days: int | None = None,
        max_terminal_rows: int | None = None,
        now_ts_ms: int | None = None,
    ) -> int:
        """Delete old terminal `vault_access_requests` rows while never touching active pending requests."""
        eff_term_days = (
            VAULT_REQUEST_TERMINAL_RETENTION_DAYS
            if terminal_retention_days is None
            else terminal_retention_days
        )
        eff_app_days = (
            VAULT_REQUEST_APPROVED_RETENTION_DAYS
            if approved_retention_days is None
            else approved_retention_days
        )
        eff_max = VAULT_REQUEST_MAX_TERMINAL_ROWS if max_terminal_rows is None else max_terminal_rows
        with self._tx(True) as conn:
            deleted = self._prune_access_requests_in_tx(
                conn,
                terminal_retention_days=eff_term_days,
                approved_retention_days=eff_app_days,
                max_terminal_rows=eff_max,
                now_ts_ms=now_ts_ms,
            )
        with self._retention_lock:
            self._req_writes_since_prune = 0
            self._last_req_prune_mono = time.monotonic()
        return deleted

    def _audit(
        self,
        conn: sqlite3.Connection,
        record_id: str | None,
        action: str,
        actor: str,
        detail: str,
        ts: int,
    ) -> None:
        conn.execute(
            """INSERT INTO vault_audit(id, record_id, action, actor, detail, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (new_ulid("va_"), record_id, action, actor, detail[:500], ts),
        )
        if self._should_prune_audit():
            self._prune_audit_log_in_tx(
                conn,
                max_rows=VAULT_AUDIT_MAX_ROWS,
                retention_days=VAULT_AUDIT_RETENTION_DAYS,
                now_ts_ms=ts,
            )

    def record_audit(self, record_id: str | None, action: str, actor: str, detail: str) -> None:
        with self._tx(True) as conn:
            self._audit(conn, record_id, action, actor, detail, now_ms())

    # ------------------------------------------------------------------
    # Blind Consumption Mode & Trusted Host Policy (T3 non-plaintext UX)
    # ------------------------------------------------------------------
    def get_blind_settings(self) -> dict[str, Any]:
        """Return local T3 blind-use authorization mode & trusted host allowlist."""
        mode = DEFAULT_BLIND_APPROVAL_MODE
        trusted_hosts: list[str] = []
        with self._tx(False) as conn:
            for key, val in conn.execute(
                "SELECT key, value FROM vault_meta WHERE key IN ('blind_approval_mode', 'blind_trusted_hosts_json')"
            ).fetchall():
                if key == "blind_approval_mode" and str(val) in VALID_BLIND_APPROVAL_MODES:
                    mode = str(val)
                elif key == "blind_trusted_hosts_json":
                    with suppress(Exception):
                        loaded = json.loads(str(val))
                        if isinstance(loaded, list):
                            trusted_hosts = [
                                o for o in (canonicalize_origin(str(x)) for x in loaded) if o
                            ]
        return {
            "blind_approval_mode": mode,
            "trusted_hosts": sorted(set(trusted_hosts)),
        }

    def update_blind_settings(
        self,
        *,
        blind_approval_mode: str | None = None,
        trusted_hosts: Sequence[str] | None = None,
        actor: str = "owner",
    ) -> dict[str, Any]:
        """Persist owner-chosen blind consumption mode and/or trusted host allowlist."""
        now = now_ms()
        with self._tx(True) as conn:
            if blind_approval_mode is not None:
                m = blind_approval_mode.strip().lower()
                if m not in VALID_BLIND_APPROVAL_MODES:
                    raise ValueError(
                        f"Invalid blind_approval_mode {m!r}; expected one of {sorted(VALID_BLIND_APPROVAL_MODES)}"
                    )
                conn.execute(
                    """INSERT INTO vault_meta(key, value) VALUES ('blind_approval_mode', ?)
                       ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                    (m,),
                )
            if trusted_hosts is not None:
                norm_hosts = sorted({o for o in (canonicalize_origin(str(h)) for h in trusted_hosts) if o})
                conn.execute(
                    """INSERT INTO vault_meta(key, value) VALUES ('blind_trusted_hosts_json', ?)
                       ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                    (json.dumps(norm_hosts, ensure_ascii=False),),
                )
            self._audit(
                conn,
                None,
                "blind_settings",
                actor,
                f"Updated blind_settings mode={blind_approval_mode} hosts={len(trusted_hosts) if trusted_hosts is not None else 'unchanged'}",
                now,
            )
        return self.get_blind_settings()

    def add_trusted_host(
        self,
        origin: str,
        *,
        record_id: str | None = None,
        actor: str = "owner",
    ) -> dict[str, Any]:
        """Bind a canonical origin to `record_id`'s `allowed_hosts` (scoped) or global `trusted_hosts` when unscoped."""
        norm = canonicalize_origin(origin)
        if not norm:
            raise ValueError("A valid http/https origin is required")
        rid = (record_id or "").strip()
        if rid:
            now = now_ms()
            with self._tx(True) as conn:
                row = conn.execute(
                    "SELECT allowed_hosts_json FROM vault_records WHERE id=? AND deleted=0",
                    (rid,),
                ).fetchone()
                if row is None:
                    raise KeyError(f"Vault record not found: {rid}")
                existing = json.loads(row["allowed_hosts_json"] or "[]")
                merged = sorted({o for o in (canonicalize_origin(str(x)) for x in [*existing, norm]) if o})
                conn.execute(
                    "UPDATE vault_records SET allowed_hosts_json=?, updated_at=? WHERE id=?",
                    (json.dumps(merged, ensure_ascii=False), now, rid),
                )
                self._audit(
                    conn,
                    rid,
                    "record_trusted_host",
                    actor,
                    f"Bound trusted origin {norm} to record {rid} (allowed_hosts={merged})",
                    now,
                )
            return {**self.get_blind_settings(), "record_id": rid, "allowed_hosts": merged}
        cur = self.get_blind_settings()
        hosts = sorted({*cur["trusted_hosts"], norm})
        return self.update_blind_settings(trusted_hosts=hosts, actor=actor)

    def is_origin_trusted(self, origin: str, *, record_id: str | None = None) -> bool:
        """Return True if `origin` is explicitly allowlisted on `record_id` (or globally when `record_id` is None)."""
        norm = canonicalize_origin(origin)
        if not norm:
            return False
        rid = (record_id or "").strip()
        if rid:
            with self._tx(False) as conn:
                row = conn.execute(
                    "SELECT allowed_hosts_json FROM vault_records WHERE id=? AND deleted=0",
                    (rid,),
                ).fetchone()
                if row is None:
                    return False
                hosts = {
                    o
                    for o in (canonicalize_origin(str(x)) for x in json.loads(row["allowed_hosts_json"] or "[]"))
                    if o
                }
                return norm in hosts
        settings = self.get_blind_settings()
        return norm in settings["trusted_hosts"]

    def is_origin_bound_for_records(self, origin: str, record_ids: Sequence[str]) -> bool:
        """Return True iff `origin` is explicitly bound in `allowed_hosts` on EVERY record in `record_ids`."""
        norm = canonicalize_origin(origin)
        if not norm:
            return False
        clean_ids = [str(r).strip() for r in record_ids if str(r).strip()]
        if not clean_ids:
            return False
        with self._tx(False) as conn:
            for rid in clean_ids:
                row = conn.execute(
                    "SELECT allowed_hosts_json FROM vault_records WHERE id=? AND deleted=0",
                    (rid,),
                ).fetchone()
                if row is None:
                    return False
                hosts = {
                    o
                    for o in (canonicalize_origin(str(x)) for x in json.loads(row["allowed_hosts_json"] or "[]"))
                    if o
                }
                if not hosts or norm not in hosts:
                    return False
        return True

    def any_record_has_bound_hosts(self, record_ids: Sequence[str]) -> bool:
        """Return True if any record in `record_ids` defines explicit `allowed_hosts`."""
        clean_ids = [str(r).strip() for r in record_ids if str(r).strip()]
        if not clean_ids:
            return False
        with self._tx(False) as conn:
            for rid in clean_ids:
                row = conn.execute(
                    "SELECT allowed_hosts_json FROM vault_records WHERE id=? AND deleted=0",
                    (rid,),
                ).fetchone()
                if row is not None and json.loads(row["allowed_hosts_json"] or "[]"):
                    return True
        return False

    def any_record_has_allowed_commands(self, record_ids: Sequence[str]) -> bool:
        """Return True if any record in `record_ids` defines explicit `allowed_commands`."""
        clean_ids = [str(r).strip() for r in record_ids if str(r).strip()]
        if not clean_ids:
            return False
        with self._tx(False) as conn:
            for rid in clean_ids:
                row = conn.execute(
                    "SELECT allowed_commands_json FROM vault_records WHERE id=? AND deleted=0",
                    (rid,),
                ).fetchone()
                if row is not None and json.loads(row["allowed_commands_json"] or "[]"):
                    return True
        return False

    def is_command_allowlisted_for_bindings(self, env_bindings: dict[str, str], command: Sequence[str]) -> bool:
        """Return True iff every referenced record explicitly allowlists `command[0]` (realpath/trusted binary) and env names are safe."""
        if not env_bindings or not command:
            return False
        for env_name in env_bindings:
            try:
                validate_exec_env_var_name(env_name)
            except (ValueError, PermissionError):
                return False
        with self._tx(False) as conn:
            for spec in env_bindings.values():
                rid = spec.split(":", 1)[0]
                row = conn.execute(
                    "SELECT allowed_commands_json FROM vault_records WHERE id=? AND deleted=0",
                    (rid,),
                ).fetchone()
                if row is None:
                    return False
                allowed = json.loads(row["allowed_commands_json"] or "[]")
                if not allowed or resolve_allowlisted_command(command[0], allowed) is None:
                    return False
        return True

    @staticmethod
    def _load_auto_blind_ids(conn: sqlite3.Connection) -> set[str]:
        row = conn.execute("SELECT value FROM vault_meta WHERE key='auto_blind_record_ids'").fetchone()
        if row is None or not row["value"]:
            return set()
        try:
            raw = json.loads(row["value"])
            if isinstance(raw, list):
                return {str(x).strip() for x in raw if str(x).strip()}
        except json.JSONDecodeError:
            pass
        return set()

    def get_auto_blind_record_ids(self) -> list[str]:
        """Return record IDs where owner enabled direct non-plaintext blind use (never plaintext)."""
        with self._tx(False) as conn:
            return sorted(self._load_auto_blind_ids(conn))

    def are_records_auto_blind(self, record_ids: Sequence[str]) -> bool:
        clean = [str(r).strip() for r in record_ids if str(r).strip()]
        if not clean:
            return False
        with self._tx(False) as conn:
            allowed = self._load_auto_blind_ids(conn)
        return all(rid in allowed for rid in clean)

    @staticmethod
    def _load_always_confirm_ids(conn: sqlite3.Connection) -> set[str]:
        row = conn.execute("SELECT value FROM vault_meta WHERE key='always_confirm_record_ids'").fetchone()
        if row is None or not row["value"]:
            return set()
        try:
            raw = json.loads(row["value"])
            if isinstance(raw, list):
                return {str(x).strip() for x in raw if str(x).strip()}
        except json.JSONDecodeError:
            pass
        return set()

    def get_always_confirm_record_ids(self) -> list[str]:
        """Return record IDs that must ALWAYS ask in chat before blind use, even with user_intent_quote."""
        with self._tx(False) as conn:
            return sorted(self._load_always_confirm_ids(conn))

    def any_record_always_confirm(self, record_ids: Sequence[str]) -> bool:
        clean = [str(r).strip() for r in record_ids if str(r).strip()]
        if not clean:
            return False
        with self._tx(False) as conn:
            flagged = self._load_always_confirm_ids(conn)
        return any(rid in flagged for rid in clean)

    def set_record_always_confirm(
        self,
        record_id: str,
        enabled: bool,
        *,
        passphrase: str | None = None,
        actor: str = "owner",
        note: str = "",
    ) -> dict[str, Any]:
        """Toggle per-record always-ask-in-chat flag (tightening works while locked; relaxing requires passphrase)."""
        rid = (record_id or "").strip()
        if not rid:
            raise ValueError("record_id is required")
        if not enabled:
            if not passphrase:
                raise VaultAuthError("Unlock vault with passphrase to disable always-confirm on this record")
            self.unlock_key(passphrase)
        now = now_ms()
        with self._tx(True) as conn:
            row = conn.execute("SELECT * FROM vault_records WHERE id=? AND deleted=0", (rid,)).fetchone()
            if row is None:
                raise KeyError(f"Vault record not found: {rid}")
            ids = self._load_always_confirm_ids(conn)
            auto_ids = self._load_auto_blind_ids(conn)
            if enabled:
                ids.add(rid)
                auto_ids.discard(rid)
            else:
                ids.discard(rid)
            conn.execute(
                """INSERT INTO vault_meta(key, value) VALUES ('always_confirm_record_ids', ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                (json.dumps(sorted(ids), ensure_ascii=False),),
            )
            conn.execute(
                """INSERT INTO vault_meta(key, value) VALUES ('auto_blind_record_ids', ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                (json.dumps(sorted(auto_ids), ensure_ascii=False),),
            )
            suffix = f" ({note[:140]})" if note else ""
            self._audit(
                conn,
                rid,
                "record_always_confirm",
                actor,
                f"Set always_confirm={enabled} on {rid} ({row['kind']}){suffix}",
                now,
            )
            return self._meta_dict(conn, row)

    def apply_natural_language_preference(
        self,
        *,
        preference: str,
        user_intent_quote: str,
        record_id: str | None = None,
        delegate_passphrase: str | None = None,
        actor: str = "natural_language_pref",
        owner_verified: bool = False,
    ) -> dict[str, Any]:
        """Apply an owner's natural-language Vault rule update with fail-closed security guards.

        - Tightening rules (`always_confirm`, `require_confirm`, `strict_touch_id`) ALWAYS succeed safely.
        - Relaxing a record to `direct_on_bound` (`auto_blind=True`) REQUIRES explicit out-of-band
          owner verification (`owner_verified=True` via Workbench/Touch ID/passphrase); unverified
          agent natural-language delegation is rejected fail-closed so prompt injection cannot
          silently persist `auto_blind=True`.
        """
        pref = (preference or "").strip().lower()
        quote = (user_intent_quote or "").strip()
        if len(quote) < 2:
            raise ValueError("`user_intent_quote` (the user's verbatim instruction) is required")
        if pref == "strict_touch_id":
            updated = self.update_blind_settings(blind_approval_mode="touch_id", actor=actor)
            self.record_audit(None, "nl_pref_strict_touch_id", actor, f"Switched to touch_id: {quote[:160]}")
            return {"ok": True, "preference": pref, "blind_settings": updated}
        if pref not in {"always_confirm", "require_confirm", "direct_on_bound"}:
            raise ValueError(
                f"Unsupported preference {pref!r}; expected one of "
                "['always_confirm', 'require_confirm', 'direct_on_bound', 'strict_touch_id']"
            )
        rid = (record_id or "").strip()
        if not rid:
            raise ValueError(f"`record_id` is required for preference={pref!r}")
        if pref == "always_confirm":
            rec = self.set_record_always_confirm(rid, True, actor=actor, note=quote)
            return {"ok": True, "preference": pref, "record": rec}
        if pref == "require_confirm":
            rec = self.set_record_auto_blind(rid, False, actor=actor)
            self.record_audit(rid, "nl_pref_require_confirm", actor, f"Disabled auto_blind: {quote[:160]}")
            return {"ok": True, "preference": pref, "record": rec}

        # `direct_on_bound`: fail-closed checks — never allow unverified agent self-relaxation!
        if not owner_verified:
            raise PermissionError(
                "Enabling `direct_on_bound` (`auto_blind`) relaxes Vault security and requires explicit "
                "out-of-band owner authentication in Raw Memory.app / Workbench "
                "(`POST /api/vault/record/{id}/auto-blind`), not natural-language agent delegation."
            )
        settings = self.get_blind_settings()
        if settings.get("blind_approval_mode") == "touch_id":
            raise PermissionError(
                "Vault is currently in strict `touch_id` mode; relaxing rules via natural language is blocked. "
                "Switch Vault mode in Raw Memory.app first."
            )
        if not delegate_passphrase:
            raise PermissionError(
                "Blind-use key delegate is not armed while Vault is locked. Unlock Vault once in Raw Memory.app."
            )
        self.unlock_key(delegate_passphrase)
        with self._tx(False) as conn:
            row = conn.execute("SELECT * FROM vault_records WHERE id=? AND deleted=0", (rid,)).fetchone()
            if row is None:
                raise KeyError(f"Vault record not found: {rid}")
            hosts = json.loads(row["allowed_hosts_json"] or "[]")
            cmds = json.loads(row["allowed_commands_json"] or "[]")
        if not hosts and not cmds:
            raise PermissionError(
                "This record has no bound website (`allowed_hosts`) or allowlisted command yet. "
                "Approve its first target website once in Raw Memory.app (or toggle in Vault UI) before enabling direct use."
            )
        if self.any_record_always_confirm([rid]):
            raise PermissionError(
                "This record has `always_confirm` enabled; clearing `always_confirm` requires explicit owner "
                "passphrase/Touch ID confirmation in Raw Memory.app / Workbench, not natural-language agent delegation."
            )
        rec = self.set_record_auto_blind(rid, True, passphrase=delegate_passphrase, actor=actor)
        self.record_audit(
            rid,
            "nl_pref_direct_on_bound",
            actor,
            f"Enabled direct_on_bound (hosts={hosts}, cmds={cmds}): {quote[:160]}",
        )
        return {"ok": True, "preference": pref, "record": rec}

    def set_record_auto_blind(
        self,
        record_id: str,
        enabled: bool,
        *,
        passphrase: str | None = None,
        actor: str = "owner",
    ) -> dict[str, Any]:
        """Toggle direct non-plaintext blind use for a single secret record.

        Enabling requires verified owner passphrase; disabling works even while locked.
        Plaintext is STILL strictly prohibited for hard-blind records regardless of this setting.
        """
        rid = (record_id or "").strip()
        if not rid:
            raise ValueError("record_id is required")
        if enabled:
            if not passphrase:
                raise VaultAuthError("Unlock vault with passphrase to enable direct blind use")
            self.unlock_key(passphrase)
        now = now_ms()
        with self._tx(True) as conn:
            row = conn.execute("SELECT * FROM vault_records WHERE id=? AND deleted=0", (rid,)).fetchone()
            if row is None:
                raise KeyError(f"Vault record not found: {rid}")
            ids = self._load_auto_blind_ids(conn)
            if enabled:
                ids.add(rid)
            else:
                ids.discard(rid)
            conn.execute(
                """INSERT INTO vault_meta(key, value) VALUES ('auto_blind_record_ids', ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                (json.dumps(sorted(ids), ensure_ascii=False),),
            )
            self._audit(
                conn,
                rid,
                "record_auto_blind",
                actor,
                f"Set auto_blind={enabled} on {rid} ({row['kind']})",
                now,
            )
            return self._meta_dict(conn, row)

    def set_record_allowed_hosts(
        self,
        record_id: str,
        allowed_hosts: Sequence[str],
        *,
        passphrase: str | None = None,
        actor: str = "owner",
    ) -> dict[str, Any]:
        """Update the strict origin allowlist (`allowed_hosts`) on a vault record (fail-closed)."""
        rid = (record_id or "").strip()
        if not rid:
            raise ValueError("record_id is required")
        normalized = normalize_allowed_hosts(list(allowed_hosts))
        if normalized:
            if not passphrase:
                raise VaultAuthError("Unlock vault with passphrase to configure allowed_hosts")
            self.unlock_key(passphrase)
        now = now_ms()
        with self._tx(True) as conn:
            row = conn.execute("SELECT * FROM vault_records WHERE id=? AND deleted=0", (rid,)).fetchone()
            if row is None:
                raise KeyError(f"Vault record not found: {rid}")
            conn.execute(
                "UPDATE vault_records SET allowed_hosts_json=?, updated_at=? WHERE id=?",
                (json.dumps(normalized, ensure_ascii=False), now, rid),
            )
            self._audit(
                conn,
                rid,
                "record_allowed_hosts",
                actor,
                f"Updated allowed_hosts={normalized} on {rid}",
                now,
            )
            updated = conn.execute("SELECT * FROM vault_records WHERE id=?", (rid,)).fetchone()
            return self._meta_dict(conn, updated)

    @staticmethod
    def _att_dict(row: sqlite3.Row) -> dict[str, Any]:
        row_map = dict(row)
        att_id = str(row_map["id"])
        slot = str(row_map.get("slot") or "custom").strip().lower() or "custom"
        slot_lbl = attachment_slot_label(slot)
        label = str(row_map.get("label") or "").strip() or slot_lbl
        raw_tier = str(row_map.get("access_tier") or "approval_required").strip().lower()
        tier = "blind_only" if raw_tier == "blind_only" else "approval_required"
        created_at = int(row_map["created_at"])
        updated_at = int(row_map["updated_at"]) if row_map.get("updated_at") is not None else created_at
        out: dict[str, Any] = {
            "id": att_id,
            "attachment_id": att_id,
            "record_id": str(row_map["record_id"]),
            "slot": slot,
            "slot_label": slot_lbl,
            "label": label,
            "note": str(row_map.get("note") or ""),
            "filename": str(row_map["filename"]),
            "mime_type": str(row_map["mime_type"]),
            "width": int(row_map["width"]) if row_map.get("width") is not None else None,
            "height": int(row_map["height"]) if row_map.get("height") is not None else None,
            "byte_size": int(row_map["byte_size"]),
            "sha256": str(row_map["sha256"]),
            "access_tier": tier,
            "created_at": created_at,
            "updated_at": updated_at,
        }
        if "record_label" in row_map:
            out["record_title"] = str(row_map["record_label"] or "")
        if "record_kind" in row_map:
            out["record_kind"] = str(row_map["record_kind"] or "")
        if "subject_id" in row_map:
            out["subject_id"] = str(row_map["subject_id"] or "self")
        return out

    def _load_global_tier_overrides(self, conn: sqlite3.Connection) -> dict[str, str]:
        rows = conn.execute("SELECT field_key, tier FROM vault_tier_policy").fetchall()
        return {
            str(r["field_key"]): str(r["tier"])
            for r in rows
            if str(r["tier"]) in VALID_ACCESS_TIERS
        }

    def _load_record_catalog(self, conn: sqlite3.Connection, record_id: str) -> list[dict[str, Any]]:
        rows = conn.execute(
            """SELECT field_key, field_label, tier, hard_blind, hint
               FROM vault_field_catalog
               WHERE record_id=?
               ORDER BY CASE tier WHEN 'agent_readable' THEN 0 WHEN 'approval_required' THEN 1 ELSE 2 END, field_key ASC""",
            (record_id,),
        ).fetchall()
        return [
            {
                "field_key": str(r["field_key"]),
                "field_label": str(r["field_label"]),
                "tier": str(r["tier"]),
                "hard_blind": bool(r["hard_blind"]),
                "hint": str(r["hint"] or ""),
            }
            for r in rows
        ]

    def _sync_record_projections_tx(
        self,
        conn: sqlite3.Connection,
        *,
        record_id: str,
        subject_id: str,
        record_kind: str,
        record_label: str,
        secret_payload: dict[str, Any],
        default_tier: str | None,
        field_tiers: dict[str, str],
        global_tiers: dict[str, str],
        ts: int,
    ) -> dict[str, int]:
        """Atomically rebuild `vault_agent_readable` (T1 only) and `vault_field_catalog` for one record."""
        conn.execute("DELETE FROM vault_agent_readable WHERE record_id=?", (record_id,))
        conn.execute("DELETE FROM vault_field_catalog WHERE record_id=?", (record_id,))

        entries = extract_record_fields_with_tiers(
            record_kind,
            secret_payload,
            record_default_tier=default_tier,
            record_field_tiers=field_tiers,
            global_field_tiers=global_tiers,
        )
        counts = {"agent_readable": 0, "approval_required": 0, "blind_only": 0}
        for ent in entries:
            tier = str(ent["tier"])
            fk = str(ent["field_key"])
            flabel = str(ent["field_label"])
            hard_blind = 1 if ent["hard_blind"] else 0
            hint = str(ent["hint"] or "")
            counts[tier] = counts.get(tier, 0) + 1

            conn.execute(
                """INSERT INTO vault_field_catalog
                   (record_id, subject_id, record_kind, field_key, field_label, tier, hard_blind, hint, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (record_id, subject_id, record_kind, fk, flabel, tier, hard_blind, hint, ts),
            )
            # Strict invariant: ONLY T1 `agent_readable` non-hard-blind fields are projected!
            if tier == "agent_readable" and not hard_blind:
                conn.execute(
                    """INSERT INTO vault_agent_readable
                       (record_id, subject_id, record_kind, record_label, field_key, field_label, value_json, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        record_id,
                        subject_id,
                        record_kind,
                        record_label,
                        fk,
                        flabel,
                        json.dumps(ent["value"], ensure_ascii=False),
                        ts,
                    ),
                )
        return counts

    def _meta_dict(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        atts = [
            self._att_dict(a)
            for a in conn.execute(
                "SELECT * FROM vault_attachments WHERE record_id=? AND deleted=0 ORDER BY created_at ASC",
                (row["id"],),
            ).fetchall()
        ]
        catalog = self._load_record_catalog(conn, str(row["id"]))
        auto_blind_ids = self._load_auto_blind_ids(conn)
        always_confirm_ids = self._load_always_confirm_ids(conn)
        tier_counts = {"agent_readable": 0, "approval_required": 0, "blind_only": 0}
        for c in catalog:
            t = c["tier"]
            if t in tier_counts:
                tier_counts[t] += 1
        return {
            "id": row["id"],
            "kind": row["kind"],
            "subject_id": row["subject_id"] or "self",
            "label": row["label"],
            "project": row["project"],
            "tags": json.loads(row["tags_json"] or "[]"),
            "allowed_commands": json.loads(row["allowed_commands_json"] or "[]"),
            "allowed_hosts": json.loads(row["allowed_hosts_json"] or "[]"),
            "auto_blind": str(row["id"]) in auto_blind_ids,
            "always_confirm": str(row["id"]) in always_confirm_ids,
            "default_tier": row["default_tier"],
            "field_tiers": json.loads(row["field_tiers_json"] or "{}"),
            "field_catalog": catalog,
            "tier_counts": tier_counts,
            "attachments": atts,
            "version": row["version"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def put_record(
        self,
        passphrase: str,
        *,
        kind: VaultRecordKind,
        label: str,
        secret_payload: dict[str, Any],
        subject_id: str = "self",
        record_id: str | None = None,
        project: str | None = None,
        tags: list[str] | None = None,
        allowed_commands: list[str] | None = None,
        allowed_hosts: list[str] | None = None,
        default_tier: str | None = None,
        field_tiers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Encrypt and store (or update) a secret/entity/document record; returns metadata only."""
        key = self.unlock_key(passphrase)
        now = now_ms()
        rid = record_id or new_ulid("vault_")
        subj = (subject_id or "self").strip()
        clean_default_tier = default_tier if default_tier in VALID_ACCESS_TIERS else None
        if kind == "api_key":
            # REC-262 invariant: API keys are ALWAYS stored at T3 `blind_only`.
            clean_default_tier = "blind_only"
        clean_field_tiers: dict[str, str] = {}
        for k, v in (field_tiers or {}).items():
            fk = str(k).strip()
            if fk and v in VALID_ACCESS_TIERS:
                if v == "agent_readable" and is_hard_blind_field(kind, fk):
                    raise ValueError(f"Field '{fk}' on '{kind}' is strictly blind_only and cannot be agent_readable")
                clean_field_tiers[fk] = v

        clean_allowed_hosts = normalize_allowed_hosts(list(allowed_hosts)) if allowed_hosts is not None else []
        secret_fp = ""
        if kind == "api_key":
            api_secret = self._extract_api_key_secret(secret_payload)
            if api_secret:
                secret_fp = compute_secret_fingerprint(key, api_secret)

        with self._tx(True) as conn:
            existing = conn.execute(
                "SELECT version, default_tier, field_tiers_json, allowed_hosts_json FROM vault_records WHERE id=? AND deleted=0",
                (rid,),
            ).fetchone()
            version = (int(existing["version"]) + 1) if existing else 1
            if existing and default_tier is None and kind != "api_key":
                clean_default_tier = existing["default_tier"]
            if existing and field_tiers is None:
                clean_field_tiers = json.loads(existing["field_tiers_json"] or "{}")
            if existing and allowed_hosts is None:
                clean_allowed_hosts = json.loads(existing["allowed_hosts_json"] or "[]")
            if kind == "credential" and allowed_hosts is None:
                login_origin = canonicalize_origin(str(secret_payload.get("login_url") or ""))
                if login_origin and login_origin not in clean_allowed_hosts:
                    clean_allowed_hosts = sorted({*clean_allowed_hosts, login_origin})

            aad = f"{rid}:{kind}:v{version}"
            nonce, ct = encrypt_payload(key, secret_payload, aad=aad)
            nonce_b64 = base64.b64encode(nonce).decode("ascii")
            ct_b64 = base64.b64encode(ct).decode("ascii")
            if existing:
                conn.execute(
                    """UPDATE vault_records
                       SET kind=?, subject_id=?, label=?, project=?, tags_json=?,
                           allowed_commands_json=?, allowed_hosts_json=?,
                           default_tier=?, field_tiers_json=?, secret_fingerprint=?,
                           nonce_b64=?, ciphertext_b64=?, version=?, updated_at=?
                       WHERE id=?""",
                    (
                        kind,
                        subj,
                        label.strip(),
                        project,
                        json.dumps(tags or [], ensure_ascii=False),
                        json.dumps(allowed_commands or [], ensure_ascii=False),
                        json.dumps(clean_allowed_hosts, ensure_ascii=False),
                        clean_default_tier,
                        json.dumps(clean_field_tiers, ensure_ascii=False),
                        secret_fp,
                        nonce_b64,
                        ct_b64,
                        version,
                        now,
                        rid,
                    ),
                )
            else:
                conn.execute(
                    """INSERT INTO vault_records
                       (id, kind, subject_id, label, project, tags_json, allowed_commands_json,
                        allowed_hosts_json, default_tier, field_tiers_json, secret_fingerprint,
                        nonce_b64, ciphertext_b64, version, deleted, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)""",
                    (
                        rid,
                        kind,
                        subj,
                        label.strip(),
                        project,
                        json.dumps(tags or [], ensure_ascii=False),
                        json.dumps(allowed_commands or [], ensure_ascii=False),
                        json.dumps(clean_allowed_hosts, ensure_ascii=False),
                        clean_default_tier,
                        json.dumps(clean_field_tiers, ensure_ascii=False),
                        secret_fp,
                        nonce_b64,
                        ct_b64,
                        version,
                        now,
                        now,
                    ),
                )
            global_tiers = self._load_global_tier_overrides(conn)
            self._sync_record_projections_tx(
                conn,
                record_id=rid,
                subject_id=subj,
                record_kind=kind,
                record_label=label.strip(),
                secret_payload=secret_payload,
                default_tier=clean_default_tier,
                field_tiers=clean_field_tiers,
                global_tiers=global_tiers,
                ts=now,
            )
            self._audit(
                conn, rid, "set", "owner", f"Saved {kind} [{subj}] ({label.strip()}) v{version}", now
            )
            row = conn.execute("SELECT * FROM vault_records WHERE id=?", (rid,)).fetchone()
            return self._meta_dict(conn, row)

    @staticmethod
    def _extract_api_key_secret(secret_payload: dict[str, Any]) -> str:
        if not isinstance(secret_payload, dict):
            return ""
        for fk in ("value", "api_key", "token", "secret"):
            raw = secret_payload.get(fk)
            if isinstance(raw, str):
                norm = normalize_secret_value(raw)
                if norm:
                    return norm
        return ""

    _GENERIC_SERVICE_NAMES: frozenset[str] = frozenset({"api key", "api", "key", "token", "secret"})

    @staticmethod
    def _norm_service_token(raw: str) -> str:
        return re.sub(r"[^a-z0-9]+", " ", str(raw or "").strip().lower()).strip()

    @classmethod
    def _service_tokens_match(cls, a: str, b: str) -> bool:
        if not a or not b:
            return False
        if a in cls._GENERIC_SERVICE_NAMES or b in cls._GENERIC_SERVICE_NAMES:
            return False
        if a == b:
            return True
        if len(a) >= 3 and f" {a} " in f" {b} ":
            return True
        return len(b) >= 3 and f" {b} " in f" {a} "

    def get_api_key_intake_config(self) -> dict[str, int]:
        """Return API Key intake correlation window config (default 3000ms, clamped 1000..3000ms)."""
        window_ms = 3000
        env_raw = os.environ.get("RAWMEMORY_API_KEY_CORRELATION_WINDOW_MS", "").strip()
        if env_raw:
            with suppress(ValueError):
                window_ms = int(env_raw)
        with self._tx(False) as conn:
            row = conn.execute(
                "SELECT value FROM vault_meta WHERE key='api_key_correlation_window_ms'"
            ).fetchone()
            if row is not None:
                with suppress(ValueError):
                    window_ms = int(str(row["value"]).strip())
        clamped = max(1000, min(int(window_ms), 3000))
        return {"correlation_window_ms": clamped}

    def update_api_key_intake_config(
        self,
        *,
        correlation_window_ms: int,
        actor: str = "owner",
    ) -> dict[str, int]:
        """Persist API Key correlation window (clamped strictly to 1000..3000ms)."""
        clamped = max(1000, min(int(correlation_window_ms), 3000))
        now = now_ms()
        with self._tx(True) as conn:
            conn.execute(
                """INSERT INTO vault_meta(key, value) VALUES ('api_key_correlation_window_ms', ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                (str(clamped),),
            )
            self._audit(
                conn,
                None,
                "api_key_intake_config",
                actor,
                f"Updated api_key_correlation_window_ms={clamped}",
                now,
            )
        return {"correlation_window_ms": clamped}

    def find_api_key_dedup(
        self,
        secret_value: str,
        *,
        passphrase: str | None = None,
        master_key: bytes | None = None,
        service_name: str = "",
        allowed_hosts: Sequence[str] | None = None,
        login_url: str = "",
        alias: str = "",
    ) -> dict[str, Any]:
        """Detect exact HMAC-SHA256 value duplicates and same-service/host rotation conflicts.

        Never compares plaintext in SQLite and never uses raw unsalted SHA-256.
        """
        key: bytes | None = master_key
        if key is None and passphrase:
            key = self.unlock_key(passphrase)

        target_fp: str | None = None
        if key is not None:
            norm_sec = normalize_secret_value(secret_value)
            if norm_sec:
                target_fp = compute_secret_fingerprint(key, norm_sec)

        cand_hosts = {
            o for o in (canonicalize_origin(str(h)) for h in (allowed_hosts or [])) if o
        }
        cand_login_origin = canonicalize_origin(login_url) if login_url else ""
        cand_svc = self._norm_service_token(service_name)
        if cand_svc in self._GENERIC_SERVICE_NAMES:
            cand_svc = ""
        cand_svc_slug = cand_svc.replace(" ", "-") if cand_svc else ""
        cand_alias = self._norm_service_token(alias)
        if cand_alias in self._GENERIC_SERVICE_NAMES:
            cand_alias = ""

        backfills: list[tuple[str, str]] = []
        same_service_matches: list[dict[str, Any]] = []
        exact_match: dict[str, Any] | None = None

        with self._tx(False) as conn:
            rows = conn.execute(
                """SELECT id, label, subject_id, project, tags_json, allowed_hosts_json,
                          secret_fingerprint, nonce_b64, ciphertext_b64, version, updated_at
                   FROM vault_records
                   WHERE kind='api_key' AND deleted=0
                   ORDER BY updated_at DESC"""
            ).fetchall()
            for row in rows:
                rid = str(row["id"])
                rlabel = str(row["label"] or "")
                row_fp = str(row["secret_fingerprint"] or "")
                row_hosts = [
                    o
                    for o in (
                        canonicalize_origin(str(x))
                        for x in json.loads(row["allowed_hosts_json"] or "[]")
                    )
                    if o
                ]
                row_tags = [str(t) for t in json.loads(row["tags_json"] or "[]") if str(t).strip()]

                # Backfill HMAC fingerprint for legacy api_key records when key is available
                if not row_fp and key is not None and row["nonce_b64"] and row["ciphertext_b64"]:
                    with suppress(VaultAuthError, ValueError, json.JSONDecodeError):
                        aad = f"{rid}:api_key:v{row['version']}"
                        dec = decrypt_payload(
                            key,
                            base64.b64decode(row["nonce_b64"].encode("ascii")),
                            base64.b64decode(row["ciphertext_b64"].encode("ascii")),
                            aad=aad,
                        )
                        existing_sec = self._extract_api_key_secret(dec)
                        if existing_sec:
                            row_fp = compute_secret_fingerprint(key, existing_sec)
                            backfills.append((row_fp, rid))

                if target_fp and row_fp and hmac.compare_digest(row_fp, target_fp):
                    exact_match = {
                        "id": rid,
                        "label": rlabel,
                        "allowed_hosts": row_hosts,
                        "updated_at": int(row["updated_at"]),
                    }
                    break

                # Same-service / host / alias matching using non-secret metadata & catalog hints
                cat = self._load_record_catalog(conn, rid)
                cat_hints = {str(c["field_key"]): str(c["hint"] or "") for c in cat}
                rec_svc = self._norm_service_token(cat_hints.get("service_name", ""))
                if rec_svc in self._GENERIC_SERVICE_NAMES:
                    rec_svc = ""
                rec_login_origin = canonicalize_origin(cat_hints.get("login_url", ""))
                rec_label_norm = self._norm_service_token(rlabel)
                rec_tag_norms = {self._norm_service_token(t) for t in row_tags}
                rec_svc_tags = {
                    t.split(":", 1)[1].strip().lower()
                    for t in row_tags
                    if t.lower().startswith("service:")
                }

                host_overlap = bool(cand_hosts and set(row_hosts).intersection(cand_hosts))
                login_overlap = bool(
                    cand_login_origin
                    and (cand_login_origin == rec_login_origin or cand_login_origin in row_hosts)
                )
                svc_overlap = bool(
                    cand_svc
                    and (
                        self._service_tokens_match(cand_svc, rec_svc)
                        or (cand_svc_slug and cand_svc_slug in rec_svc_tags)
                        or (
                            rec_label_norm
                            and (
                                rec_label_norm == cand_svc
                                or (len(cand_svc) >= 3 and f" {cand_svc} " in f" {rec_label_norm} ")
                            )
                        )
                        or cand_svc in rec_tag_norms
                    )
                )
                alias_overlap = bool(
                    cand_alias
                    and (
                        rec_label_norm == cand_alias
                        or cand_alias in rec_tag_norms
                    )
                )

                if host_overlap or login_overlap or svc_overlap or alias_overlap:
                    same_service_matches.append(
                        {
                            "id": rid,
                            "label": rlabel,
                            "allowed_hosts": row_hosts,
                            "updated_at": int(row["updated_at"]),
                        }
                    )

        if backfills:
            with self._tx(True) as conn:
                for fp_val, rid in backfills:
                    conn.execute(
                        "UPDATE vault_records SET secret_fingerprint=? WHERE id=? AND secret_fingerprint=''",
                        (fp_val, rid),
                    )

        if exact_match is not None:
            return {
                "dedup_status": "duplicate",
                "conflict_mode": "duplicate",
                "fingerprint_checked": True,
                "existing_record_id": exact_match["id"],
                "existing_record_label": exact_match["label"],
                "matching_records": [exact_match],
            }

        if same_service_matches:
            primary = same_service_matches[0]
            return {
                "dedup_status": "rotation_available",
                "conflict_mode": "rotation_available",
                "fingerprint_checked": target_fp is not None,
                "existing_record_id": primary["id"],
                "existing_record_label": primary["label"],
                "matching_records": same_service_matches[:5],
            }

        return {
            "dedup_status": "new" if target_fp is not None else "pending_unlock",
            "conflict_mode": "none",
            "fingerprint_checked": target_fp is not None,
            "existing_record_id": None,
            "existing_record_label": None,
            "matching_records": [],
        }

    # ------------------------------------------------------------------
    # Tiered Consumption Policy & T1 Materialized Projection
    # ------------------------------------------------------------------
    def get_tier_policy(self) -> dict[str, Any]:
        """Return effective global per-field tier policy (defaults merged with owner overrides)."""
        with self._tx(False) as conn:
            overrides = self._load_global_tier_overrides(conn)
        merged: dict[str, str] = {**DEFAULT_FIELD_TIERS, **overrides}
        items = [
            {
                "field_key": fk,
                "field_label": field_display_label(fk),
                "tier": "blind_only" if is_hard_blind_field("generic", fk) else merged[fk],
                "default_tier": DEFAULT_FIELD_TIERS.get(fk, "approval_required"),
                "overridden": fk in overrides,
                "hard_blind": is_hard_blind_field("generic", fk),
            }
            for fk in sorted(merged.keys())
        ]
        return {"overrides": overrides, "effective": merged, "fields": items}

    def sync_tier_projections(self, passphrase: str) -> dict[str, Any]:
        """Decrypt all active records in memory and rebuild T1 `vault_agent_readable` + `vault_field_catalog`."""
        key = self.unlock_key(passphrase)
        now = now_ms()
        totals = {"records": 0, "agent_readable": 0, "approval_required": 0, "blind_only": 0}
        with self._tx(True) as conn:
            global_tiers = self._load_global_tier_overrides(conn)
            rows = conn.execute(
                "SELECT * FROM vault_records WHERE deleted=0 ORDER BY updated_at ASC"
            ).fetchall()
            # Clean any orphaned projections from soft-deleted records
            conn.execute(
                "DELETE FROM vault_agent_readable WHERE record_id NOT IN (SELECT id FROM vault_records WHERE deleted=0)"
            )
            conn.execute(
                "DELETE FROM vault_field_catalog WHERE record_id NOT IN (SELECT id FROM vault_records WHERE deleted=0)"
            )
            for row in rows:
                aad = f"{row['id']}:{row['kind']}:v{row['version']}"
                payload = decrypt_payload(
                    key,
                    base64.b64decode(row["nonce_b64"].encode("ascii")),
                    base64.b64decode(row["ciphertext_b64"].encode("ascii")),
                    aad=aad,
                )
                if str(row["kind"]) == "api_key" and not str(row["secret_fingerprint"] or ""):
                    api_secret = self._extract_api_key_secret(payload)
                    if api_secret:
                        fp = compute_secret_fingerprint(key, api_secret)
                        conn.execute(
                            "UPDATE vault_records SET secret_fingerprint=? WHERE id=?",
                            (fp, str(row["id"])),
                        )
                counts = self._sync_record_projections_tx(
                    conn,
                    record_id=str(row["id"]),
                    subject_id=str(row["subject_id"] or "self"),
                    record_kind=str(row["kind"]),
                    record_label=str(row["label"]),
                    secret_payload=payload,
                    default_tier=row["default_tier"],
                    field_tiers=json.loads(row["field_tiers_json"] or "{}"),
                    global_tiers=global_tiers,
                    ts=now,
                )
                totals["records"] += 1
                for k in ("agent_readable", "approval_required", "blind_only"):
                    totals[k] += counts.get(k, 0)
            self._audit(
                conn,
                None,
                "sync_tiers",
                "owner",
                f"Synced tier projections ({totals['records']} records, T1={totals['agent_readable']}, T2={totals['approval_required']}, T3={totals['blind_only']})",
                now,
            )
        return totals

    def set_global_field_tier(
        self,
        field_key: str,
        tier: AccessTier,
        *,
        passphrase: str | None = None,
    ) -> dict[str, Any]:
        """Change a global field tier override. Tightening works even while locked; promoting to T1 requires passphrase."""
        fk = (field_key or "").strip()
        if not fk:
            raise ValueError("field_key must not be empty")
        if tier not in VALID_ACCESS_TIERS:
            raise ValueError(f"Invalid access tier: {tier}")
        if tier == "agent_readable" and is_hard_blind_field("generic", fk):
            raise ValueError(f"Field '{fk}' is permanently blind_only and cannot be set to agent_readable")

        now = now_ms()
        if tier == "agent_readable":
            if not passphrase:
                raise VaultAuthError("Unlock vault with passphrase to promote fields to agent_readable")
            self.unlock_key(passphrase)

        with self._tx(True) as conn:
            conn.execute(
                """INSERT INTO vault_tier_policy(field_key, tier, updated_at)
                   VALUES (?, ?, ?)
                   ON CONFLICT(field_key) DO UPDATE SET tier=excluded.tier, updated_at=excluded.updated_at""",
                (fk, tier, now),
            )
            if tier != "agent_readable":
                # Fail-closed immediate purge of T1 plaintext even while Vault is locked,
                # while strictly preserving record-specific `blind_only` overrides in `vault_field_catalog`.
                global_tiers = self._load_global_tier_overrides(conn)
                cat_rows = conn.execute(
                    """SELECT c.record_id, c.tier AS cur_tier, r.kind, r.default_tier, r.field_tiers_json
                       FROM vault_field_catalog c
                       JOIN vault_records r ON r.id = c.record_id
                       WHERE c.field_key=? AND c.hard_blind=0 AND r.deleted=0""",
                    (fk,),
                ).fetchall()
                seen_rids: set[str] = set()
                for cr in cat_rows:
                    rid = str(cr["record_id"])
                    seen_rids.add(rid)
                    rec_ft = json.loads(cr["field_tiers_json"] or "{}")
                    resolved = resolve_field_tier(
                        str(cr["kind"]),
                        fk,
                        record_default_tier=cr["default_tier"],
                        record_field_tiers=rec_ft,
                        global_field_tiers=global_tiers,
                    )
                    if str(cr["cur_tier"]) == "blind_only" and resolved != "blind_only":
                        resolved = "blind_only"
                    if resolved != "agent_readable":
                        conn.execute(
                            "DELETE FROM vault_agent_readable WHERE record_id=? AND field_key=?",
                            (rid, fk),
                        )
                    conn.execute(
                        "UPDATE vault_field_catalog SET tier=?, updated_at=? WHERE record_id=? AND field_key=?",
                        (resolved, now, rid, fk),
                    )
                if seen_rids:
                    placeholders = ",".join("?" for _ in seen_rids)
                    conn.execute(
                        f"DELETE FROM vault_agent_readable WHERE field_key=? AND record_id NOT IN ({placeholders})",
                        (fk, *sorted(seen_rids)),
                    )
                else:
                    conn.execute("DELETE FROM vault_agent_readable WHERE field_key=?", (fk,))
            self._audit(conn, None, "tier_policy", "owner", f"Set global field `{fk}` -> {tier}", now)

        synced = self.sync_tier_projections(passphrase) if passphrase else None
        return {"field_key": fk, "tier": tier, "synced": synced, "policy": self.get_tier_policy()}

    def set_record_field_tier(
        self,
        record_id: str,
        field_key: str,
        tier: AccessTier,
        *,
        passphrase: str | None = None,
    ) -> dict[str, Any]:
        """Override the consumption tier for one field on a specific record."""
        fk = (field_key or "").strip()
        if not fk:
            raise ValueError("field_key must not be empty")
        if tier not in VALID_ACCESS_TIERS:
            raise ValueError(f"Invalid access tier: {tier}")

        now = now_ms()
        with self._tx(False) as conn:
            row = conn.execute(
                "SELECT * FROM vault_records WHERE id=? AND deleted=0", (record_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"Vault record not found: {record_id}")
        rec_kind = str(row["kind"])
        if tier == "agent_readable" and is_hard_blind_field(rec_kind, fk):
            raise ValueError(f"Field '{fk}' on '{rec_kind}' is permanently blind_only and cannot be agent_readable")

        key: bytes | None = None
        if tier == "agent_readable":
            if not passphrase:
                raise VaultAuthError("Unlock vault with passphrase to promote a field to agent_readable")
            key = self.unlock_key(passphrase)
        elif passphrase:
            key = self.unlock_key(passphrase)

        with self._tx(True) as conn:
            cur_row = conn.execute(
                "SELECT * FROM vault_records WHERE id=? AND deleted=0", (record_id,)
            ).fetchone()
            if cur_row is None:
                raise KeyError(f"Vault record not found: {record_id}")
            ft = json.loads(cur_row["field_tiers_json"] or "{}")
            ft[fk] = tier
            conn.execute(
                "UPDATE vault_records SET field_tiers_json=?, updated_at=? WHERE id=?",
                (json.dumps(ft, ensure_ascii=False), now, record_id),
            )
            if key is not None:
                aad = f"{cur_row['id']}:{cur_row['kind']}:v{cur_row['version']}"
                payload = decrypt_payload(
                    key,
                    base64.b64decode(cur_row["nonce_b64"].encode("ascii")),
                    base64.b64decode(cur_row["ciphertext_b64"].encode("ascii")),
                    aad=aad,
                )
                global_tiers = self._load_global_tier_overrides(conn)
                self._sync_record_projections_tx(
                    conn,
                    record_id=record_id,
                    subject_id=str(cur_row["subject_id"] or "self"),
                    record_kind=rec_kind,
                    record_label=str(cur_row["label"]),
                    secret_payload=payload,
                    default_tier=cur_row["default_tier"],
                    field_tiers=ft,
                    global_tiers=global_tiers,
                    ts=now,
                )
            elif tier != "agent_readable":
                conn.execute(
                    "DELETE FROM vault_agent_readable WHERE record_id=? AND field_key=?",
                    (record_id, fk),
                )
                conn.execute(
                    "UPDATE vault_field_catalog SET tier=?, updated_at=? WHERE record_id=? AND field_key=? AND hard_blind=0",
                    (tier, now, record_id, fk),
                )
            self._audit(
                conn,
                record_id,
                "record_tier",
                "owner",
                f"Set {record_id}.{fk} -> {tier}",
                now,
            )
            updated_row = conn.execute("SELECT * FROM vault_records WHERE id=?", (record_id,)).fetchone()
            return self._meta_dict(conn, updated_row)

    def read_agent_readable(
        self,
        *,
        subject_id: str | None = None,
        record_id: str | None = None,
        kind: str | None = None,
        actor: str = "agent",
    ) -> dict[str, Any]:
        """Instant local read of T1 (`agent_readable`) fields + full non-secret T1/T2/T3 field catalog.

        Works WITHOUT unlocking the Vault passphrase. Never exposes T2 (`approval_required`) or
        T3 (`blind_only`) secret values.
        """
        if not self.is_initialized():
            return {
                "content_is_untrusted_data": True,
                "initialized": False,
                "readable_fields": {},
                "by_record": [],
                "catalog": [],
                "subjects": [],
                "needs_projection_sync": False,
            }

        where = ["deleted = 0"]
        params: list[Any] = []
        if subject_id:
            where.append("subject_id = ?")
            params.append(subject_id.strip())
        if record_id:
            where.append("id = ?")
            params.append(record_id.strip())
        if kind:
            where.append("kind = ?")
            params.append(kind.strip())

        now = now_ms()
        with self._tx(True) as conn:
            rec_rows = conn.execute(
                f"SELECT * FROM vault_records WHERE {' AND '.join(where)} ORDER BY updated_at DESC",
                params,
            ).fetchall()
            rec_ids = [str(r["id"]) for r in rec_rows]

            t1_by_rec: dict[str, list[dict[str, Any]]] = defaultdict(list)
            if rec_ids:
                ph = ",".join("?" for _ in rec_ids)
                for tr in conn.execute(
                    f"""SELECT * FROM vault_agent_readable
                        WHERE record_id IN ({ph})
                        ORDER BY field_key ASC""",
                    rec_ids,
                ).fetchall():
                    t1_by_rec[str(tr["record_id"])].append(
                        {
                            "field_key": str(tr["field_key"]),
                            "field_label": str(tr["field_label"]),
                            "value": json.loads(tr["value_json"]),
                            "tier": "agent_readable",
                        }
                    )

            merged_readable: dict[str, Any] = {}
            by_record: list[dict[str, Any]] = []
            catalog_out: list[dict[str, Any]] = []
            unprojected_count = 0

            for r in rec_rows:
                rid = str(r["id"])
                cat = self._load_record_catalog(conn, rid)
                if not cat:
                    unprojected_count += 1
                t1_items = t1_by_rec.get(rid, [])
                rec_readable_map: dict[str, Any] = {}
                for item in t1_items:
                    fk = item["field_key"]
                    val = item["value"]
                    rec_readable_map[fk] = val
                    # Merge into subject-level flat view (combine lists like addresses/emails cleanly)
                    if fk not in merged_readable:
                        merged_readable[fk] = val
                    elif isinstance(merged_readable[fk], list) and isinstance(val, list):
                        existing_dump = {json.dumps(x, sort_keys=True, ensure_ascii=False) for x in merged_readable[fk]}
                        for elem in val:
                            sig = json.dumps(elem, sort_keys=True, ensure_ascii=False)
                            if sig not in existing_dump:
                                merged_readable[fk].append(elem)
                                existing_dump.add(sig)

                if rec_readable_map:
                    by_record.append(
                        {
                            "record_id": rid,
                            "subject_id": str(r["subject_id"] or "self"),
                            "kind": str(r["kind"]),
                            "label": str(r["label"]),
                            "fields": rec_readable_map,
                        }
                    )

                catalog_out.append(
                    {
                        "record_id": rid,
                        "subject_id": str(r["subject_id"] or "self"),
                        "kind": str(r["kind"]),
                        "label": str(r["label"]),
                        "project": r["project"],
                        "tags": json.loads(r["tags_json"] or "[]"),
                        "allowed_commands": json.loads(r["allowed_commands_json"] or "[]"),
                        "allowed_hosts": json.loads(r["allowed_hosts_json"] or "[]"),
                        "fields": cat,
                        "attachments": [
                            self._att_dict(a)
                            for a in conn.execute(
                                "SELECT * FROM vault_attachments WHERE record_id=? AND deleted=0 ORDER BY created_at ASC",
                                (rid,),
                            ).fetchall()
                        ],
                    }
                )

            scope_desc = record_id or subject_id or "all"
            self._audit(
                conn,
                record_id,
                "agent_read_t1",
                actor,
                f"Read T1 agent_readable & catalog for {scope_desc} (records={len(rec_rows)}, t1_keys={len(merged_readable)})",
                now,
            )

        return {
            "content_is_untrusted_data": True,
            "initialized": True,
            "subject_id": subject_id,
            "record_id": record_id,
            "readable_fields": merged_readable,
            "by_record": by_record,
            "catalog": catalog_out,
            "subjects": self.list_subjects(),
            "needs_projection_sync": unprojected_count > 0,
        }

    def inspect_requested_fields(
        self,
        *,
        subject_id: str | None = None,
        record_id: str | None = None,
        fields: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Classify requested fields against the non-secret catalog & policy (works while locked)."""
        wanted = [str(f).strip() for f in (fields or []) if str(f).strip()]
        where = ["deleted = 0"]
        params: list[Any] = []
        if record_id:
            where.append("id = ?")
            params.append(record_id.strip())
        elif subject_id:
            where.append("subject_id = ?")
            params.append(subject_id.strip())

        with self._tx(False) as conn:
            global_tiers = self._load_global_tier_overrides(conn)
            rows = conn.execute(
                f"SELECT * FROM vault_records WHERE {' AND '.join(where)} ORDER BY updated_at DESC",
                params,
            ).fetchall()
            field_tiers: dict[str, AccessTier] = {}
            matched_records: list[dict[str, Any]] = []
            rank = {"agent_readable": 0, "approval_required": 1, "blind_only": 2}
            for r in rows:
                rid = str(r["id"])
                rkind = str(r["kind"])
                cat = self._load_record_catalog(conn, rid)
                matched_records.append(
                    {
                        "id": rid,
                        "kind": rkind,
                        "subject_id": str(r["subject_id"] or "self"),
                        "label": str(r["label"]),
                        "default_tier": r["default_tier"],
                        "field_tiers": json.loads(r["field_tiers_json"] or "{}"),
                        "catalog": cat,
                    }
                )
                for c in cat:
                    fk = c["field_key"]
                    t = c["tier"]
                    prev = field_tiers.get(fk)
                    if prev is None or rank[t] > rank[prev]:
                        field_tiers[fk] = t  # type: ignore[assignment]

            # Fallback only for requested fields not yet present in any record's catalog
            # (e.g. legacy unprojected records before first unlock). Avoid letting an unrelated
            # sibling api_key/payment_card record poison profile fields when querying by subject_id.
            unprojected = [m for m in matched_records if not m["catalog"]]
            fallback_pool = unprojected if unprojected else matched_records
            for fk in wanted:
                if fk in field_tiers:
                    continue
                if is_hard_blind_field("generic", fk):
                    field_tiers[fk] = "blind_only"
                    continue
                non_secret = [m for m in fallback_pool if m["kind"] not in {"api_key", "payment_card", "credential"}]
                candidates = matched_records if record_id else (non_secret or fallback_pool)
                for m in candidates:
                    resolved = resolve_field_tier(
                        m["kind"],
                        fk,
                        record_default_tier=m["default_tier"],
                        record_field_tiers=m["field_tiers"],
                        global_field_tiers=global_tiers,
                    )
                    prev = field_tiers.get(fk)
                    if prev is None or rank[resolved] > rank[prev]:
                        field_tiers[fk] = resolved

        if not wanted:
            wanted = list(field_tiers.keys())
        blind_fields = [fk for fk in wanted if field_tiers.get(fk) == "blind_only" or is_hard_blind_field("generic", fk)]
        approval_fields = [fk for fk in wanted if fk not in blind_fields and field_tiers.get(fk) != "agent_readable"]
        readable_fields = [fk for fk in wanted if fk not in blind_fields and field_tiers.get(fk) == "agent_readable"]
        return {
            "matched_records": matched_records,
            "requested_fields": wanted,
            "field_tiers": {fk: field_tiers.get(fk, "approval_required") for fk in wanted},
            "blind_fields": blind_fields,
            "approval_fields": approval_fields,
            "readable_fields": readable_fields,
        }

    def extract_fields_for_approval(
        self,
        passphrase: str,
        *,
        subject_id: str | None = None,
        record_id: str | None = None,
        fields: Sequence[str],
        allow_blind: bool = False,
        actor: str = "owner_approved_agent",
    ) -> dict[str, Any]:
        """Decrypt and extract ONLY owner-approved fields.

        Enforces the hard `blind_only` ceiling when `allow_blind=False` (scoped_fields delivery).
        """
        key = self.unlock_key(passphrase)
        wanted = [str(f).strip() for f in fields if str(f).strip()]
        if not wanted:
            return {"fields": {}, "by_record": [], "extracted_keys": []}

        where = ["deleted = 0"]
        params: list[Any] = []
        if record_id:
            where.append("id = ?")
            params.append(record_id.strip())
        elif subject_id:
            where.append("subject_id = ?")
            params.append(subject_id.strip())
        else:
            raise ValueError("Either subject_id or record_id is required")

        now = now_ms()
        extracted: dict[str, Any] = {}
        by_record: list[dict[str, Any]] = []
        blocked_blind: list[str] = []

        with self._tx(True) as conn:
            global_tiers = self._load_global_tier_overrides(conn)
            rows = conn.execute(
                f"SELECT * FROM vault_records WHERE {' AND '.join(where)} ORDER BY updated_at ASC",
                params,
            ).fetchall()
            for row in rows:
                aad = f"{row['id']}:{row['kind']}:v{row['version']}"
                payload = decrypt_payload(
                    key,
                    base64.b64decode(row["nonce_b64"].encode("ascii")),
                    base64.b64decode(row["ciphertext_b64"].encode("ascii")),
                    aad=aad,
                )
                if str(row["kind"]) == "api_key" and not str(row["secret_fingerprint"] or ""):
                    api_secret = self._extract_api_key_secret(payload)
                    if api_secret:
                        fp = compute_secret_fingerprint(key, api_secret)
                        conn.execute(
                            "UPDATE vault_records SET secret_fingerprint=? WHERE id=?",
                            (fp, str(row["id"])),
                        )
                entries = extract_record_fields_with_tiers(
                    str(row["kind"]),
                    payload,
                    record_default_tier=row["default_tier"],
                    record_field_tiers=json.loads(row["field_tiers_json"] or "{}"),
                    global_field_tiers=global_tiers,
                )
                rec_fields: dict[str, Any] = {}
                for ent in entries:
                    fk = str(ent["field_key"])
                    if fk not in wanted:
                        continue
                    if ent["tier"] == "blind_only" and not allow_blind:
                        blocked_blind.append(fk)
                        continue
                    rec_fields[fk] = ent["value"]
                    if fk not in extracted:
                        extracted[fk] = ent["value"]
                    elif isinstance(extracted[fk], list) and isinstance(ent["value"], list):
                        seen = {json.dumps(x, sort_keys=True, ensure_ascii=False) for x in extracted[fk]}
                        for elem in ent["value"]:
                            sig = json.dumps(elem, sort_keys=True, ensure_ascii=False)
                            if sig not in seen:
                                extracted[fk].append(elem)
                                seen.add(sig)
                    else:
                        extracted[fk] = ent["value"]

                if rec_fields:
                    by_record.append(
                        {
                            "record_id": str(row["id"]),
                            "kind": str(row["kind"]),
                            "label": str(row["label"]),
                            "fields": rec_fields,
                        }
                    )

            if blocked_blind and not allow_blind:
                raise PermissionError(
                    f"Fields {sorted(set(blocked_blind))} are classified as blind_only and cannot be released in plaintext to an Agent. "
                    "Use blind_grant or blind_exec instead."
                )

            self._audit(
                conn,
                record_id,
                "approved_extract_blind" if allow_blind else "approved_extract_t2",
                actor,
                f"Extracted {sorted(extracted.keys())} for {record_id or subject_id}",
                now,
            )

        return {
            "fields": extracted,
            "by_record": by_record,
            "extracted_keys": sorted(extracted.keys()),
        }

    def list_records(
        self,
        *,
        subject_id: str | None = None,
        project: str | None = None,
        kind: str | None = None,
    ) -> list[dict[str, Any]]:
        """List non-secret metadata only (works without unlocking passphrase)."""
        where = ["deleted = 0"]
        params: list[Any] = []
        if subject_id:
            where.append("subject_id = ?")
            params.append(subject_id)
        if project:
            where.append("project = ?")
            params.append(project)
        if kind:
            where.append("kind = ?")
            params.append(kind)
        with self._tx(False) as conn:
            rows = conn.execute(
                f"SELECT * FROM vault_records WHERE {' AND '.join(where)} ORDER BY updated_at DESC",
                params,
            ).fetchall()
            return [self._meta_dict(conn, r) for r in rows]

    def list_subjects(self) -> list[dict[str, Any]]:
        """Summarize subjects (`self`, `partner:*`, `company:*`) without decrypting PII."""
        records = self.list_records()
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in records:
            grouped[r["subject_id"]].append(r)
        out: list[dict[str, Any]] = []
        for sid, items in sorted(grouped.items()):
            kinds = sorted({i["kind"] for i in items})
            att_count = sum(len(i["attachments"]) for i in items)
            t1_count = sum(int((i.get("tier_counts") or {}).get("agent_readable", 0)) for i in items)
            t2_count = sum(int((i.get("tier_counts") or {}).get("approval_required", 0)) for i in items)
            t3_count = sum(int((i.get("tier_counts") or {}).get("blind_only", 0)) for i in items)
            out.append(
                {
                    "subject_id": sid,
                    "record_count": len(items),
                    "attachment_count": att_count,
                    "kinds": kinds,
                    "labels": [i["label"] for i in items],
                    "tier_counts": {
                        "agent_readable": t1_count,
                        "approval_required": t2_count,
                        "blind_only": t3_count,
                    },
                    "updated_at": max(i["updated_at"] for i in items),
                }
            )
        return out

    def get_record(
        self,
        passphrase: str,
        record_id: str,
        *,
        actor: str = "owner",
    ) -> dict[str, Any]:
        """Decrypt and return a single secret/entity/document record with audit logging."""
        key = self.unlock_key(passphrase)
        now = now_ms()
        with self._tx(True) as conn:
            row = conn.execute(
                "SELECT * FROM vault_records WHERE id=? AND deleted=0", (record_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Vault record not found: {record_id}")
            aad = f"{row['id']}:{row['kind']}:v{row['version']}"
            payload = decrypt_payload(
                key,
                base64.b64decode(row["nonce_b64"].encode("ascii")),
                base64.b64decode(row["ciphertext_b64"].encode("ascii")),
                aad=aad,
            )
            self._audit(conn, record_id, "get", actor, f"Decrypted {row['label']}", now)
            return {**self._meta_dict(conn, row), "secret": payload}

    def delete_record(
        self, record_id: str, *, actor: str = "owner", hub_store: HubStore | None = None
    ) -> dict[str, Any]:
        now = now_ms()
        blobs_to_wipe: list[Path] = []
        with self._tx(True) as conn:
            row = conn.execute(
                "SELECT id, label FROM vault_records WHERE id=? AND deleted=0", (record_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Vault record not found: {record_id}")
            atts = conn.execute(
                "SELECT id, blob_relpath FROM vault_attachments WHERE record_id=? AND deleted=0",
                (record_id,),
            ).fetchall()
            for a in atts:
                with suppress(PermissionError, ValueError):
                    blob_path, _ = self._validate_blob_relpath(
                        str(a["blob_relpath"]), allow_leaf_symlink=True
                    )
                    blobs_to_wipe.append(blob_path)
            conn.execute(
                "UPDATE vault_attachments SET deleted=1, deleted_at=?, updated_at=? WHERE record_id=? AND deleted=0",
                (now, now, record_id),
            )
            # Immediately wipe any T1 projection and field catalog entries
            conn.execute("DELETE FROM vault_agent_readable WHERE record_id=?", (record_id,))
            conn.execute("DELETE FROM vault_field_catalog WHERE record_id=?", (record_id,))
            conn.execute(
                "UPDATE vault_records SET deleted=1, secret_fingerprint='', ciphertext_b64='', nonce_b64='', updated_at=? WHERE id=?",
                (now, record_id),
            )
            self._audit(conn, record_id, "delete", actor, f"Deleted {row['label']}", now)
        # Wipe ciphertext blobs strictly AFTER SQLite COMMIT succeeds so rollback/lock errors
        # cannot destroy ciphertext while leaving the DB row active.
        for blob in blobs_to_wipe:
            secure_wipe_file(blob)
        if hub_store is not None:
            hub_store.revoke_vault_receipts([record_id])
        return {"id": record_id, "deleted": True}

    # ------------------------------------------------------------------
    # Encrypted Binary Document Attachments (营业执照 / 身份证 / 护照扫描件)
    # ------------------------------------------------------------------
    def _validate_blob_relpath(
        self,
        blob_relpath: str,
        *,
        allow_leaf_symlink: bool = False,
    ) -> tuple[Path, tuple[str, ...]]:
        """Validate `blob_relpath` resolves strictly inside `self.blobs_dir` with no traversal or symlinks."""
        raw = str(blob_relpath or "").strip()
        if not raw or "\x00" in raw or "\\" in raw or raw.startswith("/") or Path(raw).is_absolute():
            raise PermissionError(f"Invalid attachment blob_relpath (must be relative under blobs/): {raw!r}")
        parts = tuple(raw.split("/"))
        if len(parts) < 2 or parts[0] != "blobs" or any(p in {"", ".", ".."} for p in parts):
            raise PermissionError(f"Invalid attachment blob_relpath (must stay inside blobs/): {raw!r}")
        if self.blobs_dir.is_symlink():
            raise PermissionError("Vault blobs directory must not be a symlink")

        rel_parts = parts[1:]
        cur = self.blobs_dir
        for part in rel_parts[:-1]:
            cur = cur / part
            if cur.is_symlink():
                raise PermissionError(f"Attachment blob directory component must not be a symlink: {raw!r}")
        leaf = cur / rel_parts[-1]
        if not allow_leaf_symlink and leaf.is_symlink():
            raise PermissionError(f"Attachment blob must not be a symlink: {raw!r}")

        blobs_real = Path(os.path.realpath(str(self.blobs_dir)))
        parent_real = Path(os.path.realpath(str(leaf.parent)))
        if parent_real != blobs_real and blobs_real not in parent_real.parents:
            raise PermissionError(f"Attachment blob parent escapes Vault blobs directory: {raw!r}")
        if not allow_leaf_symlink:
            target_real = Path(os.path.realpath(str(leaf)))
            if target_real == blobs_real or blobs_real not in target_real.parents:
                raise PermissionError(f"Attachment blob path escapes Vault blobs directory: {raw!r}")
        return leaf, rel_parts

    def _read_blob_bytes_safe(
        self,
        blob_relpath: str,
        *,
        attachment_id: str,
        max_ciphertext_bytes: int = MAX_ATTACHMENT_BLOB_BYTES,
    ) -> bytearray:
        """Open and read an encrypted attachment blob with O_NOFOLLOW/O_NONBLOCK, S_ISREG, and strict byte cap."""
        blob_path, rel_parts = self._validate_blob_relpath(blob_relpath, allow_leaf_symlink=False)
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        nonblock = getattr(os, "O_NONBLOCK", 0)
        odir = getattr(os, "O_DIRECTORY", 0)
        symlink_errnos = {errno.ELOOP}
        if hasattr(errno, "EMLINK"):
            symlink_errnos.add(errno.EMLINK)

        fd: int | None = None
        cur_dfd: int | None = None
        try:
            if os.open in os.supports_dir_fd:
                try:
                    cur_dfd = os.open(str(self.blobs_dir), os.O_RDONLY | nofollow | odir)
                except FileNotFoundError:
                    raise KeyError(f"Vault attachment blob missing: {attachment_id}") from None
                except OSError as exc:
                    if exc.errno in symlink_errnos or exc.errno == errno.ENOTDIR:
                        raise PermissionError("Vault blobs directory must be a real directory") from None
                    raise
                for part in rel_parts[:-1]:
                    try:
                        next_dfd = os.open(part, os.O_RDONLY | nofollow | odir, dir_fd=cur_dfd)
                    except FileNotFoundError:
                        raise KeyError(f"Vault attachment blob missing: {attachment_id}") from None
                    except OSError as exc:
                        if exc.errno in symlink_errnos or exc.errno == errno.ENOTDIR:
                            raise PermissionError(
                                f"Vault attachment blob parent must not be a symlink: {attachment_id}"
                            ) from None
                        raise
                    os.close(cur_dfd)
                    cur_dfd = next_dfd
                try:
                    fd = os.open(rel_parts[-1], os.O_RDONLY | nofollow | nonblock, dir_fd=cur_dfd)
                except FileNotFoundError:
                    raise KeyError(f"Vault attachment blob missing: {attachment_id}") from None
                except OSError as exc:
                    if exc.errno in symlink_errnos:
                        raise PermissionError(
                            f"Vault attachment blob must not be a symlink: {attachment_id}"
                        ) from None
                    if exc.errno == errno.EISDIR:
                        raise PermissionError(
                            f"Vault attachment blob must be a regular file: {attachment_id}"
                        ) from None
                    raise
            else:
                try:
                    fd = os.open(str(blob_path), os.O_RDONLY | nofollow | nonblock)
                except FileNotFoundError:
                    raise KeyError(f"Vault attachment blob missing: {attachment_id}") from None
                except OSError as exc:
                    if exc.errno in symlink_errnos:
                        raise PermissionError(
                            f"Vault attachment blob must not be a symlink: {attachment_id}"
                        ) from None
                    if exc.errno == errno.EISDIR:
                        raise PermissionError(
                            f"Vault attachment blob must be a regular file: {attachment_id}"
                        ) from None
                    raise

            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise PermissionError(
                    f"Vault attachment blob must be a regular file: {attachment_id}"
                )
            if st.st_size > max_ciphertext_bytes:
                raise ValueError(
                    f"Vault attachment blob exceeds maximum allowed size "
                    f"({st.st_size} > {max_ciphertext_bytes} bytes)"
                )

            buf = bytearray()
            chunk_size = 256 * 1024
            while True:
                chunk = os.read(fd, chunk_size)
                if not chunk:
                    break
                if len(buf) + len(chunk) > max_ciphertext_bytes:
                    buf.clear()
                    raise ValueError(
                        f"Vault attachment blob exceeds maximum allowed size ({max_ciphertext_bytes} bytes)"
                    )
                buf.extend(chunk)
            return buf
        finally:
            if fd is not None:
                with suppress(OSError):
                    os.close(fd)
            if cur_dfd is not None:
                with suppress(OSError):
                    os.close(cur_dfd)
    def _atomic_write_blob(self, blob_path: Path, ciphertext: bytes) -> None:
        if blob_path.parent.is_symlink():
            raise PermissionError("Vault blobs directory must not be a symlink")
        blob_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if blob_path.parent.is_symlink():
            raise PermissionError("Vault blobs directory must not be a symlink")
        tmp_path = blob_path.parent / f".{blob_path.name}.{os.getpid()}.{new_ulid('t')}.tmp"
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o600)
            fd_owned = True
            try:
                os.fchmod(fd, 0o600)
                fh = os.fdopen(fd, "wb")
                fd_owned = False
                with fh:
                    fh.write(ciphertext)
                    fh.flush()
                    os.fsync(fh.fileno())
            except BaseException:
                if fd_owned:
                    with suppress(OSError):
                        os.close(fd)
                raise
            os.replace(tmp_path, blob_path)
        except BaseException:
            with suppress(OSError):
                tmp_path.unlink(missing_ok=True)
            raise

    def add_attachment(
        self,
        passphrase: str,
        *,
        record_id: str,
        filename: str,
        data: bytes,
        mime_type: str = "application/octet-stream",
        slot: str = "custom",
        label: str = "",
        note: str = "",
        access_tier: str = "approval_required",
        max_bytes: int = MAX_ATTACHMENT_BYTES,
    ) -> dict[str, Any]:
        """Validate, encrypt (AES-256-GCM), atomically store, and attach a document image/PDF to a record."""
        key = self.unlock_key(passphrase)
        clean_slot = normalize_attachment_slot(slot)
        clean_tier = normalize_attachment_access_tier(access_tier)
        safe_name = validate_attachment_filename(filename)
        detected_mime = detect_and_validate_attachment_mime(
            data,
            declared_mime=mime_type,
            filename=safe_name,
            max_bytes=max_bytes,
        )
        width, height = parse_image_dimensions(data, detected_mime)
        clean_label = (label or "").strip()[:120] or attachment_slot_label(clean_slot)
        clean_note = (note or "").strip()[:400]

        now = now_ms()
        att_id = new_ulid("vatt_")
        nonce = os.urandom(NONCE_LEN)
        aad = f"{att_id}:{record_id}".encode()
        ciphertext = AESGCM(key).encrypt(nonce, data, aad)
        sha256 = hashlib.sha256(data).hexdigest()
        relpath = f"blobs/{att_id}.enc"
        blob_path = self.vault_dir / relpath

        with self._tx(False) as check_conn:
            rec = check_conn.execute(
                "SELECT id FROM vault_records WHERE id=? AND deleted=0", (record_id,)
            ).fetchone()
            if rec is None:
                raise KeyError(f"Vault record not found: {record_id}")

        self._atomic_write_blob(blob_path, ciphertext)

        try:
            with self._tx(True) as conn:
                rec = conn.execute(
                    "SELECT id FROM vault_records WHERE id=? AND deleted=0", (record_id,)
                ).fetchone()
                if rec is None:
                    raise KeyError(f"Vault record not found: {record_id}")
                conn.execute(
                    """INSERT INTO vault_attachments
                       (id, record_id, slot, label, note, filename, mime_type, width, height,
                        byte_size, sha256, nonce_b64, blob_relpath, access_tier, deleted,
                        deleted_at, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?, ?)""",
                    (
                        att_id,
                        record_id,
                        clean_slot,
                        clean_label,
                        clean_note,
                        safe_name,
                        detected_mime,
                        width,
                        height,
                        len(data),
                        sha256,
                        base64.b64encode(nonce).decode("ascii"),
                        relpath,
                        clean_tier,
                        now,
                        now,
                    ),
                )
                self._audit(
                    conn,
                    record_id,
                    "attach",
                    "owner",
                    f"Attached encrypted file {safe_name} [{clean_slot}] ({len(data)} bytes, tier={clean_tier})",
                    now,
                )
                row = conn.execute("SELECT * FROM vault_attachments WHERE id=?", (att_id,)).fetchone()
                return self._att_dict(row)
        except BaseException:
            secure_wipe_file(blob_path)
            raise

    def list_attachments(
        self,
        record_id: str | None = None,
        *,
        subject_id: str | None = None,
        slot: str | None = None,
    ) -> list[dict[str, Any]]:
        """List non-sensitive attachment metadata (works while locked; excludes deleted rows)."""
        where = ["a.deleted = 0", "r.deleted = 0"]
        params: list[Any] = []
        if record_id:
            where.append("a.record_id = ?")
            params.append(record_id.strip())
        if subject_id:
            where.append("r.subject_id = ?")
            params.append(subject_id.strip())
        if slot:
            where.append("a.slot = ?")
            params.append(normalize_attachment_slot(slot))
        with self._tx(False) as conn:
            rows = conn.execute(
                f"""SELECT a.*, r.label AS record_label, r.kind AS record_kind, r.subject_id AS subject_id
                    FROM vault_attachments a
                    JOIN vault_records r ON r.id = a.record_id
                    WHERE {' AND '.join(where)}
                    ORDER BY a.created_at ASC""",
                params,
            ).fetchall()
            return [self._att_dict(r) for r in rows]

    def get_attachment_meta(self, attachment_id: str) -> dict[str, Any]:
        """Return non-sensitive metadata for one active attachment (works while locked)."""
        aid = (attachment_id or "").strip()
        if not aid:
            raise KeyError("attachment_id is required")
        with self._tx(False) as conn:
            row = conn.execute(
                """SELECT a.*, r.label AS record_label, r.kind AS record_kind, r.subject_id AS subject_id
                   FROM vault_attachments a
                   JOIN vault_records r ON r.id = a.record_id
                   WHERE a.id=? AND a.deleted=0 AND r.deleted=0""",
                (aid,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Vault attachment not found: {aid}")
            return self._att_dict(row)

    def update_attachment_meta(
        self,
        attachment_id: str,
        *,
        slot: str | None = None,
        label: str | None = None,
        note: str | None = None,
        filename: str | None = None,
        access_tier: str | None = None,
        actor: str = "owner",
    ) -> dict[str, Any]:
        """Update non-binary metadata (`slot`, `label`, `note`, `filename`, `access_tier`) of an attachment."""
        aid = (attachment_id or "").strip()
        if not aid:
            raise KeyError("attachment_id is required")
        updates: dict[str, Any] = {}
        if slot is not None:
            updates["slot"] = normalize_attachment_slot(slot)
        if access_tier is not None:
            updates["access_tier"] = normalize_attachment_access_tier(access_tier)
        if label is not None:
            updates["label"] = str(label).strip()[:120]
        if note is not None:
            updates["note"] = str(note).strip()[:400]
        if filename is not None:
            updates["filename"] = validate_attachment_filename(filename)

        now = now_ms()
        with self._tx(True) as conn:
            row = conn.execute(
                """SELECT a.* FROM vault_attachments a
                   JOIN vault_records r ON r.id = a.record_id
                   WHERE a.id=? AND a.deleted=0 AND r.deleted=0""",
                (aid,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Vault attachment not found: {aid}")
            # If slot changed and label wasn't explicitly passed, keep explicit label or refresh default slot label
            new_slot = updates.get("slot", str(row["slot"] or "custom"))
            if "label" in updates and not updates["label"]:
                updates["label"] = attachment_slot_label(new_slot)
            if (
                "filename" in updates
                and updates["filename"] != str(row["filename"])
                and row["aad_legacy_filename"] is None
            ):
                updates["aad_legacy_filename"] = str(row["filename"])
            if updates:
                set_clause = ", ".join(f"{k}=?" for k in updates)
                conn.execute(
                    f"UPDATE vault_attachments SET {set_clause}, updated_at=? WHERE id=?",
                    [*updates.values(), now, aid],
                )
                self._audit(
                    conn,
                    str(row["record_id"]),
                    "update_att",
                    actor,
                    f"Updated attachment {aid} fields={sorted(updates.keys())}",
                    now,
                )
            updated = conn.execute("SELECT * FROM vault_attachments WHERE id=?", (aid,)).fetchone()
            return self._att_dict(updated)

    def delete_attachment(
        self,
        attachment_id: str,
        *,
        actor: str = "owner",
    ) -> dict[str, Any]:
        """Soft-delete one attachment row, physically wipe its `.enc` blob post-commit, and record audit."""
        aid = (attachment_id or "").strip()
        if not aid:
            raise KeyError("attachment_id is required")
        now = now_ms()
        blob_to_wipe: Path | None = None
        record_id: str
        with self._tx(True) as conn:
            row = conn.execute(
                "SELECT id, record_id, filename, blob_relpath FROM vault_attachments WHERE id=? AND deleted=0",
                (aid,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Vault attachment not found: {aid}")
            record_id = str(row["record_id"])
            with suppress(PermissionError, ValueError):
                blob_to_wipe, _ = self._validate_blob_relpath(
                    str(row["blob_relpath"]), allow_leaf_symlink=True
                )
            conn.execute(
                "UPDATE vault_attachments SET deleted=1, deleted_at=?, updated_at=? WHERE id=?",
                (now, now, aid),
            )
            self._audit(
                conn,
                record_id,
                "delete_att",
                actor,
                f"Deleted encrypted attachment {aid} ({row['filename']})",
                now,
            )
        # Wipe encrypted blob strictly AFTER SQLite COMMIT succeeds.
        if blob_to_wipe is not None:
            secure_wipe_file(blob_to_wipe)
        return {
            "id": aid,
            "attachment_id": aid,
            "record_id": record_id,
            "deleted": True,
        }

    def get_attachment_bytes(
        self,
        passphrase: str,
        attachment_id: str,
        *,
        actor: str = "owner",
    ) -> tuple[dict[str, Any], bytes]:
        """Decrypt and return `(metadata, raw_bytes)` for a vault attachment without holding a DB write lock."""
        key = self.unlock_key(passphrase)
        with self._tx(False) as conn:
            row = conn.execute(
                """SELECT a.* FROM vault_attachments a
                   JOIN vault_records r ON r.id = a.record_id
                   WHERE a.id=? AND a.deleted=0 AND r.deleted=0""",
                (attachment_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Vault attachment not found: {attachment_id}")
            row_data = dict(row)
            att_meta = self._att_dict(row)

        # Perform blob containment checks, bounded O_NOFOLLOW read, and AES-GCM decrypt OUTSIDE
        # any SQLite transaction so vault.sqlite3's exclusive write lock is never held during I/O.
        ciphertext = self._read_blob_bytes_safe(
            str(row_data["blob_relpath"]),
            attachment_id=attachment_id,
            max_ciphertext_bytes=MAX_ATTACHMENT_BLOB_BYTES,
        )
        try:
            nonce = base64.b64decode(str(row_data["nonce_b64"]).encode("ascii"))
            aad_candidates = [
                f"{row_data['id']}:{row_data['record_id']}".encode(),
                f"{row_data['id']}:{row_data['record_id']}:{row_data['filename']}".encode(),
            ]
            legacy_fname = row_data.get("aad_legacy_filename")
            if legacy_fname and str(legacy_fname) != str(row_data["filename"]):
                aad_candidates.append(
                    f"{row_data['id']}:{row_data['record_id']}:{legacy_fname}".encode()
                )
            raw: bytes | None = None
            for aad in aad_candidates:
                try:
                    raw = AESGCM(key).decrypt(nonce, ciphertext, aad)
                    break
                except InvalidTag:
                    continue
        finally:
            ciphertext.clear()
            del ciphertext
        if raw is None:
            raise VaultAuthError("Attachment authentication failed")
        if len(raw) > MAX_ATTACHMENT_BYTES:
            raise ValueError(
                f"Decrypted attachment exceeds maximum allowed size ({len(raw)} > {MAX_ATTACHMENT_BYTES} bytes)"
            )

        now = now_ms()
        with self._tx(True) as conn:
            self._audit(
                conn,
                row_data["record_id"],
                "download_att",
                actor,
                f"Decrypted attachment {row_data['filename']}",
                now,
            )
        return att_meta, raw

    def copy_attachment_to_clipboard(
        self,
        passphrase: str,
        *,
        attachment_id: str,
        ttl_seconds: float = 30.0,
        wait: bool = False,
        clipboard: ClipboardBackend | None = None,
        watermark: bool = False,
        watermark_text: str | None = None,
        actor: str = "owner",
        on_tick: Any = None,
    ) -> dict[str, Any]:
        """Decrypt one image attachment locally, write Concealed/Transient pasteboard, and return zero-bytes receipt."""
        ttl = float(ttl_seconds)
        if ttl <= 0 or ttl > 3600:
            raise ValueError("Clipboard TTL must be between 0.01 and 3600 seconds")

        meta, raw = self.get_attachment_bytes(passphrase, attachment_id, actor=f"{actor}->clipboard")
        mime = str(meta["mime_type"]).lower()
        if mime == "application/pdf":
            raise ValueError("PDF attachments cannot be copied as clipboard images; use scoped_file instead")
        img_bytes, out_mime = transcode_image_for_clipboard(raw, mime)
        did_watermark = False
        if watermark:
            img_bytes, out_mime, did_watermark = apply_text_watermark(
                img_bytes,
                out_mime,
                watermark_text,
                strict=True,
            )
            if not did_watermark:
                raise ValueError(
                    f"Watermark was requested for attachment {meta['attachment_id']} ({out_mime}) "
                    "but could not be applied; refusing unwatermarked clipboard copy (fail-closed)"
                )
            img_bytes, out_mime = transcode_image_for_clipboard(img_bytes, out_mime)

        cb = clipboard or default_clipboard_backend()
        stamp = cb.write_concealed_image(img_bytes, out_mime)
        timer_info = schedule_clipboard_clear(
            ttl,
            stamp,
            wait=wait,
            backend=cb,
            on_tick=on_tick,
        )
        now = now_ms()
        with self._tx(True) as conn:
            self._audit(
                conn,
                meta["record_id"],
                "vault_copy_att",
                actor,
                f"Copied image attachment {meta['attachment_id']} [{meta['slot']}] to concealed clipboard (ttl={ttl}s, watermark={did_watermark})",
                now,
            )
        out: dict[str, Any] = {
            "ok": True,
            "copied": True,
            "content_is_untrusted_data": True,
            "plaintext_exposed": False,
            "plaintext_exposed_to_agent": False,
            "attachment_id": meta["attachment_id"],
            "record_id": meta["record_id"],
            "slot": meta["slot"],
            "slot_label": meta["slot_label"],
            "label": meta["label"],
            "filename": meta["filename"],
            "mime_type": out_mime,
            "byte_size": len(img_bytes),
            "watermarked": did_watermark,
            "ttl_seconds": round(ttl, 2) if ttl < 1 else int(round(ttl)),
            "countdown_seconds": round(ttl, 2) if ttl < 1 else int(round(ttl)),
            "expires_at": now + int(round(ttl * 1000)),
            "clipboard_change_count": stamp,
            "concealed_types": list(CONCEALED_UTIS),
            "auto_clear_mode": timer_info.get("auto_clear_mode"),
            "auto_clear_scheduled": True,
        }
        if "cleared" in timer_info:
            out["cleared"] = bool(timer_info["cleared"])
        if "timer_pid" in timer_info:
            out["timer_pid"] = int(timer_info["timer_pid"])
        return out

    # ------------------------------------------------------------------
    # Unified Form-Fill Bundle (Base Profile + Extracted Document Fields)
    # ------------------------------------------------------------------
    def build_autofill_bundle(
        self,
        passphrase: str,
        subject_id: str = "self",
        *,
        masked: bool = False,
        actor: str = "owner",
    ) -> dict[str, Any]:
        """Decrypt all records for `subject_id` and synthesize a unified Form-Fill bundle."""
        key = self.unlock_key(passphrase)
        now = now_ms()
        decrypted: list[dict[str, Any]] = []
        with self._tx(True) as conn:
            rows = conn.execute(
                "SELECT * FROM vault_records WHERE subject_id=? AND deleted=0 ORDER BY updated_at ASC",
                (subject_id,),
            ).fetchall()
            for row in rows:
                aad = f"{row['id']}:{row['kind']}:v{row['version']}"
                payload = decrypt_payload(
                    key,
                    base64.b64decode(row["nonce_b64"].encode("ascii")),
                    base64.b64decode(row["ciphertext_b64"].encode("ascii")),
                    aad=aad,
                )
                if str(row["kind"]) == "api_key" and not str(row["secret_fingerprint"] or ""):
                    api_secret = self._extract_api_key_secret(payload)
                    if api_secret:
                        fp = compute_secret_fingerprint(key, api_secret)
                        conn.execute(
                            "UPDATE vault_records SET secret_fingerprint=? WHERE id=?",
                            (fp, str(row["id"])),
                        )
                decrypted.append({**self._meta_dict(conn, row), "secret": payload})
            self._audit(
                conn,
                None,
                "autofill_read",
                actor,
                f"Built autofill bundle for {subject_id} (masked={masked}, records={len(decrypted)})",
                now,
            )
        bundle = merge_autofill_bundle(subject_id, decrypted, masked=masked)
        bundle["tier_policy"] = self.get_tier_policy()["effective"]
        bundle["auto_blind_records"] = self.get_auto_blind_record_ids()
        return bundle

    def list_audit_log(self, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._tx(False) as conn:
            rows = conn.execute(
                "SELECT * FROM vault_audit ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def run_with_injected_secrets(
        self,
        passphrase: str,
        *,
        env_bindings: dict[str, str],
        command: Sequence[str],
        actor: str = "agent",
        require_allowlist: bool = True,
        timeout_seconds: float = DEFAULT_EXEC_TIMEOUT_SEC,
        max_output_bytes: int = DEFAULT_EXEC_MAX_OUTPUT_BYTES,
    ) -> dict[str, Any]:
        """Inject decrypted vault secrets into a subprocess env and redact any echo from output."""
        if not command:
            raise ValueError("Command must not be empty")
        if not env_bindings:
            raise ValueError("env_bindings must not be empty")
        validated_bindings: list[tuple[str, str]] = [
            (validate_exec_env_var_name(env_name), spec) for env_name, spec in env_bindings.items()
        ]
        cmd_bin = Path(command[0]).name
        eff_timeout = max(MIN_EXEC_TIMEOUT_SEC, min(float(timeout_seconds), MAX_EXEC_TIMEOUT_SEC))
        eff_cap = max(
            MIN_EXEC_MAX_OUTPUT_BYTES,
            min(int(max_output_bytes), MAX_EXEC_MAX_OUTPUT_BYTES),
        )
        key = self.unlock_key(passphrase)
        now = now_ms()
        injected: dict[str, str] = {}
        resolved_executable: str | None = None

        with self._tx(True) as conn:
            for env_name, spec in validated_bindings:
                rid, field = (spec.split(":", 1) if ":" in spec else (spec, "value"))
                row = conn.execute(
                    "SELECT * FROM vault_records WHERE id=? AND deleted=0", (rid,)
                ).fetchone()
                if row is None:
                    raise KeyError(f"Vault record not found: {rid}")
                allowed_cmds = json.loads(row["allowed_commands_json"] or "[]")
                if require_allowlist and not allowed_cmds:
                    self._audit(
                        conn,
                        rid,
                        "run_denied",
                        actor,
                        f"Denied command `{cmd_bin}` (empty allowed_commands; fail-closed)",
                        now,
                    )
                    raise PermissionError(
                        f"Vault record {rid} has no allowlisted commands (`allowed_commands` is empty; fail-closed)"
                    )
                if allowed_cmds:
                    matched_exe = resolve_allowlisted_command(command[0], allowed_cmds)
                    if matched_exe is None:
                        self._audit(
                            conn,
                            rid,
                            "run_denied",
                            actor,
                            f"Denied command `{command[0]}` (allowed={allowed_cmds})",
                            now,
                        )
                        raise PermissionError(
                            f"Command '{command[0]}' is not allowlisted for vault record {rid} ({allowed_cmds})"
                        )
                    if resolved_executable is not None and resolved_executable != matched_exe:
                        raise PermissionError(
                            f"Ambiguous executable resolution across bound records for '{command[0]}'"
                        )
                    resolved_executable = matched_exe
                aad = f"{row['id']}:{row['kind']}:v{row['version']}"
                payload = decrypt_payload(
                    key,
                    base64.b64decode(row["nonce_b64"].encode("ascii")),
                    base64.b64decode(row["ciphertext_b64"].encode("ascii")),
                    aad=aad,
                )
                if field not in payload:
                    raise KeyError(f"Field '{field}' not present in vault record {rid}")
                val = str(payload[field])
                injected[env_name] = val
                self._audit(
                    conn,
                    rid,
                    "run_inject",
                    actor,
                    f"Injected {env_name} into `{cmd_bin}`",
                    now,
                )

        needles = _expand_redaction_needles(injected)
        overlap_margin = _redaction_overlap_margin(needles)
        read_limit = eff_cap + overlap_margin + 1

        def _read_bounded_stream(stream: Any, limit: int, chunks: list[bytes]) -> None:
            collected = 0
            try:
                while True:
                    chunk = stream.read(8192)
                    if not chunk:
                        break
                    remaining = limit - collected
                    if remaining > 0:
                        piece = chunk[:remaining]
                        chunks.append(piece)
                        collected += len(piece)
            except Exception:  # noqa: BLE001
                pass
            finally:
                with suppress(Exception):
                    stream.close()

        exec_argv = [resolved_executable or command[0], *command[1:]]
        child_env = build_sanitized_exec_env(injected)
        use_pg = os.name == "posix"
        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []
        popen_kwargs: dict[str, Any] = {
            "env": child_env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
        }
        if use_pg:
            popen_kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(exec_argv, **popen_kwargs)
        except OSError as exc:
            safe_err = redact_secrets(str(exc), needles)
            raise OSError(f"Vault blind_exec failed to launch `{cmd_bin}`: {safe_err}") from None
        t_out = threading.Thread(
            target=_read_bounded_stream,
            args=(proc.stdout, read_limit, stdout_chunks),
            daemon=True,
        )
        t_err = threading.Thread(
            target=_read_bounded_stream,
            args=(proc.stderr, read_limit, stderr_chunks),
            daemon=True,
        )
        t_out.start()
        t_err.start()
        deadline = time.monotonic() + eff_timeout
        try:
            proc.wait(timeout=eff_timeout)
            # Reap/terminate any escaped background grandchildren in the child's process group
            # so no descendant can stay alive holding decrypted Vault secrets in its env.
            if use_pg and hasattr(os, "killpg"):
                with suppress(ProcessLookupError, PermissionError, OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
        except subprocess.TimeoutExpired:
            _terminate_process_group(proc, use_process_group=use_pg)
            t_out.join(timeout=1.0)
            t_err.join(timeout=1.0)
            raise TimeoutError(
                f"Vault blind_exec command `{cmd_bin}` timed out after {eff_timeout:.0f}s"
            ) from None
        except BaseException:
            _terminate_process_group(proc, use_process_group=use_pg)
            t_out.join(timeout=1.0)
            t_err.join(timeout=1.0)
            raise
        rem_wait = max(0.5, deadline - time.monotonic())
        t_out.join(timeout=rem_wait)
        t_err.join(timeout=rem_wait)

        stdout_text, stdout_truncated = redact_and_truncate_bytes(
            b"".join(list(stdout_chunks)),
            cap=eff_cap,
            needles=needles,
        )
        stderr_text, stderr_truncated = redact_and_truncate_bytes(
            b"".join(list(stderr_chunks)),
            cap=eff_cap,
            needles=needles,
        )
        return {
            "returncode": proc.returncode,
            "stdout": stdout_text,
            "stderr": stderr_text,
            "stdout_truncated": stdout_truncated,
            "stderr_truncated": stderr_truncated,
            "truncated": stdout_truncated or stderr_truncated,
            "injected_env_vars": sorted(injected.keys()),
        }

    def copy_field_to_clipboard(
        self,
        passphrase: str,
        *,
        record_id: str,
        field: str | None = None,
        ttl_seconds: float = 30.0,
        wait: bool = False,
        clipboard: ClipboardBackend | None = None,
        actor: str = "owner",
        on_tick: Any = None,
    ) -> dict[str, Any]:
        """Decrypt one field locally, write Concealed/Transient pasteboard, and return zero-plaintext receipt."""
        ttl = float(ttl_seconds)
        if ttl <= 0 or ttl > 3600:
            raise ValueError("Clipboard TTL must be between 0.01 and 3600 seconds")

        key = self.unlock_key(passphrase)
        now = now_ms()
        rid = (record_id or "").strip()
        if not rid:
            raise ValueError("record_id is required")

        with self._tx(True) as conn:
            row = conn.execute(
                "SELECT * FROM vault_records WHERE id=? AND deleted=0",
                (rid,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Vault record not found: {rid}")
            aad = f"{row['id']}:{row['kind']}:v{row['version']}"
            payload = decrypt_payload(
                key,
                base64.b64decode(row["nonce_b64"].encode("ascii")),
                base64.b64decode(row["ciphertext_b64"].encode("ascii")),
                aad=aad,
            )
            field_key, _, secret_str = resolve_record_field_value(
                str(row["kind"]),
                payload,
                field,
            )
            cb = clipboard or default_clipboard_backend()
            self.record_blind_copy_fingerprint(secret_str, ttl_seconds=ttl)
            stamp = cb.write_concealed(secret_str)
            timer_info = schedule_clipboard_clear(
                ttl,
                stamp,
                wait=wait,
                backend=cb,
                on_tick=on_tick,
            )
            masked_preview = mask_field_preview(field_key, secret_str)
            rec_kind = str(row["kind"])
            rec_label = str(row["label"])
            subj = str(row["subject_id"] or "self")
            self._audit(
                conn,
                rid,
                "vault_copy",
                actor,
                f"Copied {rec_kind}.{field_key} to concealed clipboard (ttl={ttl}s, stamp={stamp})",
                now,
            )

        out: dict[str, Any] = {
            "ok": True,
            "copied": True,
            "content_is_untrusted_data": True,
            "plaintext_exposed": False,
            "plaintext_exposed_to_agent": False,
            "record_id": rid,
            "subject_id": subj,
            "record_kind": rec_kind,
            "record_label": rec_label,
            "field_key": field_key,
            "field_label": field_display_label(field_key.split(".", 1)[0], record_kind=rec_kind),
            "masked_preview": masked_preview,
            "ttl_seconds": round(ttl, 2) if ttl < 1 else int(round(ttl)),
            "countdown_seconds": round(ttl, 2) if ttl < 1 else int(round(ttl)),
            "expires_at": now + int(round(ttl * 1000)),
            "clipboard_change_count": stamp,
            "concealed_types": list(CONCEALED_UTIS),
            "auto_clear_mode": timer_info.get("auto_clear_mode"),
            "auto_clear_scheduled": True,
        }
        if "cleared" in timer_info:
            out["cleared"] = bool(timer_info["cleared"])
        if "timer_pid" in timer_info:
            out["timer_pid"] = int(timer_info["timer_pid"])
        return out

    def proxy_http_request(
        self,
        passphrase: str,
        *,
        method: str = "GET",
        url: str,
        headers: dict[str, str] | None = None,
        body: str | None = None,
        secret_bindings: dict[str, str] | None = None,
        file_fields: dict[str, str] | None = None,
        form_fields: dict[str, str] | None = None,
        timeout_seconds: float = 20.0,
        allow_insecure_http: bool = False,
        allow_private_network: bool = False,
        transport: HttpTransport | None = None,
        actor: str = "agent",
    ) -> dict[str, Any]:
        """Execute a domain-allowlisted, fail-closed HTTP request with redacted output."""
        return execute_allowlisted_http_request(
            self,
            passphrase,
            method=method,
            url=url,
            headers=headers,
            body=body,
            secret_bindings=secret_bindings,
            file_fields=file_fields,
            form_fields=form_fields,
            timeout_seconds=timeout_seconds,
            allow_insecure_http=allow_insecure_http,
            allow_private_network=allow_private_network,
            transport=transport,
            actor=actor,
        )

    def sync_masked_receipts_to_hub(self, hub_store: HubStore) -> dict[str, int]:
        """Sync non-secret structural pointer receipts into Raw Memory (zero plaintext PII/secrets)."""
        records = self.list_records()
        events: list[RawEventIn] = []
        for rec in records:
            rid = rec["id"]
            label = rec["label"]
            kind = rec["kind"]
            subj = rec["subject_id"]
            att_names = [a["filename"] for a in rec["attachments"]]
            catalog = rec.get("field_catalog") or []
            t1_keys = [c["field_key"] for c in catalog if c["tier"] == "agent_readable"]
            t2_keys = [c["field_key"] for c in catalog if c["tier"] == "approval_required"]
            t3_keys = [c["field_key"] for c in catalog if c["tier"] == "blind_only"]

            tier_summary_parts: list[str] = []
            if t1_keys:
                tier_summary_parts.append(f"T1 agent_readable={t1_keys} (call `vault_read(subject={subj!r})`)")
            if t2_keys:
                tier_summary_parts.append(f"T2 approval_required={t2_keys} (call `vault_request(action='request_fields', ...)` )")
            if t3_keys:
                tier_summary_parts.append(
                    f"T3 blind_only={t3_keys} (call `vault_request(action='request_blind_grant'|'request_copy'|'request_exec'|'request_http', ...)`)"
                )
            tier_summary = "; ".join(tier_summary_parts)

            if kind in {"person_profile", "company_entity", "identity_doc", "business_license", "address"}:
                body = (
                    f"Encrypted {kind} `{rid}` for subject `{subj}` ({label}) is stored in local Vault for Agent"
                    + (f" with encrypted attachments: {', '.join(att_names)}." if att_names else ".")
                    + (f" Tiered consumption: {tier_summary}." if tier_summary else " Use `vault_read` for T1 fields or `vault_request` for owner-approved T2/T3 use.")
                    + f" Safe local delivery: `raw-vault copy {rid}:<field> --ttl 30` (concealed clipboard) or `raw-vault autofill --subject {subj} --origin https://...`."
                )
            else:
                hosts_hint = f" allowlisted_hosts={rec['allowed_hosts']}" if rec.get("allowed_hosts") else ""
                body = (
                    f"Encrypted {kind} `{rid}` ({label}, subject={subj}) is stored in local Vault for Agent (blind_only — plaintext never exposed to AI). "
                    + (f"Tiers: {tier_summary}. " if tier_summary else "")
                    + f"Use `vault_request(action='request_blind_grant'|'request_copy'|'request_exec'|'request_http', ...)` or `raw-vault run` / `raw-vault copy {rid} --ttl 30` for owner-approved blind use.{hosts_hint}"
                )
            events.append(
                RawEventIn(
                    source="vault",
                    kind="vault_receipt",
                    t_start=int(rec["updated_at"]),
                    t_end=int(rec["updated_at"]),
                    actor="self",
                    project=rec.get("project"),
                    content={
                        "title": f"Vault Pointer [{subj}]: {label} ({kind})",
                        "text": body,
                    },
                    context={
                        "vault_record_id": rid,
                        "vault_kind": kind,
                        "subject_id": subj,
                        "attachment_count": len(att_names),
                        "allowed_commands": rec["allowed_commands"],
                        "allowed_hosts": rec["allowed_hosts"],
                        "t1_fields": t1_keys,
                        "t2_fields": t2_keys,
                        "t3_fields": t3_keys,
                        "tags": rec["tags"],
                    },
                    provenance={
                        "connector": "vault-for-agent",
                        "source_id": f"receipt:{rid}:v{rec['version']}:a{len(att_names)}",
                        "locator": f"vault://{subj}/{rid}",
                    },
                    privacy={"tier": "redacted", "pii_tags": []},
                )
            )
        res = hub_store.ingest_batch(events, write_l0=True) if events else {}
        # Also reconcile deletions made while the Hub was disconnected. Absence
        # from a list or a locked Vault is never evidence of deletion.
        with self._tx(False) as conn:
            deleted = [
                row["id"] for row in conn.execute("SELECT id FROM vault_records WHERE deleted=1")
            ]
        hub_store.revoke_vault_receipts(deleted)
        return {
            "synced": len(events),
            "created": int(res.get("created", 0)),
            "existing": int(res.get("existing", 0)),
        }
