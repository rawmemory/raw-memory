"""Versioned ownership and withdrawal of the Hub's generated Wiki-v6 files.

Only generator-owned, unchanged files in the local projection may be removed.
The user's knowledge vault and hand-edited notes are outside this lifecycle.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from .atomic_io import atomic_write_json, atomic_write_text
from .blob_store import BlobStore
from .curation_safety import evidence_revisions, review_bound_sources
from .evidence_visibility import has_private_evidence, has_raw_blob_col, resolve_raw_body
from .md_memory import MarkdownFileReadError, read_regular_bytes_bounded
from .privacy import detect_outbound_sensitive
from .wiki_v6 import (
    MAX_WIKI_FILE_BYTES,
    compute_file_sha256,
    parse_card_frontmatter,
    render_memory_md_v6,
)

_MANIFEST = ".raw-memory-sources.json"
_MAX_MANIFEST_BYTES = 8 * 1024 * 1024
_FORMAT = "context_hub.wiki_v6/1"
GENERATOR = "context_hub.wiki_v6"
SKILL_MARKER = f"<!-- generated_by: {GENERATOR} -->"
_BACKUP = re.compile(r"\.wiki-before-[0-9A-Z]{26}")
_GENERATED = re.compile(r"(?:skills/)?[a-z0-9_\u4e00-\u9fff]+\.md")


def source_details(
    db_path: Path | None, ids: set[str],
) -> tuple[dict[str, int], dict[str, str], set[str]]:
    """Resolve only citations needed by this bundle, before validation starts.

    Offline Markdown cannot enforce source TTL. A time-limited event can be
    shown in live context, but cannot support a permanent static projection.
    """
    if not ids or db_path is None:
        return {}, {}, set()
    versions: dict[str, int] = {}
    sessions: dict[str, str] = {}
    sensitive: set[str] = set()
    blobs = BlobStore(db_path.resolve().parent / "blobs", create=False)
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        has_blob = has_raw_blob_col(conn)
        blob_col = ", r.body_blob_sha256" if has_blob else ", NULL AS body_blob_sha256"
        for rid, revision, session, title, text, blob_sha, ev_json in conn.execute(
            f"""SELECT r.id,r.revision,
                      COALESCE(NULLIF(json_extract(event_json, '$.context.session_id'),''),
                               NULLIF(json_extract(event_json, '$.meta.session_id'),''),
                               NULLIF(json_extract(event_json, '$.session_id'),''), r.episode_id),
                      r.title,r.body_text{blob_col},r.event_json
                 FROM json_each(?) ev CROSS JOIN raw_events r
                WHERE r.id=ev.value AND r.deleted=0 AND r.privacy_tier='shareable'
                  AND r.valid_until IS NULL""",
            (json.dumps(sorted(ids)),),
        ):
            versions[rid] = revision
            if session:
                sessions[rid] = str(session)
            full_text = resolve_raw_body(text, blob_sha, blobs, event_json=ev_json, strict=True)
            if full_text is None:
                # Fail closed: missing or corrupt blob cannot be verified clean of outbound secrets.
                sensitive.add(rid)
            elif detect_outbound_sensitive(title or "") or detect_outbound_sensitive(full_text):
                sensitive.add(rid)
    return versions, sessions, sensitive | (ids - versions.keys())


def record_projection(root: Path, sources: dict[str, list[str]]) -> None:
    atomic_write_json(root / _MANIFEST, {
        "format": _FORMAT,
        "index": compute_file_sha256(root / "MEMORY.md"),
        "files": {
            name: {"sha256": compute_file_sha256(root / name), "sources": ids}
            for name, ids in sources.items()
        },
    })


@contextmanager
def publication_check(
    db_path: Path | None, refs: set[str], expected: dict[str, int]
) -> Iterator[bool]:
    """Serialize the final recheck and folder swap with source withdrawal."""
    if db_path is None:
        yield True
        return
    with closing(sqlite3.connect(
        db_path.resolve().as_uri() + "?mode=rw", uri=True, isolation_level=None, timeout=20
    )) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not refs or has_private_evidence(conn, list(refs)) or review_bound_sources(conn, refs):
                yield False
            else:
                current = evidence_revisions(conn, refs)
                yield all(expected.get(key) == value for key, value in current.items())
        finally:
            conn.rollback()  # This lock guards a filesystem rename; there are no DB changes.


def _is_regular_non_symlink(path: Path) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode)


def _roots(markdown: Path) -> Iterator[Path]:
    if markdown.is_symlink() or not markdown.is_dir():
        return
    for root in markdown.iterdir():
        if root.name != "wiki" and not _BACKUP.fullmatch(root.name):
            continue
        if root.is_symlink() or not root.is_dir():
            continue
        manifest = root / _MANIFEST
        if _is_regular_non_symlink(manifest):
            yield root


def has_projections(markdown: Path) -> bool:
    return next(_roots(markdown), None) is not None


def _owned(root: Path, name: str, sha: str | None) -> bool:
    if not sha:
        return False
    path = root / name
    try:
        raw = read_regular_bytes_bounded(path, max_bytes=MAX_WIKI_FILE_BYTES, root=root)
    except (FileNotFoundError, MarkdownFileReadError, OSError):
        return False
    if hashlib.sha256(raw).hexdigest() != sha:
        return False
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    if name.startswith("skills/"):
        return text.rstrip().endswith(SKILL_MARKER)
    meta, _ = parse_card_frontmatter(text)
    if meta.get("generated_by") != GENERATOR:
        return False
    if name == "MEMORY.md":
        return meta.get("type") == "memory_index"
    return bool(meta.get("sources") and name.startswith(str(meta.get("type")) + "_"))


def withdraw_projections(markdown: Path, changed: set[str]) -> None:
    """Drop obsolete links even when an owner edit prevents automatic removal.

    All writes are idempotent. A crash leaves the SQLite queue available for retry.
    The index never imports a user-added file just because it sits next to a card.
    """
    if not changed:
        return
    for root in _roots(markdown):
        manifest = root / _MANIFEST
        try:
            manifest_raw = read_regular_bytes_bounded(
                manifest, max_bytes=_MAX_MANIFEST_BYTES, root=root
            )
            catalog = json.loads(manifest_raw.decode("utf-8"))
        except (
            FileNotFoundError,
            MarkdownFileReadError,
            OSError,
            UnicodeDecodeError,
            ValueError,
            RecursionError,
        ):
            logging.getLogger(__name__).warning(
                "Unreadable Wiki ownership file. Files preserved for manual review."
            )
            continue
        if not isinstance(catalog, dict) or catalog.get("format") != _FORMAT:
            continue
        entries = catalog.get("files")
        if not isinstance(entries, dict) or any(
            not isinstance(meta, dict) or not isinstance(meta.get("sha256"), str)
            or not isinstance(meta.get("sources"), list)
            or any(not isinstance(ref, str) for ref in meta["sources"])
            for meta in entries.values()
        ):
            logging.getLogger(__name__).warning(
                "Invalid Wiki ownership entry. Files preserved for manual review."
            )
            continue
        affected = {
            name for name, item in entries.items()
            if _GENERATED.fullmatch(name) and changed.intersection(item["sources"])
        }
        if not affected:
            continue
        for name in sorted(affected):
            if _owned(root, name, entries.pop(name)["sha256"]):
                (root / name).unlink()
            elif (
                not (root / name).parent.is_symlink()
                and not (root / name).is_symlink()
                and (root / name).exists()
            ):
                logging.getLogger(__name__).warning(
                    "Edited Wiki file retained. Check its contents against withdrawn sources."
                )
        # Leave hand-edited files untouched. They are no longer projected by the Hub.
        index = root / "MEMORY.md"
        if _is_regular_non_symlink(index):
            allowed = {
                name for name, item in entries.items()
                if _GENERATED.fullmatch(name) and "/" not in name and _owned(root, name, item["sha256"])
            }
            fresh = render_memory_md_v6(root, include_only=allowed)
            if _owned(root, index.name, catalog.get("index")):
                atomic_write_text(index, fresh, mode=0o600)
            try:
                index_raw = read_regular_bytes_bounded(
                    index, max_bytes=MAX_WIKI_FILE_BYTES, root=root
                )
                index_text = index_raw.decode("utf-8")
            except (FileNotFoundError, MarkdownFileReadError, OSError, UnicodeDecodeError):
                index_raw = None
                index_text = None
            if index_raw is not None and index_text == fresh:
                catalog["index"] = hashlib.sha256(index_raw).hexdigest()
        if _is_regular_non_symlink(manifest):
            atomic_write_json(manifest, catalog)
