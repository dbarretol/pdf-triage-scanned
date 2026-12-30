"""Classify one PDF: level 0 resource sweep, level 1 detailed checks, escalation, aggregation.

See the README for the classes. Pages are never rendered and no OCR is done.
"""

import dataclasses
import functools
import hashlib
import itertools
import json
import re
from collections import Counter
from collections.abc import Collection, Iterable, Sequence
from pathlib import Path

import pymupdf

from pdf_triage_scanned.models import (
    DocClass,
    DocumentResult,
    Level0,
    PageKind,
    PageResult,
    Thresholds,
)

DEFAULT_THRESHOLDS = Thresholds()

# Bump when the classification rules change (code, not thresholds): cached results made by
# other rules are then analyzed again. Threshold changes are caught by classifier_id().
CLASSIFIER_VERSION = 6


def classifier_id(th: Thresholds = DEFAULT_THRESHOLDS) -> str:
    """Fingerprint of the rules and thresholds a result was made with, e.g. ``2-1a2b3c4d5e6f``."""
    payload = json.dumps(dataclasses.asdict(th), sort_keys=True)
    return f"{CLASSIFIER_VERSION}-{hashlib.sha256(payload.encode()).hexdigest()[:12]}"


# Scanner and OCR software that often shows up in the Producer / Creator metadata.
_SCAN_SOFTWARE = re.compile(
    r"abbyy|finereader|omnipage|tesseract|ocrmypdf|paper capture|clearscan|readiris|"
    r"paperport|naps2|kofax|capture perfect|imagerunner|xerox|ricoh|konica|kyocera|"
    r"\bcanon\b|\bbrother\b|scan",  # "scan" covers ScanSnap, Epson Scan, HP Scan, scanner...
    re.IGNORECASE,
)

# Text render mode 3 = neither fill nor stroke: the classic invisible OCR layer.
_INVISIBLE_RENDER_MODE = 3
# An image drawn on at least this many analyzed pages is decoration, never a scan.
_MIN_REPEATS = 3
# Above this many images on one page, only the largest are used for the coverage union.
_MAX_IMAGES_FOR_COVERAGE = 200

type Box = tuple[float, float, float, float]


# --- Level 0 -----------------------------------------------------------------------------


def _resources_ref(doc: pymupdf.Document, page_xref: int) -> str | None:
    """The indirect object holding the page's /Resources, inherited ones included, or None
    when the page has its own inline dictionary (nothing to share).
    """
    xref = page_xref
    for _ in range(64):  # guard against cycles in a broken page tree
        kind, value = doc.xref_get_key(xref, "Resources")
        if kind == "xref":
            return value
        if kind != "null":
            return None
        kind, value = doc.xref_get_key(xref, "Parent")
        if kind != "xref":
            return None
        xref = int(value.split()[0])
    return None


type Level0Memo = dict[tuple[str, float, float], Level0]


def level0_page(
    doc: pymupdf.Document,
    pno: int,
    th: Thresholds = DEFAULT_THRESHOLDS,
    memo: Level0Memo | None = None,
) -> Level0:
    """Cheap verdict from the page's resource lists only (fonts and images).

    Pages that share one resource dictionary (common with InDesign / Distiller: thousands of
    fonts listed on every page) get the same verdict, so ``memo`` computes it only once.
    """
    page = doc[pno]
    rect = page.rect
    key = None
    if memo is not None and (ref := _resources_ref(doc, page.xref)) is not None:
        key = (ref, round(rect.width, 1), round(rect.height, 1))
        if key in memo:
            return memo[key]

    has_fonts = bool(doc.get_page_fonts(pno))
    page_pixels = (rect.width / 72 * th.scan_min_dpi) * (rect.height / 72 * th.scan_min_dpi)
    min_pixels = th.large_image_share * page_pixels
    # get_page_images entries: (xref, smask, width, height, ...)
    has_large_image = any(img[2] * img[3] >= min_pixels for img in doc.get_page_images(pno))

    if has_fonts and not has_large_image:
        verdict = Level0.TEXT
    elif has_large_image and not has_fonts:
        verdict = Level0.CANDIDATE
    else:
        verdict = Level0.DOUBTFUL
    if key is not None and memo is not None:
        memo[key] = verdict
    return verdict


