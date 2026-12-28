"""Source comparisons for one explicitly selected local chat provider.

Read only files with stable collector checkpoints. Project markers, secondary
workspace databases, cloud exports and unrelated sources are outside this
audit. Only the owner sees totals. No opaque identities leave this process
except the digests exchanged with local Codex readers.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import stat
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NamedTuple, get_args

from context_hub.atomic_io import read_regular_bytes_bounded
from context_hub.intake_boundary import masked_identity, protect_capture
from context_hub.local_turns import occurrence_id
from context_hub.models import RawEventIn
from context_hub.raw_log import native_key

from . import capture_audit as audit
from . import capture_codex_files
from .ai_chat import AIChatCollector, parsers
from .ai_chat.collector import _CODEX_SESSION_UUID_RE
from .runtime import read_incremental_jsonl

ChatProvider = Literal[
    "codex", "antigravity", "antigravity_cli", "claude", "cursor", "opencode", "gemini_cli",
    "workbuddy", "qclaw", "deepseek",
]
PROVIDERS = get_args(ChatProvider)
_DATABASES = ("cursor", "opencode")
_ALIASES = {"gemini_cli": "gemini", "deepseek": "deepseek-harness", "antigravity_cli": "antigravity-cli"}
_METRICS = ("fully_matched", "body_matched", "role_matched", "time_matched",
            "order_compared", "order_matched")
Job = tuple[int, int, int, Path]


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _key(connector: str, sid: str) -> str:
    # Use the same channel-scoped identity as L0 withdrawals. Workers still
    # return only a digest, even when no indexed row survives a cold rebuild.
    return native_key({"source": "ai_chat", "provenance": {
        "connector": connector, "source_id": masked_identity(sid),
    }})


def _body_proof(turn: RawEventIn) -> str | list[str]:
    """An older unmasked body or the *same* protected edition can match.

    Two key rotations can yield identical display text. Check the edition as
    well and keep all source material out of the comparison worker's reply.
    """
    text = turn.content["text"]
    original = _digest(text)
    if masked_identity(text) == text:
        return original
    payload = turn.model_dump(mode="json")
    protect_capture(payload)
    return [
        original, _digest(payload["content"]["text"]),
        _digest(payload["provenance"]["content_hash"]),
    ]


def fact(turn: RawEventIn) -> list:
    """Single internal representation for serial and parallel comparisons."""
    ctx = turn.context
    return [
        _key(turn.provenance.connector, turn.provenance.source_id), turn.t_start,
        bool(ctx.get("is_subagent")), turn.actor in ("user", "self", "owner"),
        _body_proof(turn), ctx["role"], ctx.get("source_order"),
    ]


@dataclass(frozen=True, slots=True)
class _Entry:
    deleted: int
    at: int
    body: str | None
    role: str | None
    order: int | None
    edition: str | None = None
    source_status: str = "other"

    def matches(self, proof: str | list[str]) -> bool:
        if isinstance(proof, str):
            return self.body == proof
        original, masked, edition = proof
        return self.body == original or (self.body == masked and self.edition == edition)


def _index(
    db: sqlite3.Connection, connector: str, start: int, end: int, unavailable: dict[str, str],
) -> tuple[dict[str, _Entry], set[int]]:
    known, dates = {}, set()
    # Compare the indexed text or the stored blob pointer. The separate L0
    # integrity check proves that the referenced blob can actually be opened.
    for row in db.execute(
        """SELECT source_id,t_start,deleted,
                  CASE WHEN deleted=0 THEN body_blob_sha256 END,
                  CASE WHEN deleted=0 AND body_blob_sha256 IS NULL THEN body_text END,
                  CASE WHEN deleted=0 THEN json_extract(event_json,'$.context.role') END,
                  CASE WHEN deleted=0 THEN json_extract(event_json,'$.context.source_order') END,
                  CASE WHEN deleted=0 THEN json_extract(event_json,'$.provenance.content_hash') END
             FROM raw_events WHERE source='ai_chat' AND kind='chat_turn'
              AND connector=? AND t_start BETWEEN ? AND ?
              AND (deleted=1 OR valid_until IS NULL OR valid_until>?)""",
        (connector, start, end, time.time_ns() // 1_000_000),
    ):
        sid, stamp, deleted, blob, inline, role, order, edition = row
        if isinstance(sid, str):
            digest = blob or (_digest(inline) if isinstance(inline, str) else None)
            state = unavailable.get(sid.partition(":")[0].lower(), "other") if unavailable else "other"
            known[_key(connector, sid)] = _Entry(
                deleted, stamp, digest, role, order, _digest(edition) if isinstance(edition, str) else None, state,
            )
        if not deleted:
            dates.add(stamp)
    # A restored withdrawal has no raw_events row or reliable date. Preserve
    # the active index when present and never infer a date from a tombstone.
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='replay_tombstones'").fetchone():
        withdrawn = _Entry(1, 0, None, None, None)
        for (key,) in db.execute("SELECT key FROM replay_tombstones"):
            known.setdefault(key, withdrawn)
    return known, dates


def _files(collector: AIChatCollector, provider: str, stats: Counter) -> list[Job]:
    paths = collector.paths
    if provider == "codex":
        return collector._scan_codex_entries()[0]
    if provider in ("antigravity", "antigravity_cli"):
        entries, _ = collector._scan_antigravity_entries(cli=provider == "antigravity_cli")
        return [(m, i, n, f) for m, i, n, _, f in entries]
    if provider == "gemini_cli":
        return collector._scan_gemini_cli_entries()[0]
    if provider in _DATABASES:
        path = paths.cursor_global_db if provider == "cursor" else paths.opencode_db
        if path is None:
            return []
        try:
            if audit._has_symlink(path, ("", "-journal", "-wal", "-shm")):
                stats["read_errors"] += 1
            elif path.is_file() and collector._db_within_since_days(path):
                st = path.lstat()
                if not stat.S_ISREG(st.st_mode):
                    stats["read_errors"] += 1
                else:
                    return [(st.st_mtime_ns, st.st_ino, st.st_size, path)]
        except OSError:
            stats["read_errors"] += 1
        return []
    root = {
        "workbuddy": paths.workbuddy_dir, "qclaw": paths.qclaw_dir,
        "claude": paths.claude_projects, "deepseek": paths.deepseek_dir,
    }[provider]
    return collector._scan_suffix_entries(root, (".jsonl",))[0]


def _enrolled(
    root: Path, db: sqlite3.Connection, collector: AIChatCollector, provider: str, stats: Counter,
    start: int,
) -> tuple[list[Job], dict[Path, tuple], dict[str, str]]:
    jobs, signatures = [], {}
    files = _files(collector, provider, stats)
    stats["files"] = len(files)
    if provider == "codex":
        stats["archived_files"] = sum(collector._archived_codex(j[3]) for j in files)
        stats["active_files"] = len(files) - stats["archived_files"]
        stats["compressed_files"] = sum(j[3].suffix in (".zst", ".zstd") for j in files)
    for index, job in enumerate(files):
        if index % 128 == 0:
            audit._check(root, collector.name)
        mtime, inode, size, path = job
        checkpoint = audit._position(db, collector.name, f"{provider}:{path}")
        if checkpoint is None:
            stats["untracked"] += 1
            continue
        meta = dict(checkpoint)
        wal = {}
        try:
            if provider in _DATABASES:
                fresh = _fresh(path)
                signatures[path] = fresh
                meta["cursor"] = json.loads(meta.get("cursor_json") or "{}")
                if not isinstance(meta["cursor"], dict):
                    raise ValueError
                wal = {"wal_ino": fresh[3], "wal_size": fresh[4], "wal_mtime_ns": fresh[5]}
            if not audit._same_file(job) or not collector._stat_matches_checkpoint(
                meta, inode=inode, file_size=size, mtime_ns=mtime, **wal,
                require_full_offset=provider not in (*_DATABASES, "gemini_cli"),
            ):
                stats["pending_or_changed"] += 1
                continue
        except (OSError, ValueError, TypeError):
            stats["read_errors"] += 1
            continue
        jobs.append(job)
    keys = {f"{provider}:{job[3]}" for job in files}
    unseen = audit._unseen(db, collector.name, provider, keys, start)
    enrolled = {job[3] for job in jobs}
    if provider == "codex":
        capture_codex_files.classify(root, db, enrolled, unseen, stats)
    if unseen:
        stats["previously_tracked_unseen"] = len(unseen)
    unavailable = {}
    if provider == "codex":
        # Classify the reverse direction too. A matching UUID in the basename
        # is a hint only. Never resolve or open paths retrieved from SQLite.
        for key in unseen:
            if match := _CODEX_SESSION_UUID_RE.search(key.rpartition("/")[2]):
                unavailable[match[1].lower()] = "unseen_session"
        for _, _, _, path in files:
            if match := _CODEX_SESSION_UUID_RE.search(path.name):
                if path in enrolled:
                    unavailable[match[1].lower()] = "enrolled_session"
                else:
                    unavailable[match[1].lower()] = "pending_session"
    return jobs, signatures, unavailable


def _fresh(path: Path) -> tuple:
    if not audit._available_database(path):
        raise OSError
    fresh = AIChatCollector._db_freshness(path)
    if fresh is None:
        raise OSError
    return fresh


def _transcript(root: Path, name: str, path: Path, size: int):
    """Drain complete lines with the collector's normal batch and state semantics."""
    previous, state = None, {}
    while True:
        audit._check(root, "ai_chat")
        batch = read_incremental_jsonl(path, previous)
        if batch.file_size != size:
            raise FileNotFoundError
        rows = batch.records
        if name in ("antigravity", "antigravity_cli"):
            turns, state = parsers.parse_antigravity_records(
                rows, conversation_id=path.parents[2].name, path=path, state=state,
                cli=name == "antigravity_cli",
            )
        elif name == "claude":
            turns, state = parsers.parse_claude_code_records(rows, path=path, state=state)
        elif name == "deepseek":
            turns, state = parsers.parse_deepseek_records(rows, path=path, state=state)
        else:
            turns, state = parsers.parse_workbuddy_or_qclaw_records(name, rows, path=path, state=state)
        errors = batch.skipped_errors + int(state.pop("malformed", 0))
        yield turns, errors, 0
        if batch.next_offset == size:
            return
        if batch.next_offset <= (previous or {}).get("byte_offset", 0):
            raise EOFError
        previous = {
            "inode": batch.inode, "file_size": size, "mtime_ns": batch.mtime_ns,
            "byte_offset": batch.next_offset, "cursor": {"line_no": batch.next_line_no},
        }


