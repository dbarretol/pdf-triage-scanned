"""Entry point for the ``pdftriage`` command and ``python -m pdf_triage_scanned``."""

import io
import sys
from multiprocessing import freeze_support


def _utf8_streams() -> None:
    """Write UTF-8 when output goes to a file or pipe.

    Redirected, Python uses the ANSI code page (cp1252), which cannot encode names such as
    "Ωmega 数学.pdf" and would crash the command. The interactive console is not affected.
    """
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")


def run() -> None:
    # Required so worker processes start correctly in a frozen (.exe) build.
    freeze_support()
    _utf8_streams()
    from pdf_triage_scanned.cli import app

    app()


if __name__ == "__main__":
    run()
