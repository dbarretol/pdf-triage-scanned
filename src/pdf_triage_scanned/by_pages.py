"""Move the PDFs of a folder into subfolders by their number of pages.

Works on its own: no earlier ``analyze`` is needed. A page count already in the results
database is used if the file has not changed since; any other PDF is opened to count its pages.
"""

import itertools
import os
import re
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf

from pdf_triage_scanned.cache import Cache
from pdf_triage_scanned.discover import FoundFile, discover
from pdf_triage_scanned.tagging import Rename, RenamePlan, linked_in, sort_out

DEFAULT_GROUPS = 5

_RANGE_RE = re.compile(r"(\d+)(?:-(\d+)|([-+]))?", re.ASCII)


class RangeError(ValueError):
    """The page ranges given are not valid."""


@dataclass(frozen=True, slots=True)
class PageRange:
    first: int
    last: int | None  # None: no upper limit

    @property
    def folder(self) -> str:
        """Padded with zeros, so that programs that sort letter by letter keep the order."""
        if self.last is None:
            return f"{self.first:04}_o_mas_paginas"
        return f"{self.first:04}_a_{self.last:04}_paginas"

    def __contains__(self, pages: int) -> bool:
        return self.first <= pages and (self.last is None or pages <= self.last)


DEFAULT_RANGES = tuple(
    PageRange(first, last)
    for first, last in (
        (1, 5), (6, 10), (11, 15), (16, 20), (21, 30), (31, 40), (41, 50), (51, 100), (101, 150),
        (151, None),
    )
)  # fmt: skip


def parse_ranges(text: str) -> tuple[PageRange, ...]:
    """Ranges written as ``1-10,11-50,51+``: in order, without overlaps."""
    ranges: list[PageRange] = []
    for item in text.split(","):
        match = _RANGE_RE.fullmatch(item.strip())
        if match is None:
            raise RangeError(f"'{item.strip()}' is not a range: write 1-10, or 51+ for no limit")
        first = int(match[1])
        last = int(match[2]) if match[2] else None if match[3] else first
        if first < 1 or (last is not None and last < first):
            raise RangeError(f"'{item.strip()}' is not a range of pages")
        if ranges and (ranges[-1].last is None or first <= ranges[-1].last):
            raise RangeError(f"'{item.strip()}' overlaps the range before it, or is out of order")
        ranges.append(PageRange(first, last))
    return tuple(ranges)


def auto_ranges(counts: Iterable[int], groups: int) -> tuple[PageRange, ...]:
    """At most ``groups`` ranges with about as many files each.

    Files with the same number of pages always go together, so there can be fewer ranges.
    """
    files = Counter(counts)
    if not files:
        return ()
    distinct = sorted(files)
    groups = max(1, min(groups, len(distinct)))
    target = files.total() / groups
    ranges: list[PageRange] = []
    first, gathered = distinct[0], 0
    for pages, following in itertools.pairwise(distinct):
        gathered += files[pages]
        if len(ranges) < groups - 1 and gathered >= target:
            ranges.append(PageRange(first, pages))
            first, gathered = following, 0
    return (*ranges, PageRange(first, None))


def count_pages(file: FoundFile) -> int:
    """Pages of a PDF, opening it. Raises ValueError if they cannot be counted."""
    try:
        with pymupdf.open(file.open_path, filetype="pdf") as doc:
            if doc.needs_pass:
                raise ValueError("encrypted (password required)")
            pages = doc.page_count
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"cannot open: {exc}") from exc
    if not pages:
        raise ValueError("no pages (corrupt or empty file)")
    return pages


@dataclass(slots=True)
class MovePlan(RenamePlan):
    ranges: tuple[PageRange, ...] = ()
    pages: dict[str, int] = field(default_factory=dict)  # path -> page count
    from_cache: int = 0  # page counts that needed no PDF to be opened
    unreadable: list[tuple[str, str]] = field(default_factory=list)  # path, reason
    no_range: list[str] = field(default_factory=list)  # pages in none of the ranges
    cloud_only: int = 0  # skipped: counting their pages would download them


def plan_moves(
    folder: Path,
    cache: Cache | None = None,
    *,
    ranges: Sequence[PageRange] = DEFAULT_RANGES,
    groups: int | None = None,
    include_linked: bool = False,
    on_progress: Callable[[int, int], None] | None = None,
) -> MovePlan:
    """Moves of the PDFs right in ``folder`` (not in its subfolders) to a subfolder per range.

    With ``groups``, the ranges are worked out from the files instead (:func:`auto_ranges`).
    PDFs tied by name to other files beside them stay, unless ``include_linked``: the tools
    that made those files look for them in the same folder.
    """
    pymupdf.TOOLS.mupdf_display_errors(False)  # damaged files are reported in the plan
    found = discover(folder, recursive=False)
    known = cache.page_counts([*found.files, *found.cloud_only]) if cache else {}
    plan = MovePlan(cloud_only=sum(f.path not in known for f in found.cloud_only))
    files = found.files + [f for f in found.cloud_only if f.path in known]
    files.sort(key=lambda f: f.path.lower())
    linked = set() if include_linked else linked_in(str(folder.resolve()))
    movable: list[str] = []
    for n, f in enumerate(files, 1):
        name = os.path.basename(f.path)
        if f.path in known:
            plan.pages[f.path] = known[f.path]
            plan.from_cache += 1
        else:
            try:
                plan.pages[f.path] = count_pages(f)
            except ValueError as exc:
                plan.unreadable.append((f.path, str(exc)))
        if f.path in plan.pages:
            if name.casefold() in linked:
                plan.linked.append(Rename(f.path, f.path))
            else:
                movable.append(f.path)
        if on_progress is not None:
            on_progress(n, len(files))

    if groups is not None:
        ranges = auto_ranges((plan.pages[p] for p in movable), groups)
    plan.ranges = tuple(ranges)
    candidates: list[Rename] = []
    for path in movable:
        target = next((r for r in plan.ranges if plan.pages[path] in r), None)
        if target is None:
            plan.no_range.append(path)
            continue
        parent, name = os.path.split(path)
        candidates.append(Rename(path, os.path.join(parent, target.folder, name)))
    sort_out(candidates, plan)
    return plan
