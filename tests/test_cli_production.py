"""Verify production entry points through the regular Studio command."""

import json
from pathlib import Path

import pytest

from video_studio import cli


def test_styles_lists_the_packaged_episode_recipes(capsys):
    assert cli.main(["production", "styles"]) == 0
    recipes = json.loads(capsys.readouterr().out)
    assert "woodcut" in recipes
    assert len(set(recipes.values())) == len(recipes)


def test_plan_reads_the_documented_example_paths(tmp_path):
    from video_studio.production.planner import Brief

    example = Path(__file__).resolve().parents[1] / "examples" / "production-agents"
    command = cli.build_parser().parse_args(
        [
            "production",
            "plan",
            str(example / "brief.json"),
            str(example / "observations.json"),
            str(tmp_path),
            "--model",
            "local:demo",
            "--model-digest",
            "0" * 64,
        ]
    )
    brief = Brief.model_validate_json(command.brief.read_text())
    assert brief.episode == "british-railway-time"
    assert json.loads(command.observations.read_text())["suggestions"]
    assert command.run_dir == tmp_path


def test_capture_help_lists_both_reference_inputs(capsys):
    with pytest.raises(SystemExit) as result:
        cli.main(["production", "capture", "--help"])
    assert result.value.code == 0
    help_text = capsys.readouterr().out
    assert "--local-film" in help_text and "--youtube-id" in help_text


def test_capture_preserves_existing_snapshot_and_reports_error(tmp_path, capsys):
    destination = tmp_path / "observations.json"
    destination.write_text("original observations")
    assert cli.main(["production", "capture", str(destination), "--seed", "trains"]) == 1
    assert destination.read_text() == "original observations"
    message = capsys.readouterr().err
    assert "production capture:" in message and "snapshot" in message
