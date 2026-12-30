"""Tags in file names: names, plans, renames, the log and undo."""

import json
import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from pdf_triage_scanned.cache import Cache
from pdf_triage_scanned.classify import classify
from pdf_triage_scanned.discover import discover
from pdf_triage_scanned.models import DocClass
from pdf_triage_scanned.paths import to_extended
from pdf_triage_scanned.report import Status, build_report
from pdf_triage_scanned.tagging import (
    MAX_NAME_CHARS,
    MAX_PATH_CHARS,
    Command,
    Position,
    RenameLog,
    apply_plan,
    counted_name,
    has_page_count,
    linked_names,
    plan_tag,
    plan_undo,
    plan_untag,
    strip_tag,
    tag_label,
    tagged_name,
    win_len,
)
from tests.win_helpers import locked, windows_only

# --- Names --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "bare"),
    [
        ("book.pdf", "book.pdf"),
        ("[SCN] book.pdf", "book.pdf"),
        ("book [OCR].pdf", "book.pdf"),
        ("[MIX40] book.PDF", "book.PDF"),
        ("[TXT] [SCN] book [ERR].pdf", "book.pdf"),  # stacked by hand: all go
        ("[SCN]book.pdf", "[SCN]book.pdf"),  # no space: not ours
        ("[ABC] book.pdf", "[ABC] book.pdf"),
        ("[scn] book.pdf", "[scn] book.pdf"),  # tags are upper case
        ("Notes [TXT] draft.pdf", "Notes [TXT] draft.pdf"),  # in the middle: part of the title
        ("[SCN] .pdf", "[SCN] .pdf"),  # nothing but the tag: kept
        ("[SCN] book [350p].pdf", "book.pdf"),
        ("book [350p] [SCN].pdf", "book.pdf"),
        ("book [350P].pdf", "book [350P].pdf"),
        ("book[350p].pdf", "book[350p].pdf"),
        ("[350p] book.pdf", "[350p] book.pdf"),  # the page count is only a suffix
        ("[350p].pdf", "[350p].pdf"),
    ],
)
def test_strip_tag(name: str, bare: str) -> None:
    assert strip_tag(name) == bare


def test_tagged_name_replaces_any_tag() -> None:
    assert tagged_name("book.pdf", "SCN") == "[SCN] book.pdf"
    assert tagged_name("[TXT] book.pdf", "SCN") == "[SCN] book.pdf"
    assert tagged_name("book [TXT].pdf", "SCN") == "[SCN] book.pdf"
    assert tagged_name("[TXT] book.pdf", "SCN", Position.SUFFIX) == "book [SCN].pdf"
    once = tagged_name("book.pdf", "OCR", Position.SUFFIX)
    assert tagged_name(once, "OCR", Position.SUFFIX) == once


@pytest.mark.parametrize("position", list(Position))
@pytest.mark.parametrize("name", ["book.pdf", "[TXT] book [9p].pdf", "book [9p] [TXT].pdf"])
def test_tagged_name_with_pages(name: str, position: Position) -> None:
    expected = "[SCN] book [350p].pdf" if position is Position.PREFIX else "book [SCN] [350p].pdf"
    assert tagged_name(name, "SCN", position, 350) == expected
    assert tagged_name(expected, "SCN", position, 350) == expected
    assert has_page_count(expected)


@pytest.mark.parametrize(
    ("name", "expected", "without"),
    [
        ("book.pdf", "book [12p].pdf", "book.pdf"),
        ("book [9p].pdf", "book [12p].pdf", "book.pdf"),
        ("[TXT] book [9p].pdf", "[TXT] book [12p].pdf", "[TXT] book.pdf"),
        ("book [TXT].pdf", "book [TXT] [12p].pdf", "book [TXT].pdf"),
        ("book [9p] [TXT].pdf", "book [TXT] [12p].pdf", "book [TXT].pdf"),
        ("book [8p] [9p].pdf", "book [12p].pdf", "book.pdf"),
        ("[9p].pdf", "[9p] [12p].pdf", "[9p].pdf"),  # not a count: it is the title
    ],
)
def test_counted_name(name: str, expected: str, without: str) -> None:
    assert counted_name(name, 12) == expected
    assert counted_name(expected, 12) == expected
    assert counted_name(name, 0) == without


