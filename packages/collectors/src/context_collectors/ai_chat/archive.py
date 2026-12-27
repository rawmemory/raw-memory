"""Offline web AI export ingestion. Files are never unpacked or followed to a URL."""

from __future__ import annotations

import json
import os
import re
import stat
import zipfile
import zlib
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

from context_hub.models import RawEventIn

from ..runtime import open_maybe_zstd
from .archive_turns import ArchiveError, ArchiveScope, detect_provider, iter_turns
from .visibility import hidden_message

MAX_UPLOAD_BYTES = 128 * 1024 * 1024
REFERENCE_SCHEMA = "ai-chat-reference-v1"
VISIBLE_SCHEMA = "visible-chat-v1"
_MAX_ZIP_ENTRIES = 8192
_MAX_JSON_FILES = 256
_MAX_EVENTS = 100_000
_MAX_TEXT = 64 * 1024 * 1024
WEB_PROVIDERS = frozenset({"chatgpt", "claude-web", "deepseek-web", "gemini-web"})
# Keep unrelated account data (billing, settings, other Takeout services) out of the parser.
_MEMBER = re.compile(r"(?:conversations?|chats?|gemini|myactivity)(?:[-_]\d+)?\.json", re.I)


@dataclass(slots=True)
class ArchiveResult:
    events: list[RawEventIn] = field(default_factory=list)
    warnings: Counter[str] = field(default_factory=Counter)
    providers: list[str] = field(default_factory=list)
    files: int = 0
    sessions: int = 0
    scope: ArchiveScope = field(default_factory=ArchiveScope, repr=False)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise ArchiveError("duplicate_json_key")
    return obj


def _invalid_constant(value: str) -> None:
    raise ArchiveError("invalid_archive_json")


def _decode(data: bytes, *, allow_lines: bool = False) -> Any:
    if len(data) > MAX_UPLOAD_BYTES:
        raise ArchiveError("archive_too_large")
    try:
        return json.loads(
            data.decode("utf-8-sig"),
            object_pairs_hook=_unique_object,
            parse_constant=_invalid_constant,
        )
    except ArchiveError:
        raise
    except json.JSONDecodeError:
        if allow_lines:
            return [_decode(line) for line in data.splitlines() if line.strip()]
        raise ArchiveError("invalid_archive_json") from None
    except (ValueError, RecursionError):
        raise ArchiveError("invalid_archive_json") from None


def load_cli_document(path: Path) -> Any:
    """Bound legacy JSONL and compressed CLI inputs before provider detection."""
    if path.is_symlink() or not path.is_file():
        raise ArchiveError("archive_not_regular_file")
    if path.stat().st_size > MAX_UPLOAD_BYTES:
        raise ArchiveError("archive_too_large")
    with open_maybe_zstd(path) as stream:
        return _decode(stream.read(MAX_UPLOAD_BYTES + 1), allow_lines=True)


def is_visible_document(data: Any) -> bool:
    """Keep this file family out of unrelated parsers even on version skew."""
    schema = data.get("schema") if isinstance(data, dict) else None
    return isinstance(schema, str) and schema.startswith("visible-chat-")


def _documents(stream: BinaryIO) -> Iterator[Any]:
    magic = stream.read(4)
    stream.seek(0)
    if not magic.startswith(b"PK"):
        yield _decode(stream.read(MAX_UPLOAD_BYTES + 1))
        return
    with zipfile.ZipFile(stream, "r") as bundle:
        entries = bundle.infolist()
        if len(entries) > _MAX_ZIP_ENTRIES:
            raise ArchiveError("too_many_archive_entries")
        members = []
        size = 0
        names: set[str] = set()
        for entry in entries:
            name = PurePosixPath(entry.filename)
            if (
                name.is_absolute()
                or ".." in name.parts
                or "\\" in entry.filename
                or ":" in entry.filename
                or "\0" in entry.orig_filename
                or stat.S_ISLNK(entry.external_attr >> 16)
            ):
                raise ArchiveError("unsafe_archive_member")
            if entry.is_dir() or not _MEMBER.fullmatch(name.name) or "__MACOSX" in name.parts:
                continue
            if entry.flag_bits & 1 or entry.compress_type not in (
                zipfile.ZIP_STORED,
                zipfile.ZIP_DEFLATED,
            ):
                raise ArchiveError("unsupported_archive_member")
            if str(name).casefold() in names:
                raise ArchiveError("duplicate_archive_member")
            names.add(str(name).casefold())
            size += entry.file_size
            if size > MAX_UPLOAD_BYTES or len(names) > _MAX_JSON_FILES:
                raise ArchiveError("archive_too_large")
            members.append(entry)
        if not members:
            raise ArchiveError("archive_no_conversations_json")
        for info in sorted(members, key=lambda item: item.filename):
            with bundle.open(info) as raw:
                data = raw.read(info.file_size + 1)
            if len(data) != info.file_size:
                raise ArchiveError("invalid_archive_zip")
            document = _decode(data)
            if is_visible_document(document):
                raise ArchiveError("standalone_snapshot_only")
            yield document


