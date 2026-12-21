"""Real FFmpeg checks for creator media; no external services or paid models."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from video_studio.creator import media
from video_studio.creator.media import MediaValidationError, inspect_video, make_thumbnail, sha256_file


@pytest.fixture(scope="module", autouse=True)
def require_ffmpeg():
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("Real creator media checks require FFmpeg and ffprobe")


def _synthetic(
    destination: Path,
    *,
    width: int = 180,
    height: int = 320,
    audio: bool = True,
    video_duration: float = 1.2,
    audio_duration: float = 1.2,
) -> Path:
    command = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-n",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size={width}x{height}:rate=30:duration={video_duration}",
    ]
    if audio:
        command += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={audio_duration}"]
    command += ["-map", "0:v:0"]
    if audio:
        command += ["-map", "1:a:0", "-c:a", "aac", "-b:a", "96k"]
    command += [
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "28",
        "-pix_fmt",
        "yuv420p",
        "-threads",
        "1",
        "-movflags",
        "+faststart",
        str(destination),
    ]
    subprocess.run(command, check=True, capture_output=True)
    return destination


@pytest.fixture
def playable(tmp_path):
    return _synthetic(tmp_path / "clip.mp4")


def test_actual_vertical_export_decodes_and_original_is_unchanged(playable):
    before = sha256_file(playable)
    result = inspect_video(playable, vertical=True, full_decode=True)
    assert (result["width"], result["height"]) == (180, 320)
    assert result["duration_seconds"] == pytest.approx(1.2, abs=0.05)
    assert result["fps"] == pytest.approx(30)
    assert result["video_codec"] == "h264"
    assert result["audio_codec"] == "aac"
    assert result["has_audio"] is True
    assert sha256_file(playable) == before
    assert before == hashlib.sha256(playable.read_bytes()).hexdigest()


def test_thumbnail_comes_from_real_video_and_preserves_dimensions(playable, tmp_path):
    destination = tmp_path / "thumbnail.jpg"
    assert make_thumbnail(playable, destination) == destination
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(destination)],
        check=True,
        capture_output=True,
        text=True,
    )
    stream = json.loads(result.stdout)["streams"][0]
    assert (stream["width"], stream["height"]) == (180, 320)
    assert destination.stat().st_size > 100
    before = destination.read_bytes()
    with pytest.raises(FileExistsError):
        make_thumbnail(playable, destination)
    assert destination.read_bytes() == before


@pytest.mark.parametrize("timestamp", [-1.0, float("nan"), float("inf"), 100.0])
def test_thumbnail_rejects_out_of_range_timestamp(playable, tmp_path, timestamp):
    with pytest.raises(MediaValidationError, match="timestamp"):
        make_thumbnail(playable, tmp_path / "bad.jpg", at_seconds=timestamp)
    assert not (tmp_path / "bad.jpg").exists()


def test_missing_audio_is_not_publishable(tmp_path):
    source = _synthetic(tmp_path / "silent.mp4", audio=False)
    with pytest.raises(MediaValidationError, match="no audio"):
        inspect_video(source)


def test_material_audio_duration_mismatch_is_rejected(tmp_path):
    source = _synthetic(tmp_path / "mismatch.mp4", video_duration=2, audio_duration=0.5)
    with pytest.raises(MediaValidationError, match="differ materially"):
        inspect_video(source)


def test_landscape_export_does_not_pass_vertical_qa(tmp_path):
    source = _synthetic(tmp_path / "landscape.mp4", width=320, height=180)
    assert inspect_video(source)["width"] == 320
    with pytest.raises(MediaValidationError, match="9:16"):
        inspect_video(source, vertical=True)


def test_display_rotation_is_respected(tmp_path):
    source = _synthetic(tmp_path / "wide.mp4", width=320, height=180)
    rotated = tmp_path / "rotated.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-n",
            "-display_rotation:v:0",
            "90",
            "-i",
            str(source),
            "-c",
            "copy",
            str(rotated),
        ],
        check=True,
        capture_output=True,
    )
    result = inspect_video(rotated, vertical=True)
    assert (result["width"], result["height"]) == (180, 320)


@pytest.mark.parametrize("contents", [b"", b"This is not a video file"])
def test_empty_or_invalid_video_is_rejected(tmp_path, contents):
    source = tmp_path / "invalid.mp4"
    source.write_bytes(contents)
    with pytest.raises(MediaValidationError):
        inspect_video(source)


def test_missing_file_is_rejected(tmp_path):
    with pytest.raises(MediaValidationError, match="local video"):
        inspect_video(tmp_path / "missing.mp4")


def test_truncated_encoded_video_fails_full_decode(playable, tmp_path):
    broken = tmp_path / "truncated.mp4"
    data = playable.read_bytes()
    broken.write_bytes(data[: len(data) // 2])
    with pytest.raises(MediaValidationError):
        inspect_video(broken, full_decode=True)


@pytest.mark.parametrize("duration", ["NaN", "inf", "0", "-2"])
def test_invalid_reported_duration_cannot_fall_back_to_container(playable, monkeypatch, duration):
    payload = media._probe(playable)
    payload["streams"][0]["duration"] = duration
    monkeypatch.setattr(media, "_probe", lambda _: payload)
    with pytest.raises(MediaValidationError, match="duration"):
        inspect_video(playable, full_decode=False)


def test_local_playlist_cannot_request_remote_media(tmp_path):
    playlist = tmp_path / "not-a-local-recording.mp4"
    playlist.write_text(
        "#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nhttp://127.0.0.1:9/never-fetch.ts\n#EXT-X-ENDLIST\n"
    )
    with pytest.raises(MediaValidationError):
        inspect_video(playlist)
