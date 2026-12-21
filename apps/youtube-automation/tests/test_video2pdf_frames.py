"""Coverage for video2pdf frame extraction + timeline (subprocess mocked)."""
from __future__ import annotations

from pathlib import Path

import video2pdf as v2p


class TestExtractFrame:
    def test_builds_scale_command(self, mocker):
        run = mocker.patch.object(v2p.subprocess, "run")
        v2p.extract_frame(Path("v.mp4"), 1.5, Path("o.jpg"), width=720)
        cmd = run.call_args[0][0]
        assert v2p.FFMPEG == cmd[0]
        assert "scale=720:-2" in cmd


class TestDownloadVideo:
    def test_returns_downloaded_mp4(self, mocker, tmp_path):
        def fake_run(cmd, **kw):
            (tmp_path / "abc.mp4").write_bytes(b"x")
        mocker.patch.object(v2p, "run", side_effect=fake_run)
        out = v2p.download_video("https://youtu.be/abcdefghijk", tmp_path)
        assert out == tmp_path / "abc.mp4"

    def test_no_output_raises(self, mocker, tmp_path):
        mocker.patch.object(v2p, "run")  # produces nothing
        import pytest
        with pytest.raises(SystemExit):
            v2p.download_video("https://youtu.be/abcdefghijk", tmp_path)


class TestBuildFrameTimeline:
    def test_merges_uniform_and_scene_frames(self, mocker, tmp_path):
        mocker.patch.object(v2p, "detect_scene_changes", return_value=[1.0, 5.2])
        # mock the ffmpeg frame grab but still "create" the jpg so it's kept
        mocker.patch.object(v2p, "extract_frame",
                            side_effect=lambda video, t, out, **k: out.write_bytes(b"jpeg"))
        frames, scene_set = v2p.build_frame_timeline(
            Path("v.mp4"), duration=12.0, every_seconds=4.0,
            scene_threshold=0.3, frames_dir=tmp_path,
        )
        assert len(frames) > 0
        assert isinstance(scene_set, set)


class TestBuildPdf:
    def test_renders_a_pdf(self, tmp_path):
        from PIL import Image
        img = tmp_path / "frame.jpg"
        Image.new("RGB", (64, 36), (10, 10, 20)).save(img)
        frame = v2p.Frame(timestamp=1.0, image_path=img, is_scene_change=True,
                          transcript="hello there")
        meta = v2p.VideoMeta(
            id="x", title="T", uploader="U", channel_url="c", duration=60.0,
            upload_date="20260101", view_count=1, like_count=None, description="d",
            tags=["a", "b"], categories=["Education"], thumbnail="t",
            webpage_url="w", fps=30.0,
        )
        out = tmp_path / "story.pdf"
        v2p.build_pdf(meta, [frame], out, [{"start": 0, "duration": 2, "text": "hi"}],
                      every_seconds=4.0)
        assert out.exists() and out.stat().st_size > 0
