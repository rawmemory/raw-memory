"""Compare a local, independently produced source manifest to the Hub index. Aggregate output only."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from context_collectors.capture_manifest import report


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--source-dir", required=True, type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    try:
        args = parser.parse_args(argv)
        result = report(args.source_dir.expanduser(), args.manifest.expanduser())
    except Exception:
        result = {"status": "invalid_request"}
    print(json.dumps(result, sort_keys=True))
    return {"observed_match": 0, "review": 1}.get(result["status"], 2)


if __name__ == "__main__":
    raise SystemExit(main())
