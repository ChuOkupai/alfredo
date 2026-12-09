"""Alfredo: Local encrypted AI second brain."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("alfredo")
except PackageNotFoundError:  # pragma: no cover - running from a source tree without metadata
    __version__ = "0.0.0+unknown"
