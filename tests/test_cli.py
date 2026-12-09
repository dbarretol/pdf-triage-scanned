from pathlib import Path

from typer.testing import CliRunner

from pdf_triage_scanned import __version__
from pdf_triage_scanned.cli import app

runner = CliRunner()


def test_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert __version__ in result.stdout


def test_help_lists_commands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for command in ("analyze", "report", "tag", "untag", "config"):
        assert command in result.stdout


def test_stub_commands_fail_cleanly(tmp_path: Path) -> None:
    result = runner.invoke(app, ["report", str(tmp_path)])
    assert result.exit_code == 1


def test_analyze_folder_not_supported_yet(tmp_path: Path) -> None:
    result = runner.invoke(app, ["analyze", str(tmp_path)])
    assert result.exit_code == 1


def test_analyze_file(sample_pdfs: dict[str, Path]) -> None:
    result = runner.invoke(app, ["analyze", str(sample_pdfs["mixed"])])
    assert result.exit_code == 0
    assert "[MIX]" in result.stdout
    assert "scanned: 4" in result.stdout


def test_analyze_file_pages(sample_pdfs: dict[str, Path]) -> None:
    result = runner.invoke(app, ["analyze", "--full", "--pages", str(sample_pdfs["ocr"])])
    assert result.exit_code == 0
    assert "[OCR]" in result.stdout
    assert "(full)" in result.stdout
    assert result.stdout.count("ocr") >= 5  # one row per page


def test_analyze_error_file(sample_pdfs: dict[str, Path]) -> None:
    result = runner.invoke(app, ["analyze", str(sample_pdfs["encrypted"])])
    assert result.exit_code == 0
    assert "[ERR]" in result.stdout
    assert "encrypted" in result.stdout