def test_tag_label() -> None:
    assert tag_label(DocClass.MIX, 0.4) == "MIX"
    assert tag_label(DocClass.MIX, 0.396, detail=True) == "MIX40"
    assert tag_label(DocClass.SCN, 1.0, detail=True) == "SCN"


# --- Plans and renames --------------------------------------------------------------------


@pytest.fixture
def folder(tmp_path: Path, sample_pdfs: dict[str, Path]) -> Path:
    root = tmp_path / "lib"
    (root / "sub").mkdir(parents=True)
    for case in ("text", "mixed", "scanned", "corrupt"):
        (root / f"{case}.pdf").write_bytes(sample_pdfs[case].read_bytes())
    (root / "sub" / "ocr.pdf").write_bytes(sample_pdfs["ocr"].read_bytes())
    return root


@pytest.fixture
def cache(tmp_path: Path) -> Iterator[Cache]:
    with Cache(tmp_path / "db.sqlite") as c:
        yield c


@pytest.fixture
def log(tmp_path: Path) -> RenameLog:
    return RenameLog(tmp_path / "renames.jsonl")


def _analyze_all(cache: Cache, folder: Path) -> None:
    for f in discover(folder).files:
        cache.store(f, classify(Path(f.open_path)))
    cache.commit()


def _all_current(cache: Cache, folder: Path) -> bool:
    rows = [r for r in build_report(cache, folder).rows if "by hand" not in r.found.path]
    return all(r.status is Status.CURRENT for r in rows)


def _names(folder: Path) -> set[str]:
    return {str(p.relative_to(folder)).replace(os.sep, "/") for p in folder.rglob("*.pdf")}


def test_tag_renames_and_moves_results(folder: Path, cache: Cache, log: RenameLog) -> None:
    _analyze_all(cache, folder)
    plan = plan_tag(cache, folder)
    assert len(plan.renames) == 5
    assert _names(folder) == {"text.pdf", "mixed.pdf", "scanned.pdf", "corrupt.pdf", "sub/ocr.pdf"}

    applied = apply_plan(plan, log, Command.TAG, cache)
    assert len(applied.done) == 5 and not applied.failed
    assert _names(folder) == {
        "[TXT] text.pdf", "[MIX] mixed.pdf", "[SCN] scanned.pdf", "[ERR] corrupt.pdf",
        "sub/[OCR] ocr.pdf",
    }  # fmt: skip

    # Results followed the files: still current, page detail included, no rows left behind.
    report = build_report(cache, folder)
    assert all(r.status is Status.CURRENT for r in report.rows)
    assert len(cache.paths()) == 5
    moved = cache.load(str((folder / "[MIX] mixed.pdf").resolve()))
    assert moved is not None and moved.pages

    again = plan_tag(cache, folder)
    assert not again.renames and again.unchanged == 5  # idempotent


def test_tag_position_detail_and_retag(folder: Path, cache: Cache, log: RenameLog) -> None:
    _analyze_all(cache, folder)
    apply_plan(plan_tag(cache, folder), log, Command.TAG, cache)
    plan = plan_tag(cache, folder, position=Position.SUFFIX, detail=True)
    apply_plan(plan, log, Command.TAG, cache)
    assert "mixed [MIX40].pdf" in _names(folder)
    assert "text [TXT].pdf" in _names(folder)


def test_tag_pages(
    folder: Path, cache: Cache, log: RenameLog, sample_pdfs: dict[str, Path]
) -> None:
    _analyze_all(cache, folder)
    original = _names(folder)

    def pages(name: str) -> int:
        result = cache.load(str((folder / name).resolve()))
        assert result is not None
        return result.page_count

    text, mixed = pages("text.pdf"), pages("mixed.pdf")
    assert text and mixed and text != mixed and not pages("corrupt.pdf")

    apply_plan(plan_tag(cache, folder, pages=True), log, Command.TAG, cache)
    names = _names(folder)
    assert f"[TXT] text [{text}p].pdf" in names
    assert "[ERR] corrupt.pdf" in names  # its pages could not be counted
    assert _all_current(cache, folder)
    assert not plan_tag(cache, folder, pages=True).renames
    assert not plan_tag(cache, folder).renames  # kept without the option

    # The file changes: a plain tag brings the count up to date.
    (folder / f"[TXT] text [{text}p].pdf").write_bytes(sample_pdfs["mixed"].read_bytes())
    _analyze_all(cache, folder)
    plan = plan_tag(cache, folder)
    assert [Path(r.new).name for r in plan.renames] == [f"[MIX] text [{mixed}p].pdf"]

    apply_plan(plan_untag(folder), log, Command.UNTAG, cache)
    assert _names(folder) == original


