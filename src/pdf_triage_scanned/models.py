"""Result types and thresholds used by the classifier."""

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path


class DocClass(StrEnum):
    """Class of a whole document; the value is the tag written in file names."""

    TXT = "TXT"  # native text
    OCR = "OCR"  # scanned, with an OCR text layer
    SCN = "SCN"  # scanned, no text layer
    MIX = "MIX"  # mix of text and scanned pages
    ERR = "ERR"  # corrupt, encrypted or unreadable


class PageKind(StrEnum):
    """Content type of a single page."""

    TEXT = "text"  # native text
    OCR = "ocr"  # page-sized image with a text layer
    SCANNED = "scanned"  # mostly image, no usable text
    EMPTY = "empty"  # blank or vector graphics only: not counted


class Level0(StrEnum):
    """Verdict of the cheap resource sweep (level 0)."""

    TEXT = "text"  # fonts and no page-sized image
    CANDIDATE = "candidate"  # page-sized image and no fonts: probably scanned
    DOUBTFUL = "doubtful"  # anything else: needs level 1


@dataclass(frozen=True, slots=True)
class Thresholds:
    """Tunable limits. Defaults are a first guess, to be calibrated on real collections."""

    # Level 0: an image is "page-sized" if it has at least this share of the pixels the
    # page would have at ``scan_min_dpi``.
    scan_min_dpi: float = 60.0
    large_image_share: float = 0.5
    # Level 1: share of the page area covered by images.
    scan_coverage: float = 0.85  # page-sized image: scanned or OCR when text is present
    image_only_coverage: float = 0.5  # with no text, a page this covered counts as scanned
    # Level 1: non-whitespace characters needed for a page to "have text".
    min_text_chars: int = 50
    # Level 1: visible characters a page-sized image needs on top of it to be native text.
    # Less (a library stamp, a page number, a JSTOR footer) leaves the page scanned.
    # Calibrated (F3): stamps are ~100-150 characters; sparse native pages over a full-page
    # decorative background start at ~260.
    min_page_text: int = 200
    # Control sample: level-0 text pages re-checked at level 1.
    control_sample: int = 10
    # Document: share of counted pages needed for a pure class; otherwise MIX.
    pure_class: float = 0.95
    # Document: among image pages (OCR + scanned), share with a text layer needed for OCR.
    # Calibrated (F3): OCR engines leave covers, blank and picture pages without text, so OCR
    # books measured 78-100 %; books never OCR'd measured 0 %.
    ocr_share: float = 0.5


@dataclass(slots=True)
class PageResult:
    """Classification of one page. ``number`` is 0-based."""

    number: int
    level0: Level0
    kind: PageKind
    analyzed: bool = False  # True if level 1 ran; otherwise ``kind`` comes from level 0
    image_coverage: float | None = None
    visible_chars: int | None = None
    invisible_chars: int | None = None


@dataclass(slots=True)
class DocumentResult:
    """Classification of one PDF file."""

    path: Path
    doc_class: DocClass
    page_count: int = 0
    pages: list[PageResult] = field(default_factory=list)
    escalated: bool = False  # the control sample contradicted level 0: all pages analyzed
    full: bool = False  # level 1 was forced on all pages
    producer: str = ""
    creator: str = ""
    scan_hint: str | None = None  # scanner / OCR software named in Producer or Creator
    error: str | None = None

    def count(self, kind: PageKind) -> int:
        return sum(1 for p in self.pages if p.kind is kind)

    @property
    def counted_pages(self) -> int:
        """Pages that take part in the class decision (not empty)."""
        return sum(1 for p in self.pages if p.kind is not PageKind.EMPTY)

    @property
    def image_ratio(self) -> float:
        """Share of counted pages that are image-based (scanned or OCR), 0..1."""
        counted = self.counted_pages
        if not counted:
            return 0.0
        return (self.count(PageKind.SCANNED) + self.count(PageKind.OCR)) / counted
