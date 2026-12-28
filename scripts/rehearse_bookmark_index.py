"""Exercise a device-column correction in isolation. No write-back option."""
import json
import sys
from pathlib import Path

from context_collectors.bookmark_rehearsal import rehearse

if __name__ == "__main__":
    try:
        if len(sys.argv) != 2:
            raise ValueError
        print(json.dumps(rehearse(Path(sys.argv[1]))))
    except Exception:
        print('{"status":"unavailable"}')
        sys.exit(1)
