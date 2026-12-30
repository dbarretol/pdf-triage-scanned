import hashlib
import json
import shutil
from pathlib import Path

import pymupdf
import pytest
from typer.testing import CliRunner

from pdf_triage_scanned.cli import app
from pdf_triage_scanned.provenance import parse_mark, parse_work_file
from pdf_triage_scanned.trace import Trace, TraceError, add_content_clues, trace

runner = CliRunner()


def _xmp(
    origin: str,
    source: str,
    pages: int,
    tools: tuple[str, ...] = ("cutter 1.0",),
    part: dict[str, object] | None = None,
) -> str:
    fields = "".join(f"<c:{k}>{v}</c:{k}>" for k, v in (part or {}).items())
    prints = "<rdf:li>-</rdf:li>" * pages
    steps = "".join(
        '<rdf:li rdf:parseType="Resource"><stEvt:action>derived</stEvt:action>'
        f"<stEvt:softwareAgent>{tool}</stEvt:softwareAgent></rdf:li>"
        for tool in tools
    )
    return (
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '<rdf:Description rdf:about="" xmlns:p="urn:pdf-provenance:1.0/"'
        ' xmlns:c="urn:pdfcleaver:part:1.0/"'
        ' xmlns:mm="http://ns.adobe.com/xap/1.0/mm/"'
        ' xmlns:stEvt="http://ns.adobe.com/xap/1.0/sType/ResourceEvent#">'
        f"<p:sourceSha256>{source}</p:sourceSha256><p:originSha256>{origin}</p:originSha256>"
        f"<p:originPageCount>{pages}</p:originPageCount><p:fingerprintAlgo>fp1</p:fingerprintAlgo>"
        f"<p:pageFingerprints><rdf:Seq>{prints}</rdf:Seq></p:pageFingerprints>"
        f"<mm:History><rdf:Seq>{steps}</rdf:Seq></mm:History>"
        f"{fields}</rdf:Description></rdf:RDF></x:xmpmeta>"
    )


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _book(path: Path, topic: str, pages: int = 6) -> Path:
    """A PDF with its own words on every page, and an /ID."""
    doc = pymupdf.open()
    for n in range(pages):
        page = doc.new_page()
        for line in range(12):
            words = " ".join(f"{topic}{n}x{line}x{w}" for w in range(6))
            page.insert_text((50, 60 + 20 * line), words, fontsize=9)
    _set_id(doc, hashlib.md5(topic.encode()).hexdigest())
    doc.save(path, no_new_id=True)
    return path


def _set_id(doc: pymupdf.Document, value: str) -> None:
    doc.xref_set_key(-1, "ID", f"[<{value}><{value}>]")


