"""Scene cut detection (UPS-680): ffmpeg scene scores under the hood, plain-language errors on top."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from video_studio import cli
from video_studio.clips import Segment, find_clips
from video_studio.scenes import SceneError, detect_scenes, format_scene_lines

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


def _three_colour_video(path: Path) -> Path:
    """Three solid-colour 2-second segments: cuts expected at about 2 s and 4 s."""
    cmd = [
        "ffmpeg",
        "-y",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=red:s=320x240:d=2:r=25",
        "-f",
        "lavfi",
        "-i",
        "color=c=blue:s=320x240:d=2:r=25",
        "-f",
        "lavfi",
        "-i",
        "color=c=green:s=320x240:d=2:r=25",
        "-filter_complex",
        "[0:v][1:v][2:v]concat=n=3:v=1:a=0,format=yuv420p",
        str(path),
    ]
    subprocess.run(cmd, check=True, capture_output=True)  # noqa: S603
    return path


@pytest.fixture(scope="module")
def colour_video(tmp_path_factory) -> Path:
    if shutil.which("ffmpeg") is None:
        pytest.skip("needs ffmpeg")
    return _three_colour_video(tmp_path_factory.mktemp("scenes") / "three.mp4")


@needs_ffmpeg
def test_three_segments_give_three_scenes_at_0_2_4_seconds(colour_video):
    scenes = detect_scenes(colour_video)
    assert len(scenes) == 3
    starts = [round(s, 1) for s, _ in scenes]
    assert starts[0] == pytest.approx(0.0, abs=0.1)
    assert starts[1] == pytest.approx(2.0, abs=0.5)
    assert starts[2] == pytest.approx(4.0, abs=0.5)
    assert scenes[-1][1] == pytest.approx(6.0, abs=0.5)
    # scenes tile the video: each one starts where the previous one ends
    for (_, end), (start, _) in zip(scenes, scenes[1:], strict=False):
        assert end == pytest.approx(start, abs=0.05)


def test_no_module_imports_scenedetect_or_cv2():
    """UPS-680: scenedetect pulls opencv-python (bundled LGPL-2.1 FFmpeg). Scene cuts use the ffmpeg CLI only."""
    import ast

    repo = Path(__file__).resolve().parents[1]
    banned = {"scenedetect", "cv2", "opencv"}
    offenders = []
    for py in (repo / "src").rglob("*.py"):
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            else:
                continue
            for name in names:
                if name.split(".")[0] in banned:
                    offenders.append(f"{py.relative_to(repo)}:{node.lineno} imports {name}")
    assert offenders == []


def test_dependencies_do_not_pull_scenedetect_or_opencv():
    text = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8").lower()
    assert "scenedetect" not in text
    assert "opencv" not in text


def test_format_scene_lines_are_plain_text():
    lines = format_scene_lines([(0.0, 7.2), (7.2, 65.0)])
    assert lines == ["Scene 1: 0:00 to 0:07", "Scene 2: 0:07 to 1:05"]


def test_invalid_file_gives_one_plain_sentence(tmp_path):
    bad = tmp_path / "notes.txt"
    bad.write_text("this is not a video", encoding="utf-8")
    with pytest.raises(SceneError) as exc:
        detect_scenes(bad)
    msg = str(exc.value)
    assert "\n" not in msg
    assert msg.count(". ") == 0 and msg.endswith(".")
    assert "try again" in msg


def test_empty_file_gives_plain_sentence(tmp_path):
    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")
    with pytest.raises(SceneError, match="try again"):
        detect_scenes(empty)


def test_missing_file_gives_plain_sentence(tmp_path):
    with pytest.raises(SceneError, match="no file"):
        detect_scenes(tmp_path / "nope.mp4")


@needs_ffmpeg
def test_cli_scenes_prints_plain_lines(colour_video, capsys):
    assert cli.main(["scenes", str(colour_video)]) == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 3
    assert out[0] == "Scene 1: 0:00 to 0:02"
    assert out[1].startswith("Scene 2: 0:02 to 0:04")


def test_cli_scenes_invalid_file_exits_one_with_one_line(tmp_path, capsys):
    bad = tmp_path / "notes.txt"
    bad.write_text("nope", encoding="utf-8")
    assert cli.main(["scenes", str(bad)]) == 1
    err = capsys.readouterr().err.strip()
    assert "\n" not in err and "try again" in err
    assert "Traceback" not in err


def test_find_clips_snaps_edges_to_scene_cuts_within_a_second():
    # Speech segments end on 10 s, 20 s, 30 s. Scene cuts sit 0.3 s after 10 s and 20 s.
    segs = [
        Segment(0, 10_000, "Why do most creators fail?"),
        Segment(10_000, 20_000, "Because they never plan anything in advance."),
        Segment(20_000, 30_000, "That is the secret nobody tells you about."),
    ]
    cuts_ms = [10_300, 20_300]
    clips = find_clips(segs, min_s=10, max_s=60, count=5, scene_cuts_ms=cuts_ms)
    assert clips, "snapping must not drop every candidate"
    allowed = {0, 10_000, 20_000, 30_000, *cuts_ms}
    for c in clips:
        assert c.start_ms in allowed and c.end_ms in allowed, c
    snapped_reasons = [r for c in clips for r in c.reasons if r.startswith("scene:")]
    assert snapped_reasons, "at least one edge should have snapped and say so in its reasons"
    assert any(c.start_ms == 10_300 or c.end_ms == 20_300 for c in clips)


def test_find_clips_without_cuts_is_unchanged():
    segs = [Segment(0, 20_000, "Why do most creators fail? Because they never plan.")]
    assert find_clips(segs, 15, 60, 1) == find_clips(segs, 15, 60, 1, scene_cuts_ms=None)


def test_cli_clips_video_invalid_gives_plain_line(tmp_path, capsys):
    srt = tmp_path / "talk.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:02,000\nHello there.\n", encoding="utf-8")
    bad = tmp_path / "notes.txt"
    bad.write_text("nope", encoding="utf-8")
    assert cli.main(["clips", str(srt), "--video", str(bad)]) == 1
    err = capsys.readouterr().err.strip()
    assert "\n" not in err and "try again" in err


@needs_ffmpeg
def test_cli_clips_video_snaps_edges_to_cuts(colour_video, tmp_path, capsys):
    srt = tmp_path / "talk.srt"
    srt.write_text(
        # speech cues end 0.3 s after each visual cut, so only snapping can line the edges up
        "1\n00:00:00,000 --> 00:00:02,300\nWhy is this red?\n\n"
        "2\n00:00:02,300 --> 00:00:04,400\nBecause blue comes next.\n\n"
        "3\n00:00:04,400 --> 00:00:06,000\nAnd green ends the story.\n",
        encoding="utf-8",
    )
    assert (
        cli.main(
            ["clips", str(srt), "--min", "2", "--max", "3", "--count", "3", "--video", str(colour_video), "--json"]
        )
        == 0
    )
    clips = json.loads(capsys.readouterr().out)
    assert clips
    for c in clips:
        for ms in (c["start_ms"], c["end_ms"]):
            assert min(abs(ms - cut) for cut in (0, 2000, 4000, 6000)) <= 100, c
