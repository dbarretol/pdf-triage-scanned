"""Class and page-count tags in file names: add, remove and undo (ADR 0004, 0019).

A rename never overwrites a file, and every rename is written to a log of its own (one JSON
object per line, next to the database) so a run can be undone. The cache follows the files:
their rows move to the new path, so results stay valid.
"""

import contextlib
import json
import os
import re
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, TextIO

from pdf_triage_scanned.cache import Cache
from pdf_triage_scanned.discover import discover
from pdf_triage_scanned.models import DocClass
from pdf_triage_scanned.paths import to_extended
from pdf_triage_scanned.report import Status, build_report

LOG_FILE_NAME = "renames.jsonl"

# Limits count UTF-16 code units, as Windows does: an emoji is 2.
# A name longer than this cannot be created on NTFS.
MAX_NAME_CHARS = 255
# Windows MAX_PATH without the final NUL. pdftriage reads longer paths, but Explorer and many
# programs cannot open them, so a rename never makes a path cross this limit.
MAX_PATH_CHARS = 259

_CODE = "|".join(c.value for c in DocClass if c is not DocClass.MIX) + r"|MIX\d{0,3}"
_PREFIX_RE = re.compile(rf"^\[(?:{_CODE})\] ")
_SUFFIX_RE = re.compile(rf" \[(?:{_CODE}|\d+p)\]$", re.ASCII)
# The page count is always a suffix, even if a class tag follows it.
_PAGES_RE = re.compile(rf" \[\d+p\]((?: \[(?:{_CODE})\])*)$", re.ASCII)

# What other tools add to the name of a PDF for the copies and work files they write beside it:
# exam.pdf, exam_clean.json, exam_clean.pdf, exam_clean_untypeset.pdf, exam_FIGS (a folder)...
_STEP_RE = re.compile(
    r"_(?:declutter|clean|untypeset|preview|removed|prep|split|(?:nofigs|figs)(?:_\d+)?)$",
    re.ASCII,
)
_FOLDER_STEP_RE = re.compile(r"_figs(?:_\d+)?$", re.ASCII)


class Position(StrEnum):
    PREFIX = "prefix"  # [SCN] title.pdf
    SUFFIX = "suffix"  # title [SCN].pdf


class Command(StrEnum):
    TAG = "tag"
    UNTAG = "untag"
    UNDO = "undo"
    BY_PAGES = "by-pages"  # moves to subfolders (see by_pages.py)


# --- Names --------------------------------------------------------------------------------


def strip_tag(name: str) -> str:
    """``name`` without its class tags (prefix or suffix) and page count. Unchanged if none."""
    stem, ext = os.path.splitext(name)
    while True:
        bare = _SUFFIX_RE.sub("", _PREFIX_RE.sub("", stem, count=1), count=1)
        if bare == stem or not bare.strip():  # no tag, or nothing left but the tag
            return stem + ext
        stem = bare


def tag_label(doc_class: DocClass, image_ratio: float, detail: bool = False) -> str:
    """Text inside the brackets: the class, or ``MIX40`` (image pages, %) with ``detail``."""
    if detail and doc_class is DocClass.MIX:
        return f"MIX{round(image_ratio * 100)}"
    return doc_class.value


def has_page_count(name: str) -> bool:
    """Whether ``name`` ends with a page count: ``title [350p].pdf``."""
    return _PAGES_RE.search(os.path.splitext(name)[0]) is not None


def tagged_name(name: str, label: str, position: Position = Position.PREFIX, pages: int = 0) -> str:
    """``name`` with exactly one class tag, and its page count at the end unless ``pages`` is 0.
    Any tag it already has is replaced."""
    stem, ext = os.path.splitext(strip_tag(name))
    count = f" [{pages}p]" if pages else ""
    if position is Position.PREFIX:
        return f"[{label}] {stem}{count}{ext}"
    return f"{stem} [{label}]{count}{ext}"


def counted_name(name: str, pages: int) -> str:
    """``name`` with its page count at the end (none if ``pages`` is 0). Class tags stay."""
    stem, ext = os.path.splitext(name)
    while (bare := _PAGES_RE.sub(r"\1", stem)) != stem and bare.strip():
        stem = bare
    return f"{stem} [{pages}p]{ext}" if pages else stem + ext


