import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from tests.director_fixtures import ToneTTS
from video_studio.config import Settings
from video_studio.pipeline import Providers, run_pipeline
from video_studio.providers.base import MediaResult
from video_studio.providers.offline import DeterministicScriptProvider, EspeakTTS, ProceduralMediaProvider
from video_studio.render import _segment_cmd, probe, render, verify_output
from video_studio.timeline import Asset, AudioClip, Caption, Provenance, Timeline, VisualClip

pytestmark = pytest.mark.render

NEW_MOTIONS = ("push_in", "pull_out", "pan_left", "pan_right", "parallax")


@pytest.mark.parametrize("field", ["source_start_ms", "source_offset_ms", "offset_ms"])
def test_visual_clip_source_offset_contract(field):
    clip = {"type": "visual", "asset_id": "footage", "start_ms": 0, "duration_ms": 1000}
    payload = {
        "duration_ms": 1000,
        "assets": [
            {
                "id": "footage",
                "kind": "video",
                "path": "shot.mp4",
                "sha256": "a" * 64,
                "provenance": {"source": "upload", "license": "user"},
            }
        ],
        "items": [clip],
    }
    legacy = Timeline.model_validate_json(json.dumps(payload)).model_dump_json()
    clip[field] = 0
    assert Timeline.model_validate_json(json.dumps(payload)).model_dump_json() == legacy
    for value in (250, -1, False, "0", None):
        clip[field] = value
        with pytest.raises(ValueError, match="zero source offset"):
            Timeline.model_validate_json(json.dumps(payload))


@pytest.mark.parametrize(
    ("motion", "start_zoom", "end_zoom", "start_anchor", "end_anchor"),
    [
        (None, 1, 1.15, 0.5, 0.5),  # Omitted in an existing timeline or a new default clip.
        ("zoom_in", 1, 1.15, 0.5, 0.5),
        ("zoom_out", 1.15, 1, 0.5, 0.5),
        ("push_in", 1, 1.06, 0.5, 0.5),
        ("pull_out", 1.06, 1, 0.5, 0.5),
        ("pan_left", 1.08, 1.08, 0.75, 0.25),
        ("pan_right", 1.08, 1.08, 0.25, 0.75),
        ("parallax", 1, 1.06, 0.5, 0.35),
        ("none", 1, 1, 0.5, 0.5),
    ],
)
def test_still_camera_tracks_subpixel_position(tmp_path, motion, start_zoom, end_zoom, start_anchor, end_anchor):
    # Track an off-centre landmark in the encoded pixels on both axes. A centred
    # marker would hide the staircase in a centred zoom.
    import numpy as np
    from PIL import Image

    w, h, fps, frames = 320, 240, 24, 96
    x, y = 76, 67
    yy, xx = np.mgrid[:h, :w]
    marker = 245 * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / 48)
    src = tmp_path / "landmark.png"
    Image.fromarray(marker.astype("uint8")).save(src)
    tl = Timeline(width=w, height=h, fps=fps, duration_ms=4000, assets=[], items=[])
    clip = VisualClip(asset_id="still", start_ms=0, duration_ms=4000, **({"motion": motion} if motion else {}))
    out = tmp_path / "camera.mp4"
    cmd = _segment_cmd(tl, clip, src, "image", frames, out, "png_pipe")
    subprocess.run(cmd, check=True, capture_output=True)
    decoded = subprocess.check_output(
        [cmd[0], "-v", "error", "-i", str(out), "-f", "rawvideo", "-pix_fmt", "gray", "-"]
    )
    pixels = np.frombuffer(decoded, dtype="uint8").reshape(frames, h, w)
    weights = np.maximum(pixels.astype(np.int16) - 12, 0)
    mass = weights.sum(axis=(1, 2))
    points = np.column_stack(((weights * xx).sum(axis=(1, 2)) / mass, (weights * yy).sum(axis=(1, 2)) / mass))

    for p, zoom, anchor in [(points[0], start_zoom, start_anchor), (points[-1], end_zoom, end_anchor)]:
        expected = (x * zoom - w * (zoom - 1) * anchor, y * zoom - h * (zoom - 1) / 2)
        np.testing.assert_allclose(p, expected, atol=0.35)
    # Whole-pixel jumps show up as abrupt changes in velocity at this slow speed.
    assert np.max(np.abs(np.diff(points, n=2, axis=0))) < 0.24
    if motion == "none":
        assert np.max(np.abs(points - points[0])) < 0.12


