"""Compare a user-selected Chat Memo JSONL tree against an existing Hub.

Only Claude Code has a confirmed native ID mapping here. No fuzzy matching,
no dereferencing exported paths and no transcript, title or ID in the result.
The top-level overlaps use comparable IDs. Strict counts include unkeyed
rows and empty sessions. A verified turn needs the same ID, role, body and
millisecond time in a complete, unambiguous, identically ordered session.
Run with python3 scripts/benchmark_ai_chat.py --reference DIR --data-dir DIR.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import time
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

MAX_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class Turn:
    role: str
    digest: bytes | None
    ms: int | None
    seq: int | None
    source_order: int | None = None


def checked(path: Path) -> Path:
    path = path.absolute()
    if ".." in path.parts or any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError
    return path


def open_regular(path: Path):
    fd = os.open(checked(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError
    return os.fdopen(fd, "rb")


def digest(text):
    if isinstance(text, str) and text.strip():
        value = text.strip().replace("\r\n", "\n").replace("\r", "\n")
        return hashlib.sha256(value.encode()).digest()
    return None


def millis(value):
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo:
                return int(dt.timestamp()) * 1000 + dt.microsecond // 1000
        except (ValueError, OverflowError, OSError):
            pass
    return None


def identifier(value):
    return (
        isinstance(value, str)
        and value.strip() == value
        and 0 < len(value) <= 512
        and ":" not in value
    )


def native_message_id(value, metadata):
    # The Claude collector synthesizes line-N when the source UUID is missing.
    return (
        identifier(value)
        and not re.fullmatch(r"line-[0-9]+", value)
        and metadata.get("identity_source") != "synthetic"
        and metadata.get("identitySource") != "synthetic"
    )


def position(value):
    return value if type(value) is int and value >= 0 else None


class DuplicateKey(ValueError):
    pass


def unique_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise DuplicateKey
    return obj


def reference_files(root, counts):
    if checked(root).is_file() and root.suffix.lower() == ".jsonl":
        yield root
        return
    if not root.is_dir():
        raise ValueError

    def fail(exc):
        raise ValueError from exc

    for folder, dirs, files in os.walk(root, followlinks=False, onerror=fail):
        for name in dirs.copy():
            if (Path(folder) / name).is_symlink():
                dirs.remove(name)
                counts["symlinks"] += 1
        for name in files:
            path = Path(folder) / name
            if path.is_symlink():
                counts["symlinks"] += 1
            elif path.suffix.lower() == ".jsonl" and path.is_file():
                yield path
            else:
                counts["other_files"] += 1


def lines(stream, counts):
    while raw := stream.readline(MAX_BYTES + 1):
        if len(raw) > MAX_BYTES:
            while raw and not raw.endswith(b"\n"):
                raw = stream.readline(MAX_BYTES + 1)
            counts["oversized"] += 1
            yield {}
        elif raw.strip():
            try:
                item = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_keys)
                yield item if isinstance(item, dict) else {}
            except DuplicateKey:
                counts["duplicate_key_rows"] += 1
                yield {}
            except (ValueError, RecursionError):
                yield {}


def read_reference(root, counts):
    turns, conflicts = {}, set()
    sessions, partial = set(), set()
    for path in reference_files(root, counts):
        counts["jsonl_files"] += 1
        with open_regular(path) as source:
            rows = lines(source, counts)
            header = next(rows, {})
            sid = header.get("threadId")
            channel = header.get("channelId")
            if channel != "claude-code" or not identifier(sid):
                counts["unsupported_files"] += 1
                skipped = sum(1 for _ in rows)
                # A headerless stream starts with a message. Count it as
                # unidentifiable instead of silently consuming it as metadata.
                if not (identifier(channel) and identifier(sid)) and header.keys() & {
                    "id",
                    "role",
                    "seq",
                    "text",
                }:
                    skipped += 1
                counts["uncompared_rows"] += skipped
                # A recognized different provider is outside the benchmark.
                # A malformed header or missing thread ID cannot certify absence.
                if channel == "claude-code" or not identifier(channel):
                    counts["unidentified_sessions"] += 1
                    counts["unidentified_rows"] += skipped
                continue
            counts["supported_files"] += 1
            sessions.add(sid)
            for row in rows:
                mid, role = row.get("id"), row.get("role")
                if not native_message_id(mid, row) or role not in ("user", "assistant"):
                    counts["uncompared_rows"] += 1
                    counts["unidentified_rows"] += 1
                    partial.add(sid)
                    continue
                key = sid, mid
                turn = Turn(
                    role,
                    digest(row.get("text")),
                    millis(row.get("ts")),
                    position(row.get("seq")),
                )
                if key in conflicts or key in turns:
                    counts["duplicate_rows"] += 1
                    if key not in conflicts and turns[key] != turn:
                        conflicts.add(key)
                        # Keep one unmatched denominator entry, never cherry-pick a duplicate.
                        turns[key] = Turn("conflict", None, None, None)
                    continue
                turns[key] = turn
    counts["conflicting_ids"] = len(conflicts)
    return turns, sessions, partial


def body_digest(data, body, blob):
    if blob is None:
        return digest(body)
    if not isinstance(blob, str) or not re.fullmatch("[0-9a-f]{64}", blob):
        return None
    try:
        with open_regular(data / "blobs" / blob[:2] / (blob + ".txt")) as file:
            raw = file.read(MAX_BYTES + 1)
        if len(raw) <= MAX_BYTES and hashlib.sha256(raw).hexdigest() == blob:
            return digest(raw.decode())
    except (OSError, ValueError):
        pass
    return None


def read_hub(data, counts, reference):
    path = checked(data / "hub.sqlite3")
    if not path.is_file():
        raise ValueError
    for suffix in ("-wal", "-shm", "-journal"):
        side = checked(path.with_name(path.name + suffix))
        if side.exists() and not side.is_file():
            raise ValueError
    # Read the Hub table directly. Do not construct a writable store, trigger
    # migrations or create SQLite sidecars beside an offline database.
    uri = path.as_uri() + "?mode=ro"
    wal, shm = Path(str(path) + "-wal"), Path(str(path) + "-shm")
    if not wal.exists():
        uri += "&immutable=1"
    elif not shm.is_file():
        raise ValueError
    turns, partial = {}, set()
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        rows = db.execute(
            """SELECT source_id, event_json, t_start, body_text, body_blob_sha256
                 FROM raw_events
                WHERE source='ai_chat' AND connector='chat-history/claude'
                  AND deleted=0 AND (valid_until IS NULL OR valid_until>?)""",
            (time.time_ns() // 1_000_000,),
        )
        for source_id, payload, timestamp, body, blob in rows:
            # Extracting a subtree in SQL would hide duplicate top-level
            # keys and could turn a JSON-encoded string into an object.
            event = json.loads(payload, object_pairs_hook=unique_keys)
            if not isinstance(event, dict) or not isinstance(event.get("context"), dict):
                raise ValueError
            ctx = event["context"]
            sid, _, mid = source_id.partition(":")
            role = ctx.get("role")
            if (
                not identifier(sid)
                or not native_message_id(mid, ctx)
                or ctx.get("session_id") != sid
                or role not in ("user", "assistant")
            ):
                counts["uncompared_hub_rows"] += 1
                partial.add(sid)
                if identifier(ctx.get("session_id")):
                    partial.add(ctx["session_id"])
                continue
            # Older tool rows can carry their preceding turn's timestamp.
            # A numeric t_start alone cannot prove a recorded send time.
            status = ctx.get("timestamp_status")
            tool = ctx.get("has_tool_calls") or ctx.get("has_tool_results")
            inherited = ctx.get("timestamp_source") == "inherited"
            comparable = status == "recorded" or (status is None and not tool)
            ms = timestamp if timestamp > 0 and comparable and not inherited else None
            # Do not open private blob files for unrelated Hub messages.
            other = reference.get((sid, mid))
            if other and other.role == role and timestamp > 0 and tool and ms is None:
                if inherited:
                    counts["inherited_tool_times"] += 1
                elif status is None:
                    counts["unverified_legacy_tool_times"] += 1
            content = body_digest(data, body, blob) if other and other.role == role else None
            turns[sid, mid] = Turn(
                role,
                content,
                ms,
                position(ctx.get("turn_index")),
                position(ctx.get("source_order")),
            )
    return turns, partial


def overlap(ref, hub, common):
    return {
        "reference": len(ref),
        "hub": len(hub),
        "matched": len(common),
        "reference_only": len(ref) - len(common),
        "hub_only": len(hub) - len(common),
    }


def sequence(keys, turns):
    """Use one complete scale per session. Other known positions must agree."""
    for field in ("seq", "source_order"):
        if all(getattr(turns[k], field) is not None for k in keys):
            ordered = sorted(keys, key=lambda k: getattr(turns[k], field))
            break
    else:
        return None
    for field in ("seq", "source_order"):
        previous = -1
        for key in ordered:
            value = getattr(turns[key], field)
            if value is not None:
                if value <= previous:
                    return None
                previous = value
    return ordered


def verification(ref, hub, sessions, partial, matches, counts):
    """Never extrapolate order from just the intersection of two sequences."""
    ref_sizes = Counter(sid for sid, _ in ref)
    hub_sizes = Counter(sid for sid, _ in hub)
    groups = defaultdict(list)
    exact = Counter()
    for key in matches:
        sid = key[0]
        groups[sid].append(key)
        a, b = ref[key], hub[key]
        if a.digest and a.digest == b.digest and a.ms is not None and a.ms == b.ms:
            exact[sid] += 1
    checked = ordered = singletons = verified_sessions = verified_messages = 0
    for sid, keys in groups.items():
        if sid in partial or not (len(keys) == ref_sizes[sid] == hub_sizes[sid]):
            continue
        left, right = sequence(keys, ref), sequence(keys, hub)
        if left is None or right is None:
            continue
        if len(keys) == 1:
            singletons += 1  # No pair exists to check for relative order.
        else:
            checked += 1
            if left != right:
                continue
            ordered += 1
        verified_messages += exact[sid]
        verified_sessions += exact[sid] == len(keys)

    total_sessions = len(sessions) + counts["unidentified_sessions"]
    total_messages = len(ref) + counts["unidentified_rows"]
    strict = {
        "sessions": {
            "reference": total_sessions,
            "matched": len(sessions & hub_sizes.keys()),
            "verified": verified_sessions,
            "unverified": total_sessions - verified_sessions,
        },
        "messages": {
            "reference": total_messages,
            "matched": len(matches),
            "body_time_matched": sum(exact.values()),
            "verified": verified_messages,
            "unverified": total_messages - verified_messages,
        },
    }
    order = {
        "reference_sessions": total_sessions,
        "compared_sessions": checked,
        "matched_sessions": ordered,
        "single_message_sessions": singletons,
        "unverified_sessions": total_sessions - checked - singletons,
    }
    return strict, order


def compare(reference: Path, data_dir: Path):
    counts = Counter()
    ref, sessions, partial = read_reference(reference, counts)
    hub, gaps = read_hub(data_dir, counts, ref) if ref else ({}, set())
    shared = ref.keys() & hub.keys()
    matches = {key for key in shared if ref[key].role == hub[key].role}
    strict, order = verification(ref, hub, sessions, partial | gaps, matches, counts)
    report = {"input": dict(counts), "strict": strict, "relative_order": order}
    if not ref:
        return {**report, "comparable_messages": 0}
    rs, hs = {k[0] for k in ref}, {k[0] for k in hub}
    report = {
        **report,
        "sessions": overlap(rs, hs, rs & hs),
        "messages": overlap(ref, hub, matches),
        "role_mismatches": sum(ref[k].role != "conflict" for k in shared - matches),
    }
    for field, label in (("digest", "body"), ("ms", "timestamp_ms")):
        pairs = [(getattr(ref[k], field), getattr(hub[k], field)) for k in matches]
        values = [(a, b) for a, b in pairs if a is not None and b is not None]
        equal = sum(a == b for a, b in values)
        report[label] = {
            "compared": len(values),
            "matched": equal,
            "different": len(values) - equal,
            "missing_reference": sum(a is None for a, b in pairs),
            "missing_hub": sum(b is None for a, b in pairs),
        }
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        report = compare(args.reference, args.data_dir)
    except (OSError, ValueError, TypeError, AttributeError, sqlite3.Error, RecursionError):
        print('{"unreadable_input":1}', file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if "messages" in report else 2


if __name__ == "__main__":
    raise SystemExit(main())
