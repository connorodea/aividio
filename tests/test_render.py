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


def _motion_filter(motion, canvas):
    tl = Timeline(width=canvas[0], height=canvas[1], duration_ms=2000, assets=[], items=[])
    clip = VisualClip(asset_id="still", start_ms=0, duration_ms=2000, motion=motion)
    cmd = _segment_cmd(tl, clip, Path("still.png"), "image", 60, Path("out.mp4"), "png_pipe")
    return cmd[cmd.index("-vf") + 1]


@pytest.mark.parametrize(
    ("motion", "zoom"),
    [("none", "1"), ("zoom_in", "1+0.1499999999999999*on/59"), ("zoom_out", "1.15-0.1499999999999999*on/59")],
)
def test_legacy_vertical_motion_filters_are_byte_identical(motion, zoom):
    assert _motion_filter(motion, (1080, 1920)) == (
        "scale=2160:3840:force_original_aspect_ratio=increase,crop=2160:3840,"
        f"zoompan=z='{zoom}':d=60:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s=1080x1920:fps=30,"
        "setsar=1,setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv"
    )


@pytest.mark.parametrize(
    ("motion", "zoom", "x"),
    [
        ("push_in", "1+0.06*(0.5-0.5*cos(PI*on/59))", "iw/2-(iw/zoom/2)"),
        ("pull_out", "1.06-0.06*(0.5-0.5*cos(PI*on/59))", "iw/2-(iw/zoom/2)"),
        ("pan_left", "1.08", "(iw-iw/zoom)*(0.75-0.5*(0.5-0.5*cos(PI*on/59)))"),
        ("pan_right", "1.08", "(iw-iw/zoom)*(0.25+0.5*(0.5-0.5*cos(PI*on/59)))"),
        ("parallax", "1+0.06*(0.5-0.5*cos(PI*on/59))", "(iw-iw/zoom)*(0.5-0.15*(0.5-0.5*cos(PI*on/59)))"),
    ],
)
def test_new_motion_filters_prescale_and_ease(motion, zoom, x):
    assert _motion_filter(motion, (1920, 1080)) == (
        "scale=3840:2160:force_original_aspect_ratio=increase,crop=3840:2160,"
        f"zoompan=z='{zoom}':d=60:x='{x}':y='ih/2-(ih/zoom/2)':s=1920x1080:fps=30,"
        "setsar=1,setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv"
    )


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

    tpl = get_template("karaoke")
    providers = build_providers(Settings(), tpl)
    assert providers.tts.wpm == tpl.tts_words_per_minute
    run_pipeline("Why cats purr", tmp_path, providers, Settings(), template=tpl)
    tl = Timeline.model_validate_json((tmp_path / "timeline.json").read_text())
    assert tl.caption_style == tpl.caption_style
    assert max(len(c.text.split()) for c in tl.captions()) <= 3  # 2 per cue, short cues merge
    assert [v.motion for v in tl.visuals()][:3] == ["zoom_in", "zoom_in", "zoom_out"]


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
    assert len(tl.visuals()) == len(script["sentences"]) == len(json.loads((tmp_path / "media.json").read_text()))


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