@pytest.mark.parametrize(("suffix", "demuxer"), [("jpg", "jpeg_pipe"), ("webp", "webp_pipe")])
def test_single_frame_still_keeps_first_view(tmp_path, suffix, demuxer):
    from PIL import Image, ImageDraw

    # A one-frame edit must show the starting crop, even for a pull-out that
    # begins zoomed in. Cover both non-PNG formats and the upper FPS limit.
    image = Image.new("RGB", (640, 240))
    ImageDraw.Draw(image).rectangle((183, 112, 199, 128), fill="white")
    src = tmp_path / f"marker.{suffix}"
    image.save(src)
    tl = Timeline(width=320, height=240, fps=60, duration_ms=17, assets=[], items=[])
    clip = VisualClip(asset_id="still", start_ms=0, duration_ms=17, motion="zoom_out")
    out = tmp_path / "first.mp4"
    cmd = _segment_cmd(tl, clip, src, "image", 1, out, demuxer)
    subprocess.run(cmd, check=True, capture_output=True)
    raw = subprocess.check_output([cmd[0], "-v", "error", "-i", str(out), "-pix_fmt", "gray", "-f", "rawvideo", "-"])
    assert len(raw) == tl.width * tl.height
    # Fitting the wide image puts the marker at x=31. The 1.15x initial
    # zoom moves it to x=12. An accidental end view leaves this pixel black.
    assert raw[120 * tl.width + 12] > 200


@pytest.fixture(scope="module", params=[(1920, 1080), (1080, 1920)], ids=["landscape", "vertical"])
def motion_assets(request, tmp_path_factory):
    width, height = request.param
    root = tmp_path_factory.mktemp("motion_assets")
    image = ProceduralMediaProvider().fetch("camera motion", 0, root, width, height)
    audio = ToneTTS(speed=1, base_wpm=60).synthesize("two seconds", root / "audio.wav")
    assets = [
        Asset(
            id="still",
            kind="image",
            path=image.path.name,
            sha256=hashlib.sha256(image.path.read_bytes()).hexdigest(),
            provenance=image.provenance,
        ),
        Asset(
            id="tone",
            kind="audio",
            path=audio.name,
            sha256=hashlib.sha256(audio.read_bytes()).hexdigest(),
            provenance=Provenance(source="test", license="generated"),
        ),
    ]
    return (width, height), root, assets


@pytest.mark.parametrize("motion", NEW_MOTIONS)
def test_new_motion_renders_two_second_mp4(tmp_path, motion_assets, motion):
    (width, height), root, assets = motion_assets
    tl = Timeline(
        width=width,
        height=height,
        duration_ms=2000,
        assets=assets,
        items=[
            VisualClip(asset_id="still", start_ms=0, duration_ms=2000, motion=motion),
            AudioClip(asset_id="tone", start_ms=0, duration_ms=2000),
            Caption(text="Camera motion", start_ms=500, duration_ms=1000),
        ],
    )
    out = render(tl, root, tmp_path / "work", tmp_path / f"{motion}-{width}x{height}.mp4", timeout_s=60)
    summary = verify_output(out, tl)  # ffprobe checks dimensions, H.264, yuv420p, AAC and a 150 ms tolerance.
    assert abs(summary["duration_ms"] - 2000) <= 150


class LandscapeVideoMedia:
    """Short landscape clips, so the renderer must crop to portrait and loop to fill each scene."""

    name = "test-video"

    def fetch(self, query: str, index: int, out_dir: Path, width: int, height: int) -> MediaResult:
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"clip_{index}.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=640x360:rate=25:duration=1.5",
                "-pix_fmt",
                "yuv420p",
                str(path),
            ],
            check=True,
        )
        return MediaResult(path=path, kind="video", provenance=Provenance(source="test", license="generated"))


def test_pipeline_with_video_clips(tmp_path):
    providers = Providers(script=DeterministicScriptProvider(), media=LandscapeVideoMedia(), tts=EspeakTTS())
    summary = run_pipeline("Why bees matter", tmp_path, providers, Settings())
    assert (summary["width"], summary["height"]) == (1080, 1920)
    info = probe(tmp_path / "output.mp4")
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert int(v["nb_frames"]) == round(summary["duration_ms"] * 30 / 1000)


def test_pipeline_resumes_without_redoing_stages(tmp_path):
    calls = []

    class CountingScript(DeterministicScriptProvider):
        def generate(self, topic):
            calls.append(topic)
            return super().generate(topic)

    providers = Providers(script=CountingScript(), media=LandscapeVideoMedia(), tts=EspeakTTS())
    run_pipeline("Why bees matter", tmp_path, providers, Settings())
    first = (tmp_path / "output.mp4").stat().st_mtime_ns
    run_pipeline("Why bees matter", tmp_path, providers, Settings())
    assert calls == ["Why bees matter"]
    assert (tmp_path / "output.mp4").stat().st_mtime_ns == first