def _read(
    documents: Iterator[Any], project: str | None, source: str, *, compare: bool = False
) -> ArchiveResult:
    if source != "auto" and source not in WEB_PROVIDERS:
        raise ArchiveError("unsupported_archive_provider")
    result = ArchiveResult()
    sessions: set[tuple[str, str]] = set()
    seen: dict[tuple[str, str], tuple] = {}
    total_text = 0
    for data in documents:
        result.files += 1
        if isinstance(data, dict) and data.get("schema") == REFERENCE_SCHEMA:
            raise ArchiveError("comparison_only")
        if is_visible_document(data):
            from .visible_file import visible_turns

            if result.files != 1 or any(True for _ in documents) or source != "auto" or project:
                raise ArchiveError("standalone_snapshot_only")
            events, warnings = visible_turns(data)
            return ArchiveResult(
                events=events, files=1, sessions=1, providers=[data["provider"]], warnings=warnings,
            )
        if isinstance(data, dict) and isinstance(data.get("conversations"), list):
            if hidden_message(data):
                result.warnings["empty_or_filtered"] += 1
                continue
            data = data["conversations"]
        records = data if isinstance(data, list) else [data]
        for record in records:
            if is_visible_document(record):
                raise ArchiveError("standalone_snapshot_only")
            provider = detect_provider(record, source)
            if not provider:
                result.warnings["unrecognized_record"] += 1
                continue
            if source != "auto" and source != provider:
                raise ArchiveError("archive_provider_mismatch")
            result.scope.count_input(record, provider)
            for event in iter_turns(record, provider, project, result.warnings, scope=result.scope):
                key = (provider, event.provenance.source_id)
                # A reused ID with conflicting provenance cannot establish
                # which original role, time, branch or body was observed.
                signature = (
                    event.context["role"],
                    event.content["source_hash"],
                    event.context["identity_source"],
                    event.context["branch_status"],
                    event.context.get("parent_message_id"),
                    event.t_start,
                )
                if key in seen:
                    if seen[key] != signature:
                        raise ArchiveError("archive_message_conflict")
                    result.warnings["duplicate_message"] += 1
                    continue
                total_text += len(event.content["text"].encode())
                if len(seen) >= _MAX_EVENTS or total_text > _MAX_TEXT:
                    raise ArchiveError("archive_too_large")
                seen[key] = signature
                sessions.add((provider, event.context["session_id"]))
                result.events.append(event)
            if (
                len(result.scope.session_only) > _MAX_EVENTS
                or len(seen) + len(result.scope.gaps) > _MAX_EVENTS
            ):
                raise ArchiveError("archive_too_large")
    # A second, empty copy cannot put an otherwise withdrawn session back
    # into the denominator. Check both visible and body-less source IDs.
    result.scope.session_only.difference_update(sessions)
    for provider, sid, mid in result.scope.gaps:
        result.scope.session_only.discard((provider, sid))
        if (provider, f"{sid}:{mid}") in seen:
            raise ArchiveError("archive_message_conflict")
    if not result.events and not (compare and (result.scope.session_only or result.scope.gaps)):
        raise ArchiveError("archive_no_visible_turns")
    # Flat Takeout often lists most recent prompts first. Assign indices
    # across all entries of each thread, retaining prompt before answer.
    activity_groups: dict[str, list[RawEventIn]] = {}
    for event in result.events:
        if "thread_id_source" in event.context:
            activity_groups.setdefault(event.context["session_id"], []).append(event)
    for group in activity_groups.values():
        group.sort(key=lambda item: (item.t_start == 0, item.t_start))
        for index, item in enumerate(group):
            item.context.update(turn_index=index, source_order=index)
    if compare:
        sessions.update(result.scope.session_only)
        sessions.update((provider, sid) for provider, sid, _ in result.scope.gaps)
    result.providers = sorted({provider for provider, _ in sessions})
    result.sessions = len(sessions)
    return result


def parse_archive_data(
    data: Any, *, project: str | None = None, source: str = "auto"
) -> ArchiveResult:
    """Adapt existing JSON/JSONL CLI paths without touching unrelated local Agent parsers."""
    return _read(iter((data,)), project, source)


@contextmanager
def archive_documents(path: Path) -> Iterator[Iterator[Any]]:
    """Apply the same input and resource guards to import and read-only comparison."""
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            st = os.fstat(stream.fileno())
            if not stat.S_ISREG(st.st_mode) or path.is_symlink():
                raise ArchiveError("archive_not_regular_file")
            if st.st_size > MAX_UPLOAD_BYTES:
                raise ArchiveError("archive_too_large")
            yield _documents(stream)
    except ArchiveError:
        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError, zlib.error, EOFError):
        raise ArchiveError("invalid_archive_zip") from None
    except OSError:
        raise ArchiveError("archive_unreadable") from None
    except (ValueError, RecursionError, OverflowError, AssertionError, TypeError):
        raise ArchiveError("invalid_archive_content") from None


def parse_web_archive(
    path: Path, *, project: str | None = None, source: str = "auto"
) -> ArchiveResult:
    """Parse an owner-selected regular file, with no writes until validation succeeds."""
    with archive_documents(path) as documents:
        return _read(documents, project, source)
