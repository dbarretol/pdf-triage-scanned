"""Where the database lives, and Windows path helpers."""

import os
import sys
import unicodedata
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


def existing_path(path: Path) -> Path:
    """``path``, or the file or folder it names when the accents are stored another way.

    ``ó`` can be one character (NFC) or two (NFD, usual in files that come from macOS). Windows
    takes them as different names, although they look the same and typing a name gives NFC.
    ``path`` is returned as is when nothing matches, or when several names do.
    """
    if path.exists() or path.as_posix().isascii():
        return path
    found = Path(path.anchor)
    for part in path.parts[1:] if path.anchor else path.parts:
        if part == ".." or (found / part).exists():
            found /= part
            continue
        wanted = unicodedata.normalize("NFC", part)
        try:
            same = [p for p in found.iterdir() if unicodedata.normalize("NFC", p.name) == wanted]
        except OSError:
            return path
        if len(same) != 1:
            return path
        found = same[0]
    return found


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
