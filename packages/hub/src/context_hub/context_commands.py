"""Read-only entry points for Agents. Context reads never start a migration."""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

from .context_brief import build_brief, compact_json, paused
from .context_stream import RawContext, Scope
from .store import HubStore, HubStoreError


def add_commands(sub: argparse._SubParsersAction) -> None:
    brief = sub.add_parser("brief", help="Cited agenda for the next 24 hours, current blockers and decisions")
    context = sub.add_parser("context", help="Read permission-filtered evidence, changes and coverage as JSON")
    for cmd in (brief, context):
        cmd.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
        cmd.add_argument("--json", dest="as_json", action="store_true", help="Compact JSON (default)")
    brief.add_argument("--budget", type=int, default=1000, help="Estimated token limit, 200 to 4000")
    brief.add_argument("--minutes", type=int, default=240, help="Lookback for recent owner statements")
    brief.add_argument("--project", help="Explicit project filter")
    brief.add_argument("--query", help="Match within the selected brief candidates")
    actions = context.add_subparsers(dest="action", required=True)
    coverage = actions.add_parser("coverage", help="Visible counts by source, with observed gaps")
    coverage.add_argument("--days", type=int, default=30)
    page = actions.add_parser("timeline", help="Read a page, reuse the cursor with identical filters")
    for field in ("project", "source", "session-id", "query", "cursor"):
        page.add_argument("--" + field)
    page.add_argument("--since-ms", type=int, default=0)
    page.add_argument("--until-ms", type=int)
    page.add_argument("--limit", type=int, default=20)
    page.add_argument("--excerpt", type=int, default=400)
    expand = actions.add_parser("expand", help="Read a cited event at its pinned version")
    exchange = actions.add_parser("exchange", help="Read one question and its response")
    around = actions.add_parser("around", help="Read nearby messages in the same authorized thread")
    for action in (coverage, page, expand, around, exchange):
        action.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS)
        action.add_argument("--json", dest="as_json", action="store_true", help="Compact JSON (default)")
    for action in (expand, around, exchange):
        action.add_argument("id")
        action.add_argument("--stamp", required=True)
    for action in (around, exchange):
        action.add_argument("--excerpt", type=int, default=400)
    around.add_argument("--radius", type=int, default=3)
    expand.add_argument("--offset", type=int, default=0)
    expand.add_argument("--limit", type=int, default=4000)


def _read(store: HubStore, args: argparse.Namespace) -> dict:
    if args.command == "brief":
        if not 200 <= args.budget <= 4000 or not 15 <= args.minutes <= 10080:
            raise HubStoreError("Expected a 200–4000 budget and 15–10080 minutes")
        return build_brief(store, project=args.project, minutes=args.minutes, max_tokens=args.budget, query=args.query)
    stream = RawContext(store)
    if args.action == "coverage":
        return stream.coverage(days=args.days)
    if args.action == "expand":
        return stream.expand(args.id, stamp=args.stamp, offset=args.offset, limit=args.limit)
    if args.action == "around":
        from .context_exchange import around

        return around(stream, args.id, args.stamp, radius=args.radius, excerpt=args.excerpt)
    if args.action == "exchange":
        from .context_exchange import exchange

        return exchange(stream, args.id, args.stamp, args.excerpt)
    with store.read_snapshot() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='context_cursor_key'").fetchone():
            raise HubStoreError("Timeline requires an upgraded local Hub. No changes made.", 409)
        return stream.page(
            Scope(args.since_ms, args.until_ms, args.project, args.source, args.session_id, args.query),
            cursor=args.cursor, limit=args.limit, excerpt=args.excerpt,
        )


def run(args: argparse.Namespace) -> int:
    root = args.data_dir.expanduser()
    if paused(root):
        print(compact_json({"paused": True, "items": []}))
        return 0
    if not (root / "hub.sqlite3").is_file():
        print(compact_json({"error": "No local Hub database found", "status": 404}))
        return 1
    try:
        store = HubStore(root, read_only=True)
        try:
            print(compact_json(_read(store, args)))
        finally:
            store.close()
    except HubStoreError as exc:
        print(compact_json({"error": str(exc), "status": exc.status}))
        return 1
    except (OSError, sqlite3.Error, ValueError, OverflowError):
        print(compact_json({"error": "Local context unavailable. Check the Hub index.", "status": 503}))
        return 1
    return 0
