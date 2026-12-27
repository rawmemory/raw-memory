"""File-first curation. Only raw evidence and operational receipts belong in the Hub DB."""

from __future__ import annotations

import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .atomic_io import atomic_write_text
from .md_memory import (
    MANIFEST_FILENAME,
    MarkdownCard,
    MarkdownConflictError,
    MarkdownMemoryStore,
    _migrate_project_slug,
    _ms_to_date,
    _sha256_text,
)
from .md_memory_bridge import _map_sqlite_memory_kind, memory_root_dir
from .models import DecisionCurationIn, MemoryCurationIn

_INDEX = (MANIFEST_FILENAME, "MEMORY.md")


def protected(card: MarkdownCard, entry: dict[str, Any]) -> bool:
    recorded = entry.get("sqlite_mirror_sha256") or entry.get("sha256")
    return bool(
        not card.has_frontmatter
        or not recorded
        or recorded != card.sha256
        or entry.get("manual_edited")
        or card.author.strip().casefold() in {"manual", "external", "owner"}
        or card.status != "active"
        or not card.available()
        or card.rel_path.startswith("archive/")
    )


def review_bound(ms: MarkdownMemoryStore, refs: set[str]) -> set[str]:
    """A rewrite, a dismissal, or a retry must not revive unreviewed assertions."""
    if not refs:
        return set()
    manifest = ms.load_manifest()
    dismissed = set(manifest.get("dismissed_source_hashes") or ())
    held = {ref for ref in refs if dismissed and _sha256_text(ref) in dismissed}
    for rel, entry in manifest["entries"].items():
        matches = refs.intersection(entry.get("evidence_ids") or ())
        if not matches:
            continue
        card = ms.get_card(rel)
        if (
            entry.get("review_bound") or entry.get("status") == "needs_review"
            or not card
            or card.status == "needs_review"
            or {"tentative", "owner_reviewed"}.intersection(t.casefold() for t in card.tags)
        ):
            held.update(matches)
    return held


def _snapshot(ms: MarkdownMemoryStore) -> dict[str, bytes]:
    paths = dict(ms._iter_card_files(include_archived=True))
    for name in _INDEX:
        path = ms.root / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError("Unsafe Markdown index path")
        if path.is_file():
            paths[name] = path
    return {key: path.read_bytes() for key, path in paths.items()}


def _replace(ms: MarkdownMemoryStore, key: str, before: bytes | None, after: bytes | None) -> None:
    path = ms.root / key if key in _INDEX else ms._resolve_safe_rel(key)[1]
    if path.is_symlink() or (path.read_bytes() if path.exists() else None) != before:
        raise MarkdownConflictError("A Markdown file changed during curation. Refresh and retry.")
    if after is None:
        path.unlink()
    else:
        atomic_write_text(path, after.decode("utf-8"), mode=0o600)


def _project(value: str | None) -> str | None:
    slug = _migrate_project_slug(value)
    if not slug and (value or "").strip().casefold() not in {"", "global"}:
        raise ValueError("Cannot safely scope this Markdown card to its project")
    return slug


