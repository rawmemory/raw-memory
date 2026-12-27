"""Map web exports to L0 turns while separating message trees from flat activity logs."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any

from context_hub.models import Privacy, RawEventIn
from context_hub.privacy import redact_sensitive_text

from .parsers import (
    extract_text_blocks,
    is_human_visible_turn,
    make_chat_event,
    parse_timestamp_ms,
    sanitize_turn_text,
)
from .visibility import hidden_message, private_record

_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,179}")
_GEMINI_LINK = re.compile(
    r"https://gemini\.google\.com/(?:u/\d+/)?app/([A-Za-z0-9_-]+)(?:[/?#].*)?"
)
_PROMPT = re.compile(r"^(?:Prompted\s+|提示了[：:\s]*|提问[：:\s]+|提示[：:\s]+)", re.I)
_MAX_NODES = 100_000
_MAX_TURN_CHARS = 1_000_000


class ArchiveError(ValueError):
    """Only constant error codes may cross the API boundary."""


def _id(value: Any) -> str | None:
    if type(value) is int and value >= 0:
        value = str(value)
    return value if isinstance(value, str) and _ID.fullmatch(value) else None


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def detect_provider(chat: Any, source: str = "auto") -> str | None:
    if not isinstance(chat, dict):
        return None
    if isinstance(chat.get("mapping"), dict):
        if any(
            "fragments" in _dict(_dict(node).get("message")) for node in chat["mapping"].values()
        ):
            return "deepseek-web"
        return "chatgpt"
    if isinstance(chat.get("chat_messages"), list):
        return "claude-web"
    if _activity(chat):
        return "gemini-web"
    if ("messages" in chat or "entries" in chat) and (
        source == "gemini-web"
        or chat.get("provider") in ("gemini", "gemini-web")
        or any(
            _dict(message).get("role") in ("gemini", "model")
            for message in _list(chat.get("entries") or chat.get("messages"))
        )
    ):
        return "gemini-web"
    return None


def _activity(chat: dict[str, Any]) -> bool:
    markers = [chat.get("header"), *_list(chat.get("products"))]
    return (
        "title" in chat
        and "time" in chat
        and any(_text(marker).casefold().startswith(("gemini", "bard")) for marker in markers)
    )


def _timestamp(value: Any) -> int | None:
    # A timezone-less date cannot support a precise UTC timestamp.
    if isinstance(value, str):
        value = value.strip()
        if re.fullmatch(r"[0-9]{10,13}(?:\.[0-9]+)?", value):
            value = float(value)
        elif not re.search(r"(Z|[+-]\d\d:?\d\d)$", value):
            return None
    try:
        ms = parse_timestamp_ms(value)
    except (ValueError, OverflowError, OSError):
        return None
    return ms if ms is not None and 0 < ms < 253402300800000 else None


class _Reply(HTMLParser):
    """Read only text and basic block boundaries from a Takeout response."""

    _VOID = {
        "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
        "param", "source", "track", "wbr",
    }
    _INVISIBLE_STYLE = re.compile(
        r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse))\b", re.I
    )

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.ignored: list[str] = []

    def handle_data(self, data: str) -> None:
        if not self.ignored:
            self.parts.append(data)

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if self.ignored or tag in ("script", "style", "template", "noscript") or any(
            k == "hidden"
            or (k == "aria-hidden" and (v or "").strip().casefold() == "true")
            or (k == "style" and self._INVISIBLE_STYLE.search(v or ""))
            for k, v in attrs
        ):
            if tag not in self._VOID:
                self.ignored.append(tag)
        elif tag in ("p", "div", "li", "tr", "br", "pre"):
            self.handle_data("\n")

    def handle_endtag(self, tag: str) -> None:
        if self.ignored:
            if self.ignored[-1] == tag:
                self.ignored.pop()
        elif tag in ("p", "div", "li", "tr", "pre"):
            self.handle_data("\n")


@dataclass(slots=True)
class _Turn:
    mid: str
    role: str
    text: str
    when: Any
    synthesized: bool = False
    attachments: int = 0
    ambiguous: bool = False

    @property
    def missing_body(self) -> bool:
        return self.ambiguous or bool(self.attachments and not self.text.strip())


@dataclass(frozen=True, slots=True)
class _Gap:
    """A possible visible turn without a safe body. Never create an L0 event for it."""

    role: str
    native: bool
    branch: str
    at: int | None
    prefix: int
    attachment_only: bool


@dataclass(slots=True)
class ArchiveScope:
    session_only: set[tuple[str, str]] = field(default_factory=set)
    gaps: dict[tuple[str, str, str], _Gap] = field(default_factory=dict)
    records: int = 0
    nodes: int = 0
    empty_records: int = 0

    def count_input(self, chat: dict, provider: str) -> None:
        """Count input containers before validation, filtering, expansion or deduplication."""
        if isinstance(chat.get("mapping"), dict):
            nodes = len(chat["mapping"])
        elif provider == "claude-web":
            nodes = len(chat["chat_messages"])
        elif _activity(chat):
            nodes = 1  # A single activity can yield both a prompt and a reply.
        else:
            nodes = len(_list(chat.get("entries") or chat.get("messages")))
        self.records += 1
        self.nodes += nodes
        self.empty_records += nodes == 0


def _takeout(chat: dict[str, Any], warnings: Counter[str]) -> tuple[str, list[_Turn], bool]:
    title = _text(chat.get("title"))
    if not _PROMPT.match(title):
        warnings["unrecognized_activity"] += 1
        return "", [], False
    question = _PROMPT.sub("", title).strip()
    session = _id(chat.get("conversationId"))
    for detail in _list(chat.get("details")):
        match = _GEMINI_LINK.fullmatch(_text(_dict(detail).get("url")))
        if match and _id(match[1]):
            session = match[1]
            break
    when = chat.get("time")
    parts: list[str] = []
    for item in _list(chat.get("safeHtmlItem")):
        if hidden_message(item):
            continue
        parser = _Reply()
        parser.feed(_text(_dict(item).get("html")))
        parser.close()
        parts.append("".join(parser.parts).strip())
    answer = "\n".join(parts).strip()
    # A later copy of the same activity can include a previously missing response.
    identity = f"{when}\0{question}" if _timestamp(when) else f"{question}\0{answer}"
    digest = hashlib.sha256(identity.encode()).hexdigest()[:32]
    turns = [_Turn(f"prompt-{digest}", "user", question, when, True)]
    if answer:
        turns.append(_Turn(f"reply-{digest}", "assistant", answer, when, True))
    else:
        warnings["missing_activity_reply"] += 1
    if not session:
        # Takeout activity can have no stable conversation link. Never group by temporal proximity.
        warnings["missing_thread_id"] += 1
    return session or f"activity-{digest}", turns, session is None


def _tree_messages(
    message: dict[str, Any], provider: str, node: str, warnings: Counter[str]
) -> list[_Turn]:
    if not message or hidden_message(message):
        return []
    if provider == "deepseek-web":
        parts: dict[str, list[str]] = {}
        for fragment in _list(message.get("fragments")):
            item = _dict(fragment)
            role = {"REQUEST": "user", "RESPONSE": "assistant"}.get(_text(item.get("type")))
            if role:
                # Keep both role slots when a hidden fragment is removed.
                # Its sibling's native ID also identifies withdrawals.
                texts = parts.setdefault(role, [])
                if not hidden_message(item):
                    texts.append(_text(item.get("content")))
            elif item.get("type") != "THINK":
                warnings["unsupported_fragment"] += 1
        native = _id(message.get("id"))
        if parts and not native:
            warnings["missing_message_id"] += len(parts)
        mid = native or node
        return [
            _Turn(
                mid if len(parts) == 1 else f"{mid}-{role}",
                role,
                "\n".join(texts),
                message.get("inserted_at") or message.get("created_at"),
                not native or len(parts) > 1,
            )
            for role, texts in parts.items() if texts
        ]
    author = _dict(message.get("author"))
    meta = _dict(message.get("metadata"))
    content = _dict(message.get("content"))
    if (
        author.get("role") not in ("user", "assistant")
        or message.get("recipient") not in (None, "all")
        or hidden_message(author)
        or hidden_message(content)
    ):
        return []
    if content.get("content_type") not in ("text", "multimodal_text"):
        warnings["unsupported_content"] += 1
        return []
    parts = content.get("parts")
    attachments = max(
        len(_list(meta.get("attachments"))),
        sum(isinstance(part, dict) and part.get("type") != "text" for part in _list(parts)),
    )
    if attachments:
        warnings["attachments_omitted"] += 1
    text = extract_text_blocks(parts, ("text",))
    native = _id(message.get("id"))
    if not native:
        warnings["missing_message_id"] += 1
    return [
        _Turn(
            native or node,
            author["role"],
            text,
            message.get("create_time"),
            synthesized=not native,
            attachments=attachments,
        )
    ]


def _flat_message(
    msg: dict[str, Any],
    provider: str,
    index: int,
    warnings: Counter[str],
) -> _Turn | None:
    ambiguous = False
    if hidden_message(msg) or hidden_message(msg.get("content")):
        warnings["empty_or_filtered"] += 1
        return None
    if provider == "claude-web":
        kind = _text(msg.get("type")).casefold()
        if (
            kind in ("thinking", "redacted_thinking", "tool")
            or kind.startswith("tool_")
            or kind.endswith(("_tool_use", "_tool_result"))
        ):
            warnings["empty_or_filtered"] += 1
            return None
        role = {"human": "user", "assistant": "assistant"}.get(_text(msg.get("sender")))
        mid = _id(msg.get("uuid"))
        when = msg.get("created_at")
        content = msg.get("content")
        text = extract_text_blocks(content, ("text",))
        if not text and content in (None, [], ""):
            text = _text(msg.get("text"))
        elif not text and _text(msg.get("text")).strip():
            # The flat field can echo tool arguments or hidden reasoning.
            # Preserve the denominator, never the ambiguous string.
            ambiguous = True
    else:
        role = {
            "user": "user",
            "model": "assistant",
            "gemini": "assistant",
            "assistant": "assistant",
        }.get(_text(msg.get("role") or msg.get("type")))
        mid = _id(msg.get("id")) or _id(msg.get("messageId"))
        when = msg.get("timestamp") or msg.get("create_time") or msg.get("time")
        content = msg.get("content") or msg.get("parts") or msg.get("text")
        if isinstance(content, dict):
            content = content.get("parts") or content.get("text")
        text = extract_text_blocks(content, ("", "text"))
    if not role:
        warnings["unsupported_role"] += 1
        return None
    attachments = max(
        len(_list(msg.get("attachments"))),
        len(_list(msg.get("files"))),
        sum(
            isinstance(part, dict)
            and ("inlineData" in part or part.get("type") in ("image", "file"))
            for part in _list(content)
        ),
    )
    if attachments:
        warnings["attachments_omitted"] += 1
    if not mid:
        warnings["missing_message_id"] += 1
        digest = hashlib.sha256(f"{index}\0{role}\0{when}\0{text}".encode()).hexdigest()[:32]
        return _Turn(f"fallback-{digest}", role, text, when, True, attachments, ambiguous)
    return _Turn(mid, role, text, when, attachments=attachments, ambiguous=ambiguous)


def _nodes(
    chat: dict[str, Any],
    provider: str,
    warnings: Counter[str],
    restricted: set[str],
) -> tuple[str | None, dict[str, list[_Turn]], dict[str, str | None], bool]:
    if hidden_message(chat):
        warnings["empty_or_filtered"] += 1
        return None, {}, {}, False
    if provider == "gemini-web" and _activity(chat):
        session, turns, generated = _takeout(chat, warnings)
        if not session:
            return None, {}, {}, False
        return session, {"activity": turns}, {"activity": None}, generated
    session = _id(
        chat.get("conversation_id") or chat.get("uuid") or chat.get("sessionId") or chat.get("id")
    )
    if not session:
        warnings["missing_session_id"] += 1
        return None, {}, {}, False
    turns: dict[str, list[_Turn]] = {}
    parents: dict[str, str | None] = {}
    if isinstance(chat.get("mapping"), dict):
        for key, data in chat["mapping"].items():
            node = _id(key)
            if not node or not isinstance(data, dict):
                warnings["invalid_node"] += 1
                continue
            parents[node] = _id(data.get("parent"))
            message = _dict(data.get("message"))
            if (
                private_record(data) or private_record(message)
                or private_record(message.get("content")) or private_record(message.get("author"))
                or any(_dict(f).get("type") == "REQUEST" and private_record(f)
                       for f in _list(message.get("fragments")))
            ):
                restricted.add(node)
            turns[node] = [] if hidden_message(data) else _tree_messages(message, provider, node, warnings)
    else:
        # An empty recognized container must not select an unrelated sibling field.
        items = _list(
            chat.get("chat_messages")
            if provider == "claude-web"
            else chat.get("entries") or chat.get("messages")
        )
        for index, message in enumerate(items):
            if not isinstance(message, dict):
                warnings["invalid_node"] += 1
                continue
            parent = _id(message.get("parent_message_uuid")) or _id(message.get("parent_id"))
            if parent == "00000000-0000-0000-0000-000000000000":
                parent = None
            turn = _flat_message(message, provider, index, warnings)
            if not turn:
                # Preserve the ancestry through invisible Claude system/tool nodes.
                hidden = _id(message.get("uuid") or message.get("id") or message.get("messageId"))
                if hidden and (private_record(message) or private_record(message.get("content"))):
                    restricted.add(hidden)
                if hidden and hidden not in parents:
                    parents[hidden] = parent
                    turns[hidden] = []
                continue
            if turn.mid in turns:
                if turns[turn.mid] != [turn] or parents[turn.mid] != parent:
                    raise ArchiveError("archive_message_conflict")
                warnings["duplicate_message"] += 1
                continue
            parents[turn.mid] = parent
            turns[turn.mid] = [turn]
    return session, turns, parents, False


def _ordered(parents: dict[str, str | None], warnings: Counter[str]) -> list[str]:
    # Parent links can cross hidden messages. Traverse iteratively in linear time,
    # including on reversed or malformed trees.
    placed: set[str] = set()
    result: list[str] = []
    for key in parents:
        chain: list[str] = []
        seen: set[str] = set()
        node: str | None = key
        while node and node not in placed:
            if node in seen or node not in parents:
                warnings["parent_cycle" if node in seen else "missing_parent"] += 1
                parents[chain[-1]] = None
                break
            seen.add(node)
            chain.append(node)
            node = parents[node]
        result.extend(reversed(chain))
        placed.update(chain)
    return result


def iter_turns(
    chat: dict[str, Any],
    provider: str,
    project: str | None,
    warnings: Counter[str],
    *,
    scope: ArchiveScope | None = None,
) -> Iterator[RawEventIn]:
    for key in ("mapping", "chat_messages", "messages", "entries"):
        if isinstance(chat.get(key), (list, dict)) and len(chat[key]) > _MAX_NODES:
            raise ArchiveError("archive_too_large")
    restricted: set[str] = set()
    session, turns, parents, generated = _nodes(chat, provider, warnings, restricted)
    if not session:
        return
    if (
        scope is not None
        and not generated
        and (
            turns
            or isinstance(chat.get("mapping"), dict)
            or any(isinstance(chat.get(k), list) for k in ("chat_messages", "messages", "entries"))
        )
    ):
        scope.session_only.add((provider, session))
    broken = warnings["parent_cycle"] + warnings["missing_parent"]
    order = _ordered(parents, warnings)
    if restricted:
        # A linked reply can quote a private prompt. Follow explicit parent
        # edges only. Siblings and a subsequent visible user turn stay intact.
        for node in order:
            if node in restricted or (
                parents[node] in restricted
                and not any(t.role == "user" and t.text.strip() for t in turns[node])
            ):
                restricted.add(node)
                turns[node] = []
    current = _id(chat.get("current_node")) or _id(chat.get("current_leaf_message_uuid"))
    if broken != warnings["parent_cycle"] + warnings["missing_parent"]:
        # Repairing a path for display cannot establish the selected branch.
        current = None
    path: set[str] = set()
    if current and current not in parents:
        warnings["missing_active_branch"] += 1
    while current and current in parents:
        path.add(current)
        current = parents[current]
    if path:
        # A leaf alone does not establish that a disconnected earlier
        # message is an alternate reply. Ignore detached invisible nodes.
        connected = set(path)
        for node in order:
            if parents[node] in connected:
                connected.add(node)
            elif node not in connected and any(t.text or t.missing_body for t in turns[node]):
                warnings["missing_parent"] += 1
                path.clear()
                break
    activity = provider == "gemini-web" and _activity(chat)
    title = "" if activity else _text(chat.get("name") or chat.get("title")).strip()[:256]
    if re.search(r"[\ud800-\udfff]", title):
        raise ArchiveError("invalid_archive_content")
    title = redact_sensitive_text(title)[0]
    turn_index = active_prefix = 0
    nearest: dict[str, str | None] = {}
    for index, node in enumerate(order):
        parent = nearest.get(parents[node] or "")
        branch = ("active" if node in path else "alternate") if path else "unknown"
        for turn in turns[node]:
            if turn.missing_body:
                warnings["empty_or_filtered"] += 1
                if scope is not None:
                    key = provider, session, turn.mid
                    gap = _Gap(
                        turn.role,
                        not turn.synthesized,
                        branch,
                        _timestamp(turn.when),
                        active_prefix,
                        not turn.ambiguous,
                    )
                    if scope.gaps.setdefault(key, gap) != gap:
                        raise ArchiveError("archive_message_conflict")
                continue
            if len(turn.text) > _MAX_TURN_CHARS:
                raise ArchiveError("archive_too_large")
            text, filtered = sanitize_turn_text(turn.role, turn.text)
            if not is_human_visible_turn(turn.role, text):
                warnings["empty_or_filtered"] += 1
                continue
            text, tags = redact_sensitive_text(text)
            if tags:
                warnings["redacted_turn"] += 1
            when = _timestamp(turn.when)
            if when is None:
                warnings["missing_timestamp"] += 1
            event = make_chat_event(
                provider=provider,
                session_id=session,
                message_id=turn.mid,
                role=turn.role,
                text=text,
                timestamp_ms=when,
                parent_message_id=parent,
                order=index,
                turn_index=turn_index,
                project=project,
                origin="web",
                device_id="web-" + provider,
                reflexive_filtered=filtered,
            )
            event.privacy = Privacy(tier="shareable", device_bound=True)
            event.context.update(
                capture_method="archive",
                message_id=turn.mid,
                attachment_count=turn.attachments,
                incomplete=bool(turn.attachments),
                identity_source="synthetic" if turn.synthesized else "native",
                timestamp_status="missing"
                if not when
                else ("activity" if activity else "recorded"),
                branch_status=branch,
                timestamp_source="activity"
                if activity and when
                else ("message" if when else "missing"),
            )
            if title:
                event.context["session_title"] = title
            if activity:
                event.context["thread_id_source"] = "synthetic" if generated else "native"
            if provider in ("chatgpt", "deepseek-web"):
                event.context["archive_node_id"] = node
            turn_index += 1
            active_prefix += branch == "active"
            parent = turn.mid
            yield event
        nearest[node] = parent
