"""Find the original of a PDF and everything made from it. Only reads files.

Exact matches come from SHA-256: a copy carries that of its original in its mark (see
``provenance``). Clues (the same ``/ID``, or content in common) are kept apart: another program
may change an ``/ID``, and two different PDFs may share it.
"""

import hashlib
import os
import re
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf

from pdf_triage_scanned.batch import Outcome, run_batch
from pdf_triage_scanned.discover import FoundFile, discover, is_cloud_only
from pdf_triage_scanned.models import Thresholds
from pdf_triage_scanned.paths import to_extended
from pdf_triage_scanned.provenance import (
    MAX_WORK_BYTES,
    WORK_NAMES,
    Mark,
    WorkFile,
    parse_work_file,
    read_mark,
    read_pdf_id,
)

# Content in common, as a share of the PDF that has less. Measured on 222 real PDFs: copies of
# the same original share 20% of their phrases or more, and unrelated ones under 20%. Books of
# the same publisher share a logo or two, hence the least number of images.
MIN_SHARE = 0.3
MIN_PHRASES = 50  # with fewer, there is too little text to compare
MIN_IMAGES = 5
_PHRASE_WORDS = 5
_MIN_IMAGE_PIXELS = 40_000
_MAX_IMAGE_PAGES = 2  # an image on more pages is decoration


class TraceError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Seen:
    """A PDF, as far as opening it tells."""

    found: FoundFile
    pages: int | None = None
    pdf_id: str | None = None
    mark: Mark | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class Clue:
    seen: Seen
    reasons: tuple[str, ...]


@dataclass(slots=True)
class Trace:
    target: Seen
    sha256: str
    origin: str  # SHA-256 of the original: that of the target itself if nothing else is known
    origin_names: list[str] = field(default_factory=list)  # as told by the work files
    originals: list[Seen] = field(default_factory=list)  # files that are the original
    derived: list[Seen] = field(default_factory=list)  # their mark names the same original
    clues: list[Clue] = field(default_factory=list)
    clue_names: list[str] = field(default_factory=list)  # work files of an original with this /ID
    unreadable: list[tuple[FoundFile, str]] = field(default_factory=list)
    cloud_only: int = 0
    unreadable_dirs: list[str] = field(default_factory=list)
    looked_at: int = 0

    @property
    def is_original(self) -> bool:
        return self.origin == self.sha256

    def missing_pages(self) -> str | None:
        """Pages of the PDF that was cut (the target, or the one it is a part of) that are in
        none of the parts found, as "1-2,335"; "" if none. None if there are no parts."""
        me = self.target.mark.part if self.target.mark else None
        cut = me.cut if me else self.sha256
        parts = [s.mark.part for s in self.derived if s.mark and s.mark.part]
        parts = [p for p in [me, *parts] if p is not None and p.cut == cut]
        if not parts:
            return None
        there: set[int] = set()
        for part in parts:
            there |= part.page_numbers()
        return _ranges(n for n in range(1, parts[0].cut_pages + 1) if n not in there)


def _ranges(numbers: Iterable[int]) -> str:
    """Numbers in order, as "11-19,23"."""
    runs: list[list[int]] = []
    for n in numbers:
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    return ",".join(f"{a}" if a == b else f"{a}-{b}" for a, b in runs)


def look(found: FoundFile) -> Seen:
    """Open a PDF just to read its mark, ``/ID`` and page count."""
    try:
        with pymupdf.open(found.open_path, filetype="pdf") as doc:
            locked = bool(doc.needs_pass)
            return Seen(
                found,
                None if locked else doc.page_count,
                read_pdf_id(doc),
                read_mark(doc),
                "password-protected" if locked else None,
            )
    except Exception as exc:  # MuPDF's own errors have no common public class
        return Seen(found, error=str(exc).replace(found.open_path, found.path))


