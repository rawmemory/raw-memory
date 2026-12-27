"""Bounded retries of Chromium observations in the same local Hub."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from context_hub import aggregate_changes
from context_hub.models import RawEventIn
from context_hub.privacy import resolve_privacy_tier
from context_hub.replay_guards import deleted

from .registry import builtin_modules_config_path, load_builtin_modules_config
from .runtime import (
    CheckpointBackend,
    DirectHubSink,
    HubCheckpointStore,
    HubSink,
    default_device_id,
)

_LIMIT = 32
_WINDOW_MS = 120_000


def _digest(*fields: Any) -> str:
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        s = path.stat()
        return s.st_ino, s.st_ctime_ns
    except FileNotFoundError:
        return None


class LateVisits:
    """Only undelivered visits or a missing native annotation on a proven page."""

    def __init__(self, sink: DirectHubSink, config: Path, scope: str, saved: Any):
        self.store = sink.store
        self.config = config
        self.scope = scope
        self.policy = self._policy()
        self.pending: dict[str, str] = {}
        if self.policy and isinstance(saved, dict) and len(saved) <= _LIMIT:
            self.pending = {
                key: value for key, value in saved.items()
                if isinstance(key, str) and key.isascii() and key.isdecimal() and len(key) <= 19
                and not key.startswith("0") and int(key) < 2**63 and isinstance(value, str) and len(value) == 64
            }
        self.retries: set[str] = set()
        self.revisits: dict[str, int] = {}
        self.annotations: dict[str, list[str]] = {}
        self.new_pages: dict[str, str] = {}
        self.ready: dict[str, list[str]] = {}
        self.epoch: str | None = None

    @classmethod
    def local(cls, sink: HubSink, checkpoints: CheckpointBackend, config: Path,
              saved: Any, *scope: Any, annotations: Any = None) -> LateVisits | None:
        # A remote sink or spool cannot prove this visit is still absent.
        if (type(sink) is DirectHubSink and type(checkpoints) is HubCheckpointStore
                and sink.store is checkpoints.store and sink.store.data_dir == config.parent):
            pending = cls(sink, config, _digest(*scope), saved)
            if (pending.policy and isinstance(annotations, dict)
                    and len(annotations) + len(pending.pending) <= _LIMIT):
                for key, proof in annotations.items():
                    if (isinstance(key, str) and re.fullmatch(r"[1-9][0-9]{0,18}", key)
                            and int(key) < 2**63 and key not in pending.pending
                            and isinstance(proof, list) and len(proof) == 3
                            and all(isinstance(p, str) and len(p) == n and re.fullmatch("[0-9a-f]+", p)
                                    for p, n in zip(proof, (64, 24, 64), strict=True))):
                        pending.annotations[key] = proof
            return pending
        return None

    def _policy(self) -> str | None:
        from context_hub.dream_runner import is_capture_privacy_paused

        root = self.config.parent
        cfg, corrupt = load_builtin_modules_config(root)
        mod = cfg["modules"].get("browser", {})
        if (corrupt or not mod.get("enabled", True) or mod.get("privacy_tier", "shareable") != "shareable"
                or is_capture_privacy_paused(root, read_only=True)):
            return None
        try:
            return _digest(self.scope, self.store.list_privacy_rules(), _stamp(self.config),
                           _stamp(builtin_modules_config_path(root)), _stamp(root / "privacy_pause.json"))
        except OSError:
            return None

    def _epoch(self) -> str | None:
        """Reject a replaced Hub, a policy round-trip, or an intervening withdrawal."""
        try:
            db = self.store.db_path.stat()
            with self.store.read_snapshot() as conn:
                rules = self.store.privacy_rules_revision()
                edits = aggregate_changes.revision(conn, "raw_events")
            if type(rules) is int and rules >= 0 and edits is not None:
                return _digest(default_device_id(), db.st_dev, db.st_ino, rules, edits)
        except (AttributeError, OSError, ValueError, TypeError, RuntimeError, sqlite3.Error):
            pass
        return None

    def lookup(
        self, conn: sqlite3.Connection, select: str, after_id: int, fresh: list[sqlite3.Row], now_us: int,
        *, unique_annotations: bool,
    ) -> list[sqlite3.Row]:
        self.retries.clear()
        self.revisits.clear()
        self.new_pages.clear()
        self.ready.clear()
        # Bootstrap pages usually contain only old history. They need no
        # additional Hub snapshot or transaction to verify annotations.
        recent = self.policy and unique_annotations and (self.annotations or any(
            type(r["visit_time"]) is int and 0 <= now_us - r["visit_time"] <= _WINDOW_MS * 1000
            for r in fresh
        ))
        self.epoch = self._epoch() if recent else None
        if not self.epoch:
            self.annotations.clear()
        ids = [int(key) for key in self.pending.keys() | self.annotations.keys() if int(key) <= after_id]
        if not ids:
            return []
        slots = ",".join("?" for _ in ids)
        # There are at most _LIMIT requested IDs. Reject ambiguity per
        # visit so duplicates cannot displace unrelated settled rows.
        rows = conn.execute(
            f"{select} WHERE v.id IN ({slots}) GROUP BY v.id HAVING COUNT(*)=1 ORDER BY v.id", ids
        ).fetchall()
        self.retries = {str(row["visit_id"]) for row in rows}
        self.pending = {key: v for key, v in self.pending.items() if key in self.retries}
        self.annotations = {key: v for key, v in self.annotations.items() if key in self.retries}
        # A URL-level counter is mutable, even after history is cleared.
        # Require independent new native visits in this very snapshot.
        for row in rows:
            count = row["visit_count"]
            if (type(count) is not int or count not in (2, 3) or type(row["visit_time"]) is not int
                    or not isinstance(row["title"], str) or not row["title"].strip()
                    or row["ann_search_terms"]):
                continue
            witnesses = {
                new["visit_id"] for new in fresh
                if type(new["visit_id"]) is int and new["visit_id"] > after_id
                and new["url_id"] == row["url_id"] and not new["synced_visit"]
                and new["url"] == row["url"] and new["title"] == row["title"]
                and type(new["transition"]) is int and (new["transition"] & 255) not in (3, 4)
                and type(new["visit_time"]) is int and new["visit_time"] <= now_us
                and 0 <= new["visit_time"] - row["visit_time"] <= _WINDOW_MS * 1000
            }
            if witnesses and count - len(witnesses) in (1, 2):
                self.revisits[str(row["visit_id"])] = count - len(witnesses)
        return rows

    def proof(
        self, row: sqlite3.Row, t_start: int, *, titled: bool = False, previous_count: int | None = None,
    ) -> str | None:
        if (not self.policy or row["synced_visit"] or not isinstance(row["url"], str)
                or (titled and not isinstance(row["title"], str))
                or not all(isinstance(row[k], int) for k in ("visit_id", "visit_time", "url_id", "transition"))
                or (row["visit_count"] is not None and not isinstance(row["visit_count"], int))
                or not 0 <= int(time.time() * 1000) - t_start <= _WINDOW_MS):
            return None
        count = previous_count if previous_count is not None else row["visit_count"]
        proof = _digest(self.policy, row["visit_id"], row["visit_time"], row["url_id"], row["url"],
                        row["transition"], row["synced_visit"], count)
        return _digest("short", proof, row["title"]) if titled else proof

    def matches(self, row: sqlite3.Row, t_start: int, expected: str) -> bool:
        # Untitled and legacy entries still require an unchanged counter.
        if self.proof(row, t_start) == expected or self.proof(row, t_start, titled=True) == expected:
            return True
        previous = self.revisits.get(str(row["visit_id"]))
        return previous is not None and self.proof(row, t_start, titled=True, previous_count=previous) == expected

    def remember(self, row: sqlite3.Row, t_start: int) -> None:
        titled = isinstance(row["title"], str) and bool(row["title"].strip())
        if proof := self.proof(row, t_start, titled=titled):
            self.pending[str(row["visit_id"])] = proof
            if len(self.pending) > _LIMIT:
                del self.pending[min(self.pending, key=int)]

    def stage_page(self, row: sqlite3.Row, at: int) -> None:
        if (self.epoch and row["synced_visit"] == 0 and row["ann_search_terms"] in (None, "")
                and isinstance(row["title"], str) and row["title"].strip()
                and (native := self.proof(row, at, titled=True))):
            self.new_pages[str(row["visit_id"])] = _digest(self.epoch, native)
            if len(self.new_pages) > _LIMIT:
                del self.new_pages[min(self.new_pages, key=int)]

    def annotation_ready(self, row: sqlite3.Row, at: int, *, has_keyword: bool) -> bool:
        key = str(row["visit_id"])
        ticket = self.annotations.pop(key)
        native = self.proof(row, at, titled=True)
        if has_keyword or not native or _digest(self.epoch, native) != ticket[0]:
            return False
        term = row["ann_search_terms"]
        if isinstance(term, str) and len(term.strip()) >= 2:
            self.ready[key] = ticket
            return True
        if term in (None, ""):
            self.annotations[key] = ticket
        return False

    def bounded_annotations(self) -> dict[str, list[str]]:
        # Empty visits take priority over an additional annotation.
        while len(self.annotations) + len(self.pending) > _LIMIT:
            del self.annotations[min(self.annotations, key=int)]
        return self.annotations

    def emit(
        self, sink: HubSink, name: str, events: list[RawEventIn], aliases: dict[str, str],
    ) -> dict[str, int]:
        # Only an authenticated first-edition page may be excluded from
        # the ordinary no-prior-delivery check, in the ingest transaction.
        with self.store.batch_write(), self.store.read_snapshot() as conn:
            allowed = self.policy is not None and self.policy == self._policy()
            continuous = allowed and self.epoch is not None and self.epoch == self._epoch()
            rules = self.store.list_privacy_rules()
            refused: set[str] = set()
            for ev in events:
                key = str(ev.context["visit_id"])
                if key not in self.retries:
                    continue
                parent_id = None
                if ticket := self.ready.get(key):
                    page = _page(conn, ev, ticket[1]) if continuous else None
                    if (not page or _digest(ticket[0], *page) != ticket[2]
                            or ev.kind != "search_query" or ev.context.get("search_source") != "content_annotations"
                            or not 0 <= int(time.time() * 1000) - ev.t_start <= _WINDOW_MS):
                        refused.add(key)
                        continue
                    parent_id = page[0]
                    ev.privacy.device_bound = ev.privacy.locked = True
                if (not allowed or not _absent(conn, ev, aliases, parent_id)
                        or resolve_privacy_tier(ev.model_dump(), rules)[0] != "shareable"):
                    refused.add(key)
            events[:] = [ev for ev in events if str(ev.context["visit_id"]) not in refused]
            result = sink.emit_batch(name, events)
            # Aggregate receipts cannot identify the new parent in a mixed batch.
            if continuous and result.get("created") == len(events):
                for ev in events:
                    key = str(ev.context["visit_id"])
                    if ev.kind == "page_visit" and key in self.new_pages and "visits" not in ev.context:
                        sid = ev.provenance.source_id
                        if page := _page(conn, ev, sid):
                            proof = self.new_pages[key]
                            self.annotations[key] = [proof, sid, _digest(proof, *page)]
            return result


def _page(conn: sqlite3.Connection, ev: RawEventIn, sid: str) -> tuple | None:
    """Bind the exact first edition. A grouped, expired or restricted row never qualifies."""
    connector = ev.provenance.connector.removesuffix("-search")
    row = conn.execute("""
        SELECT id,created_at,event_json FROM raw_events
        WHERE source='browser' AND connector=? AND source_id=? AND kind='page_visit'
        AND device_id=? AND t_start=? AND revision=1 AND deleted=0 AND valid_until IS NULL
        AND privacy_tier='shareable' AND json_valid(event_json)
        AND json_extract(event_json,'$.context.visit_id')=?
        AND json_extract(event_json,'$.context.profile_ref')=?
        AND json_extract(event_json,'$.context.page_ref')=?
        AND json_type(event_json,'$.context.visits') IS NULL
        AND json_extract(event_json,'$.context.capture_method')='history'
        AND json_extract(event_json,'$.privacy.tier')='shareable'""",
        (connector, sid, ev.device_id, ev.t_start, ev.context["visit_id"],
         ev.context["profile_ref"], ev.context["page_ref"]),
    ).fetchone()
    if row and not deleted(conn, {"id": row[0], "source": "browser",
                                  "provenance": {"connector": connector, "source_id": sid}}):
        return tuple(row)
    return None


def _absent(conn: sqlite3.Connection, event: RawEventIn, aliases: dict[str, str], parent_id: str | None = None) -> bool:
    # Grouped pages retain child timestamps, unless deletion scrubbed the
    # evidence. Treat ambiguity as prior delivery. idx_raw_source_time bounds this.
    at = event.t_start
    vid = event.context["visit_id"]
    if conn.execute("""
        SELECT 1 FROM raw_events WHERE source='browser' AND t_start BETWEEN ? AND ?
        AND (? IS NULL OR id IS NOT ?) AND CASE WHEN deleted OR NOT json_valid(event_json) THEN 1 ELSE
          (t_start=? AND coalesce(json_extract(event_json, '$.context.visit_id'), ?) = ?) OR EXISTS (
            SELECT 1 FROM json_each(event_json, '$.context.visits')
            WHERE CASE WHEN type!='object' THEN 1 ELSE
                json_extract(value, '$.t_start')=? AND json_extract(value, '$.visit_id')=? END
          ) END LIMIT 1""", (at - _WINDOW_MS, at, parent_id, parent_id, at, vid, vid, at, vid)).fetchone():
        return False
    prov = event.provenance.model_dump()
    identity = prov["source_id"]
    visits = {identity, aliases.get(identity, identity)}
    for sid in visits | {value.partition(":v")[0] for value in visits}:
        key = {"id": "", "source": "browser", "provenance": {**prov, "source_id": sid}}
        if deleted(conn, key) or conn.execute(
            "SELECT 1 FROM raw_events WHERE source='browser' AND connector=? AND source_id=?",
            (prov["connector"], sid),
        ).fetchone():
            return False
    return True
