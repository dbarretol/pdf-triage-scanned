"""Where the database lives, and Windows path helpers."""

import os
import sys
from pathlib import Path

import platformdirs

APP_NAME = "pdftriage"
DB_ENV_VAR = "PDFTRIAGE_DB"
DB_FILE_NAME = "pdftriage.db"

_EXTENDED_PREFIX = "\\\\?\\"
_UNC_EXTENDED_PREFIX = "\\\\?\\UNC\\"


def default_db_path() -> Path:
    """``%LOCALAPPDATA%\\pdftriage\\pdftriage.db`` on Windows (ADR 0007)."""
    return Path(platformdirs.user_data_dir(APP_NAME, appauthor=False)) / DB_FILE_NAME


def resolve_db_path(cli_value: Path | None, configured: Path | None = None) -> tuple[Path, str]:
    """Effective database path and where it came from:
    ``--db`` > env var > ``db_path`` in ``config.toml`` (``configured``) > default.
    """
    if cli_value is not None:
        return cli_value.expanduser().resolve(), "--db"
    env = os.environ.get(DB_ENV_VAR)
    if env:
        return Path(env).expanduser().resolve(), DB_ENV_VAR
    if configured is not None:
        return configured, "config.toml"
    return default_db_path(), "default"


def to_extended(path: str) -> str:
    """Windows extended-length form (``\\\\?\\C:\\...``), so paths over 260 characters work.

    ``path`` must be absolute. A no-op on other systems or if already extended.
    """
    if sys.platform != "win32" or path.startswith(_EXTENDED_PREFIX):
        return path
    path = os.path.normpath(path)
    if path.startswith("\\\\"):  # UNC: \\server\share\...
        return _UNC_EXTENDED_PREFIX + path[2:]
    return _EXTENDED_PREFIX + path


def from_extended(path: str) -> str:
    """Inverse of :func:`to_extended`: the normal form, used as cache key and for display."""
    if path.startswith(_UNC_EXTENDED_PREFIX):
        return "\\\\" + path[len(_UNC_EXTENDED_PREFIX) :]
    if path.startswith(_EXTENDED_PREFIX):
        return path[len(_EXTENDED_PREFIX) :]
    return path