def test_progress_is_monotonic_and_completes(tmp_path):
    seen: list[tuple[float, str]] = []
    providers = Providers(script=DeterministicScriptProvider(), media=LandscapeVideoMedia(), tts=EspeakTTS())
    run_pipeline(
        "Why owls hunt at night", tmp_path, providers, Settings(), on_progress=lambda f, d: seen.append((f, d))
    )
    fractions = [f for f, _ in seen]
    assert fractions == sorted(fractions)
    assert fractions[-1] == 1.0
    assert any(d.startswith("render: encoding") for _, d in seen)
    assert any(0.3 < f < 0.95 for f in fractions)


def test_template_drives_timeline(tmp_path):
    from video_studio.pipeline import build_providers
    from video_studio.templates import get_template
    from video_studio.timeline import Timeline

    settings = Settings(
        _env_file=None,
        tts_provider="espeak",
        script_provider="deterministic",
        media_provider="procedural",
        pipeline="legacy",
        research="off",
        caption_timing="estimate",
    )
    tpl = get_template("karaoke")
    providers = build_providers(settings, tpl)
    assert isinstance(providers.tts, EspeakTTS)
    assert providers.tts.wpm == tpl.tts_words_per_minute
    run_pipeline("Why cats purr", tmp_path, providers, settings, template=tpl)
    tl = Timeline.model_validate_json((tmp_path / "timeline.json").read_text())
    assert tl.caption_style == tpl.caption_style
    assert max(len(c.text.split()) for c in tl.captions()) <= 3  # 2 per cue, short cues merge
    assert [v.motion for v in tl.visuals()][:3] == ["zoom_in", "zoom_in", "zoom_out"]


def test_template_drives_timeline_ignores_env_tts_provider(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("VS_TTS_PROVIDER=fish_audio\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("VS_TTS_PROVIDER", "deepgram")
    out_dir = tmp_path / "run"
    out_dir.mkdir()
    test_template_drives_timeline(out_dir)


def test_whisper_caption_timing_uses_aligned_words(tmp_path, monkeypatch):
    from video_studio import pipeline
    from video_studio.align import Word
    from video_studio.timeline import Timeline

    class FakeAligner:
        calls = 0

        def words(self, wav_path):
            FakeAligner.calls += 1
            spans = json.loads((tmp_path / "narration.json").read_text())["spans"]
            sentences = json.loads((tmp_path / "script.json").read_text())["sentences"]
            out = []
            for (start, dur), sentence in zip(spans, sentences, strict=True):
                toks = sentence.split()
                step = dur // len(toks)
                out += [Word(t, start + i * step + 7, start + (i + 1) * step) for i, t in enumerate(toks)]
            return out

    monkeypatch.setitem(pipeline._ALIGNERS, "fake", FakeAligner())
    settings = Settings(caption_timing="whisper", whisper_model="fake")
    providers = Providers(script=DeterministicScriptProvider(), media=LandscapeVideoMedia(), tts=EspeakTTS())
    run_pipeline("Why stars twinkle", tmp_path, providers, settings)
    tl = Timeline.model_validate_json((tmp_path / "timeline.json").read_text())
    assert FakeAligner.calls == 1 and (tmp_path / "words.json").exists()
    assert tl.captions()[1].start_ms % 1 == 0 and any(c.start_ms % 10 == 7 for c in tl.captions())


def test_max_duration_truncates_script_media_and_narration(tmp_path):
    from video_studio.timeline import Timeline

    providers = Providers(script=DeterministicScriptProvider(), media=LandscapeVideoMedia(), tts=EspeakTTS())
    summary = run_pipeline("Why stars twinkle", tmp_path, providers, Settings(), max_duration_ms=8000)
    assert summary["duration_ms"] <= 8000
    script = json.loads((tmp_path / "script.json").read_text())
    assert script["truncated_to_ms"] == 8000 and 1 <= len(script["sentences"]) < 6
    tl = Timeline.model_validate_json((tmp_path / "timeline.json").read_text())
    assert (
        len({v.asset_id for v in tl.visuals()})
        == len(script["sentences"])
        == len(json.loads((tmp_path / "media.json").read_text()))
    )


def test_max_duration_keeps_at_least_one_sentence(tmp_path):
    providers = Providers(script=DeterministicScriptProvider(), media=LandscapeVideoMedia(), tts=EspeakTTS())
    run_pipeline("Why stars twinkle", tmp_path, providers, Settings(), max_duration_ms=1)
    assert len(json.loads((tmp_path / "script.json").read_text())["sentences"]) == 1


class MixedColourMedia(LandscapeVideoMedia):
    """Scene 1 is an HDR-tagged clip (bt2020 / PQ), as some Pexels videos are; the rest are SDR."""

    def fetch(self, query, index, out_dir, width, height):
        result = super().fetch(query, index, out_dir, width, height)
        if index == 1:
            hdr = result.path.with_name(f"hdr_{index}.mp4")
            subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(result.path), "-c:v", "libx264",
                 "-color_primaries", "bt2020", "-color_trc", "smpte2084", "-colorspace", "bt2020nc", str(hdr)],
                check=True,
            )  # fmt: skip
            return MediaResult(path=hdr, kind="video", provenance=result.provenance)
        return result


