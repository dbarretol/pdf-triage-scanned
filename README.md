# pdf-triage-scanned

**Find out which of your PDFs are scanned images and which have real, searchable text — across
thousands of files, in minutes.**

You have a folder with hundreds or thousands of PDFs: books, papers, exams, archives. Some let you
search and copy text; others are just pictures of pages, and you only notice when a search finds
nothing. `pdftriage` is a command-line tool that tells them apart, so you know exactly which files
still need OCR.

![Output of "pdftriage report": files and pages per class, and the list of scanned files](docs/images/report.svg)

## What it does

It puts every PDF in one of five classes:

| Class | Meaning | What to do with it |
|---|---|---|
| `[TXT]` | Native text: the text is embedded and searchable | Nothing |
| `[OCR]` | Scanned, but with an OCR text layer: searchable | Nothing (or re-OCR if the text is poor) |
| `[SCN]` | Scanned, no text layer: just pictures of pages | Run it through an OCR tool |
| `[MIX]` | A mix of text pages and scanned pages | Check it: part of it needs OCR |
| `[ERR]` | Corrupt, encrypted or unreadable | Repair it or find another copy |

And it helps you put the collection in order:

| I want to… | Use |
|---|---|
| know which files need OCR | [`analyze`](#analyze), then [`report`](#report) |
| see the class in the file name: `[SCN] Physics 1960.pdf` | [`tag`](#tag-and-untag) |
| see the number of pages in the file name: `Physics 1960 [350p].pdf` | [`tag --pages-only`](#tag-and-untag) |
| sort PDFs into folders by number of pages | [`by-pages`](#by-pages) |
| find the original of a PDF, or the copies made from it | [`trace`](#trace) |

- **Fast:** it reads how each page is built instead of rendering it, and analyzes several files at
  once, one per CPU core.
- **Safe:** analyzing never changes a file. Commands that rename or move files show a preview
  first, never overwrite anything, and can be undone.
- **Resumable:** results are kept in a database. Interrupt a run and start it again: it only
  analyzes what is new or changed.
- **Private:** everything runs on your computer. No file is uploaded.

> [!NOTE]
> The latest release is [1.0.0](https://github.com/dbarretol/pdf-triage-scanned/releases/tag/v1.0.0).
> This page describes the latest code, which is what the install command below gives you. Not in
> 1.0.0: `by-pages`, `trace`, `tag --pages`, `--pages-only` and `--include-linked`.
>
> It works on Windows. Linux and macOS should work, but are not tested.

## Contents

- [What it does](#what-it-does)
- [Install](#install)
- [Quick start](#quick-start)
- [Commands](#commands): [analyze](#analyze) · [report](#report) · [tag and untag](#tag-and-untag) · [by-pages](#by-pages) · [trace](#trace) · [prune](#prune) · [config](#config)
- [Where files are kept](#where-files-are-kept)
- [How a PDF is classified](#how-a-pdf-is-classified)
- [Limitations](#limitations)
- [Development](#development)

## Install

Requires [uv](https://docs.astral.sh/uv/getting-started/installation/).

```
uv tool install git+https://github.com/dbarretol/pdf-triage-scanned
```

This adds the `pdftriage` command to your PATH. Nothing else is needed: no OCR engine and no system
libraries. Check it with `pdftriage --version`; if the command is not found, run
`uv tool update-shell` once and open a new terminal.

<details>
<summary>Python from the Microsoft Store, a specific version, updating, uninstalling</summary>

If you have Python from the Microsoft Store, add `--managed-python` to the install command:
Windows hides what that Python saves in `AppData`, and uninstalling it would delete the results
database.

To install a specific [release](https://github.com/dbarretol/pdf-triage-scanned/releases)
instead of the latest code, add its tag:

```
uv tool install git+https://github.com/dbarretol/pdf-triage-scanned@v1.0.0
```

To update later: `uv tool upgrade pdf-triage-scanned`. To move from a pinned release to a newer
one, run the install command again with the new tag and `--force`.

To uninstall: `uv tool uninstall pdf-triage-scanned`. The database and the settings stay; see
[where they are](#where-files-are-kept).

</details>

## Quick start

Analyze once; then look at the results and, if you like, write them into the file names.

```mermaid
flowchart LR
    folder[("Folder of PDFs")] -->|"1 analyze"| db[("Results database")]
    db -->|"2 report"| summary["Summary table<br/>CSV file"]
    db -->|"3 tag --apply"| renamed["Renamed files<br/>[SCN] title.pdf"]
    renamed -->|"untag --undo"| folder
    renamed -.->|"every rename logged"| log["renames.jsonl"]
```

**1. Analyze** a folder (with its subfolders). This reads the PDFs and stores a result for each
one; it never modifies them.

```
pdftriage analyze D:\Books
```

**2. Look at the results.** `report` only reads the database, so it is instant.

```
pdftriage report D:\Books -l SCN
```

The picture at the top of this page is its output: files and pages per class, and the files of the
class asked for with `-l`. Add `--csv books.csv` to open the whole list in Excel.

**3. Optionally, tag the file names.** Without `--apply` it only shows what it would do.

```
pdftriage tag D:\Books            # preview
pdftriage tag D:\Books --apply    # rename: scanned.pdf -> [SCN] scanned.pdf
pdftriage untag --undo --apply    # changed your mind? put the old names back
```

Every command has `--help`.

## Commands

| Command | What it does | Changes files? |
|---|---|---|
| `analyze <folder>` | Classifies the PDFs and stores the results | No |
| `report <folder>` | Summary per class; file lists; CSV export | No |
| `tag <folder>` | Writes the class into file names | Only with `--apply` |
| `untag <folder>` / `untag --undo` | Removes tags, or reverts the last renames | Only with `--apply` |
| `by-pages <folder>` / `by-pages --undo` | Moves PDFs to subfolders by number of pages, or puts them back | Only with `--apply` |
| `trace <pdf> [folder]...` | Finds the original of a PDF, and the parts and copies made from it | No |
| `prune [folder]` | Forgets the results of files that were deleted or moved | No (only the database) |
| `config show` / `set` / `unset` | Shows or changes the settings | No (only the settings file) |

`analyze`, `report` and `tag` take a folder (subfolders included; `--no-recursive` for that
folder only) or a single PDF file.

### analyze

```
pdftriage analyze D:\Books                 # every PDF in the folder and its subfolders
pdftriage analyze D:\Books --no-recursive  # this folder only
pdftriage analyze book.pdf --pages         # one file, with one row per page
pdftriage analyze D:\Books --full          # detailed check of every page (slower)
```

- **Only new work is done.** A file is analyzed again only if its path, size or modification
  date changed, or if the classification rules or [thresholds](#thresholds) changed since.
  An interrupted run continues where it stopped.
- **Re-checking on purpose:** `--force` analyzes everything again; `--retry-errors` only the
  `[ERR]` files.
- **Speed:** one process per CPU core; `-j 4` uses four.
- **A bad PDF never stops the run.** A file that takes longer than `--timeout` seconds
  (default 300) or crashes the PDF library is marked `[ERR]`, and the run goes on.
- **Windows:**
  - Paths longer than 260 characters work.
  - Files locked by another program are skipped and retried on the next run.
  - OneDrive online-only files are skipped so they are not downloaded. `--include-cloud`
    analyzes them too.

### report

```
pdftriage report D:\Books                       # files and pages per class
pdftriage report D:\Books -l SCN -l MIX         # also list the files of these classes
pdftriage report D:\Books --csv books.csv       # one line per file
pdftriage report D:\Books --csv books.csv --delimiter ";"   # for Excel in Spanish
```

`report` never opens a PDF: it lists the folder as it is today and reads the stored results.

- **Counted apart:** files that are not analyzed yet, changed since, or analyzed with other
  rules or thresholds; run `analyze` to update them. Online-only files are counted apart too.
- **The CSV** is UTF-8 with BOM. It has one line per file with these columns:
  - path, status and class;
  - page counts by kind, and `scanned_pct` / `ocr_pct` (share of non-empty pages);
  - producer, creator and scan software hint (from the PDF metadata);
  - error and analysis date.
- **`--delimiter ";"`** also writes decimals with a comma, as Excel in Spanish expects.

### tag and untag

```
pdftriage tag D:\Books                     # preview: lists the renames, changes nothing
pdftriage tag D:\Books --apply             # [SCN] Physics 1960.pdf
pdftriage tag D:\Books --position suffix   # Physics 1960 [SCN].pdf
pdftriage tag D:\Books --detail            # mixed files show their share of image pages: [MIX40]
pdftriage tag D:\Books --pages             # add the page count: [SCN] Physics 1960 [350p].pdf
pdftriage tag D:\Books --pages-only        # only the page count: Physics 1960 [350p].pdf
pdftriage untag D:\Books --apply           # remove the tags, page count included
pdftriage untag --undo --apply             # revert the last tag or untag run (repeat to go back)
```

![Preview of "pdftriage tag": each file and its new name](docs/images/tag.svg)

- **Tagging needs current results.** Only files with an up-to-date result are tagged, so run
  `analyze` first, and again after changing files.
- **Running `tag` again is safe.** It replaces the tag and never adds a second one. Switching
  between prefix and suffix moves the tag.
- **Page count (`--pages`, `--pages-only`):**
  - It always goes at the end of the name, whatever the `--position` of the class.
  - Once a name has it, every later `tag` keeps it and brings it up to date, even without
    `--pages`.
  - It comes from the stored results, so no PDF is opened again. Files whose pages could not be
    counted get none.
  - `--pages-only` writes just the count. A class tag already in the name stays as it is, and
    none is added.
- **Files of other tools:** a PDF with copies or work files beside it, such as `book_clean.pdf`,
  `book_untypeset.json` or `book_nofigs.pdf`, is left as it is, and so are those copies. Tools
  that pair files by name would no longer know that they go together. Once the work is finished,
  `--include-linked` renames them too.
- **A rename never overwrites a file.** These are skipped and listed:
  - another file already has the new name;
  - the name would pass 255 characters, or the path 259 (the limit of Explorer and many
    programs);
  - the file is locked by another program.
- **Undo:**
  - Every rename is written to `renames.jsonl`, next to the database.
  - `untag --undo` reverts the last run; repeat it to go further back.
  - If a file is locked when you undo, run `untag --undo --apply` again: it retries those
    files before going back to an earlier run.
  - Files you moved or renamed by hand since are skipped.
  - The log is shared with [by-pages](#by-pages), so `untag --undo` also puts back its moves.
- **Results follow the files:** after a rename there is no need to analyze again.
- **`untag <folder>`** removes any tag in the file names, whoever added it.

### by-pages

```
pdftriage by-pages D:\Books                          # preview: lists the moves, changes nothing
pdftriage by-pages D:\Books --apply                  # short.pdf -> 0001_a_0005_paginas\short.pdf
pdftriage by-pages D:\Books --ranges 1-50,51-200,201+  # your own ranges
pdftriage by-pages D:\Books --auto --groups 4        # 4 ranges with about as many files each
pdftriage by-pages --undo --apply                    # put the files of the last run back
```

Moves the PDFs of a folder to subfolders by their number of pages. It works on its own: there is
no need to run `analyze` first.

![Preview of "pdftriage by-pages": the subfolders and the files that would go in each](docs/images/by-pages.svg)

```mermaid
flowchart LR
    stored["Stored page count<br/>(file not changed)"] --> range{"Which range?"}
    counted["Counted now<br/>(any other PDF)"] --> range
    range -->|"3 pages"| a["0001_a_0005_paginas"]
    range -->|"35 pages"| b["0031_a_0040_paginas"]
    range -->|"160 pages"| c["0151_o_mas_paginas"]
```

- **Page counts:** one already in the database is used if the file has not changed since. Any
  other PDF is opened to count its pages.
- **Only that folder:** PDFs in its subfolders are not touched, so it can be run again when new
  files arrive.
- **Default ranges:** 1-5, 6-10, 11-15, 16-20, 21-30, 31-40, 41-50, 51-100, 101-150 and 151 or
  more. The subfolders have Spanish names, with zeros so that they sort in
  order everywhere: `0001_a_0005_paginas`, `0151_o_mas_paginas`.
- **Left in place and listed:**
  - files whose name is already taken in the subfolder: nothing is overwritten;
  - files that cannot be read or need a password;
  - files whose pages are in none of your `--ranges`;
  - PDFs with files of other tools beside them, as in [tag](#tag-and-untag), unless you add
    `--include-linked`.
- **Undo** also removes the subfolders that end up empty. If you renamed files with `tag` or
  `untag` after the move, undo that first.

### trace

```
pdftriage trace D:\Books\algebra.pdf                     # what was made from it, in D:\Books
pdftriage trace D:\Books\unit3\algebra_03.pdf D:\Books   # where its original is
pdftriage trace D:\Books\copy.pdf D:\Books --content     # also compare text and images
```

Finds the relatives of a PDF wherever they are now, whatever their names. It works both ways:
from the original to its parts and copies, or from any of them to the original. No need to run
`analyze` first, and no file is changed.

```mermaid
flowchart LR
    original["Original<br/>algebra.pdf"] <-->|"cleaned"| clean["Copy, with a mark<br/>that names its original"]
    original <-->|"split"| p1["Part 1, with its mark"]
    original <-->|"split"| p2["Part 2, with its mark"]
    original <-.->|"clue: same /ID or content"| lost["Copy that lost its mark"]
```

- **Exact matches:** some tools write into each PDF they make the SHA-256 of its original (XMP
  namespace `urn:pdf-provenance:1.0/`). The original must be the same file, byte by byte. If it
  is not found, its old name is shown when a work file of those tools (`book_clean.json`...)
  tells it.
- **Parts:** when a PDF was split by one of those tools, each part shows its number and pages, and
  the pages that are in none of the parts found are listed.
- **Clues, not proof** are listed apart: PDFs with the same internal identifier (`/ID`), which
  most programs keep, for copies that lost their mark.
- **`--content`** adds as clues the PDFs with much of their text or images in common. It reads
  every page, so it takes minutes on large folders. Scans have no text to compare, and images
  that were cropped or saved again no longer match.
- Without a folder, it searches the one the PDF is in, with its subfolders.

### prune

Results of deleted or moved files stay in the database until you run `pdftriage prune [folder]`.
It only lists them; `--apply` deletes them. Results on a drive or network share that is not
connected right now are always kept. The folder you give may be one that no longer exists.

### config

Settings are optional. Without a settings file, every default applies.

```
pdftriage config show                              # every setting, its value and where it comes from
pdftriage config set db_path D:\data\pdftriage.db  # keep the database somewhere else
pdftriage config set min_page_text 250             # change a threshold
pdftriage config unset min_page_text               # back to the default
```

The settings file is plain [TOML](https://toml.io); you can also edit it by hand:

```toml
db_path = "D:/data/pdftriage.db"   # a relative path is relative to this file

[thresholds]
min_page_text = 250
```

- **Mistakes are caught.** An unknown name or a value out of range stops every command with a
  message that says what to fix.
- **Comments are lost on `config set`.** It rewrites the file, so comments in it are not kept.

#### Thresholds

These tune the rules described in [How a PDF is classified](#how-a-pdf-is-classified). The
defaults were calibrated on real collections, so most people never need to change them.
Shares go from 0 to 1 (`0.5`; `config set` also accepts `0,5`).

| Threshold | Default | Meaning |
|---|---|---|
| `scan_min_dpi` | 60 | An image is page-sized if it has at least `large_image_share` of the pixels the page would have at this resolution (level 0). |
| `large_image_share` | 0.5 | See `scan_min_dpi`. |
| `scan_coverage` | 0.85 | Share of the page an image must cover to be a page scan. |
| `image_only_coverage` | 0.5 | With no text, a page at least this covered counts as scanned. |
| `min_text_chars` | 50 | Characters a page needs to have any text at all. |
| `min_page_text` | 200 | Visible characters over a page scan needed to count the page as native text. A stamp or footer has fewer. |
| `control_sample` | 10 | Text pages re-checked in detail per file; 0 turns the check off. |
| `pure_class` | 0.95 | Share of non-empty pages of one kind for a pure class; otherwise `[MIX]`. Must be above 0.5. |
| `ocr_share` | 0.5 | Among image pages, the share with a text layer needed for `[OCR]` instead of `[SCN]`. |

Changing a threshold loses nothing. Results made with other thresholds count as outdated in
`report` and `tag`, and the next `analyze` redoes only those files.

## Where files are kept

`pdftriage` never writes anything next to your PDFs: it only makes the renames and moves you ask
for. The path of the database is printed at the start of every command that uses it; `config show`
lists all three.

| What | Windows default | Change it with |
|---|---|---|
| Results database | `%LOCALAPPDATA%\pdftriage\pdftriage.db` | `--db <file>` > `PDFTRIAGE_DB` > `db_path` in the settings |
| Rename log | `renames.jsonl`, next to the database | follows the database |
| Settings | `%APPDATA%\pdftriage\config.toml` | `PDFTRIAGE_CONFIG` |

When several are given, the leftmost wins: `--db`, then the `PDFTRIAGE_DB` environment
variable, then `db_path`. On Linux the defaults are `~/.local/share/pdftriage/` and
`~/.config/pdftriage/`.

The database only holds results that can be computed again. If a newer `pdftriage` needs a
different format, it recreates the database (with a warning) and files are analyzed again. The
rename log is a separate file, so `untag --undo` keeps working.

## How a PDF is classified

No page is rendered and no OCR is done. The tool reads how each page is built: which fonts and
images it uses, how much of the page the images cover, and whether its text is visible or
invisible. An OCR layer is usually invisible text placed over a page scan.

```mermaid
flowchart TD
    start["Every page<br/><b>Level 0</b>: font and image lists only"] --> verdict{"Level 0 verdict"}
    verdict -->|"fonts, no page-sized image"| text0["Probably text"]
    verdict -->|"page-sized image or doubtful"| level1
    text0 --> sample{"<b>Control sample</b><br/>~10 of these pages<br/>checked at level 1"}
    sample -->|"all text"| keep["Kept as text"]
    sample -->|"a scan or OCR found"| escalate["<b>Escalation</b><br/>every page goes to level 1"]
    escalate --> level1["<b>Level 1</b><br/>image coverage and<br/>visible / invisible text"]
    level1 --> kind["Page kind:<br/>text · ocr · scanned · empty"]
    keep --> kind
    kind --> doc{"<b>Document</b><br/>share of non-empty pages"}
    doc -->|"≥ 95 % text"| TXT["[TXT]"]
    doc -->|"≥ 95 % image, half or more with a text layer"| OCR["[OCR]"]
    doc -->|"≥ 95 % image, fewer with one"| SCN["[SCN]"]
    doc -->|"anything else"| MIX["[MIX]"]
```

1. **Level 0, every page.** This step reads only the page's font list and image list, so it is
   very fast. A page with fonts and no page-sized image is probably text. Any other page goes
   on to level 1.
2. **Control sample.** About 10 "probably text" pages are spread through the file and checked
   at level 1. If any of them turns out to be a scan (with or without OCR), level 0 is not
   reliable for this file, and every page is checked (escalation). `--full` always checks every page.
3. **Level 1** measures how much of the page images really cover and how many characters are
   visible or invisible. It then decides the page kind:

   | The page has… | Page kind |
   |---|---|
   | (almost) no text, and images cover at least half of it | scanned |
   | (almost) no text and few images (blank, or vector drawings only) | empty: not counted |
   | a page scan with as much invisible text as visible, or more | ocr |
   | a page scan with a page's worth (200+ characters) of visible text | text |
   | a page scan with only a little visible text (a stamp, footer or page number) | scanned |
   | no page scan, and mostly invisible text | ocr |
   | no page scan, and visible text | text |

4. **Document class.** Empty pages are ignored. If at least 95 % of the remaining pages are
   text, the file is `[TXT]`. If at least 95 % are image pages (scanned or ocr), it is `[OCR]`
   when at least half of them have a text layer, otherwise `[SCN]`. Half, not all, because OCR
   tools leave covers, blank pages and pictures without text. Anything else is `[MIX]`. A file that
   cannot be opened, needs a password or has no content is `[ERR]`.

These cases are handled so that they are not mistaken for scans:

- **Repeated images:** an image drawn on three or more pages is decoration (a background, frame,
  logo or blank filler), so it does not count as coverage. A real scan never repeats an image.
- **Text under the image:** some OCR tools draw the text under an opaque page scan instead of
  making it invisible. Text hidden by the image counts as an OCR layer.
- **Watermarks:** translucent images hide nothing.

## Limitations

- **No OCR.** It tells you which files need OCR; a tool such as
  [OCRmyPDF](https://github.com/ocrmypdf/OCRmyPDF) does the OCR itself.
- **No judgement of OCR quality.** An `[OCR]` file has a text layer, but that text may be poor.
- **Stamped scans with wide margins:** a scan without OCR that covers less than 85 % of the page and
  has a visible stamp or footer can come out as `[TXT]`.
- **Password-protected PDFs** cannot be read and come out as `[ERR]`.
- **Files must end in `.pdf`** (any letter case) to be found.

## Development

```
uv sync
uv run pdftriage --help
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run pyright
uv run python -m tests.screenshots   # redo the pictures of this page
```

The tests make their own PDFs, so no sample files are needed. Found a PDF in the wrong class, or have
an idea? [Open an issue](https://github.com/dbarretol/pdf-triage-scanned/issues).

## License

[AGPL-3.0-or-later](LICENSE). This project depends on [PyMuPDF](https://github.com/pymupdf/PyMuPDF), which is AGPL-licensed.
