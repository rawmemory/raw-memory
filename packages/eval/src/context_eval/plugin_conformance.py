"""Automated Conformance, Security & Sandboxed Idempotency Harness for Raw Memory Connector Plugins.

Used by:
  - CLI: `raw-memory-eval plugin verify <plugin_dir>`
  - Workbench API: `POST /api/plugins/verify`
  - CI workflows in community connector repositories

Enforces 5 objective gates:
  1. Manifest schema & namespace safety (cannot hijack active core channels)
  2. Static security & hygiene scan (no symlinks, special files, hardcoded secrets, personal home paths,
     external absolute paths, or path traversal)
  3. Script syntax verification (`py_compile` into an isolated temporary directory for `.py`,
     bounded `bash -n` with strict timeout for `.sh`)
  4. Live sandboxed ingestion against an ephemeral local HubStore (`RawEventIn` v2 validation,
     namespace isolation, and fail-closed `default_privacy` compliance)
  5. 2-pass idempotency verification (`created == 0` on immediate re-sync)
"""

from __future__ import annotations

import contextlib
import errno
import json
import math
import os
import py_compile
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from context_hub import delivery_witness
from context_hub.atomic_io import ensure_valid_tempdir, read_regular_bytes_bounded
from context_hub.models import RawEventIn
from context_hub.store import HubStore

from .plugin_manager import (
    ACTIVE_CORE_NAMESPACES,
    MAX_MANIFEST_BYTES,
    ConnectorManifest,
    PluginManager,
    build_sanitized_plugin_env,
)

_ACTIVE_CORE_NAMESPACES = ACTIVE_CORE_NAMESPACES
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("github_pat", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("openai_or_anthropic_key", re.compile(r"\bsk-[A-Za-z0-9_-]{24,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private_key_block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("slack_token", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b")),
)
_PERSONAL_PATH_RE = re.compile(r"(?:/Users/[A-Za-z0-9._-]+/|C:\\\\Users\\\\[A-Za-z0-9._-]+\\\\)")
_SCAN_SKIP_DIRS = frozenset({".git", ".build", "__pycache__", "dist", ".pytest_cache", "node_modules"})
_TEXT_SUFFIXES = frozenset({".py", ".sh", ".json", ".md", ".txt", ".yml", ".yaml", ".js", ".ts", ".swift", ".toml"})

MAX_SCAN_FILE_BYTES = 2 * 1024 * 1024  # 2 MiB per verified text/script file
MAX_WALK_ENTRIES = 20_000
MAX_TREE_ISSUES_REPORTED = 20
BASH_SYNTAX_TIMEOUT_S = 10.0
MAX_SANDBOX_BODY_BYTES = 16 * 1024 * 1024  # 16 MiB per HTTP POST body
MAX_SANDBOX_TOTAL_EVENTS = 20_000
MAX_SUBPROCESS_OUTPUT_BYTES = 64 * 1024  # 64 KiB captured per stream
_MAX_TIMEOUT_S = 300.0
_MIN_TIMEOUT_S = 0.05
_SANDBOX_SOCKET_TIMEOUT_S = 10.0

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[/\\]")
_TILDE_HOME_RE = re.compile(r"^~(?:[A-Za-z0-9._-]+)?(?:[/\\]|$)")
_PATH_SPLIT_RE = re.compile(r"[/\\]")
_NON_EXEC_PLACEHOLDERS: tuple[str, ...] = (
    "{data_dir}",
    "{config_path}",
    "{state_dir}",
    "{workbench_url}",
    "{source_namespace}",
)


@dataclass(frozen=True)
class _SubprocessResult:
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    exec_error: str | None = None


def _is_within_root(candidate: Path, root: Path) -> bool:
    """Return True iff `candidate` equals `root` or lies strictly inside `root`."""
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def _has_symlink_component(root: Path, rel_parts: tuple[str, ...]) -> bool:
    """Return True if any existing path component from `root` down through `rel_parts` is a symlink or unreadable."""
    cur = root
    for part in rel_parts:
        if not part or part == ".":
            continue
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            return False
        except OSError:
            return True
        if stat.S_ISLNK(st.st_mode):
            return True
    return False


def _open_dir_nofollow(path: Path) -> int:
    """Open a directory with `O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC` and verify `S_ISDIR`."""
    flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):
            raise OSError(errno.ENOTDIR, f"Not a directory: {path}")
        return fd
    except Exception:
        os.close(fd)
        raise


def _read_regular_under_dirfd(
    root_fd: int,
    root_path: Path,
    rel_parts: tuple[str, ...],
    *,
    max_bytes: int,
) -> tuple[bytes, os.stat_result]:
    """Read a regular file under `root_fd` using component-by-component `O_DIRECTORY | O_NOFOLLOW` traversal.

    Eliminates both leaf and intermediate-directory symlink TOCTOU races and enforces `S_ISREG` + `max_bytes`.
    """
    if not rel_parts or any(part in {"", ".", ".."} for part in rel_parts):
        raise OSError(errno.EINVAL, f"Invalid relative path components: {rel_parts!r}")

    if os.open not in os.supports_dir_fd:
        return read_regular_bytes_bounded(root_path.joinpath(*rel_parts), max_bytes=max_bytes)

    cap = max(0, int(max_bytes))
    dir_flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    leaf_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )

    cur_fd = root_fd
    owned_dir_fd = -1
    leaf_fd = -1
    try:
        for part in rel_parts[:-1]:
            next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            if owned_dir_fd >= 0:
                os.close(owned_dir_fd)
            owned_dir_fd = next_fd
            cur_fd = next_fd

        leaf_fd = os.open(rel_parts[-1], leaf_flags, dir_fd=cur_fd)
        st = os.fstat(leaf_fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"Refusing non-regular file: {'/'.join(rel_parts)}")
        if st.st_size > cap:
            raise ValueError(f"File exceeds maximum allowed size ({cap} bytes): {'/'.join(rel_parts)}")
        with os.fdopen(leaf_fd, "rb") as fh:
            leaf_fd = -1
            raw = fh.read(cap + 1)
    finally:
        if leaf_fd >= 0:
            os.close(leaf_fd)
        if owned_dir_fd >= 0:
            os.close(owned_dir_fd)

    if len(raw) > cap:
        raise ValueError(f"File exceeds maximum allowed size ({cap} bytes): {'/'.join(rel_parts)}")
    return raw, st


