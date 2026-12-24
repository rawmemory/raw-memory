"""Recognized machine blocks in chat turns, shared by ingestion and projection."""

from __future__ import annotations

import re

# Increment when a change to the read projection invalidates offsets, quotes or prior hits.
CHAT_VIEW = "chat-view-v2"

_SYSTEM_MESSAGE_BLOCK_RE = re.compile(
    r"(?:The following is a <SYSTEM_MESSAGE>[^\n]*(?:\n|$))?\s*<SYSTEM_MESSAGE\b[^>]*>.*?</SYSTEM_MESSAGE>",
    re.IGNORECASE | re.DOTALL,
)
_REFLEXIVE_PAIRED_TAG_RES: tuple[re.Pattern[str], ...] = (
    _SYSTEM_MESSAGE_BLOCK_RE,
    # The wire copy of a displayed answer may contain private reference
    # metadata. Strip the structured envelope before hashing the two copies.
    # Protect unfinished blocks without erasing literal mentions of the tag.
    re.compile(
        r"<oai-mem-citation\s*>(?=\s*<(?:citation_entries|rollout_ids)\b)"
        r".*?(?:</oai-mem-citation\s*>|\Z)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(r"<CONTEXT_SUMMARY\b[^>]*>.*?</CONTEXT_SUMMARY>", re.IGNORECASE | re.DOTALL),
    re.compile(r"<ADDITIONAL_METADATA\b[^>]*>.*?</ADDITIONAL_METADATA>", re.IGNORECASE | re.DOTALL),
    re.compile(r"<USER_SETTINGS_CHANGE\b[^>]*>.*?</USER_SETTINGS_CHANGE>", re.IGNORECASE | re.DOTALL),
    # A truncated settings notice can leave a standalone opener followed by
    # machine-authored text. Keep inline questions that mention the tag.
    re.compile(r"^[ \t]*<USER_SETTINGS_CHANGE\s*>[ \t]*\r?\n.*\Z", re.I | re.M | re.S),
    re.compile(r"<context_hub_memory\b[^>]*>.*?</context_hub_memory>", re.IGNORECASE | re.DOTALL),
    re.compile(r"<context_pack\b[^>]*>.*?</context_pack>", re.IGNORECASE | re.DOTALL),
    re.compile(r"<memory_index\b[^>]*>.*?</memory_index>", re.IGNORECASE | re.DOTALL),
    re.compile(r"<heartbeat\b[^>]*>.*?</heartbeat>", re.IGNORECASE | re.DOTALL),
)
_USER_ENVELOPE_PAIRED_TAG_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?m)^# AGENTS\.md instructions for [^\n]*\n.*?<INSTRUCTIONS>.*?</INSTRUCTIONS>", re.DOTALL),
    re.compile(r"<environment_context\b[^>]*>.*?</environment_context>", re.IGNORECASE | re.DOTALL),
    re.compile(r"<subagent_notification\b[^>]*>.*?</subagent_notification>", re.IGNORECASE | re.DOTALL),
    re.compile(r"<turn_aborted\b[^>]*>.*?</turn_aborted>", re.IGNORECASE | re.DOTALL),
    re.compile(r"<permissions instructions\b[^>]*>.*?</permissions instructions>", re.IGNORECASE | re.DOTALL),
    re.compile(r"<system-reminder\b[^>]*>.*?</system-reminder>", re.IGNORECASE | re.DOTALL),
    re.compile(
        r"<external_codex_apps_open_page\b[^>]*>.*?</external_codex_apps_open_page>",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"<in-app-browser-context\b[^>]*>.*?</in-app-browser-context>",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(r"<task-notification\b[^>]*>.*?</task-notification>", re.IGNORECASE | re.DOTALL),
    re.compile(r"<local-command-caveat\b[^>]*>.*?</local-command-caveat>", re.IGNORECASE | re.DOTALL),
    re.compile(r"<local-command-stdout\b[^>]*>.*?</local-command-stdout>", re.IGNORECASE | re.DOTALL),
    re.compile(r"<command-name\b[^>]*>.*?</command-name>", re.IGNORECASE | re.DOTALL),
    re.compile(r"<command-message\b[^>]*>.*?</command-message>", re.IGNORECASE | re.DOTALL),
    re.compile(r"<command-args\b[^>]*>.*?</command-args>", re.IGNORECASE | re.DOTALL),
)


def strip_blocks(text: str, role: str | None) -> tuple[str, bool]:
    """Leave plain mentions of markup alone. No display formatting at this stage."""
    if "<" not in text:
        return text, False
    patterns = _REFLEXIVE_PAIRED_TAG_RES
    if role in ("user", "tool"):
        patterns += _USER_ENVELOPE_PAIRED_TAG_RES
    filtered = False
    for pattern in patterns:
        text, count = pattern.subn("\n", text)
        filtered |= bool(count)
    return text, filtered


def project_turn(body: str, role: str | None) -> tuple[str, bool]:
    text, filtered = strip_blocks(body, role)
    if not filtered:
        return body, False
    return re.sub(r"\n{3,}", "\n\n", text).strip(), True
