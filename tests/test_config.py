from pathlib import Path

import pytest

from autocut.config import load_config


def test_loads_minimal_config(tmp_path: Path):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
recording_root: "~/Movies/OBS_Recordings"
music_root: "~/Music/Pipeline Music"
tts:
  voice: alloy
"""
    )
    cfg = load_config(cfg_file)
    assert cfg.recording_root == "~/Movies/OBS_Recordings"
    assert cfg.tts.voice == "alloy"
    assert cfg.pipeline.silence_threshold_s == 0.4


def test_empty_path_raises(tmp_path: Path):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text('recording_root: ""\n')
    with pytest.raises(Exception):
        load_config(cfg_file)
