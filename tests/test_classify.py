"""Classifier: every sample PDF gets the right class, page detail and error handling."""

from collections.abc import Callable
from pathlib import Path

import pymupdf
import pytest

from pdf_triage_scanned.classify import (
    aggregate,
    classify,
    control_sample,
    level0_page,
    scan_hint,
    union_area,
)
from pdf_triage_scanned.models import DocClass, Level0, PageKind, PageResult, Thresholds
from tests import pdf_factory
from tests.pdf_factory import HIDDEN_SCAN_PAGES, PAGE_H, PAGE_W, SAMPLE_TEXT

EXPECTED = {
    "text": DocClass.TXT,
    "scanned": DocClass.SCN,
    "ocr": DocClass.OCR,
    "mixed": DocClass.MIX,
    "mostly_text": DocClass.TXT,  # 39/40 text pages: above the 95 % pure-class threshold
    "hidden_scans": DocClass.MIX,
    "stamped_scans": DocClass.SCN,  # visible footer over each scan: still not searchable
    "text_on_background": DocClass.TXT,
    "blank_fillers": DocClass.TXT,  # repeated gray filler = decoration: empty, not scanned
    "empty": DocClass.ERR,
    "corrupt": DocClass.ERR,
    "encrypted": DocClass.ERR,
}


@pytest.mark.parametrize("full", [False, True], ids=["sampled", "full"])
@pytest.mark.parametrize("case", EXPECTED)
def test_every_sample_is_classified(sample_pdfs: dict[str, Path], case: str, full: bool) -> None:
    result = classify(sample_pdfs[case], full=full)
    assert result.doc_class is EXPECTED[case], result.error
    assert (result.error is not None) == (EXPECTED[case] is DocClass.ERR)


@pytest.mark.parametrize(
    ("builder", "expected"),
    [
        (pdf_factory.make_text_under_scans, DocClass.OCR),  # text hidden by the scan on top
        (pdf_factory.make_text_under_watermark, DocClass.TXT),  # translucent: hides nothing
        (pdf_factory.make_text_under_repeated_image, DocClass.TXT),  # decoration: hides nothing
        (pdf_factory.make_text_under_faded_image, DocClass.TXT),  # /ca 0.5: hides nothing
        (pdf_factory.make_text_under_scans_faded_mark, DocClass.OCR),  # only the mark is faded
    ],
    ids=["under_scan", "under_watermark", "under_repeated", "under_faded", "faded_mark"],
)
def test_text_drawn_under_a_page_image(
    tmp_path: Path, builder: Callable[[Path], None], expected: DocClass
) -> None:
    path = tmp_path / "sample.pdf"
    builder(path)
    result = classify(path, full=True)
    assert result.doc_class is expected, [(p.kind, p.visible_chars) for p in result.pages]


def _kinds(path: Path, full: bool = False) -> dict[PageKind, list[int]]:
    result = classify(path, full=full)
    kinds: dict[PageKind, list[int]] = {}
    for p in result.pages:
        kinds.setdefault(p.kind, []).append(p.number)
    return kinds


# --- Level 0 / level 1 -------------------------------------------------------------------


