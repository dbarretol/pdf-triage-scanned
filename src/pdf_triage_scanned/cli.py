"""Command-line interface."""

import contextlib
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    ProgressColumn,
    Task,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
)
from rich.table import Table
from rich.text import Text

from pdf_triage_scanned import __version__
from pdf_triage_scanned.batch import DEFAULT_TIMEOUT, Outcome, run_batch
from pdf_triage_scanned.by_pages import (
    DEFAULT_GROUPS,
    DEFAULT_RANGES,
    MovePlan,
    RangeError,
    parse_ranges,
    plan_moves,
)
from pdf_triage_scanned.cache import Cache, CacheError
from pdf_triage_scanned.classify import classifier_id
from pdf_triage_scanned.config import (
    CONFIG_ENV_VAR,
    DB_KEY,
    THRESHOLD_RULES,
    ConfigError,
    ConfigFileError,
    Settings,
    load_settings,
    normalize_key,
    parse_value,
    resolve_config_path,
    set_value,
    unset_value,
)
from pdf_triage_scanned.discover import Discovery, discover
from pdf_triage_scanned.models import DocClass, DocumentResult, PageKind, Thresholds
from pdf_triage_scanned.paths import DB_ENV_VAR, default_db_path, existing_path, resolve_db_path
from pdf_triage_scanned.report import Status, build_report, pct, plan_prune, write_csv
from pdf_triage_scanned.tagging import (
    MAX_NAME_CHARS,
    MAX_PATH_CHARS,
    Command,
    Position,
    Rename,
    RenameLog,
    RenamePlan,
    apply_plan,
    log_path,
    plan_tag,
    plan_undo,
    plan_untag,
)
from pdf_triage_scanned.trace import Seen, Trace, TraceError, add_content_clues, trace

app = typer.Typer(
    name="pdftriage",
    help="Classify PDFs as native text, scanned, scanned with OCR, or mixed.",
    no_args_is_help=True,
    add_completion=False,
)
config_app = typer.Typer(help="Show or change settings.", no_args_is_help=True)
app.add_typer(config_app, name="config")

out = Console(soft_wrap=True)  # never break long paths across lines
err = Console(stderr=True, soft_wrap=True)

_MAX_LISTED = 20  # files listed per problem kind in the summary
_COMMIT_SECONDS = 2.0  # save progress to the database at least this often


def _existing(path: Path | None) -> Path | None:
    """The path given, whichever way its accents are stored on disk. It must exist."""
    if path is None:
        return None
    found = existing_path(path)
    if not found.exists():
        raise typer.BadParameter(f"Path '{path}' does not exist.")
    return found


FolderArg = Annotated[
    Path, typer.Argument(callback=_existing, help="Folder (or PDF file) to process.")
]


# rich.markup.escape is not enough for Windows paths: Rich reads any backslash before "[" as an
# escape and drops it, so a tagged file C:\books\[SCN] a.pdf would print as C:\books[SCN] a.pdf.
# Backslashes before a "[" that would start a style tag are doubled plus one (as Rich's escape
# does); before any other "[" they get one more.
_BRACKET = re.compile(r"(\\*)(\[(?:[a-z#/@][^[]*?\])?)")


def _esc_bracket(match: re.Match[str]) -> str:
    slashes, bracket = match.groups()
    if len(bracket) > 1:
        return f"{slashes}{slashes}\\{bracket}"
    return f"{slashes}\\{bracket}" if slashes else bracket


def _esc(text: str) -> str:
    """Text to print verbatim inside markup."""
    text = _BRACKET.sub(_esc_bracket, text)
    # A final backslash would escape the closing tag that usually follows ("...{_esc(x)}[/]").
    if text.endswith("\\") and not text.endswith("\\\\"):
        text += "\\"
    return text


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"pdftriage {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version", callback=_version_callback, is_eager=True, help="Show version and exit."
        ),
    ] = False,
) -> None:
    """Classify PDFs as native text, scanned, scanned with OCR, or mixed."""


_CLASS_STYLE = {
    DocClass.TXT: "green",
    DocClass.OCR: "cyan",
    DocClass.SCN: "magenta",
    DocClass.MIX: "yellow",
    DocClass.ERR: "red",
}


def _print_result(result: DocumentResult, show_pages: bool) -> None:
    style = _CLASS_STYLE[result.doc_class]
    out.print(f"[bold {style}]\\[{result.doc_class}][/] {_esc(str(result.path))}")
    if result.error:
        out.print(f"  error: {_esc(result.error)}")
        return

    analyzed = sum(1 for p in result.pages if p.analyzed)
    mode = "full" if result.full else "escalated" if result.escalated else "sampled"
    out.print(
        f"  pages: {result.page_count}  "
        f"text: {result.count(PageKind.TEXT)}  ocr: {result.count(PageKind.OCR)}  "
        f"scanned: {result.count(PageKind.SCANNED)}  empty: {result.count(PageKind.EMPTY)}"
    )
    out.print(
        f"  image pages: {result.image_ratio:.0%}  "
        f"level 1: {analyzed}/{result.page_count} pages ({mode})"
    )
    if result.producer or result.creator:
        producer, creator = _esc(result.producer or "-"), _esc(result.creator or "-")
        out.print(f"  producer: {producer}  creator: {creator}")
    if result.scan_hint:
        out.print(f"  scan software hint: {_esc(result.scan_hint)}")

    if show_pages:
        table = Table("page", "kind", "level 0", "image %", "visible", "invisible")
        for p in result.pages:
            table.add_row(
                str(p.number + 1),
                p.kind.value,
                p.level0.value,
                "-" if p.image_coverage is None else f"{p.image_coverage:.0%}",
                "-" if p.visible_chars is None else str(p.visible_chars),
                "-" if p.invisible_chars is None else str(p.invisible_chars),
            )
        out.print(table)


