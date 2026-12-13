"""Unit & ffmpeg integration tests for all 8 CPU media tools in `video_studio.tools.video_basic`."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import jsonschema
import pytest
from PIL import Image

from video_studio.tools import TOOLS, get_tool
from video_studio.tools.base import ToolInputError

EXPECTED_TOOLS = (
    "video-trim",
    "clip-merge",
    "speed-ramp",
    "frame-extract",
    "extract-audio",
    "audio-separate",
    "color-correct",
    "video-diff",
)
REMOVED_OVERLAPPING_TOOLS = ("gif-studio", "green-screen", "safe-zone-check")


def _ff(args: list[str]) -> None:
    proc = subprocess.run(["ffmpeg", "-hide_banner", "-y", *args], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"ffmpeg fixture failed:\n{proc.stderr[-1000:]}"


def _probe(path: Path) -> dict:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-of", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def _make_video(
    dest: Path,
    *,
    duration: float = 2.0,
    size: str = "160x120",
    fps: int = 15,
    color: str | None = None,
    with_audio: bool = True,
    stereo: bool = False,
    freq: int = 440,
) -> Path:
    v_src = f"color=c={color}:s={size}:r={fps}:d={duration}" if color else f"testsrc2=s={size}:r={fps}:d={duration}"
    cmd = ["-f", "lavfi", "-i", v_src]
    if with_audio:
        if stereo:
            cmd += [
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency={freq}:duration={duration}",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency={freq * 2}:duration={duration}",
                "-filter_complex",
                "[1:a][2:a]amerge=inputs=2[aout]",
                "-map",
                "0:v:0",
                "-map",
                "[aout]",
                "-c:a",
                "aac",
                "-ac",
                "2",
            ]
        else:
            cmd += [
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency={freq}:duration={duration}",
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:a",
                "aac",
            ]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-shortest", str(dest)]
    _ff(cmd)
    return dest


@pytest.fixture(scope="module")
def media_fixtures(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("tools-fixtures")
    clip_a = _make_video(root / "clip_a.mp4", duration=2.0, size="160x120", fps=15, with_audio=True, stereo=True)
    clip_b = _make_video(root / "clip_b.mp4", duration=1.5, size="120x160", fps=10, color="blue", with_audio=False)
    clip_red = _make_video(root / "clip_red.mp4", duration=1.5, size="160x120", fps=15, color="red", with_audio=False)

    # 2-scene clip (solid blue 1s + solid red 1s) for scene-change frame extraction
    two_scene = root / "two_scene.mp4"
    _ff(
        [
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=160x120:r=15:d=1.0",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=160x120:r=15:d=1.0",
            "-filter_complex",
            "[0:v][1:v]concat=n=2:v=1:a=0,format=yuv420p[v]",
            "-map",
            "[v]",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            str(two_scene),
        ]
    )

    # Multi-track audio container (2 audio tracks)
    multi_track = root / "multi_track.mkv"
    _ff(
        [
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1.0",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=880:duration=1.0",
            "-map",
            "0:a",
            "-map",
            "1:a",
            "-c:a",
            "pcm_s16le",
            str(multi_track),
        ]
    )

    # Minimal valid 2x2x2 .cube LUT (slight warm shift)
    lut_file = root / "warm.cube"
    lut_file.write_text(
        'TITLE "WarmTest"\n'
        "LUT_3D_SIZE 2\n"
        "0.0 0.0 0.0\n"
        "1.0 0.0 0.0\n"
        "0.0 0.9 0.0\n"
        "1.0 0.9 0.0\n"
        "0.0 0.0 0.8\n"
        "1.0 0.0 0.8\n"
        "0.0 0.9 0.8\n"
        "1.0 0.9 0.8\n",
        encoding="utf-8",
    )

    return {
        "clip_a": clip_a,
        "clip_b": clip_b,
        "clip_red": clip_red,
        "two_scene": two_scene,
        "multi_track": multi_track,
        "lut": lut_file,
    }


def test_registry_schemas_and_docs():
    docs = (Path(__file__).resolve().parents[1] / "docs" / "TOOLS.md").read_text(encoding="utf-8")
    for removed in REMOVED_OVERLAPPING_TOOLS:
        assert removed not in TOOLS
    for name in EXPECTED_TOOLS:
        assert name in TOOLS
        tool = get_tool(name)
        assert tool.name == name
        assert tool.category in {"video", "audio", "image"}
        assert tool.summary
        assert tool.inputs
        assert tool.license
        jsonschema.Draft202012Validator.check_schema(tool.params_schema)
        ok, _ = tool.available()
        assert ok is True
        assert f"`{name}`" in docs
    assert "agent/tools.py" in docs


def test_video_basic_reuses_render_helpers(monkeypatch, media_fixtures):
    from video_studio.tools import video_basic

    called = {"probe": 0}
    real_probe = video_basic.render_probe

    def _spy_probe(path: Path) -> dict:
        called["probe"] += 1
        return real_probe(path)

    monkeypatch.setattr(video_basic, "render_probe", _spy_probe)
    info = video_basic._probe(media_fixtures["clip_a"])
    assert called["probe"] == 1
    assert "streams" in info


def test_video_trim_reencode_and_copy_and_validation(media_fixtures, tmp_path):
    tool = get_tool("video-trim")
    out = tool.run({"video": media_fixtures["clip_a"]}, {"start_s": 0.4, "duration_s": 0.8}, tmp_path / "re")
    assert len(out.files) == 1 and out.files[0].is_file()
    assert 0.5 <= out.data["output_duration_s"] <= 1.1
    assert out.data["reencoded"] is True

    out_copy = tool.run(
        {"video": media_fixtures["clip_a"]},
        {"start_s": 0.0, "end_s": 1.0, "reencode": False},
        tmp_path / "copy",
    )
    assert out_copy.files[0].is_file() and out_copy.data["reencoded"] is False

    with pytest.raises(ToolInputError):
        tool.validate({"video": media_fixtures["clip_a"]}, {"start_s": 1.0, "end_s": 0.5})
    with pytest.raises(ToolInputError):
        tool.validate({"video": media_fixtures["clip_a"]}, {"start_s": 0.0})


def test_clip_merge_concat_and_crossfade(media_fixtures, tmp_path):
    tool = get_tool("clip-merge")
    # Different size, fps, and one clip silent -> normalized concat
    out = tool.run(
        {"clip_1": media_fixtures["clip_a"], "clip_2": media_fixtures["clip_b"]},
        {"width": 160, "height": 120, "fps": 15, "crossfade_s": 0.0},
        tmp_path / "concat",
    )
    assert out.files[0].is_file()
    info = _probe(out.files[0])
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    a = next(s for s in info["streams"] if s["codec_type"] == "audio")
    assert (v["width"], v["height"]) == (160, 120)
    assert a["channels"] == 2
    assert out.data["output_duration_s"] >= 3.0

    # With crossfade
    out_xf = tool.run(
        {"clip_1": media_fixtures["clip_a"], "clip_2": media_fixtures["clip_b"]},
        {"width": 160, "height": 120, "fps": 15, "crossfade_s": 0.4, "transition": "fade"},
        tmp_path / "xfade",
    )
    assert out_xf.files[0].is_file()
    assert out_xf.data["transition"] == "fade"
    assert 2.6 <= out_xf.data["output_duration_s"] <= 3.3


def test_clip_merge_xfade_preserves_cfr_after_setpts(monkeypatch, media_fixtures, tmp_path):
    """FFmpeg 7.x `setpts` resets link frame_rate to 1/0, which makes `xfade` fail unless `fps` follows `setpts`."""
    from video_studio.tools import video_basic

    captured: list[list[str]] = []
    real_run = video_basic._run_ffmpeg

    def _spy(args: list[str], *, timeout: int = video_basic._DEFAULT_TIMEOUT_S):
        captured.append(list(args))
        return real_run(args, timeout=timeout)

    monkeypatch.setattr(video_basic, "_run_ffmpeg", _spy)
    tool = get_tool("clip-merge")
    out = tool.run(
        {
            "clip_1": media_fixtures["clip_a"],
            "clip_2": media_fixtures["clip_b"],
            "clip_3": media_fixtures["clip_red"],
        },
        {"width": 160, "height": 120, "fps": 15, "crossfade_s": 0.3, "transition": "fade"},
        tmp_path / "xfade3",
    )
    assert out.files[0].is_file()
    assert len(captured) == 1
    fc = captured[0][captured[0].index("-filter_complex") + 1]
    video_chains = [c for c in fc.split(";") if "[v" in c or "[xv" in c or "[vout]" in c]
    assert video_chains
    for chain in video_chains:
        if "setpts=" in chain:
            assert "fps=" in chain, f"missing fps filter in video chain: {chain}"
            assert chain.rfind("fps=") > chain.rfind("setpts="), (
                f"setpts must not follow fps before xfade (breaks FFmpeg 7.x CFR): {chain}"
            )


def test_speed_ramp_constant_and_keyframed(media_fixtures, tmp_path):
    tool = get_tool("speed-ramp")
    out_fast = tool.run({"video": media_fixtures["clip_a"]}, {"speed": 2.0}, tmp_path / "fast")
    assert out_fast.files[0].is_file()
    assert 0.7 <= out_fast.data["output_duration_s"] <= 1.3
    assert out_fast.data["has_audio"] is True

    out_curve = tool.run(
        {"video": media_fixtures["clip_a"]},
        {
            "keyframes": [{"t": 0.0, "speed": 0.5}, {"t": 1.0, "speed": 2.0}],
            "preserve_pitch": True,
            "segments": 2,
        },
        tmp_path / "curve",
    )
    assert out_curve.files[0].is_file()
    assert out_curve.data["segment_count"] >= 2
    assert out_curve.data["output_duration_s"] > 0.5


def test_frame_extract_all_modes(media_fixtures, tmp_path):
    tool = get_tool("frame-extract")
    out_int = tool.run(
        {"video": media_fixtures["clip_a"]},
        {"mode": "interval", "interval_s": 0.8, "width": 80},
        tmp_path / "int",
    )
    assert out_int.data["count"] >= 2
    with Image.open(out_int.files[0]) as img:
        assert img.size[0] == 80

    out_ts = tool.run(
        {"video": media_fixtures["clip_a"]},
        {"mode": "timestamps", "timestamps": [0.1, 1.0]},
        tmp_path / "ts",
    )
    assert out_ts.data["count"] == 2

    out_sc = tool.run(
        {"video": media_fixtures["two_scene"]},
        {"mode": "scene_changes", "scene_threshold": 0.25},
        tmp_path / "sc",
    )
    assert out_sc.data["count"] >= 2


@pytest.mark.parametrize("fmt", ["mp3", "wav", "aac"])
def test_extract_audio_formats(media_fixtures, tmp_path, fmt):
    tool = get_tool("extract-audio")
    out = tool.run({"video": media_fixtures["clip_a"]}, {"format": fmt, "bitrate": "128k"}, tmp_path / fmt)
    assert out.files[0].name == f"audio.{fmt}" and out.files[0].is_file()
    assert out.data["format"] == fmt and out.data["duration_s"] > 1.0


def test_extract_audio_rejects_silent_video(media_fixtures):
    tool = get_tool("extract-audio")
    with pytest.raises(ToolInputError, match="no audio"):
        tool.validate({"video": media_fixtures["clip_b"]}, {"format": "wav"})


def test_audio_separate_channels_and_tracks(media_fixtures, tmp_path):
    tool = get_tool("audio-separate")
    out_ch = tool.run({"media": media_fixtures["clip_a"]}, {"mode": "channels", "format": "wav"}, tmp_path / "ch")
    assert len(out_ch.files) == 2
    names = sorted(f.name for f in out_ch.files)
    assert names == ["channel_0_left.wav", "channel_1_right.wav"]

    out_tr = tool.run({"media": media_fixtures["multi_track"]}, {"mode": "tracks", "format": "wav"}, tmp_path / "tr")
    assert out_tr.data["track_count"] == 2
    assert len(out_tr.files) == 2


def test_color_correct_filters_and_cube_lut(media_fixtures, tmp_path):
    tool = get_tool("color-correct")
    out = tool.run(
        {"video": media_fixtures["clip_a"], "lut": media_fixtures["lut"]},
        {"auto_levels": True, "auto_white_balance": True, "contrast": 1.1, "lut_strength": 0.75},
        tmp_path / "cc",
    )
    assert out.files[0].is_file()
    assert out.data["lut_applied"] is True
    assert "auto_levels" in out.data["filters_applied"]
    assert "lut3d" in out.data["filters_applied"]


def test_video_diff_identical_and_different(media_fixtures, tmp_path):
    tool = get_tool("video-diff")
    out_same = tool.run(
        {"video_a": media_fixtures["clip_red"], "video_b": media_fixtures["clip_red"]},
        {"heatmap": False},
        tmp_path / "same",
    )
    assert out_same.data["all_identical"] is True
    assert out_same.data["ssim_mean"] >= 0.999
    assert any(f.name == "diff_summary.json" for f in out_same.files)

    out_diff = tool.run(
        {"video_a": media_fixtures["clip_red"], "video_b": media_fixtures["clip_b"]},
        {"heatmap": True, "resize_to_first": True},
        tmp_path / "diff",
    )
    assert out_diff.data["all_identical"] is False
    assert out_diff.data["ssim_mean"] < 0.9
    assert any(f.name == "diff_heatmap.mp4" for f in out_diff.files)