def test_tag_pages_only(folder: Path, cache: Cache, log: RenameLog) -> None:
    (folder / "scanned.pdf").rename(folder / "[TXT] scanned.pdf")  # a class tag, even wrong
    _analyze_all(cache, folder)
    original = _names(folder)
    plan = plan_tag(cache, folder, pages_only=True)
    assert plan.uncounted == 1  # corrupt.pdf
    apply_plan(plan, log, Command.TAG, cache)
    assert _names(folder) == {
        "text [5p].pdf", "mixed [10p].pdf", "[TXT] scanned [5p].pdf", "corrupt.pdf",
        "sub/ocr [5p].pdf",
    }  # fmt: skip
    assert _all_current(cache, folder)
    again = plan_tag(cache, folder, pages_only=True)
    assert not again.renames and again.unchanged == 4

    apply_plan(plan_undo(log), log, Command.UNDO, cache)
    assert _names(folder) == original


@pytest.mark.parametrize(
    ("names", "linked"),
    [
        (["a.pdf", "b.pdf", "a.json", "a_clean.txt"], set()),
        (["a.pdf", "a_clean.json"], {"a.pdf"}),  # work not finished
        (["A.pdf", "a_CLEAN.pdf", "b.pdf"], {"a.pdf", "a_clean.pdf"}),
        (["a.pdf", "a_declutter_untypeset.pdf"], {"a.pdf", "a_declutter_untypeset.pdf"}),
        (["a_clean.pdf", "a_clean_untypeset.json"], {"a_clean.pdf"}),
        (["a.pdf", "a_declutter_removed.json"], {"a.pdf"}),
        (["a.pdf", "a_nofigs_2.pdf"], {"a.pdf", "a_nofigs_2.pdf"}),
        (["a.pdf", "a_FIGS"], {"a.pdf"}),  # a folder
        (["a_clean.pdf", "a_clean.json"], set()),  # the original is not here
        (["[SCN] a [9p].pdf", "[SCN] a [9p]_clean.json"], {"[scn] a [9p].pdf"}),
    ],
)
def test_linked_names(names: list[str], linked: set[str]) -> None:
    assert linked_names(names) == linked


def test_linked_files_are_left_alone(
    folder: Path, cache: Cache, log: RenameLog, sample_pdfs: dict[str, Path]
) -> None:
    (folder / "scanned_clean.pdf").write_bytes(sample_pdfs["scanned"].read_bytes())
    (folder / "sub" / "ocr_untypeset.json").write_text("{}")
    _analyze_all(cache, folder)
    for pages, pages_only in ((False, False), (True, False), (False, True)):
        plan = plan_tag(cache, folder, pages=pages, pages_only=pages_only)
        linked = {Path(r.old).name for r in plan.linked}
        assert linked == {"scanned.pdf", "scanned_clean.pdf", "ocr.pdf"}
        assert not linked & {Path(r.old).name for r in plan.renames}
    assert not plan_tag(cache, folder, include_linked=True).linked

    apply_plan(plan_tag(cache, folder), log, Command.TAG, cache)
    assert {"[TXT] text.pdf", "scanned.pdf", "scanned_clean.pdf", "sub/ocr.pdf"} <= _names(folder)
    apply_plan(plan_tag(cache, folder, include_linked=True), log, Command.TAG, cache)
    assert {"[SCN] scanned_clean.pdf", "sub/[OCR] ocr.pdf"} <= _names(folder)


def test_only_current_results_are_tagged(folder: Path, cache: Cache) -> None:
    _analyze_all(cache, folder)
    (folder / "new.pdf").write_bytes((folder / "text.pdf").read_bytes())
    plan = plan_tag(cache, folder)
    assert plan.not_current == 1
    assert all("new.pdf" not in r.old for r in plan.renames)


