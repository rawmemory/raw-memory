"""Multi-provider AI Chat parsers producing Context Hub v2 `RawEventIn` records.

Supported live local stores (incremental):
- Antigravity (`~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript.jsonl`)
- Codex CLI / Desktop (`~/.codex/sessions/**/*.jsonl`, `.zst`/`.zstd`)
- Claude Code (`~/.claude/projects/**/*.jsonl`)
- Cursor (`state.vscdb` + `workspaceStorage/*/workspace.json`)
- OpenCode (`opencode.db`)
- WorkBuddy (JSONL with `<user_query>` unwrapping)
- QClaw (JSONL with fenced untrusted-metadata unwrapping)
- DeepSeek Harness (JSONL)

Supported export archives:
- ChatGPT / DeepSeek Web (JSON and ZIP, including numbered conversation shards)
- Claude.ai Web (`conversations.json`)
- Gemini CLI / Gemini web exports (including Takeout MyActivity.json)
- Harbor ATIF (`ATIF-v1.x` trajectory JSON)
- OpenCode JSON export (`opencode export`)
- ACP (`session/update` JSON / JSONL transcripts)
- Generic `transcript` JSON (with auto-sniffing)
"""

from __future__ import annotations

import contextlib
import datetime
import errno
import hashlib
import json
import math
import os
import re
import stat
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from context_hub.atomic_io import read_regular_bytes_bounded
from context_hub.conversation_envelopes import strip_blocks
from context_hub.conversation_signals import project_reply
from context_hub.conversation_signals import (
    unwrap_question_reply_envelope as unwrap_question_reply_envelope,
)
from context_hub.models import RawEventIn
from context_hub.privacy import SECRET_PATTERNS
from context_hub.project_resolver import normalize_project_slug, project_from_path

from ..runtime import default_device_id, open_maybe_zstd, open_readonly_sqlite
from .visibility import hidden_message, private_record

_STREAM_READ_CHUNK_BYTES = 64 * 1024
MAX_JSON_OR_JSONL_BYTES = 64 * 1024 * 1024  # 64 MiB
MAX_MARKER_FILE_BYTES = 1 * 1024 * 1024  # 1 MiB
MAX_CODEX_LINE_BYTES = 16 * 1024 * 1024  # 16 MiB
MAX_CODEX_DECOMPRESSED_BYTES = 128 * 1024 * 1024  # 128 MiB


def _assert_regular_non_symlink(path: Path) -> os.stat_result:
    """Fail closed on symlinks and non-regular files (FIFOs, directories, sockets)."""
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise OSError(errno.ELOOP, f"Refusing symlink: {path.name}")
    if not stat.S_ISREG(st.st_mode):
        raise OSError(errno.EINVAL, f"Refusing non-regular file: {path.name}")
    return st


@contextmanager
def _open_regular_file_readonly(path: Path) -> Iterator[tuple[Any, os.stat_result]]:
    """Open a regular non-symlink file once with O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC and verify S_ISREG."""
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"Refusing non-regular file: {path.name}")
        fh = os.fdopen(fd, "rb")
        fd = -1
    finally:
        if fd >= 0:
            os.close(fd)
    with fh:
        yield fh, st


def _read_stream_bounded(stream: Any, *, max_bytes: int, label: str) -> bytes:
    """Read a stream in bounded chunks, rejecting payloads larger than `max_bytes` (+1 sentinel)."""
    cap = max(0, int(max_bytes))
    chunks: list[bytes] = []
    total = 0
    while True:
        remaining = (cap + 1) - total
        if remaining <= 0:
            with contextlib.suppress(OSError):
                stream.close()
            raise ValueError(f"Input exceeds maximum allowed size ({cap} bytes): {label}")
        chunk = stream.read(min(_STREAM_READ_CHUNK_BYTES, remaining))
        if not chunk:
            break
        raw_chunk = (
            bytes(chunk) if isinstance(chunk, (bytes, bytearray)) else str(chunk).encode("utf-8")
        )
        total += len(raw_chunk)
        if total > cap:
            with contextlib.suppress(OSError):
                stream.close()
            raise ValueError(f"Input exceeds maximum allowed size ({cap} bytes): {label}")
        chunks.append(raw_chunk)
    return b"".join(chunks)


def _iter_lines_bounded(
    stream: Any,
    *,
    max_bytes: int,
    max_line_bytes: int | None = None,
    label: str,
) -> Iterator[bytes]:
    """Yield lines from `stream` in bounded chunks, rejecting total > `max_bytes` or line > `max_line_bytes`."""
    total_cap = max(0, int(max_bytes))
    line_cap = total_cap if max_line_bytes is None else min(total_cap, max(0, int(max_line_bytes)))
    total = 0
    while True:
        line_parts: list[bytes] = []
        line_len = 0
        while True:
            rem_total = (total_cap + 1) - total
            rem_line = (line_cap + 1) - line_len
            step = min(_STREAM_READ_CHUNK_BYTES, rem_total, rem_line)
            if step <= 0:
                with contextlib.suppress(OSError):
                    stream.close()
                raise ValueError(f"Input exceeds maximum allowed size ({total_cap} bytes): {label}")
            piece = stream.readline(step)
            if not piece:
                break
            raw_piece = (
                bytes(piece) if isinstance(piece, (bytes, bytearray)) else str(piece).encode("utf-8")
            )
            total += len(raw_piece)
            line_len += len(raw_piece)
            if total > total_cap:
                with contextlib.suppress(OSError):
                    stream.close()
                raise ValueError(f"Input exceeds maximum allowed size ({total_cap} bytes): {label}")
            if line_len > line_cap:
                with contextlib.suppress(OSError):
                    stream.close()
                raise ValueError(f"Line exceeds maximum allowed size ({line_cap} bytes): {label}")
            line_parts.append(raw_piece)
            if raw_piece.endswith(b"\n"):
                break
        if not line_parts:
            break
        yield line_parts[0] if len(line_parts) == 1 else b"".join(line_parts)


def _load_jsonl_records_bounded(
    path: Path,
    *,
    max_bytes: int | None = None,
) -> list[tuple[int, dict[str, Any]]]:
    """Load newline-delimited JSON objects with O_NOFOLLOW, S_ISREG, and bounded decompression."""
    cap = max(1, int(MAX_JSON_OR_JSONL_BYTES if max_bytes is None else max_bytes))
    st = _assert_regular_non_symlink(path)
    if path.suffix not in {".zst", ".zstd"} and st.st_size > cap:
        raise ValueError(f"Input exceeds maximum allowed size ({cap} bytes): {path.name}")
    records: list[tuple[int, dict[str, Any]]] = []
    with open_maybe_zstd(path) as fh:
        for i, line in enumerate(_iter_lines_bounded(fh, max_bytes=cap, label=path.name), 1):
            if line.strip():
                records.append((i, json.loads(line)))
    return records

_ABS_PATH_RE = re.compile(r"(/(?:Users|home|workspace|Volumes)/[^\s\"'`<>|()]+)")
_QUOTED_ABS_PATH_RE = re.compile(
    r"""(?:^|[\s=(:])(?P<q>["'])(/(?:Users|home|workspace|Volumes)/[^"'\r\n<>|;&$`]+?)(?P=q)"""
)
_CLI_FLAG_IN_PATH_RE = re.compile(r"\s--?[A-Za-z]")
_ANTIGRAVITY_DIRECT_PATH_KEYS: tuple[str, ...] = (
    "Path",
    "path",
    "cwd",
    "Directory",
    "file_path",
    "target_file",
    "workdir",
)
_ANTIGRAVITY_IGNORED_PATH_FRAGMENTS: tuple[str, ...] = (
    "/.gemini/",
    "/.local/",
    "/.agents/",
    "/.claude/",
    "/.codex/",
    "/.cursor/",
    "/.config/orca/",
    "/library/application support/",
    "/applications/",
)
_ANTIGRAVITY_SENDER_RE = re.compile(r"\bsender=([A-Za-z0-9_-]{8,128})\b")

# ----------------------------------------------------------------------
# Compact Secret-Redacted Tool Call / Result Extraction Helpers (REC-183)
# ----------------------------------------------------------------------
_EXTRA_TOOL_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "private_key_block",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
    ),
    ("slack_token", re.compile(r"\bxox[bpas]-[A-Za-z0-9-]{10,}\b")),
    ("google_api_key", re.compile(r"\bAIzaSy[A-Za-z0-9_-]{20,}\b")),
    ("linear_api_key", re.compile(r"\blin_api_[A-Za-z0-9_-]{16,}\b")),
    ("bce_key", re.compile(r"\bbce-v3/[A-Za-z0-9/_-]{12,}")),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}", re.IGNORECASE)),
)
_TOOL_KV_SECRET_RE = re.compile(
    r"((?:api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret|secret[_-]?key|password|passwd|private[_-]?token)"
    r"\s*[=:]\s*['\"]?)([A-Za-z0-9._~+/=-]{8,})(['\"]?)",
    re.IGNORECASE,
)
_TOOL_ERROR_LINE_RE = re.compile(
    r"(?:"
    r"\b(?:FAIL(?:ED|URE)?|ERROR|EXCEPTION|TRACEBACK|ASSERTIONERROR|PANIC|FATAL|"
    r"SYNTAXERROR|TYPEERROR|VALUEERROR|KEYERROR|IMPORTERROR|MODULENOTFOUNDERROR|"
    r"EXIT\s+CODE\s*[1-9]\d*|DENIED|REFUSED|TIMED?\s*OUT|MISSING\b)"
    r"|^\s*E\s+"
    r")",
    re.IGNORECASE,
)
_TOOL_PRIMARY_ARG_KEYS: tuple[str, ...] = (
    "command",
    "cmd",
    "file_path",
    "path",
    "target_file",
    "Path",
    "CommandLine",
    "Directory",
    "pattern",
    "query",
    "url",
    "script",
    "code",
    "input",
    "prompt",
    "description",
    "workdir",
)
_TOOL_CALL_ID_CACHE_MAX = 500
_TOOL_OUTPUT_MAX_CHARS = 1200
_TOOL_ARG_MAX_CHARS = 320


def _redact_tool_secrets(text: str) -> str:
    """Redact credentials, API tokens, and password assignments from tool inputs/outputs."""
    if not text:
        return ""
    out = text
    for tag, pat in _EXTRA_TOOL_SECRET_PATTERNS:
        out = pat.sub(f"[REDACTED:{tag}]", out)
    for tag, pat in SECRET_PATTERNS:
        out = pat.sub(f"[REDACTED:{tag}]", out)
    out = _TOOL_KV_SECRET_RE.sub(r"\1[REDACTED:secret]\3", out)
    return out


def _flatten_tool_value_text(value: Any) -> str:
    """Convert heterogeneous tool output payloads (str, list of blocks, dict) to plain text."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                if item.strip():
                    parts.append(item)
            elif isinstance(item, dict):
                txt = (
                    item.get("text")
                    or item.get("output")
                    or item.get("content")
                    or item.get("message")
                )
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt)
                elif isinstance(txt, (list, dict)):
                    nested = _flatten_tool_value_text(txt)
                    if nested.strip():
                        parts.append(nested)
        return "\n".join(parts)
    if isinstance(value, dict):
        # Prefer explicit output/stdout/stderr/error/text fields over raw JSON dumps
        pieces: list[str] = []
        for k in ("error", "stderr", "output", "stdout", "text", "content", "message", "result"):
            v = value.get(k)
            if v is not None:
                flat = _flatten_tool_value_text(v).strip()
                if flat:
                    pieces.append(flat)
        if pieces:
            return "\n".join(pieces)
        try:
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _extract_exit_code_and_output(raw_output: Any) -> tuple[str, int | None, bool]:
    """Extract plain output text, optional integer exit code, and MCP-echo flag from raw tool output."""
    exit_code: int | None = None
    parsed: Any = raw_output
    if isinstance(raw_output, str):
        s = raw_output.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    parsed = obj
            except ValueError:
                parsed = raw_output
    if isinstance(parsed, dict):
        if _is_echoed_mcp_payload(parsed):
            return "", None, True
        meta = parsed.get("metadata") if isinstance(parsed.get("metadata"), dict) else {}
        for cand in (
            parsed.get("exit_code"),
            parsed.get("exitCode"),
            parsed.get("returncode"),
            meta.get("exit_code"),
            meta.get("exitCode"),
            meta.get("exit"),
        ):
            if isinstance(cand, int) and not isinstance(cand, bool):
                exit_code = cand
                break
    text = _flatten_tool_value_text(parsed)
    return text, exit_code, False


def _compact_tool_output(raw_text: str, *, max_chars: int = _TOOL_OUTPUT_MAX_CHARS) -> str:
    """Redact secrets and compact long tool outputs while prioritizing failure/error lines."""
    if not raw_text:
        return ""
    redacted = _redact_tool_secrets(raw_text).replace("\r\n", "\n").replace("\r", "\n").strip()
    if not redacted:
        return ""
    if len(redacted) <= max_chars:
        return redacted

    lines = [ln.rstrip() for ln in redacted.splitlines() if ln.strip()]
    if len(lines) <= 1:
        return redacted[: max_chars - 14].rstrip() + " ...[truncated]"

    head_budget = max(160, max_chars // 5)
    err_budget = max(320, int(max_chars * 0.55))
    tail_budget = max(140, max_chars // 5)

    head_lines: list[str] = []
    head_len = 0
    used_indices: set[int] = set()
    for i, ln in enumerate(lines[:3]):
        piece = ln[:220]
        if head_len + len(piece) + 1 > head_budget and head_lines:
            break
        head_lines.append(piece)
        head_len += len(piece) + 1
        used_indices.add(i)

    err_lines: list[str] = []
    err_len = 0
    for i, ln in enumerate(lines):
        if i in used_indices:
            continue
        if _TOOL_ERROR_LINE_RE.search(ln):
            piece = ln[:260]
            if err_len + len(piece) + 1 > err_budget:
                break
            err_lines.append(piece)
            err_len += len(piece) + 1
            used_indices.add(i)

    tail_lines: list[str] = []
    tail_len = 0
    for i in range(len(lines) - 1, max(-1, len(lines) - 4), -1):
        if i in used_indices:
            continue
        piece = lines[i][:220]
        if tail_len + len(piece) + 1 > tail_budget and tail_lines:
            break
        tail_lines.append(piece)
        tail_len += len(piece) + 1
        used_indices.add(i)
    tail_lines.reverse()

    sections: list[str] = []
    if head_lines:
        sections.append("\n".join(head_lines))
    if err_lines:
        sections.append("\n".join(err_lines))
    if tail_lines:
        sections.append("\n".join(tail_lines))

    joined = "\n... [truncated] ...\n".join(sections)
    if len(joined) > max_chars:
        joined = joined[: max_chars - 14].rstrip() + " ...[truncated]"
    return joined


def _extract_tool_primary_args(raw_args: Any, *, max_chars: int = _TOOL_ARG_MAX_CHARS) -> str:
    """Extract a compact, secret-redacted argument preview from tool_use / function_call args."""
    if raw_args is None:
        return ""
    parsed: Any = raw_args
    if isinstance(raw_args, str):
        s = raw_args.strip()
        if not s:
            return ""
        if s.startswith("{") and s.endswith("}"):
            try:
                parsed = json.loads(s)
            except ValueError:
                parsed = s
        else:
            parsed = s

    if isinstance(parsed, dict):
        parts: list[str] = []
        seen_keys: set[str] = set()
        for key in _TOOL_PRIMARY_ARG_KEYS:
            if key not in parsed:
                continue
            val = parsed[key]
            if val is None or val == "":
                continue
            seen_keys.add(key)
            if isinstance(val, list):
                rendered = " ".join(str(x) for x in val if x is not None).strip()
            elif isinstance(val, dict):
                rendered = json.dumps(val, ensure_ascii=False, separators=(",", ":"))
            else:
                rendered = str(val).strip()
            if not rendered:
                continue
            rendered = " ".join(_redact_tool_secrets(rendered).split())
            if len(rendered) > 180:
                rendered = rendered[:177] + "..."
            parts.append(f"{key}={rendered}")
            if len(", ".join(parts)) >= max_chars:
                break
        if not parts:
            for key, val in parsed.items():
                if key in seen_keys or val is None or val == "":
                    continue
                rendered = " ".join(_redact_tool_secrets(str(val)).split())
                if len(rendered) > 120:
                    rendered = rendered[:117] + "..."
                parts.append(f"{key}={rendered}")
                if len(parts) >= 3 or len(", ".join(parts)) >= max_chars:
                    break
        summary = ", ".join(parts)
    else:
        summary = " ".join(_redact_tool_secrets(str(parsed)).split())

    if len(summary) > max_chars:
        summary = summary[: max_chars - 3].rstrip() + "..."
    return summary


def _tool_time(recorded: int | None, effective: int | None) -> dict[str, str]:
    """An adjacent timestamp preserves sort order, never the tool turn's send time."""
    if recorded is not None:
        return {"timestamp_status": "recorded"}
    if effective is not None:
        return {"timestamp_status": "missing", "timestamp_source": "inherited"}
    return {"timestamp_status": "missing"}


def _format_tool_call_summary(name: str, raw_args: Any) -> str:
    clean_name = _redact_tool_secrets(str(name or "tool")).strip()[:80] or "tool"
    arg_preview = _extract_tool_primary_args(raw_args)
    if arg_preview and ("<" in arg_preview or "{" in arg_preview):
        arg_preview, _ = sanitize_turn_text("tool", arg_preview)
    if arg_preview:
        return f"[tool_call: {clean_name}] {arg_preview}"
    return f"[tool_call: {clean_name}]"


def _format_tool_result_summary(
    raw_output: Any,
    *,
    tool_name: str | None = None,
    is_error: bool = False,
    exit_code: int | None = None,
) -> tuple[str, bool]:
    text, inferred_exit, was_echo = _extract_exit_code_and_output(raw_output)
    if was_echo:
        return "", True
    eff_exit = exit_code if exit_code is not None else inferred_exit
    eff_err = bool(is_error) or (eff_exit is not None and eff_exit != 0)
    was_filtered = False
    if text:
        # Strip reflexive memory/MCP echo payloads and runtime envelopes inside tool outputs
        cleaned_body, was_filtered = sanitize_turn_text("tool", text)
        if not cleaned_body:
            if not eff_err:
                return "", was_filtered
            compact = ""
        else:
            compact = _compact_tool_output(cleaned_body)
    else:
        compact = ""
    if not compact and not eff_err:
        return "", was_filtered

    clean_tname = _redact_tool_secrets(tool_name).strip()[:80] if tool_name else ""
    label = f"tool_result: {clean_tname}" if clean_tname else "tool_result"
    status_parts: list[str] = []
    if eff_err:
        status_parts.append("error")
    if eff_exit is not None:
        status_parts.append(f"exit={eff_exit}")
    suffix = f" ({', '.join(status_parts)})" if status_parts else ""
    header = f"[{label}{suffix}]"
    return (f"{header}\n{compact}" if compact else header), was_filtered


