"""Database location, Windows path helpers and file discovery."""

import shutil
import unicodedata
from pathlib import Path

import pytest

from pdf_triage_scanned.discover import discover
from pdf_triage_scanned.paths import (
    DB_ENV_VAR,
    default_db_path,
    existing_path,
    from_extended,
    resolve_db_path,
    to_extended,
)
from tests.win_helpers import set_offline, windows_only

# --- Database path -----------------------------------------------------------------------


def test_db_path_priority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DB_ENV_VAR, str(tmp_path / "env.db"))
    assert resolve_db_path(tmp_path / "cli.db") == ((tmp_path / "cli.db").resolve(), "--db")
    assert resolve_db_path(None) == ((tmp_path / "env.db").resolve(), DB_ENV_VAR)
    monkeypatch.delenv(DB_ENV_VAR)
    assert resolve_db_path(None) == (default_db_path(), "default")


def test_default_db_path_is_in_user_data_dir() -> None:
    path = default_db_path()
    assert path.name == "pdftriage.db"
    assert path.parent.name == "pdftriage"


# --- Extended-length paths ---------------------------------------------------------------


@windows_only
def test_extended_round_trip() -> None:
    assert to_extended(r"C:\a\b.pdf") == "\\\\?\\C:\\a\\b.pdf"
    assert to_extended(r"\\server\share\b.pdf") == "\\\\?\\UNC\\server\\share\\b.pdf"
    for p in (r"C:\a\b.pdf", r"\\server\share\b.pdf"):
        assert from_extended(to_extended(p)) == p
    assert to_extended(to_extended(r"C:\a")) == to_extended(r"C:\a")


def test_from_extended_leaves_normal_paths() -> None:
    assert from_extended("/home/x.pdf") == "/home/x.pdf"


# --- Accents -----------------------------------------------------------------------------


def test_existing_path_finds_the_other_form(tmp_path: Path) -> None:
    def nfc(text: str) -> str:
        return unicodedata.normalize("NFC", text)

    folder = tmp_path / unicodedata.normalize("NFD", "Admisión")
    folder.mkdir()
    pdf = folder / unicodedata.normalize("NFD", "geometría.pdf")
    pdf.write_bytes(b"%PDF-1.4")
    typed = tmp_path / nfc("Admisión")
    assert existing_path(typed).samefile(folder)
    assert existing_path(typed / nfc("geometría.pdf")).samefile(pdf)
    assert existing_path(pdf) == pdf
    missing = typed / nfc("álgebra.pdf")
    assert existing_path(missing) == missing


# --- Discovery ---------------------------------------------------------------------------


@pytest.fixture
def tree(tmp_path: Path, sample_pdfs: dict[str, Path]) -> Path:
    root = tmp_path / "lib"
    (root / "sub" / "deep").mkdir(parents=True)
    shutil.copy(sample_pdfs["text"], root / "b.pdf")
    shutil.copy(sample_pdfs["text"], root / "A.PDF")
    (root / "notes.txt").write_text("not a pdf")
    shutil.copy(sample_pdfs["scanned"], root / "sub" / "c.pdf")
    shutil.copy(sample_pdfs["ocr"], root / "sub" / "deep" / "d.pdf")
    return root


def _names(paths: list[str], root: Path) -> list[str]:
    return [Path(p).relative_to(root.resolve()).as_posix() for p in paths]


def test_discover_recursive(tree: Path) -> None:
    found = discover(tree)
    assert _names([f.path for f in found.files], tree) == [
        "A.PDF",
        "b.pdf",
        "sub/c.pdf",
        "sub/deep/d.pdf",
    ]
    assert all(f.size > 0 and f.mtime_ns > 0 for f in found.files)
    assert not found.cloud_only


def test_discover_not_recursive(tree: Path) -> None:
    found = discover(tree, recursive=False)
    assert _names([f.path for f in found.files], tree) == ["A.PDF", "b.pdf"]


def test_discover_single_file(tree: Path) -> None:
    found = discover(tree / "sub" / "c.pdf")
    assert _names([f.path for f in found.files], tree) == ["sub/c.pdf"]


def test_discover_empty_folder(tmp_path: Path) -> None:
    assert discover(tmp_path).files == []


@windows_only
def test_discover_skips_online_only_files(tree: Path) -> None:
    set_offline(tree / "b.pdf")
    found = discover(tree)
    assert _names([f.path for f in found.cloud_only], tree) == ["b.pdf"]
    assert "b.pdf" not in _names([f.path for f in found.files], tree)

    found = discover(tree, include_cloud=True)
    assert "b.pdf" in _names([f.path for f in found.files], tree)
    assert not found.cloud_only


@windows_only
def test_discover_long_paths(tmp_path: Path, sample_pdfs: dict[str, Path]) -> None:
    deep = tmp_path.resolve()
    while len(str(deep)) < 300:
        deep = deep / ("d" * 40)
    Path(to_extended(str(deep))).mkdir(parents=True)
    target = deep / "long.pdf"
    shutil.copyfile(sample_pdfs["text"], to_extended(str(target)))

    found = discover(tmp_path)
    assert [f.path for f in found.files] == [str(target)]
    assert found.files[0].open_path.startswith("\\\\?\\")
