"""Browser fixture seeding must stay confined to named local test databases."""

import importlib.util
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "project_browser_fixture", Path(__file__).resolve().parents[1] / "web/e2e/project_opener_fixture.py"
)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
@pytest.mark.parametrize("name", ["video_studio_test_browser", "aividio_qa_e2e_browser"])
def test_seed_database_accepts_only_named_loopback_test_databases(host, name):
    assert MODULE.disposable_database_url(f"postgresql+psycopg://{host}/{name}").database == name


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+psycopg://localhost/production",
        "postgresql+psycopg://localhost/aividio",
        "postgresql+psycopg://localhost/",
        "postgresql+psycopg://example.com/video_studio_test_browser",
        "postgresql+psycopg://example.com/aividio_qa_e2e_browser",
        "sqlite:///aividio_qa_e2e_browser",
    ],
)
def test_seed_database_rejects_remote_and_unnamed_databases_before_connecting(url):
    with pytest.raises(ValueError, match="Select a local"):
        MODULE.disposable_database_url(url)