def test_collision_is_skipped(folder: Path, cache: Cache, log: RenameLog) -> None:
    _analyze_all(cache, folder)
    (folder / "[TXT] text.pdf").write_bytes(b"someone else's file")
    plan = plan_tag(cache, folder)
    assert [Path(r.old).name for r in plan.collisions] == ["text.pdf"]
    apply_plan(plan, log, Command.TAG, cache)
    assert (folder / "[TXT] text.pdf").read_bytes() == b"someone else's file"
    assert (folder / "text.pdf").exists()


def test_two_files_wanting_one_name(
    folder: Path, cache: Cache, sample_pdfs: dict[str, Path]
) -> None:
    (folder / "sub" / "[SCN] ocr.pdf").write_bytes(sample_pdfs["ocr"].read_bytes())
    _analyze_all(cache, folder)
    plan = plan_tag(cache, folder)
    assert sorted(Path(r.old).name for r in plan.collisions) == ["[SCN] ocr.pdf", "ocr.pdf"]


def test_target_freed_by_another_rename(
    tmp_path: Path, cache: Cache, log: RenameLog, sample_pdfs: dict[str, Path]
) -> None:
    root = tmp_path / "chain"
    root.mkdir()
    # Re-tagging: "[TXT] x" is now known to be scanned, and "x" takes its old name.
    (root / "[TXT] x.pdf").write_bytes(sample_pdfs["scanned"].read_bytes())
    (root / "x.pdf").write_bytes(sample_pdfs["text"].read_bytes())
    _analyze_all(cache, root)
    plan = plan_tag(cache, root)
    assert len(plan.renames) == 2 and not plan.collisions
    applied = apply_plan(plan, log, Command.TAG, cache)
    assert len(applied.done) == 2
    assert _names(root) == {"[SCN] x.pdf", "[TXT] x.pdf"}
    assert all(r.status is Status.CURRENT for r in build_report(cache, root).rows)
    by_name = {Path(c.path).name: c.doc_class for c in cache.summaries(cache.paths()).values()}
    assert by_name == {"[SCN] x.pdf": DocClass.SCN, "[TXT] x.pdf": DocClass.TXT}


def test_path_that_would_pass_the_limit(
    tmp_path: Path, cache: Cache, sample_pdfs: dict[str, Path]
) -> None:
    root = tmp_path / "long"
    root.mkdir()
    folder_len = len(str(root.resolve())) + 1
    fits = "f" * (MAX_PATH_CHARS - folder_len - 4 - 2) + ".pdf"  # 2 short: "[TXT] " passes
    over = "o" * (MAX_PATH_CHARS - folder_len - 4 + 10) + ".pdf"  # already over: may grow
    for name in (fits, over):
        Path(to_extended(str(root.resolve() / name))).write_bytes(sample_pdfs["text"].read_bytes())
    _analyze_all(cache, root)
    plan = plan_tag(cache, root)
    assert [Path(r.old).name for r in plan.too_long] == [fits]
    assert [Path(r.old).name for r in plan.renames] == [over]


# --- Untag, log and undo ------------------------------------------------------------------


def test_untag_then_undo(folder: Path, cache: Cache, log: RenameLog) -> None:
    _analyze_all(cache, folder)
    original = _names(folder)
    apply_plan(plan_tag(cache, folder), log, Command.TAG, cache)
    tagged = _names(folder)

    (folder / "[SCN] by hand.pdf").write_bytes(b"%PDF-1.4")
    plan = plan_untag(folder)
    assert len(plan.renames) == 6
    apply_plan(plan, log, Command.UNTAG, cache)
    assert _names(folder) == original | {"by hand.pdf"}
    assert _all_current(cache, folder)

    undo = plan_undo(log)  # the untag
    apply_plan(undo, log, Command.UNDO, cache)
    assert _names(folder) == tagged | {"[SCN] by hand.pdf"}

    apply_plan(plan_undo(log), log, Command.UNDO, cache)  # then the tag
    assert _names(folder) == original | {"[SCN] by hand.pdf"}
    assert plan_undo(log).run is None  # nothing left
    assert _all_current(cache, folder)