# --- Level 1 -----------------------------------------------------------------------------


def _unrotated_rect(page: pymupdf.Page) -> pymupdf.Rect:
    """The visible page before its ``/Rotate`` is applied.

    ``page.rect`` is rotated, but the boxes from ``get_image_info``, ``get_bboxlog`` and
    ``get_texttrace`` are not: compare them with this one.
    """
    return page.rect * page.derotation_matrix


def _clip(box: Sequence[float], page: Box) -> Box | None:
    x0, y0 = max(box[0], page[0]), max(box[1], page[1])
    x1, y1 = min(box[2], page[2]), min(box[3], page[3])
    if x1 <= x0 or y1 <= y0:
        return None
    return (x0, y0, x1, y1)


def union_area(boxes: Iterable[Box]) -> float:
    """Exact area of the union of axis-aligned rectangles (coordinate compression)."""
    rects = list(boxes)
    if not rects:
        return 0.0
    xs = sorted({x for r in rects for x in (r[0], r[2])})
    area = 0.0
    for left, right in itertools.pairwise(xs):
        spans = sorted((r[1], r[3]) for r in rects if r[0] <= left and r[2] >= right)
        covered, cur_start, cur_end = 0.0, None, None
        for y0, y1 in spans:
            if cur_end is None or y0 > cur_end:
                if cur_end is not None and cur_start is not None:
                    covered += cur_end - cur_start
                cur_start, cur_end = y0, y1
            else:
                cur_end = max(cur_end, y1)
        if cur_end is not None and cur_start is not None:
            covered += cur_end - cur_start
        area += covered * (right - left)
    return area


# An image drawn on a page, identified by its xref when that is certain: 0 for inline images
# and for images that cannot be told apart from others in the page's resources.
type DrawnImage = tuple[int, Box]  # (xref or 0, box clipped to the page)
type ResourceImages = dict[tuple[int, int, int], list[int]]  # (width, height, bpc) -> xrefs


def resource_images(doc: pymupdf.Document, pno: int) -> ResourceImages:
    """The images listed in the page's resources, by size. Cheap: reads no image data."""
    by_size: ResourceImages = {}
    # get_page_images entries: (xref, smask, width, height, bpc, ...)
    for img in doc.get_page_images(pno, full=True):
        by_size.setdefault((img[2], img[3], img[4]), []).append(img[0])
    return by_size


def drawn_images(page: pymupdf.Page, resources: ResourceImages | None = None) -> list[DrawnImage]:
    """Images as actually drawn on the page (not the resource list).

    Each one gets its xref if exactly one image in ``resources`` has its size. PyMuPDF can
    give xrefs itself, but it decodes and hashes every image to do it (~0.5 s per page).
    """
    rect = _unrotated_rect(page)
    page_box: Box = (rect.x0, rect.y0, rect.x1, rect.y1)
    drawn: list[DrawnImage] = []
    for info in page.get_image_info():
        if box := _clip(info["bbox"], page_box):
            xrefs = (resources or {}).get((info["width"], info["height"], info["bpc"]), [])
            drawn.append((xrefs[0] if len(xrefs) == 1 else 0, box))
    return drawn


def image_coverage(
    page: pymupdf.Page,
    images: Sequence[DrawnImage] | None = None,
    exclude: Collection[int] = (),
) -> float:
    """Share of the page area (0..1) covered by images, leaving out those in ``exclude``."""
    rect = page.rect
    page_area = rect.width * rect.height
    if page_area <= 0:
        return 0.0
    if images is None:
        images = drawn_images(page)
    boxes = [b for xref, b in images if not (xref and xref in exclude)]
    if len(boxes) > _MAX_IMAGES_FOR_COVERAGE:
        boxes.sort(key=lambda b: (b[2] - b[0]) * (b[3] - b[1]), reverse=True)
        boxes = boxes[:_MAX_IMAGES_FOR_COVERAGE]
    return min(1.0, union_area(boxes) / page_area)


def _key(box: Sequence[float]) -> Box:
    """A box rounded for matching the same image across PyMuPDF calls."""
    x0, y0, x1, y1 = (round(v, 1) for v in box[:4])
    return (x0, y0, x1, y1)