def _terminate_process_group(proc: subprocess.Popen[bytes]) -> None:
    """Kill `proc`'s entire session/process group (POSIX) with fallback to `proc.kill()`."""
    if hasattr(os, "killpg"):
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        proc.kill()


def _drain_stream_bounded(stream: Any, max_bytes: int, out_chunks: list[bytes]) -> None:
    """Read a subprocess pipe to EOF while buffering at most `max_bytes` in memory."""
    kept = 0
    try:
        while True:
            chunk = stream.read(8192)
            if not chunk:
                break
            if kept < max_bytes:
                take = chunk[: max_bytes - kept]
                out_chunks.append(take)
                kept += len(take)
    except OSError:
        return


def _run_bounded_subprocess(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout_s: float = 10.0,
    max_output_bytes: int = MAX_SUBPROCESS_OUTPUT_BYTES,
) -> _SubprocessResult:
    """Execute a subprocess with `stdin=DEVNULL`, strict timeout, bounded output, and process-group cleanup."""
    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd) if cwd is not None else None,
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "close_fds": True,
    }
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(cmd, **popen_kwargs)
    except OSError as exc:
        return _SubprocessResult(returncode=None, stdout="", stderr="", timed_out=False, exec_error=str(exc))

    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    t_out = threading.Thread(
        target=_drain_stream_bounded,
        args=(proc.stdout, max_output_bytes, stdout_chunks),
        daemon=True,
    )
    t_err = threading.Thread(
        target=_drain_stream_bounded,
        args=(proc.stderr, max_output_bytes, stderr_chunks),
        daemon=True,
    )
    t_out.start()
    t_err.start()

    timed_out = False
    try:
        proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        _terminate_process_group(proc)
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=2.0)

    t_out.join(timeout=0.5)
    t_err.join(timeout=0.5)
    if t_out.is_alive() or t_err.is_alive():
        # A grandchild inherited stdout/stderr and kept pipes open after parent exit; terminate its process group.
        _terminate_process_group(proc)
        t_out.join(timeout=0.5)
        t_err.join(timeout=0.5)

    for pipe in (proc.stdout, proc.stderr):
        if pipe is not None:
            with contextlib.suppress(OSError):
                pipe.close()

    stdout_text = b"".join(stdout_chunks).decode("utf-8", errors="replace")
    stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace")
    return _SubprocessResult(
        returncode=None if timed_out else proc.returncode,
        stdout=stdout_text,
        stderr=stderr_text,
        timed_out=timed_out,
        exec_error=None,
    )


def _scan_plugin_tree(src: Path) -> tuple[list[tuple[Path, Path]], list[str]]:
    """Walk `src` strictly without following symlinks and reject any symlink or special file anywhere inside `src`.

    Returns `(scannable_regular_files, tree_issues)` where `scannable_regular_files` contains
    sorted `(abs_path, rel_path)` pairs for regular files outside `_SCAN_SKIP_DIRS`.
    """
    scannable_files: list[tuple[Path, Path]] = []
    tree_issues: list[str] = []
    extra_issues = 0
    entries_seen = 0

    def _add_issue(msg: str) -> None:
        nonlocal extra_issues
        if len(tree_issues) < MAX_TREE_ISSUES_REPORTED:
            tree_issues.append(msg)
        else:
            extra_issues += 1

    stack: list[Path] = [src]
    while stack:
        cur_dir = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            rel_dir = cur_dir.relative_to(src).as_posix() if cur_dir != src else "."
            _add_issue(f"{rel_dir}: unreadable directory ({exc.strerror or exc})")
            continue

        child_dirs: list[Path] = []
        for entry in entries:
            entries_seen += 1
            if entries_seen > MAX_WALK_ENTRIES:
                _add_issue(f"plugin directory exceeds maximum entry limit ({MAX_WALK_ENTRIES})")
                stack.clear()
                child_dirs.clear()
                break

            item = Path(entry.path)
            rel = item.relative_to(src)
            rel_posix = rel.as_posix()
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError as exc:
                _add_issue(f"{rel_posix}: unable to inspect entry ({exc.strerror or exc})")
                continue

            mode = st.st_mode
            if stat.S_ISLNK(mode):
                _add_issue(f"{rel_posix}: symlink is not allowed inside plugin directory")
                continue

            if stat.S_ISDIR(mode):
                if not _is_within_root(item.resolve(), src):
                    _add_issue(f"{rel_posix}: directory resolves outside plugin directory")
                    continue
                child_dirs.append(item)
                continue

            if stat.S_ISREG(mode):
                if not _is_within_root(item.resolve(), src):
                    _add_issue(f"{rel_posix}: file resolves outside plugin directory")
                    continue
                if not any(part in _SCAN_SKIP_DIRS for part in rel.parts):
                    scannable_files.append((item, rel))
                continue

            _add_issue(f"{rel_posix}: unsupported special file type is not allowed inside plugin directory")

        # Push in reverse order so LIFO stack visits directories in deterministic lexical order.
        for child_dir in reversed(child_dirs):
            stack.append(child_dir)

    if extra_issues > 0:
        tree_issues.append(f"... and {extra_issues} additional symlink/special-file violation(s)")

    scannable_files.sort(key=lambda pair: pair[1].as_posix())
    return scannable_files, tree_issues