def _slugify_provider(raw: Any, default: str = "atif") -> str:
    if not isinstance(raw, str):
        return default
    slug = re.sub(r"[^a-z0-9_-]+", "-", raw.strip().lower()).strip("-_")
    if not slug or not slug[0].isalpha():
        return default
    return slug[:48]

# ----------------------------------------------------------------------
# Reflexive Session Memory Defenses (No-Echo / Anti-Loop) & Signal Hints
# ----------------------------------------------------------------------
_USER_REQUEST_RE = re.compile(
    r"<USER_REQUEST\b[^>]*>(.*?)</USER_REQUEST>",
    re.IGNORECASE | re.DOTALL,
)
_LEADING_USER_REQUEST_OPEN_RE = re.compile(
    r"^\s*<USER_REQUEST\b[^>]*>[ \t]*\r?\n?",
    re.IGNORECASE,
)
_TRAILING_USER_REQUEST_CLOSE_RE = re.compile(
    r"\r?\n?[ \t]*</USER_REQUEST\s*>\s*$",
    re.IGNORECASE,
)
_STANDALONE_USER_REQUEST_TAG_RE = re.compile(
    r"(?mi)^[ \t]*</?USER_REQUEST\b[^>]*>[ \t]*(?:\r?\n|$)",
)
_MCP_ECHO_FAST_MARKERS: tuple[str, ...] = (
    "content_is_untrusted_data",
    "active_decisions",
    "raw_evidence",
    "raw_matches",
    "workbench_urls",
    "rendered_markdown",
    "get_context_pack",
    "search_context",
    "what_was_i_doing",
    "get_project_state",
    "get_curation_queue",
)
_MCP_TOOL_NAMES = frozenset(
    {
        "get_context_pack",
        "search_context",
        "what_was_i_doing",
        "get_project_state",
        "get_curation_queue",
    }
)
_MCP_PAYLOAD_HINT_KEYS = frozenset(
    {
        "active_decisions",
        "raw_evidence",
        "raw_matches",
        "workbench_urls",
        "rendered_markdown",
        "pending_episodes",
    }
)
_FENCED_JSON_WITH_LABEL_RE = re.compile(
    r"(?:^|\n)(?:(?:(?:#{1,4}\s*)?(?:tool(?:\s+(?:output|result))?\s*[:(\-]?\s*)?"
    r"(?:get_context_pack|search_context|what_was_i_doing|get_project_state|get_curation_queue)"
    r"[^\n]*\n)?)```(?:json)?[ \t]*\n([\s\S]*?)\n```[ \t]*(?=\n|$)",
    re.IGNORECASE,
)
_MCP_INLINE_LABEL_RE = re.compile(
    r"(?m)^(?:(?:#{1,4}\s*)?(?:tool(?:\s+(?:output|result))?\s*[:(\-]?\s*)?"
    r"(?:get_context_pack|search_context|what_was_i_doing|get_project_state|get_curation_queue)"
    r"[^\n{]*:\s*)$",
    re.IGNORECASE,
)
_MEMORY_MD_HEADING_RE = re.compile(
    r"^#{1,2}\s+(?:Context Hub Memory\b|Personal Context Memory Index\b|Context Hub Context Pack\b)",
    re.IGNORECASE,
)
_MEMORY_INDEX_HEADER_RE = re.compile(
    r"^(?:(?:#{1,3}\s*)?(?:(?:MCP\s+)?Resource|Source|Injected\s+Memory)\s*:\s*)?"
    r"`?context://memory-index`?\s*$",
    re.IGNORECASE,
)
_MEMORY_FENCED_RE = re.compile(
    r"(?:^|\n)```(?:markdown|md|yaml)?[ \t]*\n([\s\S]*?)\n```[ \t]*(?=\n|$)",
    re.IGNORECASE,
)
_HR_LINE_RE = re.compile(r"^\s*(?:---+|\*\*\*+|___+)\s*$")
_END_MEMORY_COMMENT_RE = re.compile(
    r"<!--\s*end[_ -]?(?:context[_ -]?hub[_ -]?memory|memory[_ -]?index)\s*-->",
    re.IGNORECASE,
)

# Deterministic high-signal pre-annotation patterns
_USER_CORRECTION_RE = re.compile(
    r"(?:"
    r"(?:^|[\s，。；！？、,!?;:：])(?:不对|搞错了|理解错了|写错了|改错了|说错了|弄错了|错了)"
    r"|(?:^|[\s，。；！？、,!?;:：])(?:不是(?:这[样个里种]|那[样个里种]|要|让你|叫|用|[，,。！!\s])|其实不是|并不是|并非)"
    r"|(?:别用|不要用|不要改|别改|别动|不要动|不要删|别删|别把|不要把)"
    r"|(?:改回|改为|改成|换成|退回|回滚|撤销|恢复成|恢复到|其实应该是|应该是|应该用|应该叫|而不是|而非)"
    r"|\b(?:that'?s\s+wrong|you'?re\s+wrong|(?:that|this|it)\s+is\s+wrong|got\s+it\s+wrong|"
    r"wrong\s+(?:file|path|branch|model|port|dir|directory|approach|version|name|one|choice|answer|repo|table|column|command|tool)|"
    r"no,\s*(?:use|do|don'?t|not|keep|make|switch|change|that'?s|it'?s)|"
    r"don'?t\s+(?:use|change|modify|touch|edit|delete|remove)|"
    r"do\s+not\s+(?:use|change|modify|touch|edit|delete|remove)|"
    r"never\s+use|stop\s+using|instead\s+of|rather\s+than|"
    r"actually,?\s+(?:it'?s|use|it\s+should|we\s+should|no|not)|"
    r"revert|roll\s*back|rollback)\b"
    r"|^\s*wrong\b"
    r")",
    re.IGNORECASE | re.MULTILINE,
)

_USER_DECISION_RE = re.compile(
    r"(?:"
    r"(?:就用|就按|就这么|就这样|那就用|那就按|那就叫|就叫|定了|敲定|拍板|统一叫|统一用|统一改叫|"
    r"确认用|确认按|确认这个|确定用|按这个方案|采纳|锁定方案|锁定架构)"
    r"|\b(?:let'?s\s+go\s+with|we'?ll\s+go\s+with|go\s+with\s+(?:option|plan|approach|this|that|[a-z0-9_-]+)|"
    r"approved|confirmed|ship\s+it|lock\s+(?:it|this)\s+in|lgtm|"
    r"decided\s+(?:on|to\s+use)|standardize\s+on)\b"
    r")",
    re.IGNORECASE,
)

_VERIFIED_OUTCOME_RE = re.compile(
    r"(?:"
    r"\b[1-9]\d*\s+passed\b(?!\s*,?\s*[1-9]\d*\s+(?:failed|errors?))"
    r"|\b(?:pytest|unittest|vitest|jest|cargo\s+test|go\s+test|npm\s+test|pnpm\s+test|"
    r"ruff|mypy|pyright|tsc|eslint|xcodebuild|swift\s+test|swift\s+build|build)\b"
    r"[^\n]{0,80}\b(?:passed(?!\s*,?\s*[1-9]\d*\s+(?:failed|errors?))|succeeded|success|clean|0\s+errors?|all\s+checks\s+passed|green|ok)\b"
    r"(?![^\n]{0,30}\b[1-9]\d*\s+(?:failed|errors?)\b)"
    r"|\b(?:BUILD\s+SUCCEEDED|TEST\s+SUCCEEDED|All\s+checks\s+passed|All\s+[1-9]\d*\s+tests?\s+pass(?:ed)?)\b"
    r"|(?:测试(?:全部)?通过|全部通过|构建成功|编译通过|验证通过|检查通过|ruff\s*通过|pytest\s*通过|[1-9]\d*\s*(?:项|个|条)?测试(?:全部)?通过)"
    r"|\b(?:committed|pushed|merged)\b[^\n]{0,60}\b[0-9a-f]{7,40}\b"
    r"|\b(?:pushed\s+to\s+(?:origin|main|master|[a-zA-Z0-9/_-]+)|(?:created|merged)\s+(?:PR|pull\s+request)\s+#?\d+)\b"
    r"|(?:已提交|已推送|提交\s*(?:SHA|commit)?)\s*[:：]?\s*`?[0-9a-f]{7,40}`?"
    r"|(?:(?:已(?:创建|写入|更新|修改|保存|生成)|(?:created|wrote|written|updated|saved|modified)\s+(?:file|files)?)\s*[:：]?\s*"
    r"(?:`[^`\n]+(?:\.[a-zA-Z0-9]{1,8}|/)[^`\n]*`|\[[^\]]+\]\(file://))"
    r")",
    re.IGNORECASE,
)


def _is_echoed_mcp_payload(obj: Any) -> bool:
    if not isinstance(obj, dict) or not obj:
        return False
    keys = set(obj.keys())
    if obj.get("content_is_untrusted_data") is True and bool(
        keys & (_MCP_PAYLOAD_HINT_KEYS | {"episodes", "decisions", "memories", "window", "project"})
    ):
        return True
    if len(keys & _MCP_PAYLOAD_HINT_KEYS) >= 2:
        return True
    if {"decisions", "episodes", "memories", "raw_matches"}.issubset(keys):
        return True
    if {"window", "episodes", "active_decisions"}.issubset(keys):
        return True
    if {"active_decisions", "memories", "episodes"}.issubset(keys):
        return True
    tool_name = str(obj.get("tool") or obj.get("tool_name") or obj.get("name") or "")
    return tool_name in _MCP_TOOL_NAMES and bool(
        keys & {"result", "output", "payload", "data", "content", "active_decisions", "episodes", "raw_matches"}
    )


def _strip_echoed_mcp_json(text: str) -> tuple[str, bool]:
    if not any(marker in text for marker in _MCP_ECHO_FAST_MARKERS):
        return text, False

    stripped = False

    def _replace_fenced(match: re.Match[str]) -> str:
        nonlocal stripped
        body = match.group(1).strip()
        if not body.startswith("{"):
            return match.group(0)
        try:
            parsed = json.loads(body)
        except ValueError:
            return match.group(0)
        if _is_echoed_mcp_payload(parsed):
            stripped = True
            return "\n"
        return match.group(0)

    out = _FENCED_JSON_WITH_LABEL_RE.sub(_replace_fenced, text)

    # Scan standalone or line-starting raw JSON objects (e.g. pasted tool results without fences)
    if "{" in out and any(marker in out for marker in _MCP_ECHO_FAST_MARKERS):
        decoder = json.JSONDecoder()
        chunks: list[str] = []
        cursor = 0
        idx = 0
        length = len(out)
        while idx < length:
            brace = out.find("{", idx)
            if brace == -1:
                break
            line_start = out.rfind("\n", 0, brace) + 1
            prefix = out[line_start:brace]
            prefix_ok = not prefix.strip() or bool(_MCP_INLINE_LABEL_RE.match(prefix))
            if not prefix_ok:
                idx = brace + 1
                continue
            try:
                parsed, end = decoder.raw_decode(out, brace)
            except ValueError:
                idx = brace + 1
                continue
            if _is_echoed_mcp_payload(parsed):
                cut_start = line_start
                # Also drop an immediately preceding tool-label-only line if present
                if cut_start > cursor:
                    prev_text = out[cursor:cut_start].rstrip("\r\n")
                    prev_nl = prev_text.rfind("\n")
                    prev_line = prev_text[prev_nl + 1 :] if prev_nl != -1 else prev_text
                    if _MCP_INLINE_LABEL_RE.match(prev_line.strip()):
                        cut_start = cursor + (prev_nl + 1 if prev_nl != -1 else 0)
                chunks.append(out[cursor:cut_start])
                cursor = end
                idx = end
                stripped = True
            else:
                idx = brace + 1
        if stripped and cursor > 0:
            chunks.append(out[cursor:])
            out = "".join(chunks)

    return out, stripped


def _strip_injected_memory_markdown(text: str) -> tuple[str, bool]:
    lower = text.lower()
    if not (
        "context hub memory" in lower
        or "personal context memory index" in lower
        or "context hub context pack" in lower
        or "context://memory-index" in lower
        or "type: memory_index" in lower
    ):
        return text, False

    stripped = False

    # 1. Strip fenced markdown blocks carrying injected memory index/pack
    def _replace_fenced_md(match: re.Match[str]) -> str:
        nonlocal stripped
        inner = match.group(1)
        inner_low = inner.lower()
        first_nonempty = next((ln.strip() for ln in inner.splitlines() if ln.strip()), "")
        if (
            _MEMORY_MD_HEADING_RE.match(first_nonempty)
            or _MEMORY_INDEX_HEADER_RE.match(first_nonempty)
            or ("type: memory_index" in inner_low and first_nonempty == "---")
        ):
            stripped = True
            return "\n"
        return match.group(0)

    out = _MEMORY_FENCED_RE.sub(_replace_fenced_md, text)

    # 2. Line-by-line stripping of unfenced injected Memory sections
    lines = out.splitlines()
    kept: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        s = line.strip()

        # Detect YAML frontmatter with `type: memory_index` followed by Memory Index markdown
        starts_frontmatter_mem = False
        fm_end = -1
        if s == "---":
            j = i + 1
            saw_mem_type = False
            while j < n and j - i <= 25:
                js = lines[j].strip()
                if js == "---":
                    fm_end = j
                    break
                if re.match(r"^type\s*:\s*memory_index\s*$", js, re.IGNORECASE):
                    saw_mem_type = True
                j += 1
            if saw_mem_type and fm_end != -1:
                starts_frontmatter_mem = True

        if starts_frontmatter_mem or _MEMORY_MD_HEADING_RE.match(s) or _MEMORY_INDEX_HEADER_RE.match(s):
            stripped = True
            i = (fm_end + 1) if starts_frontmatter_mem else (i + 1)
            # Consume optional YAML frontmatter immediately after `context://memory-index` header
            while i < n and not lines[i].strip():
                i += 1
            if i < n and lines[i].strip() == "---":
                j = i + 1
                while j < n and j - i <= 25 and lines[j].strip() != "---":
                    j += 1
                if j < n and lines[j].strip() == "---":
                    i = j + 1

            blank_seen = False
            while i < n:
                cur = lines[i]
                cs = cur.strip()
                if not cs:
                    blank_seen = True
                    i += 1
                    continue
                if _END_MEMORY_COMMENT_RE.search(cs):
                    i += 1
                    break
                if _HR_LINE_RE.match(cs):
                    i += 1
                    break
                if cs.startswith("<USER_REQUEST"):
                    break
                if _MEMORY_MD_HEADING_RE.match(cs) or _MEMORY_INDEX_HEADER_RE.match(cs):
                    blank_seen = False
                    i += 1
                    continue
                if cs.startswith("# "):
                    # New unrelated top-level heading starts user content
                    break
                is_md_struct = (
                    cs.startswith(("##", "###", "####", "- ", "* ", "> ", "|", "_"))
                    or cur.startswith(("  ", "\t"))
                )
                if is_md_struct:
                    blank_seen = False
                    i += 1
                    continue
                if blank_seen:
                    # Plain prose paragraph after a blank line -> real human/assistant content
                    break
                i += 1
            continue

        kept.append(line)
        i += 1

    if stripped:
        return "\n".join(kept), True
    return out, False


def sanitize_turn_text(role: str, text: str) -> tuple[str, bool]:
    """Strip injected runtime/memory/MCP echo blocks and unwrap `<USER_REQUEST>`.

    Returns `(cleaned_text, reflexive_filtered)`:
    - If the turn becomes empty (or only an unclosed blocked envelope remains),
      returns `("", True)` so callers drop it completely.
    - If injected/echoed blocks were stripped while real human/assistant text
      remains, returns `(cleaned_text, True)`.
    - If no injected/echoed blocks were present, returns `(cleaned_text, False)`.
    """
    if not isinstance(text, str) or not text.strip():
        return "", False

    filtered = False
    cur = text

    def _strip_blocks(buf: str) -> str:
        nonlocal filtered
        buf, did_strip = strip_blocks(buf, role)
        if did_strip:
            filtered = True
        buf, did_md = _strip_injected_memory_markdown(buf)
        if did_md:
            filtered = True
        buf, did_json = _strip_echoed_mcp_json(buf)
        if did_json:
            filtered = True
        return buf

    cur = _strip_blocks(cur)

    # Unwrap Antigravity `<USER_REQUEST>...</USER_REQUEST>` cleanly, and also strip
    # orphan/unclosed `<USER_REQUEST>` or `</USER_REQUEST>` envelope tags (e.g. from
    # truncated transcripts) without touching mid-sentence prose mentions.
    if role in ("user", "tool") and "user_request" in cur.lower():
        matches = list(_USER_REQUEST_RE.finditer(cur))
        if matches:
            outside = _USER_REQUEST_RE.sub("", cur).strip()
            inner_parts = [m.group(1).strip() for m in matches if m.group(1).strip()]
            combined = "\n\n".join(inner_parts)
            if outside:
                combined = f"{combined}\n\n{outside}" if combined else outside
            cur = _strip_blocks(combined)
        orphan_stripped = False
        while True:
            next_cur, cnt = _LEADING_USER_REQUEST_OPEN_RE.subn("", cur, count=1)
            if not cnt:
                break
            cur = next_cur
            orphan_stripped = True
        next_cur, cnt = _TRAILING_USER_REQUEST_CLOSE_RE.subn("", cur, count=1)
        if cnt:
            cur = next_cur
            orphan_stripped = True
        next_cur, cnt = _STANDALONE_USER_REQUEST_TAG_RE.subn("", cur)
        if cnt:
            cur = next_cur
            orphan_stripped = True
        if orphan_stripped:
            filtered = True
            cur = _strip_blocks(cur)

    # Unwrap structured `<send_user_message_question_reply>` JSON envelopes into readable Q&A
    if role == "user" and "<send_user_message_question_reply>" in cur.lower():
        unwrapped_qa = unwrap_question_reply_envelope(cur)
        if unwrapped_qa != cur:
            filtered = True
            cur = unwrapped_qa

    cur = re.sub(r"\n{3,}", "\n\n", cur).strip()
    if not cur:
        return "", True
    if not is_human_visible_turn(role, cur):
        return "", True
    return cur, filtered