@functools.cache
def _image_alphas_device() -> type | None:
    """A MuPDF device class that records the opacity of each image drawn, in drawing order.

    It uses MuPDF's low-level bindings (``pymupdf.mupdf``), which change more between
    versions than PyMuPDF's own API. So it is built on first use, never at import time: if
    the bindings change, only this check is lost (None), and the program still runs.
    """
    try:
        from pymupdf import mupdf

        class ImageAlphas(mupdf.FzDevice2):
            def __init__(self) -> None:
                super().__init__()
                self.alphas: list[float] = []
                self.use_virtual_fill_image()

            def fill_image(self, arg_0, arg_2, arg_3, arg_4, arg_5) -> None:
                self.alphas.append(arg_4)  # arguments: ctx, image, ctm, alpha, color params

    except Exception:  # the bindings changed: no opacity check
        return None
    return ImageAlphas


def _image_alphas(page: pymupdf.Page) -> list[float] | None:
    """The opacity (0..1) of each image drawn on the page, in drawing order; None if unknown.

    ``get_bboxlog`` and ``get_image_info`` do not give it: a graphics state with a fill
    opacity (``/ca``) makes an image translucent without a mask of its own.
    """
    device = _image_alphas_device()
    if device is None:
        return None
    try:
        from pymupdf import mupdf

        dev = device()
        mupdf.fz_run_page(page.this, dev, mupdf.FzMatrix(), mupdf.FzCookie())
        mupdf.fz_close_device(dev)
    except Exception:  # a damaged page, or bindings that changed: the caller treats it as unknown
        return None
    return dev.alphas


def _opaque_covers(
    page: pymupdf.Page,
    min_share: float,
    ignore: Collection[Box] = (),
    alphas: Sequence[float] | None = None,
) -> list[tuple[int, pymupdf.Rect]]:
    """Opaque images covering at least ``min_share`` of the page: (drawing order, rect).

    The order is the same sequence number ``get_texttrace`` gives each text span.
    Images with a transparency mask are left out: they do not hide what is under them.
    So are images drawn where a box of ``ignore`` is (rounded with ``_key``) and, given
    ``alphas`` (from ``_image_alphas``), images drawn with an opacity below 1.
    """
    page_rect = _unrotated_rect(page)
    page_area = abs(page_rect)
    masked = {_key(info["bbox"]) for info in page.get_image_info() if info.get("has-mask")}
    log = page.get_bboxlog()
    if alphas is not None and len(alphas) != sum(kind == "fill-image" for kind, _ in log):
        return []  # cannot tell which image is which: hide nothing
    images = iter(alphas or ())
    covers: list[tuple[int, pymupdf.Rect]] = []
    for seqno, (kind, box) in enumerate(log):
        if "image" not in kind:
            continue
        alpha = next(images, 1.0) if kind == "fill-image" else 1.0
        if alpha < 1 or _key(box) in masked:
            continue
        rect = pymupdf.Rect(box) & page_rect
        if _key((rect.x0, rect.y0, rect.x1, rect.y1)) in ignore:
            continue
        if page_area > 0 and abs(rect) >= min_share * page_area:
            covers.append((seqno, rect))
    return covers


def count_text(
    page: pymupdf.Page, cover_share: float | None = None, ignore: Collection[Box] = ()
) -> tuple[int, int]:
    """Non-whitespace characters on the page: (visible, invisible).

    With ``cover_share``, text drawn *before* an opaque image that covers that share of the
    page and lies under it is hidden by the image, so it counts as invisible. Some OCR tools
    put their text layer there instead of using invisible text. Images at the boxes in
    ``ignore`` (decoration repeated on several pages) and translucent images do not hide text.
    """
    visible = invisible = 0
    shown: list[tuple[int, pymupdf.Point, int]] = []  # visible spans: (seqno, center, chars)
    for span in page.get_texttrace():
        n = sum(1 for ch in span["chars"] if ch[0] >= 0 and not chr(ch[0]).isspace())
        if span["type"] == _INVISIBLE_RENDER_MODE or span.get("opacity", 1.0) == 0:
            invisible += n
        else:
            visible += n
            if n:
                x0, y0, x1, y1 = span["bbox"]
                shown.append((span["seqno"], pymupdf.Point((x0 + x1) / 2, (y0 + y1) / 2), n))
    if cover_share is not None and visible:

        def hidden_by(covers: list[tuple[int, pymupdf.Rect]]) -> int:
            return sum(
                n
                for seqno, center, n in shown
                if any(seqno < order and center in rect for order, rect in covers)
            )

        hidden = hidden_by(_opaque_covers(page, cover_share, ignore))
        if hidden:  # confirm the images are opaque: that takes running the page once more
            alphas = _image_alphas(page)
            if alphas is None:
                hidden = 0  # unknown opacity: keep the text visible
            else:
                hidden = hidden_by(_opaque_covers(page, cover_share, ignore, alphas))
            visible, invisible = visible - hidden, invisible + hidden
    return visible, invisible