# --- Plans --------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Rename:
    old: str  # absolute paths, normal form (as in the cache)
    new: str


@dataclass(slots=True)
class RenamePlan:
    renames: list[Rename] = field(default_factory=list)
    collisions: list[Rename] = field(default_factory=list)  # another file has the new name
    too_long: list[Rename] = field(default_factory=list)  # name or path over the limit
    missing: list[Rename] = field(default_factory=list)  # undo: the file is not there now
    linked: list[Rename] = field(default_factory=list)  # tag: tied by name to files beside it
    unchanged: int = 0  # tag: already has the right name
    uncounted: int = 0  # tag, only the page count: the pages could not be counted
    not_current: int = 0  # tag: not analyzed, or changed since: run analyze first
    run: str | None = None  # undo: the run being undone
    command: Command | None = None  # undo: what that run was
    partly_undone: bool = False  # undo: an earlier --undo of this run left files behind

    @property
    def skipped(self) -> list[Rename]:
        return self.collisions + self.too_long + self.missing


def _key(path: str) -> str:
    return os.path.normcase(path)


def _exists(path: str) -> bool:
    return os.path.lexists(to_extended(path))


def win_len(text: str) -> int:
    """Length as Windows counts it (UTF-16 code units)."""
    return len(text.encode("utf-16-le")) // 2


def _too_long(r: Rename) -> bool:
    old, new = win_len(r.old), win_len(r.new)
    return win_len(os.path.basename(r.new)) > MAX_NAME_CHARS or old <= MAX_PATH_CHARS < new


def sort_out(candidates: list[Rename], plan: RenamePlan, *, check_length: bool = True) -> None:
    """Split ``candidates`` into renames that can be done and the ones to skip.

    A target that is taken by a file that is itself being renamed away is not a collision:
    :func:`apply_plan` renames that file first.
    """
    sources = {_key(r.old) for r in candidates}
    targets = Counter(_key(r.new) for r in candidates)
    for r in candidates:
        new = _key(r.new)
        if check_length and _too_long(r):
            plan.too_long.append(r)
        elif targets[new] > 1 or (new not in sources and new != _key(r.old) and _exists(r.new)):
            plan.collisions.append(r)
        else:
            plan.renames.append(r)


def _with_name(path: str, name: str) -> str:
    return os.path.join(os.path.dirname(path), name)


def linked_names(names: Iterable[str]) -> set[str]:
    """Of the ``names`` in a folder, the PDFs tied by name to another file there, casefolded:
    a PDF with copies or work files of other tools beside it, and those copies. Renaming one
    of them would hide from those tools that they go together."""
    folder = {name.casefold() for name in names}
    linked: set[str] = set()
    for name in folder:
        stem, ext = os.path.splitext(name)
        if ext not in (".pdf", ".json"):
            if not _FOLDER_STEP_RE.search(name):
                continue
            stem = name
        while step := _STEP_RE.search(stem):
            stem = stem[: step.start()]
            if f"{stem}.pdf" in folder:
                linked.add(f"{stem}.pdf")
                if ext == ".pdf":
                    linked.add(name)
    return linked


def linked_in(folder: str) -> set[str]:
    try:
        return linked_names(os.listdir(to_extended(folder)))
    except OSError:
        return set()