@pytest.mark.parametrize("cropped", [False, True], ids=["whole", "cropped"])
@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
@pytest.mark.parametrize(
    ("builder", "expected"),
    [
        (pdf_factory.make_text, DocClass.TXT),
        (pdf_factory.make_scanned, DocClass.SCN),
        (pdf_factory.make_ocr, DocClass.OCR),
        (pdf_factory.make_stamped_scans, DocClass.SCN),
        (pdf_factory.make_text_under_scans, DocClass.OCR),
        (pdf_factory.make_text_under_repeated_image, DocClass.TXT),
    ],
    ids=["text", "scanned", "ocr", "stamped", "under_scan", "under_repeated"],
)
def test_page_rotation_does_not_change_the_result(
    tmp_path: Path,
    builder: Callable[[Path], None],
    expected: DocClass,
    rotation: int,
    cropped: bool,
) -> None:
    """MuPDF gives image and text boxes unrotated, but ``page.rect`` rotated."""
    path = tmp_path / "sample.pdf"
    builder(path)
    with pymupdf.open(path) as doc:
        for page in doc:
            if cropped:
                page.set_cropbox(pymupdf.Rect(20, 30, PAGE_W - 10, PAGE_H - 5))
            page.set_rotation(rotation)
        doc.save(path, incremental=True, encryption=pymupdf.PDF_ENCRYPT_KEEP)
    result = classify(path, full=True)
    assert result.doc_class is expected
    # A repeated image is decoration, so it does not count as coverage.
    no_scan = (pdf_factory.make_text, pdf_factory.make_text_under_repeated_image)
    coverage = 0.0 if builder in no_scan else 1.0
    assert [p.image_coverage for p in result.pages] == pytest.approx(
        [coverage] * result.page_count, abs=0.01
    )


def test_level0_verdicts(sample_pdfs: dict[str, Path]) -> None:
    with pymupdf.open(sample_pdfs["text"]) as doc:
        assert level0_page(doc, 0) is Level0.TEXT
    with pymupdf.open(sample_pdfs["scanned"]) as doc:
        assert level0_page(doc, 0) is Level0.CANDIDATE
    with pymupdf.open(sample_pdfs["ocr"]) as doc:
        assert level0_page(doc, 0) is Level0.DOUBTFUL
    with pymupdf.open(sample_pdfs["empty"]) as doc:
        assert level0_page(doc, 0) is Level0.DOUBTFUL


def test_ocr_pages_have_invisible_text_over_full_image(sample_pdfs: dict[str, Path]) -> None:
    result = classify(sample_pdfs["ocr"])
    for p in result.pages:
        assert p.kind is PageKind.OCR
        assert p.analyzed
        assert p.image_coverage is not None and p.image_coverage > 0.99
        assert p.invisible_chars and p.invisible_chars > 500
        assert p.visible_chars == 0


def test_text_doc_only_checks_the_control_sample(sample_pdfs: dict[str, Path]) -> None:
    result = classify(sample_pdfs["mostly_text"])
    assert not result.escalated
    analyzed = [p.number for p in result.pages if p.analyzed]
    # 10 control pages + the one scanned page found by level 0
    assert 23 in analyzed
    assert len(analyzed) <= 11


# --- Mixed documents ---------------------------------------------------------------------


def test_mixed_pages(sample_pdfs: dict[str, Path]) -> None:
    kinds = _kinds(sample_pdfs["mixed"])
    assert kinds[PageKind.SCANNED] == [2, 3, 7, 8]
    assert kinds[PageKind.TEXT] == [0, 1, 4, 5, 6, 9]
    assert classify(sample_pdfs["mixed"]).image_ratio == pytest.approx(0.4)


def test_mostly_text_finds_the_single_scanned_page(sample_pdfs: dict[str, Path]) -> None:
    """The sampling trap: one scanned page in 40 must not be missed."""
    assert _kinds(sample_pdfs["mostly_text"])[PageKind.SCANNED] == [23]
    result = classify(sample_pdfs["mostly_text"], th=Thresholds(pure_class=0.99))
    assert result.doc_class is DocClass.MIX


def test_hidden_scans_escalate(sample_pdfs: dict[str, Path]) -> None:
    result = classify(sample_pdfs["hidden_scans"])
    assert result.escalated
    assert all(p.analyzed for p in result.pages)
    scanned = [p.number for p in result.pages if p.kind is PageKind.SCANNED]
    assert scanned == HIDDEN_SCAN_PAGES


def test_hidden_scans_are_missed_without_a_control_sample(sample_pdfs: dict[str, Path]) -> None:
    """Shows why the control sample exists."""
    result = classify(sample_pdfs["hidden_scans"], th=Thresholds(control_sample=0))
    assert result.doc_class is DocClass.TXT
    assert not result.escalated


