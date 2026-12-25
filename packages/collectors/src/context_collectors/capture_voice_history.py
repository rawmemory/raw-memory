"""Owner-only comparison of retained sync receipts. Never visit a cloud path."""

from __future__ import annotations

import json
import sqlite3
import string
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from .capture_audit import _check

MAX_CURSOR = 64 * 1024
_ASCII_FOLD = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
_MAX_BYTES = 64 * 1024**2
_COUNTERS = (
    "checked", "invalid", "duplicate", "unknown", "silence", "superseded",
    "no_transcript", "conflicts", "eligible", "matched", "deleted", "unmatched", "truncated",
)


def _unique(pairs: list) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _invalid_number(_literal: str) -> None:
    raise ValueError


def recording_id(value: object) -> str:
    """Match the archive's NOCASE collation, which only folds ASCII."""
    if (
        not isinstance(value, str) or not 1 <= len(value) <= 512
        or value.strip() != value or not value.isprintable()
    ):
        raise ValueError
    return value.translate(_ASCII_FOLD)


def receipt(encoded: bytes) -> dict:
    parsed = json.loads(encoded, object_pairs_hook=_unique, parse_constant=_invalid_number)
    if not isinstance(parsed, dict):
        raise ValueError
    return parsed


def _outcome(identity: str, cur: dict) -> str:
    flags = cur.keys() & {"has_transcript", "dedup_superseded_by", "skipped"}
    if not flags:
        return "unknown"
    if len(flags) != 1:
        raise ValueError
    if "has_transcript" in flags and type(cur["has_transcript"]) is bool:
        return "eligible" if cur["has_transcript"] else "no_transcript"
    if cur.get("skipped") == "silence_vad":
        return "silence"
    if "dedup_superseded_by" in flags and recording_id(cur["dedup_superseded_by"]) != identity:
        return "superseded"
    raise ValueError


def history(
    root: Path, db: sqlite3.Connection, known: dict[str, int], limit: int, observe: Callable[[str, str], None],
) -> dict[str, int] | None:
    """A checkpoint has no reliable recording date. Keep it out of the dated inbox sample.

    Use SQLite to filter receipt keys. Never interpret their contents as paths.
    Each recording contributes once. Disagreement with any other observation
    withholds that recording from the positive-transcript denominator.
    """
    counts = Counter(dict.fromkeys(_COUNTERS, 0))
    unique: dict[str, str] = {}
    ambiguous = set()
    remaining = _MAX_BYTES
    rows = db.execute(
        """SELECT CASE WHEN length(CAST(cursor_json AS BLOB)) <= ? THEN CAST(cursor_json AS BLOB) END
           FROM collector_checkpoints WHERE collector='audio' AND source_key GLOB 'icloud:*'
           ORDER BY source_key LIMIT ?""",
        (MAX_CURSOR, limit + 1),
    )
    for index, (raw,) in enumerate(rows):
        if index % 64 == 0:
            _check(root, "voice")
        if index >= limit or (raw and len(raw) > remaining):
            counts["truncated"] = 1
            break
        counts["checked"] += 1
        remaining -= len(raw or b"")
        try:
            cur = receipt(raw or b"")
            identity = recording_id(cur.get("recording_id"))
        except (ValueError, TypeError, RecursionError, OverflowError):
            counts["invalid"] += 1
            continue
        try:
            outcome = _outcome(identity, cur)
        except ValueError:
            ambiguous.add(identity)
            counts["invalid"] += 1
            continue
        if outcome == "eligible":
            observe(identity, cur["recording_id"])
        prior = unique.get(identity)
        if prior is not None:
            counts["duplicate"] += 1
            if prior != outcome:
                outcome = "conflicts"
        unique[identity] = outcome
    for identity, outcome in unique.items():
        if identity in ambiguous:
            outcome = "conflicts"
        counts[outcome] += 1
        if outcome == "eligible":
            deleted = known.get(identity)
            counts["unmatched" if deleted is None else "deleted" if deleted else "matched"] += 1
    return dict(counts) if counts["checked"] or counts["truncated"] else None
