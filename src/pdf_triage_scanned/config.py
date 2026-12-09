"""The settings file, ``config.toml``: where the database lives and the classifier thresholds.

Everything in it is optional; a missing file means every default. Example::

    db_path = "D:/data/pdftriage.db"

    [thresholds]
    min_page_text = 250

Unknown keys and out-of-range values are errors, so a typo never goes unnoticed.
"""

import dataclasses
import math
import os
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import platformdirs
import tomli_w

from pdf_triage_scanned.models import Thresholds
from pdf_triage_scanned.paths import APP_NAME

CONFIG_ENV_VAR = "PDFTRIAGE_CONFIG"
CONFIG_FILE_NAME = "config.toml"
DB_KEY = "db_path"
THRESHOLDS_TABLE = "thresholds"

_DEFAULTS = Thresholds()


class ConfigError(Exception):
    """The settings file cannot be read, or a setting is not valid."""


class ConfigFileError(ConfigError):
    """The settings file cannot be read at all (not TOML, not UTF-8, no access): only an
    editor fixes it, since ``config set`` and ``config unset`` must read it first.
    """


@dataclass(frozen=True, slots=True)
class _Rule:
    kind: type[int] | type[float]
    ok: Callable[[float], bool]
    wanted: str  # completes "<name> must be ..."


_ABOVE_0_UP_TO_1 = _Rule(float, lambda v: 0 < v <= 1, "a number above 0 and up to 1")

# One rule per field of Thresholds (a test checks they match).
THRESHOLD_RULES: dict[str, _Rule] = {
    "scan_min_dpi": _Rule(float, lambda v: v > 0, "a number above 0"),
    "large_image_share": _ABOVE_0_UP_TO_1,
    "scan_coverage": _ABOVE_0_UP_TO_1,
    "image_only_coverage": _ABOVE_0_UP_TO_1,
    "min_text_chars": _Rule(int, lambda v: v >= 1, "a whole number, 1 or more"),
    "min_page_text": _Rule(int, lambda v: v >= 0, "a whole number, 0 or more"),
    "control_sample": _Rule(int, lambda v: v >= 0, "a whole number, 0 or more"),
    # At 0.5 or less a document could qualify as pure text and pure image at once.
    "pure_class": _Rule(float, lambda v: 0.5 < v <= 1, "a number above 0.5 and up to 1"),
    "ocr_share": _Rule(float, lambda v: 0 <= v <= 1, "a number from 0 to 1"),
}

KEYS = (DB_KEY, *THRESHOLD_RULES)


def default_config_path() -> Path:
    """``%APPDATA%\\pdftriage\\config.toml`` on Windows (ADR 0007)."""
    config_dir = platformdirs.user_config_dir(APP_NAME, appauthor=False, roaming=True)
    return Path(config_dir) / CONFIG_FILE_NAME


def resolve_config_path() -> tuple[Path, str]:
    """Settings file in use and where that came from: ``PDFTRIAGE_CONFIG`` > default."""
    env = os.environ.get(CONFIG_ENV_VAR)
    if env:
        return Path(env).expanduser().resolve(), CONFIG_ENV_VAR
    return default_config_path(), "default"


@dataclass(frozen=True, slots=True)
class Settings:
    """The settings file as read. ``custom`` names the thresholds the file sets."""

    path: Path
    path_source: str
    exists: bool
    db_path: Path | None = None
    thresholds: Thresholds = _DEFAULTS
    custom: tuple[str, ...] = ()


def load_settings() -> Settings:
    """Read and check the settings file. Raises ConfigError with a message for the user."""
    path, source = resolve_config_path()
    raw = read_raw(path)
    exists = path.is_file()
    unknown = sorted(raw.keys() - {DB_KEY, THRESHOLDS_TABLE})
    if unknown:
        raise ConfigError(f"{path}: unknown setting {_names(unknown)}. Known: {', '.join(KEYS)}.")

    db_path = None
    if DB_KEY in raw:
        value = raw[DB_KEY]
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"{path}: {DB_KEY} must be a file path in quotes.")
        db_path = Path(value).expanduser()
        if not db_path.is_absolute():  # relative to the settings file, not to the shell
            db_path = path.parent / db_path
        db_path = db_path.resolve()

    table = raw.get(THRESHOLDS_TABLE, {})
    if not isinstance(table, dict):
        raise ConfigError(f"{path}: '{THRESHOLDS_TABLE}' must be a table ([{THRESHOLDS_TABLE}]).")
    unknown = sorted(table.keys() - THRESHOLD_RULES.keys())
    if unknown:
        raise ConfigError(
            f"{path}: unknown threshold {_names(unknown)}. Known: {', '.join(THRESHOLD_RULES)}."
        )
    values: dict[str, Any] = {}
    for name, value in table.items():
        try:
            values[name] = check_threshold(name, value)
        except ConfigError as exc:
            raise ConfigError(f"{path}: {exc}") from None
    return Settings(
        path=path,
        path_source=source,
        exists=exists,
        db_path=db_path,
        thresholds=dataclasses.replace(_DEFAULTS, **values),
        custom=tuple(n for n in THRESHOLD_RULES if n in values),
    )


