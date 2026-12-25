"""Projections for attributed human replies and short-lived screen observations.

The raw row and its evidence ID stay intact. A machine question supplies context
while only the corresponding answer can carry a user's decision or correction.
"""

from __future__ import annotations

import json
import re
from collections import deque
from dataclasses import dataclass
from typing import Any

_OWNER = {"self", "user", "owner", "me"}
_OPEN = "<send_user_message_question_reply>"
_CLOSE = "</send_user_message_question_reply>"
_ENVELOPE = re.compile(re.escape(_OPEN) + r"(.*?)" + re.escape(_CLOSE), re.I | re.S)
_PAIR = re.compile(r"(?:Q: ([^\n]+)\n)?A: (.+)", re.S)
_OCR_KINDS = {"ocr", "screen_ocr", "chat_ocr", "visible_message"}


_PSEUDO_SELF_PREFIXES = (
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
    "<command-name>",
    "<heartbeat>",
    "<external_codex_apps_open_page>",
    "<task-notification>",
    "<raw_memory_headless_dream>",
    "<raw_memory_todo_dispatch id=",
    "Automation:",
    "A background task",
    "# AGENTS.md instructions",
)


def is_pseudo_self_turn(body: str) -> tuple[bool, str]:
    """Identify injected system/automation messages mistakenly tagged as `actor='self'`."""
    s = (body or "").lstrip()
    if not s:
        return True, "empty"
    if s.startswith("Automation:"):
        return True, "automation_cron"
    if s.startswith(_PSEUDO_SELF_PREFIXES):
        return True, "runtime_envelope"
    return False, "human"


def agent_episode_title(title: str, source: str) -> str:
    """Older episode headings are often truncated copies of the first wire message."""
    if not title or source != "ai_chat":
        return title
    if _OPEN in title.lower():
        return "Conversation reply"
    if is_pseudo_self_turn(title)[0]:
        return "Runtime activity"
    return title


def event_context(payload: Any) -> dict[str, Any]:
    if not payload:
        return {}
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (ValueError, RecursionError):
            return {}
    context = payload.get("context") if isinstance(payload, dict) else None
    return context if isinstance(context, dict) else {}


@dataclass(frozen=True)
class ReplyView:
    authored: str
    display: str
    questions: tuple[str, ...] = ()
    answer_count: int = 0

    @property
    def context_title(self) -> str:
        question = " | ".join(q for q in self.questions if q)
        return f"[Agent question] {question[:170]}" if question else "[User answer]"


def project_reply(
    text: str,
    event: Any = None,
    *,
    filtered: bool = False,
    blobs: Any = None,
) -> ReplyView | None:
    """Read legacy envelopes or a collector's normalized Q&A. Leave manual Q&A alone."""
    raw_text = text or ""
    if blobs is not None and event is not None:
        from .evidence_visibility import resolve_raw_body

        resolved = resolve_raw_body(raw_text, None, blobs, event_json=event)
        if resolved is not None:
            raw_text = resolved
    body = raw_text.strip()
    if _OPEN not in body.lower():
        if not body.startswith(("Q: ", "A: ")):
            return None
        if not filtered and event_context(event).get("reflexive_filtered") is not True:
            return None
        pairs = [_PAIR.fullmatch(part) for part in re.split(r"\n\n(?=[QA]: )", body)]
        if not all(pairs):
            return None
        return ReplyView(
            "\n\n".join(m[2] for m in pairs if m),
            body,
            tuple(m[1] or "" for m in pairs if m),
            len(pairs),
        )

    questions: list[str] = []
    authored: list[str] = []
    display: list[str] = []
    pos = 0
    for match in _ENVELOPE.finditer(body):
        before = body[pos : match.start()].strip()
        if _OPEN in before.lower() or _OPEN in match[1].lower():
            return ReplyView("", "")
        if before:
            authored.append(before)
            display.append(before)
        pos = match.end()
        try:
            items = json.loads(match[1])
        except (ValueError, RecursionError):
            continue
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            answer = item.get("answer")
            if not isinstance(answer, str) or not answer.strip():
                continue
            question = item.get("question")
            # A line break inside the agent's question cannot introduce a forged answer.
            q = " ".join(question.split()) if isinstance(question, str) else ""
            a = answer.strip()
            questions.append(q)
            authored.append(a)
            display.append(f"Q: {q}\nA: {a}" if q else f"A: {a}")
    rest = body[pos:].strip()
    if _OPEN in rest.lower() or _CLOSE in rest.lower():
        return ReplyView("", "")
    if rest:
        authored.append(rest)
        display.append(rest)
    return ReplyView("\n\n".join(authored), "\n\n".join(display), tuple(questions), len(questions))


