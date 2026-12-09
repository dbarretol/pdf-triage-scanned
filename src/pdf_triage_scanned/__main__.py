"""Entry point for the ``pdftriage`` command and ``python -m pdf_triage_scanned``."""

from multiprocessing import freeze_support


def run() -> None:
    # Required so worker processes start correctly in a frozen (.exe) build.
    freeze_support()
    from pdf_triage_scanned.cli import app

    app()


if __name__ == "__main__":
    run()
