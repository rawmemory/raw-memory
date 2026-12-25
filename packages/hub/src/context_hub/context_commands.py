"""Read-only entry points for Agents. Context reads never start a migration."""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

from .agent_pause import paused_result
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
    coverage.add_argument("--project", help="Explicit project assignments only")
    coverage.add_argument("--source")
    coverage.add_argument("--session-id")
    coverage.add_argument("--compact", action="store_true", help="One row per source without day lists")
    reviews = actions.add_parser("reviews", help="Check up to five recent reply pairs from a scanned local inventory")
    reviews.add_argument("--project", help="Explicit project filter")
    reviews.add_argument("--limit", type=int, default=5)
    reviews.add_argument(
        "--unclassified", action="store_true", help="Only other recent replies for an explicit second look",
    )
    reviews.add_argument(
        "--snapshot", action="store_true", help="Use a transient 72-hour scan only if no owner inventory exists",
    )
    page = actions.add_parser("timeline", help="Read a page, reuse the cursor with identical filters")
    recent = actions.add_parser("snapshot", help="Newest visible evidence without incremental state")
    page.add_argument("--cursor")
    for listing in (page, recent):
        for field in ("project", "source", "session-id"):
            listing.add_argument("--" + field)
        listing.add_argument("--query", help="Filter text inside the selected window")
        listing.add_argument("--since-ms", type=int, default=0)
        listing.add_argument("--until-ms", type=int)
        listing.add_argument("--limit", type=int, default=20)
        listing.add_argument("--excerpt", type=int, default=400)
    expand = actions.add_parser("expand", help="Read a cited event at its pinned version")
    exchange = actions.add_parser("exchange", help="Read one question and its response")
    around = actions.add_parser("around", help="Read nearby messages in the same authorized thread")
    for action in (coverage, reviews, page, recent, expand, around, exchange):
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
    if args.action == "reviews":
        from .todo_attention import recent_reviews
        from .todo_board import TodoBoard

        return recent_reviews(
            TodoBoard(store), project=args.project, limit=args.limit,
            unclassified=args.unclassified, snapshot=args.snapshot,
        )
    stream = RawContext(store)
    if args.action == "coverage":
        return stream.coverage(
            days=args.days, project=args.project, source=args.source,
            session_id=args.session_id, compact=args.compact,
        )
    if args.action == "expand":
        return stream.expand(args.id, stamp=args.stamp, offset=args.offset, limit=args.limit)
    if args.action == "around":
        from .context_exchange import around

        return around(stream, args.id, args.stamp, radius=args.radius, excerpt=args.excerpt)
    if args.action == "exchange":
        from .context_exchange import exchange

        return exchange(stream, args.id, args.stamp, args.excerpt)
    scope = Scope(args.since_ms, args.until_ms, args.project, args.source, args.session_id, args.query)
    if args.action == "snapshot":
        return stream.snapshot(scope, limit=args.limit, excerpt=args.excerpt)
    with store.read_snapshot() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='context_cursor_key'").fetchone():
            raise HubStoreError(
                "Timeline requires an upgraded local Hub. Try raw-memory context snapshot for a one-time read.", 409,
            )
        return stream.page(scope, cursor=args.cursor, limit=args.limit, excerpt=args.excerpt)


def run(args: argparse.Namespace) -> int:
    root = args.data_dir.expanduser()
    action = getattr(args, "action", None)
    if paused(root):
        print(compact_json(paused_result(action)))
        return 0
    if not (root / "hub.sqlite3").is_file():
        print(compact_json({"error": "No local Hub database found", "status": 404}))
        return 1
    try:
        store = HubStore(root, read_only=True)
        try:
            rendered = compact_json(_read(store, args))
            print(compact_json(paused_result(action)) if paused(root) else rendered)
        finally:
            store.close()
    except HubStoreError as exc:
        print(compact_json({"error": str(exc), "status": exc.status}))
        return 1
    except (OSError, sqlite3.Error, ValueError, OverflowError):
        print(compact_json({"error": "Local context unavailable. Check the Hub index.", "status": 503}))
        return 1
    return 0
