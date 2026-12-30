"""SQLite cache of results. Key: absolute path; a row is valid while size and mtime match."""

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Self

from pdf_triage_scanned import __version__
from pdf_triage_scanned.classify import classifier_id
from pdf_triage_scanned.discover import FoundFile
from pdf_triage_scanned.models import DocClass, DocumentResult, Level0, PageKind, PageResult

SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS files (
    path               TEXT PRIMARY KEY,
    size               INTEGER NOT NULL,
    mtime_ns           INTEGER NOT NULL,
    doc_class          TEXT NOT NULL,
    page_count         INTEGER NOT NULL,
    text_pages         INTEGER NOT NULL,
    ocr_pages          INTEGER NOT NULL,
    scanned_pages      INTEGER NOT NULL,
    empty_pages        INTEGER NOT NULL,
    image_ratio        REAL NOT NULL,
    escalated          INTEGER NOT NULL,
    full               INTEGER NOT NULL,
    producer           TEXT NOT NULL,
    creator            TEXT NOT NULL,
    scan_hint          TEXT,
    error              TEXT,
    classifier         TEXT NOT NULL,
    tool_version       TEXT NOT NULL,
    analyzed_at        TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pages (
    path            TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
    number          INTEGER NOT NULL,
    kind            TEXT NOT NULL,
    level0          TEXT NOT NULL,
    analyzed        INTEGER NOT NULL,
    image_coverage  REAL,
    visible_chars   INTEGER,
    invisible_chars INTEGER,
    PRIMARY KEY (path, number)
);
"""


class CacheError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class CachedFile:
    """Per-file summary stored in the cache (no page detail)."""

    path: str
    size: int
    mtime_ns: int
    doc_class: DocClass
    page_count: int
    text_pages: int
    ocr_pages: int
    scanned_pages: int
    empty_pages: int
    image_ratio: float
    escalated: bool
    full: bool
    producer: str
    creator: str
    scan_hint: str | None
    error: str | None
    analyzed_at: str


_SUMMARY_COLUMNS = (
    "path, size, mtime_ns, doc_class, page_count, text_pages, ocr_pages, scanned_pages, "
    "empty_pages, image_ratio, escalated, full, producer, creator, scan_hint, error, analyzed_at"
)


class Cache:
    """Results database. Use as a context manager; call :meth:`commit` to save progress."""

    def __init__(self, path: Path, classifier: str | None = None) -> None:
        """``classifier``: id of the rules and thresholds in use (default: the built-in ones).
        Rows made with another id are not fresh.
        """
        self.path = path
        self.classifier = classifier or classifier_id()
        # Schema version of an older database that was thrown away and recreated, if any.
        self.recreated_from: str | None = None
        path.parent.mkdir(parents=True, exist_ok=True)
        self._con = self._connect()
        version = self._schema_version()
        if version is not None and version != str(SCHEMA_VERSION):
            # It is only a cache: rebuild it rather than fail. Nothing else lives in this file
            # (the rename log is a file of its own, see tagging.log_path).
            self._con.close()
            for suffix in ("", "-wal", "-shm"):
                Path(f"{path}{suffix}").unlink(missing_ok=True)
            self._con = self._connect()
            self.recreated_from = version
        self._con.executescript(_SCHEMA)
        if version is None or self.recreated_from is not None:
            self._con.execute(
                "INSERT INTO meta (key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),)
            )
            self._con.commit()

    @classmethod
    def open_existing(cls, path: Path) -> Self | None:
        """The database at ``path``, or None if there is none that can be used as it is.

        Unlike the constructor, it never creates a database nor recreates an older one: for
        commands that only take advantage of stored results.
        """
        if not path.is_file():
            return None
        try:
            con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
            try:
                row = con.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
            finally:
                con.close()
            return cls(path) if row == (str(SCHEMA_VERSION),) else None
        except (CacheError, sqlite3.Error, OSError):
            return None

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path)
        con.execute("PRAGMA foreign_keys = ON")
        con.execute("PRAGMA journal_mode = WAL")
        con.execute("PRAGMA synchronous = NORMAL")
        return con

    def _schema_version(self) -> str | None:
        """Schema version stored in the file; None for a new, empty database.

        Raises CacheError for a database that is not ours, so it is never overwritten.
        """
        tables = {r[0] for r in self._con.execute("SELECT name FROM sqlite_master")}
        if not tables:
            return None
        row = None
        if "meta" in tables:
            row = self._con.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
        if row is None:
            self._con.close()
            raise CacheError(f"{self.path} is not a pdftriage database. Use another --db.")
        return str(row[0])

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._con.commit()
        self._con.close()

    def commit(self) -> None:
        self._con.commit()

    # --- Lookup ---

    def fresh(
        self, files: Iterable[FoundFile], *, full: bool = False, retry_errors: bool = False
    ) -> set[str]:
        """Paths in ``files`` whose cached result is still valid."""
        wanted = {f.path: f for f in files}
        valid: set[str] = set()
        rows = self._con.execute(
            "SELECT path, size, mtime_ns, full, doc_class, classifier FROM files"
        )
        for path, size, mtime_ns, was_full, doc_class, classifier in rows:
            f = wanted.get(path)
            if f is None or f.size != size or f.mtime_ns != mtime_ns:
                continue
            if classifier != self.classifier or (full and not was_full):
                continue
            if retry_errors and doc_class == DocClass.ERR:
                continue
            valid.add(path)
        return valid

    def page_counts(self, files: Iterable[FoundFile]) -> dict[str, int]:
        """Page count of each file that has not changed since it was analyzed.

        The rules and thresholds used do not matter: they do not change the number of pages.
        Files whose pages could not be counted are left out.
        """
        wanted = {f.path: (f.size, f.mtime_ns) for f in files}
        return {
            path: pages
            for path, size, mtime_ns, pages in self._con.execute(
                "SELECT path, size, mtime_ns, page_count FROM files WHERE page_count > 0"
            )
            if wanted.get(path) == (size, mtime_ns)
        }

    def load(self, path: str) -> DocumentResult | None:
        row = self._con.execute(
            "SELECT doc_class, page_count, escalated, full, producer, creator, scan_hint, error "
            "FROM files WHERE path = ?",
            (path,),
        ).fetchone()
        if row is None:
            return None
        doc_class, page_count, escalated, full, producer, creator, hint, error = row
        pages = [
            PageResult(
                number=n,
                level0=Level0(l0),
                kind=PageKind(kind),
                analyzed=bool(analyzed),
                image_coverage=cov,
                visible_chars=vis,
                invisible_chars=inv,
            )
            for n, kind, l0, analyzed, cov, vis, inv in self._con.execute(
                "SELECT number, kind, level0, analyzed, image_coverage, visible_chars, "
                "invisible_chars FROM pages WHERE path = ? ORDER BY number",
                (path,),
            )
        ]
        return DocumentResult(
            path=Path(path),
            doc_class=DocClass(doc_class),
            page_count=page_count,
            pages=pages,
            escalated=bool(escalated),
            full=bool(full),
            producer=producer,
            creator=creator,
            scan_hint=hint,
            error=error,
        )

    def class_counts(self, paths: Iterable[str]) -> dict[DocClass, int]:
        """Class of each given path that is in the cache, counted."""
        counts = dict.fromkeys(DocClass, 0)
        wanted = set(paths)
        for path, doc_class in self._con.execute("SELECT path, doc_class FROM files"):
            if path in wanted:
                counts[DocClass(doc_class)] += 1
        return counts

    def summaries(self, paths: Iterable[str]) -> dict[str, CachedFile]:
        """Stored summary of each given path that is in the cache, valid or not."""
        wanted = set(paths)
        found: dict[str, CachedFile] = {}
        for row in self._con.execute(f"SELECT {_SUMMARY_COLUMNS} FROM files"):
            if row[0] in wanted:
                path, size, mtime, cls, pages, txt, ocr, scn, empty, ratio, esc, full, *rest = row
                producer, creator, hint, error, analyzed_at = rest
                found[path] = CachedFile(
                    path, size, mtime, DocClass(cls), pages, txt, ocr, scn, empty, ratio,
                    bool(esc), bool(full), producer, creator, hint, error, analyzed_at,
                )  # fmt: skip
        return found

    def paths(self) -> list[str]:
        """Every path in the cache."""
        return [r[0] for r in self._con.execute("SELECT path FROM files ORDER BY path")]

    def delete(self, paths: Iterable[str]) -> int:
        """Remove these paths (and their pages). Returns how many rows were deleted."""
        cur = self._con.executemany("DELETE FROM files WHERE path = ?", [(p,) for p in paths])
        self._con.commit()
        return cur.rowcount

    def rename(self, old: str, new: str) -> None:
        """Move the result of a renamed file to its new path (not committed).

        A rename keeps size and modification time, so the result stays valid. Any row already
        stored under ``new`` belonged to a file that is gone, and is replaced.
        """
        con = self._con
        con.execute("DELETE FROM files WHERE path = ?", (new,))
        # pages reference files(path): check the key only once both tables are updated.
        con.execute("PRAGMA defer_foreign_keys = ON")
        con.execute("UPDATE files SET path = ? WHERE path = ?", (new, old))
        con.execute("UPDATE pages SET path = ? WHERE path = ?", (new, old))

    # --- Store ---

    def store(self, found: FoundFile, result: DocumentResult) -> None:
        """Insert or replace one result (not committed until :meth:`commit`)."""
        con = self._con
        con.execute("DELETE FROM files WHERE path = ?", (found.path,))
        con.execute(
            "INSERT INTO files VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                found.path,
                found.size,
                found.mtime_ns,
                result.doc_class.value,
                result.page_count,
                result.count(PageKind.TEXT),
                result.count(PageKind.OCR),
                result.count(PageKind.SCANNED),
                result.count(PageKind.EMPTY),
                result.image_ratio,
                int(result.escalated),
                int(result.full),
                result.producer,
                result.creator,
                result.scan_hint,
                result.error,
                self.classifier,
                __version__,
                datetime.now(UTC).isoformat(timespec="seconds"),
            ),
        )
        con.executemany(
            "INSERT INTO pages VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    found.path,
                    p.number,
                    p.kind.value,
                    p.level0.value,
                    int(p.analyzed),
                    p.image_coverage,
                    p.visible_chars,
                    p.invisible_chars,
                )
                for p in result.pages
            ],
        )
