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
        speed = task.finished_speed or task.speed
        return Text("-- files/s" if speed is None else f"{speed:.1f} files/s", style="cyan")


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
    out.print(f"Analyzed {total_new} files in {elapsed:.1f} s.")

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


@app.command()
def analyze(
    path: FolderArg,
    full: Annotated[
        bool, typer.Option("--full", help="Run the detailed check on every page.")
    ] = False,
    pages: Annotated[
        bool, typer.Option("--pages", help="Show the result of each page (single file only).")
    ] = False,
    recursive: Annotated[
        bool, typer.Option("--recursive/--no-recursive", help="Include subfolders.")
    ] = True,
    db: Annotated[
        Path | None,
        typer.Option(
            "--db",
            dir_okay=False,
            help=f"Results database. Default: ${DB_ENV_VAR}, else {default_db_path()}",
        ),
    ] = None,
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
    db_path, db_source = resolve_db_path(db)
    out.print(f"Database: {escape(str(db_path))} [dim]({db_source})[/]")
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

    with cache:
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
def report(path: FolderArg) -> None:
    """Show a summary of stored results, or export them to CSV."""
    _not_implemented("report")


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
