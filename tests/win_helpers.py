"""Windows-only helpers and worker functions used by the batch tests."""

import ctypes
import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from pdf_triage_scanned.batch import Outcome, analyze_file
from pdf_triage_scanned.discover import FoundFile
from pdf_triage_scanned.models import Thresholds

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")

FILE_ATTRIBUTE_ARCHIVE = 0x20
FILE_ATTRIBUTE_OFFLINE = 0x1000


def set_offline(path: Path) -> None:
    """Mark a file as not on disk, like an OneDrive online-only file."""
    ok = ctypes.windll.kernel32.SetFileAttributesW(  # type: ignore[attr-defined]
        str(path), FILE_ATTRIBUTE_ARCHIVE | FILE_ATTRIBUTE_OFFLINE
    )
    assert ok, ctypes.WinError()  # type: ignore[attr-defined]


@contextmanager
def locked(path: Path) -> Iterator[None]:
    """Hold ``path`` open with no sharing, as some programs do."""
    generic_read, open_existing, no_sharing = 0x80000000, 3, 0
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    kernel32.CreateFileW.restype = ctypes.c_void_p
    handle = kernel32.CreateFileW(str(path), generic_read, no_sharing, None, open_existing, 0, None)
    assert handle not in (None, ctypes.c_void_p(-1).value), ctypes.WinError()  # type: ignore[attr-defined]
    try:
        yield
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))


def misbehaving_analyzer(found: FoundFile, full: bool, th: Thresholds) -> Outcome:
    """Hangs on files named *hang*, kills its process on *crash*; normal otherwise."""
    name = Path(found.path).name
    if "hang" in name:
        time.sleep(120)
    if "crash" in name:
        os._exit(3)
    return analyze_file(found, full, th)