def level1_page(
    page: pymupdf.Page,
    level0: Level0,
    th: Thresholds = DEFAULT_THRESHOLDS,
    *,
    images: Sequence[DrawnImage] | None = None,
    exclude: Collection[int] = (),
    text: tuple[int, int] | None = None,
) -> PageResult:
    """Detailed verdict: real image coverage and amount of (in)visible text.

    Images in ``exclude`` (repeated on several pages: backgrounds, frames,
    blank fillers, logos) do not count as coverage: a scan never repeats an image.
    Text hidden under a page-sized image counts as invisible (see ``count_text``); images in
    ``exclude`` do not hide it either. ``text`` is a (visible, invisible) count already made
    for this page, to skip recounting: pass it only if no image hid text in that count.
    """
    if images is None:
        images = drawn_images(page)
    coverage = image_coverage(page, images, exclude)
    if text is None:
        # Only a page-sized image can hide a page's worth of text: skip the extra pass otherwise.
        share = th.scan_coverage if coverage >= th.scan_coverage else None
        # Match excluded images by their box (get_bboxlog gives no xref), unless a kept image
        # is drawn at the same box: then it may be the one hiding the text.
        kept = {_key(b) for x, b in images if not (x and x in exclude)}
        ignore = {_key(b) for x, b in images if x and x in exclude} - kept
        text = count_text(page, share, ignore)
    visible, invisible = text
    total = visible + invisible

    if total < th.min_text_chars:
        kind = PageKind.SCANNED if coverage >= th.image_only_coverage else PageKind.EMPTY
    elif coverage >= th.scan_coverage:
        # Text over a page-sized image: an OCR layer if mostly invisible. Visible text counts as
        # native only if there is a page's worth of it: a stamp or footer over a scan does not.
        if invisible >= visible:
            kind = PageKind.OCR
        elif visible >= th.min_page_text:
            kind = PageKind.TEXT
        else:
            kind = PageKind.SCANNED
    elif invisible > visible:
        kind = PageKind.OCR
    else:
        kind = PageKind.TEXT

    return PageResult(
        number=page.number if page.number is not None else -1,
        level0=level0,
        kind=kind,
        analyzed=True,
        image_coverage=coverage,
        visible_chars=visible,
        invisible_chars=invisible,
    )


# --- Sampling and escalation -------------------------------------------------------------


def control_sample(pages: Sequence[int], size: int) -> list[int]:
    """Up to ``size`` page numbers spread evenly over ``pages`` (deterministic)."""
    n = len(pages)
    if size <= 0 or n == 0:
        return []
    if n <= size:
        return list(pages)
    return [pages[int((i + 0.5) * n / size)] for i in range(size)]