class _RateColumn(ProgressColumn):
    def render(self, task: Task) -> Text:
        # Average over the whole run: Rich's own speed only looks at the last 30 s, so it is
        # empty ("--") after one slow file.
        elapsed = task.finished_time if task.finished else task.elapsed
        if not elapsed or not task.completed:
            return Text("-- files/s", style="cyan")
        return Text(f"{task.completed / elapsed:.1f} files/s", style="cyan")


def _progress(disable: bool = False) -> Progress:
    # No spinner: its glyphs cannot be printed on legacy Windows consoles (cp1252).
    return Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        _RateColumn(),
        TimeElapsedColumn(),
        TextColumn("eta"),
        TimeRemainingColumn(),
        console=out,
        disable=disable,
    )


@dataclass(slots=True)
class _RunStats:
    new: dict[DocClass, int] = field(default_factory=lambda: dict.fromkeys(DocClass, 0))
    errors: list[DocumentResult] = field(default_factory=list)
    transient: list[Outcome] = field(default_factory=list)


def _print_summary(
    found: Discovery, stats: _RunStats, cached: dict[DocClass, int], elapsed: float
) -> None:
    table = Table("class", "new", "cached", "total", title="Summary")
    for cls in DocClass:
        new, old = stats.new[cls], cached[cls]
        table.add_row(f"[{_CLASS_STYLE[cls]}]{cls}[/]", str(new), str(old), str(new + old))
    total_new, total_old = sum(stats.new.values()), sum(cached.values())
    table.add_row("[bold]all[/]", str(total_new), str(total_old), str(total_new + total_old))
    out.print(table)
    out.print(f"Analyzed {_files(total_new)} in {elapsed:.1f} s.")

    if stats.errors:
        out.print(f"[red]Errors in this run ({len(stats.errors)}):[/]")
        for r in stats.errors[:_MAX_LISTED]:
            out.print(f"  {_esc(str(r.path))}: {_esc(r.error or '')}")
        if len(stats.errors) > _MAX_LISTED:
            out.print(f"  ... and {len(stats.errors) - _MAX_LISTED} more")
    if stats.transient:
        out.print(f"[yellow]Not analyzed, retried next run ({len(stats.transient)}):[/]")
        for o in stats.transient[:_MAX_LISTED]:
            out.print(f"  {_esc(o.found.path)}: {_esc(o.transient or '')}")
    if found.cloud_only:
        out.print(
            f"[yellow]Skipped {len(found.cloud_only)} online-only (cloud) files; "
            "use --include-cloud to download and analyze them.[/]"
        )
    if found.unreadable_dirs:
        out.print(f"[yellow]Could not read {len(found.unreadable_dirs)} folders:[/]")
        for d in found.unreadable_dirs[:_MAX_LISTED]:
            out.print(f"  {_esc(d)}")


def _files(n: int) -> str:
    return f"{n} file" if n == 1 else f"{n} files"


DbOption = Annotated[
    Path | None,
    typer.Option(
        "--db",
        dir_okay=False,
        help=f"Results database. Default: ${DB_ENV_VAR}, else db_path in config.toml, "
        f"else {default_db_path()}",
    ),
]
RecursiveOption = Annotated[
    bool, typer.Option("--recursive/--no-recursive", help="Include subfolders.")
]


def _load_settings() -> Settings:
    """The settings file, checked. Exits on error: a typo must not go unnoticed."""
    try:
        return load_settings()
    except ConfigError as exc:
        err.print(f"[red]Bad settings file. {_esc(str(exc))}[/]")
        if isinstance(exc, ConfigFileError):
            err.print("Fix the file in a text editor, or delete it to use the defaults.")
        else:
            err.print(
                "Fix the value in the file, or go back to the default with "
                "'pdftriage config unset <name>'."
            )
        raise typer.Exit(code=2) from exc


def _db_path(db: Path | None, settings: Settings) -> Path:
    """Effective database path, printed with where it comes from."""
    db_path, db_source = resolve_db_path(db, settings.db_path)
    out.print(f"Database: {_esc(str(db_path))} [dim]({db_source})[/]")
    return db_path


def _open_cache(db: Path | None, settings: Settings, *, create: bool = True) -> Cache:
    """Open the results database, printing where it is. Exits on error."""
    db_path = _db_path(db, settings)
    if settings.custom:
        changed = ", ".join(f"{n}={getattr(settings.thresholds, n):g}" for n in settings.custom)
        out.print(f"[dim]Thresholds from config.toml: {changed}[/]")
    if not create and not db_path.exists():
        err.print("[yellow]No results yet: run 'pdftriage analyze <folder>' first.[/]")
        raise typer.Exit(code=1)
    try:
        cache = Cache(db_path, classifier_id(settings.thresholds))
    except (CacheError, sqlite3.Error, OSError) as exc:
        err.print(f"[red]Cannot open the database: {_esc(str(exc))}[/]")
        raise typer.Exit(code=2) from exc
    if cache.recreated_from is not None:
        err.print(
            f"[yellow]The database was made by another version of pdftriage (schema "
            f"{_esc(cache.recreated_from)}) and was recreated: files will be analyzed again.[/]"
        )
    return cache