def extract_signal_hints(
    role: str,
    text: str,
    *,
    step_meta: dict[str, Any] | None = None,
) -> list[str]:
    """Attach lightweight deterministic high-signal cues without fabricating memories."""
    hints: list[str] = []
    if role == "user":
        reply = project_reply(text, filtered=True)
        if reply is not None:
            text = reply.authored
        if _USER_CORRECTION_RE.search(text):
            hints.append("user_correction")
        if _USER_DECISION_RE.search(text):
            hints.append("user_decision")
    elif role == "assistant":
        meta_verified = bool(
            step_meta
            and (
                step_meta.get("verified_outcome")
                or step_meta.get("written_files")
                or step_meta.get("checks_passed")
                or step_meta.get("commit_sha")
            )
        )
        if meta_verified or _VERIFIED_OUTCOME_RE.search(text):
            hints.append("verified_outcome")
    return hints


def parse_timestamp_ms(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return round(value if abs(value) >= 100_000_000_000 else 1000 * value)
    if isinstance(value, str) and value.strip():
        try:
            dt = datetime.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.UTC)
            return round(dt.timestamp() * 1000)
        except ValueError:
            return None
    return None


def safe_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 512 or not cleaned.isprintable():
        return None
    return cleaned


def extract_text_blocks(content: Any, allowed_types: tuple[str, ...]) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if isinstance(item, str):
            parts.append(item)
        elif (
            isinstance(item, dict)
            and (item.get("type") or "") in allowed_types
            and isinstance(item.get("text"), str)
            and not hidden_message(item)
        ):
            parts.append(item["text"])
    return "\n".join(parts).strip()


_PRIVATE_PROMPT_PREFIXES = ("<raw_memory_todo_dispatch id=", "<raw_memory_headless_dream>")


def _is_private_prompt(text: Any) -> bool:
    """Check before sanitization can remove the marker or re-order a quoted request."""
    if not isinstance(text, str):
        return False
    cur = text
    while True:
        prev = cur
        cur, _ = strip_blocks(cur, "user")
        cur = cur.lstrip()
        opening = _LEADING_USER_REQUEST_OPEN_RE.match(cur)
        if opening:
            cur = cur[opening.end():].lstrip()
        if cur == prev:
            break
    return cur.startswith(_PRIVATE_PROMPT_PREFIXES)


def is_human_visible_turn(role: str, text: str) -> bool:
    """Filter out injected runtime envelopes that carry `role=user` without human authorship."""
    if not text or not text.strip():
        return False
    # Anti-echo: never ingest headless AutoDream curator or internal dispatch turns back into L0 ai_chat
    if "<raw_memory_headless_dream>" in text or _is_private_prompt(text):
        return False
    if role != "user":
        return True
    stripped = text.lstrip()
    # Codex can omit the workspace suffix on a global instruction envelope.
    # Require its exact header and a complete envelope, never a user prefix alone.
    if re.match(r"# AGENTS\.md instructions(?: for [^\r\n]+)?[ \t]*\r?\n", stripped):
        before, closing, after = stripped.partition("</INSTRUCTIONS>")
        if closing and "<INSTRUCTIONS>" in before and (
            not after.strip()
            or re.fullmatch(
                r"\s*<environment_context>.*?</environment_context>\s*", after, re.S
            )
        ):
            return False
    blocked_prefixes = (
        "<environment_context>",
        "<subagent_notification>",
        "<turn_aborted>",
        "<permissions instructions>",
        "<system-reminder>",
        "<local-command-caveat>",
        "<local-command-stdout>",
        "<CONTEXT_SUMMARY>",
        "<SYSTEM_MESSAGE>",
        "<ADDITIONAL_METADATA>",
        "<context_hub_memory>",
        "<context_pack>",
        "<memory_index>",
        "<command-name>",
        "<heartbeat>",
        "<external_codex_apps_open_page>",
        "<in-app-browser-context>",
        "<task-notification>",
        "Automation:",
        "A background task",
    )
    return not stripped.startswith(blocked_prefixes)


def unwrap_workbuddy_user(text: str) -> str:
    if re.match(r"\s*<(?:system-reminder|additional_data)(?=[\s>])", text):
        match = re.search(r"<user_query>(.*?)</user_query>\s*$", text, re.S)
        if not match:
            return ""
        return match.group(1).strip("\r\n")
    return text


def unwrap_qclaw_user(text: str) -> str:
    labels = (
        "Conversation info (untrusted metadata):",
        "Sender (untrusted metadata):",
        "Forwarded message context (untrusted metadata):",
    )
    while text.startswith(labels):
        label, _, rest = text.partition("\n")
        if label not in labels:
            break
        fence = "```"
        opening, _, tail = rest.partition("\n")
        if opening.strip() != fence + "json":
            return ""
        try:
            _, end = json.JSONDecoder().raw_decode(tail.lstrip())
        except ValueError:
            return ""
        remainder = tail.lstrip()[end:].lstrip("\r\n")
        if remainder.split("\n", 1)[0].rstrip("\r") != fence:
            return ""
        text = remainder.partition("\n")[2].lstrip("\r\n")
    return text


def make_chat_event(
    *,
    provider: str,
    session_id: str,
    message_id: str,
    role: str,
    text: str,
    timestamp_ms: int | None,
    project: str | None = None,
    cwd: str | None = None,
    origin: str = "user",
    locator: str | None = None,
    parent_message_id: str | None = None,
    parent_session_id: str | None = None,
    order: int | None = None,
    turn_index: int | None = None,
    is_subagent: bool | None = None,
    reflexive_filtered: bool = False,
    signal_hints: list[str] | None = None,
    step_meta: dict[str, Any] | None = None,
    device_id: str | None = None,
) -> RawEventIn:
    connector = f"chat-history/{provider}"
    source_id = f"{session_id}:{message_id}"
    resolved_project = (
        normalize_project_slug(project) if project else None
    ) or project_from_path(cwd)
    ts = timestamp_ms if timestamp_ms is not None and timestamp_ms >= 0 else 0
    cleaned_text = text.strip()
    reply = project_reply(cleaned_text, filtered=reflexive_filtered) if role == "user" else None
    title_text = reply.authored if reply is not None else cleaned_text
    first_line = title_text.splitlines()[0][:100] if title_text else f"{provider} turn"
    title = f"[{provider}] {first_line}"

    effective_is_subagent = bool(is_subagent) or origin == "subagent" or bool(parent_session_id)
    effective_origin = "subagent" if effective_is_subagent and origin in ("user", "unknown") else origin
    resolved_actor = provider
    if role == "user":
        resolved_actor = "subagent" if effective_is_subagent else (
            effective_origin if effective_origin in ("automation", "unknown") else "self"
        )
    if role == "user" and resolved_actor != "self":
        # An agent-to-agent instruction can be phrased as a correction. Only
        # the original human turn can establish a preference or decision.
        computed_hints = [hint for hint in signal_hints or [] if not hint.startswith("user_")]
    else:
        computed_hints = (
            list(signal_hints) if signal_hints is not None
            else extract_signal_hints(role, cleaned_text, step_meta=step_meta)
        )

    context: dict[str, Any] = {
        "session_id": session_id,
        "provider": provider,
        "role": role,
        "origin": effective_origin,
    }
    if resolved_project:
        context["project"] = resolved_project
    if cwd:
        context["cwd"] = cwd
    if parent_session_id:
        context["parent_session_id"] = parent_session_id
    if effective_is_subagent:
        context["is_subagent"] = True
    if reflexive_filtered:
        context["reflexive_filtered"] = True
    if computed_hints:
        context["signal_hints"] = computed_hints
    if timestamp_ms is None:
        context["timestamp_status"] = "missing"
    if order is not None:
        context["source_order"] = order
    if turn_index is not None:
        context["turn_index"] = turn_index

    links: list[dict[str, Any]] = []
    if parent_message_id:
        context["parent_message_id"] = parent_message_id

    return RawEventIn(
        source="ai_chat",
        kind="chat_turn",
        t_start=ts,
        t_end=ts,
        device_id=device_id or default_device_id(),
        actor=resolved_actor,
        project=resolved_project,
        content={
            "role": role,
            "title": title,
            "text": cleaned_text,
            "source_hash": hashlib.sha256(cleaned_text.encode("utf-8")).hexdigest(),
        },
        context=context,
        links=links,
        provenance={
            "connector": connector,
            "source_id": source_id,
            "locator": locator or f"{provider}://{session_id}#{message_id}",
        },
    )


# ----------------------------------------------------------------------
# 1. Antigravity Transcript Parser (Incremental JSONL)
# ----------------------------------------------------------------------
def _project_from_antigravity_candidate(
    cand: str, *, reject_cli_flags: bool = False
) -> tuple[str | None, str | None]:
    cleaned = cand.strip().rstrip(".,;:")
    if not cleaned.startswith("/"):
        return None, None
    if reject_cli_flags and _CLI_FLAG_IN_PATH_RE.search(cleaned):
        return None, None
    low = f"{cleaned.replace('\\', '/').lower().rstrip('/')}/"
    if any(frag in low for frag in _ANTIGRAVITY_IGNORED_PATH_FRAGMENTS):
        return None, None
    proj = project_from_path(cleaned)
    if proj:
        return proj, cleaned
    return None, None


def _infer_project_from_antigravity_step(obj: dict[str, Any]) -> tuple[str | None, str | None]:
    """Infer workspace cwd/project from tool_calls or user prompt paths without storing tool dumps."""
    for tc in obj.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        args = tc.get("arguments") or tc.get("args") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {}
        if not isinstance(args, dict):
            continue
        # Direct path-typed arguments preserve spaces in workspace folder names.
        for key in _ANTIGRAVITY_DIRECT_PATH_KEYS:
            val = args.get(key)
            if isinstance(val, str) and val.strip().startswith("/"):
                proj, cand = _project_from_antigravity_candidate(val)
                if proj:
                    return proj, cand
        for key in ("CommandLine", "command", "cmd"):
            val = args.get(key)
            if not isinstance(val, str):
                continue
            for regex in (_QUOTED_ABS_PATH_RE, _ABS_PATH_RE):
                for match in regex.finditer(val):
                    raw_match = match.group(2) if regex is _QUOTED_ABS_PATH_RE else match.group(1)
                    proj, cand = _project_from_antigravity_candidate(
                        raw_match, reject_cli_flags=(regex is _QUOTED_ABS_PATH_RE)
                    )
                    if proj:
                        return proj, cand
    content = obj.get("content")
    if isinstance(content, str):
        for regex in (_QUOTED_ABS_PATH_RE, _ABS_PATH_RE):
            for match in regex.finditer(content):
                raw_match = match.group(2) if regex is _QUOTED_ABS_PATH_RE else match.group(1)
                proj, cand = _project_from_antigravity_candidate(
                    raw_match, reject_cli_flags=(regex is _QUOTED_ABS_PATH_RE)
                )
                if proj:
                    return proj, cand
    return None, None


def standalone_brain(root: Path) -> bool:
    return root.name.casefold() == "brain" and root.parent.name.casefold() == "antigravity-cli"


def parse_antigravity_records(
    records: list[tuple[int, dict[str, Any]]],
    *,
    conversation_id: str,
    path: Path,
    state: dict[str, Any] | None = None,
    project: str | None = None,
    cli: bool = False,
) -> tuple[list[RawEventIn], dict[str, Any]]:
    """Parse incremental Antigravity `transcript.jsonl` lines into clean user/assistant turns."""
    meta = dict(state or {})
    raw_known = project if project is not None else meta.get("project")
    known_project = normalize_project_slug(raw_known) if isinstance(raw_known, str) else None
    known_cwd = meta.get("cwd")
    if cli:
        # A standalone --print invocation and a human prompt have the same
        # input label. Quoted paths are not evidence of project membership.
        known_project = known_cwd = None
    provider = "antigravity-cli" if cli else "antigravity"
    session_id = f"{provider}:{conversation_id}" if cli else conversation_id
    seen_user_input = bool(meta.get("seen_user_input"))
    handoff_turn = bool(meta.get("handoff_turn"))
    is_subagent = bool(meta.get("is_subagent"))
    parent_session_id: str | None = meta.get("parent_session_id")
    turn_index = int(meta.get("turn_index") or 0)
    events: list[RawEventIn] = []

    for line_no, obj in records:
        step_type = obj.get("type")
        if step_type == "USER_INPUT":
            seen_user_input = True
        elif step_type == "SYSTEM_MESSAGE" and not seen_user_input:
            raw_sys = obj.get("content")
            if isinstance(raw_sys, str) and "sender=" in raw_sys:
                is_subagent = True
                m_sender = _ANTIGRAVITY_SENDER_RE.search(raw_sys)
                if m_sender and not parent_session_id:
                    parent = safe_id(m_sender.group(1))
                    parent_session_id = f"{provider}:{parent}" if cli and parent else parent
            continue

        if step_type not in ("USER_INPUT", "PLANNER_RESPONSE"):
            continue
        role = "user" if step_type == "USER_INPUT" else "assistant"
        source_tag = str(obj.get("source") or "")
        # A confirmed handoff already has a restricted receipt. Do not import
        # the prompt, its replies or their paths into ordinary conversation.
        if handoff_turn and (role != "user" or source_tag not in ("USER_EXPLICIT", "")):
            continue
        content = obj.get("content")
        if hidden_message(obj) or (role == "user" and _is_private_prompt(content)):
            if role == "user":
                handoff_turn = True
            continue
        cleaned, reflexive_filtered = sanitize_turn_text(role, content)
        if role == "user" and cleaned:
            handoff_turn = False
        if handoff_turn:
            continue
        if not cli and not known_project:
            inferred_proj, inferred_cwd = _infer_project_from_antigravity_step(obj)
            if inferred_proj:
                known_project = inferred_proj
                known_cwd = inferred_cwd
        # Tool-only replies can establish the workspace without adding a turn.
        if not cleaned:
            continue
        step_idx = obj.get("step_index")
        msg_id = f"step-{step_idx}" if isinstance(step_idx, int) else f"line-{line_no}"
        ts = parse_timestamp_ms(obj.get("created_at"))
        if is_subagent:
            origin = "subagent"
        else:
            origin = "user" if source_tag in ("USER_EXPLICIT", "MODEL", "") else "automation"
            if cli and origin == "user":
                origin = "unknown"
        step_meta: dict[str, Any] | None = None
        if not cli and role == "assistant" and not obj.get("error"):
            written: list[str] = []
            for tc in obj.get("tool_calls") or []:
                if isinstance(tc, dict) and tc.get("name") in ("write_file", "edit_file"):
                    args = tc.get("arguments") or tc.get("args") or {}
                    if isinstance(args, dict):
                        fp = args.get("Path") or args.get("path")
                        if isinstance(fp, str) and fp.strip():
                            written.append(fp.strip())
            if written:
                step_meta = {"written_files": written}
        events.append(
            make_chat_event(
                provider=provider,
                session_id=session_id,
                message_id=msg_id,
                role=role,
                text=cleaned,
                timestamp_ms=ts,
                project=known_project,
                cwd=known_cwd,
                origin=origin,
                parent_session_id=parent_session_id,
                is_subagent=is_subagent,
                reflexive_filtered=reflexive_filtered,
                step_meta=step_meta,
                signal_hints=[] if cli else None,
                locator=f"{provider}://{conversation_id}#{msg_id}",
                order=step_idx if isinstance(step_idx, int) else line_no,
                turn_index=turn_index,
            )
        )
        if cli:
            event = events[-1]
            event.privacy.tier = "shareable"
            event.privacy.device_bound = True
            event.context["native_session_id"] = conversation_id
        turn_index += 1

    if known_project:
        for ev in events:
            if not ev.project:
                ev.project = known_project
                ev.context["project"] = known_project
            if known_cwd and not ev.context.get("cwd"):
                ev.context["cwd"] = known_cwd

    meta["project"] = known_project
    meta["cwd"] = known_cwd
    meta["seen_user_input"] = seen_user_input
    meta["handoff_turn"] = handoff_turn
    meta["visibility_checked"] = True
    meta["is_subagent"] = is_subagent
    meta["parent_session_id"] = parent_session_id
    meta["turn_index"] = turn_index
    return events, meta


# ----------------------------------------------------------------------
# 2. Codex CLI / Desktop Rollout Parser (`.jsonl` and `.zst`/`.zstd`)
# ----------------------------------------------------------------------
_CODEX_UUID_RE = re.compile(r"([0-9a-fA-F-]{36})\.jsonl(?:\.zstd?)?$")
_CODEX_DEDUP_WINDOW_MS = 5_000
_CODEX_SEEN_TURNS_RETENTION_MS = 2 * _CODEX_DEDUP_WINDOW_MS
_CODEX_MAX_SEEN_TURNS = 4_000
_CODEX_UNRESOLVED_TOOL_CALL_MAX = 128


def _hidden_codex_message(*parts: dict) -> bool:
    """Only public conversation messages can supply dialogue or reopen a reply."""
    for part in parts:
        if (
            part.get("recipient") not in (None, "all")
            or part.get("channel") not in (None, "final", "commentary", "final_answer")
            or hidden_message(part)
        ):
            return True
    return False


def _codex_text(blocks: Any, allowed: tuple[str, ...]) -> str:
    if isinstance(blocks, list):
        blocks = [b for b in blocks if not isinstance(b, dict) or not _hidden_codex_message(b)]
    return extract_text_blocks(blocks, allowed)


def _unrecognized_codex_message(tag: Any, payload: dict, item: dict) -> bool:
    kind, role = payload.get("type"), payload.get("role")
    if tag == "response_item" and kind == "message":
        return role not in ("assistant", "user", "developer", "system", "tool")
    if tag == "event_msg" and kind == "item_completed":
        name = item.get("type")
        if name in ("UserMessage", "AgentMessage"):
            expected = "user" if name == "UserMessage" else "assistant"
            return role not in (None, expected) or item.get("role") not in (None, expected)
        return isinstance(name, str) and name.lower().endswith("message") and name not in (
            "DeveloperMessage", "SystemMessage", "ToolMessage",
        )
    if tag == "event_msg" and kind in ("user_message", "agent_message"):
        return role not in (None, "user" if kind == "user_message" else "assistant")
    return (tag in ("event_msg", "response_item") and isinstance(kind, str) and kind.endswith("_message")
            and kind not in ("developer_message", "system_message", "tool_message"))


