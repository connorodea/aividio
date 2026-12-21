"""Offline checks for partial discovery and reference metadata."""

import json
import runpy
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest

FACTORY = Path(__file__).resolve().parents[1] / "factory"


@pytest.mark.parametrize("title", ["Valid title", None, ""])
def test_discovery_preserves_rows_with_missing_titles(tmp_path, monkeypatch, capsys, title):
    entry = {"id": "sample", "title": title, "view_count": 123456, "duration": 360, "channel": "Test"}

    def search(*args, **kwargs):
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"entries": [entry]}))

    monkeypatch.setattr(subprocess, "run", search)
    monkeypatch.setattr(urllib.request, "urlretrieve", lambda *args: None)
    monkeypatch.setattr(sys, "argv", ["discover.py", "test", "--out", str(tmp_path), "--sleep", "0"])
    runpy.run_path(str(FACTORY / "discover.py"), run_name="__main__")
    rows = json.loads((tmp_path / "candidates.json").read_text())
    assert len(rows) == 1 and rows[0]["title"] == title
    assert (title or "Untitled") in capsys.readouterr().out


@pytest.mark.parametrize(
    "metadata",
    [
        {"title": "Test & check", "view_count": 123456},
        {"title": "Zero views", "view_count": 0},
        {"title": None, "view_count": 2},
        {"title": "Missing count"},
        {"title": "Hidden count", "view_count": None},
        {"title": None, "view_count": None},
        {},
    ],
)
def test_reference_pdf_accepts_incomplete_metadata(tmp_path, monkeypatch, metadata):
    pytest.importorskip("reportlab")
    (tmp_path / "transcript").mkdir()
    (tmp_path / "transcript" / "audio.json").write_text(json.dumps({"segments": []}))
    (tmp_path / "meta.json").write_text(json.dumps(metadata))
    pdf = tmp_path / "test.pdf"
    monkeypatch.setattr(sys, "argv", ["make_pdf.py", str(tmp_path), str(pdf)])
    runpy.run_path(str(FACTORY / "make_pdf.py"), run_name="__main__")
    assert pdf.read_bytes().startswith(b"%PDF")


def test_contact_sheets_use_bundled_font_and_resume(tmp_path, monkeypatch):
    ingest = runpy.run_path(str(FACTORY / "ingest.py"))
    frames = tmp_path / "frames"
    frames.mkdir()
    for i in range(25):
        (frames / f"f_{i:03d}.jpg").touch()
    first = tmp_path / "sheet_01.jpg"
    first.write_bytes(b"already rendered")
    commands = []

    def capture(cmd, **kwargs):
        commands.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", capture)
    ingest["make_contact_sheets"](tmp_path)
    assert len(commands) == 1
    cmd = commands[0]
    assert cmd[:2] == ["magick", "montage"]
    font = Path(cmd[cmd.index("-font") + 1])
    assert font.name == "DejaVuSans-Bold.ttf" and font.is_file()
    assert str(frames / "f_024.jpg") in cmd
    assert str(frames / "f_023.jpg") not in cmd
    assert cmd[-1] == str(tmp_path / "sheet_02.jpg")
    assert first.read_bytes() == b"already rendered"