@app.command()
def analyze(
    path: FolderArg,
    full: Annotated[
        bool, typer.Option("--full", help="Run the detailed check on every page.")
    ] = False,
    pages: Annotated[
        bool, typer.Option("--pages", help="Show the result of each page (single file only).")
    ] = False,
    recursive: RecursiveOption = True,
    db: DbOption = None,
    workers: Annotated[
        int | None,
        typer.Option("--workers", "-j", min=1, help="Parallel processes. Default: CPU cores."),
    ] = None,
    timeout: Annotated[
        float, typer.Option("--timeout", min=1, help="Time limit per file, in seconds.")
    ] = DEFAULT_TIMEOUT,
    force: Annotated[
        bool, typer.Option("--force", help="Analyze again even if a result is cached.")
    ] = False,
    retry_errors: Annotated[
        bool, typer.Option("--retry-errors", help="Analyze again files cached as ERR.")
    ] = False,
    include_cloud: Annotated[
        bool,
        typer.Option(
            "--include-cloud", help="Also analyze online-only files (forces their download)."
        ),
    ] = False,
) -> None:
    """Classify PDFs and store the results. Never modifies files.

    Results are cached: only new or changed files are analyzed, so an interrupted run
    resumes when started again.
    """
    settings = _load_settings()
    with _open_cache(db, settings) as cache:
        found = discover(path, recursive=recursive, include_cloud=include_cloud)
        fresh = set() if force else cache.fresh(found.files, full=full, retry_errors=retry_errors)
        todo = [f for f in found.files if f.path not in fresh]
        cached = cache.class_counts(fresh)
        out.print(
            f"Found {len(found.files)} PDF files: {len(todo)} to analyze, "
            f"{len(fresh)} already cached."
        )

        stats = _RunStats()
        last_commit = time.monotonic()
        started = time.monotonic()
        with _progress(disable=not todo) as progress:
            task_id = progress.add_task("Analyzing", total=len(todo))

            def on_outcome(outcome: Outcome) -> None:
                nonlocal last_commit
                if outcome.result is None:
                    stats.transient.append(outcome)
                else:
                    cache.store(outcome.found, outcome.result)
                    stats.new[outcome.result.doc_class] += 1
                    if outcome.result.doc_class is DocClass.ERR:
                        stats.errors.append(outcome.result)
                if time.monotonic() - last_commit > _COMMIT_SECONDS:
                    cache.commit()
                    last_commit = time.monotonic()
                progress.advance(task_id)

            try:
                run_batch(
                    todo,
                    on_outcome,
                    workers=workers,
                    timeout=timeout,
                    full=full,
                    th=settings.thresholds,
                )
            except KeyboardInterrupt:
                cache.commit()
                progress.stop()
                err.print("[yellow]Interrupted. Results so far are saved; run again to resume.[/]")
                raise typer.Exit(code=130) from None
        cache.commit()

        if path.is_file() and found.files and not stats.transient:
            result = cache.load(found.files[0].path)
            if result is not None:
                _print_result(result, show_pages=pages)
                return
        _print_summary(found, stats, cached, time.monotonic() - started)


@app.command()
def report(
    path: FolderArg,
    recursive: RecursiveOption = True,
    db: DbOption = None,
    csv_file: Annotated[
        Path | None,
        typer.Option("--csv", dir_okay=False, help="Also write one line per file to this CSV."),
    ] = None,
    delimiter: Annotated[
        str,
        typer.Option(
            "--delimiter",
            help="CSV field separator. ';' (Excel in Spanish) also writes decimals with a comma.",
        ),
    ] = ",",
    list_classes: Annotated[
        list[DocClass] | None,
        typer.Option("--list", "-l", help="List the files of this class (repeat for more)."),
    ] = None,
) -> None:
    """Summary of stored results for the files in a folder today. Never opens a PDF.

    Files that are new, changed, or were analyzed with other rules are counted apart:
    run 'analyze' to update them.
    """
    if len(delimiter) != 1:
        err.print("[red]--delimiter must be a single character.[/]")
        raise typer.Exit(code=2)
    with _open_cache(db, _load_settings(), create=False) as cache:
        rep_ = build_report(cache, path, recursive=recursive)

    current = rep_.current()
    out.print(f"Found {_files(len(rep_.rows))} in {_esc(str(path))}.")
    table = Table("class", "files", "share", "pages", title="Report")
    for cls in DocClass:
        files = [c for c in current if c.doc_class is cls]
        share = f"{len(files) / len(current):.0%}" if current else "-"
        pages = sum(c.page_count for c in files)
        table.add_row(f"[{_CLASS_STYLE[cls]}]{cls}[/]", str(len(files)), share, str(pages))
    table.add_row(
        "[bold]all[/]", str(len(current)), "100%" if current else "-",
        str(sum(c.page_count for c in current)),
    )  # fmt: skip
    out.print(table)

    not_analyzed = rep_.with_status(Status.NOT_ANALYZED)
    cloud = [r for r in not_analyzed if r.found.cloud_only]
    pending = len(not_analyzed) - len(cloud)
    outdated = rep_.with_status(Status.OUTDATED)
    if pending or outdated:
        out.print(
            f"[yellow]Not in the report: {_files(pending)} not analyzed yet, "
            f"{_files(len(outdated))} outdated (changed, or analyzed with other rules). "
            f"Run 'pdftriage analyze {_esc(str(path))}' to update.[/]"
        )
    if cloud:
        out.print(
            f"[yellow]Not in the report: {_files(len(cloud))} online-only (cloud), not analyzed. "
            f"Run 'pdftriage analyze --include-cloud {_esc(str(path))}' to download and "
            "analyze them.[/]"
        )

    errors = rep_.current(DocClass.ERR)
    if errors and DocClass.ERR not in (list_classes or []):
        out.print(f"[red]Errors ({len(errors)}):[/]")
        for c in errors[:_MAX_LISTED]:
            out.print(f"  {_esc(c.path)}: {_esc(c.error or '')}")
        if len(errors) > _MAX_LISTED:
            out.print(f"  ... and {len(errors) - _MAX_LISTED} more (see --csv)")

    for cls in dict.fromkeys(list_classes or []):
        files = rep_.current(cls)
        out.print(f"[{_CLASS_STYLE[cls]}]{cls} files ({len(files)}):[/]")
        for c in files:
            if cls is DocClass.ERR:
                detail = c.error or ""
            else:
                scanned, ocr = pct(c.scanned_pages, c), pct(c.ocr_pages, c)
                detail = f"{c.page_count} pages, scanned {scanned or 0:g}%, ocr {ocr or 0:g}%"
            out.print(f"  {_esc(c.path)}  [dim]{_esc(detail)}[/]")

    if rep_.discovery.unreadable_dirs:
        out.print(f"[yellow]Could not read {len(rep_.discovery.unreadable_dirs)} folders.[/]")
    if csv_file is not None:
        try:
            n = write_csv(rep_, csv_file, delimiter)
        except OSError as exc:
            err.print(f"[red]Cannot write {_esc(str(csv_file))}: {_esc(str(exc))}[/]")
            raise typer.Exit(code=2) from exc
        out.print(f"Wrote {_files(n)} to {_esc(str(csv_file))}.")


