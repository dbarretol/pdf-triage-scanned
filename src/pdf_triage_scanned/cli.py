"""Command-line interface."""

from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console

from pdf_triage_scanned import __version__

app = typer.Typer(
    name="pdftriage",
    help="Classify PDFs as native text, scanned, scanned with OCR, or mixed.",
    no_args_is_help=True,
    add_completion=False,
)
config_app = typer.Typer(help="Show or change settings.", no_args_is_help=True)
app.add_typer(config_app, name="config")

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


@app.command()
def analyze(path: FolderArg) -> None:
    """Classify PDFs and store the results. Never modifies files."""
    _not_implemented("analyze")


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
