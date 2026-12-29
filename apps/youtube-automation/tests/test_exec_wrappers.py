"""Coverage for video_assemble's ffmpeg execution wrappers + ROOT-relative pickers."""
from __future__ import annotations

import subprocess

import pytest

import video_assemble as va


class TestFf:
    def test_runs_command(self, mocker):
        run = mocker.patch.object(va.subprocess, "run")
        va.ff("-i", "in.mp4", "out.mp4")
        cmd = run.call_args[0][0]
        assert cmd[0] == va.FFMPEG
        assert "in.mp4" in cmd

    def test_error_reruns_for_stderr_then_reraises(self, mocker):
        run = mocker.patch.object(
            va.subprocess, "run",
            side_effect=[subprocess.CalledProcessError(1, "ffmpeg"),
                         mocker.Mock(stderr="boom")],
        )
        with pytest.raises(subprocess.CalledProcessError):
            va.ff("-i", "x")
        assert run.call_count == 2   # original (checked) + debug rerun


class TestRunFf:
    def test_success(self, mocker):
        node = mocker.MagicMock()
        va.run_ff(node)
        node.global_args.return_value.overwrite_output.return_value.run.assert_called_once()

    def test_ffmpeg_error_reraises(self, mocker):
        node = mocker.MagicMock()
        chain = node.global_args.return_value.overwrite_output.return_value
        chain.run.side_effect = va.ffmpeg.Error("cmd", b"", b"boom")
        with pytest.raises(va.ffmpeg.Error):
            va.run_ff(node)


class TestPickMusicMoodDir:
    def test_uses_mood_subdir_when_present(self, mocker, tmp_path, sample_channel):
        mocker.patch.object(va, "ROOT", tmp_path)
        mood = sample_channel["visuals"]["music_bed"]["mood"]
        d = tmp_path / "assets" / "music" / mood
        d.mkdir(parents=True)
        song = d / "track.mp3"
        song.write_bytes(b"x")
        assert va.pick_music(sample_channel, None) == song
