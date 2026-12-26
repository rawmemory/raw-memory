"""Reversible desktop observations. Never archive another window's labels on a copy."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from typing import Any

from .models import now_ms

_SWITCH_MS = 90_000
_SOURCE_MS = 15_000
_PROJECT_CHUNK_SIZE = 400
_WORKFLOW = ("copied_from_window", "switched_to_window")


def install(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_clip_copy_time ON raw_events(device_id,t_end) "
        "WHERE source='clipboard' AND deleted=0"
    )
    conn.execute(
        """CREATE INDEX IF NOT EXISTS idx_long_observation
           ON raw_events(device_id, source, t_end, t_start)
           WHERE deleted=0 AND privacy_tier='shareable' AND t_end-t_start>3600000
             AND source IN ('window','browser')"""
    )


def overlaps(conn: sqlite3.Connection, devices: list[str], at: int, now: int, *,
             source_window: bool = False) -> list[sqlite3.Row]:
    """Seek recent starts plus the sparse long-interval tail, even on an empty hit.

    Doing only a descending start-time scan visits the entire previous history
    for every conversation with no matching window. The one-hour split is a
    query optimization, never a maximum observable duration.
    """
    marks = ",".join("?" for _ in devices)
    cutoff = at - _SOURCE_MS if source_window else at
    columns = "id,source,t_start,t_end" + (",event_json" if source_window else "")
    scope = f"""device_id IN ({marks}) AND source IN ('window','browser')
                AND deleted=0 AND privacy_tier='shareable' AND t_end>=?
                AND (valid_until IS NULL OR valid_until>?)"""
    if source_window:
        scope += " AND source='window'"
    params = (*devices, cutoff, now)
    split = cutoff - 3_600_000
    return conn.execute(
        f"""SELECT {columns} FROM raw_events INDEXED BY idx_raw_device_interval
              WHERE {scope} AND t_start BETWEEN ? AND ?
            UNION ALL
            SELECT {columns} FROM raw_events INDEXED BY idx_long_observation
              WHERE {scope} AND t_start<? AND t_end-t_start>3600000
            ORDER BY t_start DESC, id LIMIT ?""",
        (*params, split, at, *params, split, -1 if source_window else 3),
    ).fetchall()


def strip_derived(event: dict[str, Any]) -> None:
    """Old producers can send denormalized context. Recompute from live endpoints."""
    ctx = event.get("context") or {}
    if event["source"] == "window":
        for key in ("from_app", "from_document", "from_window_title"):
            ctx.pop(key, None)
    if event["source"] != "clipboard":
        return
    if ctx.pop("source_window_event_id", None):
        for key in (
            "source_app",
            "source_window_title",
            "source_document",
            "source_document_path",
            "project",
        ):
            ctx.pop(key, None)
        event.pop("project", None)
        event["anchors"] = [
            a for a in event.get("anchors", ()) if not a.startswith(("doc:", "path:", "project:"))
        ]
    for key in (
        "target_window_event_id",
        "target_app",
        "target_app_bundle",
        "target_window_title",
        "target_document",
        "target_switch_delay_ms",
        "workflow_trail",
    ):
        ctx.pop(key, None)
    if event.get("links"):
        event["links"] = [link for link in event["links"] if link.get("relation") not in _WORKFLOW]


def _bundle(ctx: dict) -> str:
    return str(ctx.get("app_bundle") or "").strip().casefold()


def _context(row: sqlite3.Row) -> dict:
    ctx = json.loads(row["event_json"]).get("context")
    return ctx if isinstance(ctx, dict) else {}


def _refresh(
    conn: sqlite3.Connection,
    clip: sqlite3.Row,
    devices: list[str],
    now: int,
    insert: Callable,
) -> int:
    """Re-evaluate the same bounded interval on either arrival order."""
    cid, at = clip["id"], clip["t_end"]
    app = _bundle(_context(clip))
    marks = ",".join("?" for _ in devices)
    conn.execute(
        "DELETE FROM links WHERE src_id=? AND relation IN ('copied_from_window','switched_to_window')",
        (cid,),
    )
    conn.execute(
        """DELETE FROM relation_edges WHERE evidence_raw_id=? AND dimension='execution'
           AND relation IN ('copied_from_window','switched_to_window')
           AND json_extract(metadata_json,'$.method')='deterministic_workflow@v2'""",
        (cid,),
    )
    # Only a matching foreground application can support a source claim.
    # Prefer an overlapping interval, then the most recently finished one.
    candidates = overlaps(conn, devices, at, now, source_window=True)
    matching = [r for r in candidates if app and app == _bundle(_context(r))]
    origin = max(matching, key=lambda r: (min(at, r["t_end"]), r["t_start"]), default=None)
    created = 0
    origin_ctx = _context(origin) if origin else {}
    if origin:
        created += insert(
            conn,
            cid,
            origin["id"],
            "copied_from_window",
            0.92,
            "copy_source_window",
            "deterministic_workflow@v2",
            now,
        )
    for win in conn.execute(
        f"""SELECT id,t_start,event_json FROM raw_events
            WHERE source='window' AND deleted=0 AND privacy_tier='shareable'
              AND device_id IN ({marks}) AND t_start>? AND t_start<=?
              AND (valid_until IS NULL OR valid_until>?)
            ORDER BY t_start,id""",
        (*devices, at, at + _SWITCH_MS, now),
    ):
        ctx = _context(win)
        if not app or not _bundle(ctx):
            continue
        if app == _bundle(ctx) and (
            not origin
            or not any(
                ctx.get(k) and origin_ctx.get(k) and ctx[k] != origin_ctx[k]
                for k in ("document_path", "document_name", "window_title")
            )
        ):
            continue
        delay = win["t_start"] - at
        created += insert(
            conn,
            cid,
            win["id"],
            "switched_to_window",
            0.84,
            f"copy_then_switch:{delay}ms",
            "deterministic_workflow@v2",
            now,
        )
        break
    return created


def refresh_links(
    conn: sqlite3.Connection,
    event: dict,
    devices: list[str],
    now: int,
    insert: Callable,
    *,
    replay: bool = False,
) -> int:
    source = event["source"]
    if not devices or source not in {"window", "clipboard"}:
        return 0
    if (event.get("privacy") or {}).get("tier") != "shareable":
        return 0
    if source == "clipboard":
        row = conn.execute(
            "SELECT id,t_end,event_json FROM raw_events WHERE id=?", (event["id"],)
        ).fetchone()
        return _refresh(conn, row, devices, now, insert)
    start, end = event["t_start"], event["t_end"]
    marks = ",".join("?" for _ in devices)
    count = 0
    # Use the indexed copy time, not first copy time. A repeat may be days later.
    for row in conn.execute(
        f"""SELECT id,t_end,event_json FROM raw_events
            WHERE source='clipboard' AND privacy_tier='shareable' AND deleted=0
              AND device_id IN ({marks}) AND t_end BETWEEN ? AND ?
              AND (valid_until IS NULL OR valid_until>?)""",
        (*devices, start - _SWITCH_MS, end + _SOURCE_MS, now),
    ):
        if start <= row["t_end"] <= end:
            count += insert(
                conn,
                row["id"],
                event["id"],
                "during",
                0.90,
                "interval_overlap:window",
                "deterministic_interval@v1",
                now,
            )
        if not replay:
            count += _refresh(conn, row, devices, now, insert)
    return count


def project_windows(conn: sqlite3.Connection, events: list[dict]) -> None:
    """Hydrate one page with chunked index-driven visibility-checked joins. No snapshot writes."""
    copies = {e["id"]: e for e in events if e["source"] == "clipboard"}
    if not copies:
        return
    now = now_ms()
    copy_ids = list(copies)
    for offset in range(0, len(copy_ids), _PROJECT_CHUNK_SIZE):
        chunk = copy_ids[offset : offset + _PROJECT_CHUNK_SIZE]
        marks = ",".join("?" for _ in chunk)
        for row in conn.execute(
            f"""SELECT l.src_id,l.relation,w.id,w.t_start,w.event_json,w.project,c.t_end AS copied_at
               FROM links l INDEXED BY idx_links_src
               CROSS JOIN raw_events c ON c.id=l.src_id
               CROSS JOIN raw_events w ON w.id=l.dst_id
               WHERE l.src_id IN ({marks})
                 AND l.relation IN ('copied_from_window','switched_to_window')
                 AND l.method='deterministic_workflow@v2'
                 AND c.deleted=0 AND c.privacy_tier='shareable'
                 AND (c.valid_until IS NULL OR c.valid_until>?)
                 AND w.source='window' AND w.deleted=0 AND w.privacy_tier='shareable'
                 AND (w.valid_until IS NULL OR w.valid_until>?)""",
            (*chunk, now, now),
        ):
            event = copies[row["src_id"]]
            ctx = event.setdefault("context", {})
            src = row["relation"] == "copied_from_window"
            side = "source" if src else "target"
            win = _context(row)
            ctx[f"{side}_window_event_id"] = row["id"]
            for key, col in (
                ("app", "app_name"),
                ("window_title", "window_title"),
                ("document", "document_name"),
            ):
                if win.get(col):
                    ctx[f"{side}_{key}"] = win[col]
            if src:
                if not event.get("project") and row["project"]:
                    event["project"] = row["project"]
                    ctx["project_inferred"] = True
                anchors = set(event.get("anchors") or [])
                if win.get("document_path"):
                    ctx["source_document_path"] = win["document_path"]
                    anchors.add(f"path:{win['document_path']}")
                if win.get("document_name"):
                    anchors.add(f"doc:{str(win['document_name']).lower()}")
                event["anchors"] = sorted(anchors)
            else:
                ctx["target_app_bundle"] = win.get("app_bundle")
                ctx["target_switch_delay_ms"] = row["t_start"] - row["copied_at"]
    for event in copies.values():
        ctx = event.get("context") or {}
        if ctx.get("target_app") and ctx.get("source_app"):
            parts = []
            for side in ("source", "target"):
                doc = ctx.get(f"{side}_document")
                parts.append(str(ctx[f"{side}_app"]) + (f" ({doc})" if doc else ""))
            delay = ctx["target_switch_delay_ms"] / 1000
            ctx["workflow_trail"] = f"{parts[0]} -> {parts[1]} (+{delay:.1f}s)"[:240]
