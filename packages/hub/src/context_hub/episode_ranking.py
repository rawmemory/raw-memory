"""Check every citation for the requested episode page, in the ranking transaction."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from typing import Any

from .browser_discovery import episode_filter
from .evidence_visibility import episode_scope_sql


def visible_page(
    conn: sqlite3.Connection,
    ranked_ids: str,
    params: list[Any],
    limit: int,
    *,
    offset: int = 0,
    include_titles: bool = False,
    seen: set[str] | None = None,
) -> list[sqlite3.Row]:
    """Apply offset and limit *after* visibility; denied rows never consume a slot.

    A broad BM25 match may include hundreds of thousands of raw events. Sort only
    episode IDs, stream them through the full citation check, and stop as soon as
    the page is complete. No authorization result survives this transaction.
    """
    accepted: list[sqlite3.Row] = []
    checked = seen if seen is not None else set()
    batch_size = min(64, max(1, offset + limit))
    with closing(conn.execute(ranked_ids, params)) as cursor:
        while len(accepted) < limit and (batch := cursor.fetchmany(batch_size)):
            ids = []
            for row in batch:
                key = row["id"]
                if key not in checked:
                    ids.append(key)
                    checked.add(key)
            if not ids:
                continue
            eligible = {
                row["id"]: row
                for row in conn.execute(
                    f"""SELECT e.* FROM json_each(?) chosen CROSS JOIN episodes e ON e.id=chosen.value
                        WHERE {episode_scope_sql("e")}
                          AND {episode_filter("e", include_titles=include_titles)}""",
                    (json.dumps(ids),),
                )
            }
            for key in ids:
                if key not in eligible:
                    continue
                if offset:
                    offset -= 1
                else:
                    accepted.append(eligible[key])
                    if len(accepted) == limit:
                        break
            batch_size = min(64, batch_size * 2)
    return accepted