@app.command()
def prune(
    path: Annotated[
        Path | None,
        typer.Argument(help="Only results under this folder (it may no longer exist)."),
    ] = None,
    db: DbOption = None,
    apply: Annotated[
        bool, typer.Option("--apply", help="Delete the rows. Without it, only shows them.")
    ] = False,
) -> None:
    """Remove stored results of files that no longer exist (deleted or moved).

    Results on a drive or network share that is not available now are kept.
    """
    with _open_cache(db, _load_settings(), create=False) as cache:
        plan = plan_prune(cache.paths(), existing_path(path) if path else None)
        if plan.unreachable:
            out.print(
                f"[yellow]Kept {_files(len(plan.unreachable))} on drives or shares that are "
                "not available now.[/]"
            )
        if not plan.stale:
            out.print("Nothing to prune.")
            return
        verb = "exists" if len(plan.stale) == 1 else "exist"
        out.print(f"{_files(len(plan.stale))} no longer {verb}:")
        for p in plan.stale[:_MAX_LISTED]:
            out.print(f"  {_esc(p)}")
        if len(plan.stale) > _MAX_LISTED:
            out.print(f"  ... and {len(plan.stale) - _MAX_LISTED} more")
        if not apply:
            out.print("[yellow]Preview only: run again with --apply to delete these results.[/]")
            return
        deleted = cache.delete(plan.stale)
        out.print(f"Deleted {_files(deleted)} from the database.")


ApplyOption = Annotated[
    bool, typer.Option("--apply", help="Rename the files. Without it, only shows the renames.")
]
ShowAllOption = Annotated[
    bool, typer.Option("--show-all", help=f"List every rename, not only the first {_MAX_LISTED}.")
]


def _shown(path: str, base: Path | None) -> str:
    """``path`` relative to the folder given, if it is under it."""
    if base is not None:
        root = base.resolve()
        folder = root if root.is_dir() else root.parent
        try:
            return _esc(os.path.relpath(path, folder))
        except ValueError:  # another drive
            pass
    return _esc(path)


def _common_folder(renames: list[Rename]) -> Path | None:
    """Deepest folder holding every file of ``renames``, before and after, to show shorter paths."""
    try:
        return Path(
            os.path.commonpath([os.path.dirname(p) for r in renames for p in (r.old, r.new)])
        )
    except ValueError:  # none, or on different drives
        return None


def _list_renames(renames: list[Rename], base: Path | None, limit: int | None) -> None:
    for r in renames[:limit]:
        out.print(f"  {_shown(r.old, base)}  [dim]->[/]  {_esc(os.path.basename(r.new))}")
    if limit is not None and len(renames) > limit:
        out.print(f"  ... and {len(renames) - limit} more (--show-all lists them)")


def _print_plan(plan: RenamePlan, base: Path | None, show_all: bool) -> None:
    limit = None if show_all else _MAX_LISTED
    if plan.renames:
        out.print(f"{_files(len(plan.renames))} to rename:")
        _list_renames(plan.renames, base, limit)
    for label, skipped in (
        ("Skipped, another file already has the new name", plan.collisions),
        (f"Skipped, the name would pass {MAX_NAME_CHARS} characters or the path "
         f"{MAX_PATH_CHARS}", plan.too_long),
        ("Skipped, no longer there (moved or renamed since)", plan.missing),
    ):  # fmt: skip
        if skipped:
            out.print(f"[yellow]{label} ({len(skipped)}):[/]")
            _list_renames(skipped, base, limit)


