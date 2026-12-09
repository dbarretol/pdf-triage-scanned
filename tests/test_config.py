import dataclasses
import re
import tomllib
from pathlib import Path

import pytest

from pdf_triage_scanned.config import (
    THRESHOLD_RULES,
    ConfigError,
    ConfigFileError,
    check_threshold,
    default_config_path,
    load_settings,
    normalize_key,
    parse_value,
    resolve_config_path,
    set_value,
    unset_value,
)
from pdf_triage_scanned.models import Thresholds
from pdf_triage_scanned.paths import resolve_db_path


def test_every_threshold_has_a_rule() -> None:
    assert list(THRESHOLD_RULES) == [f.name for f in dataclasses.fields(Thresholds)]
    for f in dataclasses.fields(Thresholds):  # the defaults pass their own rule
        assert check_threshold(f.name, f.default) == f.default


def test_config_path(config_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert resolve_config_path() == (config_file, "PDFTRIAGE_CONFIG")
    monkeypatch.delenv("PDFTRIAGE_CONFIG")
    assert resolve_config_path() == (default_config_path(), "default")
    assert default_config_path().parent.name == "pdftriage"


def test_no_file_means_defaults(config_file: Path) -> None:
    settings = load_settings()
    assert not settings.exists
    assert settings.db_path is None
    assert settings.thresholds == Thresholds()
    assert settings.custom == ()


def test_load(config_file: Path) -> None:
    config_file.write_text(
        '\ufeffdb_path = "data/results.db"\n\n[thresholds]\nmin_page_text = 250\npure_class = 1\n',
        encoding="utf-8",
    )
    settings = load_settings()
    assert settings.exists
    # relative to the settings file, wherever the command runs
    assert settings.db_path == (config_file.parent / "data" / "results.db").resolve()
    assert settings.thresholds.min_page_text == 250
    assert settings.thresholds.pure_class == 1.0
    assert isinstance(settings.thresholds.pure_class, float)
    assert settings.custom == ("min_page_text", "pure_class")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("db_path = ", "not valid TOML"),
        ("dbpath = 'x.db'", "unknown setting 'dbpath'"),
        ("db_path = 3", "db_path must be a file path"),
        ("thresholds = 3", "must be a table"),
        ("[thresholds]\nmin_page_txt = 3", "unknown threshold 'min_page_txt'"),
        ("[thresholds]\nmin_page_text = 2.5", "min_page_text must be a whole number"),
        ("[thresholds]\nmin_page_text = -1", "min_page_text must be a whole number, 0 or more"),
        ("[thresholds]\nmin_text_chars = 0", "1 or more"),
        ("[thresholds]\nscan_coverage = 1.5", "scan_coverage must be a number above 0 and up"),
        ("[thresholds]\nscan_coverage = true", "scan_coverage must be"),
        ("[thresholds]\nscan_min_dpi = inf", "scan_min_dpi must be a number above 0"),
        ("[thresholds]\npure_class = 0.5", "pure_class must be a number above 0.5"),
        ("[thresholds]\nocr_share = 'half'", "ocr_share must be a number from 0 to 1"),
    ],
)
def test_bad_settings(config_file: Path, text: str, message: str) -> None:
    config_file.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match=re.escape(message)) as info:
        load_settings()
    assert str(config_file) in str(info.value)


def test_not_utf8(config_file: Path) -> None:
    config_file.write_bytes(b'db_path = "caf\xe9.db"')
    with pytest.raises(ConfigFileError, match="not UTF-8"):
        load_settings()


def test_keys_and_values() -> None:
    assert normalize_key("thresholds.Min_Page_Text") == "min_page_text"
    assert normalize_key("db_path") == "db_path"
    with pytest.raises(ConfigError, match="Unknown setting 'colour'"):
        normalize_key("colour")
    assert parse_value("ocr_share", "0,6") == 0.6  # Spanish decimal comma
    assert parse_value("min_page_text", "250") == 250
    with pytest.raises(ConfigError, match="whole number"):
        parse_value("min_page_text", "250.5")
    with pytest.raises(ConfigError, match=r"above 0\.5"):
        parse_value("pure_class", "0.3")
    with pytest.raises(ConfigError, match="is a folder"):
        parse_value("db_path", ".")
    assert parse_value("db_path", "x.db") == str(Path("x.db").resolve())


def test_set_and_unset(config_file: Path) -> None:
    set_value(config_file, "db_path", "D:/data/pdftriage.db")
    set_value(config_file, "min_page_text", 250)
    set_value(config_file, "ocr_share", 0.6)
    assert tomllib.loads(config_file.read_text(encoding="utf-8")) == {
        "db_path": "D:/data/pdftriage.db",
        "thresholds": {"min_page_text": 250, "ocr_share": 0.6},
    }
    assert not config_file.with_name("config.toml.tmp").exists()

    assert unset_value(config_file, "min_page_text")
    assert not unset_value(config_file, "min_page_text")
    assert unset_value(config_file, "ocr_share")
    assert unset_value(config_file, "db_path")
    assert not unset_value(config_file, "db_path")
    assert config_file.read_text(encoding="utf-8") == ""  # the empty table is gone too
    assert load_settings().custom == ()


def test_set_keeps_other_keys_and_refuses_a_broken_file(config_file: Path) -> None:
    config_file.write_text("[thresholds]\nmin_page_text = 300\n", encoding="utf-8")
    set_value(config_file, "control_sample", 5)
    assert load_settings().custom == ("min_page_text", "control_sample")

    config_file.write_text("[thresholds\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="not valid TOML"):
        set_value(config_file, "control_sample", 5)
    assert config_file.read_text(encoding="utf-8") == "[thresholds\n"  # left as it was


def test_db_path_priority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    configured = tmp_path / "configured.db"
    cli = tmp_path / "cli.db"
    assert resolve_db_path(cli, configured) == (cli, "--db")
    assert resolve_db_path(None, configured)[1] == "PDFTRIAGE_DB"
    monkeypatch.delenv("PDFTRIAGE_DB")
    assert resolve_db_path(None, configured) == (configured, "config.toml")
    assert resolve_db_path(None, None)[1] == "default"