class MarkdownDraft:
    """Stage one outer batch. Publish its delta under the file lock around the Hub commit.

    Only managed files are copied into the private sibling. Do not replace the directory:
    an owner may keep attachments, a .git folder and their own files alongside cards.
    """

    def __init__(self, data_dir: Path) -> None:
        self.live = MarkdownMemoryStore(memory_root_dir(data_dir))
        self._temp = tempfile.TemporaryDirectory(prefix=".curation-", dir=self.live.root.parent)
        self.ms = MarkdownMemoryStore(self._temp.name)
        self.changed: list[str] = []
        self.previous: dict[str, str] = {}
        self.failed = False
        try:
            with self.live._writer_lock():
                self.before = _snapshot(self.live)
            for key, data in self.before.items():
                target = self.ms.root / key
                target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                target.write_bytes(data)
            self.ms.load_manifest()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        self._temp.cleanup()

    @contextmanager
    def publish(self):
        if self.failed:
            raise MarkdownConflictError("A curation step failed. Discarding the batch.")
        if self.changed:
            manifest = self.ms.load_manifest()
            for rel in self.changed:
                if rel in manifest["entries"]:
                    manifest["entries"][rel]["file_native"] = True
            self.ms._save_manifest(manifest)
            self.ms.reindex_toc()
        new = _snapshot(self.ms)
        diff = {k for k in self.before.keys() | new.keys() if self.before.get(k) != new.get(k)}
        # Publish new cards first, removals next, receipts and the generated index last.
        order = sorted(diff - set(_INDEX), key=lambda k: (k not in new, k))
        order.extend(k for k in _INDEX if k in diff)
        with self.live._writer_lock():
            if self.before != _snapshot(self.live):
                raise MarkdownConflictError("The memory folder changed during curation. Refresh and retry.")
            done: list[str] = []
            try:
                for key in order:
                    _replace(self.live, key, self.before.get(key), new.get(key))
                    done.append(key)
                yield
            except BaseException:
                # Undo only our exact writes. Never clobber a concurrent owner edit.
                errors = []
                for key in reversed(done):
                    try:
                        _replace(self.live, key, new.get(key), self.before.get(key))
                    except (OSError, ValueError, MarkdownConflictError) as exc:
                        errors.append(exc)
                if errors:
                    raise MarkdownConflictError("Rollback needs review. Concurrent changes were preserved.") from errors[0]
                raise

    def target(self, cid: str, *, decision: bool, sha: str | None = None,
               revision: int | None = None) -> MarkdownCard:
        card = self.ms.get_card(cid)
        if card is None or card.id != cid or card.kind in {"project", "user_profile"}:
            raise MarkdownConflictError("The target card no longer exists")
        entry = self.ms.load_manifest()["entries"].get(card.rel_path, {})
        current = entry.get("revision") or entry.get("sqlite_revision") or 1
        if (decision != (card.kind == "decision") or protected(card, entry)
                or (sha is not None and sha != card.sha256)
                or (revision is not None and revision != current)):
            raise MarkdownConflictError("Cannot modify a protected or stale Markdown card")
        return card

    def _duplicate(self, kind: str, project: str | None, title: str, body: str, ids: list[str]) -> bool:
        refs = set(ids)
        entries = self.ms.load_manifest()["entries"]
        for rel, entry in entries.items():
            if entry.get("kind") != kind or refs != set(entry.get("evidence_ids") or []):
                continue
            card = self.ms.get_card(rel)
            if card and card.project == project and card.title == title.strip() and card.body == body.strip():
                return True
        return False

    def memory(self, item: MemoryCurationIn, ids: list[str], tier: str, *, now: int,
               pending: bool, author: str) -> MarkdownCard | None:
        kind = _map_sqlite_memory_kind(item.kind)
        project = _project(item.project)
        old = self.target(item.id, decision=False, revision=item.expected_revision) if item.id else None
        if old and (pending or old.project != project):
            raise MarkdownConflictError("A review or a scope change cannot overwrite a memory")
        if not old and self._duplicate(kind, project, item.title, item.body, ids):
            return None
        tags = [t for t in item.tags if t.strip().casefold() not in {"tentative", "owner_reviewed"}]
        if pending:
            tags.insert(0, "tentative")
        if old and old.id not in self.previous:
            previous = self.ms.upsert_card(
                title=old.title, body=old.body, summary=old.summary, kind=old.kind,
                scope=old.scope, project=old.project, author=old.author,
                tags=old.tags, as_of=old.as_of, expires_at=old.expires_at,
                expires_at_ms=old.expires_at_ms, privacy_tier=old.privacy_tier,
                evidence_ids=old.evidence_ids, preload_in_toc=old.preload_in_toc,
                superseded_by=old.id, status="archived", reindex=False,
            )
            self.previous[old.id] = f"{previous.id}/{previous.sha256}"
        card = self.ms.upsert_card(
            title=item.title, body=item.body, kind=kind, project=project, author=author,
            evidence_ids=ids, privacy_tier=tier, card_id=item.id,
            expected_sha256=old.sha256 if old else None, as_of=_ms_to_date(now),
            expires_at=_ms_to_date(item.expires_at) if item.expires_at is not None else None,
            expires_at_ms=item.expires_at, status="needs_review" if pending else "active",
            tags=tags, reindex=False,
        )
        self.changed.append(card.rel_path)
        return card

    def decision(self, item: DecisionCurationIn, ids: list[str], tier: str, *, valid: int,
                 author: str, pending: bool) -> MarkdownCard | None:
        project = _project(item.project)
        if item.supersedes_decision_id:
            old = self.target(item.supersedes_decision_id, decision=True)
            if pending or old.project != project:
                raise MarkdownConflictError("Cannot supersede a decision across scopes or before review")
        if self._duplicate("decision", project, item.topic, item.statement, ids):
            return None
        card = self.ms.upsert_card(
            title=item.topic, body=item.statement, kind="decision", project=project, author=author,
            as_of=_ms_to_date(valid), valid_at_ms=valid, evidence_ids=ids, privacy_tier=tier,
            supersedes=item.supersedes_decision_id, status="needs_review" if pending else "active",
            tags=[item.authority], reindex=False,
        )
        self.changed.append(card.rel_path)
        return card

    def archive(self, cid: str, status: str, successor: str | None, sha: str) -> MarkdownCard:
        if not sha:
            raise MarkdownConflictError("Missing Markdown revision")
        self.target(cid, decision=status != "archived", sha=sha)
        card = self.ms.archive_card(cid, status=status, superseded_by=successor,
                                    expected_sha256=sha, reindex=False)
        self.changed.append(card.rel_path)
        return card
