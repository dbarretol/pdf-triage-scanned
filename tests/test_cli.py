import os
import shutil
import sqlite3
import subprocess
import sys
import unicodedata
from pathlib import Path

import pytest
from rich.console import Console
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
    for command in ("analyze", "report", "prune", "tag", "untag", "trace", "config"):
        assert command in result.stdout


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


def test_paths_with_accents_stored_apart(tmp_path: Path, sample_pdfs: dict[str, Path]) -> None:
    folder = tmp_path / unicodedata.normalize("NFD", "Admisión")
    folder.mkdir()
    shutil.copy(sample_pdfs["text"], folder / unicodedata.normalize("NFD", "ADMISIÓN.pdf"))
    typed = tmp_path / unicodedata.normalize("NFC", "Admisión")
    pdf = typed / unicodedata.normalize("NFC", "ADMISIÓN.pdf")
    for args in (["analyze", pdf], ["report", typed], ["tag", pdf, "--apply"], ["untag", typed]):
        result = runner.invoke(app, [str(a) for a in args])
        assert result.exit_code == 0, result.output
    assert [p.name[:6] for p in folder.iterdir()] == ["[TXT] "]


@pytest.mark.parametrize("command", ["analyze", "report", "tag", "untag"])
def test_missing_path(command: str, tmp_path: Path) -> None:
    result = runner.invoke(app, [command, str(tmp_path / "no existe ñ")])
    assert result.exit_code == 2
    assert "does not exist" in result.output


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


# --- Tag and untag -------------------------------------------------------------------------


def test_tag_needs_results(library: Path) -> None:
    result = runner.invoke(app, ["tag", str(library)])
    assert result.exit_code == 1
    assert "run 'pdftriage analyze <folder>' first" in result.output


def test_tag_preview_apply_and_undo(library: Path, isolated_db: Path) -> None:
    _analyze(str(library))
    before = sorted(p.name for p in library.rglob("*.pdf"))

    result = runner.invoke(app, ["tag", str(library)])
    assert result.exit_code == 0, result.output
    assert "14 files to rename:" in result.stdout
    assert "sub/more.pdf  ->  [TXT] more.pdf".replace("/", os.sep) in result.stdout
    assert "Preview only" in result.stdout
    assert sorted(p.name for p in library.rglob("*.pdf")) == before  # nothing renamed

    result = runner.invoke(app, ["tag", str(library), "--apply"])
    assert result.exit_code == 0, result.output
    assert "Renamed 14 files." in result.stdout
    assert (library / "sub" / "[SCN] scan.pdf").exists()
    assert (isolated_db.parent / "renames.jsonl").exists()

    result = runner.invoke(app, ["tag", str(library)])
    assert "14 files already tagged." in result.stdout
    assert "Nothing to rename." in result.stdout
    report = runner.invoke(app, ["report", str(library)])
    assert "Not in the report" not in report.stdout  # results followed the renames
    listed = runner.invoke(app, ["report", str(library), "-l", "SCN"]).stdout
    assert str((library / "sub" / "[SCN] scan.pdf").resolve()) in listed  # backslash kept

    result = runner.invoke(app, ["untag", "--undo"])
    assert "Undoing run" in result.stdout and "Preview only" in result.stdout
    assert f"Folder: {library.resolve()}" in result.stdout
    assert "  [SCN] scanned.pdf  ->  scanned.pdf" in result.stdout  # relative to it
    result = runner.invoke(app, ["untag", "--undo", "--apply"])
    assert result.exit_code == 0, result.output
    assert "Renamed 14 files." in result.stdout
    assert sorted(p.name for p in library.rglob("*.pdf")) == before
    assert "Nothing to undo" in runner.invoke(app, ["untag", "--undo"]).stdout


def test_tag_pages_only(library: Path) -> None:
    runner.invoke(app, ["analyze", str(library)])
    result = runner.invoke(app, ["tag", str(library), "--pages-only"])
    assert result.exit_code == 0
    assert "No page count:" in result.stdout
    assert "p].pdf" in result.stdout and "[SCN]" not in result.stdout
    for extra in (["--detail"], ["--position", "suffix"]):
        assert runner.invoke(app, ["tag", str(library), "--pages-only", *extra]).exit_code == 2


def test_tag_tells_what_it_leaves(library: Path) -> None:
    (library / "scanned_clean.json").write_text("{}")
    runner.invoke(app, ["analyze", str(library)])
    result = runner.invoke(app, ["tag", str(library), "--apply"])
    assert result.exit_code == 0
    assert "tied by name to files beside them (1;" in result.stdout
    assert (library / "scanned.pdf").exists()
    result = runner.invoke(app, ["tag", str(library), "--apply", "--include-linked"])
    assert "tied by name" not in result.stdout
    assert (library / "[SCN] scanned.pdf").exists()


def test_untag_folder(library: Path) -> None:
    (library / "[SCN] old tag.pdf").write_bytes(b"%PDF-1.4")
    result = runner.invoke(app, ["untag", str(library), "--apply"])  # no database needed
    assert result.exit_code == 0, result.output
    assert "Renamed 1 file." in result.stdout
    assert (library / "old tag.pdf").exists()


