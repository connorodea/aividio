import json
import shutil
import subprocess
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from video_studio import cli
from video_studio.config import Settings
from video_studio.pipeline import Providers, plan_timeline, run_pipeline, scene_media_queries
from video_studio.production import moneyprinter
from video_studio.providers.base import ProviderError, Script
from video_studio.providers.budget import FallbackMediaProvider
from video_studio.providers.offline import EspeakTTS, ProceduralMediaProvider
from video_studio.render import RenderError
from video_studio.script_text import CustomScriptProvider
from video_studio.templates import get_template
from video_studio.timeline import Timeline


def test_every_ai_scene_receives_only_its_narration_or_explicit_direction():
    script = Script(
        "Moon",
        ["A diver descends.", "She opens a pearl shell.", "The moon rises.", "A crab walks ashore."],
        search_terms=["moon", "stars"],
        scenes=[0, 0, 1, 2],
        notes=["", "A single moon over water", ""],
    )
    expected = ["A diver descends. She opens a pearl shell.", "A single moon over water", "A crab walks ashore."]
    queries = scene_media_queries(script)
    assert [q.direction for q in queries] == expected
    assert [q.search for q in queries] == [
        "moon",
        "A single moon over water",
        "moon",
    ]


def test_stock_fallback_receives_short_search_even_after_two_ai_providers_fail(tmp_path):
    calls = []

    class RecordingProvider:
        def __init__(self, name):
            self.name = name

        def fetch(self, query, index, out_dir, width, height):
            calls.append((self.name, query))
            if self.name != "pexels":
                raise ProviderError("test failure", retryable=True)
            return "stock clip"

    fallback = FallbackMediaProvider(
        RecordingProvider("fal_video"),
        FallbackMediaProvider(RecordingProvider("replicate_image"), RecordingProvider("pexels")),
    )
    scene = scene_media_queries(Script("Water", ["A crab crawls ashore."], search_terms=["beach"]))[0]
    assert scene.fetch(fallback, 0, tmp_path, 1920, 1080) == "stock clip"
    assert calls == [
        ("fal_video", "A crab crawls ashore."),
        ("replicate_image", "A crab crawls ashore."),
        ("pexels", "beach"),
    ]


def moon_landscape_template():
    path = Path(__file__).resolve().parents[1] / "examples/moon-in-a-bowl/moon-in-a-bowl.json"
    canvas = json.loads(path.read_text())["canvas"]
    return get_template("calm").model_copy(update={"canvas": (canvas["width"], canvas["height"])})


def test_one_shot_pipeline_uses_actual_scene_for_ai_request(tmp_path):
    seen = []

    class StopAtSecondScene(Exception):
        pass

    class Capture(ProceduralMediaProvider):
        name = "openrouter_image"

        def fetch(self, query, index, out_dir, width, height):
            seen.append((query, width, height))
            if index == 1:
                raise StopAtSecondScene
            return super().fetch(query, index, out_dir, 240, 320)

    script = "A diver studies the light below. She picks up a pearl shell.\n\nA crab walks across a dark beach."
    with pytest.raises(StopAtSecondScene):
        run_pipeline(
            "An evening by the sea",
            tmp_path,
            Providers(CustomScriptProvider(script), Capture(), EspeakTTS()),
            Settings(),
            template=moon_landscape_template(),
        )
    assert seen == [
        ("A diver studies the light below. She picks up a pearl shell.", 1920, 1080),
        ("A crab walks across a dark beach.", 1920, 1080),
    ]


def test_native_timeline_uses_template_canvas_and_honors_positional_dimension_overrides():
    script = Script("Water", ["A crab crawls ashore."])
    media = [
        {"kind": "image", "path": "a.png", "sha256": "0" * 64, "provenance": {"source": "test", "license": "test"}}
    ]
    args = script, media, "voice.wav", "0" * 64, [(0, 2000)]
    landscape = plan_timeline(*args, template=moon_landscape_template())
    assert (landscape.width, landscape.height) == (1920, 1080)
    square = plan_timeline(*args, 720, 720, moon_landscape_template())
    assert (square.width, square.height) == (720, 720)


@pytest.fixture
def task(tmp_path, monkeypatch):
    source = tmp_path / "mpt"
    source.mkdir()
    (source / "combined-2.mp4").write_bytes(b"\0\0\0\x18ftypisom")
    (source / "audio.mp3").write_bytes(b"ID3")
    (source / "subtitle.srt").write_text(
        "1\r\n00:00:00,100 --> 00:00:00,600\r\nA clock.\r\n\r\n2\r\n00:00:01,000 --> 00:00:01,900\r\nThe bell."
    )

    def probe(path, *, demuxer):
        if path.suffix == ".mp3":
            assert demuxer == "mp3"
            return {"streams": [{"codec_type": "audio", "codec_name": "mp3", "duration": "2.18"}]}
        assert demuxer == "mov"
        return {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "duration": "2.1",
                    "width": 1080,
                    "height": 1920,
                    "avg_frame_rate": "30/1",
                }
            ]
        }

    monkeypatch.setattr(moneyprinter.ingest, "ffprobe", probe)
    monkeypatch.setattr(moneyprinter, "_decoded_audio_ms", lambda path, picture_ms, frame_ms: 2090)
    return source


