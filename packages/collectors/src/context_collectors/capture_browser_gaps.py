"""Additional evidence for outstanding browser receipts. Never upgrade a match."""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from typing import Any

from context_hub.raw_log import native_key

GAP_HINTS = {
    "page_visit": ("possible_short_revisit", "changed_route", "unverified"),
    "search_query": ("legacy_day_with_page", "changed_search_source", "changed_term_or_route", "unverified"),
}


def legacy_search_id(event: Any) -> str | None:
    """Mirror the per-visit key accepted by Hub inherit_daily_search_policy."""
    if event.kind != "search_query" or event.context.get("capture_method") != "history":
        return None
    match = re.fullmatch(r"([0-9a-f]{24}):v(-?[0-9]+)", event.provenance.source_id)
    return match[1] if match and str(event.context.get("visit_id")) == match[2] else None


class BrowserEvidence:
    """Only native IDs and hashes from the current device's in-window history index."""

    def __init__(self, db: sqlite3.Connection):
        self.native: dict[tuple, set[tuple]] = defaultdict(set)
        self.daily: dict[tuple, tuple] = {}
        self._db = db
        self._tombstones = bool(db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='replay_tombstones'"
        ).fetchone())

    def remember(self, connector: str, sid: str, kind: str, profile: str | None,
                 visit: int | None, stamp: int, deleted: int, signature: tuple) -> None:
        if kind == "search_query" and ":v" not in sid:
            self.daily[connector, sid] = (profile, visit, stamp, deleted, signature)
        if profile and type(visit) is int and not deleted:
            self.native[connector, profile, kind, visit, stamp].add(signature)

    def withdrawn(self, connector: str, sid: str, daily: str | None) -> bool:
        """Only fill missing receipts. Never guess an event ID from a timestamp."""
        if daily:
            prior = self.daily.get((connector, daily))
            if prior and prior[3]:
                return True
        if not self._tombstones:
            return False
        for identity in (sid, daily):
            if not identity:
                continue
            key = native_key({
                "source": "browser", "provenance": {"connector": connector, "source_id": identity},
            })
            # A surviving row with this ID may carry different visit evidence.
            # A cold-rebuild tombstone is only decisive when no such row remains.
            if self._db.execute(
                """SELECT 1 FROM replay_tombstones WHERE key=? AND NOT EXISTS (
                       SELECT 1 FROM raw_events WHERE source='browser' AND connector=? AND source_id=?
                   )""", (key, connector, identity),
            ).fetchone():
                return True
        return False

    def hint(self, event: Any, profile: str, visit: dict, signature: tuple | None, minimum_ms: int) -> str:
        if not signature or not signature[0]:
            return "unverified"
        kind = event.kind
        connector = event.provenance.connector
        native, stamp = visit["visit_id"], visit["t_start"]
        historical = self.native.get((connector, profile, kind, native, stamp), ())
        if kind == "page_visit":
            if any(old[0] and old[0] != signature[0] for old in historical):
                return "changed_route"
            # Chromium's visit_count describes *today's* URL row. A later
            # visit can make a previously excluded short hop eligible now.
            if (event.context.get("engine") == "chromium" and 0 < (visit.get("dwell_ms") or 0) < minimum_ms
                    and (event.context.get("visit_count") or 0) >= 3):
                return "possible_short_revisit"
            return "unverified"

        if not signature[1]:
            return "unverified"
        if any(old[:2] == signature[:2] and old[2] and old[2] != signature[2] for old in historical):
            return "changed_search_source"
        if any(old[0] and old[1] and old[:2] != signature[:2] for old in historical):
            return "changed_term_or_route"
        # A historical day key proves a same-term observation that day.
        # Only a separate *page* proves the particular visit occurred.
        prior = self.daily.get((connector, legacy_search_id(event)))
        pages = self.native.get((connector.removesuffix("-search"), profile, "page_visit", native, stamp), ())
        if (prior and not prior[3] and prior[0] in (None, profile) and prior[4][1] == signature[1]
                and prior[2] // 86_400_000 == stamp // 86_400_000
                and (prior[2] != stamp or prior[1] not in (None, native))
                and any(page[0] == signature[0] for page in pages)):
            return "legacy_day_with_page"
        return "unverified"
