"""SQLite cache: round trip, validity rules and schema checks."""

import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from pdf_triage_scanned import classify as classify_module
from pdf_triage_scanned.cache import Cache, CacheError
from pdf_triage_scanned.classify import DEFAULT_THRESHOLDS, classifier_id, classify
from pdf_triage_scanned.discover import FoundFile, discover
from pdf_triage_scanned.models import DocClass, Thresholds


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "data" / "cache.db"  # folder does not exist yet


def _found(path: Path) -> FoundFile:
    return discover(path).files[0]


def test_round_trip(db: Path, sample_pdfs: dict[str, Path]) -> None:
    found = _found(sample_pdfs["mixed"])
    result = classify(sample_pdfs["mixed"])
    with Cache(db) as cache:
        cache.store(found, result)
    with Cache(db) as cache:  # survives reopening
        loaded = cache.load(found.path)
    assert loaded is not None
    assert loaded.doc_class is DocClass.MIX
    assert loaded.page_count == result.page_count
    assert loaded.pages == result.pages
    assert loaded.image_ratio == pytest.approx(result.image_ratio)


def test_error_round_trip(db: Path, sample_pdfs: dict[str, Path]) -> None:
    found = _found(sample_pdfs["encrypted"])
    with Cache(db) as cache:
        cache.store(found, classify(sample_pdfs["encrypted"]))
        loaded = cache.load(found.path)
    assert loaded is not None and loaded.doc_class is DocClass.ERR
    assert loaded.error and "encrypted" in loaded.error


def test_store_replaces(db: Path, sample_pdfs: dict[str, Path]) -> None:
    found = _found(sample_pdfs["mixed"])
    with Cache(db) as cache:
        cache.store(found, classify(sample_pdfs["mixed"]))
        cache.store(found, classify(sample_pdfs["mixed"], full=True))
        cache.commit()
    with sqlite3.connect(db) as con:
        assert con.execute("SELECT COUNT(*) FROM files").fetchone() == (1,)
        assert con.execute("SELECT COUNT(*) FROM pages").fetchone() == (10,)


def test_load_missing(db: Path) -> None:
    with Cache(db) as cache:
        assert cache.load("nope.pdf") is None


def test_fresh_rules(db: Path, sample_pdfs: dict[str, Path]) -> None:
    ok, err = _found(sample_pdfs["text"]), _found(sample_pdfs["corrupt"])
    with Cache(db) as cache:
        cache.store(ok, classify(sample_pdfs["text"]))
        cache.store(err, classify(sample_pdfs["corrupt"]))
        assert cache.fresh([ok, err]) == {ok.path, err.path}
        # changed files
        assert cache.fresh([replace(ok, size=ok.size + 1)]) == set()
        assert cache.fresh([replace(ok, mtime_ns=ok.mtime_ns + 1)]) == set()
        # --full needs a full result
        assert cache.fresh([ok], full=True) == set()
        # --retry-errors
        assert cache.fresh([ok, err], retry_errors=True) == {ok.path}
        # only the files asked for
        assert cache.fresh([ok]) == {ok.path}
    # other rules or thresholds: nothing is fresh
    with Cache(db, classifier=classifier_id(replace(DEFAULT_THRESHOLDS, min_page_text=1))) as cache:
        assert cache.fresh([ok, err]) == set()
    with Cache(db) as cache:
        assert cache.fresh([ok, err]) == {ok.path, err.path}


def test_classifier_id_follows_rules_and_thresholds(monkeypatch: pytest.MonkeyPatch) -> None:
    base = classifier_id()
    assert base == classifier_id(Thresholds())  # stable
    assert classifier_id(replace(DEFAULT_THRESHOLDS, scan_coverage=0.8)) != base
    monkeypatch.setattr(
        classify_module, "CLASSIFIER_VERSION", classify_module.CLASSIFIER_VERSION + 1
    )
    assert classifier_id() != base


def test_class_counts(db: Path, sample_pdfs: dict[str, Path]) -> None:
    with Cache(db) as cache:
        for case in ("text", "scanned", "corrupt", "encrypted"):
            cache.store(_found(sample_pdfs[case]), classify(sample_pdfs[case]))
        counts = cache.class_counts(
            [_found(sample_pdfs[c]).path for c in ("text", "corrupt", "encrypted")]
        )
    assert counts[DocClass.TXT] == 1
    assert counts[DocClass.ERR] == 2
    assert counts[DocClass.SCN] == 0


def test_old_schema_is_recreated(db: Path, sample_pdfs: dict[str, Path]) -> None:
    found = _found(sample_pdfs["text"])
    with Cache(db) as cache:
        cache.store(found, classify(sample_pdfs["text"]))
    with sqlite3.connect(db) as con:
        con.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")
    con.close()
    with Cache(db) as cache:
        assert cache.recreated_from == "1"
        assert cache.fresh([found]) == set()  # old rows are gone
    with Cache(db) as cache:
        assert cache.recreated_from is None


def test_foreign_database_is_never_touched(db: Path) -> None:
    db.parent.mkdir(parents=True)
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE notes (body TEXT)")
    con.close()
    with pytest.raises(CacheError, match="not a pdftriage database"):
        Cache(db)
    with sqlite3.connect(db) as con:
        tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master")]
    con.close()
    assert tables == ["notes"]
