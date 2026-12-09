"""Analyze many files in parallel: one process per core, one file per task, a time limit per
file. A worker that hangs or crashes is killed, its file is marked ``ERR`` and a new worker
takes its place, so one bad PDF never stops the batch.
"""

import contextlib
import multiprocessing as mp
import os
import signal
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from multiprocessing.connection import Connection, wait
from multiprocessing.context import SpawnContext
from multiprocessing.process import BaseProcess
from pathlib import Path
from typing import Any

from pdf_triage_scanned.classify import DEFAULT_THRESHOLDS, classify
from pdf_triage_scanned.discover import FoundFile
from pdf_triage_scanned.models import DocClass, DocumentResult, Thresholds

DEFAULT_TIMEOUT = 300.0  # seconds per file
_POLL_SECONDS = 0.2
# On exit, idle workers get this long (one shared deadline) to leave before being killed.
_STOP_GRACE_SECONDS = 2.0


@dataclass(slots=True)
class Outcome:
    """What happened to one file. ``result`` is None for a transient problem (not cached)."""

    found: FoundFile
    result: DocumentResult | None
    transient: str | None = None  # e.g. locked by another program: try again next run


def default_workers() -> int:
    return max(1, os.cpu_count() or 1)


def _err(found: FoundFile, message: str) -> DocumentResult:
    return DocumentResult(path=Path(found.path), doc_class=DocClass.ERR, error=message)


def analyze_file(
    found: FoundFile, full: bool = False, th: Thresholds = DEFAULT_THRESHOLDS
) -> Outcome:
    """Classify one file (runs inside a worker)."""
    open_path = found.open_path
    try:
        with open(open_path, "rb") as fh:  # cheap check: locked or vanished files
            fh.read(1)
    except PermissionError:
        return Outcome(found, None, "locked by another program or access denied")
    except FileNotFoundError:
        return Outcome(found, None, "file disappeared")
    except OSError as exc:
        return Outcome(found, None, f"cannot read: {exc.strerror or exc}")

    result = classify(Path(open_path), full=full, th=th)
    result.path = Path(found.path)
    if result.error and open_path != found.path:
        result.error = result.error.replace(open_path, found.path)
    return Outcome(found, result)


type Analyzer = Callable[[FoundFile, bool, Thresholds], Outcome]
"""Runs in a worker; must be a top-level (picklable) function."""


def _worker_main(conn: Connection, full: bool, th: Thresholds, analyzer: Analyzer) -> None:
    # Ctrl+C is handled by the parent, which stops the workers itself.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    import pymupdf

    pymupdf.TOOLS.mupdf_display_errors(False)
    while True:
        try:
            task = conn.recv()
        except EOFError:
            return
        if task is None:
            return
        conn.send(analyzer(task, full, th))


class _Slot:
    """One worker process and the file it is working on."""

    def __init__(self, ctx: SpawnContext, full: bool, th: Thresholds, analyzer: Analyzer) -> None:
        self._ctx, self._full, self._th, self._analyzer = ctx, full, th, analyzer
        self.task: FoundFile | None = None
        self.started = 0.0
        self.conn: Any  # Connection, or PipeConnection on Windows
        self.proc: BaseProcess
        self._spawn()

    def _spawn(self) -> None:
        parent, child = self._ctx.Pipe()
        self.proc = self._ctx.Process(
            target=_worker_main, args=(child, self._full, self._th, self._analyzer), daemon=True
        )
        self.proc.start()
        child.close()
        self.conn = parent
        self.task = None

    def give(self, found: FoundFile) -> None:
        self.task = found
        self.started = time.monotonic()
        self.conn.send(found)

    def restart(self) -> None:
        self.kill()
        self._spawn()

    def kill(self) -> None:
        if self.proc.is_alive():
            self.proc.kill()
        self.proc.join(timeout=5)
        self.conn.close()

    def ask_to_stop(self) -> None:
        with contextlib.suppress(OSError):
            self.conn.send(None)


def _stop_all(slots: Sequence[_Slot], grace: float = _STOP_GRACE_SECONDS) -> None:
    """Stop every worker at once. Busy ones (interrupted run) are killed: their result would
    not be read anyway. Idle ones are asked to exit and get one shared grace period.
    """
    for slot in slots:
        if slot.task is not None:
            slot.kill()
        else:
            slot.ask_to_stop()
    deadline = time.monotonic() + grace
    for slot in slots:
        slot.proc.join(timeout=max(0.0, deadline - time.monotonic()))
    for slot in slots:
        slot.kill()


def run_batch(
    files: Sequence[FoundFile],
    on_outcome: Callable[[Outcome], None],
    *,
    workers: int | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    full: bool = False,
    th: Thresholds = DEFAULT_THRESHOLDS,
    analyzer: Analyzer = analyze_file,
) -> None:
    """Analyze ``files`` in worker processes, calling ``on_outcome`` (in this process) as each
    one finishes. Results arrive in completion order. ``th``: thresholds to classify with.
    """
    if not files:
        return
    ctx = mp.get_context("spawn")  # the only method on Windows; same behavior everywhere
    pending = deque(files)
    count = min(workers or default_workers(), len(files))
    slots = [_Slot(ctx, full, th, analyzer) for _ in range(count)]
    try:
        while True:
            for slot in slots:
                if slot.task is None and pending:
                    slot.give(pending.popleft())
            busy = [s for s in slots if s.task is not None]
            if not busy:
                break

            wait([obj for s in busy for obj in (s.conn, s.proc.sentinel)], _POLL_SECONDS)
            now = time.monotonic()
            for slot in busy:
                task = slot.task
                assert task is not None
                outcome: Outcome | None = None
                try:
                    if slot.conn.poll():
                        outcome = slot.conn.recv()
                        slot.task = None
                except (EOFError, OSError):
                    pass
                if outcome is not None:
                    on_outcome(outcome)
                elif not slot.proc.is_alive():
                    code = slot.proc.exitcode
                    slot.restart()
                    on_outcome(Outcome(task, _err(task, f"analysis crashed (exit code {code})")))
                elif now - slot.started > timeout:
                    slot.restart()
                    on_outcome(Outcome(task, _err(task, f"timed out after {timeout:g} s")))
    finally:
        _stop_all(slots)