def test_import_reads_numbered_variant_and_preserves_native_caption_times(task, tmp_path, capsys):
    dest = tmp_path / "studio"
    cmd = ["production", "import-mpt", str(task), str(dest), "--variant", "2"]
    assert cli.main(cmd) == 0
    assert json.loads(capsys.readouterr().out)["captions"] == 2
    timeline = Timeline.model_validate_json((dest / "timeline.json").read_bytes())
    assert [(c.text, c.start_ms, c.duration_ms) for c in timeline.captions()] == [
        ("A clock.", 100, 500),
        ("The bell.", 1000, 900),
    ]
    assert timeline.visuals()[0].motion == "none"
    assert timeline.audio()[0].duration_ms == 2090
    for asset in timeline.assets:
        assert (dest / asset.path).read_bytes() == (task / asset.path).read_bytes()
    assert cli.main(cmd) == 1 and "new output folder" in capsys.readouterr().err


def real_task(tmp_path, audio_seconds=1):
    source = tmp_path / "task"
    source.mkdir()
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=red:size=320x240:rate=24:duration=1",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:duration={audio_seconds}",
            "-map",
            "0:v:0",
            "-c:v",
            "libx264",
            str(source / "combined-1.mp4"),
            "-map",
            "1:a:0",
            str(source / "audio.mp3"),
        ],
        check=True,
    )
    (source / "subtitle.srt").write_text("1\n00:00:00,200 --> 00:00:00,800\nTick.")
    return source


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="local FFmpeg tools required")
@pytest.mark.parametrize("audio_seconds", [1.0, 1.02])
def test_import_renders_actual_picture_audio_and_timed_caption(tmp_path, audio_seconds):
    source = real_task(tmp_path, audio_seconds)
    dest = tmp_path / "project"
    assert cli.main(["production", "import-mpt", str(source), str(dest), "--render"]) == 0
    timeline = Timeline.model_validate_json((dest / "timeline.json").read_bytes())
    assert [(c.text, c.start_ms, c.duration_ms) for c in timeline.captions()] == [("Tick.", 200, 600)]
    receipt = moneyprinter.verify_output(dest / "output.mp4", timeline)
    assert (receipt["width"], receipt["height"], receipt["video_codec"], receipt["audio_codec"]) == (
        320,
        240,
        "h264",
        "aac",
    )


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="local FFmpeg tools required")
@pytest.mark.parametrize("audio_seconds", [0.68, 1.10])
def test_import_rejects_missing_or_truncated_narration(tmp_path, audio_seconds):
    source = real_task(tmp_path, audio_seconds)
    dest = tmp_path / "project"
    with pytest.raises(ValueError, match="one frame"):
        moneyprinter.import_task(source, dest, 1, False)
    assert not dest.exists()


@pytest.mark.parametrize("wrong_name", ["combined-2.mp4", "audio.mp3"])
def test_import_rejects_a_wav_named_like_supported_media(task, tmp_path, wrong_name):
    with wave.open(str(task / wrong_name), "wb") as stream:
        stream.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        stream.writeframes(bytes(16000))
    with pytest.raises(ValueError, match="MP[34]"):
        moneyprinter.import_task(task, tmp_path / "project", 2, False)
    assert not (tmp_path / "project").exists()


def test_concurrent_imports_publish_one_whole_project(task, tmp_path, monkeypatch):
    destination = tmp_path / "project"
    both_ready = Barrier(2)
    publish = moneyprinter._publish_project

    def simultaneous(staged, dest):
        both_ready.wait(timeout=10)
        publish(staged, dest)

    monkeypatch.setattr(moneyprinter, "_publish_project", simultaneous)

    def attempt():
        try:
            return moneyprinter.import_task(task, destination, 2, False)
        except ValueError as exc:
            assert "new output folder" in str(exc)
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        imports = [pool.submit(attempt) for _ in range(2)]
        winners = [outcome for future in imports if (outcome := future.result()) is not None]
    assert len(winners) == 1
    assert Timeline.model_validate_json((destination / "timeline.json").read_bytes()) == winners[0]
    assert not list(tmp_path.glob(".studio-mpt-*"))


def test_a_newly_created_empty_destination_keeps_its_inode(task, tmp_path, monkeypatch):
    destination = tmp_path / "project"
    publish = moneyprinter._publish_project
    original = []

    def after_external_creation(staged, dest):
        dest.mkdir()
        original.append(dest.stat())
        publish(staged, dest)

    monkeypatch.setattr(moneyprinter, "_publish_project", after_external_creation)
    with pytest.raises(ValueError, match="new output folder"):
        moneyprinter.import_task(task, destination, 2, False)
    assert destination.stat().st_ino == original[0].st_ino
    assert not list(destination.iterdir())


@pytest.mark.parametrize("failure", ["missing", "late cue", "overlapping", "missing narration", "failed render"])
def test_import_does_not_publish_partial_project(task, tmp_path, monkeypatch, failure):
    if failure == "missing":
        (task / "combined-2.mp4").unlink()
    elif failure == "missing narration":
        (task / "audio.mp3").unlink()
    elif failure == "late cue":
        (task / "subtitle.srt").write_text("1\n00:00:00,000 --> 00:01:00,000\nLate.")
    elif failure == "overlapping":
        (task / "subtitle.srt").write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nFirst.\n\n2\n00:00:00,500 --> 00:00:01,000\nSecond."
        )
    else:

        def fail(*args):
            raise RenderError("failed")

        monkeypatch.setattr(moneyprinter, "render", fail)
    dest = tmp_path / "studio"
    assert cli.main(["production", "import-mpt", str(task), str(dest), "--variant", "2", "--render"]) == 1
    assert not dest.exists() and not list(tmp_path.glob(".studio-mpt-*"))
