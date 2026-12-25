"""Read-only comparison of local webpage evidence with an owner-selected reference."""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from context_hub.models import now_ms
from context_hub.privacy import redact_sensitive_text
from context_hub.store import HubStore

from .archive import (
    _MAX_EVENTS,
    _MAX_TEXT,
    REFERENCE_SCHEMA,
    ArchiveResult,
    _read,
    archive_documents,
)
from .archive_turns import ArchiveError
from .parsers import sanitize_turn_text
from .web_capture import WEB_HOSTS, Identifier, web_proof


@dataclass(slots=True)
class _Evidence:
    role: str
    digest: str | None
    at: int | None
    index: int | None
    conflict: bool = False


@dataclass(slots=True)
class _Turn:
    session: str | None
    mid: str | None
    evidence: _Evidence
    branch: str
    source_id: str | None


@dataclass(slots=True)
class _Reference:
    # Intentionally has no ingestible events. Never feed a comparison file
    # into the local database, even if the owner later clicks import.
    turns: dict[str, list[_Turn]] = field(default_factory=lambda: defaultdict(list))
    session_only: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))


class _ReferenceMessage(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    id: Identifier | None = None
    role: Literal["user", "assistant"]
    text: str | None = Field(default=None, min_length=1, max_length=1_000_000)
    at: int | None = Field(default=None, ge=100_000_000_000, le=253_402_300_799_999)
    index: int | None = Field(default=None, ge=0, le=10_000_000)


class _ReferenceSession(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    provider: Identifier
    session_id: Identifier
    messages: list[_ReferenceMessage] = Field(max_length=_MAX_EVENTS)


def _parse_reference(data: dict) -> _Reference:
    """Accept one bounded, explicit active-branch manifest. Never infer an ID from text."""
    sessions = data.get("sessions")
    if (
        set(data) != {"schema", "sessions"}
        or not isinstance(sessions, list)
        or not 0 < len(sessions) <= _MAX_EVENTS
    ):
        raise ArchiveError("invalid_reference")
    result = _Reference()
    seen = set()
    count = size = 0
    for record in sessions:
        session = _ReferenceSession.model_validate(record)
        provider, sid = session.provider, session.session_id
        if provider not in WEB_HOSTS or (provider, sid) in seen:
            raise ArchiveError("invalid_reference_session")
        seen.add((provider, sid))
        count += len(session.messages)
        if count > _MAX_EVENTS:
            raise ArchiveError("archive_too_large")
        if not session.messages:
            result.session_only[provider].add(sid)
        ids, indices = set(), set()
        for msg in session.messages:
            if msg.id is not None:
                if msg.id in ids:
                    raise ArchiveError("duplicate_reference_id")
                ids.add(msg.id)
            if msg.index is not None:
                if msg.index in indices:
                    raise ArchiveError("duplicate_reference_position")
                indices.add(msg.index)
            digest = None
            if msg.text is not None:
                size += len(msg.text.encode())
                if size > _MAX_TEXT:
                    raise ArchiveError("archive_too_large")
                cleaned, _ = sanitize_turn_text(msg.role, msg.text)
                body = redact_sensitive_text(cleaned)[0].strip()
                if body:
                    digest = hashlib.sha256(body.encode()).hexdigest()
            result.turns[provider].append(
                _Turn(
                    sid,
                    msg.id,
                    _Evidence(msg.role, digest, msg.at, msg.index),
                    "active",
                    f"{sid}:{msg.id}" if msg.id else None,
                )
            )
    return result


def parse_coverage_file(path: Path) -> ArchiveResult | _Reference:
    with archive_documents(path) as documents:
        first = next(documents)
        if isinstance(first, dict) and first.get("schema") == REFERENCE_SCHEMA:
            if any(True for _ in documents):
                raise ArchiveError("mixed_reference")
            return _parse_reference(first)
        return _read(chain((first,), documents), None, "auto", compare=True)


def check_file(data_dir: Path, path: Path) -> dict:
    """Describe the selected file without attaching a writer, creating or upgrading a Hub."""
    from contextlib import closing

    from .archive import VISIBLE_SCHEMA

    result = parse_coverage_file(path)
    if isinstance(result, ArchiveResult):
        stats = {
            "type": VISIBLE_SCHEMA if result.warnings.get("visible_page_only") else "archive",
            "providers": result.providers,
            "sessions": result.sessions,
            "turns": len(result.events),
            "roles": dict(Counter(e.context["role"] for e in result.events)),
            "recorded_times": sum(e.context.get("timestamp_status") == "recorded" for e in result.events),
            "native_ids": sum(e.context.get("identity_source") == "native" for e in result.events),
            "attachments": sum(e.context.get("attachment_count", 0) for e in result.events),
            "truncated": sum(bool(e.context.get("truncated")) for e in result.events),
            "warnings": dict(result.warnings),
        }
    else:
        turns = [t for values in result.turns.values() for t in values]
        stats = {
            "type": REFERENCE_SCHEMA,
            "providers": sorted(result.turns.keys() | result.session_only.keys()),
            "sessions": sum(map(len, result.session_only.values())) + sum(
                len({t.session for t in group}) for group in result.turns.values()
            ),
            "turns": len(turns),
            "roles": dict(Counter(t.evidence.role for t in turns)),
            "recorded_times": sum(t.evidence.at is not None for t in turns),
            "native_ids": sum(t.mid is not None for t in turns),
        }
    stats["status"] = "file_only"
    if not (data_dir / "hub.sqlite3").is_file():
        return stats
    with closing(HubStore(data_dir, read_only=True)) as store, store.read_snapshot() as db:
        required = {
            "raw_events": {"id", "source", "connector", "source_id", "deleted", "valid_until", "event_json"},
            "ai_turn_aliases": {"alias_hash", "raw_id"},
            "ai_withdrawn_keys": {"source_hash"},
        }
        for table, columns in required.items():
            present = {row[0] for row in db.execute("SELECT name FROM pragma_table_info(?)", (table,))}
            if not columns <= present:
                return stats
        stats.update(status="compared", comparison=archive_coverage(store, result))
    return stats


def _archive_reference(result: ArchiveResult) -> _Reference:
    ref = _Reference()
    for provider, sid in result.scope.session_only:
        ref.session_only[provider].add(sid)
    known_prefix = {}
    for (provider, sid, mid), gap in result.scope.gaps.items():
        # The file does not prove whether the flat field was a displayed
        # turn. Keep the possible message, but do not infer absolute ranks.
        if gap.branch == "active":
            known_prefix[provider, sid] = min(
                known_prefix.get((provider, sid), gap.prefix), gap.prefix
            )
        ref.turns[provider].append(
            _Turn(
                sid,
                mid if gap.native else None,
                _Evidence(gap.role, None, gap.at, None),
                gap.branch,
                f"{sid}:{mid}",
            )
        )
    positions = Counter()
    previous = {}
    broken = set()
    for event in result.events:
        ctx = event.context
        provider = ctx["provider"]
        sid = ctx["session_id"] if ctx.get("thread_id_source") != "synthetic" else None
        mid = ctx["message_id"] if ctx.get("identity_source") == "native" else None
        at = event.t_start if ctx.get("timestamp_status") == "recorded" else None
        branch = ctx.get("branch_status", "unknown")
        # Archive indices include alternate branches. Only visible turns
        # on a proven active path have comparable absolute positions.
        index = None
        if branch == "active":
            # Separate exports can select different children of the same
            # parent. Concatenating their active paths invents an order.
            if ctx.get("parent_message_id") != previous.get((provider, sid)):
                broken.add((provider, sid))
            previous[provider, sid] = ctx["message_id"]
            limit = known_prefix.get((provider, sid))
            if limit is None or positions[provider, sid] < limit:
                index = positions[provider, sid]
            positions[provider, sid] += 1
        ref.turns[provider].append(
            _Turn(
                sid,
                mid,
                _Evidence(ctx["role"], event.content["source_hash"], at, index),
                branch,
                event.provenance.source_id,
            )
        )
    if broken:
        for provider, turns in ref.turns.items():
            for turn in turns:
                if turn.branch == "active" and (provider, turn.session) in broken:
                    turn.branch = "unknown"
                    turn.evidence.index = None
    return ref


def _key(connector: str, source_id: str) -> str:
    return hashlib.sha256((connector + "\n" + source_id).encode()).hexdigest()


def _counts(reference: int, web: int, overlap: int) -> dict[str, int]:
    return {
        "reference": reference,
        "web": web,
        "matched": overlap,
        "export_only": reference - overlap,
        "web_only": web - overlap,
    }


def _web_evidence(ctx: dict, digest: str | None) -> tuple[str | None, _Evidence] | None:
    proof = web_proof(ctx, source_hash=digest)
    if not proof:
        return None
    timestamp = proof.get("web_timestamp_ms")
    status = proof.get("web_timestamp_status")
    source = proof.get("web_timestamp_source")
    if (
        status != "recorded"
        or source not in ("web_dom", "web_rendered", "web_legacy")
        or type(timestamp) is not int
        or not 100_000_000_000 <= timestamp < 253_402_300_800_000
    ):
        timestamp = None
    # Reconciled archive fields belong to the archive. In particular,
    # earlier versions saved only a web ID and timestamp, not a web body.
    digest = proof.get("web_source_hash") if proof.get("web_truncated") is False else None
    index = proof.get("web_turn_index")
    if type(index) is not int or index < 0:
        index = None
    return proof.get("web_message_id"), _Evidence(
        ctx["role"], digest, timestamp, index, "conflict" in (status, source)
    )


def _check_pair(ref: _Evidence, web: _Evidence, counts: Counter, active: bool) -> None:
    counts["role_checked"] += 1
    if ref.role != web.role:
        counts["role_mismatch"] += 1
        return
    counts["matched"] += 1
    counts["matched_undated"] += web.at is None
    verified = active
    for field_name, expected, observed in (
        ("body", ref.digest, web.digest),
        ("time", ref.at, web.at),
        ("order", ref.index, web.index),
    ):
        if expected is None or observed is None:
            verified = False
            continue
        counts[field_name + "_checked"] += 1
        # Some native exports preserve only whole seconds.
        mismatch = abs(expected - observed) > 1000 if field_name == "time" else expected != observed
        if mismatch:
            counts[field_name + "_mismatch"] += 1
            verified = False
    counts["verified"] += verified


def _site(db, provider: str, ref: _Reference, withdrawn: set[str], at: int) -> dict:
    connector = "chat-history/" + provider
    web_sessions, file_sessions = set(), set(ref.session_only[provider])
    web, reference = {}, {}
    stored, excluded, ambiguous = set(), set(), set()
    positions = Counter()
    counts = Counter(
        matched=0,
        stored_archive_only=0,
        web_undated=0,
        matched_undated=0,
        export_undated=0,
        web_without_id=0,
        export_without_id=0,
        alternate=0,
        withdrawn=0,
        unknown_branch=0,
        role_checked=0,
        role_mismatch=0,
        body_checked=0,
        body_mismatch=0,
        time_checked=0,
        time_mismatch=0,
        time_conflict=0,
        order_checked=0,
        order_mismatch=0,
        order_conflict=0,
        verified=0,
        ambiguous_web_id=0,
    )
    # Read only the web metadata and the existing sanitized content digest.
    # No body, preview, blob, FTS or title comparison is necessary.
    rows = db.execute(
        """SELECT source_id, deleted, valid_until,
                  json_extract(event_json,'$.context') AS ctx,
                  json_extract(event_json,'$.content.source_hash') AS digest
             FROM raw_events WHERE source='ai_chat' AND connector=?""",
        (connector,),
    )
    for row in rows:
        source = _key(connector, row["source_id"])
        if row["deleted"] or (row["valid_until"] is not None and row["valid_until"] <= at):
            withdrawn.add(source)
            continue
        if source in withdrawn:
            continue
        ctx = json.loads(row["ctx"] or "{}")
        if not isinstance(ctx, dict):
            raise ValueError("invalid local evidence")
        if ctx.get("capture_method") not in ("web_dom", "archive"):
            continue
        sid = ctx.get("native_session_id")
        if not sid or ctx.get("role") not in ("user", "assistant"):
            raise ValueError("invalid local evidence")
        if ctx["capture_method"] == "archive" and ctx.get("identity_source") == "native":
            stored.add((sid, ctx["message_id"], ctx["role"]))
        observation = _web_evidence(ctx, row["digest"])
        if observation is None:
            continue
        mid, evidence = observation
        if not mid:
            counts["web_without_id"] += 1
            web_sessions.add(sid)
            if evidence.index is not None:
                positions[sid, evidence.index] += 1
            continue
        key = sid, mid
        if key in web:
            ambiguous.add(key)
        web[key] = evidence

    for turn in ref.turns[provider]:
        key = turn.session, turn.mid
        if turn.source_id and _key(connector, turn.source_id) in withdrawn:
            counts["withdrawn"] += 1
            excluded.add(key)
            continue
        if turn.branch == "alternate":
            counts["alternate"] += 1
            excluded.add(key)
            continue
        counts["unknown_branch"] += turn.branch == "unknown"
        if turn.session:
            file_sessions.add(turn.session)
        if not turn.mid or not turn.session:
            counts["export_without_id"] += 1
            continue
        reference[key] = turn
        counts["export_undated"] += turn.evidence.at is None

    for sid, mid in list(web):
        if (sid, mid) in excluded or _key(connector, f"{sid}:{mid}") in withdrawn:
            del web[sid, mid]
            continue
        web_sessions.add(sid)
        if web[sid, mid].index is not None:
            positions[sid, web[sid, mid].index] += 1
        if (sid, mid) in ambiguous:
            counts["ambiguous_web_id"] += 1
            del web[sid, mid]
            continue
        counts["web_undated"] += web[sid, mid].at is None
        counts["time_conflict"] += web[sid, mid].conflict
    for key, turn in reference.items():
        if key in web:
            # Native identities survive a branch switch or a stale window.
            # Two surviving rows at one position cannot both prove order.
            if positions[turn.session, web[key].index] > 1:
                counts["order_conflict"] += 1
                web[key].index = None
            _check_pair(turn.evidence, web[key], counts, turn.branch == "active")
        elif (*key, turn.evidence.role) in stored:
            counts["stored_archive_only"] += 1

    counts["visible_reference"] = len(reference) + counts["export_without_id"]
    return {
        "sessions": _counts(
            len(file_sessions), len(web_sessions), len(file_sessions & web_sessions)
        ),
        "messages": {**counts, **_counts(len(reference), len(web), counts["matched"])},
    }


def _recall(summary: dict) -> dict:
    def ratio(value, total):
        return value / total if total else None

    sessions, messages = summary["sessions"], summary["messages"]
    return {
        "sessions": ratio(sessions["matched"], sessions["reference"]),
        "messages": ratio(messages["matched"], messages["reference"]),
        "verified": ratio(messages["verified"], messages["visible_reference"]),
    }


def archive_coverage(store: HubStore, result: ArchiveResult | _Reference) -> dict:
    """Return anonymous totals only. No IDs, titles, message bodies or hashes leave here."""
    archive = isinstance(result, ArchiveResult)
    ref = _archive_reference(result) if archive else result
    providers = sorted(ref.turns.keys() | ref.session_only.keys())
    at = now_ms()
    with store._tx(False) as db:
        withdrawn = {row[0] for row in db.execute("SELECT source_hash FROM ai_withdrawn_keys")}
        withdrawn.update(
            row[0]
            for row in db.execute(
                """SELECT a.alias_hash FROM ai_turn_aliases a JOIN raw_events r ON a.raw_id=r.id
               WHERE r.deleted=1 OR r.valid_until<=?""",
                (at,),
            )
        )
        by_provider = {site: _site(db, site, ref, withdrawn, at) for site in providers}
    totals = {}
    for unit in ("sessions", "messages"):
        total = Counter()
        for report in by_provider.values():
            total.update(report[unit])
        totals[unit] = dict(total)
    for report in by_provider.values():
        report["recall"] = _recall(report)
    report = {
        "providers": providers,
        "files": result.files if archive else 1,
        "warnings": dict(result.warnings) if archive else {},
        "reference_type": "archive" if archive else REFERENCE_SCHEMA,
        "by_provider": by_provider,
        "recall": _recall(totals),
        **totals,
    }
    if archive and result.warnings.get("visible_page_only"):
        from .web_capture import preview_manual_file

        report["manual_file"] = preview_manual_file(store, result.events)
    elif archive:
        scope = result.scope
        attachment_only = sum(gap.attachment_only for gap in scope.gaps.values())
        report["archive_scope"] = {
            "records": scope.records,
            "empty_records": scope.empty_records,
            "nodes": scope.nodes,
            "body_turns": len(result.events),
            "attachment_only": attachment_only,
            "ambiguous_body": len(scope.gaps) - attachment_only,
        }
    return report
