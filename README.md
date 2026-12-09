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

> **Status:** 1.0. Classifying, reporting, tagging and settings work on Windows; Linux and macOS should work but are not tested.

## Install

Requires [uv](https://docs.astral.sh/uv/).

```
uv tool install git+https://github.com/dbarretol/pdf-triage-scanned
uv tool upgrade pdf-triage-scanned     # later, to update
```

This puts the `pdftriage` command on your PATH (run `uv tool update-shell` once if it is not
found). Nothing else is needed: no OCR engine, no system libraries.

## Usage

```
pdftriage analyze <folder>   # classify PDFs (never modifies files)
pdftriage report  <folder>   # summary / CSV export
pdftriage prune              # forget results of deleted or moved files
pdftriage tag     <folder>   # preview renames; add --apply to rename
pdftriage untag   <folder>   # remove tags; --undo reverts the last renames
pdftriage config  show       # settings in effect; config set / unset change them
```

Every command has `--help`.

```
pdftriage analyze D:\Books                 # every PDF in the folder and its subfolders
pdftriage analyze D:\Books --no-recursive  # this folder only
pdftriage analyze book.pdf --pages         # one file, with one row per page
pdftriage analyze D:\Books --full          # detailed check of every page (slower)
```

Results are stored in a database, so only new or changed files (same path, size and
modification time) are analyzed again: an interrupted run continues where it stopped.

- **Database:** `--db <file>`, else the `PDFTRIAGE_DB` environment variable, else `db_path` in
  the [settings file](#settings), else `%LOCALAPPDATA%\pdftriage\pdftriage.db` (the path is
  shown at the start of every run).
- **Speed and safety:** one process per CPU core (`-j` to change). A file that takes longer than
  `--timeout` seconds (default 300) or crashes the PDF library is marked `[ERR]` and the run goes on.
- **Re-checking:** `--force` analyzes everything again; `--retry-errors` only the `[ERR]` files.
  Results made by an older version of the rules or other thresholds are redone automatically.
  A database made by an older pdftriage is recreated (with a warning): it only holds results.
- **Windows:** long paths (over 260 characters) work. Files locked by another program are
  skipped and retried on the next run. OneDrive online-only files are skipped so they are not
  downloaded; `--include-cloud` analyzes them too.

### Report

```
pdftriage report D:\Books                       # files and pages per class
pdftriage report D:\Books -l SCN -l MIX         # also list the files of these classes
pdftriage report D:\Books --csv books.csv       # one line per file
pdftriage report D:\Books --csv books.csv --delimiter ";"   # for Excel in Spanish
```

`report` never opens a PDF: it lists the folder as it is today and reads the database.
Files not analyzed yet, or changed since, are counted apart (run `analyze` to update them).
Online-only files are counted separately: `analyze` skips them unless you add `--include-cloud`.
The CSV is UTF-8 with BOM and has, per file: path, status, class, page counts by kind,
`scanned_pct` / `ocr_pct` (share of non-empty pages), producer, creator, scan software hint,
error and analysis date. With `--delimiter ";"` decimals use a comma.

### Prune

Results of deleted or moved files stay in the database until you run
`pdftriage prune [folder]`. It only shows them; `--apply` deletes them. Results on a drive or
network share that is not connected right now are always kept.

### Tag

```
pdftriage tag D:\Books                     # preview: lists the renames, changes nothing
pdftriage tag D:\Books --apply             # [SCN] Physics 1960.pdf
pdftriage tag D:\Books --position suffix   # Physics 1960 [SCN].pdf
pdftriage tag D:\Books --detail            # mixed files show their share of image pages: [MIX40]
pdftriage untag D:\Books --apply           # remove the tags
pdftriage untag --undo --apply             # revert the last tag or untag run (repeat to go back)
```

- Only files with a current result are tagged: run `analyze` first (and again after changing
  files). Running `tag` again replaces the tag, it never adds a second one; switching between
  prefix and suffix moves it.
- A rename never overwrites a file. It is skipped and reported when another file already has the
  new name, when the name would pass 255 characters, or when the path would pass 259 characters
  (the limit of Explorer and many programs). Locked files are reported too.
- Every rename is written to `renames.jsonl`, next to the database, so `untag --undo` can revert
  it. Results in the database follow the renamed files: no need to analyze again.
- If `untag --undo` cannot rename a file (locked by another program), run it again: it retries
  those files before going back to an earlier run. Files moved or renamed by hand since are
  skipped for good.
- `untag <folder>` removes any tag in the file names, whoever added it.
- If `untag --undo` cannot rename a file (locked by another program), run it again: it retries
  those files before going back to an earlier run. Files moved or renamed by hand since are
  skipped for good.

### Settings

Optional, in `%APPDATA%\pdftriage\config.toml` (`~/.config/pdftriage/config.toml` on Linux;
the `PDFTRIAGE_CONFIG` environment variable points elsewhere). Without the file every default
applies.

```
pdftriage config show                          # every setting, its value and where it comes from
pdftriage config set db_path D:\data\pdftriage.db
pdftriage config set min_page_text 250
pdftriage config unset min_page_text           # back to the default
```

```toml
db_path = "D:/data/pdftriage.db"   # a relative path is relative to this file

[thresholds]
min_page_text = 250
```

| Threshold | Default | Meaning |
|---|---|---|
| `scan_min_dpi` | 60 | An image is page-sized if it has at least `large_image_share` of the pixels the page would have at this resolution (level 0). |
| `large_image_share` | 0.5 | See `scan_min_dpi`. |
| `scan_coverage` | 0.85 | Share of the page covered by images for a page to count as scanned (or OCR, with a text layer). |
| `image_only_coverage` | 0.5 | With no text, a page this covered counts as scanned. |
| `min_text_chars` | 50 | Characters a page needs to have text. |
| `min_page_text` | 200 | Visible characters over a page-sized image needed to count the page as native text (a stamp or footer has fewer). |
| `control_sample` | 10 | Text pages re-checked in detail; a contradiction re-checks every page. |
| `pure_class` | 0.95 | Share of non-empty pages of one kind for a pure class; otherwise `[MIX]`. Above 0.5. |
| `ocr_share` | 0.5 | Among image pages, share with a text layer for `[OCR]` instead of `[SCN]`. |

Shares go from 0 to 1 (`0.5`; `config set` also takes `0,5`). Unknown names and values out of
range are errors, so a typo never goes unnoticed. Changing a threshold does not lose anything:
results made with other thresholds count as outdated in `report` and `tag`, and the next
`analyze` redoes those files. `config set` rewrites the file, so comments in it are not kept.

### How it decides

1. **Level 0** – every page: reads only the page's font and image lists.
2. **Level 1** – pages that look scanned or doubtful, plus a control sample of ~10 "text" pages: measures real image coverage and visible / invisible (OCR) text. A page covered by an image needs a page's worth of visible text (200 characters) to count as text: a stamp, footer or page number over a scan does not make it searchable. An image drawn on three or more pages (a background, frame, logo or blank filler) is decoration, never a scan, so it does not count as coverage. Text drawn *under* an opaque page-sized image is hidden by it, so it counts as an OCR layer (some OCR tools put it there instead of using invisible text). A translucent image (a watermark) or a repeated one hides nothing.
3. **Escalation** – if the control sample contradicts level 0, every page gets level 1.
4. **Document class** – ≥ 95 % of non-empty pages of one kind gives a pure class; otherwise `[MIX]`. A scanned document is `[OCR]` when most of its image pages have a text layer: covers, blank and picture pages never get one.

## Development

```
uv sync
uv run pdftriage --help
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run pyright
```

## License

[AGPL-3.0-or-later](LICENSE). This project depends on [PyMuPDF](https://github.com/pymupdf/PyMuPDF), which is AGPL-licensed.