def _is_absolute_or_external_path_token(candidate: str) -> bool:
    """Return True if `candidate` looks like an absolute POSIX/Windows/UNC path."""
    if not candidate:
        return False
    if candidate.startswith("/") or candidate.startswith("\\\\"):
        return True
    if _WINDOWS_DRIVE_RE.match(candidate):
        return True
    return Path(candidate).is_absolute()


def _validate_single_token(
    src: Path,
    raw_src: Path,
    label: str,
    raw_tok: str,
    candidate: str,
    *,
    is_executable: bool,
) -> str | None:
    """Validate a single command/arg token (or `--flag=value` RHS) against traversal, external paths, and symlinks."""
    if "\x00" in candidate:
        return f"{label} contains NUL byte in token"

    if is_executable and not candidate.strip():
        return f"{label} executable must not be empty"

    if ".." in _PATH_SPLIT_RE.split(candidate):
        return f"{label} contains path traversal token: {raw_tok}"

    if _TILDE_HOME_RE.match(candidate):
        return f"{label} references external home path: {raw_tok}"

    if candidate.lower().startswith("file:"):
        return f"{label} references disallowed file URI: {raw_tok}"

    # Check known placeholders explicitly before path classification.
    if "{plugin_dir}" in candidate:
        if candidate != "{plugin_dir}" and not candidate.startswith("{plugin_dir}/"):
            return f"{label} uses invalid {{plugin_dir}} path token: {raw_tok}"
        rel_suffix = "" if candidate == "{plugin_dir}" else candidate[len("{plugin_dir}/") :]
        if "\\" in rel_suffix or rel_suffix.startswith("/"):
            return f"{label} contains unsafe {{plugin_dir}} subpath: {raw_tok}"
        rel_parts = tuple(p for p in Path(rel_suffix).parts if p not in {"", "."}) if rel_suffix else ()
        if _has_symlink_component(src, rel_parts):
            return f"{label} references symlinked entrypoint/path: {raw_tok}"
        expanded = src.joinpath(*rel_parts) if rel_parts else src
        if not _is_within_root(expanded.resolve(), src):
            return f"{label} path escapes plugin directory: {raw_tok}"
        if is_executable and os.path.lexists(expanded):
            try:
                st = os.lstat(expanded)
            except OSError:
                return f"{label} executable cannot be inspected: {raw_tok}"
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                return f"{label} executable must be a regular file inside plugin directory: {raw_tok}"
        return None

    for ph in _NON_EXEC_PLACEHOLDERS:
        if ph in candidate:
            if is_executable:
                return f"{label} executable cannot use placeholder '{ph}': {raw_tok}"
            if candidate != ph and not candidate.startswith(f"{ph}/"):
                return f"{label} uses invalid placeholder token: {raw_tok}"
            if "\\" in candidate:
                return f"{label} contains backslash path separator in token: {raw_tok}"
            return None

    # Any remaining absolute POSIX / Windows / UNC path must stay lexically and canonically inside `src`.
    if _is_absolute_or_external_path_token(candidate):
        if "\\" in candidate or _WINDOWS_DRIVE_RE.match(candidate):
            return f"{label} references external absolute path: {raw_tok}"
        abs_p = Path(candidate)
        lexical_rel_parts: tuple[str, ...] | None = None
        for base in (src, raw_src):
            try:
                lexical_rel_parts = abs_p.relative_to(base).parts
                break
            except ValueError:
                continue
        if lexical_rel_parts is None:
            return f"{label} references absolute path outside plugin directory: {raw_tok}"
        if _has_symlink_component(src, lexical_rel_parts):
            return f"{label} references symlinked entrypoint/path: {raw_tok}"
        resolved = abs_p.resolve()
        if not _is_within_root(resolved, src):
            return f"{label} references absolute path outside plugin directory: {raw_tok}"
        if is_executable and os.path.lexists(abs_p):
            try:
                st = os.lstat(abs_p)
            except OSError:
                return f"{label} executable cannot be inspected: {raw_tok}"
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                return f"{label} executable must be a regular file inside plugin directory: {raw_tok}"
        return None

    # Ignore URLs and bare flags without path payloads.
    if "://" in candidate or (not is_executable and candidate.startswith("-")):
        return None

    if is_executable and "\\" in candidate:
        return f"{label} contains backslash path separator in executable: {raw_tok}"

    rel_parts = tuple(p for p in _PATH_SPLIT_RE.split(candidate) if p not in {"", "."})
    if not rel_parts:
        return f"{label} executable must not be empty" if is_executable else None

    if _has_symlink_component(src, rel_parts):
        return f"{label} references symlinked entrypoint/path: {raw_tok}"

    rel_target = src.joinpath(*rel_parts)
    if not _is_within_root(rel_target.resolve(), src):
        return f"{label} path escapes plugin directory: {raw_tok}"

    if is_executable and "/" in candidate and os.path.lexists(rel_target):
        try:
            st = os.lstat(rel_target)
        except OSError:
            return f"{label} executable cannot be inspected: {raw_tok}"
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return f"{label} executable must be a regular file inside plugin directory: {raw_tok}"

    return None


