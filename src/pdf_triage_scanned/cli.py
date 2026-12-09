"""Command-line interface."""

import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.markup import escape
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
from pdf_triage_scanned.cache import Cache, CacheError
from pdf_triage_scanned.discover import Discovery, discover
from pdf_triage_scanned.models import DocClass, DocumentResult, PageKind
from pdf_triage_scanned.paths import DB_ENV_VAR, default_db_path, resolve_db_path
from pdf_triage_scanned.report import Status, build_report, pct, plan_prune, write_csv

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

FolderArg = Annotated[Path, typer.Argument(exists=True, help="Folder (or PDF file) to process.")]


def _not_implemented(command: str) -> None:
    err.print(f"[yellow]'{command}' is not implemented yet.[/yellow]")
    raise typer.Exit(code=1)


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
    out.print(f"[bold {style}]\\[{result.doc_class}][/] {escape(str(result.path))}")
    if result.error:
        out.print(f"  error: {escape(result.error)}")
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
        producer, creator = escape(result.producer or "-"), escape(result.creator or "-")
        out.print(f"  producer: {producer}  creator: {creator}")
    if result.scan_hint:
        out.print(f"  scan software hint: {escape(result.scan_hint)}")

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
            out.print(f"  {escape(str(r.path))}: {escape(r.error or '')}")
        if len(stats.errors) > _MAX_LISTED:
            out.print(f"  ... and {len(stats.errors) - _MAX_LISTED} more")
    if stats.transient:
        out.print(f"[yellow]Not analyzed, retried next run ({len(stats.transient)}):[/]")
        for o in stats.transient[:_MAX_LISTED]:
            out.print(f"  {escape(o.found.path)}: {escape(o.transient or '')}")
    if found.cloud_only:
        out.print(
            f"[yellow]Skipped {len(found.cloud_only)} online-only (cloud) files; "
            "use --include-cloud to download and analyze them.[/]"
        )
    if found.unreadable_dirs:
        out.print(f"[yellow]Could not read {len(found.unreadable_dirs)} folders:[/]")
        for d in found.unreadable_dirs[:_MAX_LISTED]:
            out.print(f"  {escape(d)}")


def _files(n: int) -> str:
    return f"{n} file" if n == 1 else f"{n} files"


DbOption = Annotated[
    Path | None,
    typer.Option(
        "--db",
        dir_okay=False,
        help=f"Results database. Default: ${DB_ENV_VAR}, else {default_db_path()}",
    ),
]
RecursiveOption = Annotated[
    bool, typer.Option("--recursive/--no-recursive", help="Include subfolders.")
]


def _open_cache(db: Path | None, *, create: bool = True) -> Cache:
    """Open the results database, printing where it is. Exits on error."""
    db_path, db_source = resolve_db_path(db)
    out.print(f"Database: {escape(str(db_path))} [dim]({db_source})[/]")
    if not create and not db_path.exists():
        err.print("[yellow]No results yet: run 'pdftriage analyze <folder>' first.[/]")
        raise typer.Exit(code=1)
    try:
        cache = Cache(db_path)
    except (CacheError, sqlite3.Error, OSError) as exc:
        err.print(f"[red]Cannot open the database: {escape(str(exc))}[/]")
        raise typer.Exit(code=2) from exc
    if cache.recreated_from is not None:
        err.print(
            f"[yellow]The database was made by another version of pdftriage (schema "
            f"{escape(cache.recreated_from)}) and was recreated: files will be analyzed again.[/]"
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
    with _open_cache(db) as cache:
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
                run_batch(todo, on_outcome, workers=workers, timeout=timeout, full=full)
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
    with _open_cache(db, create=False) as cache:
        rep_ = build_report(cache, path, recursive=recursive)

    current = rep_.current()
    out.print(f"Found {_files(len(rep_.rows))} in {escape(str(path))}.")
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
            f"Run 'pdftriage analyze {escape(str(path))}' to update.[/]"
        )
    if cloud:
        out.print(
            f"[yellow]Not in the report: {_files(len(cloud))} online-only (cloud), not analyzed. "
            f"Run 'pdftriage analyze --include-cloud {escape(str(path))}' to download and "
            "analyze them.[/]"
        )

    errors = rep_.current(DocClass.ERR)
    if errors and DocClass.ERR not in (list_classes or []):
        out.print(f"[red]Errors ({len(errors)}):[/]")
        for c in errors[:_MAX_LISTED]:
            out.print(f"  {escape(c.path)}: {escape(c.error or '')}")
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
            out.print(f"  {escape(c.path)}  [dim]{escape(detail)}[/]")

    if rep_.discovery.unreadable_dirs:
        out.print(f"[yellow]Could not read {len(rep_.discovery.unreadable_dirs)} folders.[/]")
    if csv_file is not None:
        try:
            n = write_csv(rep_, csv_file, delimiter)
        except OSError as exc:
            err.print(f"[red]Cannot write {escape(str(csv_file))}: {escape(str(exc))}[/]")
            raise typer.Exit(code=2) from exc
        out.print(f"Wrote {_files(n)} to {escape(str(csv_file))}.")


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
    with _open_cache(db, create=False) as cache:
        plan = plan_prune(cache.paths(), path)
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
            out.print(f"  {escape(p)}")
        if len(plan.stale) > _MAX_LISTED:
            out.print(f"  ... and {len(plan.stale) - _MAX_LISTED} more")
        if not apply:
            out.print("[yellow]Preview only: run again with --apply to delete these results.[/]")
            return
        deleted = cache.delete(plan.stale)
        out.print(f"Deleted {_files(deleted)} from the database.")


@app.command()
def tag(path: FolderArg) -> None:
    """Add a class tag to file names (preview by default)."""
    _not_implemented("tag")


@app.command()
def untag(path: FolderArg) -> None:
    """Remove class tags from file names."""
    _not_implemented("untag")


@config_app.command("show")
def config_show() -> None:
    """Show the effective settings and where they come from."""
    _not_implemented("config show")


@config_app.command("set")
def config_set(key: str, value: str) -> None:
    """Change a setting in the config file."""
    _not_implemented("config set")