def test_log_lines(folder: Path, cache: Cache, log: RenameLog) -> None:
    _analyze_all(cache, folder)
    applied = apply_plan(plan_tag(cache, folder), log, Command.TAG, cache)
    lines = [json.loads(line) for line in log.path.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 5
    assert {e["run"] for e in lines} == {applied.run}
    assert {e["command"] for e in lines} == {"tag"}
    assert all(Path(e["old"]).parent == Path(e["new"]).parent for e in lines)

    with log.path.open("a", encoding="utf-8") as fh:
        fh.write('{"run": "cut sho')  # a crash in the middle of a line
    assert plan_undo(log).run == applied.run


def test_undo_skips_files_moved_since(folder: Path, cache: Cache, log: RenameLog) -> None:
    _analyze_all(cache, folder)
    apply_plan(plan_tag(cache, folder), log, Command.TAG, cache)
    (folder / "[TXT] text.pdf").unlink()
    (folder / "scanned.pdf").write_bytes(b"new file with the old name")
    plan = plan_undo(log)
    assert [Path(r.old).name for r in plan.missing] == ["[TXT] text.pdf"]
    assert [Path(r.new).name for r in plan.collisions] == ["scanned.pdf"]
    assert len(plan.renames) == 3

    # Given up for good: they do not keep the run open, so nothing is left to undo.
    apply_plan(plan, log, Command.UNDO, cache)
    assert plan_undo(log).run is None


def test_cache_rename_replaces_a_stale_row(folder: Path, cache: Cache) -> None:
    _analyze_all(cache, folder)
    text, scanned = str((folder / "text.pdf").resolve()), str((folder / "scanned.pdf").resolve())
    cache.rename(text, scanned)  # as if text.pdf had been renamed over a deleted scanned.pdf
    cache.commit()
    assert text not in cache.paths()
    result = cache.load(scanned)
    assert result is not None and result.doc_class is DocClass.TXT


@windows_only
def test_locked_file_is_reported(folder: Path, cache: Cache, log: RenameLog) -> None:
    _analyze_all(cache, folder)
    with locked(folder / "mixed.pdf"):
        applied = apply_plan(plan_tag(cache, folder), log, Command.TAG, cache)
    assert [Path(r.old).name for r, _ in applied.failed] == ["mixed.pdf"]
    assert len(applied.done) == 4
    assert len(log.path.read_text(encoding="utf-8").splitlines()) == 4
    assert str((folder / "mixed.pdf").resolve()) in cache.paths()


@windows_only
def test_undo_retries_what_failed(folder: Path, cache: Cache, log: RenameLog) -> None:
    _analyze_all(cache, folder)
    original = _names(folder)
    first = apply_plan(plan_tag(cache, folder), log, Command.TAG, cache)
    tagged = _names(folder)
    apply_plan(plan_untag(folder), log, Command.UNTAG, cache)

    with locked(folder / "mixed.pdf"):
        undo = apply_plan(plan_undo(log), log, Command.UNDO, cache)
    assert [Path(r.old).name for r, _ in undo.failed] == ["mixed.pdf"]
    assert len(undo.done) == 4

    retry = plan_undo(log)  # the same untag run, only what is left: not the tag run before it
    assert retry.run != first.run and retry.partly_undone
    assert [Path(r.old).name for r in retry.renames] == ["mixed.pdf"]
    apply_plan(retry, log, Command.UNDO, cache)
    assert _names(folder) == tagged

    back = plan_undo(log)
    assert back.run == first.run and not back.partly_undone
    apply_plan(back, log, Command.UNDO, cache)
    assert _names(folder) == original
    assert _all_current(cache, folder)


def test_lengths_count_utf16(tmp_path: Path, cache: Cache, sample_pdfs: dict[str, Path]) -> None:
    assert win_len("a😀b") == 4  # what Windows counts; Python's len() says 3
    root = tmp_path / "emoji"
    root.mkdir()
    name = "😀" * ((MAX_NAME_CHARS - 4) // 2) + "x.pdf"  # 255: fits, but not once tagged
    assert win_len(name) <= MAX_NAME_CHARS < win_len("[TXT] " + name)
    assert len("[TXT] " + name) <= MAX_NAME_CHARS
    Path(to_extended(str(root.resolve() / name))).write_bytes(sample_pdfs["text"].read_bytes())
    _analyze_all(cache, root)
    assert [Path(r.old).name for r in plan_tag(cache, root).too_long] == [name]
