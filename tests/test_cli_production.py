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


def test_costs_combines_same_episode_and_deduplicates_copied_receipts(tmp_path, capsys):
    from video_studio.production.openrouter import report

    folders = []
    for index in range(2):
        folder = tmp_path / str(index)
        folder.mkdir()
        folders.append(str(folder))
        calls = [
            {
                "stage": "research",
                "status": "metered",
                "generation_id": "first",
                "usage": {"prompt_tokens": 7, "completion_tokens": 2, "cost_usd": 0.0000081},
            }
        ]
        if index:
            calls.append({"stage": "script", "status": "unconfirmed", "dispatch_id": "pending"})
        (folder / "agent-costs.json").write_text(json.dumps(report(calls, "test-episode")))
    assert cli.main(["production", "costs", *folders, "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert len(result["calls"]) == 2 and result["openrouter_cost_usd"] is None
    assert result["known_subtotal_usd"] == 0.0000081 and result["stages"]["research"]["attempts"] == 1
    copy = tmp_path / "copy"
    copy.mkdir()
    dest = Path(folders[1]) / "agent-costs.json"
    (copy / dest.name).write_bytes(dest.read_bytes())
    assert cli.main(["production", "costs", *folders, str(copy), "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)["calls"]) == 2
    dest.write_text(json.dumps(report([], "different")))
    assert cli.main(["production", "costs", *folders]) == 1
    assert "same episode" in capsys.readouterr().err