def _batches(root: Path, provider: str, job: Job):
    _, _, size, path = job
    if provider == "gemini_cli":
        # No need to read .project_root for this comparison.
        raw_bytes, st = read_regular_bytes_bounded(
            path, max_bytes=parsers.MAX_JSON_OR_JSONL_BYTES
        )
        if st.st_size != size:
            raise FileNotFoundError
        yield parsers.parse_gemini_export(json.loads(raw_bytes)), 0, 0
    elif provider in _DATABASES:
        copy_meta: dict[str, object] = {}

        def _read_snapshot(snapshot: sqlite3.Connection) -> tuple[list[RawEventIn], int]:
            if copy_meta.get("wal_copy_failed"):
                raise EOFError("SQLite WAL snapshot incomplete")
            snapshot.execute("PRAGMA query_only = ON")
            if stop := audit._stop.get():
                snapshot.set_progress_handler(stop.is_set, 4096)

            def _check_cancel() -> None:
                audit._check(root, "ai_chat")

            _check_cancel()
            with parsers.sqlite_chat_progress({}) as progress:
                if provider == "cursor":
                    turns, _ = parsers.parse_cursor_db(
                        path, workspaces_dir=None, conn=snapshot, check_cancel=_check_cancel,
                    )
                else:
                    turns, _ = parsers.parse_opencode_db(
                        path, conn=snapshot, check_cancel=_check_cancel,
                    )
            _check_cancel()
            return turns, progress.get("pending_bodies", 0)

        turns, pending_bodies = audit._snapshot_sqlite_run(path, _read_snapshot, meta=copy_meta)
        yield turns, 0, pending_bodies
    else:
        yield from _transcript(root, provider, path, size)