def unwrap_question_reply_envelope(text: str) -> str:
    view = project_reply(text)
    return view.display if view is not None else text


def _normalized(text: str) -> str:
    return "".join(text.split()).casefold()


def is_garbled_or_duplicate_ocr(
    text: str,
    recent_normalized: set[str] | None = None,
) -> tuple[bool, str]:
    """Use a small set of already trusted, same-speaker, same-session observations."""
    raw = (text or "").strip()
    if not raw:
        return True, "empty"
    norm = _normalized(raw)
    if recent_normalized:
        if norm in recent_normalized:
            return True, "duplicate_frame"
        for previous in recent_normalized:
            short, long = sorted((norm, previous), key=len)
            if len(short) >= 12 and len(short) >= 0.7 * len(long) and short in long:
                return True, "sliding_duplicate"
    # Short replies are common. Preserve letters and numbers across scripts.
    if re.fullmatch(r"(?:[+\-¥$£￥€#]?\d+(?:\.\d+)?[+%％]?|[a-z](?:\+\+|#))", norm):
        return False, "clean"
    symbols = sum(
        not ch.isalnum()
        and ch not in ",.;:!?，。；：！？()（）-_/'~～"
        and not "\U0001f300" <= ch <= "\U0001faff"
        for ch in norm
    )
    if not any(ch.isalnum() for ch in norm) or symbols > len(norm) * 0.25:
        return True, "high_symbol_noise"
    tokens = raw.split()
    if len(tokens) >= 6:
        single_cjk = sum(len(tok) == 1 and "\u4e00" <= tok <= "\u9fff" for tok in tokens)
        if single_cjk / len(tokens) >= 0.45:
            return True, "fragmented_ocr"
    return False, "clean"


def is_ocr_kind(kind: str) -> bool:
    return str(kind or "").lower() in _OCR_KINDS


class OCRWindow:
    """A bounded, in-memory frame window. Never conflate messages in separate chats."""

    def __init__(self) -> None:
        self.recent: deque[tuple[int, tuple[str, ...], str]] = deque(maxlen=200)

    def screen(
        self,
        text: str,
        *,
        source: str,
        kind: str,
        actor: str,
        timestamp: int,
        event: Any = None,
        episode_id: str = "",
    ) -> tuple[bool, str]:
        if not is_ocr_kind(kind):
            return False, "clean"
        ctx = event_context(event)
        session = str(ctx.get("session_id") or ctx.get("thread_id") or "").strip()
        visible = kind.lower() == "visible_message"
        if not session and not visible:
            session = str(episode_id or "")
        sender = str(ctx.get("sender_id") or ctx.get("sender") or "")
        unidentified = bool(ctx.get("is_group")) and actor not in _OWNER and not sender
        if not session or not timestamp or unidentified or not (actor or sender):
            return is_garbled_or_duplicate_ocr(text)
        key = (
            source,
            kind,
            session,
            actor,
            sender,
            str(ctx.get("bubble_side") or ""),
            str(ctx.get("message_id") or ""),
            str(ctx.get("visible_occurrence", "")),
        )
        seen = {s for ts, k, s in self.recent if k == key and 0 <= timestamp - ts <= 15_000}
        # A quoted sentence inside another bubble is not a sliding OCR frame.
        norm = _normalized(text)
        if visible and norm not in seen:
            seen.clear()
        bad, reason = is_garbled_or_duplicate_ocr(text, seen)
        if not bad:
            self.recent.append((timestamp, key, norm))
        return bad, reason

    def screen_row(self, row: Any, text: str) -> tuple[bool, str]:
        keys = row.keys()
        return self.screen(
            text,
            source=row["source"],
            kind=row["kind"],
            actor=row["actor"],
            timestamp=int(row["t_start"] or 0),
            event=row["event_json"] if "event_json" in keys else None,
            episode_id=row["episode_id"] if "episode_id" in keys else "",
        )
