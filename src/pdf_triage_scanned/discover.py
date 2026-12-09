"""Find PDF files under a folder without opening them."""

import os
import stat
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from pdf_triage_scanned.paths import from_extended, to_extended

# Windows attributes of files that are not on disk (OneDrive "online-only" and similar).
# Reading them would force a download.
_CLOUD_ONLY = (
    getattr(stat, "FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS", 0x00400000)
    | getattr(stat, "FILE_ATTRIBUTE_RECALL_ON_OPEN", 0x00040000)
    | getattr(stat, "FILE_ATTRIBUTE_OFFLINE", 0x00001000)
)


@dataclass(frozen=True, slots=True)
class FoundFile:
    path: str  # absolute, normal form: the cache key
    size: int
    mtime_ns: int
    cloud_only: bool = False

    @property
    def open_path(self) -> str:
        """Path to open: extended form on Windows, so long paths work."""
        return to_extended(self.path)


@dataclass(slots=True)
class Discovery:
    files: list[FoundFile] = field(default_factory=list)
    cloud_only: list[FoundFile] = field(default_factory=list)  # skipped
    unreadable_dirs: list[str] = field(default_factory=list)


def is_cloud_only(st: os.stat_result) -> bool:
    return bool(getattr(st, "st_file_attributes", 0) & _CLOUD_ONLY)


def _is_pdf(name: str) -> bool:
    return name.lower().endswith(".pdf")


def _walk(root: str, recursive: bool, unreadable: list[str]) -> Iterator[os.DirEntry[str]]:
    stack = [root]
    while stack:
        folder = stack.pop()
        try:
            with os.scandir(folder) as it:
                entries = sorted(it, key=lambda e: e.name.lower())
        except OSError:
            unreadable.append(from_extended(folder))
            continue
        subdirs: list[str] = []
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    subdirs.append(entry.path)
                elif entry.is_file(follow_symlinks=False) and _is_pdf(entry.name):
                    yield entry
            except OSError:
                continue
        if recursive:
            stack.extend(reversed(subdirs))  # keeps alphabetical order


def discover(target: Path, *, recursive: bool = True, include_cloud: bool = False) -> Discovery:
    """PDF files in ``target`` (a folder, or a single file), sorted by path.

    Uses directory-listing data only (``os.scandir``), so no file is opened and OneDrive
    online-only files are not downloaded. Those are skipped unless ``include_cloud``.
    """
    result = Discovery()
    root = to_extended(str(target.resolve()))

    if os.path.isfile(root):
        st = os.stat(root)
        found = FoundFile(from_extended(root), st.st_size, st.st_mtime_ns, is_cloud_only(st))
        (result.cloud_only if found.cloud_only and not include_cloud else result.files).append(
            found
        )
        return result

    for entry in _walk(root, recursive, result.unreadable_dirs):
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        found = FoundFile(from_extended(entry.path), st.st_size, st.st_mtime_ns, is_cloud_only(st))
        if found.cloud_only and not include_cloud:
            result.cloud_only.append(found)
        else:
            result.files.append(found)
    return result