def _stable(job: Job, signatures: dict[Path, tuple]) -> bool:
    path = job[3]
    return audit._same_file(job) and (path not in signatures or _fresh(path) == signatures[path])


def _others(
    root: Path, jobs: list[Job], start: int, end: int, provider: str, connector: str,
    signatures: dict[Path, tuple],
):
    for job in jobs:
        audit._check(root, "ai_chat")
        try:
            if not _stable(job, signatures):
                yield "changed_during_read"
                continue
            facts = []
            malformed = pending = missing_clock = 0
            for turns, errors, missing in _batches(root, provider, job):
                malformed += errors
                pending += missing
                for turn in turns:
                    if turn.provenance.connector != connector or turn.kind != "chat_turn":
                        raise ValueError
                    if turn.t_start <= 0:
                        missing_clock += 1
                    elif start <= turn.t_start <= end:
                        entry = fact(turn)
                        if (
                            provider in ("antigravity", "antigravity_cli")
                            and turn.context.get("role") == "user"
                            and turn.provenance.source_id.rpartition(":")[2].startswith("step-")
                        ):
                            entry.append(_key(connector, occurrence_id(turn.provenance.source_id, turn.t_start)))
                        facts.append(entry)
            yield malformed, facts, pending, missing_clock
        except audit._Blocked:
            raise
        except EOFError:
            yield "incomplete_read"
        except FileNotFoundError:
            yield "changed_during_read"
        except Exception:
            # Propagate cancellation/pause (e.g. sqlite3.OperationalError from progress handler).
            audit._check(root, "ai_chat")
            # Neither parser exceptions nor source paths are owner results.
            yield "read_errors"