def _apply(
    plan: RenamePlan, log: RenameLog, command: Command, cache: Cache | None, base: Path | None
) -> None:
    moving = Command.BY_PAGES in (command, plan.command)
    undo = f"pdftriage {'by-pages' if moving else 'untag'} --undo --apply"
    try:
        applied = apply_plan(plan, log, command, cache)
    except OSError as exc:  # the log cannot be written
        err.print(f"[red]Cannot write the rename log {_esc(str(log.path))}: {_esc(str(exc))}[/]")
        raise typer.Exit(code=2) from exc
    done = "Moved" if moving else "Renamed"
    out.print(f"{done} {_files(len(applied.done))}. Log: {_esc(str(log.path))}")
    if applied.collisions:
        out.print(f"[yellow]Skipped, the new name was taken ({len(applied.collisions)}):[/]")
        _list_renames(applied.collisions, base, _MAX_LISTED)
    if applied.failed:
        out.print(f"[red]Could not {'move' if moving else 'rename'} ({len(applied.failed)}):[/]")
        for r, reason in applied.failed[:_MAX_LISTED]:
            out.print(f"  {_shown(r.old, base)}: {_esc(reason)}")
    if applied.done and command is not Command.UNDO:
        out.print(f"To undo: {undo}")
    if applied.failed and command is Command.UNDO:
        out.print(f"[yellow]Run '{undo}' again to retry them.[/]")


@app.command()
def tag(
    path: FolderArg,
    apply: ApplyOption = False,
    position: Annotated[
        Position,
        typer.Option("--position", help="Where the tag goes: '[SCN] title' or 'title [SCN]'."),
    ] = Position.PREFIX,
    detail: Annotated[
        bool, typer.Option("--detail", help="Mixed files show their share of image pages: [MIX40].")
    ] = False,
    pages: Annotated[
        bool, typer.Option("--pages", help="Also add the page count: '[SCN] title [350p]'.")
    ] = False,
    pages_only: Annotated[
        bool,
        typer.Option(
            "--pages-only", help="Add only the page count: 'title [350p]'. Class tags stay as is."
        ),
    ] = False,
    include_linked: Annotated[
        bool,
        typer.Option(
            "--include-linked",
            help="Also rename PDFs that have another tool's copies or work files beside them.",
        ),
    ] = False,
    recursive: RecursiveOption = True,
    db: DbOption = None,
    show_all: ShowAllOption = False,
) -> None:
    """Add the class tag to file names: [SCN] title.pdf. Only shows the renames unless --apply.

    A tag already there is replaced, never doubled. Only files with a current result are
    tagged: run 'analyze' first. Every rename is logged and can be undone with 'untag --undo'.
    A page count already there is kept up to date, even without --pages.

    A PDF with another tool's files beside it (book.pdf and book_clean.pdf or book_clean.json)
    is left as it is, and so is the copy: those tools pair them by name.
    """
    if pages_only and (detail or position is not Position.PREFIX):
        err.print("[red]--pages-only does not write the class: drop --detail and --position.[/]")
        raise typer.Exit(code=2)
    with _open_cache(db, _load_settings(), create=False) as cache:
        plan = plan_tag(
            cache,
            path,
            recursive=recursive,
            position=position,
            detail=detail,
            pages=pages,
            pages_only=pages_only,
            include_linked=include_linked,
        )
        _print_plan(plan, path, show_all)
        if plan.linked:
            out.print(
                f"[yellow]Left as is, tied by name to files beside them ({len(plan.linked)}; "
                "--include-linked renames them too):[/]"
            )
            _list_renames(plan.linked, path, None if show_all else _MAX_LISTED)
        if plan.unchanged:
            out.print(f"{_files(plan.unchanged)} already tagged.")
        if plan.uncounted:
            out.print(f"[yellow]No page count: {_files(plan.uncounted)} could not be read.[/]")
        if plan.not_current:
            out.print(
                f"[yellow]Not tagged: {_files(plan.not_current)} not analyzed yet or outdated "
                f"(changed, or analyzed with other rules). "
                f"Run 'pdftriage analyze {_esc(str(path))}' first.[/]"
            )
        if not plan.renames:
            out.print("Nothing to rename.")
        elif not apply:
            out.print("[yellow]Preview only: run again with --apply to rename.[/]")
        else:
            _apply(plan, RenameLog(log_path(cache.path)), Command.TAG, cache, path)


@app.command()
def untag(
    path: Annotated[
        Path | None,
        typer.Argument(callback=_existing, help="Folder (or PDF file) whose tags to remove."),
    ] = None,
    undo: Annotated[
        bool,
        typer.Option(
            "--undo",
            help="Revert the last run that renamed or moved files, from the log (no folder).",
        ),
    ] = False,
    apply: ApplyOption = False,
    recursive: RecursiveOption = True,
    db: DbOption = None,
    show_all: ShowAllOption = False,
) -> None:
    """Remove the tags from file names, or undo the last renames. Only shows them unless --apply.

    Without --undo, any tag is removed, whoever added it. Repeat --undo to go further back.
    """
    if undo == (path is not None):
        err.print("[red]Give a folder, or --undo (which takes no folder).[/]")
        raise typer.Exit(code=2)
    db_path = _db_path(db, _load_settings())
    log = RenameLog(log_path(db_path))
    if undo:
        _undo(plan_undo(log), log, db_path, apply=apply, show_all=show_all)
        return
    assert path is not None
    plan = plan_untag(path, recursive=recursive)
    _print_plan(plan, path, show_all)
    if not plan.renames:
        out.print("Nothing to rename.")
    elif not apply:
        out.print("[yellow]Preview only: run again with --apply to rename.[/]")
    else:
        with _stored_results(db_path) as cache:
            _apply(plan, log, Command.UNTAG, cache, path)


