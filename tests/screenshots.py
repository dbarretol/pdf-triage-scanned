"""Make the README screenshots: real output of the commands on synthetic PDFs, as SVG.

    uv run python -m tests.screenshots

Run it again when the output of a command shown in the README changes.
"""

import io
import os
import shlex
import shutil
import tempfile
from pathlib import Path
from typing import Any

import pymupdf
from rich.console import Console
from typer.testing import CliRunner

from pdf_triage_scanned import cli
from tests import pdf_factory

IMAGES = Path(__file__).parent.parent / "docs" / "images"
SHOWN_AS = "D:\\Books"  # printed instead of the temporary folder
DB_SHOWN_AS = "C:\\Users\\you\\AppData\\Local\\pdftriage\\pdftriage.db [dim](default)"
WIDTH = 86

LIBRARY = {
    "Algebra.pdf": lambda p: pdf_factory.make_text(p, 160),
    "Chemistry notes.pdf": lambda p: pdf_factory.make_text(p, 4),
    "Geometry 1974.pdf": lambda p: pdf_factory.make_ocr(p, 24),
    "History exam.pdf": lambda p: pdf_factory.make_scanned(p, 3),
    "Physics 1960.pdf": lambda p: pdf_factory.make_scanned(p, 35),
    "Thesis with annexes.pdf": pdf_factory.make_mixed,
    "Unit 7 (damaged).pdf": pdf_factory.make_corrupt,
}


class _Recorder(Console):
    """Records what the command prints, with the usual paths instead of the temporary ones."""

    def __init__(self, folder: Path) -> None:
        super().__init__(
            record=True, width=WIDTH, file=io.StringIO(),
            color_system="truecolor", force_terminal=True, legacy_windows=False, soft_wrap=True,
        )  # fmt: skip
        self._folder = str(folder)

    def print(self, *objects: Any, **kwargs: Any) -> None:
        super().print(*(self._usual(o) if isinstance(o, str) else o for o in objects), **kwargs)

    def _usual(self, text: str) -> str:
        if text.startswith("Database: "):
            return f"Database: {DB_SHOWN_AS}[/]"
        return text.replace(self._folder, SHOWN_AS)


def _shoot(name: str, folder: Path, *commands: str) -> None:
    cli.out = console = _Recorder(folder)
    for n, command in enumerate(commands):
        console.print(("\n" if n else "") + f"[bold green]>[/] [bold]pdftriage {command}[/]")
        args = [a.replace(SHOWN_AS, str(folder)) for a in shlex.split(command, posix=False)]
        result = CliRunner().invoke(cli.app, args)
        if result.exit_code:
            raise SystemExit(f"{command}: {result.output}")
    svg = console.export_svg(title="pdftriage")
    if str(Path.home()) in svg or folder.name in svg:
        raise SystemExit(f"{name}: a real path would be shown")
    (IMAGES / f"{name}.svg").write_text(svg, encoding="utf-8", newline="\n")


def main() -> None:
    IMAGES.mkdir(parents=True, exist_ok=True)
    pymupdf.TOOLS.mupdf_display_errors(False)
    root = Path(tempfile.mkdtemp(prefix="pdftriage-shots-")).resolve()
    folder = root / "library"
    folder.mkdir()
    os.environ["PDFTRIAGE_DB"] = str(root / "pdftriage.db")
    os.environ["PDFTRIAGE_CONFIG"] = str(root / "config.toml")
    progress = cli._progress
    cli._progress = lambda disable=True: progress(True)  # a live bar makes no sense in a picture
    try:
        for name, build in LIBRARY.items():
            build(folder / name)
        CliRunner().invoke(cli.app, ["analyze", str(folder)])
        _shoot("report", folder, f"report {SHOWN_AS} -l SCN")
        _shoot("tag", folder, f"tag {SHOWN_AS}")
        _shoot("by-pages", folder, f"by-pages {SHOWN_AS}")
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
