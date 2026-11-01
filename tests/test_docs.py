import re
from pathlib import Path

from video_studio.api import app

DOC = Path(__file__).resolve().parents[1] / "docs" / "API.md"


def test_every_api_route_is_documented():
    live = {f"{m.upper()} {p}" for p, ops in app.openapi()["paths"].items() for m in ops}
    headings = set(re.findall(r"^### `((?:GET|POST|PUT|PATCH|DELETE) [^`]+)`", DOC.read_text(), re.M))
    assert live - headings == set(), "routes missing from docs/API.md"
    assert headings - live == set(), "docs/API.md documents routes that do not exist"


def test_api_doc_names_the_running_version():
    from video_studio import __version__

    doc = (Path(__file__).parent.parent / "docs/API.md").read_text()
    assert f"API version {__version__})" in doc