def plan_tag(
    cache: Cache,
    target: Path,
    *,
    recursive: bool = True,
    position: Position = Position.PREFIX,
    detail: bool = False,
    pages: bool = False,
    pages_only: bool = False,
    include_linked: bool = False,
) -> RenamePlan:
    """Renames that give every file under ``target`` with a valid result its class tag.

    ``pages`` adds the page count. A name that already has one keeps it, brought up to date.
    Files whose pages could not be counted get none. ``pages_only`` writes just the count and
    leaves class tags as they are. Files tied by name to others beside them (``linked_names``)
    are left as they are, unless ``include_linked``.
    """
    report = build_report(cache, target, recursive=recursive)
    plan = RenamePlan()
    candidates: list[Rename] = []
    linked: dict[str, set[str]] = {}  # per folder
    for row in report.rows:
        c = row.cached
        if row.status is not Status.CURRENT or c is None:
            plan.not_current += 1
            continue
        name = os.path.basename(row.found.path)
        if pages_only:
            new_name = counted_name(name, c.page_count)
        else:
            label = tag_label(c.doc_class, c.image_ratio, detail)
            count = c.page_count if pages or has_page_count(name) else 0
            new_name = tagged_name(name, label, position, count)
        if pages_only and not c.page_count and new_name == name:
            plan.uncounted += 1
        elif new_name == name:
            plan.unchanged += 1
        else:
            rename = Rename(row.found.path, _with_name(row.found.path, new_name))
            folder = os.path.dirname(row.found.path)
            if not include_linked and folder not in linked:
                linked[folder] = linked_in(folder)
            tied = not include_linked and name.casefold() in linked[folder]
            (plan.linked if tied else candidates).append(rename)
    sort_out(candidates, plan)
    return plan


def plan_untag(target: Path, *, recursive: bool = True) -> RenamePlan:
    """Renames that remove the tag of every tagged PDF under ``target``. Needs no results."""
    plan = RenamePlan()
    candidates: list[Rename] = []
    for f in discover(target, recursive=recursive, include_cloud=True).files:
        name = os.path.basename(f.path)
        bare = strip_tag(name)
        if bare != name:
            candidates.append(Rename(f.path, _with_name(f.path, bare)))
    sort_out(candidates, plan, check_length=False)  # shorter names only
    return plan


# --- Log ----------------------------------------------------------------------------------


def log_path(db_path: Path) -> Path:
    """The rename log lives next to the database, but never inside it: the database is a cache
    that is recreated when its schema changes (ADR 0013)."""
    return db_path.parent / LOG_FILE_NAME


@dataclass(frozen=True, slots=True)
class LoggedRun:
    run: str
    command: Command
    renames: list[Rename]


