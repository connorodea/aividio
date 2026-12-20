"""A packaged CLI must identify the same release as its project metadata."""

import tomllib
from pathlib import Path

import pytest

from video_studio import __version__, cli


def test_cli_version_matches_project_metadata_without_loading_configuration(capsys):
    metadata = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())
    assert __version__ == metadata["project"]["version"]
    with pytest.raises(SystemExit) as result:
        cli.main(["--version"])
    assert result.value.code == 0
    assert capsys.readouterr().out == f"video-studio {__version__}\n"
