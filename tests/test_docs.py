import re
from pathlib import Path

import pytest

from video_studio.api import app
from video_studio.config import Settings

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


PIPELINE_DOC = Path(__file__).resolve().parents[1] / "docs" / "pipeline" / "PIPELINE.md"


@pytest.mark.parametrize(
    ("env", "field"),
    [
        ("VS_DIRECTOR_WRITER_MODEL", "director_writer_model"),
        ("VS_DIRECTOR_JUDGE_MODEL", "director_judge_model"),
        ("VS_DIRECTOR_VISION_MODEL", "director_vision_model"),
        ("VS_DIRECTOR_CHEAP_MODEL", "director_cheap_model"),
        ("VS_ORCHESTRATOR_MODEL", "orchestrator_model"),
    ],
)
def test_pipeline_doc_states_each_director_model_default(env, field):
    default = Settings.model_fields[field].default
    row = next(line for line in PIPELINE_DOC.read_text().splitlines() if f"`{env}`" in line)
    assert f"`{default}`" in row, f"{env} row in PIPELINE.md does not state the default {default}"


def test_pipeline_doc_no_setting_defaults_to_sonnet():
    rows = [line for line in PIPELINE_DOC.read_text().splitlines() if line.startswith("| `VS_")]
    assert rows, "PIPELINE.md has no settings table"
    assert [line for line in rows if "sonnet" in line.lower()] == []