def _validate_command_tokens(
    src: Path,
    label: str,
    command: list[str],
    args: list[str],
    *,
    raw_src: Path | None = None,
) -> list[str]:
    """Validate all command & argument tokens for an action or daemon specification."""
    issues: list[str] = []
    tokens = [*command, *args]
    if not command:
        return [f"{label} command must not be empty"]
    effective_raw_src = raw_src if raw_src is not None else src

    for idx, tok in enumerate(tokens):
        raw_tok = str(tok)
        is_exec = idx == 0
        if not is_exec and raw_tok.startswith("-") and "=" in raw_tok:
            _, flag_val = raw_tok.split("=", 1)
            if "\x00" in raw_tok:
                issues.append(f"{label} contains NUL byte in token")
                continue
            err = _validate_single_token(
                src,
                effective_raw_src,
                label,
                raw_tok,
                flag_val,
                is_executable=False,
            )
            if err:
                issues.append(err)
            continue

        err = _validate_single_token(
            src,
            effective_raw_src,
            label,
            raw_tok,
            raw_tok,
            is_executable=is_exec,
        )
        if err:
            issues.append(err)
    return issues


class _SandboxIngestServer:
    """Ephemeral localhost HTTP server backed by an isolated temporary HubStore."""

    def __init__(self, hub_dir: Path) -> None:
        self.store = HubStore(hub_dir)
        self.ingested_events: list[dict[str, Any]] = []
        self.batch_results: list[dict[str, Any]] = []
        self.validation_errors: list[str] = []
        self._lock = threading.Lock()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            timeout = _SANDBOX_SOCKET_TIMEOUT_S

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                if self.path.startswith("/api/v2/health"):
                    self._send_json(200, {
                        "status": "ok", "service": "conformance-sandbox", "device_bound_supported": True,
                    })
                elif self.path.startswith("/api/channels/chat/sessions/known"):
                    self._send_json(200, {"sessions": [], "count": 0})
                else:
                    self._send_json(404, {"detail": "Not found in sandbox"})

            def do_POST(self) -> None:  # noqa: N802
                if not self.path.startswith("/api/v2/events/batch"):
                    self._send_json(404, {"detail": "Unsupported sandbox endpoint"})
                    return
                raw_len = self.headers.get("Content-Length")
                try:
                    length = int(raw_len) if raw_len is not None else 0
                except ValueError:
                    self._send_json(400, {"detail": "Invalid Content-Length header"})
                    return
                if length < 0:
                    self._send_json(400, {"detail": "Negative Content-Length header"})
                    return
                if length > MAX_SANDBOX_BODY_BYTES:
                    self._send_json(413, {"detail": f"Payload exceeds {MAX_SANDBOX_BODY_BYTES} bytes"})
                    return

                raw = self.rfile.read(length) if length > 0 else b""
                try:
                    payload = json.loads(raw.decode("utf-8"))
                    if not isinstance(payload, dict):
                        raise ValueError("Payload must be a JSON object")
                    events_raw = payload.get("events")
                    if not isinstance(events_raw, list):
                        raise ValueError("Payload must contain 'events' list")
                    with parent._lock:
                        if len(parent.ingested_events) + len(events_raw) > MAX_SANDBOX_TOTAL_EVENTS:
                            self._send_json(
                                429,
                                {"detail": f"Sandbox event cap ({MAX_SANDBOX_TOTAL_EVENTS}) exceeded"},
                            )
                            return
                    models = [RawEventIn.model_validate(item) for item in events_raw]
                except Exception as exc:
                    with parent._lock:
                        parent.validation_errors.append(str(exc))
                    self._send_json(422, {"detail": str(exc)})
                    return

                res = parent.store.ingest_batch(models)
                delivery_witness.record_batch(self.headers.get(delivery_witness.HEADER),
                                              parent.store.data_dir, models, res)
                with parent._lock:
                    parent.ingested_events.extend(events_raw)
                    parent.batch_results.append(res)
                self._send_json(201, res)

        try:
            self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            self.httpd.daemon_threads = True
        except Exception:
            self.store.close()
            raise
        self.port = int(self.httpd.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        try:
            with contextlib.suppress(Exception):
                self.httpd.shutdown()
            with contextlib.suppress(Exception):
                self.httpd.server_close()
        finally:
            self.store.close()


def _resolve_action_cmd(
    src: Path,
    command: list[str],
    args: list[str],
    *,
    workbench_url: str,
    data_dir: Path,
    config_path: Path,
    state_dir: Path | None = None,
    source_namespace: str = "",
) -> list[str]:
    raw_src = Path(src).expanduser()
    try:
        src_st = os.lstat(raw_src)
    except OSError as exc:
        raise ValueError(f"Plugin directory cannot be accessed: {raw_src}") from exc
    if stat.S_ISLNK(src_st.st_mode) or not stat.S_ISDIR(src_st.st_mode):
        raise ValueError(f"Plugin directory must be a real non-symlink directory: {raw_src}")
    canonical_src = raw_src.resolve()

    token_issues = _validate_command_tokens(
        canonical_src,
        "action",
        command,
        args,
        raw_src=raw_src,
    )
    if token_issues:
        raise ValueError("; ".join(token_issues))

    repl = {
        "{plugin_dir}": str(canonical_src),
        "{data_dir}": str(data_dir),
        "{config_path}": str(config_path),
        "{workbench_url}": workbench_url,
        "{state_dir}": str(state_dir) if state_dir is not None else str(data_dir),
        "{source_namespace}": source_namespace,
    }
    full: list[str] = []
    for tok in [*command, *args]:
        t = str(tok)
        for k, v in repl.items():
            t = t.replace(k, v)
        full.append(t)

    if full:
        exe_tok = full[0]
        exe_path = Path(exe_tok)
        if exe_path.is_absolute():
            lexical_rel_parts: tuple[str, ...] | None = None
            for base in (canonical_src, raw_src):
                try:
                    lexical_rel_parts = exe_path.relative_to(base).parts
                    break
                except ValueError:
                    continue
            if lexical_rel_parts is None:
                raise ValueError(f"Action executable escapes plugin directory: {exe_tok}")
            if _has_symlink_component(canonical_src, lexical_rel_parts):
                raise ValueError(f"Action executable uses symlinked path: {exe_tok}")
            resolved_exe = exe_path.resolve()
            if not _is_within_root(resolved_exe, canonical_src):
                raise ValueError(f"Action executable escapes plugin directory: {exe_tok}")
            full[0] = str(resolved_exe)
        else:
            rel_parts = tuple(p for p in exe_path.parts if p not in {"", "."})
            rel_cand = canonical_src.joinpath(*rel_parts)
            if os.path.lexists(rel_cand):
                if _has_symlink_component(canonical_src, rel_parts):
                    raise ValueError(f"Action executable uses symlinked path: {exe_tok}")
                cand_st = os.lstat(rel_cand)
                if stat.S_ISREG(cand_st.st_mode):
                    resolved_cand = rel_cand.resolve()
                    if not _is_within_root(resolved_cand, canonical_src):
                        raise ValueError(f"Action executable escapes plugin directory: {exe_tok}")
                    full[0] = str(resolved_cand)
    return full


def _coerce_timeout(timeout_s: float) -> float:
    try:
        val = float(timeout_s)
    except (TypeError, ValueError):
        return 25.0
    if not math.isfinite(val) or val <= 0:
        return 25.0
    return max(_MIN_TIMEOUT_S, min(val, _MAX_TIMEOUT_S))


def verify_plugin_conformance(
    source_dir: Path,
    *,
    run_fixture_sync: bool = True,
    timeout_s: float = 25.0,
) -> dict[str, Any]:
    """Run static validation, security/syntax checks, and live sandboxed 2-pass idempotency conformance."""
    raw_src = Path(source_dir).expanduser()
    checks: list[dict[str, Any]] = []
    errors: list[str] = []
    warnings: list[str] = []
    metrics: dict[str, Any] = {}

    def _record(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": ok, "detail": detail})
        if not ok:
            errors.append(f"[{name}] {detail}")

    def _fail_early_blocked_sandbox() -> dict[str, Any]:
        if run_fixture_sync:
            checks.append(
                {
                    "name": "sandbox_sync",
                    "ok": False,
                    "skipped": True,
                    "detail": "已阻止动态执行：请先修复静态安全/语法/命名空间错误",
                }
            )
        return {"ok": False, "checks": checks, "errors": errors, "warnings": warnings, "metrics": metrics}

    # 0. Root directory symlink / type gate (MUST execute BEFORE `.resolve()` or any file reads)
    try:
        raw_st = os.lstat(raw_src)
    except FileNotFoundError:
        _record("manifest_schema", False, f"目录不存在：{raw_src}")
        return {"ok": False, "checks": checks, "errors": errors, "warnings": warnings, "metrics": metrics}
    except OSError as exc:
        _record("security_and_syntax", False, f"无法检查插件目录：{raw_src} ({exc.strerror or exc})")
        return _fail_early_blocked_sandbox()

    if stat.S_ISLNK(raw_st.st_mode):
        _record("security_and_syntax", False, f"Plugin source directory must not be a symlink: {raw_src}")
        return _fail_early_blocked_sandbox()

    if not stat.S_ISDIR(raw_st.st_mode):
        _record("manifest_schema", False, f"插件路径不是目录：{raw_src}")
        return {"ok": False, "checks": checks, "errors": errors, "warnings": warnings, "metrics": metrics}

    src = raw_src.resolve()
    try:
        resolved_st = os.lstat(src)
    except OSError as exc:
        _record("security_and_syntax", False, f"无法检查规范插件目录：{src} ({exc.strerror or exc})")
        return _fail_early_blocked_sandbox()
    if stat.S_ISLNK(resolved_st.st_mode) or not stat.S_ISDIR(resolved_st.st_mode):
        _record("security_and_syntax", False, f"Plugin source directory must be a real non-symlink directory: {raw_src}")
        return _fail_early_blocked_sandbox()

    try:
        root_fd = _open_dir_nofollow(raw_src)
    except OSError as exc:
        _record("security_and_syntax", False, f"无法安全打开插件目录：{raw_src} ({exc.strerror or exc})")
        return _fail_early_blocked_sandbox()

    try:
        opened_st = os.fstat(root_fd)
        if (opened_st.st_dev, opened_st.st_ino) != (raw_st.st_dev, raw_st.st_ino):
            _record("security_and_syntax", False, f"Plugin source directory changed during verification: {raw_src}")
            return _fail_early_blocked_sandbox()

        # 0b. No-follow directory tree walk: reject ANY symlink or special file anywhere inside `src`
        #     BEFORE reading manifest.json, scanning files, compiling scripts, or running dynamic sync.
        scannable_files, tree_issues = _scan_plugin_tree(src)
        if tree_issues:
            _record("security_and_syntax", False, "; ".join(tree_issues))
            return _fail_early_blocked_sandbox()

        # 0c. Pinned `dir_fd` `O_NOFOLLOW | O_NONBLOCK` pre-check on manifest.json before `validate_plugin_dir` reads it.
        try:
            _read_regular_under_dirfd(root_fd, src, ("manifest.json",), max_bytes=MAX_MANIFEST_BYTES)
        except FileNotFoundError:
            _record("manifest_schema", False, "根目录缺少 manifest.json")
            return {"ok": False, "checks": checks, "errors": errors, "warnings": warnings, "metrics": metrics}
        except ValueError:
            _record(
                "manifest_schema",
                False,
                f"manifest.json exceeds maximum allowed size ({MAX_MANIFEST_BYTES} bytes)",
            )
            return _fail_early_blocked_sandbox()
        except OSError as exc:
            _record("security_and_syntax", False, f"manifest.json: unsafe or unreadable file ({exc.strerror or exc})")
            return _fail_early_blocked_sandbox()

        # 1. Manifest & Schema validation
        base_val = PluginManager.validate_plugin_dir(src)
        warnings.extend(base_val.get("warnings") or [])
        if not base_val["ok"] or not base_val.get("manifest"):
            for err in base_val.get("errors") or ["Invalid manifest.json"]:
                _record("manifest_schema", False, err)
            return {"ok": False, "checks": checks, "errors": errors, "warnings": warnings, "metrics": metrics}

        manifest = ConnectorManifest.model_validate(base_val["manifest"])
        if manifest.source_namespace in _ACTIVE_CORE_NAMESPACES:
            _record(
                "namespace_policy",
                False,
                f"source_namespace '{manifest.source_namespace}' conflicts with a built-in active core channel",
            )
        else:
            _record("manifest_schema", True, f"{manifest.id} v{manifest.version} ({manifest.source_namespace})")

        # 1b. Protocol v2 Contract Validation (`consumption_mode`, TTL, body cap, rate cap)
        metrics["schema_version"] = manifest.schema_version
        metrics["consumption_mode"] = manifest.consumption_mode
        metrics["default_ttl_hours"] = manifest.default_ttl_hours
        metrics["max_body_chars"] = manifest.max_body_chars
        metrics["rate_cap_per_sync"] = manifest.rate_cap_per_sync
        if manifest.consumption_mode == "live_state" and manifest.default_ttl_hours is None:
            warnings.append(
                "consumption_mode='live_state' 建议在 manifest.json 设置 default_ttl_hours 或在事件上显式写入 valid_until"
            )
        _record(
            "protocol_v2_contract",
            True,
            f"mode={manifest.consumption_mode} max_body_chars={manifest.max_body_chars} rate_cap={manifest.rate_cap_per_sync}",
        )

        # 2. Static security, path-traversal, entrypoint containment, and isolated syntax checks
        sec_issues: list[str] = []
        py_checked = 0
        sh_checked = 0

        for act in manifest.actions:
            sec_issues.extend(
                _validate_command_tokens(
                    src,
                    f"action '{act.id}'",
                    act.command,
                    act.args,
                    raw_src=raw_src,
                )
            )
        if manifest.daemon is not None:
            sec_issues.extend(
                _validate_command_tokens(
                    src,
                    "daemon",
                    manifest.daemon.command,
                    manifest.daemon.args,
                    raw_src=raw_src,
                )
            )

        ensure_valid_tempdir()
        with tempfile.TemporaryDirectory(prefix="rm_plugin_static_check_") as static_tmp_str:
            static_tmp = Path(static_tmp_str)
            bash_bin = shutil.which("bash")
            bash_env = {
                "PATH": "/usr/bin:/bin",
                "LC_ALL": "C",
                "HOME": str(static_tmp),
            }

            for idx, (item, rel) in enumerate(scannable_files):
                suffix_lower = item.suffix.lower()
                is_text = suffix_lower in _TEXT_SUFFIXES
                is_py = suffix_lower == ".py"
                is_sh = suffix_lower == ".sh"
                if not (is_text or is_py or is_sh):
                    continue

                rel_posix = rel.as_posix()
                if _has_symlink_component(src, rel.parts) or not _is_within_root(item.resolve(), src):
                    sec_issues.append(f"{rel_posix}: symlink or path escape detected during scan")
                    continue

                try:
                    raw_bytes, _st = _read_regular_under_dirfd(
                        root_fd,
                        src,
                        rel.parts,
                        max_bytes=MAX_SCAN_FILE_BYTES,
                    )
                except ValueError:
                    sec_issues.append(
                        f"{rel_posix}: file exceeds maximum verifiable size ({MAX_SCAN_FILE_BYTES} bytes)"
                    )
                    continue
                except OSError as exc:
                    sec_issues.append(f"{rel_posix}: unsafe or unreadable file ({exc.strerror or exc})")
                    continue

                if is_text:
                    text = raw_bytes.decode("utf-8", errors="ignore")
                    for label, pat in _SECRET_PATTERNS:
                        if pat.search(text):
                            sec_issues.append(f"{rel_posix}: potential hardcoded secret ({label})")
                    if _PERSONAL_PATH_RE.search(text):
                        sec_issues.append(f"{rel_posix}: hardcoded personal home path detected")

                if is_py:
                    tmp_py = static_tmp / f"check_{idx}.py"
                    tmp_pyc = static_tmp / f"check_{idx}.pyc"
                    try:
                        tmp_py.write_bytes(raw_bytes)
                        py_compile.compile(
                            str(tmp_py),
                            cfile=str(tmp_pyc),
                            dfile=rel_posix,
                            doraise=True,
                        )
                        py_checked += 1
                    except py_compile.PyCompileError as exc:
                        sec_issues.append(f"{rel_posix}: Python syntax error: {exc.msg}")
                    finally:
                        tmp_py.unlink(missing_ok=True)
                        tmp_pyc.unlink(missing_ok=True)
                elif is_sh and bash_bin:
                    tmp_sh = static_tmp / f"check_{idx}.sh"
                    try:
                        tmp_sh.write_bytes(raw_bytes)
                        proc = _run_bounded_subprocess(
                            [bash_bin, "--noprofile", "--norc", "-n", "--", str(tmp_sh)],
                            cwd=static_tmp,
                            env=bash_env,
                            timeout_s=BASH_SYNTAX_TIMEOUT_S,
                        )
                    finally:
                        tmp_sh.unlink(missing_ok=True)
                    sh_checked += 1
                    if proc.timed_out:
                        sec_issues.append(
                            f"{rel_posix}: shell syntax check timed out after {BASH_SYNTAX_TIMEOUT_S:g}s"
                        )
                    elif proc.exec_error is not None:
                        sec_issues.append(f"{rel_posix}: shell syntax check failed to run: {proc.exec_error}")
                    elif proc.returncode != 0:
                        err_txt = (proc.stderr or proc.stdout).replace(str(tmp_sh), rel_posix).strip()[:200]
                        sec_issues.append(f"{rel_posix}: shell syntax error: {err_txt}")
    finally:
        os.close(root_fd)

    metrics["py_files_checked"] = py_checked
    metrics["sh_files_checked"] = sh_checked
    if sec_issues:
        _record("security_and_syntax", False, "; ".join(sec_issues))
    else:
        _record("security_and_syntax", True, f"0 leaks/traversal issues ({py_checked} .py, {sh_checked} .sh checked)")

    # 3. Ephemeral local Hub 2-pass sync conformance & idempotency check
    #    Fail-fast: NEVER execute dynamic scripts if static security/syntax/namespace gates failed!
    sync_action = next(
        (a for a in manifest.actions if a.id in {"sync", "sync_now", "sync_once"}),
        None,
    )
    fixture_dir = src / "fixtures"
    effective_timeout_s = _coerce_timeout(timeout_s)

    if run_fixture_sync and errors:
        checks.append(
            {
                "name": "sandbox_sync",
                "ok": False,
                "skipped": True,
                "detail": "已阻止动态执行：请先修复静态安全/语法/命名空间错误",
            }
        )
    elif run_fixture_sync and sync_action is not None:
        ensure_valid_tempdir()
        with tempfile.TemporaryDirectory(prefix="rm_plugin_conformance_") as tmp_str:
            tmp_hub = Path(tmp_str)
            sandbox = _SandboxIngestServer(tmp_hub)
            sandbox.start()
            try:
                cfg_path = tmp_hub / "plugin_configs" / f"{manifest.id}.json"
                cfg_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                state_dir = tmp_hub / "plugin_state" / manifest.id
                state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                try:
                    cmd = _resolve_action_cmd(
                        src,
                        sync_action.command,
                        sync_action.args,
                        workbench_url=sandbox.base_url,
                        data_dir=tmp_hub,
                        config_path=cfg_path,
                        state_dir=state_dir,
                        source_namespace=manifest.source_namespace,
                    )
                except ValueError as exc:
                    _record("security_and_syntax", False, str(exc))
                    return _fail_early_blocked_sandbox()

                extra_env = {
                    "RAW_MEMORY_CONFORMANCE_FIXTURE": "1",
                    "PYTHONDONTWRITEBYTECODE": "1",
                }
                has_fixture_dir = not fixture_dir.is_symlink() and fixture_dir.is_dir()
                if has_fixture_dir:
                    extra_env["RAW_MEMORY_FIXTURE_DIR"] = str(fixture_dir)
                env = build_sanitized_plugin_env(
                    data_dir=tmp_hub,
                    workbench_url=sandbox.base_url,
                    plugin_dir=src,
                    config_path=cfg_path,
                    state_dir=state_dir,
                    plugin_privacy=manifest.default_privacy,
                    plugin_device_bound=manifest.default_device_bound,
                    passthrough_keys=manifest.env_passthrough,
                    extra=extra_env,
                )

                # Pass 1: Initial sync
                p1 = _run_bounded_subprocess(
                    cmd,
                    cwd=src,
                    env=env,
                    timeout_s=effective_timeout_s,
                )
                if p1.timed_out:
                    _record(
                        "sandbox_sync_pass1",
                        False,
                        f"Pass 1 timed out after {effective_timeout_s:g}s",
                    )
                elif p1.exec_error is not None:
                    _record(
                        "sandbox_sync_pass1",
                        False,
                        f"Failed to execute sync command: {p1.exec_error}",
                    )
                elif p1.returncode != 0:
                    _record(
                        "sandbox_sync_pass1",
                        False,
                        f"exit={p1.returncode} stderr={(p1.stderr or p1.stdout).strip()[:280]}",
                    )
                else:
                    with sandbox._lock:
                        p1_ingested = list(sandbox.ingested_events)
                        p1_batches = list(sandbox.batch_results)
                        p1_val_errors = list(sandbox.validation_errors)

                    created_p1 = sum(int(r.get("created") or 0) for r in p1_batches)
                    metrics["pass1_events_received"] = len(p1_ingested)
                    metrics["pass1_created"] = created_p1
                    if p1_val_errors:
                        _record("sandbox_schema", False, "; ".join(p1_val_errors[:3]))
                    elif has_fixture_dir and created_p1 == 0:
                        _record("sandbox_sync_pass1", False, "Fixture sync succeeded but ingested 0 events")
                    else:
                        _record(
                            "sandbox_sync_pass1",
                            True,
                            f"ingested {created_p1} events via /api/v2/events/batch",
                        )

                    # Verify namespace isolation & fail-closed privacy compliance
                    ns_bad = [
                        e.get("source")
                        for e in p1_ingested
                        if str(e.get("source") or "") != manifest.source_namespace
                    ]
                    if ns_bad:
                        _record(
                            "namespace_isolation",
                            False,
                            f"Events emitted outside declared source_namespace '{manifest.source_namespace}': {sorted(set(map(str, ns_bad)))}",
                        )
                    elif p1_ingested:
                        _record("namespace_isolation", True, f"All events use '{manifest.source_namespace}'")

                    # If manifest declares local_only default, fixture sync MUST NOT emit shareable events!
                    if manifest.default_privacy == "local_only" and p1_ingested:
                        leaked = [
                            (e.get("provenance") or {}).get("source_id")
                            for e in p1_ingested
                            if str((e.get("privacy") or {}).get("tier") or "shareable") != "local_only"
                        ]
                        if leaked:
                            _record(
                                "privacy_default",
                                False,
                                f"Plugin declares default_privacy=local_only but emitted non-local_only events: {leaked[:3]}",
                            )
                        else:
                            _record("privacy_default", True, "All events obey default_privacy=local_only")

                    if manifest.default_device_bound and sandbox.ingested_events:
                        missing = sum(
                            (event.get("privacy") or {}).get("device_bound") is not True
                            for event in sandbox.ingested_events
                        )
                        _record(
                            "device_bound", not missing,
                            f"{missing} events missing the declared device boundary",
                        )

                    # Verify non-empty signal hygiene & rate/body bounds
                    if p1_ingested:
                        empty_signal_ids: list[str] = []
                        oversized_ids: list[str] = []
                        for ev_raw in p1_ingested:
                            c_obj = ev_raw.get("content") if isinstance(ev_raw.get("content"), dict) else {}
                            ex_txt = " ".join(
                                str(x.get("text") or "").strip()
                                for x in (c_obj.get("excerpts") or [])
                                if isinstance(x, dict)
                            ).strip()
                            title_s = str(c_obj.get("title") or "").strip()
                            body_s = str(
                                c_obj.get("text")
                                or c_obj.get("transcript")
                                or c_obj.get("summary")
                                or ex_txt
                                or ""
                            ).strip()
                            sid_lbl = str((ev_raw.get("provenance") or {}).get("source_id") or "?")
                            if not title_s and not body_s:
                                empty_signal_ids.append(sid_lbl)
                            if len(body_s) > manifest.max_body_chars:
                                oversized_ids.append(sid_lbl)
                        if empty_signal_ids:
                            _record(
                                "signal_hygiene",
                                False,
                                f"Emitted empty-signal events with blank title & body: {empty_signal_ids[:3]}",
                            )
                        elif len(p1_ingested) > manifest.rate_cap_per_sync:
                            _record(
                                "signal_hygiene",
                                False,
                                f"Emitted {len(p1_ingested)} events in one sync (exceeds rate_cap_per_sync={manifest.rate_cap_per_sync})",
                            )
                        else:
                            if oversized_ids:
                                warnings.append(
                                    f"有 {len(oversized_ids)} 条事件正文超过 max_body_chars={manifest.max_body_chars}，建议截断或分块"
                                )
                            _record(
                                "signal_hygiene",
                                True,
                                f"All {len(p1_ingested)} events carry non-empty signal within rate_cap={manifest.rate_cap_per_sync}",
                            )

                    # Pass 2: Immediate re-sync MUST be 100% idempotent (created == 0 and updated == 0)
                    prev_batches = len(p1_batches)
                    p2 = _run_bounded_subprocess(
                        cmd,
                        cwd=src,
                        env=env,
                        timeout_s=effective_timeout_s,
                    )
                    with sandbox._lock:
                        p2_batches = list(sandbox.batch_results[prev_batches:])
                        all_ingested = list(sandbox.ingested_events)

                    created_p2 = sum(int(r.get("created") or 0) for r in p2_batches)
                    updated_p2 = sum(int(r.get("updated") or 0) for r in p2_batches)
                    metrics["pass2_created"] = created_p2
                    metrics["pass2_updated"] = updated_p2
                    if p2.timed_out:
                        _record("idempotency_pass2", False, f"Pass 2 timed out after {effective_timeout_s:g}s")
                    elif p2.exec_error is not None:
                        _record(
                            "idempotency_pass2",
                            False,
                            f"Pass 2 failed to execute sync command: {p2.exec_error}",
                        )
                    elif p2.returncode != 0:
                        _record("idempotency_pass2", False, f"Pass 2 failed with exit={p2.returncode}")
                    elif created_p2 != 0 or updated_p2 != 0:
                        _record(
                            "idempotency_pass2",
                            False,
                            f"Non-idempotent sync: Pass 2 created={created_p2}, updated={updated_p2} (expected 0/0)",
                        )
                    else:
                        _record("idempotency_pass2", True, "2nd sync created 0 duplicates and 0 spurious updates")

                    # Pass 3: Verify content_hash update contract when an existing event's content changes
                    if all_ingested:
                        sample_ev = json.loads(json.dumps(all_ingested[0]))
                        # This edit is a third observation. Reusing the first poll's
                        # timestamp would correctly be rejected as an out-of-order replay.
                        sample_ev["t_observed"] = time.time_ns() // 1_000_000
                        c_mut = sample_ev.setdefault("content", {})
                        orig_text = str(c_mut.get("text") or c_mut.get("summary") or c_mut.get("title") or "")
                        c_mut["text"] = f"{orig_text}\n[conformance-v2-content-hash-update]".strip()
                        prov_mut = sample_ev.setdefault("provenance", {})
                        prov_mut.pop("content_hash", None)
                        prov_mut.pop("source_hash", None)
                        upd_res = sandbox.store.ingest_event(RawEventIn.model_validate(sample_ev))
                        metrics["content_hash_update_status"] = upd_res.get("status")
                        if upd_res.get("status") == "updated":
                            _record(
                                "content_hash_upsert",
                                True,
                                "Modified event content triggers in-place content_hash update (status=updated)",
                            )
                        else:
                            _record(
                                "content_hash_upsert",
                                False,
                                f"Expected status='updated' on modified content, got {upd_res.get('status')!r}",
                            )
            finally:
                sandbox.stop()
    elif run_fixture_sync:
        warnings.append("插件未声明可测试的 sync action，跳过沙箱同步幂等校验")

    return {
        "ok": len(errors) == 0,
        "plugin_id": manifest.id,
        "version": manifest.version,
        "source_namespace": manifest.source_namespace,
        "checks": checks,
        "errors": errors,
        "warnings": warnings,
        "metrics": metrics,
    }
