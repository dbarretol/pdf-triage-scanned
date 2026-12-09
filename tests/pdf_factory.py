"""Generate small synthetic PDFs that cover each classification case.

Used by the test suite; can also be run directly to inspect the files:

    uv run python -m tests.pdf_factory <output-folder>
"""

import sys
from collections.abc import Callable
from pathlib import Path

import pymupdf

PAGE_W, PAGE_H = 595, 842  # A4 in points
SAMPLE_TEXT = (
    "The quick brown fox jumps over the lazy dog. "
    "Pack my box with five dozen liquor jugs. 0123456789"
)


def _write_text(page: pymupdf.Page, render_mode: int = 0) -> None:
    """Write several lines of text; render_mode=3 makes it invisible (like an OCR layer)."""
    y = 72.0
    for i in range(30):
        page.insert_text((72, y), f"{i:02d} {SAMPLE_TEXT}", fontsize=10, render_mode=render_mode)
        y += 22


def _page_image(serial: int = 0, dpi: int = 100) -> pymupdf.Pixmap:
    """A grayscale raster of a text page: what a scanner would produce.

    ``serial`` is printed on it, so every scanned page gets its own image, as in a real scan
    (identical images are stored once and would look like decoration repeated on pages).
    """
    src = pymupdf.open()
    page = src.new_page(width=PAGE_W, height=PAGE_H)
    _write_text(page)
    page.insert_text((PAGE_W - 120, PAGE_H - 40), f"scan {serial}", fontsize=14)
    pix = src[0].get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY)
    src.close()
    # Scanner noise: a few dark pixels depending on ``serial``, so even tiny low-resolution
    # scans differ in content and compressed size, like real ones.
    for k in range(2 * serial + 1):
        pix.set_pixel((7 * k + serial) % pix.width, (13 * k + 3 * serial) % pix.height, (0,))
    return pix


def _add_text_page(doc: pymupdf.Document) -> None:
    _write_text(doc.new_page(width=PAGE_W, height=PAGE_H))


def _add_scanned_page(doc: pymupdf.Document, ocr: bool = False) -> None:
    page = doc.new_page(width=PAGE_W, height=PAGE_H)
    page.insert_image(page.rect, pixmap=_page_image(doc.page_count))
    if ocr:
        _write_text(page, render_mode=3)


def make_text(path: Path, pages: int = 5) -> None:
    doc = pymupdf.open()
    for _ in range(pages):
        _add_text_page(doc)
    doc.save(path)


def make_scanned(path: Path, pages: int = 5) -> None:
    doc = pymupdf.open()
    for _ in range(pages):
        _add_scanned_page(doc)
    doc.save(path, deflate=True)


def make_ocr(path: Path, pages: int = 5) -> None:
    doc = pymupdf.open()
    for _ in range(pages):
        _add_scanned_page(doc, ocr=True)
    doc.save(path, deflate=True)


def make_mixed(path: Path) -> None:
    """10 pages: 6 text, 4 scanned (pages 2, 3, 7, 8)."""
    doc = pymupdf.open()
    for i in range(10):
        if i in (2, 3, 7, 8):
            _add_scanned_page(doc)
        else:
            _add_text_page(doc)
    doc.save(path, deflate=True)


def make_mostly_text(path: Path) -> None:
    """40 text pages with a single scanned page (index 23): the sampling trap."""
    doc = pymupdf.open()
    for i in range(40):
        if i == 23:
            _add_scanned_page(doc)
        else:
            _add_text_page(doc)
    doc.save(path, deflate=True)


HIDDEN_SCAN_PAGES = list(range(12, 20))


def make_hidden_scans(path: Path) -> None:
    """20 pages; 12-19 are low-resolution scans that also carry a font (a stray page number).

    Level 0 sees fonts and no page-sized image, so it calls them text: only the control
    sample and escalation can find them.
    """
    doc = pymupdf.open()
    for i in range(20):
        if i in HIDDEN_SCAN_PAGES:
            page = doc.new_page(width=PAGE_W, height=PAGE_H)
            page.insert_image(page.rect, pixmap=_page_image(i, dpi=25))
            page.insert_text((PAGE_W / 2, PAGE_H - 30), str(i + 1), fontsize=9)
        else:
            _add_text_page(doc)
    doc.save(path, deflate=True)


STAMP_TEXT = (
    "Downloaded from a digital library on behalf of the reader. Use of this content is "
    "subject to the terms and conditions of the provider."
)


def make_stamped_scans(path: Path) -> None:
    """10 scans without OCR, each with a short visible footer stamped on top (JSTOR, library)."""
    doc = pymupdf.open()
    for i in range(10):
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        page.insert_image(page.rect, pixmap=_page_image(i))
        page.insert_text((40, PAGE_H - 20), f"{STAMP_TEXT} Page {i + 1}.", fontsize=6)
    doc.save(path, deflate=True)


def make_text_on_background(path: Path) -> None:
    """5 native text pages, each over its own full-page background image (slide photos)."""
    doc = pymupdf.open()
    for i in range(5):
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        page.insert_image(page.rect, pixmap=_page_image(i))
        _write_text(page)
    doc.save(path, deflate=True)


def make_text_under_scans(path: Path) -> None:
    """5 scans whose OCR text is drawn visibly *under* the page image (ABBYY "text under the
    page image"): the image hides it, so it is an OCR layer, not native text."""
    doc = pymupdf.open()
    for i in range(5):
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        _write_text(page)
        page.insert_image(page.rect, pixmap=_page_image(i))
    doc.save(path, deflate=True)


