import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from pdf_triage_scanned import __version__, cli
from pdf_triage_scanned.batch import Outcome
from pdf_triage_scanned.cli import app
from tests.win_helpers import set_offline, windows_only

runner = CliRunner()


def test_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert __version__ in result.stdout


def test_help_lists_commands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for command in ("analyze", "report", "prune", "tag", "untag", "config"):
        assert command in result.stdout


def test_stub_commands_fail_cleanly(tmp_path: Path) -> None:
    result = runner.invoke(app, ["tag", str(tmp_path)])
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


# --- Folders, cache and resume -----------------------------------------------------------


@pytest.fixture
def library(tmp_path: Path, sample_pdfs: dict[str, Path]) -> Path:
    """The samples, plus a subfolder with two more files: 14 PDFs."""
    root = tmp_path / "library"
    (root / "sub").mkdir(parents=True)
    for path in sample_pdfs.values():
        shutil.copy(path, root / path.name)
    shutil.copy(sample_pdfs["text"], root / "sub" / "more.pdf")
    shutil.copy(sample_pdfs["scanned"], root / "sub" / "scan.pdf")
    return root


def _analyze(*args: str) -> Result:
    result = runner.invoke(app, ["analyze", "-j", "2", *args])
    assert result.exit_code == 0, result.output
    return result


def test_analyze_folder(library: Path, isolated_db: Path) -> None:
    result = _analyze(str(library))
    assert f"Database: {isolated_db}" in result.stdout
    assert "Found 14 PDF files: 14 to analyze, 0 already cached." in result.stdout
    assert "Summary" in result.stdout
    assert "Errors in this run (3)" in result.stdout
    assert isolated_db.exists()


def test_second_run_uses_the_cache(library: Path) -> None:
    _analyze(str(library))
    result = _analyze(str(library))
    assert "14 PDF files: 0 to analyze, 14 already cached." in result.stdout

    # a changed file is analyzed again
    changed = library / "text.pdf"
    os.utime(changed, ns=(changed.stat().st_atime_ns, changed.stat().st_mtime_ns + 10**9))
    result = _analyze(str(library))
    assert "1 to analyze, 13 already cached." in result.stdout

    assert "14 to analyze" in _analyze(str(library), "--force").stdout
    assert "3 to analyze" in _analyze(str(library), "--retry-errors").stdout


def test_no_recursive(library: Path) -> None:
    result = _analyze(str(library), "--no-recursive")
    assert "Found 12 PDF files" in result.stdout


def test_db_option(library: Path, tmp_path: Path, isolated_db: Path) -> None:
    db = tmp_path / "other" / "mine.db"
    result = _analyze(str(library / "sub"), "--db", str(db))
    assert "(--db)" in result.stdout
    assert db.exists()
    assert not isolated_db.exists()


def test_interrupted_run_resumes(library: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ctrl+C keeps what was finished; the next run only does the rest."""
    real_run_batch = cli.run_batch

    def interrupted(files, on_outcome, **kwargs):  # type: ignore[no-untyped-def]
        done = 0

        def stop_after_four(outcome: Outcome) -> None:
            nonlocal done
            on_outcome(outcome)
            done += 1
            if done == 4:
                raise KeyboardInterrupt

        real_run_batch(files, stop_after_four, **kwargs)

    monkeypatch.setattr(cli, "run_batch", interrupted)
    result = runner.invoke(app, ["analyze", "-j", "2", str(library)])
    assert result.exit_code == 130
    assert "Interrupted" in result.output

    monkeypatch.setattr(cli, "run_batch", real_run_batch)
    result = _analyze(str(library))
    assert "10 to analyze, 4 already cached." in result.stdout


def test_old_database_is_recreated(library: Path, isolated_db: Path) -> None:
    _analyze(str(library))
    with sqlite3.connect(isolated_db) as con:
        con.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")
    con.close()
    result = _analyze(str(library))
    assert "was recreated" in result.output
    assert "14 to analyze, 0 already cached." in result.stdout


# --- report and prune ---------------------------------------------------------------------


def test_report_needs_results(library: Path, isolated_db: Path) -> None:
    result = runner.invoke(app, ["report", str(library)])
    assert result.exit_code == 1
    assert "No results yet" in result.output
    assert not isolated_db.exists()  # report never creates the database


def test_report_after_analyze(library: Path, tmp_path: Path) -> None:
    _analyze(str(library))
    (library / "new.pdf").write_bytes((library / "text.pdf").read_bytes())
    csv_file = tmp_path / "out" / "report.csv"
    result = runner.invoke(
        app, ["report", str(library), "-l", "SCN", "--csv", str(csv_file), "--delimiter", ";"]
    )
    assert result.exit_code == 0, result.output
    assert "Found 15 files in" in result.stdout
    assert "1 file not analyzed yet, 0 files outdated" in result.stdout
    assert "Errors (3):" in result.stdout  # corrupt, empty, encrypted
    assert "SCN files (3):" in result.stdout  # scanned, stamped_scans, sub/scan
    assert "Wrote 15 files" in result.stdout
    lines = csv_file.read_text(encoding="utf-8-sig").splitlines()
    assert lines[0].startswith("path;name;status;class;pages")
    assert len(lines) == 16


@windows_only
def test_report_counts_cloud_files_apart(library: Path) -> None:
    _analyze(str(library))
    cloud = library / "cloud.pdf"
    shutil.copy(library / "text.pdf", cloud)
    set_offline(cloud)
    result = runner.invoke(app, ["report", str(library)])
    assert result.exit_code == 0, result.output
    assert "not analyzed yet" not in result.stdout  # analyze alone would skip it again
    assert "1 file online-only (cloud), not analyzed" in result.stdout
    assert "analyze --include-cloud" in result.stdout


def test_redirected_output_takes_any_name(tmp_path: Path, sample_pdfs: dict[str, Path]) -> None:
    """Output to a pipe or file is UTF-8: names outside cp1252 must not crash the command.

    CliRunner cannot catch this: it needs the real entry point and a real pipe.
    """
    folder = tmp_path / "Ωmega"
    folder.mkdir()
    pdf = folder / "Ωmega 数学 Estadística.pdf"
    shutil.copy(sample_pdfs["text"], pdf)
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8")}
    env["PDFTRIAGE_DB"] = str(tmp_path / "pipe.db")
    for args in (["analyze", str(pdf)], ["report", str(folder), "-l", "TXT"]):
        proc = subprocess.run(
            [sys.executable, "-m", "pdf_triage_scanned", *args],
            capture_output=True, env=env, timeout=120, check=False,
        )  # fmt: skip
        assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
        assert "Ωmega 数学 Estadística.pdf" in proc.stdout.decode("utf-8")


def test_prune_preview_then_apply(library: Path) -> None:
    _analyze(str(library))
    (library / "sub" / "more.pdf").unlink()
    result = runner.invoke(app, ["prune"])
    assert result.exit_code == 0, result.output
    assert "1 file no longer exists:" in result.stdout
    assert "Preview only" in result.stdout

    result = runner.invoke(app, ["prune", str(library / "elsewhere")])
    assert "Nothing to prune." in result.stdout  # outside the folder given

    result = runner.invoke(app, ["prune", "--apply"])
    assert "Deleted 1 file from the database." in result.stdout
    assert "Nothing to prune." in runner.invoke(app, ["prune"]).stdout
