"""Context Hub v2 core package."""

from __future__ import annotations

from importlib import metadata as _importlib_metadata

try:
    __version__ = _importlib_metadata.version("context-instrumentality")
except _importlib_metadata.PackageNotFoundError:
    __version__ = "0.5.0b10"

__all__ = ["__version__"]
