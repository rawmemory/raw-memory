"""Shared location for the local Hub, independent of its transport."""

from __future__ import annotations

import os
from pathlib import Path


def default_data_dir() -> Path:
    if env := os.environ.get("CONTEXT_HUB_DATA_DIR"):
        return Path(env).expanduser()
    return Path.home() / ".local" / "share" / "context-hub-v2"
