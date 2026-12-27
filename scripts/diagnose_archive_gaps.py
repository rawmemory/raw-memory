"""Audit missing L1 rows over all archived history. Writes require separate owner approval."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from context_hub.archive_repair import END, diagnose


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--source-dir", required=True, type=Path)
    parser.add_argument("--since-ms", type=int, default=0)
    parser.add_argument("--until-ms", type=int, default=END)
    parser.add_argument("--apply", action="store_true", help="Restore approved L1 rows atomically")
    parser.add_argument("--confirm-plan", help="Exact plan from the owner's reviewed read-only run")
    args = parser.parse_args()
    if args.apply != (args.confirm_plan is not None):
        report = {"status": "confirmation_required"}
    else:
        try:
            report = diagnose(
                args.source_dir, args.since_ms, args.until_ms, confirm_plan=args.confirm_plan,
            )
        except Exception:
            # Exceptions may include private data, absolute paths or record identifiers.
            report = {"status": "unavailable"}
    report["mode"] = "apply" if args.apply else "dry_run"
    print(json.dumps(report, sort_keys=True))
    return 0 if report["status"] in {"ok", "applied", "unchanged"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
