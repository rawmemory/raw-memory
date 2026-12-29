"""Count selected indexed channels. --compare opts into local, tracked source comparisons."""

from __future__ import annotations

import argparse
import json
import os
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from context_collectors.capture_audit import DAY
from context_collectors.capture_conversations import PROVIDERS
from context_collectors.capture_coverage import CHANNELS, report


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's default diagnostic echoes the argument, which can contain
        # an owner path, private plugin identifier or pasted selection.
        raise ValueError


def _split(items):
    return [name.strip() for item in items for name in item.split(",")]


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--source-dir", type=Path, required=True, help="Existing Hub directory")
    parser.add_argument("--collector", action="append", required=True, help=", ".join(CHANNELS))
    parser.add_argument("--provider", action="append", default=[], help="Required for ai_chat. " + ", ".join(PROVIDERS))
    parser.add_argument("--plugin-source", action="append", default=[], help="Required for plugins. Reported by slot only")
    parser.add_argument("--im-archive", type=Path, help="With --collector im --compare, verify one tracked local export")
    parser.add_argument("--compare", action="store_true", help="Read the selected channels' tracked local evidence")
    parser.add_argument("--bookmark-snapshot", action="store_true",
                        help="With browser --compare, check current bookmark checkpoints separately from dated visits")
    parser.add_argument("--fields", action="store_true",
                        help="With --compare, inspect window titles, copy times and browser reading receipts")
    parser.add_argument("--daily", action="store_true", help="Include indexed counts per UTC date")
    parser.add_argument("--days", type=int, help="Rolling window, default 7 days, maximum 90")
    parser.add_argument("--settle-minutes", type=int, help="Exclude recent minutes, default 10")
    parser.add_argument("--since-ms", type=int, help="Inclusive start timestamp with --through-ms")
    parser.add_argument("--through-ms", type=int, help="Inclusive end timestamp with --since-ms")
    try:
        args = parser.parse_args(argv)
        start, end = args.since_ms, args.through_ms
        if start is None and end is None:
            days = 7 if args.days is None else args.days
            settle = 10 if args.settle_minutes is None else args.settle_minutes
            if not 1 <= days <= 90 or not 0 <= settle < days * 1440:
                raise ValueError
            now = time.time_ns() // 1_000_000
            start, end = now - days * DAY, now - settle * 60_000
        elif args.days is not None or args.settle_minutes is not None:
            raise ValueError
        with open(os.devnull, "w") as quiet, redirect_stderr(quiet), redirect_stdout(quiet):
            result = report(
                args.source_dir.expanduser(), _split(args.collector), providers=_split(args.provider),
                plugin_sources=_split(args.plugin_source), compare=args.compare, daily=args.daily,
                im_archive=args.im_archive, bookmark_snapshot=args.bookmark_snapshot,
                since_ms=start, through_ms=end, fields=args.fields,
            )
    except ValueError:
        result = {"status": "invalid_request"}
    except (Exception, KeyboardInterrupt):
        result = {"status": "comparison_failed"}
    print(json.dumps(result, sort_keys=True))
    return {"observed_match": 0, "index_only": 1, "review": 1}.get(result["status"], 2)


if __name__ == "__main__":
    raise SystemExit(main())