class RenameLog:
    """Append-only log of renames, one JSON object per line, grouped by run.

    An undo writes one line per rename it reverts (``undoes``: the run), and one with
    ``skipped`` per rename it gave up on (the file is gone, or its old name is taken). A rename
    that failed (a locked file) gets no line, so the next undo tries it again: a run is undone
    once each of its renames has a line.
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    def _entries(self) -> Iterator[dict[str, Any]]:
        try:
            fh = self.path.open(encoding="utf-8")
        except FileNotFoundError:
            return
        with fh:
            for line in fh:
                try:
                    entry = json.loads(line)
                except ValueError:  # a line cut short by a crash
                    continue
                if isinstance(entry, dict):
                    yield entry

    def runs(self) -> list[LoggedRun]:
        """Every run in the log, oldest first."""
        runs: dict[str, LoggedRun] = {}
        for e in self._entries():
            if e.get("skipped"):
                continue
            try:
                run, command, rename = e["run"], Command(e["command"]), Rename(e["old"], e["new"])
            except (KeyError, ValueError):
                continue
            if run not in runs:
                runs[run] = LoggedRun(run, command, [])
            runs[run].renames.append(rename)
        return list(runs.values())

    def settled(self) -> dict[str, set[Rename]]:
        """Per run, its renames that an undo reverted or gave up on."""
        settled: dict[str, set[Rename]] = {}
        for e in self._entries():
            try:
                run, back = str(e["undoes"]), Rename(e["new"], e["old"])  # undo lines are reversed
            except KeyError:
                continue
            settled.setdefault(run, set()).add(back)
        return settled

    def last_undoable(self) -> tuple[LoggedRun, bool] | None:
        """The most recent run (``tag``, ``untag`` or ``by-pages``) with renames not undone
        yet, reduced to those renames, and whether an earlier undo of it already reverted some."""
        settled = self.settled()
        for run in reversed(self.runs()):
            if run.command is Command.UNDO:
                continue
            done = settled.get(run.run, set())
            left = [r for r in run.renames if r not in done]
            if left:
                return LoggedRun(run.run, run.command, left), bool(done)
        return None

    @contextmanager
    def writer(self, command: Command, undoes: str | None = None) -> Iterator["_LogWriter"]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        run = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
        with self.path.open("a", encoding="utf-8", newline="\n") as fh:
            yield _LogWriter(fh, run, command, undoes)


class _LogWriter:
    def __init__(self, fh: TextIO, run: str, command: Command, undoes: str | None) -> None:
        self._fh, self.run, self._command, self._undoes = fh, run, command, undoes

    def add(self, r: Rename, skipped: str | None = None) -> None:
        entry: dict[str, str] = {"run": self.run, "command": self._command.value}
        if self._undoes:
            entry["undoes"] = self._undoes
        if skipped:
            entry["skipped"] = skipped
        entry |= {"at": datetime.now(UTC).isoformat(timespec="seconds"), "old": r.old, "new": r.new}
        self._fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self._fh.flush()  # each rename is on disk before the next one starts


def plan_undo(log: RenameLog) -> RenamePlan:
    """Renames that revert the last ``tag``, ``untag`` or ``by-pages`` run, newest rename first."""
    plan = RenamePlan()
    found = log.last_undoable()
    if found is None:
        return plan
    last, plan.partly_undone = found
    plan.run, plan.command = last.run, last.command
    candidates: list[Rename] = []
    for r in reversed(last.renames):
        back = Rename(r.new, r.old)
        (candidates if _exists(back.old) else plan.missing).append(back)
    sort_out(candidates, plan, check_length=False)  # these were the names before
    return plan


# --- Apply --------------------------------------------------------------------------------


@dataclass(slots=True)
class Applied:
    done: list[Rename] = field(default_factory=list)
    failed: list[tuple[Rename, str]] = field(default_factory=list)  # locked, no permission...
    collisions: list[Rename] = field(default_factory=list)  # target taken when renaming
    run: str | None = None


def _drop_if_empty(folder: str) -> None:
    with contextlib.suppress(OSError):  # not empty, or in use
        os.rmdir(to_extended(folder))


def apply_plan(
    plan: RenamePlan, log: RenameLog, command: Command, cache: Cache | None = None
) -> Applied:
    """Rename the files of ``plan.renames``, logging each one, and move their cache rows.

    Never overwrites: a target taken at rename time is reported as a collision. Renames whose
    target is freed by another rename of the plan wait for it.

    ``by-pages`` creates the subfolders it moves files to. Undoing it removes them if empty.
    """
    result = Applied()
    undoes = plan.run if command is Command.UNDO else None
    if not plan.renames and not (undoes and plan.skipped):
        return result
    pending = list(plan.renames)
    try:
        with log.writer(command, undoes) as writer:
            result.run = writer.run
            while pending:
                waiting: list[Rename] = []
                for r in pending:
                    if _key(r.new) != _key(r.old) and _exists(r.new):
                        waiting.append(r)
                        continue
                    try:
                        if command is Command.BY_PAGES:
                            os.makedirs(to_extended(os.path.dirname(r.new)), exist_ok=True)
                        os.rename(to_extended(r.old), to_extended(r.new))
                    except OSError as exc:
                        result.failed.append((r, exc.strerror or str(exc)))
                        continue
                    writer.add(r)
                    if cache is not None:
                        cache.rename(r.old, r.new)
                    result.done.append(r)
                if len(waiting) == len(pending):  # no progress: their targets stay taken
                    result.collisions.extend(waiting)
                    break
                pending = waiting
            if command is Command.BY_PAGES:  # subfolders made for files that did not move
                for folder in {os.path.dirname(r.new) for r, _ in result.failed}:
                    _drop_if_empty(folder)
            elif undoes and plan.command is Command.BY_PAGES:
                for folder in {os.path.dirname(r.old) for r in result.done}:
                    _drop_if_empty(folder)
            if undoes:  # given up for good, so they do not hold back earlier runs
                for r in plan.missing:
                    writer.add(r, skipped="missing")
                for r in plan.collisions + result.collisions:
                    writer.add(r, skipped="collision")
    finally:
        if cache is not None:
            cache.commit()
    return result
