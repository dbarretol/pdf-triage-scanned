"""Batch-classify PDFs as native text, scanned, scanned with OCR, or mixed."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("pdf-triage-scanned")
except PackageNotFoundError:  # pragma: no cover - running from a source tree without install
    __version__ = "0.0.0"
