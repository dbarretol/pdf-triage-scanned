# pdf-triage-scanned

Command-line tool that batch-classifies PDF files by how their content is stored:

| Tag | Meaning |
|---|---|
| `[TXT]` | Native text (embedded, searchable) |
| `[OCR]` | Scanned, with an OCR text layer |
| `[SCN]` | Scanned, no text layer (needs OCR) |
| `[MIX]` | Mix of text and scanned pages |
| `[ERR]` | Corrupt, encrypted or unreadable |

Designed for large collections (thousands of PDFs): it inspects page resources instead of rendering pages, runs in parallel, and caches results so later runs only process new or changed files.

> **Status:** early development. Not usable yet.

## Install

Requires [uv](https://docs.astral.sh/uv/).

```
uv tool install git+https://github.com/dbarretol/pdf-triage-scanned
```

## Usage

```
pdftriage analyze <folder>   # classify PDFs (never modifies files)
pdftriage report  <folder>   # summary / CSV export
pdftriage tag     <folder>   # preview renames; add --apply to rename
pdftriage untag   <folder>   # remove tags
```

Currently only `analyze <file.pdf>` works, on a single file:

```
pdftriage analyze book.pdf            # class and page counts
pdftriage analyze book.pdf --pages    # plus one row per page
pdftriage analyze book.pdf --full     # detailed check of every page (slower)
```

### How it decides

1. **Level 0** – every page: reads only the page's font and image lists.
2. **Level 1** – pages that look scanned or doubtful, plus a control sample of ~10 "text" pages: measures real image coverage and visible / invisible (OCR) text.
3. **Escalation** – if the control sample contradicts level 0, every page gets level 1.
4. **Document class** – ≥ 95 % of non-empty pages of one kind gives a pure class; otherwise `[MIX]`.

## Development

```
uv sync
uv run pdftriage --help
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run pyright
```

## License

[AGPL-3.0-or-later](LICENSE). This project depends on [PyMuPDF](https://github.com/pymupdf/PyMuPDF), which is AGPL-licensed.
