"""Canonical O(1) classifier and bilingual intent guard for mechanical AI tool traces.

Mechanical Codex / Claude Code / Antigravity / OpenCode / ACP tool-call and tool-result
turns are stored as `source='ai_chat'`, `kind='chat_turn'` with bodies formatted by
`_format_tool_call_summary` / `_format_tool_result_summary` (`[tool_call: ...]`,
`[tool_result: ...]`, `[tool_result]`, `[tool_result (...)]`).

This pure module has zero external dependencies and performs zero JSON parsing on the
hot path. It preserves real human/assistant prose turns (including mixed assistant turns
that carry `has_tool_calls=True` alongside natural-language prose) while letting retrieval,
relation extraction, semantic indexing, and reversible derived-index pruning isolate
pure mechanical tool boilerplate.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

MECHANICAL_TOOL_KINDS: frozenset[str] = frozenset(
    {
        "tool_call",
        "tool_result",
        "agent_tool_call",
        "agent_tool_result",
    }
)

MECHANICAL_TOOL_KIND_SUFFIXES: tuple[str, ...] = ("_tool_use", "_tool_result")

MECHANICAL_TOOL_BODY_PREFIXES: tuple[str, ...] = (
    "[tool_call:",
    "[tool_result:",
    "[tool_result]",
    "[tool_result (",
)

_TOOL_TRACE_QUERY_RE = re.compile(
    r"(?:"
    r"\b(?:"
    r"commands?|shell|bash|zsh|stdout|stderr|"
    r"exit[_ ]?code|exit=\d+|"
    r"stack\s?trace|traceback|"
    r"tool[_ ]?(?:call|result|trace|output)s?|"
    r"function[_ ]?calls?|"
    r"pytest|unittest|ruff|"
    r"npm\s+(?:test|run|install|build)|"
    r"cargo\s+(?:test|build|check)|"
    r"go\s+test|"
    r"cli\s+output|terminal\s+(?:output|log|error)|error\s+log"
    r")\b"
    r"|\b(?:git|curl|grep|rg)\s+"
    r"|\[tool_(?:call|result)"
    r"|(?:命令|终端|报错|堆栈|输出|日志|执行了什么|跑了什么|工具调用|退出码)"
    r")",
    re.IGNORECASE,
)


def _field(row: Any, key: str) -> Any:
    if isinstance(row, Mapping):
        return row.get(key)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return getattr(row, key, None)


def _body_starts_with_mechanical_prefix(text: Any) -> bool:
    if not isinstance(text, str) or not text:
        return False
    stripped = text.lstrip()
    if not stripped or stripped[0] != "[":
        return False
    return stripped.casefold().startswith(MECHANICAL_TOOL_BODY_PREFIXES)


def is_mechanical_ai_tool_record(row: Any) -> bool:
    """Return True iff `row` is a pure mechanical AI tool-call or tool-result record.

    O(1) with zero JSON parsing on the hot path. Never classifies real human or assistant
    prose turns that merely discuss tools or carry `has_tool_calls=True` alongside prose.
    """
    if row is None:
        return False

    source = str(_field(row, "source") or "").strip().casefold()
    if source != "ai_chat":
        return False

    kind = str(_field(row, "kind") or "").strip().casefold()
    if kind in MECHANICAL_TOOL_KINDS or kind.endswith(MECHANICAL_TOOL_KIND_SUFFIXES):
        return True

    tier = _field(row, "curation_tier")
    if isinstance(tier, str) and tier.strip().casefold() == "tool_trace":
        return True

    ctx = _field(row, "context")
    if isinstance(ctx, Mapping):
        ctx_tier = ctx.get("curation_tier")
        if isinstance(ctx_tier, str) and ctx_tier.strip().casefold() == "tool_trace":
            return True
        ctx_role = str(ctx.get("role") or "").strip().casefold()
        ctx_origin = str(ctx.get("origin") or "").strip().casefold()
        if ctx_role == "tool" or ctx_origin == "tool":
            return True

    content = _field(row, "content")
    if isinstance(content, Mapping):
        content_role = str(content.get("role") or "").strip().casefold()
        if content_role == "tool":
            return True

    body_text = _field(row, "body_text")
    if isinstance(body_text, str):
        if _body_starts_with_mechanical_prefix(body_text):
            return True
        # When body_text is present and non-empty prose, do not fall through to snippets.
        if body_text.strip():
            return False

    if isinstance(content, Mapping):
        content_text = content.get("text")
        if isinstance(content_text, str) and content_text.strip():
            return _body_starts_with_mechanical_prefix(content_text)

    # Compact pack candidates carry `snippet` + `offset` instead of `body_text`.
    # Only inspect `snippet` when anchored at offset 0 so mid-turn excerpts from mixed
    # prose+tool_use assistant turns are never misclassified.
    offset = _field(row, "offset")
    try:
        offset_int = int(offset or 0)
    except (TypeError, ValueError):
        offset_int = 0
    if offset_int == 0:
        snippet = _field(row, "snippet")
        if _body_starts_with_mechanical_prefix(snippet):
            return True

    return False


def query_targets_tool_trace(query: str | None) -> bool:
    """Return True when `query` explicitly targets shell commands, tools, errors, or logs."""
    q = (query or "").strip()
    if not q:
        return False
    return bool(_TOOL_TRACE_QUERY_RE.search(q))


def mechanical_ai_tool_sql(alias: str = "") -> str:
    """Return a strictly 2-valued, index-friendly SQLite predicate matching mechanical AI tool rows.

    Uses SQLite `IS` / `COALESCE(...)` so `NOT mechanical_ai_tool_sql(...)` never collapses to
    SQL `UNKNOWN`/`NULL` when `curation_tier` (or any column) is `NULL`, while preserving
    index seeks on `source = 'ai_chat'`.
    """
    if alias and not alias.isidentifier():
        raise ValueError(f"Invalid SQL alias: {alias!r}")
    p = f"{alias}." if alias else ""
    kind = f"COALESCE({p}kind,'')"
    trimmed_body = f"LTRIM(COALESCE({p}body_text,''), ' ' || char(9) || char(10) || char(13))"
    return (
        f"({p}source IS 'ai_chat' AND ("
        f"{p}curation_tier IS 'tool_trace' "
        f"OR {kind} IN ('tool_call','tool_result','agent_tool_call','agent_tool_result') "
        f"OR {kind} LIKE '%\\_tool\\_use' ESCAPE '\\' "
        f"OR {kind} LIKE '%\\_tool\\_result' ESCAPE '\\' "
        f"OR {trimmed_body} LIKE '[tool_call:%' "
        f"OR {trimmed_body} LIKE '[tool_result:%' "
        f"OR {trimmed_body} LIKE '[tool_result]%' "
        f"OR {trimmed_body} LIKE '[tool_result (%'"
        f"))"
    )
