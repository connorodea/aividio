from pathlib import Path

from autocut.library import Recording, project_for_source


def test_project_name_from_source(tmp_path: Path):
    lib = tmp_path / "AutoCut"
    src = tmp_path / "OBS" / "2026-08-16 13-00-00.mov"
    p = project_for_source(lib, src)
    assert "2026-08-16" in p.name


def test_recording_dir_structure(tmp_path: Path):
    lib = tmp_path / "AutoCut"
    src = tmp_path / "2026-08-16 13-00-00.mov"
    rec = Recording.create(lib, src)
    assert rec.raw_dir.exists()
    assert rec.work_dir.exists()
    for sub in ["transcript", "edl", "cut", "voiceover", "music", "captions"]:
        assert (rec.work_dir / sub).exists()
