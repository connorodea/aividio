import json
import subprocess
from unittest.mock import patch

from video_studio.resolve_bridge import probe_resolve


def test_probe_reads_identity_without_shell(tmp_path):
    interpreter = tmp_path / "resolve python"
    interpreter.touch()
    response = subprocess.CompletedProcess(
        [], 0, json.dumps({"connected": True, "product": "DaVinci Resolve Studio", "version": "21.2"}), ""
    )
    with patch("video_studio.resolve_bridge.subprocess.run", return_value=response) as run:
        assert probe_resolve(interpreter) == {"connected": True, "product": "DaVinci Resolve Studio", "version": "21.2"}
    assert run.call_args.args[0][0] == str(interpreter)
    assert run.call_args.kwargs["timeout"] == 10.0
    assert "shell" not in run.call_args.kwargs


def test_probe_handles_missing_timeout_and_invalid_output(tmp_path):
    interpreter = tmp_path / "resolve"
    assert not probe_resolve(interpreter)["connected"]
    interpreter.touch()
    with patch("video_studio.resolve_bridge.subprocess.run", side_effect=subprocess.TimeoutExpired("x", 1)):
        assert probe_resolve(interpreter)["error"] == "Resolve connection timed out"
    bad_result = subprocess.CompletedProcess([], 0, "oops", "")
    with patch("video_studio.resolve_bridge.subprocess.run", return_value=bad_result):
        assert probe_resolve(interpreter)["error"] == "Resolve scripting probe returned invalid output"


def test_probe_handles_disconnected_resolve(tmp_path):
    interpreter = tmp_path / "resolve"
    interpreter.touch()
    result = subprocess.CompletedProcess([], 0, '{"connected": false}', "")
    with patch("video_studio.resolve_bridge.subprocess.run", return_value=result):
        assert probe_resolve(interpreter)["error"] == "Resolve is not available for local scripting"