def file_sha256(found: FoundFile) -> str:
    with open(found.open_path, "rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def find_work_files(folder: Path, *, recursive: bool = True) -> list[WorkFile]:
    """What the work files of other tools under ``folder`` say."""
    found: list[WorkFile] = []
    for root, dirs, names in os.walk(to_extended(str(folder.resolve()))):
        if not recursive:
            dirs.clear()
        for name in names:
            if not WORK_NAMES.search(name):
                continue
            path = os.path.join(root, name)
            try:
                st = os.stat(path)
                if st.st_size > MAX_WORK_BYTES or is_cloud_only(st):
                    continue
                with open(path, encoding="utf-8-sig") as fh:
                    work = parse_work_file(fh.read())
            except (OSError, ValueError):
                continue
            if work is not None:
                found.append(work)
    return found


def trace(
    target: Path,
    folders: Sequence[Path],
    *,
    recursive: bool = True,
    on_progress: Callable[[int, int], None] = lambda done, total: None,
) -> tuple[Trace, list[Seen]]:
    """The relatives of ``target`` in ``folders``, and every other PDF there, for
    :func:`add_content_clues`."""
    own = discover(target, include_cloud=True).files[0]
    if own.cloud_only:
        raise TraceError("the file is online-only: download it first")
    me = look(own)
    try:
        sha = file_sha256(own)
    except OSError as exc:
        raise TraceError(f"cannot read the file: {exc.strerror or exc}") from exc

    files: dict[str, FoundFile] = {}
    works: list[WorkFile] = []
    result = Trace(me, sha, sha)
    cloud: set[str] = set()
    for folder in folders:
        listing = discover(folder, recursive=recursive)
        files |= {f.path.casefold(): f for f in listing.files}
        cloud |= {f.path.casefold() for f in listing.cloud_only}
        result.unreadable_dirs += listing.unreadable_dirs
        works += find_work_files(folder, recursive=recursive)
    result.cloud_only = len(cloud)
    files.pop(own.path.casefold(), None)
    result.looked_at = len(files)

    if me.mark is not None:
        result.origin = me.mark.origin
    else:
        result.origin = next((w.origin for w in works if w.source == sha), sha)
    told = [w for w in works if w.origin == result.origin]
    result.origin_names = _unique(w.origin_name for w in told)
    if me.pdf_id:
        result.clue_names = _unique(
            w.origin_name for w in works if w.origin_id == me.pdf_id and w.origin != result.origin
        )

    # Only files that can be the original are read whole, to compare their SHA-256.
    size = (
        own.size
        if result.is_original
        else next((w.origin_size for w in told if w.origin_size), None)
    )
    pages = me.mark.origin_pages if me.mark else None
    others: list[Seen] = []
    for done, found in enumerate(files.values(), 1):
        seen = look(found)
        if seen.mark is not None:
            is_relative = seen.mark.origin == result.origin
            (result.derived if is_relative else others).append(seen)
        elif _may_be_original(seen, size, pages) and _same_file(found, result.origin):
            result.originals.append(seen)
        else:
            others.append(seen)
            if seen.error:
                result.unreadable.append((found, seen.error))
        on_progress(done, len(files))
    result.clues = [
        Clue(seen, (_id_reason(seen),))
        for seen in others
        if me.pdf_id is not None and seen.pdf_id == me.pdf_id
    ]
    return result, others


def _unique(names: Iterable[str | None]) -> list[str]:
    return sorted({name for name in names if name})


def _may_be_original(seen: Seen, size: int | None, pages: int | None) -> bool:
    if size is not None:
        return seen.found.size == size
    return pages is None or seen.pages is None or seen.pages == pages


def _same_file(found: FoundFile, sha256: str) -> bool:
    try:
        return file_sha256(found) == sha256
    except OSError:
        return False


def _id_reason(seen: Seen) -> str:
    return "same /ID, no mark" if seen.mark is None else "same /ID, its mark names another original"


# --- Content in common ---


@dataclass(slots=True)
class ContentOutcome(Outcome):
    """What a worker read in one PDF."""

    phrases: frozenset[int] = frozenset()
    images: frozenset[int] = frozenset()


def _digest(data: bytes) -> int:
    return int.from_bytes(hashlib.blake2b(data, digest_size=8).digest())


def read_content(found: FoundFile, full: bool, th: Thresholds) -> Outcome:
    """Phrases and images of a PDF, as numbers (runs inside a worker)."""
    words: list[str] = []
    pages_of: dict[int, set[int]] = {}
    try:
        with pymupdf.open(found.open_path, filetype="pdf") as doc:
            for number in range(doc.page_count):
                page = doc[number]
                text = str(page.get_text("text"))
                words += re.findall(r"\w+", unicodedata.normalize("NFKC", text).lower())
                for image in page.get_images():
                    if image[2] * image[3] >= _MIN_IMAGE_PIXELS:
                        pages_of.setdefault(image[0], set()).add(number)
            images = frozenset(
                _digest(doc.xref_stream_raw(xref) or b"")
                for xref, on in pages_of.items()
                if len(on) <= _MAX_IMAGE_PAGES
            )
    except Exception as exc:  # MuPDF's own errors have no common public class
        return Outcome(found, None, str(exc).replace(found.open_path, found.path))
    phrases = frozenset(
        _digest(" ".join(words[i : i + _PHRASE_WORDS]).encode())
        for i in range(len(words) - _PHRASE_WORDS + 1)
    )
    return ContentOutcome(found, None, None, phrases, images)


def content_reasons(a: ContentOutcome, b: ContentOutcome) -> tuple[str, ...]:
    reasons: list[str] = []
    fewer = min(len(a.phrases), len(b.phrases))
    if fewer >= MIN_PHRASES and (share := len(a.phrases & b.phrases) / fewer) >= MIN_SHARE:
        reasons.append(f"{share:.0%} of the phrases in common")
    fewer = min(len(a.images), len(b.images))
    common = len(a.images & b.images)
    if common >= MIN_IMAGES and common / fewer >= MIN_SHARE:
        reasons.append(f"{common} images in common ({common / fewer:.0%})")
    return tuple(reasons)


def add_content_clues(
    result: Trace,
    others: Sequence[Seen],
    *,
    workers: int | None = None,
    on_progress: Callable[[int, int], None] = lambda done, total: None,
) -> None:
    """Add to the clues the PDFs in ``others`` with content in common with the target. Slow:
    every page of every PDF is read."""
    mine: list[Outcome] = []
    run_batch([result.target.found], mine.append, workers=1, analyzer=read_content)
    own = mine[0]
    if not isinstance(own, ContentOutcome):
        raise TraceError(_why_not(own))
    readable = {s.found.path: s for s in others if s.error is None}
    clues = {c.seen.found.path: c for c in result.clues}
    done = 0

    def compare(outcome: Outcome) -> None:
        nonlocal done
        done += 1
        path = outcome.found.path
        if not isinstance(outcome, ContentOutcome):
            result.unreadable.append((outcome.found, _why_not(outcome)))
        elif reasons := content_reasons(own, outcome):
            before = clues[path].reasons if path in clues else ()
            clues[path] = Clue(readable[path], before + reasons)
        on_progress(done, len(readable))

    run_batch([s.found for s in readable.values()], compare, workers=workers, analyzer=read_content)
    result.clues = sorted(clues.values(), key=lambda c: c.seen.found.path.casefold())


def _why_not(outcome: Outcome) -> str:
    return outcome.transient or (outcome.result and outcome.result.error) or "cannot be read"