def _part(path: Path, parent: Path, origin: Path, pages: list[int], *, mark: bool = True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with pymupdf.open(origin) as doc:
        total = doc.page_count
    with pymupdf.open(parent) as doc:
        doc.select(pages)
        if mark:
            doc.set_xml_metadata(_xmp(_sha(origin), _sha(parent), total))
        doc.save(path, no_new_id=True)
    return path


def _names(result: Trace) -> tuple[list[str], list[str], list[str]]:
    return (
        [Path(s.found.path).name for s in result.originals],
        [Path(s.found.path).name for s in result.derived],
        [Path(c.seen.found.path).name for c in result.clues],
    )


@pytest.fixture
def library(tmp_path: Path) -> Path:
    """book.pdf, its two parts moved and renamed, a copy of a part, and an unrelated book."""
    root = tmp_path / "library"
    root.mkdir()
    book = _book(root / "book.pdf", "algebra")
    one = _part(root / "maths" / "first.pdf", book, book, [0, 1, 2])
    _part(root / "physics" / "any name.pdf", book, book, [3, 4, 5])
    _part(root / "maths" / "first_clean.pdf", one, book, [0, 1])
    _book(root / "other.pdf", "history")
    return root


def test_from_the_original_to_its_parts(library: Path) -> None:
    result, _ = trace(library / "book.pdf", [library])
    assert result.is_original
    assert _names(result) == ([], ["first.pdf", "first_clean.pdf", "any name.pdf"], [])
    assert result.looked_at == 4


def test_from_a_part_to_the_original(library: Path) -> None:
    (library / "book.pdf").rename(library / "physics" / "renamed.pdf")
    shutil.copy(library / "physics" / "renamed.pdf", library / "twin.pdf")
    result, _ = trace(library / "maths" / "first.pdf", [library])
    originals, derived, clues = _names(result)
    assert originals == ["twin.pdf", "renamed.pdf"]
    assert derived == ["first_clean.pdf", "any name.pdf"]
    assert clues == []


def test_only_the_folder(library: Path) -> None:
    result, _ = trace(library / "book.pdf", [library], recursive=False)
    assert _names(result) == ([], [], [])
    assert result.looked_at == 1


def test_overlapping_folders_count_once(library: Path) -> None:
    result, _ = trace(library / "book.pdf", [library, library / "maths"])
    assert len(result.derived) == 3


def test_same_id_is_only_a_clue(library: Path) -> None:
    book = library / "book.pdf"
    _part(library / "lost.pdf", book, book, [0, 1], mark=False)
    result, _ = trace(library / "maths" / "first.pdf", [library])
    assert _names(result)[2] == ["lost.pdf"]
    assert _names(result)[0] == ["book.pdf"]
    result, _ = trace(library / "lost.pdf", [library])
    originals, derived, clues = _names(result)
    assert (originals, derived) == ([], [])
    assert sorted(clues) == ["any name.pdf", "book.pdf", "first.pdf", "first_clean.pdf"]


def test_work_file_names_a_missing_original(library: Path) -> None:
    book, part = library / "book.pdf", library / "maths" / "first.pdf"
    origin = {
        "filename": "Book 1999.pdf",
        "size_bytes": book.stat().st_size,
        "page_count": 6,
        "pdf_id": hashlib.md5(b"algebra").hexdigest(),
    }
    source = {"sha256": _sha(part), "origin_sha256": _sha(book), "origin": origin}
    (library / "x_clean.json").write_text(json.dumps({"source": source}), encoding="utf-8")
    lost = _part(library / "lost.pdf", book, book, [0], mark=False)

    result, _ = trace(part, [library])
    assert _names(result)[0] == ["book.pdf"]
    book.unlink()
    output = runner.invoke(app, ["trace", str(part), str(library)]).stdout
    assert "The original is not in the folders searched" in output
    assert "Its name was: Book 1999.pdf" in output
    result, _ = trace(lost, [library])
    assert result.clue_names == ["Book 1999.pdf"]


def test_content_finds_what_lost_everything(library: Path) -> None:
    lost = library / "lost.pdf"
    with pymupdf.open(library / "book.pdf") as doc:
        doc.select([1, 2])
        _set_id(doc, "ab" * 16)
        doc.save(lost, no_new_id=True)
    result, others = trace(lost, [library])
    assert result.clues == []
    add_content_clues(result, others, workers=2)
    assert "book.pdf" in _names(result)[2]
    assert "other.pdf" not in _names(result)[2]
    assert "100% of the phrases in common" in result.clues[0].reasons


def test_content_compares_images(tmp_path: Path, sample_pdfs: dict[str, Path]) -> None:
    copy = tmp_path / "copy.pdf"
    with pymupdf.open(sample_pdfs["scanned"]) as doc:
        _set_id(doc, "cd" * 16)
        doc.save(copy, no_new_id=True)
    shutil.copy(sample_pdfs["scanned"], tmp_path / "scan.pdf")
    result, others = trace(copy, [tmp_path])
    add_content_clues(result, others, workers=1)
    assert [c.reasons for c in result.clues] == [("5 images in common (100%)",)]


def test_unreadable_files_are_told(library: Path, sample_pdfs: dict[str, Path]) -> None:
    (library / "broken.pdf").write_bytes(b"not a pdf")
    shutil.copy(sample_pdfs["encrypted"], library / "locked.pdf")
    result, others = trace(library / "book.pdf", [library])
    assert {Path(f.path).name for f, _ in result.unreadable} == {"broken.pdf", "locked.pdf"}
    assert len(result.derived) == 3
    add_content_clues(result, others, workers=1)
    assert len(result.unreadable) == 2
    broken, others = trace(library / "broken.pdf", [library])
    with pytest.raises(TraceError):
        add_content_clues(broken, others, workers=1)


def test_nothing_is_written(library: Path, isolated_db: Path) -> None:
    before = {p: (p.stat().st_mtime_ns, _sha(p)) for p in library.rglob("*.pdf")}
    result = runner.invoke(app, ["trace", str(library / "book.pdf"), "--content", "-j", "1"])
    assert result.exit_code == 0, result.output
    assert "Made from it (3)" in result.stdout
    assert "cutter 1.0" in result.stdout
    assert {p: (p.stat().st_mtime_ns, _sha(p)) for p in library.rglob("*") if p.is_file()} == before
    assert not isolated_db.exists()


def test_command_says_what_is_direct(library: Path) -> None:
    part = library / "maths" / "first.pdf"
    result = runner.invoke(app, ["trace", str(part), str(library)])
    assert "It is a copy, made with cutter 1.0" in result.stdout
    assert "Original (1)" in result.stdout
    direct = [line for line in result.stdout.splitlines() if "made from this PDF" in line]
    assert len(direct) == 1
    assert "first_clean.pdf" in direct[0]


def test_command_without_relatives_and_bad_paths(library: Path) -> None:
    result = runner.invoke(app, ["trace", str(library / "other.pdf")])
    assert result.exit_code == 0
    assert "No relatives found" in result.stdout
    for args in ([library], [library / "book.pdf", library / "nope"], [library / "nope.pdf"]):
        assert runner.invoke(app, ["trace", *map(str, args)]).exit_code == 2


def _cut(folder: Path, book: Path, name: str, number: int, pages: str) -> Path:
    sha = _sha(book)
    part = {
        "cutSha256": sha,
        "cutPageCount": 6,
        "partNumber": number,
        "partCount": 3,
        "cutPages": pages,
    }
    path = folder / name
    with pymupdf.open(book) as doc:
        doc.select([0])
        doc.set_xml_metadata(_xmp(sha, sha, 6, part=part))
        doc.save(path, no_new_id=True)
    return path


def test_pages_in_no_part(tmp_path: Path) -> None:
    book = _book(tmp_path / "book.pdf", "algebra")
    one = _cut(tmp_path, book, "one.pdf", 1, "2")
    _cut(tmp_path, book, "two.pdf", 2, "4-5")
    # The same from the PDF that was cut and from one of its parts.
    for pdf in (book, one):
        output = runner.invoke(app, ["trace", str(pdf)]).stdout
        assert "part 2 of 3, pages 4-5, cutter 1.0" in output
        assert "in none of these parts: 1,3,6" in output
    _cut(tmp_path, book, "three.pdf", 3, "1,3,6")
    assert "Every page of the PDF that was cut" in runner.invoke(app, ["trace", str(book)]).stdout


def test_bad_part_data_is_ignored() -> None:
    good: dict[str, object] = {
        "cutSha256": "c" * 64,
        "cutPageCount": 9,
        "partNumber": 1,
        "partCount": 2,
        "cutPages": "1-3,8-99",
    }
    mark = parse_mark(_xmp("a" * 64, "b" * 64, 3, part=good))
    assert mark is not None and mark.part is not None
    assert mark.part.page_numbers() == {1, 2, 3, 8, 9}
    bad_values: list[dict[str, object]] = [
        {"cutPages": "x"},
        {"partNumber": 3},
        {"cutPageCount": 10**9},
        {"cutSha256": "c"},
    ]
    for bad in bad_values:
        mark = parse_mark(_xmp("a" * 64, "b" * 64, 3, part=good | bad))
        assert mark is not None
        assert mark.part is None


def test_marks_that_are_not_complete_count_as_none() -> None:
    good, sha = _xmp("a" * 64, "b" * 64, 3), "a" * 64
    mark = parse_mark(good)
    assert mark is not None
    assert (mark.origin, mark.origin_pages, mark.tools) == (sha, 3, ("cutter 1.0",))
    bad = (
        "",
        good[:-20],
        good.replace(sha, "a" * 63),
        good.replace("<p:originPageCount>3", "<p:originPageCount>4"),
        good.replace(">fp1<", "><"),
    )
    for xmp in bad:
        assert parse_mark(xmp) is None


def test_work_files_of_others_are_ignored() -> None:
    sha = "a" * 64
    for text in ("", "[]", "{}", '{"source": 3}', '{"source": {"sha256": "x"}}'):
        assert parse_work_file(text) is None
    work = parse_work_file(json.dumps({"source": {"sha256": sha, "origin_sha256": sha}}))
    assert work is not None
    assert work.origin_name is None