def _resolve_echoes(entries: list, known: dict[str, _Entry]) -> None:
    """An exact prior wire receipt can account for a later duplicate in the same rollout."""
    for entry in entries:
        if len(entry) != 8:
            continue
        copies = entry.pop()
        if entry[0] in known:
            # An indexed native ID takes precedence, including a tombstone.
            # Two ID-less copies can share the same ID but differ in line order.
            copies = [copy for copy in copies if copy[0] == entry[0]]
        matches = []
        for key, stamp, order in copies:
            row = known.get(key)
            if row and (
                (row.deleted and row.at in (0, stamp))
                or (row.matches(entry[4]) and (row.at, row.role, row.order) == (stamp, entry[5], order))
            ):
                matches.append((key, stamp, order))
        # Two earlier wire lines can carry one withdrawn ID. A tombstone
        # identifies the turn, never a source line or another timestamp.
        if len(matches) == 1 or (
            matches and known[matches[0][0]].deleted and len({m[:2] for m in matches}) == 1
        ):
            entry[0], entry[1], entry[6] = matches[0]


class _Observation(NamedTuple):
    at: int
    body: str | list[str]
    role: str
    order: int | None
    subagent: bool
    owner: bool
    reused: bool


CONFLICT_FIELDS = (
    "conflicting_body", "conflicting_time", "conflicting_role", "conflicting_order",
    "conflicting_scope", "conflict_one_receipt", "conflict_without_receipt", "conflict_withdrawn",
    "conflict_both_receipts",
    "conflict_same_assistant_text", "conflict_newer_occurrence_stored",
)


def _conflict_details(prior: _Observation, current: _Observation, row: _Entry | None, stats: Counter) -> None:
    """Classify the first disagreement for a key. Do not rescore either occurrence."""
    stats["conflicting_time"] += int(current.at != prior.at)
    stats["conflicting_body"] += int(current.body != prior.body)
    stats["conflicting_role"] += int(current.role != prior.role)
    stats["conflicting_order"] += int(current.order != prior.order)
    stats["conflicting_scope"] += int(current[4:] != prior[4:])
    if current.role == prior.role == "assistant" and current.body == prior.body:
        stats["conflict_same_assistant_text"] += 1
    if row and row.deleted:
        stats["conflict_withdrawn"] += 1
        return
    matches = sum(
        1 for item in (prior, current) if row and row.matches(item.body)
        and (row.role, row.at, row.order) == (item.role, item.at, item.order)
    )
    stats[("conflict_without_receipt", "conflict_one_receipt", "conflict_both_receipts")[matches]] += 1
    if matches == 1 and row and row.at == max(prior.at, current.at) and prior.at != current.at:
        stats["conflict_newer_occurrence_stored"] += 1


def _accept(
    entries: list, known: dict[str, _Entry], dates: set[int], seen: dict[str, _Observation],
    repeats: dict[str, int | None], stats: Counter, counts: Counter, deferred: list | None = None,
) -> None:
    for entry in entries:
        key, stamp, sub, owner, digest, role, order, *alternate = entry
        row = known.get(key)
        # The original user step may be in a different tracked transcript.
        # Let its matching timestamp claim the primary ID first. A lone
        # timestamp mismatch must still surface as a fidelity gap.
        if (deferred is not None and alternate and row and row.at and row.at != stamp
                and alternate[0] not in known and key not in seen):
            deferred.append(entry)
            continue
        previous = seen.get(key)
        reused = bool(alternate) and (
            alternate[0] in known or (previous is not None and previous.at != stamp and previous.role == "user")
        )
        if reused:
            key = alternate[0]
            row = known.get(key)
        observed = _Observation(stamp, digest, role, order, sub, owner, reused)
        if key in seen:
            # Keep the first timestamp for routing independent user steps
            # even when revisions conflict. Only repeated keys need state.
            copies = repeats.get(key, 0)
            if copies is None:
                continue
            prior = seen[key]
            if prior == observed:
                repeats[key] = copies + 1
                stats["duplicate"] += 1
            else:
                # Remove the original score and any copies already counted.
                old_stats, old_counts = Counter(), Counter()
                _score(prior, row, dates, old_stats, old_counts)
                stats.subtract(old_stats)
                counts.subtract(old_counts)
                stats["identity_conflicts"] += 1
                _conflict_details(prior, observed, row, stats)
                stats["duplicate"] -= copies
                repeats[key] = None
            continue
        seen[key] = observed
        _score(observed, row, dates, stats, counts)


