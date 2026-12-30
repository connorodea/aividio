import argparse
import tomllib
from pathlib import Path

import pytest

from aividio import __version__
from aividio.cli import main
from video_studio.cli import build_parser


def test_vidmation_console_command_uses_the_canonical_application():
    config = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())
    scripts = config["project"]["scripts"]
    assert scripts["vidmation"] == scripts["aividio"] == "aividio.cli:main"


def test_canonical_version_identifies_aividio(capsys):
    with pytest.raises(SystemExit) as result:
        main(["--version"])
    assert result.value.code == 0
    assert capsys.readouterr().out.strip() == f"aividio {__version__}"


def test_canonical_help_exposes_the_same_editing_application(capsys):
    with pytest.raises(SystemExit) as result:
        main(["--help"])
    assert result.value.code == 0
    output = capsys.readouterr().out
    assert "aividio" in output
    for command in ("caption", "enhance", "studio", "audio", "production"):
        assert command in output


def test_compatibility_and_canonical_parsers_share_all_commands():
    def choices(parser):
        return next(x for x in parser._actions if isinstance(x, argparse._SubParsersAction)).choices

    old = build_parser()
    canonical = build_parser(prog="aividio")
    assert old.prog == "video-studio"
    assert canonical.prog == "aividio"
    assert set(choices(old)) == set(choices(canonical))


def test_canonical_subcommand_help_uses_the_canonical_command(capsys):
    with pytest.raises(SystemExit) as result:
        main(["caption", "--help"])
    assert result.value.code == 0
    assert "Usage: aividio caption" in capsys.readouterr().out


def test_canonical_structured_version_has_the_product_name(capsys):
    import json

    assert main(["--json", "version"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["name"] == "aividio"
    assert result["version"] == __version__


@pytest.mark.parametrize("shell", ["bash", "zsh", "fish"])
def test_canonical_shell_completion_targets_aividio(shell, capsys):
    assert main(["completion", shell]) == 0
    script = capsys.readouterr().out
    assert "aividio" in script
    assert "video-studio" not in script


@pytest.mark.parametrize(
    "shell,registration",
    [
        ("bash", "complete -F _video_studio_completions vidmation"),
        ("zsh", "#compdef vidmation"),
        ("fish", "complete -c vidmation "),
    ],
)
def test_vidmation_completion_registers_invoked_command(monkeypatch, capsys, shell, registration):
    monkeypatch.setattr("sys.argv", ["/path/to/bin/vidmation", "completion", shell])
    assert main() == 0
    assert registration in capsys.readouterr().out
