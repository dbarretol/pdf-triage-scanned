"""Sanity checks: each sample PDF really has the structure its case claims."""

from pathlib import Path

import pymupdf
import pytest

from tests.pdf_factory import ENCRYPTED_PASSWORD, HIDDEN_SCAN_PAGES


def _has_fonts(doc: pymupdf.Document, pno: int) -> bool:
    return bool(doc.get_page_fonts(pno))


def _has_images(doc: pymupdf.Document, pno: int) -> bool:
    return bool(doc.get_page_images(pno))


def test_text(sample_pdfs: dict[str, Path]) -> None:
    with pymupdf.open(sample_pdfs["text"]) as doc:
        for pno in range(doc.page_count):
            assert _has_fonts(doc, pno)
            assert not _has_images(doc, pno)
            assert len(doc[pno].get_text()) > 500


def test_scanned(sample_pdfs: dict[str, Path]) -> None:
    with pymupdf.open(sample_pdfs["scanned"]) as doc:
        for pno in range(doc.page_count):
            assert not _has_fonts(doc, pno)
            assert _has_images(doc, pno)
            assert str(doc[pno].get_text()).strip() == ""


def test_ocr_has_invisible_text_over_image(sample_pdfs: dict[str, Path]) -> None:
    with pymupdf.open(sample_pdfs["ocr"]) as doc:
        page = doc[0]
        assert _has_images(doc, 0)
        assert len(page.get_text()) > 500
        spans = page.get_texttrace()
        assert spans
        assert all(span["type"] == 3 for span in spans)  # 3 = invisible text


def test_mixed_layout(sample_pdfs: dict[str, Path]) -> None:
    with pymupdf.open(sample_pdfs["mixed"]) as doc:
        scanned = [pno for pno in range(doc.page_count) if not _has_fonts(doc, pno)]
        assert scanned == [2, 3, 7, 8]


def test_mostly_text_has_one_scanned_page(sample_pdfs: dict[str, Path]) -> None:
    with pymupdf.open(sample_pdfs["mostly_text"]) as doc:
        scanned = [pno for pno in range(doc.page_count) if not _has_fonts(doc, pno)]
        assert scanned == [23]


def test_hidden_scans_fool_level0(sample_pdfs: dict[str, Path]) -> None:
    with pymupdf.open(sample_pdfs["hidden_scans"]) as doc:
        for pno in range(doc.page_count):
            assert _has_fonts(doc, pno)  # every page has a font...
        assert [pno for pno in range(doc.page_count) if _has_images(doc, pno)] == HIDDEN_SCAN_PAGES


def test_empty(sample_pdfs: dict[str, Path]) -> None:
    with pymupdf.open(sample_pdfs["empty"]) as doc:
        assert doc.page_count == 1
        assert not _has_fonts(doc, 0)
        assert not _has_images(doc, 0)


def test_corrupt_cannot_be_used(sample_pdfs: dict[str, Path]) -> None:
    with pytest.raises(Exception):  # noqa: B017 - MuPDF raises several error types
        doc = pymupdf.open(sample_pdfs["corrupt"])
        _ = doc[0].get_text()


def test_encrypted_needs_password(sample_pdfs: dict[str, Path]) -> None:
    with pymupdf.open(sample_pdfs["encrypted"]) as doc:
        assert doc.needs_pass
        assert doc.authenticate(ENCRYPTED_PASSWORD)
