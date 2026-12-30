"""Report: cache crossed with the folder, CSV export, prune planning."""

import csv
import os
import string
import sys
import unicodedata
from pathlib import Path
from typing import Literal

import pytest

from pdf_triage_scanned.cache import Cache
from pdf_triage_scanned.classify import classify
from pdf_triage_scanned.discover import discover
from pdf_triage_scanned.models import DocClass
from pdf_triage_scanned.report import CSV_COLUMNS, Status, build_report, plan_prune, write_csv


@pytest.fixture
def folder(tmp_path: Path, sample_pdfs: dict[str, Path]) -> Path:
    root = tmp_path / "lib"
    root.mkdir()
    for case in ("text", "mixed", "scanned", "corrupt"):
        (root / f"{case}.pdf").write_bytes(sample_pdfs[case].read_bytes())
    return root


def _analyze_all(cache: Cache, folder: Path, skip: str = "") -> None:
    for f in discover(folder).files:
        if not f.path.endswith(skip) or not skip:
            cache.store(f, classify(Path(f.path)))


def test_statuses(tmp_path: Path, folder: Path) -> None:
    with Cache(tmp_path / "db.sqlite") as cache:
        _analyze_all(cache, folder, skip="scanned.pdf")
        changed = folder / "mixed.pdf"
        st = changed.stat()
        os.utime(changed, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
        report = build_report(cache, folder)

    status = {Path(r.found.path).name: r.status for r in report.rows}
    assert status == {
        "corrupt.pdf": Status.CURRENT,
        "mixed.pdf": Status.OUTDATED,
        "scanned.pdf": Status.NOT_ANALYZED,
        "text.pdf": Status.CURRENT,
    }
    assert [c.doc_class for c in report.current()] == [DocClass.ERR, DocClass.TXT]
    assert len(report.current(DocClass.TXT)) == 1


@pytest.mark.parametrize(("delimiter", "decimal"), [(",", "40.0"), (";", "40,0")])
def test_csv(tmp_path: Path, folder: Path, delimiter: str, decimal: str) -> None:
    with Cache(tmp_path / "db.sqlite") as cache:
        _analyze_all(cache, folder, skip="scanned.pdf")
        report = build_report(cache, folder)
    dest = tmp_path / "r.csv"
    assert write_csv(report, dest, delimiter) == 4

    raw = dest.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")  # BOM: Excel detects UTF-8
    with dest.open(encoding="utf-8-sig", newline="") as fh:
        rows = {r["name"]: r for r in csv.DictReader(fh, delimiter=delimiter)}
    assert list(rows["text.pdf"].keys()) == list(CSV_COLUMNS)
    mixed = rows["mixed.pdf"]
    assert (mixed["class"], mixed["pages"], mixed["scanned_pages"]) == ("MIX", "10", "4")
    assert mixed["scanned_pct"] == decimal  # 4 of 10 pages
    assert rows["corrupt.pdf"]["class"] == "ERR" and rows["corrupt.pdf"]["error"]
    assert rows["scanned.pdf"]["status"] == "not analyzed"
    assert rows["scanned.pdf"]["class"] == ""


def test_plan_prune(tmp_path: Path) -> None:
    keep = tmp_path / "a" / "keep.pdf"
    keep.parent.mkdir()
    keep.write_bytes(b"%PDF")
    gone = str(tmp_path / "a" / "gone.pdf")
    other = str(tmp_path / "b" / "gone.pdf")
    plan = plan_prune([str(keep), gone, other])
    assert plan.stale == [gone, other]
    assert plan.unreachable == []
    assert plan_prune([str(keep), gone, other], under=tmp_path / "b").stale == [other]


@pytest.mark.parametrize(("stored", "typed"), [("NFD", "NFC"), ("NFC", "NFD")])
def test_plan_prune_deleted_folder_with_accents(
    tmp_path: Path, stored: Literal["NFC", "NFD"], typed: Literal["NFC", "NFD"]
) -> None:
    """The folder is gone, so the disk cannot tell how its accents were stored."""
    gone = str(tmp_path / unicodedata.normalize(stored, "Admisión") / "gone.pdf")
    other = str(tmp_path / "Admision" / "gone.pdf")
    under = tmp_path / unicodedata.normalize(typed, "Admisión")
    assert plan_prune([gone, other], under=under).stale == [gone]


def test_plan_prune_existing_folder_is_matched_exactly(tmp_path: Path) -> None:
    """Both forms can be two different folders: only the one given is pruned."""
    folder = tmp_path / unicodedata.normalize("NFC", "Admisión")
    folder.mkdir()
    gone = str(folder / "gone.pdf")
    other = str(tmp_path / unicodedata.normalize("NFD", "Admisión") / "gone.pdf")
    assert plan_prune([gone, other], under=folder).stale == [gone]


@pytest.mark.skipif(sys.platform != "win32", reason="drive letters")
def test_plan_prune_keeps_unavailable_drives() -> None:
    free = next(d for d in reversed(string.ascii_uppercase) if not os.path.exists(f"{d}:\\"))
    path = f"{free}:\\library\\book.pdf"
    plan = plan_prune([path])
    assert plan.stale == []
    assert plan.unreachable == [path]