def _stored_results(db_path: Path) -> contextlib.AbstractContextManager[Cache | None]:
    """The results database if there is one to use, so results follow the files. These
    commands work without it, so they never create it, nor recreate an older one."""
    return Cache.open_existing(db_path) or contextlib.nullcontext()


def _undo(plan: RenamePlan, log: RenameLog, db_path: Path, *, apply: bool, show_all: bool) -> None:
    """Show, and with ``apply`` do, what reverts the last run in the log."""
    if plan.run is None:
        out.print(f"Nothing to undo in {_esc(str(log.path))}.")
        return
    again = ", what an earlier --undo left" if plan.partly_undone else ""
    out.print(f"Undoing run {plan.run} ({plan.command}){again}.")
    base = _common_folder(plan.renames + plan.skipped)
    if base is not None:
        out.print(f"Folder: {_esc(str(base))}")
    _print_plan(plan, base, show_all)
    if plan.skipped:
        out.print("[yellow]Skipped files are not tried again by a later --undo.[/]")
    if not apply:
        out.print("[yellow]Preview only: run again with --apply to put them back.[/]")
        return
    with _stored_results(db_path) as cache:
        _apply(plan, log, Command.UNDO, cache, base)


def _print_moves(plan: MovePlan, folder: Path, show_all: bool) -> None:
    limit = None if show_all else _MAX_LISTED

    def listing(title: str, lines: list[str]) -> None:
        if lines:
            out.print(f"[yellow]{title} ({len(lines)}):[/]")
            for line in lines[:limit]:
                out.print(f"  {line}")
            if limit is not None and len(lines) > limit:
                out.print(f"  ... and {len(lines) - limit} more (--show-all lists them)")

    def named(path: str) -> str:
        pages = plan.pages[path]
        return f"{_shown(path, folder)}  [dim]{pages} page{'' if pages == 1 else 's'}[/]"

    if plan.renames:
        table = Table(title="Folders", title_justify="left")
        table.add_column("folder")
        table.add_column("files", justify="right")
        for r in plan.ranges:
            moved = sum(os.path.basename(os.path.dirname(m.new)) == r.folder for m in plan.renames)
            if moved:
                table.add_row(r.folder, str(moved))
        out.print(table)
        out.print(f"{_files(len(plan.renames))} to move:")
        by_pages = sorted(plan.renames, key=lambda m: plan.pages[m.old])
        for m in by_pages[:limit]:
            target = _esc(os.path.basename(os.path.dirname(m.new)))
            out.print(f"  {named(m.old)}  [dim]->[/]  {target}")
        if limit is not None and len(by_pages) > limit:
            out.print(f"  ... and {len(by_pages) - limit} more (--show-all lists them)")
    listing(
        "Skipped, the subfolder already has a file with that name",
        [f"{named(m.old)}  [dim]->[/]  {_shown(m.new, folder)}" for m in plan.collisions],
    )
    listing(
        f"Skipped, the path would pass {MAX_PATH_CHARS} characters",
        [named(m.old) for m in plan.too_long],
    )
    listing(
        "Left in place, tied by name to files beside them (--include-linked moves them too)",
        [named(m.old) for m in plan.linked],
    )
    listing("Left in place, in none of the ranges", [named(p) for p in plan.no_range])
    listing(
        "Left in place, their pages could not be counted",
        [f"{_shown(p, folder)}: {_esc(why)}" for p, why in plan.unreadable],
    )
    if plan.cloud_only:
        out.print(f"[yellow]Skipped {_files(plan.cloud_only)} online-only (cloud).[/]")


