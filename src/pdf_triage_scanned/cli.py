"""Command-line interface."""

from pathlib import Path
from typing import Annotated

import pymupdf
import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from pdf_triage_scanned import __version__
from pdf_triage_scanned.classify import classify
from pdf_triage_scanned.models import DocClass, DocumentResult, PageKind

app = typer.Typer(
    name="pdftriage",
    help="Classify PDFs as native text, scanned, scanned with OCR, or mixed.",
    no_args_is_help=True,
    add_completion=False,
)
config_app = typer.Typer(help="Show or change settings.", no_args_is_help=True)
app.add_typer(config_app, name="config")

out = Console()
err = Console(stderr=True)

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


@app.command()
def analyze(
    path: FolderArg,
    full: Annotated[
        bool, typer.Option("--full", help="Run the detailed check on every page.")
    ] = False,
    pages: Annotated[bool, typer.Option("--pages", help="Show the result of each page.")] = False,
) -> None:
    """Classify PDFs and store the results. Never modifies files."""
    if path.is_dir():
        err.print(
            "[yellow]Folder processing is not implemented yet: pass a single PDF file.[/yellow]"
        )
        raise typer.Exit(code=1)
    pymupdf.TOOLS.mupdf_display_errors(False)
    _print_result(classify(path, full=full), show_pages=pages)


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
