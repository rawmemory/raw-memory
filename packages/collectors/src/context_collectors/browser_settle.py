"""Bounded retries of still-empty Chromium history rows in the same local Hub."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from context_hub.models import RawEventIn
from context_hub.privacy import resolve_privacy_tier
from context_hub.replay_guards import deleted

from .registry import builtin_modules_config_path, load_builtin_modules_config
from .runtime import (
    CheckpointBackend,
    DirectHubSink,
    HubCheckpointStore,
    HubSink,
    is_privacy_paused,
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
    """No general lookback. Only named, observed but undelivered rows can be retried."""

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

    @classmethod
    def local(cls, sink: HubSink, checkpoints: CheckpointBackend, config: Path,
              saved: Any, *scope: Any) -> LateVisits | None:
        # A remote sink or spool cannot prove this visit is still absent.
        if (type(sink) is DirectHubSink and type(checkpoints) is HubCheckpointStore
                and sink.store is checkpoints.store and sink.store.data_dir == config.parent):
            return cls(sink, config, _digest(*scope), saved)
        return None

    def _policy(self) -> str | None:
        root = self.config.parent
        cfg, corrupt = load_builtin_modules_config(root)
        mod = cfg["modules"].get("browser", {})
        if (corrupt or not mod.get("enabled", True) or mod.get("privacy_tier", "shareable") != "shareable"
                or is_privacy_paused(root)):
            return None
        try:
            return _digest(self.scope, self.store.list_privacy_rules(), _stamp(self.config),
                           _stamp(builtin_modules_config_path(root)), _stamp(root / "privacy_pause.json"))
        except OSError:
            return None

    def lookup(
        self, conn: sqlite3.Connection, select: str, after_id: int, fresh: list[sqlite3.Row], now_us: int,
    ) -> list[sqlite3.Row]:
        self.retries.clear()
        self.revisits.clear()
        ids = [int(key) for key in self.pending if int(key) <= after_id]
        if not ids:
            return []
        slots = ",".join("?" for _ in ids)
        # There are at most _LIMIT requested IDs. Reject ambiguity per
        # visit so duplicates cannot displace unrelated settled rows.
        rows = conn.execute(
            f"{select} WHERE v.id IN ({slots}) GROUP BY v.id HAVING COUNT(*)=1 ORDER BY v.id", ids
        ).fetchall()
        self.retries = {str(row["visit_id"]) for row in rows}
        self.pending = {key: self.pending[key] for key in self.retries}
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

    def emit(
        self, sink: HubSink, name: str, events: list[RawEventIn], aliases: dict[str, str],
    ) -> dict[str, int]:
        # Serialize absence checks with local ingest, including checkpoint retries
        # after a crash. A prior page or search excludes the entire visit.
        with self.store.batch_write(), self.store.read_snapshot() as conn:
            allowed = self.policy is not None and self.policy == self._policy()
            rules = self.store.list_privacy_rules()
            refused = {
                str(ev.context["visit_id"]) for ev in events
                if str(ev.context["visit_id"]) in self.retries
                and (not allowed or not _absent(conn, ev, aliases)
                     or resolve_privacy_tier(ev.model_dump(), rules)[0] != "shareable")
            }
            events[:] = [ev for ev in events if str(ev.context["visit_id"]) not in refused]
            return sink.emit_batch(name, events)


def _absent(conn: sqlite3.Connection, event: RawEventIn, aliases: dict[str, str]) -> bool:
    # Grouped pages retain child timestamps, unless deletion scrubbed the
    # evidence. Treat ambiguity as prior delivery. idx_raw_source_time bounds this.
    at = event.t_start
    vid = event.context["visit_id"]
    if conn.execute("""
        SELECT 1 FROM raw_events WHERE source='browser' AND t_start BETWEEN ? AND ?
        AND CASE WHEN deleted OR NOT json_valid(event_json) THEN 1 ELSE
          (t_start=? AND coalesce(json_extract(event_json, '$.context.visit_id'), ?) = ?) OR EXISTS (
            SELECT 1 FROM json_each(event_json, '$.context.visits')
            WHERE CASE WHEN type!='object' THEN 1 ELSE
                json_extract(value, '$.t_start')=? AND json_extract(value, '$.visit_id')=? END
          ) END LIMIT 1""", (at - _WINDOW_MS, at, at, vid, vid, at, vid)).fetchone():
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