@pytest.mark.parametrize("args", [[], ["--undo", "."]])
def test_untag_needs_folder_or_undo(args: list[str]) -> None:
    result = runner.invoke(app, ["untag", *args])
    assert result.exit_code == 2


@pytest.mark.parametrize(
    "text",
    [
        "C:\\books\\[SCN] a.pdf",
        "C:\\books\\[bold] a.pdf",
        "C:\\books\\\\[x] [y] \\[Z]",
        "[MIX40] plain [red]not a style[/]",
        "folder\\",
        "a:smile:b",
    ],
)
def test_paths_print_verbatim(text: str) -> None:
    console = Console(record=True, width=200, emoji=False)
    console.print(f"[dim]>[/] {cli._esc(text)}[dim] <[/]")  # a tag right after, as in cli
    assert console.export_text() == f"> {text} <\n"


# --- config -------------------------------------------------------------------------------


def _config(*args: str, code: int = 0) -> Result:
    result = runner.invoke(app, ["config", *args])
    assert result.exit_code == code, result.output
    return result


def test_config_show_defaults(config_file: Path, isolated_db: Path) -> None:
    result = _config("show")
    assert f"Settings file: {config_file}" in result.stdout
    assert "not created yet" in result.stdout
    assert f"Database: {isolated_db} (PDFTRIAGE_DB)" in result.stdout
    assert "renames.jsonl" in result.stdout
    assert "min_page_text" in result.stdout
    assert "config.toml" not in result.stdout.split("Thresholds")[1]
    assert not config_file.exists()  # show never creates it


def test_config_set_and_unset(config_file: Path) -> None:
    result = _config("set", "min_page_text", "250")
    assert f"Set min_page_text = 250 in {config_file}" in result.stdout
    assert "outdated" in result.stdout
    assert "config.toml" in _config("show").stdout.split("Thresholds")[1]

    assert "must be a whole number" in _config("set", "min_page_text", "lots", code=2).output
    assert "Unknown setting 'colour'" in _config("set", "colour", "red", code=2).output

    assert "the default applies" in _config("unset", "thresholds.min_page_text").stdout
    assert "already has its default" in _config("unset", "min_page_text").stdout


def test_config_db_path(
    library: Path, tmp_path: Path, isolated_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "configured.db"
    assert "wins over db_path" in _config("set", "db_path", str(db)).stdout
    monkeypatch.delenv("PDFTRIAGE_DB")
    result = _analyze(str(library / "sub"))
    assert f"Database: {db} (config.toml)" in result.stdout
    assert db.exists()
    assert not isolated_db.exists()
    assert "(--db)" in _analyze(str(library / "sub"), "--db", str(isolated_db)).stdout


def test_thresholds_reach_the_analysis(sample_pdfs: dict[str, Path], tmp_path: Path) -> None:
    book = tmp_path / "mostly_text.pdf"  # 39 text pages and 1 scanned: 97.5 % text
    shutil.copy(sample_pdfs["mostly_text"], book)
    assert "[TXT]" in _analyze(str(book)).stdout

    _config("set", "pure_class", "0,99")
    result = runner.invoke(app, ["report", str(tmp_path)])
    assert "Thresholds from config.toml: pure_class=0.99" in result.stdout
    assert "1 file outdated" in result.stdout
    result = _analyze(str(book))
    assert "[MIX]" in result.stdout

    _config("unset", "pure_class")
    assert "[TXT]" in _analyze(str(book)).stdout


def test_bad_config_stops_commands(config_file: Path, library: Path) -> None:
    config_file.write_text("[thresholds]\nmin_page_text = -1\n", encoding="utf-8")
    result = runner.invoke(app, ["analyze", str(library)])
    assert result.exit_code == 2
    assert "Bad settings file" in result.output
    assert "min_page_text must be a whole number, 0 or more" in result.output
    assert "config unset <name>" in result.output
    assert runner.invoke(app, ["untag", "--undo"]).exit_code == 2

    result = _config("show", code=2)
    assert f"Settings file: {config_file}" in result.stdout  # says which file to fix
    result = _config("set", "control_sample", "5")
    assert "still has a problem" in result.output
    _config("unset", "min_page_text")
    _config("show")


def test_unreadable_config_needs_an_editor(config_file: Path, library: Path) -> None:
    config_file.write_text("[thresholds\n", encoding="utf-8")
    result = runner.invoke(app, ["analyze", str(library)])
    assert result.exit_code == 2
    assert "not valid TOML" in result.output
    assert "text editor" in result.output
    assert "config unset" not in result.output  # it cannot read the file either
    assert "not valid TOML" in _config("unset", "min_page_text", code=2).output


def test_tag_after_a_threshold_change(sample_pdfs: dict[str, Path], tmp_path: Path) -> None:
    shutil.copy(sample_pdfs["scanned"], tmp_path / "scan.pdf")
    _analyze(str(tmp_path))
    _config("set", "min_page_text", "250")
    result = runner.invoke(app, ["tag", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "1 file not analyzed yet or outdated (changed, or analyzed with other rules)" in (
        result.stdout
    )
