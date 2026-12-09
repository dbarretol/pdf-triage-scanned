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


def test_stub_commands_fail_cleanly(tmp_path) -> None:
    result = runner.invoke(app, ["analyze", str(tmp_path)])
    assert result.exit_code == 1