def test_full_analyzes_every_page(sample_pdfs: dict[str, Path]) -> None:
    result = classify(sample_pdfs["mostly_text"], full=True)
    assert result.full
    assert all(p.analyzed for p in result.pages)
    assert _kinds(sample_pdfs["mostly_text"], full=True)[PageKind.SCANNED] == [23]


# --- Errors ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("encrypted", "encrypted"),
        ("corrupt", "no pages"),
        ("empty", "no text or images"),
    ],
)
def test_errors(sample_pdfs: dict[str, Path], case: str, message: str) -> None:
    result = classify(sample_pdfs[case])
    assert result.doc_class is DocClass.ERR
    assert result.error and message in result.error


def test_missing_file(tmp_path: Path) -> None:
    result = classify(tmp_path / "nope.pdf")
    assert result.doc_class is DocClass.ERR
    assert result.error and "cannot open" in result.error


def test_not_a_pdf(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_text("hello")
    result = classify(path)
    assert result.doc_class is DocClass.ERR
    assert result.error and "not a PDF" in result.error


def test_empty_pages_do_not_count(tmp_path: Path, sample_pdfs: dict[str, Path]) -> None:
    path = tmp_path / "text_with_blank.pdf"
    with pymupdf.open(sample_pdfs["text"]) as doc:
        doc.new_page()
        doc.save(path)
    result = classify(path, full=True)
    assert result.doc_class is DocClass.TXT
    assert result.count(PageKind.EMPTY) == 1


# --- Producer / Creator hint -------------------------------------------------------------


def test_scan_hint() -> None:
    assert scan_hint("ABBYY FineReader 15", "") == "ABBYY FineReader 15"
    assert scan_hint("", "ScanSnap Manager #S1500") == "ScanSnap Manager #S1500"
    assert scan_hint("Microsoft Word", "LibreOffice") is None


def test_scan_hint_from_metadata(tmp_path: Path, sample_pdfs: dict[str, Path]) -> None:
    path = tmp_path / "abbyy.pdf"
    with pymupdf.open(sample_pdfs["ocr"]) as doc:
        doc.set_metadata({"producer": "ABBYY FineReader PDF 16"})
        doc.save(path)
    result = classify(path)
    assert result.producer == "ABBYY FineReader PDF 16"
    assert result.scan_hint == "ABBYY FineReader PDF 16"


# --- Helpers -----------------------------------------------------------------------------


def test_union_area() -> None:
    assert union_area([]) == 0
    assert union_area([(0, 0, 10, 10)]) == 100
    assert union_area([(0, 0, 10, 10), (0, 0, 10, 10)]) == 100  # identical
    assert union_area([(0, 0, 10, 10), (5, 5, 15, 15)]) == 175  # overlap
    assert union_area([(0, 0, 10, 5), (0, 5, 10, 10)]) == 100  # strips
    assert union_area([(0, 0, 1, 1), (2, 2, 3, 3)]) == 2  # disjoint


def test_control_sample() -> None:
    assert control_sample([], 10) == []
    assert control_sample([1, 2, 3], 10) == [1, 2, 3]
    assert control_sample(list(range(100)), 0) == []
    sample = control_sample(list(range(100)), 10)
    assert sample == [5, 15, 25, 35, 45, 55, 65, 75, 85, 95]


def _pages(**counts: int) -> list[PageResult]:
    pages: list[PageResult] = []
    for kind, n in counts.items():
        pages += [PageResult(number=0, level0=Level0.TEXT, kind=PageKind(kind))] * n
    return pages


@pytest.mark.parametrize(
    ("counts", "expected"),
    [
        ({"text": 100}, DocClass.TXT),
        ({"text": 95, "scanned": 5}, DocClass.TXT),
        ({"text": 94, "scanned": 6}, DocClass.MIX),
        ({"scanned": 100}, DocClass.SCN),
        ({"ocr": 100}, DocClass.OCR),
        ({"ocr": 90, "scanned": 10}, DocClass.OCR),
        ({"ocr": 80, "scanned": 20}, DocClass.OCR),  # covers, blank and picture pages
        ({"ocr": 50, "scanned": 50}, DocClass.OCR),
        ({"ocr": 40, "scanned": 60}, DocClass.SCN),
        ({"text": 50, "ocr": 50}, DocClass.MIX),
        ({"text": 10, "empty": 90}, DocClass.TXT),
        ({"empty": 3}, None),
    ],
)
def test_aggregate(counts: dict[str, int], expected: DocClass | None) -> None:
    assert aggregate(_pages(**counts)) is expected


def test_aggregate_thresholds_are_configurable() -> None:
    pages = _pages(text=90, scanned=10)
    assert aggregate(pages) is DocClass.MIX
    assert aggregate(pages, Thresholds(pure_class=0.9)) is DocClass.TXT


def _shared_resources_pdf(path: Path, inherited: bool) -> None:
    """20 text pages that all use one /Resources object, set on each page or inherited."""
    doc = pymupdf.open()
    for _ in range(20):
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        page.insert_text((72, 72), SAMPLE_TEXT, fontsize=10)
    shared = doc.xref_get_key(doc[0].xref, "Resources")[1]
    for page in doc:
        if inherited:
            doc.xref_set_key(page.xref, "Resources", "null")
        else:
            doc.xref_set_key(page.xref, "Resources", shared)
    if inherited:
        root_pages = doc.xref_get_key(doc.pdf_catalog(), "Pages")[1]
        doc.xref_set_key(int(root_pages.split()[0]), "Resources", shared)
    doc.save(path)


@pytest.mark.parametrize("inherited", [False, True], ids=["shared", "inherited"])
def test_level0_once_per_shared_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inherited: bool
) -> None:
    """InDesign-style files list every font on every page: level 0 must not repeat the scan."""
    path = tmp_path / "shared.pdf"
    _shared_resources_pdf(path, inherited)
    calls = 0
    real = pymupdf.Document.get_page_fonts

    def counting(self: pymupdf.Document, *args: object, **kwargs: object) -> object:
        nonlocal calls
        calls += 1
        return real(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(pymupdf.Document, "get_page_fonts", counting)
    result = classify(path)
    assert result.doc_class is DocClass.TXT
    assert calls == 1


def _device_that_fails() -> type:
    class Broken:
        def __init__(self) -> None:
            raise TypeError("FzDevice2.__init__() takes different arguments now")

    return Broken


def test_device_factory_survives_changed_bindings(monkeypatch: pytest.MonkeyPatch) -> None:
    """The opacity device subclasses MuPDF's low-level ``FzDevice2``, which can change
    between versions: building it then gives None instead of an error."""
    from pymupdf import mupdf

    from pdf_triage_scanned.classify import _image_alphas_device

    _image_alphas_device.cache_clear()
    try:
        monkeypatch.setattr(mupdf, "FzDevice2", None)  # not a class any more
        assert _image_alphas_device() is None
    finally:
        monkeypatch.undo()
        _image_alphas_device.cache_clear()
    assert _image_alphas_device() is not None


@pytest.mark.parametrize("device", [lambda: None, _device_that_fails], ids=["none", "fails"])
def test_changed_mupdf_bindings_only_lose_the_opacity_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, device: Callable[[], type | None]
) -> None:
    """Without the opacity device, text under an image stays visible (the rule before the
    check): classification goes on, with no error."""
    from pdf_triage_scanned import classify as classify_module

    monkeypatch.setattr(classify_module, "_image_alphas_device", device)
    path = tmp_path / "sample.pdf"
    pdf_factory.make_text_under_scans(path)
    result = classify(path, full=True)
    assert result.doc_class is DocClass.TXT, result.error
