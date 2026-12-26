"""Owner-only comparison against tracked receipt files. No audio or service calls."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import time
from collections import Counter
from pathlib import Path

from context_hub.cloud_files import local_file_stat, safe_directory
from context_hub.raw_log import native_key
from context_hub.voice_quality import RECORDING_TRANSPORTS

from . import capture_voice_history, clipcontext
from .audio.collector import _parse_iso_or_ms
from .audio.icloud import inbox_outcome, sibling_assets
from .capture_audit import _check, _counts, _position, _record, _unseen

_MAX_FILES = 50_000
_MAX_BYTES = 512 * 1024 * 1024
_MAX_CLIPBOARD_BYTES = 2 * 1024**3
_MAX_CHUNK_BYTES = 64 * 1024**2


def _signature(st: os.stat_result) -> tuple[int, ...]:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _read(path: Path, before: os.stat_result, cap: int) -> bytes:
    if not 0 <= before.st_size <= cap or (before.st_size == 0 and path.suffix != ".jsonl"):
        raise ValueError("Unavailable receipt")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as handle:
        if _signature(os.fstat(handle.fileno())) != _signature(before):
            raise ValueError("Receipt changed")
        data = handle.read(before.st_size + 1)
    if len(data) != before.st_size or _signature(path.lstat()) != _signature(before):
        raise ValueError("Receipt changed")
    return data


def _transcripts(db: sqlite3.Connection) -> dict[str, int]:
    # One recording may be delivered through multiple transports. Count an
    # alias only when it resolves to an actual recording with body or tombstone.
    # Mirror HubStore identity resolution. An explicit deletion wins across
    # transports. A direct identity always takes precedence over an alias.
    known = {}
    parameters = (*RECORDING_TRANSPORTS, time.time_ns() // 1_000_000)
    for key, deleted in db.execute(
        """SELECT lower(source_id), deleted FROM raw_events
           WHERE source='voice' AND connector IN (?,?,?) AND kind='transcript_segment'
             AND (deleted=1 OR (body_char_len>0 AND (valid_until IS NULL OR valid_until>?)))
             ORDER BY deleted""", parameters,
    ):
        known[key] = deleted
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='voice_capture_aliases'").fetchone():
        for key, deleted in db.execute(
            """SELECT lower(a.source_id), r.deleted FROM voice_capture_aliases a
               JOIN raw_events r ON r.id=a.raw_id
               WHERE r.source='voice' AND r.connector IN (?,?,?) AND r.kind='transcript_segment'
                 AND (r.deleted=1 OR (r.body_char_len>0 AND (r.valid_until IS NULL OR r.valid_until>?)))""",
            parameters,
        ):
            known.setdefault(key, deleted)
    return known


def _withdrawn_recording(db: sqlite3.Connection, key: str, rid: str) -> bool:
    # The live recording index folds ASCII case, but a cold replay retains
    # only case-sensitive native keys. Try exact spellings before the fold.
    for source_id in dict.fromkeys((rid, key)):
        digests = tuple(native_key({"source": "voice", "provenance": {
            "connector": connector, "source_id": source_id,
        }}) for connector in RECORDING_TRANSPORTS)
        if db.execute("SELECT 1 FROM replay_tombstones WHERE key IN (?,?,?) LIMIT 1", digests).fetchone():
            return True
    return False


def _unavailable(folder: Path) -> str:
    # An owner may sync recordings exclusively through the cloud transport.
    # Distinguish a missing inbox from an unsafe or unreadable directory.
    try:
        for part in (*reversed(folder.parents), folder):
            if not stat.S_ISDIR(part.lstat().st_mode):
                return "read_errors"
    except FileNotFoundError:
        return "missing_inbox"
    except OSError:
        return "read_errors"
    return "read_errors"


def voice(root: Path, db: sqlite3.Connection, start: int, end: int, days: int) -> dict:
    """Compare metadata only for local inbox receipts. Never read audio, text files or cloud folders."""
    folder = Path(os.environ.get("CONTEXT_AUDIO_INBOX_DIR", root / "inbox" / "audio")).expanduser()
    stats = Counter(compared=0, files=0, no_transcript=0, legacy=0, legacy_without_text=0)
    counts = _counts()
    result = {"unit": "inbox_transcript_receipt", "counts": counts, "sources": stats}
    known = _transcripts(db)
    withdrawals = db.execute("SELECT 1 FROM sqlite_master WHERE name='replay_tombstones'").fetchone()
    if withdrawals:
        withdrawals = db.execute("SELECT 1 FROM replay_tombstones LIMIT 1").fetchone()

    def observe(key: str, rid: str) -> None:
        if withdrawals and key not in known and _withdrawn_recording(db, key, rid):
            known[key] = 1

    receipts = capture_voice_history.history(root, db, known, _MAX_FILES, observe)
    if receipts:
        result["cloud_receipts"] = receipts
    if not safe_directory(folder):
        stats[_unavailable(folder)] += 1
        return result
    seen: dict[str, tuple[int, bool | None]] = {}
    conflicts: set[str] = set()
    unsigned: set[str] = set()
    discovered: set[str] = set()
    remaining = _MAX_BYTES
    for path in folder.iterdir():
        if path.name.startswith(".") or path.suffix.lower() != ".json":
            continue
        if stats["files"] >= _MAX_FILES:
            stats["truncated"] += 1
            break
        stats["files"] += 1
        discovered.add(f"inbox:{path.name}")
        if stats["files"] % 64 == 1:
            _check(root, "voice")
        cp = db.execute(
            """SELECT inode, file_size, mtime_ns,
                      CASE WHEN length(CAST(cursor_json AS BLOB)) <= ?
                           THEN CAST(cursor_json AS BLOB) END AS cursor_json
               FROM collector_checkpoints WHERE collector='audio' AND source_key=?""",
            (capture_voice_history.MAX_CURSOR, f"inbox:{path.name}"),
        ).fetchone()
        if cp is None:
            stats["untracked"] += 1
            continue
        st = local_file_stat(path)
        if not st or not clipcontext._matches_checkpoint(dict(cp), st):
            stats["pending_or_changed"] += 1
            continue
        if not 0 < st.st_size <= 1024**2 or not cp["cursor_json"]:
            stats["read_errors"] += 1
            continue
        used = st.st_size + len(cp["cursor_json"])
        if used > remaining:
            stats["truncated"] += 1
            break
        remaining -= used
        try:
            cur = capture_voice_history.receipt(cp["cursor_json"])
            meta = capture_voice_history.receipt(_read(path, st, 1024**2))
            rid = meta.get("id") or path.stem
            key = capture_voice_history.recording_id(rid)
            if rid != cur.get("recording_id"):
                raise ValueError
            stamp = _parse_iso_or_ms(meta.get("startedAt"))
        except (OSError, ValueError, TypeError, RecursionError, OverflowError):
            stats["read_errors"] += 1
            continue
        in_window = start <= stamp <= end
        if in_window:
            assets = cur.get("assets")
            cp_fname = cur.get("audio_file_name") or meta.get("fileName")
            if "assets" in cur and (
                not isinstance(assets, dict)
                or assets != sibling_assets(path, inbox=True, file_name=cp_fname)
            ):
                stats["pending_or_changed"] += 1
                continue
        stats["compared"] += 1
        if stamp <= 0:
            stats["invalid_times"] += 1
            continue
        if not in_window:
            continue
        observe(key, rid)
        if "assets" not in cur:
            unsigned.add(key)
        observation = stamp, inbox_outcome(cur)
        if key in seen:
            stats["duplicate"] += 1
            if seen[key] != observation:
                conflicts.add(key)
        else:
            seen[key] = observation
    if unseen := _unseen(db, "audio", "inbox", discovered, start):
        stats["previously_tracked_unseen"] = len(unseen)
    if unsigned:
        stats["missing_asset_signature"] = len(unsigned)
    if conflicts:
        stats["identity_conflicts"] = len(conflicts)
    for key, (_, outcome) in seen.items():
        if key in conflicts:
            continue
        state = known.get(key)
        if outcome is None:
            stats["legacy"] += 1
            stats["legacy_without_text"] += int(state is None)
        elif not outcome:
            stats["no_transcript"] += 1
        else:
            _record(counts, state, False)
    return result


def clipboard(root: Path, db: sqlite3.Connection, start: int, end: int, days: int) -> dict:
    """Compare retained copy IDs by first copy time. No clipboard service or Vault access."""
    _, path = clipcontext.default_clipcontext_paths()
    stats = Counter(compared=0, chunks=0, retained=0, filtered=0)
    counts = _counts()
    result = {"unit": "retained_clipboard_key", "counts": counts, "sources": stats}
    cp = _position(db, "clipcontext", f"manifest:{path}")
    if cp is None:
        stats["untracked"] += 1
        return result
    chunks = path.parent / "chunks"
    if not safe_directory(chunks):
        stats["read_errors"] += 1
        return result
    st = local_file_stat(path)
    if not st or not clipcontext._matches_checkpoint(dict(cp), st):
        stats["pending_or_changed"] += 1
        return result
    _check(root, "clipboard")
    archive = json.loads(_read(path, st, 16 * 1024 * 1024))
    cur = json.loads(cp["cursor_json"])
    device = cur["device_id"]
    entries = archive["chunks"]
    if not isinstance(device, str) or not device or not isinstance(entries, list):
        raise ValueError
    if (archive.get("deviceID") or archive.get("device_id") or device) != device:
        raise ValueError
    revision = archive.get("revision", 0)
    if isinstance(revision, str) and revision.isdecimal():
        revision = int(revision)
    archive_id = str(archive.get("archiveID") or archive.get("archive_id") or "")
    if (type(revision) is not int or revision < 0 or revision != cur.get("revision")
            or archive_id != cur.get("archive_id", "")):
        raise ValueError
    stats["manifest_age_minutes"] = max(0, (time.time_ns() - st.st_mtime_ns) // 60_000_000_000)
    stats["chunks"] = len(entries)
    known = dict(db.execute(
        """SELECT source_id,deleted FROM raw_events WHERE source='clipboard'
           AND connector='clipcontext' AND kind='copy'
           AND (deleted=1 OR valid_until IS NULL OR valid_until>?)""", (time.time_ns() // 1_000_000,),
    ))
    withdrawals = db.execute("SELECT 1 FROM sqlite_master WHERE name='replay_tombstones'").fetchone()
    unsupported = clipcontext._unsupported_ids(cur)
    seen = set()
    checked = {}
    remaining = _MAX_CLIPBOARD_BYTES
    for entry in entries:
        _check(root, "clipboard")
        spec = entry if isinstance(entry, dict) else {"file": entry}
        name = spec["file"]
        file = Path(name).name
        if not file or file.startswith(".") or name not in {file, "chunks/" + file} or file in checked:
            raise ValueError
        chunk = chunks / file
        info = local_file_stat(chunk)
        if not info:
            raise ValueError
        sha = str(spec.get("sha256", "")).lower()
        sig = f"{sha}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}"
        if sig != cur["chunk_hashes"].get(file):
            raise ValueError
        if len(checked) >= _MAX_FILES:
            stats["truncated"] = 1
            break
        checked[file] = _signature(info)
        if info.st_size > min(remaining, _MAX_CHUNK_BYTES):
            stats["truncated"] = 1
            continue
        remaining -= info.st_size
        raw = _read(chunk, info, _MAX_CHUNK_BYTES)
        if "sha256" in spec and hashlib.sha256(raw).hexdigest() != sha:
            raise ValueError
        items = clipcontext._chunk_items(chunk, raw)
        clipcontext._check_count(spec, len(items))
        clipcontext._check_count({"itemCount": cur["chunk_counts"][file]}, len(items))
        ids = cur["chunk_item_ids"][file]
        if not isinstance(ids, list) or len(ids) != len(set(ids)):
            raise ValueError
        retained = set(ids)
        keys = {item["id"].strip() for item in items}
        if len(keys) != len(items) or seen & keys or not retained <= keys:
            raise ValueError
        seen.update(keys)
        stats["compared"] += 1
        for item in items:
            key = item["id"].strip()
            try:
                stamp, _ = clipcontext._copy_times(item)
            except (TypeError, ValueError, OverflowError, OSError):
                # Blocked items can bypass timestamp validation during intake.
                stamp = 0
            if stamp <= 0:
                stats["invalid_times"] += 1
                continue
            if not start <= stamp <= end:
                continue
            if key not in retained:
                stats["filtered"] += 1
                continue
            sid = f"{device}:{key}"
            deleted = known.get(sid)
            if deleted is None and withdrawals:
                # A cold rebuild retains the withdrawal key, not the copy.
                digest = native_key({"source": "clipboard", "provenance": {
                    "connector": "clipcontext", "source_id": sid,
                }})
                if db.execute("SELECT 1 FROM replay_tombstones WHERE key=?", (digest,)).fetchone():
                    deleted = 1
            # Unsupported revisions keep the earlier copy in the inventory.
            # Only an unknown ID with no usable payload is a filtered item.
            if deleted is None and (key in unsupported or not clipcontext._possible_payload(item)):
                stats["filtered"] += 1
                continue
            stats["retained"] += 1
            _record(counts, deleted, False)
        # A chunk may contain attachments. Do not retain them across iterations.
        if items:
            del item
        unsupported.difference_update(retained)
        del raw, items
    if not stats["truncated"]:
        if unsupported:
            raise ValueError
        clipcontext._check_count(archive, len(seen))
    if _signature(path.lstat()) != _signature(st) or any(
        _signature((chunks / name).lstat()) != version for name, version in checked.items()
    ):
        raise ValueError
    return result
