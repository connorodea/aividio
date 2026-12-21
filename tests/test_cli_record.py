"""`video-studio record` and `record import`: record yourself with the Cap program, then send the video to FilmFusion.

Cap is an external program (AGPL-3.0). These tests never run a real recording: a fake `cap` script records every call
to a log, prints the JSON the real program prints, and writes a stand-in .mp4 for the export."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_cli_more import FakeClient, _out, console, use_client  # noqa: F401  (pytest fixtures)
from video_studio import cli

UP = {
    "id": "9a1b2c3d-0000-4000-8000-000000000042",
    "kind": "video",
    "filename": "recording.mp4",
    "status": "ready",
    "size_bytes": 4,
    "duration_ms": 12_000,
    "created_at": "2026-11-10T10:00:00",
}

FAKE_CAP = r"""
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
with open(os.environ["FAKE_CAP_LOG"], "a") as log:
    log.write(json.dumps(args) + "\n")
fail = os.environ.get("FAKE_CAP_FAIL", "")

def done(obj):
    print(json.dumps(obj))
    sys.exit(0)

def boom(msg):
    print(msg, file=sys.stderr)
    sys.exit(1)

if args[:2] == ["record", "screens"]:
    done([{"index": 0, "id": "7", "name": "Built-in", "primary": False},
          {"index": 1, "id": "1", "name": "Main", "primary": True}])
if args[:2] == ["record", "cameras"]:
    done([{"index": 0, "deviceId": "CAM-FACETIME", "displayName": "FaceTime HD Camera"}])
if args[:2] == ["record", "mics"]:
    done([{"index": 0, "name": "MacBook Pro Microphone"}])
if args[:3] == ["record", "start", "--detach"] or args[:2] == ["record", "start"]:
    if "start" in fail:
        boom("cap: permission denied")
    path = args[args.index("--path") + 1]
    Path(path).mkdir(parents=True, exist_ok=True)
    done({"recordingId": "rec123", "pid": 1, "path": path})
if args[:2] == ["record", "stop"]:
    if "stop" in fail:
        boom("cap: timed out")
    done({"recordingId": "rec123", "status": "stopped"})
if args[0] == "export":
    if "export" in fail:
        print(json.dumps({"type": "Error", "error": "encoder failed"}))
        sys.exit(1)
    out = args[args.index("-o") + 1]
    Path(out).write_bytes(b"mp4!")
    print(json.dumps({"type": "Completed", "path": out}))
    sys.exit(0)
