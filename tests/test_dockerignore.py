"""The API image is built from the repo root, so .dockerignore decides what ships in it."""

import json
import re
from pathlib import Path

from packaging.specifiers import SpecifierSet

ROOT = Path(__file__).resolve().parent.parent


def patterns() -> set[str]:
    lines = (ROOT / ".dockerignore").read_text().splitlines()
    return {line.strip() for line in lines if line.strip() and not line.startswith("#")}


def test_virtualenvs_are_excluded_at_any_depth() -> None:
    # A bare ".venv" matches only the root, and services/kokoro_tts/.venv went into the image.
    assert "**/.venv" in patterns()


def test_env_files_are_excluded_at_any_depth() -> None:
    assert "**/.env" in patterns()


def test_root_image_excludes_imported_source_trees() -> None:
    assert {"apps", "legacy"} <= {line.strip("/") for line in patterns()}


def test_dashboard_image_stages_match_package_engine() -> None:
    engine = json.loads((ROOT / "web/package.json").read_text())["engines"]["node"]
    allowed = SpecifierSet(",".join(engine.split()))
    stages = [
        line.split()[1] for line in (ROOT / "web/Dockerfile").read_text().splitlines() if line.startswith("FROM ")
    ]
    assert stages
    for stage in stages:
        match = re.fullmatch(r"node:([0-9.]+)-alpine(?:[0-9.]*)", stage)
        assert match and match[1] in allowed, (stage, engine)
