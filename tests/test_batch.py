"""Worker pool: parallel results, per-file time limit, crashed workers, locked files."""

import shutil
import time
from pathlib import Path

import pytest

from pdf_triage_scanned.batch import Outcome, analyze_file, run_batch
from pdf_triage_scanned.discover import discover
from pdf_triage_scanned.models import DocClass
from tests.test_classify import EXPECTED
from tests.win_helpers import locked, misbehaving_analyzer, windows_only


def _run(folder: Path, **kwargs: object) -> dict[str, Outcome]:
    outcomes: dict[str, Outcome] = {}

    def collect(outcome: Outcome) -> None:
        assert outcome.found.path not in outcomes  # each file reported once
        outcomes[outcome.found.path] = outcome

    run_batch(discover(folder).files, collect, **kwargs)  # type: ignore[arg-type]
    return {Path(p).stem: o for p, o in outcomes.items()}


def test_every_sample_in_parallel(sample_pdfs: dict[str, Path]) -> None:
    folder = next(iter(sample_pdfs.values())).parent
    outcomes = _run(folder, workers=3)
    assert set(outcomes) == set(sample_pdfs)
    for case, outcome in outcomes.items():
        assert outcome.result is not None
        assert outcome.result.doc_class is EXPECTED[case], case
        assert str(outcome.result.path) == outcome.found.path


def test_no_files_is_a_no_op() -> None:
    run_batch([], lambda o: None)


def test_hung_file_times_out_and_batch_continues(
    tmp_path: Path, sample_pdfs: dict[str, Path]
) -> None:
    for name in ("a_hang", "b_ok", "c_ok", "d_ok"):
        shutil.copy(sample_pdfs["text"], tmp_path / f"{name}.pdf")
    started = time.monotonic()
    outcomes = _run(tmp_path, workers=2, timeout=2, analyzer=misbehaving_analyzer)
    assert time.monotonic() - started < 60
    hung = outcomes["a_hang"].result
    assert hung is not None and hung.doc_class is DocClass.ERR
    assert hung.error and "timed out after 2 s" in hung.error
    for name in ("b_ok", "c_ok", "d_ok"):
        result = outcomes[name].result
        assert result is not None and result.doc_class is DocClass.TXT


def test_crashed_worker_is_replaced(tmp_path: Path, sample_pdfs: dict[str, Path]) -> None:
    for name in ("a_crash", "b_ok", "c_crash", "d_ok"):
        shutil.copy(sample_pdfs["scanned"], tmp_path / f"{name}.pdf")
    outcomes = _run(tmp_path, workers=1, analyzer=misbehaving_analyzer)
    for name in ("a_crash", "c_crash"):
        result = outcomes[name].result
        assert result is not None and result.doc_class is DocClass.ERR
        assert result.error and "crashed (exit code 3)" in result.error
    for name in ("b_ok", "d_ok"):
        result = outcomes[name].result
        assert result is not None and result.doc_class is DocClass.SCN


def test_interrupt_stops_busy_workers_at_once(tmp_path: Path, sample_pdfs: dict[str, Path]) -> None:
    """Ctrl+C with several workers busy: they are all killed together, not one after another."""
    for name in ("a_ok", "b_hang", "c_hang", "d_hang"):
        shutil.copy(sample_pdfs["text"], tmp_path / f"{name}.pdf")
    files = discover(tmp_path).files
    raised_at = 0.0

    def on_outcome(outcome: Outcome) -> None:
        nonlocal raised_at
        raised_at = time.monotonic()
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run_batch(files, on_outcome, workers=4, timeout=600, analyzer=misbehaving_analyzer)
    assert time.monotonic() - raised_at < 2  # was about 2 s per busy worker


@windows_only
def test_locked_file_is_transient(tmp_path: Path, sample_pdfs: dict[str, Path]) -> None:
    path = tmp_path / "busy.pdf"
    shutil.copy(sample_pdfs["text"], path)
    found = discover(path).files[0]
    with locked(path):
        outcome = analyze_file(found)
    assert outcome.result is None
    assert outcome.transient and "locked" in outcome.transient
    assert analyze_file(found).result is not None  # fine once released


def test_vanished_file_is_transient(tmp_path: Path, sample_pdfs: dict[str, Path]) -> None:
    path = tmp_path / "gone.pdf"
    shutil.copy(sample_pdfs["text"], path)
    found = discover(path).files[0]
    path.unlink()
    outcome = analyze_file(found)
    assert outcome.result is None and outcome.transient == "file disappeared"
