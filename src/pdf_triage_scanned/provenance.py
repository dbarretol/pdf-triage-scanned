"""Read where a PDF came from: the mark that other tools write into their copies, the `/ID`,
and the work files they keep beside them. Nothing here writes to any file.

The mark is in the XMP metadata, under the namespace ``urn:pdf-provenance:1.0/``. It holds the
SHA-256 of the first PDF of the chain (``originSha256``) and of the PDF the copy was made from
(``sourceSha256``), plus one text fingerprint per page of the first one. A mark that is not
complete counts as none, as in the tools that write it.

A PDF that is a part of another also says which one, in a namespace of its own.
"""

import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any

import pymupdf

_NS = "{urn:pdf-provenance:1.0/}"
_PART_NS = "{urn:pdfcleaver:part:1.0/}"
_RDF = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}"
_XMP_MM = "{http://ns.adobe.com/xap/1.0/mm/}"
_ST_EVT = "{http://ns.adobe.com/xap/1.0/sType/ResourceEvent#}"
_SHA256 = re.compile(r"[0-9a-f]{64}")
_PAGES = re.compile(r"\d{1,7}(?:-\d{1,7})?(?:,\d{1,7}(?:-\d{1,7})?)*", re.ASCII)
_MAX_PAGES = 1_000_000  # of a PDF that was cut: more is a damaged mark

# Endings of the work files of the tools that write the mark.
WORK_NAMES = re.compile(
    r"(?:_(?:declutter|clean|untypeset|split|figs(?:_\d+)?)|^project)\.json$", re.IGNORECASE
)
MAX_WORK_BYTES = 50_000_000  # a larger file is not the work of these tools


@dataclass(frozen=True, slots=True)
class Part:
    cut: str  # SHA-256 of the PDF that was cut
    cut_pages: int
    number: int
    count: int
    pages: str  # those of the PDF that was cut: "11-19,23-36"

    def page_numbers(self) -> set[int]:
        found: set[int] = set()
        for piece in self.pages.split(","):
            first, _, last = piece.partition("-")
            found.update(range(int(first), min(int(last or first), self.cut_pages) + 1))
        return found


@dataclass(frozen=True, slots=True)
class Mark:
    source: str  # SHA-256 of the PDF this copy was made from
    origin: str  # SHA-256 of the first PDF of the chain
    origin_pages: int
    tools: tuple[str, ...] = ()  # every step of the chain: "name 1.0"
    part: Part | None = None


@dataclass(frozen=True, slots=True)
class WorkFile:
    """What a work file says of the PDF it belongs to and of its original."""

    source: str
    origin: str
    # Of the original, if the file tells it. The name is the one it had when it was opened.
    origin_name: str | None = None
    origin_size: int | None = None
    origin_id: str | None = None


def read_mark(doc: pymupdf.Document) -> Mark | None:
    try:
        xmp = doc.get_xml_metadata() or ""
    except Exception:  # MuPDF's own errors have no common public class
        return None
    return parse_mark(xmp)


def parse_mark(xmp: str) -> Mark | None:
    if _NS.strip("{}") not in xmp:
        return None
    try:
        root = ET.fromstring(xmp.strip().lstrip("\ufeff"))
    except ET.ParseError:
        return None
    values: dict[str, str] = {}
    part: dict[str, str] = {}
    fingerprints = 0
    tools: list[str] = []
    for desc in root.iter(f"{_RDF}Description"):
        for key, value in desc.attrib.items():
            if key.startswith(_NS):
                values[key.removeprefix(_NS)] = value
            elif key.startswith(_PART_NS):
                part[key.removeprefix(_PART_NS)] = value
        for child in desc:
            if child.tag == f"{_NS}pageFingerprints":
                fingerprints = sum(1 for _ in child.iter(f"{_RDF}li"))
            elif child.tag.startswith(_NS):
                values[child.tag.removeprefix(_NS)] = (child.text or "").strip()
            elif child.tag.startswith(_PART_NS):
                part[child.tag.removeprefix(_PART_NS)] = (child.text or "").strip()
        for event in desc.iterfind(f"{_XMP_MM}History/{_RDF}Seq/{_RDF}li"):
            # Programs outside the chain write history too; only its steps say "derived" and
            # the PDF they were made from.
            if (_event(event, "action") == "derived") and (tool := _event(event, "softwareAgent")):
                tools.append(tool)
    try:
        pages = int(values["originPageCount"])
        origin = values["originSha256"]
    except (KeyError, ValueError):
        return None
    if (
        not _SHA256.fullmatch(origin)
        or pages < 1
        or fingerprints != pages
        or not values.get("fingerprintAlgo")
    ):
        return None
    return Mark(values.get("sourceSha256", ""), origin, pages, tuple(tools), _part(part))


def _part(values: dict[str, str]) -> Part | None:
    try:
        part = Part(
            values["cutSha256"],
            int(values["cutPageCount"]),
            int(values["partNumber"]),
            int(values["partCount"]),
            values["cutPages"],
        )
    except (KeyError, ValueError):
        return None
    valid = (
        _SHA256.fullmatch(part.cut)
        and 1 <= part.cut_pages <= _MAX_PAGES
        and 1 <= part.number <= part.count
        and _PAGES.fullmatch(part.pages)
    )
    return part if valid else None


def _event(event: ET.Element, name: str) -> str:
    return (event.get(f"{_ST_EVT}{name}") or event.findtext(f"{_ST_EVT}{name}") or "").strip()


def read_pdf_id(doc: pymupdf.Document) -> str | None:
    """The first part of the ``/ID``, in lowercase hexadecimal, as the work files store it."""
    try:
        kind, value = doc.xref_get_key(-1, "ID")
        if kind == "xref":
            value = doc.xref_object(int(value.split()[0]), compressed=True)
    except Exception:  # MuPDF's own errors have no common public class
        return None
    if found := re.match(r"\[\s*<([0-9A-Fa-f\s]+)>", value):
        return "".join(found[1].split()).lower()
    return _literal_id(value)


def _literal_id(value: str) -> str | None:
    """The same for an ``/ID`` written as text: ``[(...)(...)]``."""
    found = re.match(r"\[\s*\(((?:[^\\()]|\\.)*)\)", value, re.DOTALL)
    if not found or not found[1]:
        return None
    plain = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f"}

    def char(m: re.Match[str]) -> str:
        code = m[1]
        return chr(int(code, 8) & 0xFF) if code[0] in "01234567" else plain.get(code, code)

    text = re.sub(r"\\([0-7]{1,3}|.)", char, found[1], flags=re.DOTALL)
    try:
        return text.encode("latin-1").hex()
    except UnicodeEncodeError:
        return None


def parse_work_file(text: str) -> WorkFile | None:
    """What the JSON of another tool says, or None if it is not one of theirs."""
    try:
        source: Any = json.loads(text)["source"]
        sha, origin = source["sha256"], source["origin_sha256"]
        told = source.get("origin")
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return None
    if not all(isinstance(h, str) and _SHA256.fullmatch(h) for h in (sha, origin)):
        return None
    if not isinstance(told, dict):
        return WorkFile(sha, origin)
    name, size, pdf_id = told.get("filename"), told.get("size_bytes"), told.get("pdf_id")
    return WorkFile(
        sha,
        origin,
        name if isinstance(name, str) and name else None,
        size if type(size) is int and size > 0 else None,
        pdf_id if isinstance(pdf_id, str) and pdf_id else None,
    )
