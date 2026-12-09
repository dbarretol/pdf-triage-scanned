from pathlib import Path

import pytest

from tests.pdf_factory import build_all


@pytest.fixture(scope="session")
def sample_pdfs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Synthetic PDFs for every classification case, built once per test session."""
    return build_all(tmp_path_factory.mktemp("samples"))