@app.command("by-pages")
def by_pages_command(
    folder: Annotated[
        Path | None,
        typer.Argument(callback=_existing, help="Folder whose PDFs to move (not its subfolders)."),
    ] = None,
    ranges: Annotated[
        str | None,
        typer.Option(
            "--ranges",
            help="Page ranges, one subfolder each: '1-10,11-50,51+'. Default: "
            + ",".join(f"{r.first}-{r.last}" if r.last else f"{r.first}+" for r in DEFAULT_RANGES),
        ),
    ] = None,
    auto: Annotated[
        bool,
        typer.Option("--auto", help="Work out the ranges, with about as many files in each."),
    ] = False,
    groups: Annotated[
        int | None,
        typer.Option(
            "--groups", min=1, help=f"With --auto, how many ranges. Default: {DEFAULT_GROUPS}."
        ),
    ] = None,
    include_linked: Annotated[
        bool,
        typer.Option(
            "--include-linked",
            help="Also move PDFs that have another tool's copies or work files beside them.",
        ),
    ] = False,
    undo: Annotated[
        bool, typer.Option("--undo", help="Put back the files of the last run (no folder).")
    ] = False,
    apply: Annotated[
        bool, typer.Option("--apply", help="Move the files. Without it, only shows the moves.")
    ] = False,
    db: DbOption = None,
    show_all: Annotated[
        bool, typer.Option("--show-all", help=f"List every file, not only the first {_MAX_LISTED}.")
    ] = False,
) -> None:
    """Move PDFs to subfolders by number of pages. Only shows the moves unless --apply.

    Works on its own: no need to run 'analyze' first. A page count already stored is used if the
    file has not changed; any other PDF is opened to count its pages.

    Files are never overwritten, and every move is logged and can be undone with --undo.
    """
    if undo == (folder is not None):
        err.print("[red]Give a folder, or --undo (which takes no folder).[/]")
        raise typer.Exit(code=2)
    if ranges is not None and (auto or groups is not None):
        err.print("[red]Give --ranges or --auto, not both.[/]")
        raise typer.Exit(code=2)
    if groups is not None and not auto:
        err.print("[red]--groups goes with --auto.[/]")
        raise typer.Exit(code=2)
    try:
        wanted = parse_ranges(ranges) if ranges is not None else DEFAULT_RANGES
    except RangeError as exc:
        err.print(f"[red]Bad --ranges: {_esc(str(exc))}.[/]")
        raise typer.Exit(code=2) from exc
    if folder is not None and not folder.is_dir():
        err.print(f"[red]Not a folder: {_esc(str(folder))}[/]")
        raise typer.Exit(code=2)

    db_path = _db_path(db, _load_settings())
    log = RenameLog(log_path(db_path))
    if folder is None:
        back = plan_undo(log)
        if back.command not in (None, Command.BY_PAGES):
            out.print(
                f"The last run was '{back.command}', not 'by-pages'. Runs are undone in order: "
                "revert it first with 'pdftriage untag --undo'."
            )
            raise typer.Exit(code=1)
        _undo(back, log, db_path, apply=apply, show_all=show_all)
        return

    with _stored_results(db_path) as cache:
        with _progress() as progress:
            task = progress.add_task("Counting pages", total=None)
            plan = plan_moves(
                folder,
                cache,
                ranges=wanted,
                groups=(groups or DEFAULT_GROUPS) if auto else None,
                include_linked=include_linked,
                on_progress=lambda done, total: progress.update(task, completed=done, total=total),
            )
        opened = len(plan.pages) - plan.from_cache
        out.print(f"Page counts: {plan.from_cache} already stored, {opened} read now.")
        _print_moves(plan, folder, show_all)
        if not plan.renames:
            out.print("Nothing to move.")
        elif not apply:
            out.print("[yellow]Preview only: run again with --apply to move them.[/]")
        else:
            _apply(plan, log, Command.BY_PAGES, cache, folder)


def _print_seen(seen: Seen, note: str = "") -> None:
    pages = "" if seen.pages is None else f"  {seen.pages} pages"
    out.print(f"  {_esc(seen.found.path)}[dim]{pages}{'  ' if note else ''}{_esc(note)}[/]")


def _part_note(seen: Seen) -> str:
    part = seen.mark.part if seen.mark else None
    return f"part {part.number} of {part.count}, pages {part.pages}" if part else ""


def _print_trace(result: Trace) -> None:
    me = result.target
    _print_seen(me, _part_note(me))
    if me.mark is not None:
        by = f", made with {' > '.join(me.mark.tools)}" if me.mark.tools else ""
        out.print(f"It is a copy{_esc(by)}. Its mark names its original.")
    elif not result.is_original:
        out.print("It is a copy: a work file beside the PDFs names its original.")
    else:
        out.print("It has no mark: it is an original, or a copy that lost its mark.")

    if result.originals:
        title = "Same file, byte by byte" if result.is_original else "Original"
        out.print(f"[green]{title} ({len(result.originals)}):[/]")
        for seen in result.originals:
            _print_seen(seen)
    elif not result.is_original:
        out.print("[yellow]The original is not in the folders searched.[/]")
        if result.origin_names:
            out.print(f"Its name was: {_esc(', '.join(result.origin_names))}")

    if result.derived:
        title = "Made from it" if result.is_original else "Other copies of the same original"
        out.print(f"[green]{title} ({len(result.derived)}):[/]")
        for seen in result.derived:
            assert seen.mark is not None
            notes = [_part_note(seen), " > ".join(seen.mark.tools)]
            if not result.is_original and seen.mark.source == result.sha256:
                notes.append("made from this PDF")
            _print_seen(seen, ", ".join(filter(None, notes)))
    if missing := result.missing_pages():
        out.print(
            f"[yellow]Pages of the PDF that was cut that are in none of these parts:[/] {missing}"
        )
    elif missing == "":
        out.print("Every page of the PDF that was cut is in one of these parts.")
    if result.clues or result.clue_names:
        out.print(f"[yellow]Clues, not proof ({len(result.clues) + len(result.clue_names)}):[/]")
        for clue in result.clues:
            _print_seen(clue.seen, "; ".join(clue.reasons))
        for name in result.clue_names:
            out.print(f"  A work file says that an original with this /ID was named {_esc(name)}")
    if not (result.originals or result.derived or result.clues or result.clue_names):
        out.print("No relatives found.")


