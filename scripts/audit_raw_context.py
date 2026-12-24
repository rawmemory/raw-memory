"""Owner-only audit of a time window. No migration, repair or content export."""

import argparse
import json
from pathlib import Path

from context_hub.context_audit import report
from context_hub.models import now_ms


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", required=True, type=Path)
    parser.add_argument("--since-ms", type=int)
    parser.add_argument("--until-ms", type=int, default=now_ms())
    args = parser.parse_args()
    start = args.since_ms if args.since_ms is not None else args.until_ms - 30 * 86400000
    result = report(args.source_dir, start, args.until_ms)
    print(json.dumps(result, indent=2))
    if result["status"] == "unavailable":
        return 2
    return 0 if result["status"] == "consistent" else 1


if __name__ == "__main__":
    raise SystemExit(main())
