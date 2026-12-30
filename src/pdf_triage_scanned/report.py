"""Reports from the cache: cross it with the files in a folder today, export CSV, prune.

Nothing here opens a PDF: it only lists folders and reads the cache.
"""

import csv
import os
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from pdf_triage_scanned.cache import Cache, CachedFile
from pdf_triage_scanned.discover import Discovery, FoundFile, discover
from pdf_triage_scanned.models import DocClass
from pdf_triage_scanned.paths import to_extended


class Status(StrEnum):
    CURRENT = "current"  # cached result is valid
    OUTDATED = "outdated"  # file changed, or analyzed with other rules or thresholds
    NOT_ANALYZED = "not analyzed"


@dataclass(frozen=True, slots=True)
class ReportRow:
    found: FoundFile
    status: Status
    cached: CachedFile | None  # set for current and outdated rows


@dataclass(slots=True)
class Report:
    discovery: Discovery
    rows: list[ReportRow] = field(default_factory=list)

    def with_status(self, status: Status) -> list[ReportRow]:
        return [r for r in self.rows if r.status is status]

    def current(self, doc_class: DocClass | None = None) -> list[CachedFile]:
        """Valid results, optionally of one class only."""
        return [
            r.cached
            for r in self.rows
            if r.status is Status.CURRENT
            and r.cached is not None
            and (doc_class is None or r.cached.doc_class is doc_class)
        ]


def build_report(cache: Cache, target: Path, *, recursive: bool = True) -> Report:
    """Every PDF under ``target`` today, with its cached result and whether it is valid.

    Online-only files are included: reporting does not open (download) them.
    """
    found = discover(target, recursive=recursive, include_cloud=True)
    fresh = cache.fresh(found.files)
    stored = cache.summaries(f.path for f in found.files)
    report = Report(discovery=found)
    for f in found.files:
        cached = stored.get(f.path)
        if f.path in fresh:
            status = Status.CURRENT
        elif cached is not None:
            status = Status.OUTDATED
        else:
            status = Status.NOT_ANALYZED
        report.rows.append(ReportRow(f, status, cached))
    return report


# --- CSV ----------------------------------------------------------------------------------

CSV_COLUMNS = (
    "path",
    "name",
    "status",
    "class",
    "pages",
    "text_pages",
    "ocr_pages",
    "scanned_pages",
    "empty_pages",
    "scanned_pct",
    "ocr_pct",
    "escalated",
    "full",
    "producer",
    "creator",
    "scan_hint",
    "error",
    "analyzed_at",
    "size_bytes",
    "cloud_only",
)


def pct(part: int, c: CachedFile) -> float | None:
    """Share of the non-empty pages, in percent (one decimal)."""
    counted = c.text_pages + c.ocr_pages + c.scanned_pages
    return round(100 * part / counted, 1) if counted else None


def _csv_record(row: ReportRow) -> list[object]:
    f, c = row.found, row.cached
    base: list[object] = [f.path, os.path.basename(f.path), row.status.value]
    tail: list[object] = [f.size, int(f.cloud_only)]
    if c is None:
        return base + [""] * (len(CSV_COLUMNS) - len(base) - len(tail)) + tail
    return [
        *base,
        c.doc_class.value,
        c.page_count,
        c.text_pages,
        c.ocr_pages,
        c.scanned_pages,
        c.empty_pages,
        pct(c.scanned_pages, c),
        pct(c.ocr_pages, c),
        int(c.escalated),
        int(c.full),
        c.producer,
        c.creator,
        c.scan_hint,
        c.error,
        c.analyzed_at,
        *tail,
    ]


def _cell(value: object, decimal_comma: bool) -> object:
    if value is None:
        return ""
    if decimal_comma and isinstance(value, float):
        return str(value).replace(".", ",")
    return value


def write_csv(report: Report, dest: Path, delimiter: str = ",") -> int:
    """Write one line per file. UTF-8 with BOM so Excel reads accents. Returns rows written.

    With ``;`` as separator (European Excel), decimals use a comma: 5,7 rather than 5.7,
    which such Excel would read as a date.
    """
    decimal_comma = delimiter == ";"
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh, delimiter=delimiter)
        writer.writerow(CSV_COLUMNS)
        for row in report.rows:
            writer.writerow(_cell(v, decimal_comma) for v in _csv_record(row))
    return len(report.rows)


# --- Prune --------------------------------------------------------------------------------


@dataclass(slots=True)
class PrunePlan:
    stale: list[str] = field(default_factory=list)  # file is gone: row can be deleted
    unreachable: list[str] = field(default_factory=list)  # drive or share not available: kept


def _is_under(path: str, folder: str, *, any_accents: bool = False) -> bool:
    """``any_accents``: take the two ways of storing an accent (NFC and NFD) as the same."""
    if any_accents:
        path, folder = (unicodedata.normalize("NFC", p) for p in (path, folder))
    p, f = os.path.normcase(path), os.path.normcase(folder).rstrip("\\/")
    return p == f or p.startswith(f + os.sep)


def plan_prune(paths: Iterable[str], under: Path | None = None) -> PrunePlan:
    """Cached paths whose file no longer exists.

    A path whose drive or network share is not available right now (USB disk unplugged,
    offline share) is never treated as deleted: it goes to ``unreachable``.

    If ``under`` is gone, the disk cannot tell how its accents were stored, so both forms
    match. If it exists, only its exact name does: the other form may be another folder.
    """
    folder = str(under.resolve()) if under is not None else None
    gone = folder is not None and not os.path.lexists(to_extended(folder))
    roots: dict[str, bool] = {}
    plan = PrunePlan()
    for path in paths:
        if folder is not None and not _is_under(path, folder, any_accents=gone):
            continue
        if os.path.lexists(to_extended(path)):
            continue
        anchor = Path(path).anchor
        if anchor not in roots:
            roots[anchor] = bool(anchor) and os.path.exists(to_extended(anchor))
        (plan.stale if roots[anchor] else plan.unreachable).append(path)
    return plan