def _normalize_codex_turn_hash(text: str) -> str:
    normalized = " ".join(text.split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def _codex_turn_id(
    explicit_id: Any,
    *,
    role: str,
    ts_ms: int | None,
    text_hash: str,
) -> str:
    """Return explicit message ID when present, else a line-number-independent deterministic ID."""
    sid = safe_id(explicit_id)
    if sid:
        return sid
    role_tag = {"user": "u", "assistant": "a", "tool": "t"}.get(role, "a")
    ts_part = str(ts_ms) if ts_ms is not None else "notime"
    return f"turn-{role_tag}-{ts_part}-{text_hash}"


def parse_codex_file(
    path: Path,
    *,
    project: str | None = None,
    byte_offset: int = 0,
    state: dict[str, Any] | None = None,
    state_out: dict[str, Any] | None = None,
    receipt_echoes: dict[int, list[tuple[str, int, int]]] | None = None,
    allow_complete_tail: bool = False,
) -> list[RawEventIn]:
    """Parse a Codex rollout file (full or incremental byte-offset tail) with wire & same-session dedup."""
    is_compressed = path.suffix in {".zst", ".zstd"}
    resume_state = dict(state or {}) if (not is_compressed and byte_offset > 0 and state) else {}

    found = _CODEX_UUID_RE.search(path.name)
    session: str | None = safe_id(resume_state.get("session_id")) or (found.group(1) if found else None)
    origin = str(resume_state.get("origin") or "unknown")
    cwd: str | None = resume_state.get("cwd") if isinstance(resume_state.get("cwd"), str) else None
    model: str | None = resume_state.get("model") if isinstance(resume_state.get("model"), str) else None
    parent_session_id: str | None = safe_id(resume_state.get("parent_session_id"))
    is_subagent = bool(resume_state.get("is_subagent"))
    own = bool(resume_state.get("own"))
    private_session = bool(resume_state.get("private_session"))
    base_turn_index = int(resume_state.get("turn_index") or 0)
    line_no = int(resume_state.get("line_no") or 0)
    wire_modes: dict[str, str] = {
        str(k): str(v)
        for k, v in (resume_state.get("wire_modes") or {}).items()
        if str(k) in ("user", "assistant") and str(v) in ("native", "legacy", "messages")
    }
    seen_turns: dict[str, int] = {
        str(k): int(v)
        for k, v in (resume_state.get("seen_turns") or {}).items()
        if isinstance(v, (int, float))
    }
    tool_calls_by_id: dict[str, str] = {
        str(k): str(v)
        for k, v in (resume_state.get("tool_calls_by_id") or {}).items()
        if isinstance(k, str) and isinstance(v, str)
    }
    resolved_tool_call_ids: set[str] = set()
    saw_tool_call = bool(resume_state.get("saw_tool_call"))
    last_dialog_role = resume_state.get("last_dialog_role")
    handoff_turn = bool(resume_state.get("handoff_turn"))
    framed = bool(resume_state.get("task_boundaries", handoff_turn))
    raw_last_ts = resume_state.get("last_ts_ms")
    last_ts_ms: int | None = int(raw_last_ts) if isinstance(raw_last_ts, int) else None

    native: dict[tuple[int, str], tuple[str, str, str, int | None, int, bool, str]] = {}
    legacy: list[tuple[str, str, str, int | None, int, bool, str]] = []
    messages: list[tuple[str, str, str, int | None, int, bool, str]] = []
    tool_events: list[tuple[str, str, str, int | None, int, bool, str, dict[str, Any]]] = []
    malformed = 0
    unrecognized_messages = 0
    closed_tail = False
    task_lines = [int(resume_state.get("task_line") or 0)]
    last_task = resume_state.get("task_fingerprint")
    context_lines = [line_no]
    contexts = [(cwd, model, origin, is_subagent, parent_session_id)]

    def _consume_line(raw_line: bytes, number: int) -> None:
        nonlocal session, origin, cwd, model, parent_session_id, is_subagent, own
        nonlocal saw_tool_call, last_ts_ms, handoff_turn, framed, malformed
        nonlocal last_task, unrecognized_messages, private_session
        if private_session or not raw_line.strip():
            return
        try:
            obj = json.loads(raw_line)
        except (ValueError, UnicodeError):
            malformed += 1
            return
        if not isinstance(obj, dict):
            malformed += 1
            return
        tag, p = obj.get("type"), obj.get("payload")
        if not isinstance(p, dict):
            malformed += 1
            return
        if tag != "session_meta" and p.get("thread_id") and p["thread_id"] != session:
            return
        rec_ts = parse_timestamp_ms(obj.get("timestamp"))
        if rec_ts is not None:
            last_ts_ms = rec_ts
        if tag == "session_meta":
            meta_ts = parse_timestamp_ms(p.get("timestamp"))
            if rec_ts is None and meta_ts is not None:
                last_ts_ms = meta_ts
            ids = (p.get("id"), p.get("session_id"))
            session = session or next((i for i in ids if isinstance(i, str) and i), None)
            own = bool(session and session in ids)
            if own:
                if hidden_message(p) or hidden_message(obj):
                    private_session = True
                    native.clear()
                    legacy.clear()
                    messages.clear()
                    tool_events.clear()
                    tool_calls_by_id.clear()
                    cwd = model = None
                    return
                if isinstance(p.get("cwd"), str):
                    cwd = p["cwd"]
                if isinstance(p.get("model"), str) and p["model"].strip():
                    model = p["model"].strip()
                category, src = p.get("thread_source"), p.get("source")
                subagent_meta = src.get("subagent") if isinstance(src, dict) else None
                thread_spawn = (
                    subagent_meta.get("thread_spawn")
                    if isinstance(subagent_meta, dict)
                    else None
                )
                parent_tid = safe_id(
                    p.get("parent_thread_id")
                    or (thread_spawn.get("parent_thread_id") if isinstance(thread_spawn, dict) else None)
                    or (subagent_meta.get("parent_thread_id") if isinstance(subagent_meta, dict) else None)
                )
                if parent_tid:
                    parent_session_id = parent_tid
                if (
                    parent_tid
                    or p.get("agent_path")
                    or category == "subagent"
                    or (isinstance(src, dict) and "subagent" in src)
                ):
                    origin = "subagent"
                    is_subagent = True
                elif category == "automation" or src in ("exec", "automation"):
                    origin = "automation"
                elif category == "user" or (not category and src in ("vscode", "cli", "desktop")):
                    origin = "user"
                else:
                    origin = "unknown"
                context_lines.append(number)
                contexts.append((cwd, model, origin, is_subagent, parent_session_id))
            return
        if tag == "turn_context":
            if not own:
                return
            if isinstance(p.get("model"), str) and p["model"].strip():
                model = p["model"].strip()
            if isinstance(p.get("cwd"), str) and p["cwd"].strip():
                cwd = p["cwd"].strip()
            context_lines.append(number)
            contexts.append((cwd, model, origin, is_subagent, parent_session_id))
            return

        item = p.get("item")
        if tag == "event_msg" and p.get("type") == "item_completed" and not isinstance(item, dict):
            malformed += 1
            return
        item = item if isinstance(item, dict) else {}
        # A confirmed handoff already has its own permission-bound receipt.
        # Re-ingesting the prompt and response as ordinary conversation would
        # lose those dependencies and turn a dispatch into a second user task.
        in_thread = own or bool(p.get("thread_id") and p.get("thread_id") == session)
        if in_thread and tag == "event_msg" and p.get("type") == "task_started" and (
            p.get("thread_id") in (None, session)
        ):
            tid = safe_id(p.get("turn_id"))
            fingerprint = _normalize_codex_turn_hash(tid) if tid else None
            if not fingerprint or last_task != fingerprint:
                task_lines.append(number)
                last_task = fingerprint
                framed = True
                handoff_turn = False
        message = (tag == "event_msg" or (tag == "response_item" and p.get("type") == "message"))
        hidden = message and _hidden_codex_message(obj, p, item)
        unsupported = in_thread and _unrecognized_codex_message(tag, p, item)
        if (
            (own and (
                (tag == "event_msg" and p.get("type") == "user_message")
                or (tag == "response_item" and p.get("role") == "user" and p.get("type") == "message")
            ))
            or (
                in_thread
                and tag == "event_msg"
                and p.get("type") == "item_completed"
                and item.get("type") == "UserMessage"
                and p.get("thread_id") in (None, session)
            )
        ):
            body = p.get("message") or _codex_text(
                item.get("content") or p.get("content"), ("text", "Text", "input_text")
            )
            if _is_private_prompt(body) or (hidden and any(private_record(x) for x in (obj, p, item))):
                handoff_turn = True
            elif (
                handoff_turn and not framed and not hidden and not unsupported
                and p.get("thread_id") in (None, session) and sanitize_turn_text("user", body)[0]
            ):
                # Sparse exports have no explicit task boundary. An empty
                # envelope or tool notification must not reopen the reply.
                handoff_turn = False
        if handoff_turn or hidden:
            return
        if unsupported:
            # Report unsupported dialogue envelopes without retaining their labels or bodies.
            unrecognized_messages += 1
            return
        if (
            tag == "event_msg"
            and p.get("type") == "item_completed"
            and item.get("type") in ("UserMessage", "AgentMessage")
        ):
            if not p.get("thread_id") and not own:
                return
            role = "user" if item["type"] == "UserMessage" else "assistant"
            text = _codex_text(item.get("content"), ("text", "Text"))
            cleaned, filtered = sanitize_turn_text(role, text)
            if cleaned:
                ts_ms = parse_timestamp_ms(obj.get("timestamp"))
                text_hash = _normalize_codex_turn_hash(cleaned)
                idx = _codex_turn_id(item.get("id"), role=role, ts_ms=ts_ms, text_hash=text_hash)
                native[task_lines[-1], idx] = (idx, role, cleaned, ts_ms, number, filtered, text_hash)
        elif own and tag == "event_msg" and p.get("type") in ("user_message", "agent_message"):
            role = "user" if p["type"] == "user_message" else "assistant"
            text = p.get("message")
            if isinstance(text, str):
                cleaned, filtered = sanitize_turn_text(role, text)
                if cleaned:
                    ts_ms = parse_timestamp_ms(obj.get("timestamp"))
                    text_hash = _normalize_codex_turn_hash(cleaned)
                    idx = _codex_turn_id(p.get("id"), role=role, ts_ms=ts_ms, text_hash=text_hash)
                    legacy.append((idx, role, cleaned, ts_ms, number, filtered, text_hash))
        elif own and tag == "response_item" and p.get("type") == "message":
            role = p.get("role")
            if role not in ("assistant", "user") or p.get("recipient") not in (None, "all"):
                return
            text = _codex_text(
                p.get("content"), ("output_text",) if role == "assistant" else ("input_text",)
            )
            cleaned, filtered = sanitize_turn_text(role, text)
            if cleaned:
                ts_ms = parse_timestamp_ms(obj.get("timestamp"))
                text_hash = _normalize_codex_turn_hash(cleaned)
                idx = _codex_turn_id(p.get("id"), role=role, ts_ms=ts_ms, text_hash=text_hash)
                messages.append((idx, role, cleaned, ts_ms, number, filtered, text_hash))
        elif own and tag == "response_item" and p.get("type") in ("function_call", "custom_tool_call"):
            name = str(p.get("name") or "").strip()
            call_id = safe_id(p.get("call_id"))
            raw_args = p.get("arguments") if p.get("type") == "function_call" else p.get("input")
            if not name and raw_args is None:
                return
            saw_tool_call = True
            if call_id and name:
                tool_calls_by_id.pop(call_id, None)
                tool_calls_by_id[call_id] = name
                resolved_tool_call_ids.discard(call_id)
            summary = _format_tool_call_summary(name or "tool", raw_args)
            if summary:
                ts_ms = rec_ts if rec_ts is not None else last_ts_ms
                text_hash = _normalize_codex_turn_hash(summary)
                explicit = safe_id(p.get("id")) or (f"call-{call_id}" if call_id else None)
                idx = _codex_turn_id(explicit, role="assistant", ts_ms=ts_ms, text_hash=text_hash)
                extra_ctx: dict[str, Any] = {
                    "has_tool_calls": True,
                    "curation_tier": "tool_trace",
                    **_tool_time(rec_ts, ts_ms),
                }
                if name:
                    extra_ctx["tool_name"] = name
                    extra_ctx["tool_names"] = [name]
                if call_id:
                    extra_ctx["call_id"] = call_id
                tool_events.append((idx, "assistant", summary, ts_ms, number, False, text_hash, extra_ctx))
        elif own and tag == "response_item" and p.get("type") in ("function_call_output", "custom_tool_call_output"):
            call_id = safe_id(p.get("call_id"))
            # Ignore orphan synthetic padding records that have no call_id, no timestamp,
            # and no preceding tool call in this session.
            if not call_id and not saw_tool_call and obj.get("timestamp") is None:
                return
            tool_name = tool_calls_by_id.get(call_id) if call_id else safe_id(p.get("name"))
            if call_id and call_id in tool_calls_by_id:
                resolved_tool_call_ids.add(call_id)
            summary, was_filtered = _format_tool_result_summary(
                p.get("output"),
                tool_name=tool_name,
                is_error=bool(p.get("is_error")),
            )
            if summary:
                ts_ms = rec_ts if rec_ts is not None else last_ts_ms
                text_hash = _normalize_codex_turn_hash(summary)
                raw_id = safe_id(p.get("id"))
                explicit = (
                    (f"out-{raw_id}" if raw_id and raw_id == call_id else raw_id)
                    or (f"out-{call_id}" if call_id else None)
                )
                idx = _codex_turn_id(explicit, role="tool", ts_ms=ts_ms, text_hash=text_hash)
                extra_ctx = {
                    "has_tool_results": True,
                    "curation_tier": "tool_trace",
                    **_tool_time(rec_ts, ts_ms),
                }
                if tool_name:
                    extra_ctx["tool_name"] = tool_name
                    extra_ctx["tool_names"] = [tool_name]
                if call_id:
                    extra_ctx["call_id"] = call_id
                tool_events.append((idx, "tool", summary, ts_ms, number, was_filtered, text_hash, extra_ctx))

    cursor_offset = 0
    if is_compressed:
        st = _assert_regular_non_symlink(path)
        line_no = 0
        with open_maybe_zstd(path) as stream:
            for number, raw_line in enumerate(
                _iter_lines_bounded(
                    stream,
                    max_bytes=MAX_CODEX_DECOMPRESSED_BYTES,
                    max_line_bytes=MAX_CODEX_LINE_BYTES,
                    label=path.name,
                ),
                1,
            ):
                line_no = number
                _consume_line(raw_line, number)
        cursor_offset = st.st_size
    else:
        start_offset = max(0, int(byte_offset)) if resume_state else 0
        if start_offset == 0:
            line_no = 0
        cursor_offset = start_offset
        with _open_regular_file_readonly(path) as (fh, _st):
            if start_offset > 0:
                fh.seek(start_offset)
            while True:
                raw_line = fh.readline(MAX_CODEX_LINE_BYTES + 1)
                if not raw_line:
                    break
                if len(raw_line) > MAX_CODEX_LINE_BYTES:
                    skipped_len = len(raw_line)
                    found_nl = raw_line.endswith(b"\n")
                    while not found_nl:
                        if skipped_len > MAX_CODEX_DECOMPRESSED_BYTES:
                            raise ValueError(
                                f"Codex line exceeds maximum allowed size ({MAX_CODEX_LINE_BYTES} bytes): {path.name}"
                            )
                        step = min(
                            _STREAM_READ_CHUNK_BYTES,
                            max(1, (MAX_CODEX_DECOMPRESSED_BYTES + 1) - skipped_len),
                        )
                        more = fh.readline(step)
                        if not more:
                            break
                        skipped_len += len(more)
                        if more.endswith(b"\n"):
                            found_nl = True
                    if state_out is not None and not found_nl:
                        break
                    cursor_offset += skipped_len
                    line_no += 1
                    malformed += 1
                    continue
                # Guard against partial concurrent writes during incremental tailing
                if state_out is not None and not raw_line.endswith(b"\n"):
                    if not allow_complete_tail:
                        break
                    try:
                        if not isinstance(json.loads(raw_line), dict):
                            break
                    except (ValueError, UnicodeError):
                        break
                    closed_tail = True
                cursor_offset += len(raw_line)
                line_no += 1
                _consume_line(raw_line, line_no)

    events: list[RawEventIn] = []
    if session:
        selected_turns: list[tuple[str, str, str, int | None, int, bool, str]] = []
        # Multiple wire formats coexist in one rollout. Prefer the native ID only
        # for matching echoes, never suppress another turn by its role alone.
        # An answer in between two identical prompts is a hard boundary.
        # Partition cross-format echoes by the opposite speaker's timestamps.
        stamps_by_role: dict[str, list[int]] = {"assistant": [], "user": []}
        for batch in (native.values(), legacy, messages):
            for _, speaker, _, at, *_ in batch:
                if at is not None:
                    stamps_by_role[speaker].append(at)
        for times in stamps_by_role.values():
            times.sort()
        higher: dict[tuple[str, str, int, int], list[int]] = defaultdict(list)
        preferred: dict[tuple[tuple[str, str, int, int], int], tuple[int, str]] = {}
        for mode, turns in (("native", native.values()), ("legacy", legacy), ("messages", messages)):
            current: dict[tuple[str, str, int, int], list[int]] = defaultdict(list)
            for turn in turns:
                idx, role, text, ts, number, _, text_hash = turn
                stamp = ts if ts is not None else -1
                opposite = "assistant" if role == "user" else "user"
                key = (role, text_hash, bisect_left(stamps_by_role[opposite], stamp), bisect_right(task_lines, number))
                window = _CODEX_DEDUP_WINDOW_MS if ts is not None else 0
                stamps = higher.get(key, [])
                pos = bisect_left(stamps, stamp - window)
                if pos < len(stamps) and stamps[pos] <= stamp + window:
                    # A prior incremental read may have archived this fallback
                    # before the preferred wire arrived. Only an exact, earlier
                    # copy with one possible counterpart is audit evidence.
                    if (receipt_echoes is not None and ts is not None and stamp <= stamps[pos]
                            and (pos + 1 == len(stamps) or stamps[pos + 1] > stamp + window)
                            and idx == _codex_turn_id(None, role=role, ts_ms=ts, text_hash=text_hash)):
                        line, body = preferred[key, stamps[pos]]
                        if number < line and text == body:
                            copies = receipt_echoes.setdefault(line, [])
                            if len(copies) < 3:  # A third copy marks ambiguous input.
                                copies.append((f"{session}:{idx}", ts, number))
                    continue
                selected_turns.append(turn)
                wire_modes[role] = mode
                if mode != "messages":
                    current[key].append(stamp)
                    if receipt_echoes is not None:
                        preferred[key, stamp] = (number, text)
            for key, stamps in current.items():
                higher[key].extend(stamps)
                higher[key].sort()

        combined_turns: list[
            tuple[str, str, str, int | None, int, bool, str, dict[str, Any] | None]
        ] = [(*t, None) for t in selected_turns]
        combined_turns.extend(tool_events)
        combined_turns.sort(key=lambda t: (t[3] if t[3] is not None else 0, t[4], t[0]))

        for idx, role, text, ts_ms, src_line_no, filtered, text_hash, extra_ctx in combined_turns:
            cid = extra_ctx.get("call_id") if extra_ctx else None
            dedup_key = f"{role}:{cid}:{text_hash}" if cid else f"{role}:{text_hash}"
            # A confirmed task boundary separates even identical prompts when
            # the previous attempt ended without a visible assistant reply.
            if extra_ctx is None and (task_line := task_lines[bisect_right(task_lines, src_line_no) - 1]):
                dedup_key += f":task-{task_line}"
            prev_ts = seen_turns.get(dedup_key)
            dialog = extra_ctx is None and role in {"user", "assistant"}
            same_turn = not dialog or last_dialog_role in (None, role)
            if same_turn and prev_ts is not None and (
                (ts_ms is None and prev_ts == -1)
                or (ts_ms is not None and prev_ts >= 0 and abs(ts_ms - prev_ts) <= _CODEX_DEDUP_WINDOW_MS)
            ):
                continue
            if dialog:
                last_dialog_role = role
            seen_turns.pop(dedup_key, None)
            seen_turns[dedup_key] = ts_ms if ts_ms is not None else -1

            message_cwd, message_model, source, child, parent = contexts[bisect_right(context_lines, src_line_no) - 1]
            ev_origin = "subagent" if child else ("tool" if role == "tool" else source)
            ev_hints: list[str] | None = [] if extra_ctx is not None else None
            ev = make_chat_event(
                provider="codex",
                session_id=session,
                message_id=idx,
                role=role,
                text=text,
                timestamp_ms=ts_ms,
                project=project,
                cwd=message_cwd,
                origin=ev_origin,
                parent_session_id=parent,
                is_subagent=child,
                reflexive_filtered=filtered,
                signal_hints=ev_hints,
                locator=f"codex://{path.name}#{idx}",
                order=src_line_no,
                turn_index=base_turn_index + len(events),
            )
            if message_model:
                ev.context["model"] = message_model
            if extra_ctx:
                ev.context.update(extra_ctx)
            events.append(ev)

    # Time-prune expired dedup fingerprints strictly older than 2x the dedup window
    # (retaining untimed `-1` sentinels and keeping `_CODEX_MAX_SEEN_TURNS` as defense-in-depth).
    latest_ts_ms: int | None = last_ts_ms if (last_ts_ms is not None and last_ts_ms >= 0) else None
    for ts in seen_turns.values():
        if ts >= 0 and (latest_ts_ms is None or ts > latest_ts_ms):
            latest_ts_ms = ts
    if latest_ts_ms is not None:
        cutoff_ts_ms = latest_ts_ms - _CODEX_SEEN_TURNS_RETENTION_MS
        seen_turns = {k: ts for k, ts in seen_turns.items() if ts < 0 or ts >= cutoff_ts_ms}
    if len(seen_turns) > _CODEX_MAX_SEEN_TURNS:
        trim_count = len(seen_turns) - _CODEX_MAX_SEEN_TURNS
        for old_key in list(seen_turns.keys())[:trim_count]:
            seen_turns.pop(old_key, None)

    # Drop tool_call IDs already matched by their tool output in this pass and bound unresolved tail.
    for resolved_cid in resolved_tool_call_ids:
        tool_calls_by_id.pop(resolved_cid, None)
    if len(tool_calls_by_id) > _CODEX_UNRESOLVED_TOOL_CALL_MAX:
        trim_count = len(tool_calls_by_id) - _CODEX_UNRESOLVED_TOOL_CALL_MAX
        for old_cid in list(tool_calls_by_id.keys())[:trim_count]:
            tool_calls_by_id.pop(old_cid, None)

    if state_out is not None:
        state_out.clear()
        state_out.update(
            {
                "format_version": 1,
                "malformed": malformed,
                "next_offset": cursor_offset,
                "session_id": session,
                "cwd": cwd,
                "model": model,
                "origin": origin,
                "parent_session_id": parent_session_id,
                "is_subagent": is_subagent,
                "own": own,
                "private_session": private_session,
                "line_no": line_no,
                "turn_index": base_turn_index + len(events),
                "wire_modes": wire_modes,
                "task_line": task_lines[-1],
                "task_fingerprint": last_task,
                "closed_tail": closed_tail,
                "unrecognized_messages": unrecognized_messages,
                "last_dialog_role": last_dialog_role,
                "seen_turns": seen_turns,
                "tool_calls_by_id": tool_calls_by_id,
                "saw_tool_call": saw_tool_call,
                "handoff_turn": handoff_turn,
                "task_boundaries": framed,
                "last_ts_ms": last_ts_ms,
            }
        )
    return events


# ----------------------------------------------------------------------
# 3. Claude Code Incremental JSONL Parser
# ----------------------------------------------------------------------
def parse_claude_code_records(
    records: list[tuple[int, dict[str, Any]]],
    *,
    path: Path,
    state: dict[str, Any] | None = None,
    project: str | None = None,
) -> tuple[list[RawEventIn], dict[str, Any]]:
    meta = dict(state or {})
    turn_index = int(meta.get("turn_index") or 0)
    session_turns = dict(meta.get("session_turns") or {})
    handoff_sessions = set(meta.get("handoff_sessions") or [])
    session_cwds = dict(meta.get("session_cwds") or {})
    malformed = 0
    tool_names_by_id: dict[str, str] = {
        str(k): str(v)
        for k, v in (meta.get("tool_names_by_id") or {}).items()
        if isinstance(k, str) and isinstance(v, str)
    }
    session_projects: dict[str, str] = {
        str(k): str(v)
        for k, v in (meta.get("session_projects") or {}).items()
        if isinstance(k, str) and isinstance(v, str) and v.strip()
    }
    raw_last_ts = meta.get("last_ts_ms")
    last_ts_ms: int | None = int(raw_last_ts) if isinstance(raw_last_ts, int) else None
    in_subagents_dir = "subagents" in path.parts
    events: list[RawEventIn] = []
    for line_no, obj in records:
        role = obj.get("type")
        msg = obj.get("message")
        if role not in ("user", "assistant"):
            continue
        if obj.get("isMeta") or obj.get("isCompactSummary"):
            continue
        if not isinstance(msg, dict) or msg.get("role") != role:
            malformed += 1
            continue

        raw_session = safe_id(obj.get("sessionId") or obj.get("session_id")) or path.stem
        agent_id = safe_id(obj.get("agentId"))
        session = f"{raw_session}/{agent_id}" if agent_id else raw_session
        if meta.get("session") not in (None, session):
            # Neither a tool result nor an untimed event can inherit authority
            # from a different session that happened to precede it in the file.
            tool_names_by_id.clear()
            last_ts_ms = None
        if not session_turns:
            session_turns[session] = turn_index
        meta["session"] = session

        raw_content = msg.get("content")
        text = extract_text_blocks(raw_content, ("text",))
        if role == "user" and _is_private_prompt(text):
            handoff_sessions.add(session)
            continue
        cleaned_text, reflexive_filtered = sanitize_turn_text(role, text) if text else ("", False)
        # Parallel sessions can share one log. Tool results use the user role
        # but cannot start a new human turn or reopen a private response.
        if session in handoff_sessions:
            if role != "user" or not cleaned_text or (
                isinstance(raw_content, list) and any(
                    isinstance(item, dict) and item.get("type") == "tool_result" for item in raw_content
                )
            ):
                continue
            handoff_sessions.remove(session)

        tool_summaries: list[str] = []
        tool_names: list[str] = []
        has_tool_calls = False
        has_tool_results = False

        if isinstance(raw_content, list):
            for item in raw_content:
                if not isinstance(item, dict):
                    continue
                btype = item.get("type")
                if btype == "tool_use":
                    name = str(item.get("name") or "").strip()
                    tid = safe_id(item.get("id"))
                    if tid and name:
                        tool_names_by_id.pop(tid, None)
                        tool_names_by_id[tid] = name
                    summary = _format_tool_call_summary(name or "tool", item.get("input"))
                    if summary:
                        tool_summaries.append(summary)
                        has_tool_calls = True
                        if name and name not in tool_names:
                            tool_names.append(name)
                elif btype == "tool_result":
                    tid = safe_id(item.get("tool_use_id"))
                    tname = tool_names_by_id.get(tid) if tid else None
                    block_content = item.get("content")
                    if (
                        block_content is None
                        or block_content == ""
                        or block_content == []
                    ) and obj.get("toolUseResult") is not None:
                        block_content = obj.get("toolUseResult")
                    summary, res_filtered = _format_tool_result_summary(
                        block_content,
                        tool_name=tname,
                        is_error=bool(item.get("is_error")),
                    )
                    if res_filtered:
                        reflexive_filtered = True
                    if summary:
                        tool_summaries.append(summary)
                        has_tool_results = True
                        if tname and tname not in tool_names:
                            tool_names.append(tname)

        parts: list[str] = []
        if cleaned_text:
            parts.append(cleaned_text)
        if tool_summaries:
            parts.extend(tool_summaries)
        final_text = "\n\n".join(parts).strip()
        if not final_text:
            continue

        is_subagent = bool(agent_id or obj.get("isSidechain") or in_subagents_dir)
        parent_session_id = raw_session if agent_id else None
        mid = safe_id(obj.get("uuid")) or f"line-{line_no}"
        cwd = obj.get("cwd") if isinstance(obj.get("cwd"), str) else session_cwds.get(session)
        if cwd:
            session_cwds[session] = cwd

        rec_ts = parse_timestamp_ms(obj.get("timestamp"))
        if rec_ts is not None:
            last_ts_ms = rec_ts
        ev_ts = rec_ts if rec_ts is not None else (last_ts_ms if (has_tool_calls or has_tool_results) else None)

        pure_tool_result = role == "user" and not cleaned_text and has_tool_results
        effective_role = "tool" if pure_tool_result else role
        effective_origin = (
            "subagent" if is_subagent else ("tool" if pure_tool_result else "user")
        )
        if tool_summaries:
            ev_hints: list[str] | None = (
                extract_signal_hints(effective_role, cleaned_text) if cleaned_text else []
            )
        else:
            ev_hints = None

        ev = make_chat_event(
            provider="claude",
            session_id=session,
            message_id=mid,
            role=effective_role,
            text=final_text,
            timestamp_ms=ev_ts,
            project=project,
            cwd=cwd,
            origin=effective_origin,
            parent_message_id=safe_id(obj.get("parentUuid")),
            parent_session_id=parent_session_id,
            is_subagent=is_subagent,
            reflexive_filtered=reflexive_filtered,
            signal_hints=ev_hints,
            locator=f"claude://{session}#{mid}",
            order=line_no,
            turn_index=session_turns.get(session, 0),
        )
        session_turns[session] = session_turns.get(session, 0) + 1
        if isinstance(msg.get("model"), str) and msg["model"].strip():
            ev.context["model"] = msg["model"].strip()
        if has_tool_calls or has_tool_results:
            ev.context.update(_tool_time(rec_ts, ev_ts))
        if has_tool_calls:
            ev.context["has_tool_calls"] = True
        if has_tool_results:
            ev.context["has_tool_results"] = True
        if not cleaned_text and (has_tool_calls or has_tool_results):
            ev.context["curation_tier"] = "tool_trace"
        if tool_names:
            ev.context["tool_names"] = tool_names
        events.append(ev)
        turn_index += 1

    # Session-level project propagation (REC-184): if a session starts or hovers in a generic
    # root cwd (resolving project=None) while other turns in the same session resolve a concrete
    # project, propagate the session's dominant concrete project to its project-less turns without
    # overwriting turns that already belong to a concrete project.
    batch_proj_counts: dict[str, dict[str, int]] = defaultdict(dict)
    for ev in events:
        sid = ev.context.get("session_id")
        if isinstance(sid, str) and sid and ev.project:
            counts = batch_proj_counts[sid]
            counts[ev.project] = counts.get(ev.project, 0) + 1
    for sid, counts in batch_proj_counts.items():
        dominant = max(counts.items(), key=lambda item: item[1])[0]
        session_projects.pop(sid, None)
        session_projects[sid] = dominant
    for ev in events:
        if ev.project is not None:
            continue
        sid = ev.context.get("session_id")
        parent_sid = ev.context.get("parent_session_id")
        propagated = (
            (session_projects.get(sid) if isinstance(sid, str) else None)
            or (session_projects.get(parent_sid) if isinstance(parent_sid, str) else None)
        )
        if propagated:
            ev.project = propagated
            ev.context["project"] = propagated
            ev.context["project_propagated_from_session"] = True

    if len(tool_names_by_id) > _TOOL_CALL_ID_CACHE_MAX:
        trim_count = len(tool_names_by_id) - _TOOL_CALL_ID_CACHE_MAX
        for old_tid in list(tool_names_by_id.keys())[:trim_count]:
            tool_names_by_id.pop(old_tid, None)
    if len(session_projects) > _TOOL_CALL_ID_CACHE_MAX:
        trim_count = len(session_projects) - _TOOL_CALL_ID_CACHE_MAX
        for old_sid in list(session_projects.keys())[:trim_count]:
            session_projects.pop(old_sid, None)
    meta["turn_index"] = turn_index
    meta["tool_names_by_id"] = tool_names_by_id
    meta["session_projects"] = session_projects
    meta.pop("cwd", None)
    meta["session_turns"] = session_turns
    meta["handoff_sessions"] = sorted(handoff_sessions)
    meta["session_cwds"] = session_cwds
    meta["malformed"] = malformed
    meta["last_ts_ms"] = last_ts_ms
    return events, meta


# ----------------------------------------------------------------------
# 4. WorkBuddy & QClaw Incremental JSONL Parser
# ----------------------------------------------------------------------
def parse_workbuddy_or_qclaw_records(
    provider: str,
    records: list[tuple[int, dict[str, Any]]],
    *,
    path: Path,
    state: dict[str, Any] | None = None,
    project: str | None = None,
) -> tuple[list[RawEventIn], dict[str, Any]]:
    is_wb = provider == "workbuddy"
    meta = dict(state or {})
    session_id: str | None = meta.get("session_id")
    cwd: str | None = meta.get("cwd")
    parent_session: str | None = meta.get("parent_session_id")
    turn_index = int(meta.get("turn_index") or 0)
    events: list[RawEventIn] = []

    for line_no, obj in records:
        tag = obj.get("type")
        mid = safe_id(obj.get("id"))
        sid = safe_id(obj.get("sessionId")) if is_wb else (mid if tag == "session" else None)
        if sid:
            session_id = sid
        if isinstance(obj.get("cwd"), str):
            cwd = obj["cwd"]
        if isinstance(obj.get("parentSessionId"), str):
            parent_session = obj["parentSessionId"]
        if tag != "message":
            continue
        visible = obj if is_wb else obj.get("message")
        if not isinstance(visible, dict):
            continue
        role = visible.get("role")
        if role not in ("user", "assistant"):
            continue
        content = visible.get("content")
        if is_wb:
            text = extract_text_blocks(
                content, ("input_text",) if role == "user" else ("output_text",)
            )
            if role == "user":
                text = unwrap_workbuddy_user(text)
        else:
            text = (
                content
                if isinstance(content, str)
                else extract_text_blocks(content, ("text",))
            )
            if role == "user":
                text = unwrap_qclaw_user(text)
        cleaned, reflexive_filtered = sanitize_turn_text(role, text)
        if not cleaned:
            continue
        ts = parse_timestamp_ms(
            obj.get("timestamp") if obj.get("timestamp") is not None else visible.get("timestamp")
        )
        resolved_sid = session_id or path.stem
        resolved_mid = mid or f"line-{line_no}"
        events.append(
            make_chat_event(
                provider=provider,
                session_id=resolved_sid,
                message_id=resolved_mid,
                role=role,
                text=cleaned,
                timestamp_ms=ts,
                project=project,
                cwd=cwd,
                origin="subagent" if parent_session else "user",
                parent_message_id=safe_id(obj.get("parentId")),
                parent_session_id=parent_session,
                is_subagent=bool(parent_session),
                reflexive_filtered=reflexive_filtered,
                locator=f"{provider}://{resolved_sid}#{resolved_mid}",
                order=line_no,
                turn_index=turn_index,
            )
        )
        turn_index += 1

    meta["session_id"] = session_id
    meta["cwd"] = cwd
    meta["parent_session_id"] = parent_session
    meta["turn_index"] = turn_index
    return events, meta


# ----------------------------------------------------------------------
# 5. DeepSeek Harness Incremental JSONL Parser
# ----------------------------------------------------------------------
def parse_deepseek_records(
    records: list[tuple[int, dict[str, Any]]],
    *,
    path: Path,
    state: dict[str, Any] | None = None,
    project: str | None = None,
) -> tuple[list[RawEventIn], dict[str, Any]]:
    meta = dict(state or {})
    session_id: str | None = meta.get("session_id")
    cwd: str | None = meta.get("cwd")
    parent_session: str | None = meta.get("parent_session_id")
    origin: str = meta.get("origin") or "user"
    turn_index = int(meta.get("turn_index") or 0)
    events: list[RawEventIn] = []

    for line_no, record in records:
        kind = record.get("type")
        if kind == "session":
            session_id = safe_id(record.get("id")) or session_id
            if isinstance(record.get("cwd"), str):
                cwd = record["cwd"]
            parent = record.get("parentSession")
            if isinstance(parent, dict):
                parent = parent.get("id") or parent.get("sessionId")
            parent_session = safe_id(parent) or parent_session
            origin = "subagent" if parent_session or record.get("delegationDepth", 0) else "user"
            continue
        if kind not in {"user/message", "assistant/message"}:
            continue
        data = record.get("data") or {}
        message = data if kind == "user/message" else data.get("message") or {}
        role = message.get("role")
        if role != kind.partition("/")[0]:
            continue
        src = message.get("source") or {}
        if role == "user" and (not isinstance(src, dict) or src.get("kind") != "user"):
            continue
        text = extract_text_blocks(message.get("content"), ("text",))
        cleaned, reflexive_filtered = sanitize_turn_text(role, text)
        if not cleaned:
            continue
        resolved_sid = session_id or path.stem
        mid = safe_id(message.get("id")) or f"line-{line_no}"
        events.append(
            make_chat_event(
                provider="deepseek-harness",
                session_id=resolved_sid,
                message_id=mid,
                role=role,
                text=cleaned,
                timestamp_ms=parse_timestamp_ms(record.get("time")),
                project=project,
                cwd=cwd,
                origin=origin,
                parent_session_id=parent_session,
                is_subagent=origin == "subagent",
                reflexive_filtered=reflexive_filtered,
                locator=f"deepseek://{resolved_sid}#{mid}",
                order=record.get("seq", line_no),
                turn_index=turn_index,
            )
        )
        turn_index += 1

    meta["session_id"] = session_id
    meta["cwd"] = cwd
    meta["parent_session_id"] = parent_session
    meta["origin"] = origin
    meta["turn_index"] = turn_index
    return events, meta


# ----------------------------------------------------------------------
# 6. Cursor & OpenCode Read-Only SQLite Readers (Incremental Cursors)
# ----------------------------------------------------------------------
_SQLITE_CHAT_PROGRESS: ContextVar[dict[str, Any] | None] = ContextVar(
    "_SQLITE_CHAT_PROGRESS", default=None
)


@contextmanager
def sqlite_chat_progress(previous: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Keep extended checkpoints scoped to one sync, preserving standalone parser APIs."""
    progress = dict(previous)
    token = _SQLITE_CHAT_PROGRESS.set(progress)
    try:
        yield progress
    finally:
        _SQLITE_CHAT_PROGRESS.reset(token)


def _cursor_workspace_map(workspaces_dir: Path | None) -> dict[str, set[str]]:
    links: dict[str, set[str]] = defaultdict(set)
    if not workspaces_dir or workspaces_dir.is_symlink() or not workspaces_dir.is_dir():
        return links
    for marker in sorted(workspaces_dir.glob("*/workspace.json")):
        db = marker.with_name("state.vscdb")
        if (
            marker.parent.is_symlink()
            or marker.is_symlink()
            or not db.is_file()
            or db.is_symlink()
        ):
            continue
        try:
            marker_bytes, _st = read_regular_bytes_bounded(marker, max_bytes=MAX_MARKER_FILE_BYTES)
            meta = json.loads(marker_bytes)
            uri = meta.get("folder") or meta.get("workspace")
            if not uri:
                continue
            with open_readonly_sqlite(db) as conn:
                row = conn.execute(
                    "SELECT value FROM ItemTable WHERE key='composer.composerData'"
                ).fetchone()
                if row and row[0]:
                    for entry in json.loads(row[0]).get("allComposers", []):
                        if isinstance(entry, dict) and entry.get("composerId"):
                            links[entry["composerId"]].add(uri)
        except (OSError, ValueError):
            continue
    return links


def parse_cursor_db(
    global_vscdb: Path,
    *,
    workspaces_dir: Path | None = None,
    seen_header_counts: dict[str, int] | None = None,
    project: str | None = None,
    conn: Any | None = None,
    check_cancel: Any | None = None,
) -> tuple[list[RawEventIn], dict[str, int]]:
    """Read new visible bubbles from Cursor `globalStorage/state.vscdb` safely read-only."""
    prior_counts = dict(seen_header_counts or {})
    next_counts: dict[str, int] = {}
    progress = _SQLITE_CHAT_PROGRESS.get()
    anchors = (progress or {}).get("anchors", {})
    next_anchors: dict[str, str] = {}
    tails = (progress or {}).get("tails", {})
    next_tails: dict[str, list[Any]] = {}
    pending = 0
    links = _cursor_workspace_map(workspaces_dir)
    events: list[RawEventIn] = []

    @contextmanager
    def _db_ctx():
        if conn is not None:
            yield conn
        else:
            with open_readonly_sqlite(global_vscdb) as opened:
                yield opened

    with _db_ctx() as db:
        if check_cancel is not None:
            check_cancel()
        composers = db.execute(
            """SELECT key, json_extract(value,'$.composerId') sid,
                      json_extract(value,'$.fullConversationHeadersOnly') headers,
                      json_extract(value,'$.workspacePath') workspace,
                      json_extract(value,'$.parentComposerId') parent
               FROM cursorDiskKV WHERE key GLOB 'composerData:*' ORDER BY key"""
        ).fetchall()

        bubbles_checked = 0
        for row in composers:
            if check_cancel is not None:
                check_cancel()
            sid = safe_id(row["sid"])
            if not sid or row["key"] != f"composerData:{sid}":
                continue
            headers = json.loads(row["headers"] or "[]")
            if not isinstance(headers, list):
                continue
            prev_len = prior_counts.get(sid, 0)
            ids = [h.get("bubbleId") if isinstance(h, dict) else None for h in headers]
            if prev_len > len(headers) or (progress is not None and prev_len and (
                hashlib.sha256(json.dumps(ids[:prev_len]).encode()).hexdigest() != anchors.get(sid)
            )):
                prev_len = 0
            committed = len(headers)

            workspace = row["workspace"]
            if not workspace and len(links[sid]) == 1:
                workspace = next(iter(links[sid]))

            # A streaming reply may have a nonempty body before the next
            # header arrives. Re-read the previous visible tail, not the
            # entire session, and suppress only identical revisions.
            tail = tails.get(sid)
            if tail and tail[1] < prev_len:
                prev_len = tail[1]
            for idx in range(prev_len, len(headers)):
                bubbles_checked += 1
                if check_cancel is not None and bubbles_checked % 32 == 0:
                    check_cancel()
                mid = safe_id(ids[idx])
                if not mid:
                    pending += 1
                    committed = min(committed, idx)
                    continue
                bubble = db.execute(
                    """SELECT json_extract(value,'$.bubbleId') id,
                              json_extract(value,'$.type') role,
                              json_extract(value,'$.text') text,
                              json_extract(value,'$.createdAt') ts,
                              json_extract(value,'$.parentBubbleId') parent,
                              json_extract(value,'$.skipRendering') hidden,
                              json_extract(value,'$.isNudge') nudge,
                              json_extract(value,'$.isSynthetic') synthetic,
                              json_type(value,'$.toolFormerData') tool_data,
                              json_extract(value,'$.capabilityType') capability_type
                       FROM cursorDiskKV WHERE key=?""",
                    (f"bubbleId:{sid}:{mid}",),
                ).fetchone()
                if bubble is None or bubble["id"] not in (None, mid):
                    pending += 1
                    committed = min(committed, idx)
                    continue
                role = {1: "user", 2: "assistant"}.get(bubble["role"])
                text = bubble["text"]
                if role and not any(bubble[k] for k in ("hidden", "nudge", "synthetic")):
                    if not isinstance(text, str) or not text.strip():
                        # Tool-call / capability bubbles and already-superseded empty assistant
                        # bubbles never receive display text — do not pin `committed` forever.
                        is_tool_bubble = (
                            bubble["tool_data"] not in (None, "null")
                            or bubble["capability_type"] is not None
                        )
                        is_superseded_empty_assistant = (
                            role == "assistant"
                            and isinstance(text, str)
                            and idx < len(headers) - 1
                        )
                        if is_tool_bubble or is_superseded_empty_assistant:
                            continue
                        pending += 1
                        committed = min(committed, idx)
                        continue
                    cleaned, reflexive_filtered = sanitize_turn_text(role, text)
                    if cleaned:
                        digest = hashlib.sha256(cleaned.encode()).hexdigest()
                        next_tails[sid] = [mid, idx, digest]
                        if next_tails[sid] == tail:
                            continue
                        events.append(
                            make_chat_event(
                                provider="cursor",
                                session_id=sid,
                                message_id=mid,
                                role=role,
                                text=cleaned,
                                timestamp_ms=parse_timestamp_ms(bubble["ts"]),
                                project=project,
                                cwd=workspace if isinstance(workspace, str) else None,
                                origin="subagent" if row["parent"] else "user",
                                parent_message_id=safe_id(bubble["parent"]),
                                parent_session_id=safe_id(row["parent"]),
                                is_subagent=bool(row["parent"]),
                                reflexive_filtered=reflexive_filtered,
                                locator=f"cursor://{sid}#{mid}",
                                order=idx,
                                turn_index=idx,
                            )
                        )
            next_counts[sid] = committed
            next_anchors[sid] = hashlib.sha256(json.dumps(ids[:committed]).encode()).hexdigest()
    if progress is not None:
        progress.update(anchors=next_anchors, tails=next_tails, pending_bodies=pending)
    return events, next_counts


def parse_opencode_db(
    db_path: Path,
    *,
    after_time_created: int = 0,
    project: str | None = None,
    conn: Any | None = None,
    check_cancel: Any | None = None,
) -> tuple[list[RawEventIn], int]:
    """Read visible turns. Collector checkpoints also track insert order and late parts."""
    events: list[RawEventIn] = []
    max_created = after_time_created
    progress = _SQLITE_CHAT_PROGRESS.get()

    @contextmanager
    def _db_ctx():
        if conn is not None:
            yield conn
        else:
            with open_readonly_sqlite(db_path) as opened:
                yield opened

    with _db_ctx() as db:
        if check_cancel is not None:
            check_cancel()
        # A timestamp alone cannot distinguish simultaneous inserts. Validate
        # the last row before resuming, including after replacement or VACUUM.
        rowid = int((progress or {}).get("rowid", 0))
        if progress is not None and rowid:
            anchor = db.execute("SELECT id FROM message WHERE rowid=?", (rowid,)).fetchone()
            if not anchor or anchor[0] != progress.get("anchor"):
                progress.clear()
                rowid = max_created = 0
        pending = (progress or {}).get("pending", {})
        next_pending: dict[str, int] = {}
        tails = (progress or {}).get("tails", {})
        next_tails: dict[str, list[Any]] = {}
        per_session_turn: dict[str, int] = defaultdict(int, (progress or {}).get("turns", {}))
        sessions = {
            row["id"]: (row["directory"] or row["project_id"], row["parent_id"])
            for row in db.execute(
                "SELECT id, project_id, directory, parent_id FROM session"
            ).fetchall()
        }
        predicate = "time_created > ?"
        args: tuple[Any, ...] = (after_time_created,)
        if progress is not None:
            predicate = "rowid > ? OR id IN (SELECT value FROM json_each(?))"
            # Later text parts can modify a message without touching its
            # original message row or advancing the creation watermark.
            revisit = set(pending) | {tail[0] for tail in tails.values()}
            args = (rowid, json.dumps(sorted(revisit)))
        msg_rows = db.execute(
            """SELECT rowid insertion, id, session_id, time_created,
                      json_extract(data,'$.role') role,
                      json_extract(data,'$.parentID') parent_id,
                      json_extract(data,'$.time.created') ts,
                      json_extract(data,'$.time.completed') completed_ts,
                      json_extract(data,'$.finish') finish_reason,
                      json_type(data,'$.summary') generated_summary
               FROM message WHERE """ + predicate + " ORDER BY time_created ASC, id ASC",
            args,
        ).fetchall()

        for row_idx, row in enumerate(msg_rows):
            if check_cancel is not None and row_idx % 32 == 0:
                check_cancel()
            if progress is not None and row["insertion"] > rowid:
                rowid = row["insertion"]
                progress.update(rowid=rowid, anchor=row["id"])
            created = int(row["time_created"] or 0)
            if created > max_created:
                max_created = created
            role = row["role"]
            if role not in ("user", "assistant") or row["generated_summary"] == "true":
                continue
            sid = safe_id(row["session_id"])
            mid = safe_id(row["id"])
            if not sid or not mid:
                continue
            tail = tails.get(sid)
            turn_idx = tail[1] if tail and tail[0] == mid else pending.get(mid)
            if turn_idx is None:
                turn_idx = per_session_turn[sid]
                per_session_turn[sid] = turn_idx + 1
            parts = db.execute(
                """SELECT json_extract(data,'$.text') FROM part
                   WHERE session_id=? AND message_id=?
                     AND json_extract(data,'$.type')='text'
                     AND NOT coalesce(json_extract(data,'$.synthetic'), 0)
                     AND NOT coalesce(json_extract(data,'$.ignored'), 0)
                   ORDER BY time_created, id""",
                (sid, mid),
            ).fetchall()
            text = "\n".join(v for (v,) in parts if isinstance(v, str)).strip()
            digest = hashlib.sha256(text.encode()).hexdigest()
            if sid not in next_tails or turn_idx > next_tails[sid][1]:
                next_tails[sid] = [mid, turn_idx, digest]
            if not text:
                # Non-text parts (`step-start`, `reasoning`, `tool`) commonly precede the final
                # `text` part on in-progress assistant turns. Keep tracking `mid` as pending
                # until it finishes without text (explicit `time.completed` or terminal `finish`).
                is_completed = row["completed_ts"] is not None or (
                    isinstance(row["finish_reason"], str)
                    and row["finish_reason"].strip() not in ("", "unknown")
                )
                if not is_completed or parts or not db.execute(
                    "SELECT 1 FROM part WHERE session_id=? AND message_id=? LIMIT 1", (sid, mid)
                ).fetchone():
                    next_pending[mid] = turn_idx
                continue
            if tail == [mid, turn_idx, digest]:
                continue
            cleaned, reflexive_filtered = sanitize_turn_text(role, text)
            if not cleaned:
                continue
            directory, parent_session = sessions.get(sid, (None, None))
            ts = row["ts"] if row["ts"] is not None else created
            events.append(
                make_chat_event(
                    provider="opencode",
                    session_id=sid,
                    message_id=mid,
                    role=role,
                    text=cleaned,
                    timestamp_ms=parse_timestamp_ms(ts),
                    project=project,
                    cwd=directory if isinstance(directory, str) else None,
                    origin="subagent" if parent_session else "user",
                    parent_message_id=safe_id(row["parent_id"]),
                    parent_session_id=safe_id(parent_session),
                    is_subagent=bool(parent_session),
                    reflexive_filtered=reflexive_filtered,
                    locator=f"opencode://{sid}#{mid}",
                    order=turn_idx if progress is not None else row_idx,
                    turn_index=turn_idx,
                )
            )
    if progress is not None:
        progress.update(
            turns=dict(per_session_turn), tails=next_tails,
            pending=next_pending, pending_bodies=len(next_pending),
        )
    return events, max_created


# ----------------------------------------------------------------------
# 7. Export Archive Parsers (ChatGPT, Claude Web, Gemini, Generic)
# ----------------------------------------------------------------------
def parse_chatgpt_export(data: Any, *, project: str | None = None) -> list[RawEventIn]:
    from .archive import parse_archive_data

    return parse_archive_data(data, project=project, source="chatgpt").events


def parse_claude_web_export(data: Any, *, project: str | None = None) -> list[RawEventIn]:
    from .archive import parse_archive_data

    return parse_archive_data(data, project=project, source="claude-web").events


def parse_gemini_export(
    data: Any,
    *,
    project: str | None = None,
    cwd: str | None = None,
) -> list[RawEventIn]:
    events: list[RawEventIn] = []
    sessions = data if isinstance(data, list) else [data]
    for sess in sessions:
        if not isinstance(sess, dict):
            continue
        sid = safe_id(sess.get("sessionId") or sess.get("id"))
        if not sid:
            continue
        turn_idx = 0
        handoff_turn = False
        for idx, m in enumerate(sess.get("messages") or []):
            if not isinstance(m, dict):
                continue
            role = {"user": "user", "gemini": "assistant", "model": "assistant"}.get(m.get("type") or m.get("role"))
            text = extract_text_blocks(m.get("content"), ("", "text"))
            if not role:
                continue
            if role == "user" and _is_private_prompt(text):
                handoff_turn = True
                continue
            cleaned, filtered = sanitize_turn_text(role, text)
            if role == "user" and cleaned:
                handoff_turn = False
            if cleaned and not handoff_turn:
                mid = safe_id(m.get("id")) or f"msg-{idx}"
                ev = make_chat_event(
                    provider="gemini",
                    session_id=sid,
                    message_id=mid,
                    role=role,
                    text=cleaned,
                    timestamp_ms=parse_timestamp_ms(m.get("timestamp")),
                    project=project,
                    cwd=cwd,
                    origin="user",
                    reflexive_filtered=filtered,
                    locator=f"gemini://{sid}#{mid}",
                    order=idx,
                    turn_index=turn_idx,
                )
                model_name = m.get("model")
                if isinstance(model_name, str) and model_name.strip():
                    ev.context["model"] = model_name.strip()
                events.append(ev)
                turn_idx += 1
    return events


def parse_gemini_session_file(
    path: Path,
    *,
    cwd: str | None = None,
    project: str | None = None,
    seen_source_ids: set[str] | list[str] | None = None,
    max_bytes: int | None = None,
) -> tuple[list[RawEventIn], list[str]]:
    """Parse a local Gemini CLI `chats/session-*.json` file with optional `.project_root` & incremental ID filter."""
    cap = max(1, int(MAX_JSON_OR_JSONL_BYTES if max_bytes is None else max_bytes))
    raw_bytes, _st = read_regular_bytes_bounded(path, max_bytes=cap)
    raw = json.loads(raw_bytes.decode("utf-8"))
    resolved_cwd = cwd
    if not resolved_cwd:
        proj_root_marker = path.parent.parent / ".project_root"
        try:
            marker_bytes, _marker_st = read_regular_bytes_bounded(
                proj_root_marker, max_bytes=MAX_MARKER_FILE_BYTES
            )
            first_line = next(
                (
                    ln.strip()
                    for ln in marker_bytes.decode("utf-8").splitlines()
                    if ln.strip()
                ),
                "",
            )
            if first_line:
                resolved_cwd = first_line
        except (OSError, ValueError, UnicodeDecodeError):
            pass
    all_events = parse_gemini_export(raw, project=project, cwd=resolved_cwd)
    all_source_ids = [ev.provenance.source_id for ev in all_events]
    if not seen_source_ids:
        return all_events, all_source_ids
    seen = set(seen_source_ids)
    new_events = [ev for ev in all_events if ev.provenance.source_id not in seen]
    return new_events, all_source_ids


def _load_json_or_jsonl(path: Path, *, max_bytes: int | None = None) -> Any:
    """Load either a JSON document or a JSONL stream with O_NOFOLLOW, S_ISREG, and bounded zstd decompression."""
    cap = max(1, int(MAX_JSON_OR_JSONL_BYTES if max_bytes is None else max_bytes))
    st = _assert_regular_non_symlink(path)
    if path.suffix not in {".zst", ".zstd"} and st.st_size > cap:
        raise ValueError(f"Input exceeds maximum allowed size ({cap} bytes): {path.name}")
    with open_maybe_zstd(path) as fh:
        raw_bytes = _read_stream_bounded(fh, max_bytes=cap, label=path.name)
    text = raw_bytes.decode("utf-8") if isinstance(raw_bytes, (bytes, bytearray)) else str(raw_bytes)
    stripped = text.strip()
    if not stripped:
        return []
    try:
        return json.loads(stripped)
    except ValueError:
        items: list[Any] = []
        for line in stripped.splitlines():
            s = line.strip()
            if not s:
                continue
            items.append(json.loads(s))
        return items


def _is_atif_payload(data: Any) -> bool:
    sample = data[0] if isinstance(data, list) and data else data
    if not isinstance(sample, dict):
        return False
    sv = sample.get("schema_version")
    return (
        isinstance(sv, str)
        and sv.upper().startswith("ATIF-V1")
        and isinstance(sample.get("steps"), list)
    )


_ACP_DIRECT_EVENT_TYPES = frozenset(
    {
        "user_message",
        "agent_message",
        "agent_thought",
        "user_message_chunk",
        "agent_message_chunk",
        "agent_thought_chunk",
        "tool_call_update",
    }
)


def _is_opencode_json_payload(data: Any) -> bool:
    sample = data[0] if isinstance(data, list) and data else data
    if not isinstance(sample, dict):
        return False
    info = sample.get("info")
    msgs = sample.get("messages")
    if not isinstance(info, dict) or not isinstance(msgs, list):
        return False
    has_sid = bool(safe_id(info.get("id") or info.get("sessionID")))
    if not msgs:
        return has_sid
    first = msgs[0]
    if not isinstance(first, dict):
        return False
    if isinstance(first.get("parts"), list) and isinstance(first.get("info"), dict):
        return True
    return has_sid and ("parts" in first or isinstance(first.get("info"), dict))


def _is_acp_item(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    if "sessionUpdate" in item or item.get("method") == "session/update":
        return True
    nested_upd = item.get("update")
    if isinstance(nested_upd, dict) and (
        "sessionUpdate" in nested_upd
        or str(nested_upd.get("type") or "").strip() in _ACP_DIRECT_EVENT_TYPES
    ):
        return True
    item_type = str(item.get("type") or "").strip()
    if item_type in _ACP_DIRECT_EVENT_TYPES:
        return True
    return item_type == "tool_call" and any(
        k in item
        for k in ("toolCallId", "tool_call_id", "rawInput", "rawOutput", "status", "kind", "title")
    )


def _is_acp_payload(data: Any) -> bool:
    if isinstance(data, dict):
        if str(data.get("protocol") or "").strip().lower() == "acp":
            return True
        if _is_acp_item(data):
            return True
        items = data.get("updates") if isinstance(data.get("updates"), list) else data.get("events")
        if isinstance(items, list) and items:
            return any(_is_acp_item(x) for x in items[:10])
        return False
    if isinstance(data, list) and data:
        return any(_is_acp_item(x) for x in data[:10])
    return False


def parse_atif_trajectory(data: Any, *, project: str | None = None) -> list[RawEventIn]:
    """Parse Harbor ATIF (`ATIF-v1.x`) agent trajectory JSON into `RawEventIn` records."""
    docs = data if isinstance(data, list) else [data]
    events: list[RawEventIn] = []

    for doc in docs:
        if not isinstance(doc, dict):
            continue
        schema_version = str(doc.get("schema_version") or "").strip()
        if not schema_version.upper().startswith("ATIF-V1"):
            continue
        sid = safe_id(doc.get("session_id"))
        if not sid:
            continue

        agent = doc.get("agent") if isinstance(doc.get("agent"), dict) else {}
        extra = doc.get("extra") if isinstance(doc.get("extra"), dict) else {}
        provider = _slugify_provider(agent.get("name"), default="atif")
        agent_model = str(agent.get("model_name") or "").strip() or None
        agent_version = str(agent.get("version") or "").strip() or None
        cwd_raw = doc.get("cwd") or extra.get("cwd")
        cwd = cwd_raw if isinstance(cwd_raw, str) and cwd_raw.strip() else None
        resolved_project = (
            project
            or (doc.get("project") if isinstance(doc.get("project"), str) else None)
            or (extra.get("project") if isinstance(extra.get("project"), str) else None)
        )
        parent_session_id = safe_id(doc.get("parent_session_id") or extra.get("parent_session_id"))
        is_subagent = bool(parent_session_id or doc.get("is_subagent") or extra.get("is_subagent"))

        tool_names_by_id: dict[str, str] = {}
        last_ts_ms: int | None = None
        turn_idx = 0

        for step_idx, step in enumerate(doc.get("steps") or []):
            if not isinstance(step, dict):
                continue
            src = str(step.get("source") or "").strip().lower()
            if src == "system":
                continue
            role = {
                "user": "user",
                "human": "user",
                "agent": "assistant",
                "assistant": "assistant",
                "model": "assistant",
                "tool": "tool",
            }.get(src)
            if not role:
                continue

            step_id = step.get("step_id")
            step_key = str(step_id) if step_id is not None else str(step_idx + 1)
            step_mid = f"step-{step_key}"

            rec_ts = parse_timestamp_ms(step.get("timestamp"))
            if rec_ts is not None:
                last_ts_ms = rec_ts
            step_ts = rec_ts if rec_ts is not None else last_ts_ms
            step_model = str(step.get("model_name") or "").strip() or agent_model

            raw_msg = extract_text_blocks(step.get("message"), ("text", ""))
            cleaned_msg, reflexive_filtered = (
                sanitize_turn_text(role, raw_msg) if raw_msg else ("", False)
            )

            call_summaries: list[str] = []
            call_tool_names: list[str] = []
            for tc in step.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn_name = str(tc.get("function_name") or tc.get("name") or "").strip()
                cid = safe_id(tc.get("tool_call_id") or tc.get("id"))
                raw_args = tc.get("arguments") if "arguments" in tc else tc.get("input")
                if cid and fn_name:
                    tool_names_by_id[cid] = fn_name
                summary = _format_tool_call_summary(fn_name or "tool", raw_args)
                if summary:
                    call_summaries.append(summary)
                    if fn_name and fn_name not in call_tool_names:
                        call_tool_names.append(fn_name)

            parts: list[str] = []
            if cleaned_msg:
                parts.append(cleaned_msg)
            if call_summaries:
                parts.extend(call_summaries)
            step_text = "\n\n".join(parts).strip()

            emitted_step_mid: str | None = None
            if step_text:
                ev_hints: list[str] | None = (
                    (extract_signal_hints(role, cleaned_msg) if cleaned_msg else [])
                    if call_summaries
                    else None
                )
                ev = make_chat_event(
                    provider=provider,
                    session_id=sid,
                    message_id=step_mid,
                    role=role,
                    text=step_text,
                    timestamp_ms=step_ts,
                    project=resolved_project,
                    cwd=cwd,
                    origin="subagent" if is_subagent else ("tool" if role == "tool" else "user"),
                    parent_session_id=parent_session_id,
                    is_subagent=is_subagent,
                    reflexive_filtered=reflexive_filtered,
                    signal_hints=ev_hints,
                    locator=f"atif://{sid}#{step_mid}",
                    order=step_idx,
                    turn_index=turn_idx,
                )
                ev.context["trajectory_format"] = "atif"
                ev.context["schema_version"] = schema_version
                if step_id is not None:
                    ev.context["step_id"] = step_id
                if step_model:
                    ev.context["model"] = step_model
                if agent_version:
                    ev.context["agent_version"] = agent_version
                if call_summaries:
                    ev.context.update(_tool_time(rec_ts, step_ts))
                    ev.context["has_tool_calls"] = True
                    if not cleaned_msg:
                        ev.context["curation_tier"] = "tool_trace"
                if call_tool_names:
                    ev.context["tool_names"] = call_tool_names
                events.append(ev)
                emitted_step_mid = step_mid
                turn_idx += 1

            obs = step.get("observation")
            obs_results: list[Any] = []
            if isinstance(obs, dict):
                raw_res = obs.get("results")
                if isinstance(raw_res, list):
                    obs_results = raw_res
                elif obs.get("content") is not None:
                    obs_results = [obs]
            elif isinstance(obs, list):
                obs_results = obs
            elif isinstance(obs, str) and obs.strip():
                obs_results = [{"content": obs}]

            for obs_idx, res in enumerate(obs_results):
                if isinstance(res, dict):
                    src_cid = safe_id(res.get("source_call_id") or res.get("tool_call_id"))
                    tname = (
                        (tool_names_by_id.get(src_cid) if src_cid else None)
                        or safe_id(res.get("tool_name") or res.get("function_name"))
                    )
                    raw_exit = res.get("exit_code")
                    exit_code = (
                        raw_exit
                        if isinstance(raw_exit, int) and not isinstance(raw_exit, bool)
                        else None
                    )
                    res_summary, res_filtered = _format_tool_result_summary(
                        res.get("content"),
                        tool_name=tname,
                        is_error=bool(res.get("is_error")),
                        exit_code=exit_code,
                    )
                else:
                    src_cid = None
                    tname = None
                    res_summary, res_filtered = _format_tool_result_summary(res)

                if not res_summary:
                    continue
                obs_mid = f"{step_mid}-obs-{obs_idx}"
                obs_ev = make_chat_event(
                    provider=provider,
                    session_id=sid,
                    message_id=obs_mid,
                    role="tool",
                    text=res_summary,
                    timestamp_ms=step_ts,
                    project=resolved_project,
                    cwd=cwd,
                    origin="subagent" if is_subagent else "tool",
                    parent_message_id=emitted_step_mid,
                    parent_session_id=parent_session_id,
                    is_subagent=is_subagent,
                    reflexive_filtered=res_filtered,
                    signal_hints=[],
                    locator=f"atif://{sid}#{obs_mid}",
                    order=step_idx,
                    turn_index=turn_idx,
                )
                obs_ev.context["trajectory_format"] = "atif"
                obs_ev.context["schema_version"] = schema_version
                obs_ev.context["has_tool_results"] = True
                obs_ev.context["curation_tier"] = "tool_trace"
                obs_ev.context.update(_tool_time(rec_ts, step_ts))
                if step_id is not None:
                    obs_ev.context["step_id"] = step_id
                if src_cid:
                    obs_ev.context["call_id"] = src_cid
                if tname:
                    obs_ev.context["tool_name"] = tname
                    obs_ev.context["tool_names"] = [tname]
                if step_model:
                    obs_ev.context["model"] = step_model
                events.append(obs_ev)
                turn_idx += 1

    return events


def parse_opencode_json_export(data: Any, *, project: str | None = None) -> list[RawEventIn]:
    """Parse OpenCode JSON export (`opencode export`) including text & tool parts."""
    sessions = data if isinstance(data, list) else [data]
    events: list[RawEventIn] = []

    for sess in sessions:
        if not isinstance(sess, dict):
            continue
        info = sess.get("info") if isinstance(sess.get("info"), dict) else {}
        raw_messages = sess.get("messages") if isinstance(sess.get("messages"), list) else []
        sid = safe_id(
            info.get("id")
            or info.get("sessionID")
            or sess.get("session_id")
            or sess.get("id")
        )
        if not sid:
            for m in raw_messages:
                if not isinstance(m, dict):
                    continue
                mi = m.get("info") if isinstance(m.get("info"), dict) else m
                sid = safe_id(mi.get("sessionID") or mi.get("session_id"))
                if sid:
                    break
        if not sid and raw_messages:
            digest = hashlib.sha256(
                json.dumps(sess, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
            ).hexdigest()[:12]
            sid = f"opencode-{digest}"
        if not sid:
            continue
        info_path = info.get("path") if isinstance(info.get("path"), dict) else {}
        cwd_raw = info.get("directory") or info_path.get("cwd") or info_path.get("root") or sess.get("cwd")
        cwd = cwd_raw.strip() if isinstance(cwd_raw, str) and cwd_raw.strip() else None
        if not cwd:
            for m in raw_messages:
                if not isinstance(m, dict):
                    continue
                mi = m.get("info") if isinstance(m.get("info"), dict) else m
                mp = mi.get("path") if isinstance(mi.get("path"), dict) else {}
                cand_cwd = mp.get("cwd") or mp.get("root") or mi.get("cwd")
                if isinstance(cand_cwd, str) and cand_cwd.strip():
                    cwd = cand_cwd.strip()
                    break
        parent_session = safe_id(info.get("parentID") or info.get("parent_id"))
        is_subagent = bool(parent_session)
        info_time = info.get("time") if isinstance(info.get("time"), dict) else {}
        last_ts_ms = parse_timestamp_ms(info_time.get("created") or info.get("created_at"))
        turn_idx = 0

        for m_idx, msg in enumerate(raw_messages):
            if not isinstance(msg, dict):
                continue
            m_info = msg.get("info") if isinstance(msg.get("info"), dict) else msg
            role = m_info.get("role")
            if role not in ("user", "assistant"):
                continue
            if isinstance(m_info.get("summary"), bool) and m_info.get("summary"):
                continue
            mid = safe_id(m_info.get("id")) or f"msg-{m_idx}"
            m_time = m_info.get("time") if isinstance(m_info.get("time"), dict) else {}
            rec_ts = parse_timestamp_ms(
                m_time.get("created")
                if m_time.get("created") is not None
                else (
                    m_time.get("completed")
                    if m_time.get("completed") is not None
                    else m_info.get("timestamp")
                )
            )
            if rec_ts is not None:
                last_ts_ms = rec_ts
            msg_ts = rec_ts if rec_ts is not None else last_ts_ms
            m_path = m_info.get("path") if isinstance(m_info.get("path"), dict) else {}
            m_cwd_raw = m_path.get("cwd") or m_path.get("root") or m_info.get("cwd")
            msg_cwd = (
                m_cwd_raw.strip()
                if isinstance(m_cwd_raw, str) and m_cwd_raw.strip()
                else cwd
            )
            if msg_cwd and not cwd:
                cwd = msg_cwd
            model_id = str(m_info.get("modelID") or m_info.get("model") or "").strip() or None
            parent_mid = safe_id(m_info.get("parentID") or m_info.get("parent_id"))

            text_parts: list[str] = []
            call_summaries: list[str] = []
            call_tool_names: list[str] = []
            tool_results: list[tuple[int, str, str | None, str | None, bool]] = []

            raw_parts = msg.get("parts") if isinstance(msg.get("parts"), list) else []
            if not raw_parts and isinstance(msg.get("text"), str):
                text_parts.append(msg["text"])

            for p_idx, part in enumerate(raw_parts):
                if not isinstance(part, dict):
                    continue
                if part.get("synthetic") or part.get("ignored"):
                    continue
                ptype = str(part.get("type") or "").strip().lower()
                if ptype == "text":
                    t = part.get("text")
                    if isinstance(t, str) and t.strip():
                        text_parts.append(t)
                elif ptype in ("tool", "tool-invocation", "tool_use"):
                    inv = (
                        part.get("toolInvocation")
                        if isinstance(part.get("toolInvocation"), dict)
                        else part
                    )
                    state = inv.get("state") if isinstance(inv.get("state"), dict) else {}
                    tname = str(
                        inv.get("tool") or inv.get("toolName") or inv.get("name") or ""
                    ).strip()
                    cid = safe_id(inv.get("callID") or inv.get("toolCallId") or inv.get("id"))
                    raw_in = (
                        state.get("input")
                        if "input" in state
                        else (
                            inv.get("input")
                            if "input" in inv
                            else inv.get("args")
                        )
                    )
                    csum = _format_tool_call_summary(tname or "tool", raw_in)
                    if csum:
                        call_summaries.append(csum)
                        if tname and tname not in call_tool_names:
                            call_tool_names.append(tname)

                    status = str(state.get("status") or inv.get("state") or "").strip().lower()
                    meta = state.get("metadata") if isinstance(state.get("metadata"), dict) else {}
                    raw_exit = (
                        meta.get("exit_code")
                        if meta.get("exit_code") is not None
                        else meta.get("exit")
                    )
                    exit_code = (
                        raw_exit
                        if isinstance(raw_exit, int) and not isinstance(raw_exit, bool)
                        else None
                    )
                    is_err = (
                        status in ("error", "failed")
                        or bool(state.get("error"))
                        or (exit_code is not None and exit_code != 0)
                    )
                    raw_out = (
                        state.get("error")
                        if status in ("error", "failed") and state.get("error") is not None
                        else (
                            state.get("output")
                            if "output" in state
                            else (
                                inv.get("result")
                                if "result" in inv
                                else inv.get("output")
                            )
                        )
                    )
                    if raw_out is not None or is_err:
                        rsum, rfilt = _format_tool_result_summary(
                            raw_out,
                            tool_name=tname or None,
                            is_error=is_err,
                            exit_code=exit_code,
                        )
                        if rsum:
                            tool_results.append((p_idx, rsum, tname or None, cid, rfilt))

            raw_text = "\n".join(text_parts).strip()
            cleaned_text, reflexive_filtered = (
                sanitize_turn_text(role, raw_text) if raw_text else ("", False)
            )
            combined_parts: list[str] = []
            if cleaned_text:
                combined_parts.append(cleaned_text)
            if call_summaries:
                combined_parts.extend(call_summaries)
            final_text = "\n\n".join(combined_parts).strip()

            emitted_mid: str | None = None
            if final_text:
                ev_hints: list[str] | None = (
                    (extract_signal_hints(role, cleaned_text) if cleaned_text else [])
                    if call_summaries
                    else None
                )
                ev = make_chat_event(
                    provider="opencode",
                    session_id=sid,
                    message_id=mid,
                    role=role,
                    text=final_text,
                    timestamp_ms=msg_ts,
                    project=project,
                    cwd=msg_cwd,
                    origin="subagent" if is_subagent else "user",
                    parent_message_id=parent_mid,
                    parent_session_id=parent_session,
                    is_subagent=is_subagent,
                    reflexive_filtered=reflexive_filtered,
                    signal_hints=ev_hints,
                    locator=f"opencode://{sid}#{mid}",
                    order=m_idx,
                    turn_index=turn_idx,
                )
                ev.context["trajectory_format"] = "opencode-json"
                if model_id:
                    ev.context["model"] = model_id
                if call_summaries:
                    ev.context.update(_tool_time(rec_ts, msg_ts))
                    ev.context["has_tool_calls"] = True
                    if not cleaned_text:
                        ev.context["curation_tier"] = "tool_trace"
                if call_tool_names:
                    ev.context["tool_names"] = call_tool_names
                events.append(ev)
                emitted_mid = mid
                turn_idx += 1

            for p_idx, rsum, tname, cid, rfilt in tool_results:
                res_mid = f"{mid}-tool-{p_idx}"
                res_ev = make_chat_event(
                    provider="opencode",
                    session_id=sid,
                    message_id=res_mid,
                    role="tool",
                    text=rsum,
                    timestamp_ms=msg_ts,
                    project=project,
                    cwd=msg_cwd,
                    origin="subagent" if is_subagent else "tool",
                    parent_message_id=emitted_mid or parent_mid,
                    parent_session_id=parent_session,
                    is_subagent=is_subagent,
                    reflexive_filtered=rfilt,
                    signal_hints=[],
                    locator=f"opencode://{sid}#{res_mid}",
                    order=m_idx,
                    turn_index=turn_idx,
                )
                res_ev.context["trajectory_format"] = "opencode-json"
                res_ev.context["has_tool_results"] = True
                res_ev.context["curation_tier"] = "tool_trace"
                res_ev.context.update(_tool_time(rec_ts, msg_ts))
                if cid:
                    res_ev.context["call_id"] = cid
                if tname:
                    res_ev.context["tool_name"] = tname
                    res_ev.context["tool_names"] = [tname]
                if model_id:
                    res_ev.context["model"] = model_id
                events.append(res_ev)
                turn_idx += 1

    return events


def _extract_acp_content_text(content: Any) -> str:
    """Extract readable text from ACP message or tool_call content blocks."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        ctype = str(content.get("type") or "").strip().lower()
        if ctype == "diff":
            path = str(content.get("path") or "").strip()
            new_text = str(content.get("newText") or content.get("new_text") or "").strip()
            return f"diff {path}: {new_text}" if path else new_text
        if "content" in content and isinstance(content.get("content"), (dict, list, str)):
            nested = _extract_acp_content_text(content.get("content"))
            if nested or not isinstance(content.get("text"), str):
                return nested
        if isinstance(content.get("text"), str):
            return content["text"]
        return _flatten_tool_value_text(content)
    if isinstance(content, list):
        parts = [_extract_acp_content_text(item) for item in content]
        return "\n".join(p for p in parts if p)
    return str(content)


def parse_acp_transcript(data: Any, *, project: str | None = None) -> list[RawEventIn]:
    """Parse Agent Client Protocol (ACP) `session/update` JSON or JSONL transcripts."""
    default_sid: str | None = None
    cwd: str | None = None
    resolved_project = project
    provider = "acp"
    raw_items: list[Any]

    if isinstance(data, dict):
        default_sid = safe_id(data.get("sessionId") or data.get("session_id"))
        cwd_raw = data.get("cwd")
        cwd = cwd_raw if isinstance(cwd_raw, str) and cwd_raw.strip() else None
        if not resolved_project and isinstance(data.get("project"), str):
            resolved_project = data["project"]
        raw_agent = data.get("provider") or (
            data["agent"].get("name")
            if isinstance(data.get("agent"), dict)
            else data.get("agent")
        )
        provider = _slugify_provider(raw_agent, default="acp")
        if isinstance(data.get("updates"), list):
            raw_items = data["updates"]
        elif isinstance(data.get("events"), list):
            raw_items = data["events"]
        else:
            raw_items = [data]
    elif isinstance(data, list):
        raw_items = data
        for it in raw_items:
            if not isinstance(it, dict):
                continue
            cand_cwd = it.get("cwd") or (
                it["update"].get("cwd") if isinstance(it.get("update"), dict) else None
            )
            if isinstance(cand_cwd, str) and cand_cwd.strip():
                cwd = cand_cwd.strip()
                break
    else:
        return []

    events: list[RawEventIn] = []
    tool_names_by_id: dict[str, str] = {}
    last_ts_ms: int | None = None
    turn_idx = 0

    buf_sid: str | None = None
    buf_role: str | None = None
    buf_chunks: list[str] = []
    buf_ts: int | None = None
    buf_order: int = 0

    def _flush_buffer() -> None:
        nonlocal buf_sid, buf_role, buf_chunks, buf_ts, turn_idx
        if not buf_role or not buf_chunks:
            buf_sid = None
            buf_role = None
            buf_chunks = []
            buf_ts = None
            return
        raw_text = "".join(buf_chunks)
        cleaned, filtered = sanitize_turn_text(buf_role, raw_text)
        sid = buf_sid or default_sid or "acp-session"
        if cleaned:
            mid = f"acp-{buf_order}-{turn_idx}"
            ev = make_chat_event(
                provider=provider,
                session_id=sid,
                message_id=mid,
                role=buf_role,
                text=cleaned,
                timestamp_ms=buf_ts,
                project=resolved_project,
                cwd=cwd,
                origin="user",
                reflexive_filtered=filtered,
                locator=f"acp://{sid}#{mid}",
                order=buf_order,
                turn_index=turn_idx,
            )
            ev.context["trajectory_format"] = "acp"
            events.append(ev)
            turn_idx += 1
        buf_sid = None
        buf_role = None
        buf_chunks = []
        buf_ts = None

    for idx, item in enumerate(raw_items):
        if not isinstance(item, dict):
            continue
        if item.get("method") == "session/update" and isinstance(item.get("params"), dict):
            params = item["params"]
            sid = safe_id(params.get("sessionId") or params.get("session_id")) or default_sid
            upd = params.get("update") if isinstance(params.get("update"), dict) else params
            rec_ts = parse_timestamp_ms(
                item.get("timestamp") or params.get("timestamp") or upd.get("timestamp")
            )
        else:
            sid = safe_id(item.get("sessionId") or item.get("session_id")) or default_sid
            upd = item.get("update") if isinstance(item.get("update"), dict) else item
            rec_ts = parse_timestamp_ms(item.get("timestamp") or upd.get("timestamp"))

        if sid and not default_sid:
            default_sid = sid
        item_cwd_raw = item.get("cwd") or upd.get("cwd")
        if isinstance(item_cwd_raw, str) and item_cwd_raw.strip():
            cwd = item_cwd_raw.strip()
        if rec_ts is not None:
            last_ts_ms = rec_ts
        ev_ts = rec_ts if rec_ts is not None else last_ts_ms

        kind = str(upd.get("sessionUpdate") or upd.get("type") or "").strip()
        if kind in ("user_message_chunk", "agent_message_chunk"):
            role = "user" if kind == "user_message_chunk" else "assistant"
            chunk = (
                _extract_acp_content_text(upd.get("content"))
                if "content" in upd
                else str(upd.get("text") or "")
            )
            if not chunk:
                continue
            if buf_role != role or (buf_sid and sid and buf_sid != sid):
                _flush_buffer()
                buf_sid = sid
                buf_role = role
                buf_ts = ev_ts
                buf_order = idx
            elif buf_ts is None and ev_ts is not None:
                buf_ts = ev_ts
            buf_chunks.append(chunk)
        elif kind in ("user_message", "agent_message"):
            _flush_buffer()
            role = "user" if kind == "user_message" else "assistant"
            raw_text = (
                _extract_acp_content_text(upd.get("content"))
                if "content" in upd
                else str(upd.get("text") or "")
            )
            cleaned, filtered = sanitize_turn_text(role, raw_text)
            if not cleaned:
                continue
            resolved_sid = sid or default_sid or "acp-session"
            mid = safe_id(upd.get("id")) or f"acp-{idx}-{turn_idx}"
            ev = make_chat_event(
                provider=provider,
                session_id=resolved_sid,
                message_id=mid,
                role=role,
                text=cleaned,
                timestamp_ms=ev_ts,
                project=resolved_project,
                cwd=cwd,
                origin="user",
                reflexive_filtered=filtered,
                locator=f"acp://{resolved_sid}#{mid}",
                order=idx,
                turn_index=turn_idx,
            )
            ev.context["trajectory_format"] = "acp"
            events.append(ev)
            turn_idx += 1
        elif kind == "tool_call":
            _flush_buffer()
            resolved_sid = sid or default_sid or "acp-session"
            call_id = safe_id(upd.get("toolCallId") or upd.get("tool_call_id") or upd.get("id"))
            title = str(upd.get("title") or upd.get("name") or upd.get("kind") or "tool").strip()
            if call_id and title:
                tool_names_by_id[call_id] = title
            raw_in = (
                upd.get("rawInput")
                if "rawInput" in upd
                else (upd.get("raw_input") if "raw_input" in upd else upd.get("arguments"))
            )
            call_summary = _format_tool_call_summary(title, raw_in)
            call_mid = f"acp-call-{call_id}" if call_id else f"acp-call-{idx}"
            if call_summary:
                ev = make_chat_event(
                    provider=provider,
                    session_id=resolved_sid,
                    message_id=call_mid,
                    role="assistant",
                    text=call_summary,
                    timestamp_ms=ev_ts,
                    project=resolved_project,
                    cwd=cwd,
                    origin="user",
                    signal_hints=[],
                    locator=f"acp://{resolved_sid}#{call_mid}",
                    order=idx,
                    turn_index=turn_idx,
                )
                ev.context["trajectory_format"] = "acp"
                ev.context["has_tool_calls"] = True
                ev.context["curation_tier"] = "tool_trace"
                ev.context.update(_tool_time(rec_ts, ev_ts))
                ev.context["tool_name"] = title
                ev.context["tool_names"] = [title]
                if call_id:
                    ev.context["call_id"] = call_id
                events.append(ev)
                turn_idx += 1

            status = str(upd.get("status") or "").strip().lower()
            is_err = status in ("failed", "error") or bool(upd.get("is_error"))
            has_output = (
                upd.get("rawOutput") is not None
                or upd.get("raw_output") is not None
                or upd.get("content") is not None
            )
            if (status in ("completed", "failed", "error") and (has_output or is_err)) or (
                is_err and not status
            ):
                raw_out = (
                    upd.get("rawOutput")
                    if upd.get("rawOutput") is not None
                    else (
                        upd.get("raw_output")
                        if upd.get("raw_output") is not None
                        else _extract_acp_content_text(upd.get("content"))
                    )
                )
                res_summary, res_filtered = _format_tool_result_summary(
                    raw_out,
                    tool_name=title,
                    is_error=is_err,
                )
                if res_summary:
                    res_mid = f"acp-out-{call_id}" if call_id else f"acp-out-{idx}"
                    res_ev = make_chat_event(
                        provider=provider,
                        session_id=resolved_sid,
                        message_id=res_mid,
                        role="tool",
                        text=res_summary,
                        timestamp_ms=ev_ts,
                        project=resolved_project,
                        cwd=cwd,
                        origin="tool",
                        parent_message_id=call_mid,
                        reflexive_filtered=res_filtered,
                        signal_hints=[],
                        locator=f"acp://{resolved_sid}#{res_mid}",
                        order=idx,
                        turn_index=turn_idx,
                    )
                    res_ev.context["trajectory_format"] = "acp"
                    res_ev.context["has_tool_results"] = True
                    res_ev.context["curation_tier"] = "tool_trace"
                    res_ev.context.update(_tool_time(rec_ts, ev_ts))
                    res_ev.context["tool_name"] = title
                    res_ev.context["tool_names"] = [title]
                    if call_id:
                        res_ev.context["call_id"] = call_id
                    events.append(res_ev)
                    turn_idx += 1
        elif kind == "tool_call_update":
            _flush_buffer()
            resolved_sid = sid or default_sid or "acp-session"
            call_id = safe_id(upd.get("toolCallId") or upd.get("tool_call_id") or upd.get("id"))
            title = (
                (tool_names_by_id.get(call_id) if call_id else None)
                or safe_id(upd.get("title") or upd.get("name"))
            )
            status = str(upd.get("status") or "").strip().lower()
            has_output = (
                upd.get("rawOutput") is not None
                or upd.get("raw_output") is not None
                or upd.get("content") is not None
            )
            is_err = status in ("failed", "error") or bool(upd.get("is_error"))
            if not has_output and not is_err:
                continue
            raw_out = (
                upd.get("rawOutput")
                if upd.get("rawOutput") is not None
                else (
                    upd.get("raw_output")
                    if upd.get("raw_output") is not None
                    else _extract_acp_content_text(upd.get("content"))
                )
            )
            res_summary, res_filtered = _format_tool_result_summary(
                raw_out,
                tool_name=title,
                is_error=is_err,
            )
            if not res_summary:
                continue
            res_mid = f"acp-out-{call_id}-{idx}" if call_id else f"acp-out-{idx}"
            res_ev = make_chat_event(
                provider=provider,
                session_id=resolved_sid,
                message_id=res_mid,
                role="tool",
                text=res_summary,
                timestamp_ms=ev_ts,
                project=resolved_project,
                cwd=cwd,
                origin="tool",
                parent_message_id=f"acp-call-{call_id}" if call_id else None,
                reflexive_filtered=res_filtered,
                signal_hints=[],
                locator=f"acp://{resolved_sid}#{res_mid}",
                order=idx,
                turn_index=turn_idx,
            )
            res_ev.context["trajectory_format"] = "acp"
            res_ev.context["has_tool_results"] = True
            res_ev.context["curation_tier"] = "tool_trace"
            res_ev.context.update(_tool_time(rec_ts, ev_ts))
            if title:
                res_ev.context["tool_name"] = title
                res_ev.context["tool_names"] = [title]
            if call_id:
                res_ev.context["call_id"] = call_id
            events.append(res_ev)
            turn_idx += 1

    _flush_buffer()
    return events


def parse_generic_transcript(data: Any, *, project: str | None = None) -> list[RawEventIn]:
    """Parse generic transcript JSON with auto-sniffing for ATIF v1.x, OpenCode JSON, and ACP."""
    if _is_atif_payload(data):
        return parse_atif_trajectory(data, project=project)
    if _is_opencode_json_payload(data):
        return parse_opencode_json_export(data, project=project)
    if _is_acp_payload(data):
        return parse_acp_transcript(data, project=project)
    if not isinstance(data, dict):
        raise ValueError("Expected transcript object or recognized trajectory format (ATIF/OpenCode/ACP).")

    provider = data.get("provider", "transcript")
    if not isinstance(provider, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,48}", provider):
        raise ValueError("Expected short provider key.")
    sid = safe_id(data.get("session_id"))
    if not sid:
        raise ValueError("Missing session_id.")
    origin = str(data.get("origin") or "user")
    parent_session_id = safe_id(data.get("parent_session_id"))
    is_subagent = bool(data.get("is_subagent")) or origin == "subagent" or bool(parent_session_id)
    events: list[RawEventIn] = []
    turn_idx = 0
    for idx, m in enumerate(data.get("messages") or []):
        role = m.get("role")
        text = m.get("text")
        if role not in ("user", "assistant") or not isinstance(text, str):
            continue
        cleaned, filtered = sanitize_turn_text(role, text)
        if not cleaned:
            continue
        mid = safe_id(m.get("id")) or f"msg-{idx}"
        when = None if m.get("timestamp_status") == "missing" else m.get("timestamp")
        events.append(
            make_chat_event(
                provider=provider,
                session_id=sid,
                message_id=mid,
                role=role,
                text=cleaned,
                timestamp_ms=parse_timestamp_ms(when),
                project=project or data.get("project"),
                cwd=data.get("cwd") if isinstance(data.get("cwd"), str) else None,
                origin=origin,
                parent_message_id=safe_id(m.get("parent_id")),
                parent_session_id=parent_session_id,
                is_subagent=is_subagent,
                reflexive_filtered=filtered,
                locator=f"{provider}://{sid}#{mid}",
                order=idx,
                turn_index=turn_idx,
            )
        )
        turn_idx += 1
    return events


def parse_export_file(
    path: Path,
    source: str,
    *,
    project: str | None = None,
    diagnostics: dict[str, int] | None = None,
) -> list[RawEventIn]:
    """One-off parser dispatcher for CLI import (`context-collectors import-chat`)."""
    from .archive import (
        WEB_PROVIDERS,
        ArchiveResult,
        is_visible_document,
        load_cli_document,
        parse_archive_data,
        parse_web_archive,
    )
    from .archive_turns import detect_provider

    def archive_rows(result: ArchiveResult) -> list[RawEventIn]:
        if diagnostics is not None:
            diagnostics.update(result.warnings)
        return result.events

    # Auto-detection and an explicit desktop import of the same live file
    # must not bypass ownership checks or assign a different native key.
    if path.name.casefold() == "transcript.jsonl" and any(
        standalone_brain(p) for p in (*path.parents, *path.resolve().parents)
    ):
        source = "antigravity_cli"
    if source in WEB_PROVIDERS or (source == "auto" and path.suffix.lower() == ".zip"):
        if path.suffix.lower() in (".jsonl", ".zst", ".zstd"):
            return archive_rows(parse_archive_data(load_cli_document(path), source=source, project=project))
        return archive_rows(parse_web_archive(path, source=source, project=project))

    if source == "codex":
        return parse_codex_file(path, project=project)
    if source == "claude":
        records = _load_jsonl_records_bounded(path)
        events, _ = parse_claude_code_records(records, path=path, project=project)
        return events
    if source == "deepseek":
        records = _load_jsonl_records_bounded(path)
        events, _ = parse_deepseek_records(records, path=path, project=project)
        return events
    if source in ("antigravity", "antigravity_cli"):
        cli = source == "antigravity_cli"
        if cli and (
            path.is_symlink()
            or path.resolve() != path.absolute()
            or not path.is_file()
            or path.lstat().st_nlink != 1
        ):
            raise ValueError("Select a regular local transcript without links.")
        records = _load_jsonl_records_bounded(path)
        conv_id = path.parent.parent.parent.name if path.name == "transcript.jsonl" else path.stem
        events, _ = parse_antigravity_records(
            records, conversation_id=conv_id, path=path, project=project, cli=cli
        )
        return events

    data = load_cli_document(path) if source == "auto" else _load_json_or_jsonl(path)
    if is_visible_document(data):
        return archive_rows(parse_archive_data(data, source=source, project=project))
    if source == "gemini":
        return parse_gemini_export(data, project=project)
    if source == "atif":
        return parse_atif_trajectory(data, project=project)
    if source == "opencode":
        return parse_opencode_json_export(data, project=project)
    if source == "acp":
        return parse_acp_transcript(data, project=project)
    if source in ("transcript", "generic"):
        return parse_generic_transcript(data, project=project)
    if source == "auto":
        sample = data.get("conversations", data) if isinstance(data, dict) else data
        if any(detect_provider(record) for record in (sample[:10] if isinstance(sample, list) else [sample])):
            return archive_rows(parse_archive_data(data, project=project))
        if _is_atif_payload(data):
            return parse_atif_trajectory(data, project=project)
        if _is_opencode_json_payload(data):
            return parse_opencode_json_export(data, project=project)
        if _is_acp_payload(data):
            return parse_acp_transcript(data, project=project)
        if isinstance(data, list) and data:
            head = [d for d in data[:10] if isinstance(d, dict)]
            if any(
                d.get("type") in ("session_meta", "response_item", "event_msg")
                and isinstance(d.get("payload"), dict)
                for d in head
            ):
                return parse_codex_file(path, project=project)
            if any(
                d.get("type") in ("user", "assistant")
                and isinstance(d.get("message"), dict)
                and ("sessionId" in d or "uuid" in d or "session_id" in d)
                for d in head
            ):
                rec_list = [(i, d) for i, d in enumerate(data, 1) if isinstance(d, dict)]
                events, _ = parse_claude_code_records(rec_list, path=path, project=project)
                return events
            if any(d.get("type") in ("user/message", "assistant/message") for d in head):
                rec_list = [(i, d) for i, d in enumerate(data, 1) if isinstance(d, dict)]
                events, _ = parse_deepseek_records(rec_list, path=path, project=project)
                return events
            if head and ("sessionId" in head[0] or "messages" in head[0]) and "provider" not in head[0]:
                return parse_gemini_export(data, project=project)
        if isinstance(data, dict):
            if "sessionId" in data and "messages" in data:
                return parse_gemini_export(data, project=project)
            return parse_generic_transcript(data, project=project)
        raise ValueError(f"Could not auto-detect chat export format for {path.name}")
    raise ValueError(f"Unsupported chat source: {source}")
