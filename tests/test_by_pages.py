"""``by-pages``: page ranges, moves to subfolders, and undo."""

import sqlite3
from pathlib import Path

import pymupdf
import pytest
from typer.testing import CliRunner

from pdf_triage_scanned import by_pages
from pdf_triage_scanned.by_pages import (
    DEFAULT_RANGES,
    PageRange,
    RangeError,
    auto_ranges,
    parse_ranges,
    plan_moves,
)
from pdf_triage_scanned.cache import Cache
from pdf_triage_scanned.cli import app
from tests.pdf_factory import make_corrupt, make_encrypted

runner = CliRunner()


def _pdf(path: Path, pages: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open()
    for _ in range(pages):
        doc.new_page()
    doc.save(path)
    return path


def _run(*args: object, code: int = 0) -> str:
    result = runner.invoke(app, [str(a) for a in args])
    assert result.exit_code == code, result.output
    return result.output


def _tree(folder: Path) -> list[str]:
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*"))


@pytest.fixture
def books(tmp_path: Path) -> Path:
    folder = tmp_path / "books"
    _pdf(folder / "short.pdf", 2)
    _pdf(folder / "medium.PDF", 12)
    _pdf(folder / "long.pdf", 160)
    _pdf(folder / "sub" / "inner.pdf", 3)
    return folder


# --- Ranges ---


@pytest.mark.parametrize(
    ("pages", "folder"),
    [
        (1, "0001_a_0005_paginas"),
        (5, "0001_a_0005_paginas"),
        (6, "0006_a_0010_paginas"),
        (100, "0051_a_0100_paginas"),
        (150, "0101_a_0150_paginas"),
        (151, "0151_o_mas_paginas"),
        (9999, "0151_o_mas_paginas"),
    ],
)
def test_default_ranges(pages: int, folder: str) -> None:
    assert [r.folder for r in DEFAULT_RANGES if pages in r] == [folder]


def test_folder_names_sort_in_page_order() -> None:
    names = [r.folder for r in DEFAULT_RANGES]
    assert names == sorted(names)
    assert PageRange(9000, 12000).folder == "9000_a_12000_paginas"


@pytest.mark.parametrize("text", ["1-10, 11-50 ,51+", "1-10,11-50,51-"])
def test_parse_ranges(text: str) -> None:
    assert parse_ranges(text) == (PageRange(1, 10), PageRange(11, 50), PageRange(51, None))


def test_parse_a_single_page_range() -> None:
    assert parse_ranges("1,2+") == (PageRange(1, 1), PageRange(2, None))


@pytest.mark.parametrize("text", ["", "a-b", "0-5", "9-3", "1-10,10-20", "11-20,1-10", "5+,9-10"])
def test_bad_ranges(text: str) -> None:
    with pytest.raises(RangeError):
        parse_ranges(text)


def test_auto_ranges() -> None:
    assert auto_ranges([1, 2, 3, 4, 5, 6], 3) == (
        PageRange(1, 2), PageRange(3, 4), PageRange(5, None),
    )  # fmt: skip
    # files with the same number of pages stay together: fewer groups than asked for
    assert auto_ranges([4, 4, 4, 9], 5) == (PageRange(4, 4), PageRange(9, None))
    assert auto_ranges([7, 7], 5) == (PageRange(7, None),)
    assert auto_ranges([], 5) == ()


# --- Command ---


def test_preview_changes_nothing(books: Path, isolated_db: Path) -> None:
    before = _tree(books)
    output = _run("by-pages", books)
    assert "Preview only" in output
    assert "0001_a_0005_paginas" in output
    assert "0 already stored, 3 read now" in output
    assert _tree(books) == before
    assert not isolated_db.exists()


def test_moves_without_analyze_and_undo(books: Path, isolated_db: Path) -> None:
    before = _tree(books)
    assert "by-pages --undo --apply" in _run("by-pages", books, "--apply")
    assert [p for p in _tree(books) if p.lower().endswith(".pdf")] == [
        "0001_a_0005_paginas/short.pdf",
        "0011_a_0015_paginas/medium.PDF",
        "0151_o_mas_paginas/long.pdf",
        "sub/inner.pdf",  # subfolders are left alone
    ]
    assert not isolated_db.exists()
    assert "Nothing to move" in _run("by-pages", books, "--apply")

    assert "Preview only" in _run("by-pages", "--undo")
    _run("by-pages", "--undo", "--apply")
    assert _tree(books) == before  # the subfolders it made are gone too
    assert "Nothing to undo" in _run("by-pages", "--undo")


def test_stored_page_counts_are_used(books: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _run("analyze", books)
    _pdf(books / "short.pdf", 7)  # changed since: its stored count is no longer valid
    opened: list[str] = []
    count = by_pages.count_pages

    def spy(file: by_pages.FoundFile) -> int:
        opened.append(Path(file.path).name)
        return count(file)

    monkeypatch.setattr(by_pages, "count_pages", spy)
    assert "2 already stored, 1 read now" in _run("by-pages", books, "--apply")
    assert opened == ["short.pdf"]
    assert (books / "0006_a_0010_paginas" / "short.pdf").exists()


def test_results_follow_the_files(books: Path, isolated_db: Path) -> None:
    _run("analyze", books)
    _run("by-pages", books, "--apply")
    with Cache(isolated_db) as cache:
        assert str(books / "0001_a_0005_paginas" / "short.pdf") in cache.paths()
        assert str(books / "short.pdf") not in cache.paths()
    _run("by-pages", "--undo", "--apply")
    with Cache(isolated_db) as cache:
        assert str(books / "short.pdf") in cache.paths()


@pytest.mark.parametrize("kind", ["old_schema", "not_ours", "damaged"])
def test_a_database_it_cannot_use_is_left_alone(books: Path, isolated_db: Path, kind: str) -> None:
    if kind == "damaged":
        isolated_db.write_bytes(b"not a database, but long enough to look like one" * 50)
    else:
        con = sqlite3.connect(isolated_db)
        if kind == "old_schema":
            con.execute("CREATE TABLE meta (key TEXT, value TEXT)")
            con.execute("INSERT INTO meta VALUES ('schema_version', '1')")
        else:
            con.execute("CREATE TABLE recipes (name TEXT)")
        con.commit()
        con.close()
    before = isolated_db.read_bytes()
    _run("by-pages", books, "--apply")
    _run("by-pages", "--undo", "--apply")
    assert (books / "short.pdf").exists()
    assert isolated_db.read_bytes() == before


def test_never_overwrites(books: Path) -> None:
    taken = _pdf(books / "0001_a_0005_paginas" / "short.pdf", 1)
    before = taken.read_bytes()
    assert "already has a file with that name" in _run("by-pages", books, "--apply")
    assert taken.read_bytes() == before
    assert (books / "short.pdf").exists()


def test_unreadable_files_stay(books: Path) -> None:
    make_corrupt(books / "corrupt.pdf")
    make_encrypted(books / "locked.pdf")
    output = _run("by-pages", books, "--apply")
    assert "could not be counted (2)" in output
    assert "password required" in output
    assert (books / "corrupt.pdf").exists()
    assert (books / "locked.pdf").exists()


def test_files_of_other_tools_stay_together(books: Path) -> None:
    (books / "short_clean.json").write_text("{}")
    assert "tied by name" in _run("by-pages", books, "--apply")
    assert (books / "short.pdf").exists()
    _run("by-pages", books, "--apply", "--include-linked")
    assert (books / "0001_a_0005_paginas" / "short.pdf").exists()


def test_custom_ranges(books: Path) -> None:
    output = _run("by-pages", books, "--ranges", "1-20,21-100", "--apply")
    assert "in none of the ranges (1)" in output
    assert (books / "0001_a_0020_paginas" / "medium.PDF").exists()
    assert (books / "long.pdf").exists()


def test_auto(books: Path) -> None:
    plan = plan_moves(books, groups=2)
    assert plan.ranges == (PageRange(2, 12), PageRange(160, None))
    _run("by-pages", books, "--auto", "--groups", "2", "--apply")
    assert (books / "0002_a_0012_paginas" / "short.pdf").exists()
    assert (books / "0160_o_mas_paginas" / "long.pdf").exists()


def test_a_failed_move_leaves_no_empty_folder(books: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def locked(*_: object) -> None:
        raise PermissionError(13, "in use")

    monkeypatch.setattr("pdf_triage_scanned.tagging.os.rename", locked)
    before = _tree(books)
    assert "Could not move (3)" in _run("by-pages", books, "--apply")
    assert _tree(books) == before


def test_undo_goes_in_order_with_tag(books: Path) -> None:
    before = _tree(books)
    _run("analyze", books)
    _run("by-pages", books, "--apply")
    _run("tag", books, "--pages-only", "--apply")
    # the last run is a tag: by-pages does not touch it
    assert "last run was 'tag'" in _run("by-pages", "--undo", "--apply", code=1)
    _run("untag", "--undo", "--apply")
    _run("untag", "--undo", "--apply")  # untag reverts any run
    assert _tree(books) == before


@pytest.mark.parametrize(
    "args",
    [[], ["--undo", "."], [".", "--ranges", "x"], [".", "--ranges", "1+", "--auto"],
     [".", "--groups", "3"]],
)  # fmt: skip
def test_bad_options(args: list[str]) -> None:
    _run("by-pages", *args, code=2)


def test_a_file_is_not_a_folder(books: Path) -> None:
    _run("by-pages", books / "short.pdf", code=2)