def make_text_under_watermark(path: Path) -> None:
    """5 native text pages with a translucent full-page image drawn on top (a watermark)."""
    doc = pymupdf.open()
    for i in range(5):
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        _write_text(page)
        mark = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 200, 260), True)
        mark.clear_with(200)
        mark.set_pixel(i, i, (0, 0, 0, 255))  # its own image on each page
        mark.set_alpha(bytes([40]) * (mark.width * mark.height))
        page.insert_image(page.rect, pixmap=mark)
    doc.save(path, deflate=True)


def _plain_image(serial: int) -> pymupdf.Pixmap:
    """A small light-gray image without alpha, different for each ``serial``."""
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 200, 260), False)
    pix.clear_with(200)
    pix.set_pixel(serial, serial, (0, 0, 0))
    return pix


def make_text_under_repeated_image(path: Path) -> None:
    """6 native text pages with the same opaque full-page image drawn on top of the text.

    An image repeated on several pages is decoration, not a scan: it hides no OCR layer.
    """
    doc = pymupdf.open()
    xref = 0
    for _ in range(6):
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        _write_text(page)
        if xref:
            page.insert_image(page.rect, xref=xref)
        else:
            xref = page.insert_image(page.rect, pixmap=_plain_image(0))
    doc.save(path, deflate=True)


def make_text_under_faded_image(path: Path) -> None:
    """5 native text pages with a full-page image on top, made translucent by the graphics
    state (fill opacity ``/ca 0.5``) instead of a mask of its own: a watermark."""
    doc = pymupdf.open()
    for i in range(5):
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        _write_text(page)
        page.insert_image(page.rect, pixmap=_plain_image(i))
        stream = page.get_contents()[-1]  # the one drawing the image
        doc.update_stream(stream, b"q /Fade gs " + (doc.xref_stream(stream) or b"") + b" Q")
        kind, value = doc.xref_get_key(page.xref, "Resources")
        if kind == "xref":
            doc.xref_set_key(int(value.split()[0]), "ExtGState", "<</Fade<</ca 0.5/CA 0.5>>>>")
        else:
            doc.xref_set_key(page.xref, "Resources/ExtGState", "<</Fade<</ca 0.5/CA 0.5>>>>")
    doc.save(path, deflate=True)


def make_text_under_scans_faded_mark(path: Path) -> None:
    """Like ``make_text_under_scans``, plus a translucent box drawn over each scan: the page
    has a fill opacity below 1, but the scan itself is opaque and still hides the text."""
    make_text_under_scans(path)
    doc = pymupdf.open(path)
    for page in doc:
        page.draw_rect(pymupdf.Rect(40, 40, 140, 80), fill=(1, 0, 0), fill_opacity=0.5)
    doc.save(path, incremental=True, encryption=pymupdf.PDF_ENCRYPT_KEEP)


BLANK_FILLER_PAGES = [3, 7, 11, 15]


def make_blank_fillers(path: Path) -> None:
    """20 native text pages; 4 of them are one gray image repeated as a blank filler.

    Seen in real books (InDesign exports): the filler is drawn on several pages, so it is
    decoration, and those pages are empty, not scanned.
    """
    doc = pymupdf.open()
    gray = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, PAGE_W, PAGE_H), False)
    gray.clear_with(220)
    for i in range(20):
        if i in BLANK_FILLER_PAGES:
            doc.new_page(width=PAGE_W, height=PAGE_H).insert_image(
                pymupdf.Rect(0, 0, PAGE_W, PAGE_H), pixmap=gray
            )
        else:
            _add_text_page(doc)
    doc.save(path, deflate=True)


def make_empty(path: Path) -> None:
    doc = pymupdf.open()
    doc.new_page(width=PAGE_W, height=PAGE_H)
    doc.save(path)


def make_corrupt(path: Path) -> None:
    path.write_bytes(b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R\nthis is not a pdf")


ENCRYPTED_PASSWORD = "secret"


def make_encrypted(path: Path) -> None:
    doc = pymupdf.open()
    _add_text_page(doc)
    doc.save(
        path,
        encryption=pymupdf.PDF_ENCRYPT_AES_256,
        user_pw=ENCRYPTED_PASSWORD,
        owner_pw=ENCRYPTED_PASSWORD + "-owner",
    )


BUILDERS: dict[str, Callable[[Path], None]] = {
    "text": make_text,
    "scanned": make_scanned,
    "ocr": make_ocr,
    "mixed": make_mixed,
    "mostly_text": make_mostly_text,
    "hidden_scans": make_hidden_scans,
    "stamped_scans": make_stamped_scans,
    "text_on_background": make_text_on_background,
    "blank_fillers": make_blank_fillers,
    "empty": make_empty,
    "corrupt": make_corrupt,
    "encrypted": make_encrypted,
}


def build_all(folder: Path) -> dict[str, Path]:
    """Create every sample PDF in ``folder`` and return {case name: path}."""
    folder.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    for name, builder in BUILDERS.items():
        path = folder / f"{name}.pdf"
        builder(path)
        paths[name] = path
    return paths


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python -m tests.pdf_factory <output-folder>")
    for name, p in build_all(Path(sys.argv[1])).items():
        print(f"{name:12} {p}")