def test_hdr_clip_does_not_drop_later_captions(tmp_path):
    """Regression: a differently tagged segment re-initialised the final filter graph and lost later captions."""
    from video_studio.timeline import Timeline

    providers = Providers(script=DeterministicScriptProvider(), media=MixedColourMedia(), tts=EspeakTTS())
    run_pipeline("Why bees matter", tmp_path, providers, Settings())
    tl = Timeline.model_validate_json((tmp_path / "timeline.json").read_text())
    last = tl.captions()[-1]
    ts = (last.start_ms + last.duration_ms / 2) / 1000
    band = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", f"{ts:.3f}", "-i", str(tmp_path / "output.mp4"), "-frames:v", "1",
         "-vf", f"crop={tl.width}:200:0:{int(tl.height * 0.72) - 100},format=gray", "-f", "rawvideo", "-"],
        capture_output=True,
        check=True,
    ).stdout  # fmt: skip
    assert sum(1 for b in band if b > 240) > 5000  # white caption text is drawn (about 400 without it)
    for seg in sorted((tmp_path / "work").glob("seg_*.mp4")):
        v = next(s for s in probe(seg)["streams"] if s["codec_type"] == "video")
        assert (v.get("color_transfer"), v.get("color_primaries")) == ("bt709", "bt709"), seg.name


@pytest.mark.parametrize(("configured", "expected"), [(0, "1"), (3, "3")])
def test_filter_and_codec_threads_share_the_worker_limit(monkeypatch, configured, expected):
    from video_studio import config
    from video_studio.render import _threads

    monkeypatch.setattr(config, "get_settings", lambda: Settings(render_threads=configured))
    options = _threads()
    assert dict(zip(options[::2], options[1::2], strict=True)) == {
        "-threads": expected,
        "-filter_threads": expected,
        "-filter_complex_threads": expected,
    }


def test_ffmpeg_cpu_cap_allows_every_core_for_the_wall_timeout(monkeypatch):
    from video_studio.render import cpu_seconds

    monkeypatch.setattr("os.cpu_count", lambda: 4)
    assert cpu_seconds(900) == 3600
    monkeypatch.setattr("os.cpu_count", lambda: None)
    assert cpu_seconds(900) == 900


def test_pipeline_with_caption_style_and_tenant_font(tmp_path):
    """A job's caption_style replaces the template's static captions with the style's animated overlay track."""
    from PIL import Image

    from tests.caption_font_fixtures import TTF
    from video_studio.pipeline import CaptionChoice
    from video_studio.providers.offline import ProceduralMediaProvider

    providers = Providers(script=DeterministicScriptProvider(), media=ProceduralMediaProvider(), tts=EspeakTTS())
    choice = CaptionChoice(style="headline", font_id="blocks", font_name="Blocks", font_file=TTF, font_sha256="x")
    summary = run_pipeline("Why bees matter", tmp_path, providers, Settings(), captions=choice)
    tl = json.loads((tmp_path / "timeline.json").read_text())
    assert tl["caption_preset"] == {"style": "headline", "emoji": None}
    assert (tmp_path / tl["caption_font"]["path"]).read_bytes() == TTF.read_bytes()
    info = probe(tmp_path / "output.mp4")
    codecs = {s["codec_type"]: s["codec_name"] for s in info["streams"]}
    assert codecs == {"video": "h264", "audio": "aac"}
    assert abs(float(info["format"]["duration"]) * 1000 - summary["duration_ms"]) < 150
    # headline draws a yellow box in the upper third while a caption is on screen
    cap = next(i for i in tl["items"] if i["type"] == "caption")
    frame = tmp_path / "frame.png"
    t = (cap["start_ms"] + cap["duration_ms"] / 2) / 1000
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-ss",
            f"{t:.3f}",
            "-i",
            str(tmp_path / "output.mp4"),
            "-frames:v",
            "1",
            str(frame),
        ],
        check=True,
    )
    img = Image.open(frame).convert("RGB").crop((0, 192, 1080, 960))
    yellow = sum(1 for r, g, b in img.getdata() if r > 220 and g > 180 and b < 80)
    assert yellow > 5000