def _names(names: list[str]) -> str:
    return ", ".join(f"'{n}'" for n in names)


def read_raw(path: Path) -> dict[str, Any]:
    """The file's TOML as a dict; empty if there is no file."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ConfigFileError(f"Cannot read {path}: {exc.strerror or exc}") from None
    try:
        return tomllib.loads(data.decode("utf-8-sig"))  # Notepad may add a BOM
    except UnicodeDecodeError:
        raise ConfigFileError(f"{path} is not UTF-8 text.") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigFileError(f"{path} is not valid TOML: {exc}") from None


def check_threshold(name: str, value: object) -> int | float:
    """``value`` as the type of threshold ``name``, if it is in range."""
    rule = THRESHOLD_RULES[name]
    number: int | float
    if rule.kind is int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{name} must be {rule.wanted}, not {value!r}.")
        number = value
    else:
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ConfigError(f"{name} must be {rule.wanted}, not {value!r}.")
        number = float(value)
        if not math.isfinite(number):
            raise ConfigError(f"{name} must be {rule.wanted}, not {value!r}.")
    if not rule.ok(number):
        raise ConfigError(f"{name} must be {rule.wanted}, not {value!r}.")
    return number


def normalize_key(key: str) -> str:
    """``db_path`` or a threshold name; ``thresholds.<name>`` is accepted too."""
    name = key.strip().lower().removeprefix(f"{THRESHOLDS_TABLE}.")
    if name not in KEYS:
        raise ConfigError(f"Unknown setting '{key}'. Known: {', '.join(KEYS)}.")
    return name


def parse_value(key: str, text: str) -> str | int | float:
    """A value typed on the command line, checked. ``db_path`` becomes absolute."""
    if key == DB_KEY:
        if not text.strip():
            raise ConfigError(f"{DB_KEY} must be a file path.")
        path = Path(text).expanduser().resolve()
        if path.is_dir():
            raise ConfigError(f"{path} is a folder: {DB_KEY} must be a file path.")
        return str(path)
    text = text.strip().replace(",", ".")  # 0,5 as written with a Spanish keyboard
    rule = THRESHOLD_RULES[key]
    try:
        number = int(text) if rule.kind is int else float(text)
    except ValueError:
        raise ConfigError(f"{key} must be {rule.wanted}, not '{text}'.") from None
    return check_threshold(key, number)


def set_value(path: Path, key: str, value: str | int | float) -> None:
    """Write one setting, keeping the others. Comments in the file are not kept."""
    raw = read_raw(path)
    if key == DB_KEY:
        raw[DB_KEY] = value
    else:
        table = raw.setdefault(THRESHOLDS_TABLE, {})
        if not isinstance(table, dict):
            raise ConfigError(f"{path}: '{THRESHOLDS_TABLE}' must be a table.")
        table[key] = value
    _write(path, raw)


def unset_value(path: Path, key: str) -> bool:
    """Remove one setting from the file, so its default applies. False if it was not set."""
    raw = read_raw(path)
    if key == DB_KEY:
        if raw.pop(DB_KEY, None) is None:
            return False
    else:
        table = raw.get(THRESHOLDS_TABLE)
        if not isinstance(table, dict) or table.pop(key, None) is None:
            return False
        if not table:
            del raw[THRESHOLDS_TABLE]
    _write(path, raw)
    return True


def _write(path: Path, raw: dict[str, Any]) -> None:
    """Replace the file in one step: a crash never leaves it half written."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.tmp")
        tmp.write_text(tomli_w.dumps(raw), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        raise ConfigError(f"Cannot write {path}: {exc.strerror or exc}") from None