boom("fake cap: unknown call " + " ".join(args))
"""


@pytest.fixture
def fake_cap(tmp_path, monkeypatch):
    script = tmp_path / "bin" / "cap"
    script.parent.mkdir()
    script.write_text(f"#!{sys.executable}\n" + FAKE_CAP)
    script.chmod(0o755)
    log = tmp_path / "cap.log"
    monkeypatch.setenv("VS_CAP_BIN", str(script))
    monkeypatch.setenv("FAKE_CAP_LOG", str(log))
    monkeypatch.setenv("VS_RECORD_DIR", str(tmp_path / "Cap"))
    monkeypatch.delenv("FAKE_CAP_FAIL", raising=False)
    monkeypatch.setattr("video_studio.cli_output.stdin_is_tty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "")

    def calls():
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    return SimpleNamespace(calls=calls, path=script, dir=tmp_path)


def _names(calls):
    return ["export" if c[0] == "export" else " ".join(c[:2]) for c in calls]


def test_record_starts_stops_exports_then_uploads(fake_cap, use_client, console):  # noqa: F811
    c = use_client(FakeClient(upload=dict(UP)))
    assert cli.main(["record"]) == 0
    calls = fake_cap.calls()
    names = _names(calls)
    start, stop, export = names.index("record start"), names.index("record stop"), names.index("export")
    assert start < stop < export, names
    start_args = calls[start]
    assert "--detach" in start_args and "--json" in start_args and "--system-audio" in start_args
    assert start_args[start_args.index("--screen") + 1] == "1"  # the main screen, not the first listed
    assert start_args[start_args.index("--camera") + 1] == "CAM-FACETIME"
    assert start_args[start_args.index("--mic") + 1] == "MacBook Pro Microphone"
    assert calls[stop][calls[stop].index("--id") + 1] == "rec123"
    export_args = calls[export]
    mp4 = export_args[export_args.index("-o") + 1]
    assert mp4.endswith(".mp4") and export_args[1].endswith(".cap")
    assert Path(mp4).parent == fake_cap.dir / "Cap"
    assert c.calls[0][0] == "upload" and c.calls[0][1][0] == Path(mp4)
    out = _out(console)
    assert UP["id"] in out
    assert f"video-studio caption {mp4}" in out
    for jargon in ("tenant", "api key", "render", " job"):
        assert jargon not in out.lower()


def test_camera_only_has_no_screen_flag(fake_cap, use_client, console):  # noqa: F811
    use_client(FakeClient(upload=dict(UP)))
    assert cli.main(["record", "--no-screen"]) == 0
    calls = fake_cap.calls()
    start = calls[_names(calls).index("record start")]
    assert "--screen" not in start and "--system-audio" not in start
    assert start[start.index("--camera") + 1] == "CAM-FACETIME"
    assert "record screens" not in _names(calls)


def test_flags_override_the_defaults(fake_cap, use_client, console):  # noqa: F811
    use_client(FakeClient(upload=dict(UP)))
    assert cli.main(["record", "--screen", "3", "--camera", "CAM-X", "--mic", "Yeti"]) == 0
    calls = fake_cap.calls()
    start = calls[_names(calls).index("record start")]
    assert start[start.index("--screen") + 1] == "3"
    assert start[start.index("--camera") + 1] == "CAM-X"
    assert start[start.index("--mic") + 1] == "Yeti"


def test_missing_cap_is_one_plain_sentence_with_the_link(tmp_path, monkeypatch, console, use_client):  # noqa: F811
    monkeypatch.setattr("video_studio.cli_output.stdin_is_tty", lambda: True)
    monkeypatch.delenv("VS_CAP_BIN", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr("builtins.input", lambda _p="": pytest.fail("must not wait for Enter"))
    c = use_client(FakeClient(upload=dict(UP)))
    assert cli.main(["record"]) == 1
    out = _out(console)
    assert "https://cap.so/download" in out
    assert "Traceback" not in out and c.calls == []


def test_start_failure_stops_before_anything_else(fake_cap, use_client, console, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_CAP_FAIL", "start")
    c = use_client(FakeClient(upload=dict(UP)))
    assert cli.main(["record"]) == 1
    names = _names(fake_cap.calls())
    assert "record stop" not in names and "export" not in names
    assert c.calls == []
    assert "Could not start the recording" in _out(console)


def test_stop_failure_names_the_file_to_import(fake_cap, use_client, console, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_CAP_FAIL", "stop")
    c = use_client(FakeClient(upload=dict(UP)))
    assert cli.main(["record"]) == 1
    out = _out(console)
    assert "Could not stop the recording" in out and "video-studio record import" in out
    assert ".cap" in out
    assert c.calls == []


def test_export_failure_gives_one_plain_sentence(fake_cap, use_client, console, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_CAP_FAIL", "export")
    c = use_client(FakeClient(upload=dict(UP)))
    assert cli.main(["record"]) == 1
    out = _out(console)
    assert "Could not make a video from that recording" in out
    assert "encoder failed" not in out and "Traceback" not in out
    assert c.calls == []


def test_import_mp4_skips_the_export(fake_cap, use_client, console, tmp_path):  # noqa: F811
    mp4 = tmp_path / "talk.mp4"
    mp4.write_bytes(b"mp4!")
    c = use_client(FakeClient(upload=dict(UP)))
    assert cli.main(["record", "import", str(mp4)]) == 0
    assert all(name != "export" for name in _names(fake_cap.calls()))
    assert c.calls[0][0] == "upload" and c.calls[0][1][0] == mp4
    assert UP["id"] in _out(console)


def test_import_cap_recording_exports_next_to_it_then_uploads(fake_cap, use_client, console, tmp_path):  # noqa: F811
    project = tmp_path / "recording-20261110-091454.cap"
    project.mkdir()
    c = use_client(FakeClient(upload=dict(UP)))
    assert cli.main(["record", "import", str(project)]) == 0
    calls = fake_cap.calls()
    assert calls[0][0] == "export" and calls[0][1] == str(project)
    expected = project.with_suffix(".mp4")
    assert calls[0][calls[0].index("-o") + 1] == str(expected)
    assert c.calls[0][1][0] == expected


def test_import_refuses_other_files_without_calling_cap(fake_cap, use_client, console, tmp_path):  # noqa: F811
    notes = tmp_path / "notes.txt"
    notes.write_text("hello")
    c = use_client(FakeClient(upload=dict(UP)))
    assert cli.main(["record", "import", str(notes)]) == 1
    assert fake_cap.calls() == [] and c.calls == []
    assert "Cap recording (.cap) or an MP4" in _out(console)


def test_import_missing_file(fake_cap, use_client, console, tmp_path):  # noqa: F811
    c = use_client(FakeClient(upload=dict(UP)))
    assert cli.main(["record", "import", str(tmp_path / "nope.mp4")]) == 1
    assert "No file" in _out(console) and c.calls == []


def test_rejected_upload_is_one_plain_sentence(fake_cap, use_client, console, tmp_path):  # noqa: F811
    mp4 = tmp_path / "talk.mp4"
    mp4.write_bytes(b"mp4!")
    use_client(FakeClient(upload={**UP, "status": "rejected", "error": "no audio track"}))
    assert cli.main(["record", "import", str(mp4)]) == 1
    out = _out(console)
    assert "no audio track" in out and "video-studio uploads add" in out