def _analyze_pages(
    doc: pymupdf.Document, th: Thresholds, full: bool
) -> tuple[list[PageResult], bool]:
    """Classify every page. Returns (pages, escalated)."""
    memo: Level0Memo = {}
    level0 = [level0_page(doc, pno, th, memo) for pno in range(doc.page_count)]
    results: dict[int, PageResult] = {}
    images: dict[int, list[DrawnImage]] = {}
    resources: dict[str, ResourceImages] = {}  # by shared /Resources object

    def page_resources(pno: int) -> ResourceImages:
        ref = _resources_ref(doc, doc[pno].xref)
        if ref is None:
            return resource_images(doc, pno)
        if ref not in resources:
            resources[ref] = resource_images(doc, pno)
        return resources[ref]

    def detail(pno: int) -> PageResult:
        if pno not in results:
            images[pno] = drawn_images(doc[pno], page_resources(pno))
            results[pno] = level1_page(doc[pno], level0[pno], th, images=images[pno])
        return results[pno]

    escalated = False
    if full:
        to_check: list[int] = list(range(doc.page_count))
    else:
        text_pages = [pno for pno, v in enumerate(level0) if v is Level0.TEXT]
        sample = control_sample(text_pages, th.control_sample)
        for pno in sample:
            if detail(pno).kind in (PageKind.SCANNED, PageKind.OCR):
                escalated = True  # level 0 is unreliable for this file
        if escalated:
            to_check = list(range(doc.page_count))
        else:
            to_check = [pno for pno, v in enumerate(level0) if v is not Level0.TEXT]

    for pno in to_check:
        detail(pno)

    # An image drawn on several pages is decoration, not a scan: judge those pages again
    # without it (blank fillers and backgrounds in native books, frames, logos).
    uses = Counter(xref for imgs in images.values() for xref in {x for x, _ in imgs} if xref)
    repeated = {xref for xref, n in uses.items() if n >= _MIN_REPEATS}
    for pno, imgs in images.items():
        if any(x in repeated for x, _ in imgs):
            first = results[pno]
            # Reuse its text count unless the page was covered enough for an image to hide
            # text: the hiding image may be the repeated one, which is decoration.
            reuse = (first.image_coverage or 0) < th.scan_coverage
            results[pno] = level1_page(
                doc[pno], level0[pno], th, images=imgs, exclude=repeated,
                text=(first.visible_chars or 0, first.invisible_chars or 0) if reuse else None,
            )  # fmt: skip

    pages = [
        results.get(pno) or PageResult(number=pno, level0=v, kind=PageKind.TEXT)
        for pno, v in enumerate(level0)
    ]
    return pages, escalated


# --- Document ----------------------------------------------------------------------------


def aggregate(pages: Sequence[PageResult], th: Thresholds = DEFAULT_THRESHOLDS) -> DocClass | None:
    """Document class from page kinds. ``None`` if no page has content."""
    text = sum(1 for p in pages if p.kind is PageKind.TEXT)
    ocr = sum(1 for p in pages if p.kind is PageKind.OCR)
    scanned = sum(1 for p in pages if p.kind is PageKind.SCANNED)
    counted = text + ocr + scanned
    if counted == 0:
        return None
    if text / counted >= th.pure_class:
        return DocClass.TXT
    image = ocr + scanned
    if image / counted >= th.pure_class:
        return DocClass.OCR if ocr / image >= th.ocr_share else DocClass.SCN
    return DocClass.MIX


def scan_hint(*fields: str) -> str | None:
    """The Producer / Creator value that names scanner or OCR software, if any."""
    for value in fields:
        if value and _SCAN_SOFTWARE.search(value):
            return value
    return None


def classify(
    path: Path, *, full: bool = False, th: Thresholds = DEFAULT_THRESHOLDS
) -> DocumentResult:
    """Classify one PDF file. Never raises for bad files: they come back as ``ERR``."""
    result = DocumentResult(path=path, doc_class=DocClass.ERR, full=full)
    try:
        doc = pymupdf.open(path)
    except Exception as exc:
        result.error = f"cannot open: {exc}"
        return result

    with doc:
        try:
            if not doc.is_pdf:
                result.error = "not a PDF"
                return result
            if doc.needs_pass:
                result.error = "encrypted (password required)"
                return result
            result.page_count = doc.page_count
            if doc.page_count == 0:
                result.error = "no pages (corrupt or empty file)"
                return result

            meta = doc.metadata or {}
            result.producer = (meta.get("producer") or "").strip()
            result.creator = (meta.get("creator") or "").strip()
            result.scan_hint = scan_hint(result.producer, result.creator)

            result.pages, result.escalated = _analyze_pages(doc, th, full)
        except Exception as exc:
            result.error = f"unreadable: {exc}"
            return result

    doc_class = aggregate(result.pages, th)
    if doc_class is None:
        result.error = "no text or images on any page"
        return result
    result.doc_class = doc_class
    return result
