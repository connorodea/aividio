"""Backfill for the top-level `pilot` command (cli.py `_pilot`), conversational `ask` (cli_agent.py), and the
`agent` control suite (cli_agent_admin.py).

`pilot` renders an episode through the real pipeline, so the loaders and the package builder are replaced: these tests
check what the command passes in, what it prints and which exit code it returns. `ask` and `agent` are checked over
the same scripted agent API that test_cli_agent.py uses."""

import json

import pytest

import video_studio.pilot as pilot_mod
from tests.test_cli_agent import CONV, FakeAgent, read_lines  # noqa: F401  (pytest fixture)
from tests.test_cli_more import console, use_client  # noqa: F401  (pytest fixtures)
from video_studio import cli
from video_studio.cli import build_parser


def _manifest(ok=True):
    return {
        "verification": {"ok": ok, "file": "verification.json"},
        "degraded": [],
        "review": {"status": "awaiting_review"},
        "costs": {"total_usd": 0.42},
        "title": "Tides in 60 seconds",
    }


@pytest.fixture
def pilot(monkeypatch, tmp_path):
    """Records load_json_model and build_package calls; build_package answers with `state['manifest']`."""
    state = {"loads": [], "builds": [], "manifest": _manifest(), "error": None}

    def fake_load(model, path):
        state["loads"].append((model.__name__, str(path)))
        return f"{model.__name__}-from-file"

    def fake_build(channel, brief, job_dir, settings, *, channel_slug, on_stage=lambda _s: None):
        state["builds"].append(
            {"channel": channel, "brief": brief, "job_dir": str(job_dir), "channel_slug": channel_slug}
        )
        on_stage("render")
        if state["error"] is not None:
            raise state["error"]
        return state["manifest"]

    monkeypatch.setattr(pilot_mod, "load_json_model", fake_load)
    monkeypatch.setattr(pilot_mod, "build_package", fake_build)
    state["argv"] = lambda *extra: [
        "pilot",
        "--channel-config",
        str(tmp_path / "tides.json"),
        "--brief",
        str(tmp_path / "episode-1.json"),
        "--out",
        str(tmp_path / "job"),
        *extra,
    ]
    return state


def test_pilot_builds_the_package_and_prints_its_summary(pilot, capsys, tmp_path):
    assert cli.main(pilot["argv"]()) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {k: _manifest()[k] for k in ("verification", "degraded", "review", "costs")}
    assert "stage: render" in captured.err
    assert pilot["loads"] == [
        ("ChannelConfig", str(tmp_path / "tides.json")),
        ("PilotBrief", str(tmp_path / "episode-1.json")),
    ]
    (build,) = pilot["builds"]
    assert build["channel"] == "ChannelConfig-from-file"
    assert build["brief"] == "PilotBrief-from-file"
    assert build["job_dir"] == str(tmp_path / "job")
    assert build["channel_slug"] == "tides"  # default: the channel config's file name


def test_pilot_channel_slug_flag_overrides_the_file_name(pilot, capsys):
    assert cli.main(pilot["argv"]("--channel-slug", "ocean-desk")) == 0
    assert pilot["builds"][0]["channel_slug"] == "ocean-desk"


def test_pilot_exits_1_when_verification_failed(pilot, capsys):
    pilot["manifest"] = _manifest(ok=False)
    assert cli.main(pilot["argv"]()) == 1
    assert json.loads(capsys.readouterr().out)["verification"]["ok"] is False


def test_pilot_brief_that_does_not_fit_the_channel_is_refused(pilot):
    pilot["error"] = pilot_mod.PilotError("brief has no scenes")
    with pytest.raises(SystemExit) as exc:
        cli.main(pilot["argv"]())
    assert str(exc.value.code) == "pilot: brief has no scenes"


def test_pilot_requires_its_three_paths(pilot, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["pilot", "--brief", "episode.json", "--out", "job"])
    assert exc.value.code == 2
    assert "--channel-config" in capsys.readouterr().err
    assert pilot["builds"] == []


def test_agent_routes_free_text_to_ask_and_keeps_control_suite_subcommands():
    parser = build_parser()
    ask = parser.parse_args(["ask", "write a script about tides"])
    agent_free = parser.parse_args(["agent", "write a script about tides"])
    agent_status = parser.parse_args(["agent", "status"])
    assert agent_free.func is ask.func
    assert agent_free.text == ask.text == ["write a script about tides"]
    assert agent_status.agent_cmd == "status"
    assert agent_status.func is not ask.func


def test_agent_sends_its_text_to_the_agent_and_agent_status_works(use_client, console, read_lines, capsys):  # noqa: F811
    c = use_client(FakeAgent())
    read_lines()
    assert cli.main(["agent", "write a script about tides"]) == 0
    assert c.sent == [(CONV, "write a script about tides")]
    assert c.started_titles == ["write a script about tides"]
    capsys.readouterr()
    assert cli.main(["agent", "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == c.status


def test_agent_free_text_supports_ask_flags_and_json_mode(use_client, console, read_lines, capsys):  # noqa: F811
    c = use_client(FakeAgent())
    read_lines()
    assert cli.main(["agent", "--once", "--json", "write", "a", "script", "about", "tides"]) == 0
    assert c.sent == [(CONV, "write a script about tides")]
    data = json.loads(capsys.readouterr().out)
    assert data["conversation_id"] == CONV
    assert data["status"] == "succeeded"

    c2 = use_client(FakeAgent())
    assert cli.main(["--json", "agent", "--conversation", CONV, "--yes", "--timeout", "30", "follow up"]) == 0
    assert c2.sent == [(CONV, "follow up")]
    data2 = json.loads(capsys.readouterr().out)
    assert data2["conversation_id"] == CONV

    # Control-suite subcommands with global flags before or after `agent` still stay on control suite.
    capsys.readouterr()
    assert cli.main(["agent", "--json", "status"]) == 0
    assert json.loads(capsys.readouterr().out) == c2.status

    # `agent --help` prints the control-suite help rather than routing to `ask`.
    with pytest.raises(SystemExit) as exc:
        cli.main(["agent", "--help"])
    assert exc.value.code == 0
    help_out = capsys.readouterr().out
    assert "conversations" in help_out and "schedules" in help_out
