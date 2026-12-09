from pathlib import Path

import pytest

from tests.pdf_factory import build_all


@pytest.fixture(scope="session")
def sample_pdfs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Synthetic PDFs for every classification case, built once per test session."""
    return build_all(tmp_path_factory.mktemp("samples"))


@pytest.fixture(autouse=True)
def isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Never touch the user's real database or settings: every test gets its own."""
    db = tmp_path / "pdftriage.db"
    monkeypatch.setenv("PDFTRIAGE_DB", str(db))
    monkeypatch.setenv("PDFTRIAGE_CONFIG", str(tmp_path / "config.toml"))
    return db


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    """The settings file the tests use (not created)."""
    return tmp_path / "config.toml"