@app.command("trace")
def trace_command(
    pdf: Annotated[Path, typer.Argument(callback=_existing, help="PDF to look for.")],
    folders: Annotated[
        list[Path] | None,
        typer.Argument(help="Folders to search. Default: the one the PDF is in."),
    ] = None,
    content: Annotated[
        bool,
        typer.Option(
            "--content",
            help="Also compare text and images, for PDFs that lost their mark. Slow: reads "
            "every page.",
        ),
    ] = False,
    recursive: RecursiveOption = True,
    workers: Annotated[
        int | None,
        typer.Option(
            "--workers", "-j", min=1, help="Parallel processes for --content. Default: CPU cores."
        ),
    ] = None,
) -> None:
    """Find the original of a PDF, and the parts and copies made from it, wherever they are now.

    Names do not matter: the tools that make the copies write into each one the SHA-256 of its
    original. What is only a clue is listed apart. No file is changed.
    """
    if not pdf.is_file():
        err.print(f"[red]Not a file: {_esc(str(pdf))}[/]")
        raise typer.Exit(code=2)
    places: list[Path] = []
    for folder in folders or [pdf.resolve().parent]:
        place = existing_path(folder)
        if not place.is_dir():
            err.print(f"[red]Not a folder: {_esc(str(folder))}[/]")
            raise typer.Exit(code=2)
        places.append(place)
    try:
        with _progress() as progress:
            task = progress.add_task("Reading marks", total=None)
            result, others = trace(
                pdf,
                places,
                recursive=recursive,
                on_progress=lambda done, total: progress.update(task, completed=done, total=total),
            )
            if content:
                task2 = progress.add_task("Comparing content", total=None)
                add_content_clues(
                    result,
                    others,
                    workers=workers,
                    on_progress=lambda done, total: progress.update(
                        task2, completed=done, total=total
                    ),
                )
    except TraceError as exc:
        err.print(f"[red]{_esc(str(pdf))}: {_esc(str(exc))}[/]")
        raise typer.Exit(code=1) from exc
    _print_trace(result)
    out.print(f"Searched {_files(result.looked_at)} in {_esc(', '.join(map(str, places)))}")
    if result.unreadable:
        out.print(f"[yellow]Could not be read ({len(result.unreadable)}):[/]")
        for found, why in result.unreadable[:_MAX_LISTED]:
            out.print(f"  {_esc(found.path)}: {_esc(why)}")
        if len(result.unreadable) > _MAX_LISTED:
            out.print(f"  ... and {len(result.unreadable) - _MAX_LISTED} more")
    if result.cloud_only:
        out.print(f"[yellow]Skipped {result.cloud_only} online-only (cloud) files.[/]")
    if result.unreadable_dirs:
        out.print(f"[yellow]Could not read {len(result.unreadable_dirs)} folders.[/]")


@config_app.command("show")
def config_show() -> None:
    """Show the settings in effect and where each one comes from."""
    path, path_source = resolve_config_path()
    state = "" if path.is_file() else " [dim](not created yet: every setting is the default)[/]"
    where = f" [dim]({CONFIG_ENV_VAR})[/]" if path_source == CONFIG_ENV_VAR else ""
    out.print(f"Settings file: {_esc(str(path))}{where}{state}")
    settings = _load_settings()
    db_path, db_source = resolve_db_path(None, settings.db_path)
    out.print(f"Database: {_esc(str(db_path))} [dim]({db_source})[/]")
    out.print(f"Rename log: {_esc(str(log_path(db_path)))}")

    defaults = Thresholds()
    table = Table("threshold", "value", "default", "set in", title="Thresholds")
    for name in THRESHOLD_RULES:
        value, default = getattr(settings.thresholds, name), getattr(defaults, name)
        custom = name in settings.custom
        table.add_row(
            name,
            f"[bold]{value:g}[/]" if custom else f"{value:g}",
            f"{default:g}",
            "config.toml" if custom else "[dim]default[/]",
        )
    out.print(table)
    out.print(
        "[dim]Change one with 'pdftriage config set <name> <value>'; "
        "go back to the default with 'pdftriage config unset <name>'.[/]"
    )


SettingArg = Annotated[
    str, typer.Argument(help=f"{DB_KEY} or a threshold name (see 'pdftriage config show').")
]


def _config_key(key: str) -> str:
    try:
        return normalize_key(key)
    except ConfigError as exc:
        err.print(f"[red]{_esc(str(exc))}[/]")
        raise typer.Exit(code=2) from exc


def _after_change(key: str) -> None:
    """What the change means, and a warning if the file still has a bad setting."""
    if key == DB_KEY:
        if os.environ.get(DB_ENV_VAR):
            out.print(f"[yellow]${DB_ENV_VAR} is set, and it wins over {DB_KEY}.[/]")
    else:
        out.print(
            "Results made with other thresholds count as outdated: the next 'pdftriage analyze' "
            "analyzes those files again."
        )
    try:
        load_settings()
    except ConfigError as exc:
        err.print(f"[yellow]The settings file still has a problem: {_esc(str(exc))}[/]")


@config_app.command("set")
def config_set(
    key: SettingArg,
    value: Annotated[str, typer.Argument(help="New value. db_path: a file path.")],
) -> None:
    """Change a setting in the settings file (created if missing).

    Thresholds: shares are numbers from 0 to 1 (0.5 or 0,5). The file is rewritten:
    comments in it are not kept.
    """
    name = _config_key(key)
    path, _ = resolve_config_path()
    try:
        parsed = parse_value(name, value)
        set_value(path, name, parsed)
    except ConfigError as exc:
        err.print(f"[red]{_esc(str(exc))}[/]")
        raise typer.Exit(code=2) from exc
    shown = parsed if isinstance(parsed, str) else f"{parsed:g}"
    out.print(f"Set {name} = {_esc(str(shown))} in {_esc(str(path))}")
    _after_change(name)


@config_app.command("unset")
def config_unset(key: SettingArg) -> None:
    """Remove a setting from the settings file, so its default applies again."""
    name = _config_key(key)
    path, _ = resolve_config_path()
    try:
        removed = unset_value(path, name)
    except ConfigError as exc:
        err.print(f"[red]{_esc(str(exc))}[/]")
        raise typer.Exit(code=2) from exc
    if not removed:
        out.print(f"{name} is not in {_esc(str(path))}: it already has its default.")
        return
    out.print(f"Removed {name} from {_esc(str(path))}: the default applies.")
    _after_change(name)