def _score(
    entry: _Observation, row: _Entry | None, dates: set[int], stats: Counter, counts: Counter,
) -> None:
    if entry.reused:
        stats["reused_steps"] += 1
    result = audit._record(counts, row.deleted if row else None, entry.at in dates)
    if entry.subagent:
        stats["subagent"] += 1
        stats["subagent_unmatched"] += int(result == "unmatched")
    elif entry.owner and result == "unmatched":
        stats["owner_unmatched"] += 1
    if result != "matched" or row is None:
        return
    same_body = row.matches(entry.body)
    stats["body_matched"] += int(same_body)
    stats["role_matched"] += int(row.role == entry.role)
    stats["time_matched"] += int(row.at == entry.at)
    stats["fully_matched"] += int(same_body and (row.at, row.role) == (entry.at, entry.role))
    if type(row.order) is int and type(entry.order) is int:
        stats["order_compared"] += 1
        stats["order_matched"] += int(row.order == entry.order)


INDEX_ONLY_BUCKETS = ("indexed_only_unseen_session", "indexed_only_pending_session", "indexed_only_other")


def verify_index_only_counts(stats: dict[str, int]) -> None:
    """An enrolled session is a hint within 'other', never a fourth bucket."""
    if (stats.get("indexed_only_turns", 0) != sum(stats.get(k, 0) for k in INDEX_ONLY_BUCKETS)
            or stats.get("indexed_only_enrolled_session", 0) > stats.get("indexed_only_other", 0)):
        raise ValueError


def compare(
    root: Path, db: sqlite3.Connection, start: int, end: int, days: int, provider: str,
    factory: Callable[..., AIChatCollector],
) -> dict:
    collector = factory(since_days=days)
    if provider not in collector.paths.enabled_providers:
        raise audit._Blocked
    stats = Counter(dict.fromkeys(_METRICS, 0), compared=0)
    counts = audit._counts()
    connector = "chat-history/" + _ALIASES.get(provider, provider)
    # Checkpoints and indexed rows must share a snapshot. Materialize them
    # before parsing the source files so the WAL can be checkpointed meanwhile.
    db.execute("BEGIN")
    try:
        jobs, signatures, unavailable = _enrolled(root, db, collector, provider, stats, start)
        known, dates = _index(db, connector, start, end, unavailable) if jobs or unavailable else ({}, set())
    finally:
        db.rollback()
    seen = {}
    repeats = {}
    deferred = []
    receipts = (
        audit._receipts(root, jobs, start, end) if provider == "codex"
        else _others(root, jobs, start, end, provider, connector, signatures)
    )
    for job, receipt in zip(jobs, receipts, strict=True):
        # Recheck after any wait for preceding files. Do not count stale input.
        try:
            if receipt == "changed_during_read" or not _stable(job, signatures):
                stats["changed_during_read"] += 1
                continue
        except OSError:
            stats["read_errors"] += 1
            continue
        if isinstance(receipt, str):
            stats[receipt] += 1
            continue
        malformed, facts, pending, missing_clock, *diagnostics = receipt
        stats["compared"] += 1
        stats["malformed_lines"] += malformed
        stats["pending_bodies"] += pending
        stats["invalid_times"] += missing_clock
        if provider == "codex":
            unrecognized, uncertain = diagnostics
            stats["unrecognized_messages"] += unrecognized
            stats["unverified_user_turns"] += uncertain
            _resolve_echoes(facts, known)
        _accept(facts, known, dates, seen, repeats, stats, counts, deferred)
    _accept(deferred, known, dates, seen, repeats, stats, counts)
    for key, row in known.items():
        if not row.deleted and key not in seen:
            stats["indexed_only_turns"] += 1
            stats["indexed_only_" + row.source_status] += 1
            if row.source_status == "enrolled_session":
                # Keep the existing three-way aggregate. The subset has an
                # enrolled UUID and still lacks evidence of this exact turn.
                stats["indexed_only_other"] += 1
    if counts["matched"] != stats["fully_matched"] or stats["order_compared"] != stats["order_matched"]:
        stats["fidelity_gaps"] = counts["matched"] - stats["fully_matched"]
        stats["order_gaps"] = stats["order_compared"] - stats["order_matched"]
    return {
        "unit": "codex_turn" if provider == "codex" else "chat_turn", "provider": provider,
        "counts": dict(counts), "sources": dict(stats),
    }
