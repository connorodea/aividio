import json
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw
from pydantic import ValidationError

from tests.upload_fixtures import (
    SPEECH_WORDS,
    fake_transcriber,
    make_mislabelled_mkv,
    make_short_audio_video,
    make_video,
    needs_ffmpeg,
)
from video_studio import caption_pipeline as cp
from video_studio import edit_ops as eo
from video_studio.config import get_settings
from video_studio.pipeline import Cancelled
from video_studio.render import RenderError, probe


def test_options_defaults_and_validation():
    o = cp.CaptionOptions()
    assert (o.style, o.remove_silences, o.zoom, o.hook_title, o.language) == ("pop", True, True, True, None)
    assert cp.CaptionOptions(hook_text="  Big   news ").hook_text == "Big news"
    assert cp.CaptionOptions(hook_text="   ").hook_text is None
    for bad in ({"style": "comic-sans"}, {"silence_threshold_ms": 50}, {"language": "EN-us"}, {"hook_text": "x" * 81}):
        with pytest.raises(ValidationError):
            cp.CaptionOptions(**bad)


@pytest.mark.parametrize(
    ("size", "center", "expected"),
    [
        ((1920, 1080, 0.5), None, (608, 1080, 656, 0)),
        ((1920, 1080, 0.0), None, (608, 1080, 0, 0)),
        ((1920, 1080, 1.0), None, (608, 1080, 1312, 0)),
        ((1080, 1920, 0.5), None, (1080, 1920, 0, 0)),
        ((1080, 2400, 0.5), None, (1080, 1920, 0, 192)),
        ((641, 361, 0.5), None, (202, 360, 220, 0)),
    ],
)
def test_crop_rect_is_9_by_16_and_inside_the_frame(size, center, expected):
    w, h, x, y = cp.crop_rect(*size)
    assert (w, h, x, y) == expected
    assert w % 2 == 0 and h % 2 == 0 and x + w <= size[0] and y + h <= size[1]


def test_first_sentence():
    assert cp.first_sentence("Hi, I'm Scott. Growing up I saw it.") == "Hi, I'm Scott"
    assert cp.first_sentence("one two three four five six seven eight nine ten") == (
        "one two three four five six seven eight…"
    )
    assert cp.first_sentence("Why does this happen? Because.") == "Why does this happen?"


def test_hook_text_uses_provider_and_falls_back():
    settings = SimpleNamespace(script_provider="deterministic", openrouter_api_key="")
    ok = SimpleNamespace(generate=lambda prompt: SimpleNamespace(title='"The one habit that matters"'))
    assert cp.hook_text("Hello there. More.", settings, ok) == "The one habit that matters"

    def boom(prompt):
        raise RuntimeError("provider down")

    assert cp.hook_text("Hello there. More.", settings, SimpleNamespace(generate=boom)) == "Hello there"
    assert cp.hook_text("Hello there. More.", settings) == "Hello there"


def test_skin_center_finds_an_off_centre_face():
    img = Image.new("RGB", (320, 180), (40, 60, 90))
    ImageDraw.Draw(img).ellipse([30, 20, 110, 120], fill=(224, 172, 140))
    centre, share = cp.skin_center_x(img)
    assert 0.15 < centre < 0.30 and share > 0.05
    assert cp.skin_center_x(Image.new("RGB", (320, 180), (20, 120, 30))) is None


def test_filtergraph_cuts_both_streams_with_the_same_edl():
    edl = eo.Edl(5000, (eo.Segment(100, 1500, 0), eo.Segment(2600, 3900, 1400)), ())
    graph = cp.build_filtergraph(edl, (202, 360, 220, 0), "1+between(it,1,2)*0.1")
    assert graph.count("trim=start=") == 4  # trim + atrim per segment
    assert "trim=start=0.100:end=1.500" in graph and "atrim=start=2.600:end=3.900" in graph
    assert "concat=n=2:v=1:a=1" in graph and "crop=202:360:220:0" in graph and "zoompan" in graph
    assert "[vout]" in graph and "[aout]" in graph
    assert "zoompan" not in cp.build_filtergraph(edl, (202, 360, 220, 0), None)


def test_output_timeline_is_valid_and_clamped():
    edl = eo.Edl(5000, (eo.Segment(0, 2000, 0),), ())
    pages = [
        cp.cs.Page((eo.Word("hi", 0, 500),), 0, 900),
        cp.cs.Page((eo.Word("bye", 1500, 1900),), 1500, 2600),
    ]
    tl = cp.output_timeline(edl, pages, cp.cs.get_style("pop"), "a" * 64)
    assert tl.duration_ms == 2000 and len(tl.captions()) == 2
    assert tl.captions()[-1].start_ms + tl.captions()[-1].duration_ms == 2000


@needs_ffmpeg
@pytest.mark.render
def test_pipeline_renders_a_tightened_captioned_vertical_short(tmp_path):
    source = make_video(tmp_path / "talk.mp4", 4.0, "640x360")
    transcriber = fake_transcriber()
    stages: list[str] = []
    progress: list[float] = []
    summary = cp.run_caption_pipeline(
        source,
        "mov",
        "b" * 64,
        tmp_path / "job",
        get_settings(),
        cp.CaptionOptions(style="highlight", hook_text="Hello hook"),
        transcriber=transcriber,
        on_stage=stages.append,
        on_progress=lambda f, _d: progress.append(f),
    )
    assert stages == list(cp.STAGES)
    assert progress == sorted(progress) and progress[-1] == 1.0
    assert transcriber.calls[0][1] is None and transcriber.calls[0][2] is True
    job = tmp_path / "job"
    info = probe(job / "output.mp4")
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert (v["width"], v["height"]) == (1080, 1920)
    assert any(s["codec_type"] == "audio" for s in info["streams"])
    duration_ms = float(info["format"]["duration"]) * 1000
    assert duration_ms < 4000 - 600  # the 1.1 s pause (and lead/tail) were cut
    assert summary["removed_ms"] > 600 and summary["cuts"] >= 1 and summary["kind"] == "upload"
    assert summary["hook"] == "Hello hook" and summary["language"] == "en"
    speakers = json.loads((job / "speakers.json").read_text())
    assert summary["speakers"] == speakers["speakers"] >= 1 and len(speakers["labels"]) == len(SPEECH_WORDS)
    srt = (job / "captions.srt").read_text()
    assert "Hello" in srt and "fast!" in srt
    assert (job / "captions.vtt").read_text().startswith("WEBVTT\n\n00:00:")
    transcript = json.loads((job / "transcript.json").read_text())
    assert transcript["language"] == "en" and len(transcript["words"]) == summary["words"]
    assert transcript["speakers"] >= 1 and {w["speaker"] for w in transcript["words"]} <= set(speakers["labels"])
    assert " ".join(t["text"] for t in transcript["turns"]) == " ".join(w["text"] for w in transcript["words"])
    edl = json.loads((job / "edl.json").read_text())
    assert any(r["reason"] == "silence" for r in edl["removals"])
    timeline = json.loads((job / "timeline.json").read_text())
    assert timeline["width"] == 1080 and abs(timeline["duration_ms"] - summary["duration_ms"]) <= 150

    # A second run resumes: nothing is transcribed again.
    cp.run_caption_pipeline(
        source, "mov", "b" * 64, job, get_settings(), cp.CaptionOptions(style="highlight"), transcriber=transcriber
    )
    assert len(transcriber.calls) == 1


@needs_ffmpeg
@pytest.mark.render
def test_pipeline_with_everything_off_keeps_full_length(tmp_path):
    source = make_video(tmp_path / "talk.webm", 3.0, "320x240", "webm")
    opts = cp.CaptionOptions(style="sweep", remove_silences=False, remove_fillers=False, zoom=False, hook_title=False)
    words = [w for w in SPEECH_WORDS if w.end_ms < 3000]
    summary = cp.run_caption_pipeline(
        source, "matroska", "c" * 64, tmp_path / "job", get_settings(), opts, transcriber=fake_transcriber(words)
    )
    assert summary["removed_ms"] == 0 and summary["zooms"] == 0 and summary["hook"] is None
    assert abs(summary["duration_ms"] - 3000) <= 150


def test_pipeline_honours_cancellation(tmp_path):
    with pytest.raises(Cancelled):
        cp.run_caption_pipeline(
            tmp_path / "missing.mp4", "mov", "d" * 64, tmp_path / "job", get_settings(), cp.CaptionOptions(),
            is_cancelled=lambda: True,
        )  # fmt: skip


def test_missing_asr_extra_is_a_clear_error(monkeypatch):
    import importlib.util

    from video_studio.render import RenderError

    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None if name == "faster_whisper" else real(name))
    with pytest.raises(RenderError, match="asr extra"):
        cp.whisper_transcriber(get_settings())


class _StopAfterTranscribe(Exception):
    pass


def _wav_seconds(path) -> float:
    import wave

    with wave.open(str(path)) as w:
        return w.getnframes() / w.getframerate()


@needs_ffmpeg
@pytest.mark.render
def test_patched_duration_mkv_is_read_only_up_to_its_probed_length(tmp_path):
    """A 200 s MKV whose header claims 30 s passes a 30 s cap; every read of it must stop at 30 s."""
    source = make_mislabelled_mkv(tmp_path / "long.mkv", real_s=200, claimed_s=30, patch_tags=True)
    assert abs(float(probe(source)["format"]["duration"]) - 30) < 0.5
    heard: list[float] = []

    def transcriber(wav, _lang, _keep):
        heard.append(_wav_seconds(wav))
        raise _StopAfterTranscribe

    with pytest.raises(_StopAfterTranscribe):
        cp.run_caption_pipeline(
            source, "matroska", "e" * 64, tmp_path / "job", get_settings(), cp.CaptionOptions(), transcriber=transcriber
        )
    assert heard and heard[0] <= 30.5, f"extracted {heard[0]:.1f} s of audio from a source probed as 30 s"


@needs_ffmpeg
@pytest.mark.render
def test_source_shorter_than_its_header_fails_with_a_clear_error(tmp_path):
    source = make_mislabelled_mkv(tmp_path / "short.mkv", real_s=4, claimed_s=30)
    with pytest.raises(RenderError, match="video track lasts 4.0 s"):
        cp.run_caption_pipeline(
            source, "matroska", "f" * 64, tmp_path / "job", get_settings(), cp.CaptionOptions(),
            transcriber=fake_transcriber(),
        )  # fmt: skip


@needs_ffmpeg
@pytest.mark.render
def test_source_whose_every_header_lies_is_still_refused(tmp_path):
    """Stream tags patched to agree with the 30 s header: only reading the video shows it lasts 4 s."""
    source = make_mislabelled_mkv(tmp_path / "short.mkv", real_s=4, claimed_s=30, patch_tags=True)
    with pytest.raises(RenderError, match="video track lasts 4.0 s and its audio 4.0 s"):
        cp.run_caption_pipeline(
            source, "matroska", "f" * 64, tmp_path / "job", get_settings(), cp.CaptionOptions(),
            transcriber=fake_transcriber(),
        )  # fmt: skip


@needs_ffmpeg
@pytest.mark.render
def test_audio_that_ends_before_the_video_is_padded_with_silence(tmp_path):
    """11.4 s of video with 9.5 s of audio (a normal export): the gap is silence and the short keeps its length."""
    source = make_short_audio_video(tmp_path / "talk.mp4", video_s=11.4, audio_s=9.5)
    heard: list[float] = []
    transcriber = fake_transcriber()

    def listen(wav, lang, keep):
        heard.append(_wav_seconds(wav))
        return transcriber(wav, lang, keep)

    opts = cp.CaptionOptions(remove_silences=False, remove_fillers=False, zoom=False, hook_title=False)
    summary = cp.run_caption_pipeline(
        source, "mov", "9" * 64, tmp_path / "job", get_settings(), opts, transcriber=listen
    )
    assert heard and abs(heard[0] - 11.4) < 0.1
    info = probe(tmp_path / "job" / "output.mp4")
    audio = next(s for s in info["streams"] if s["codec_type"] == "audio")
    assert abs(float(info["format"]["duration"]) - 11.4) < 0.15 and abs(summary["duration_ms"] - 11_400) <= 150
    assert abs(float(audio["duration"]) - 11.4) < 0.15


@needs_ffmpeg
def test_extract_audio_keeps_a_late_track_on_the_video_timeline(tmp_path):
    import subprocess
    import wave
    from array import array

    source = tmp_path / "late-audio.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=320x180:r=24:d=4",
         "-itsoffset", "1.4", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:duration=2.6",
         "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264", "-c:a", "aac", "-t", "4", str(source)],
        check=True,
    )  # fmt: skip
    wav = cp.extract_audio(source, "mov", tmp_path / "track.wav", 15, 4000)
    with wave.open(str(wav), "rb") as track:
        rate = track.getframerate()
        samples = array("h", track.readframes(track.getnframes()))
    onset = next(i for i, sample in enumerate(samples) if abs(sample) > 1000)
    assert onset / rate == pytest.approx(1.4, abs=0.05)


def test_wav_padding_appends_silence(tmp_path):
    import wave

    wav = tmp_path / "a.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(16000)
        w.writeframes(b"\x01\x00" * 16000)
    cp._pad_wav(wav, 2500)
    with wave.open(str(wav)) as w:
        assert w.getnframes() == 40000
        data = w.readframes(w.getnframes())
    assert data[:2] == b"\x01\x00" and set(data[32000:]) == {0}


def test_transcribe_timeout_scales_with_duration():
    assert cp.transcribe_timeout_s(120_000) > cp.transcribe_timeout_s(10_000) >= cp.TRANSCRIBE_TIMEOUT_BASE_S


@needs_ffmpeg
@pytest.mark.render
def test_transcription_that_overruns_its_timeout_fails_the_job(tmp_path, monkeypatch):
    import threading
    import time

    monkeypatch.setattr(cp, "TRANSCRIBE_TIMEOUT_BASE_S", 0)
    monkeypatch.setattr(cp, "TRANSCRIBE_TIMEOUT_PER_S", 0.1)
    source = make_video(tmp_path / "talk.mp4", 4.0, "320x240")
    release = threading.Event()

    def slow(_wav, _lang, _keep):
        release.wait(30)
        return list(SPEECH_WORDS), "en"

    started = time.monotonic()
    try:
        with pytest.raises(RenderError, match="speech recognition took longer than"):
            cp.run_caption_pipeline(
                source, "mov", "g" * 64, tmp_path / "job", get_settings(), cp.CaptionOptions(), transcriber=slow
            )
        # The transcriber would block for 30 s; a wide bound keeps a loaded host from failing this.
        assert time.monotonic() - started < 20
    finally:
        release.set()


class _FakeWhisper:
    def transcribe(self, _audio, **_options):
        word = SimpleNamespace(word="hello", start=0.1, end=0.5)
        return [SimpleNamespace(words=[word])], SimpleNamespace(language="en")


def _whisper_with_slow_load(monkeypatch, load):
    from video_studio.align import WhisperAligner

    settings = get_settings()
    aligner = WhisperAligner(model_factory=load)
    monkeypatch.setattr(cp, "_speech_aligner", lambda _settings: aligner)
    return settings


@needs_ffmpeg
@pytest.mark.render
def test_slow_first_model_load_does_not_spend_the_transcribe_deadline(tmp_path, monkeypatch):
    import time

    import numpy  # noqa: F401  # a first import on a cold disk must not count against the short limit below

    def load(*_args):
        time.sleep(6)
        return _FakeWhisper()

    settings = _whisper_with_slow_load(monkeypatch, load)
    monkeypatch.setattr(cp, "TRANSCRIBE_TIMEOUT_BASE_S", 0)
    monkeypatch.setattr(cp, "TRANSCRIBE_TIMEOUT_PER_S", 1.0)  # 4 s for this 4 s video, less than the load
    source = make_video(tmp_path / "talk.mp4", 4.0, "320x240")
    stages = []

    class Stop(Exception):
        pass

    def progress(_fraction, message):
        stages.append(message)
        if (tmp_path / "job" / "words.json").exists():
            raise Stop

    with pytest.raises(Stop):
        cp.run_caption_pipeline(
            source, "mov", "h" * 64, tmp_path / "job", settings, cp.CaptionOptions(), on_progress=progress
        )
    words = json.loads((tmp_path / "job" / "words.json").read_text())
    assert [w["text"] for w in words["words"]] == ["hello"]
    assert stages.index("transcribe: loading the speech model") < stages.index("transcribe: listening")


def test_model_load_past_its_own_limit_says_so(monkeypatch):
    import threading

    release = threading.Event()
    settings = _whisper_with_slow_load(monkeypatch, lambda *_: release.wait(5) and _FakeWhisper())
    monkeypatch.setattr(cp, "MODEL_LOAD_TIMEOUT_S", 0.05)
    try:
        with pytest.raises(RenderError, match="still downloading") as caught:
            cp.load_speech_model(settings)
    finally:
        release.set()
    assert "shorter video" not in str(caught.value)


def test_failed_model_load_is_a_clear_error_without_internals(monkeypatch):
    def load(*_args):
        raise OSError("connect to huggingface.co at 10.0.0.1 failed")

    settings = _whisper_with_slow_load(monkeypatch, load)
    with pytest.raises(RenderError, match="could not be loaded") as caught:
        cp.load_speech_model(settings)
    assert "10.0.0.1" not in str(caught.value)


def test_a_failed_load_can_be_tried_again(monkeypatch):
    calls = []

    def load(*_args):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("network")
        return _FakeWhisper()

    settings = _whisper_with_slow_load(monkeypatch, load)
    with pytest.raises(RenderError):
        cp.load_speech_model(settings)
    cp.load_speech_model(settings)
    assert len(calls) == 2


def test_jobs_that_arrive_during_a_load_share_one_load():
    import threading
    import time

    from video_studio.align import WhisperAligner

    calls = []

    def load(*_args):
        calls.append(1)
        time.sleep(0.1)
        return _FakeWhisper()

    aligner = WhisperAligner(model_factory=load)
    threads = [threading.Thread(target=aligner.load) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1


def test_bad_takes_option_is_independent_of_fillers():
    assert cp.CaptionOptions().remove_bad_takes is None
    opts = cp.CaptionOptions(remove_fillers=False, remove_bad_takes=True)
    assert opts.remove_bad_takes is True and opts.remove_fillers is False


def test_silence_pace_option_is_validated_and_overrides_the_threshold():
    assert cp.CaptionOptions().silence_pace is None
    assert cp.CaptionOptions(silence_pace="fast").silence_pace == "fast"
    with pytest.raises(ValidationError):
        cp.CaptionOptions(silence_pace="warp")


def test_broll_options_default_off_and_reject_unknown_layouts():
    assert cp.CaptionOptions().broll_frequency == 0
    assert cp.CaptionOptions(broll_frequency=40, broll_layout="pip-tr").broll_layout == "pip-tr"
    assert cp.CaptionOptions(broll_layout="cover").broll_layout == "full"
    assert cp.CaptionOptions(broll_layout="split_50_50").broll_layout == "split-50"
    assert cp.CaptionOptions(broll_layout="pip").broll_layout == "pip-br"
    assert cp.CaptionOptions(broll_layout_cycle=["cover", "split_50_50", "pip"]).broll_layout_cycle == [
        "full",
        "split-50",
        "pip-br",
    ]
    with pytest.raises(ValidationError):
        cp.CaptionOptions(broll_layout="spiral")
    with pytest.raises(ValidationError):
        cp.CaptionOptions(broll_frequency=101)


def test_filtergraph_overlays_broll_under_the_captions():
    edl = eo.Edl(5000, (eo.Segment(0, 3000, 0),), ())
    slots = [cp.broll.BrollSlot(1500, 2500, "mountain", "rounded", "a.mp4")]
    graph = cp.build_filtergraph(edl, (202, 360, 220, 0), None, broll_slots=slots)
    assert "[2:v]" in graph and "enable='between(t,1.500,2.500)'" in graph
    assert graph.index("[2:v]") < graph.index("[1:v]format=rgba[cap]")
    assert "[v0][cap]overlay" in graph  # captions go on top of the b-roll
    assert "[vz][cap]overlay" not in graph
    assert "[2:v]" not in cp.build_filtergraph(edl, (202, 360, 220, 0), None)


def _broll_words():
    texts = [
        "Today",
        "we",
        "talk",
        "about",
        "mountain",
        "climbing",
        "adventures",
        "and",
        "ocean",
        "swimming",
        "journeys",
    ]
    return [eo.Word(t, 300 + i * 300, 300 + i * 300 + 250) for i, t in enumerate(texts)]


@needs_ffmpeg
@pytest.mark.render
def test_pipeline_inserts_broll_and_records_credits(tmp_path):
    from video_studio.providers.base import MediaResult
    from video_studio.timeline import Provenance

    source = make_video(tmp_path / "talk.mp4", 4.0, "640x360")
    clip = make_video(tmp_path / "stock.mp4", 3.0, "320x240")
    asked: list[str] = []

    def fetch(query, index, out_dir):
        asked.append(query)
        return MediaResult(clip, "video", Provenance(source="pexels", license="Pexels License", author="Ann"))

    opts = cp.CaptionOptions(
        style="pop", remove_silences=False, remove_fillers=False, zoom=False, hook_title=False, broll_frequency=60
    )
    job = tmp_path / "job"
    summary = cp.run_caption_pipeline(
        source,
        "mov",
        "d" * 64,
        job,
        get_settings(),
        opts,
        transcriber=fake_transcriber(_broll_words()),
        broll_fetch=fetch,
    )
    assert asked and summary["broll"] == len(asked)
    saved = json.loads((job / "broll.json").read_text())
    assert saved["credits"][0]["license"] == "Pexels License" and saved["slots"][0]["path"] == str(clip)
    tl_data = json.loads((job / "timeline.json").read_text())
    broll_assets = [a for a in tl_data["assets"] if a["id"].startswith("broll_")]
    assert len(broll_assets) == len(asked)
    assert broll_assets[0]["provenance"]["source"] == "pexels"
    assert broll_assets[0]["provenance"]["license"] == "Pexels License"
    assert broll_assets[0]["provenance"]["author"] == "Ann"
    manifest = json.loads((job / "broll_manifest.json").read_text())
    assert manifest["insert_count"] == len(asked)
    info = probe(job / "output.mp4")
    assert any(s["codec_type"] == "audio" for s in info["streams"])

    # Resuming does not search or download again.
    cp.run_caption_pipeline(
        source,
        "mov",
        "d" * 64,
        job,
        get_settings(),
        opts,
        transcriber=fake_transcriber(_broll_words()),
        broll_fetch=fetch,
    )
    assert len(asked) == summary["broll"]


def test_manual_broll_option_validates_and_needs_no_frequency():
    opts = cp.CaptionOptions(broll_manual=[{"start_ms": 1000, "end_ms": 3000, "query": "sea", "layout": "pip-tr"}])
    assert opts.broll_frequency == 0 and opts.broll_manual[0].layout == "pip-tr"
    with pytest.raises(ValueError):
        cp.CaptionOptions(broll_manual=[{"start_ms": 3000, "end_ms": 1000, "query": "sea"}])
    with pytest.raises(ValueError):
        cp.CaptionOptions(broll_manual=[{"start_ms": 1000, "end_ms": 3000, "query": "sea", "layout": "spiral"}])


@needs_ffmpeg
@pytest.mark.render
def test_pipeline_places_manual_broll_at_the_given_times(tmp_path):
    from video_studio.providers.base import MediaResult
    from video_studio.timeline import Provenance

    source = make_video(tmp_path / "talk.mp4", 4.0, "640x360")
    clip = make_video(tmp_path / "stock.mp4", 3.0, "320x240")
    asked: list[str] = []

    def fetch(query, index, out_dir):
        asked.append(query)
        return MediaResult(clip, "video", Provenance(source="pexels", license="Pexels License", author="Ann"))

    opts = cp.CaptionOptions(
        style="pop",
        remove_silences=False,
        remove_fillers=False,
        zoom=False,
        hook_title=False,
        broll_manual=[{"start_ms": 1000, "end_ms": 2500, "query": "harbor", "layout": "split-35"}],
    )
    job = tmp_path / "job"
    summary = cp.run_caption_pipeline(
        source,
        "mov",
        "e" * 64,
        job,
        get_settings(),
        opts,
        transcriber=fake_transcriber(_broll_words()),
        broll_fetch=fetch,
    )
    assert asked == ["harbor"] and summary["broll"] == 1
    slot = json.loads((job / "broll.json").read_text())["slots"][0]
    assert (slot["start_ms"], slot["end_ms"], slot["layout"]) == (1000, 2500, "split-35")
    assert probe(job / "output.mp4")["streams"]


@needs_ffmpeg
@pytest.mark.render
def test_pipeline_uses_the_tenant_asset_library_before_stock(tmp_path):
    source = make_video(tmp_path / "talk.mp4", 4.0, "640x360")
    library = tmp_path / "assets"
    library.mkdir()
    words = _broll_words()
    for w in words:
        make_video(library / f"{w.text.strip('.,').lower()}.mp4", 3.0, "320x240")
    opts = cp.CaptionOptions(
        style="pop", remove_silences=False, remove_fillers=False, zoom=False, hook_title=False, broll_frequency=60
    )
    job = tmp_path / "job"
    summary = cp.run_caption_pipeline(
        source,
        "mov",
        "e" * 64,
        job,
        get_settings(),
        opts,
        transcriber=fake_transcriber(words),
        asset_dir=library,
    )
    saved = json.loads((job / "broll.json").read_text())
    assert summary["broll"] >= 1
    assert {c["source"] for c in saved["credits"]} == {"tenant-library"}
    assert all(s["path"].startswith(str(library)) for s in saved["slots"])


@needs_ffmpeg
@pytest.mark.render
def test_broll_failures_never_fail_the_job(tmp_path):
    source = make_video(tmp_path / "talk.mp4", 4.0, "640x360")

    def broken(query, index, out_dir):
        raise RuntimeError("stock search is down")

    opts = cp.CaptionOptions(
        style="pop", remove_silences=False, remove_fillers=False, zoom=False, hook_title=False, broll_frequency=60
    )
    summary = cp.run_caption_pipeline(
        source, "mov", "e" * 64, tmp_path / "job", get_settings(), opts,
        transcriber=fake_transcriber(_broll_words()), broll_fetch=broken,
    )  # fmt: skip
    assert summary["broll"] == 0 and (tmp_path / "job" / "output.mp4").exists()


@needs_ffmpeg
@pytest.mark.render
def test_broll_without_a_stock_key_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setenv("VS_PEXELS_API_KEY", "")
    get_settings.cache_clear()
    source = make_video(tmp_path / "talk.mp4", 3.0, "320x240")
    opts = cp.CaptionOptions(style="pop", hook_title=False, broll_frequency=50)
    summary = cp.run_caption_pipeline(
        source, "mov", "f" * 64, tmp_path / "job", get_settings(), opts, transcriber=fake_transcriber()
    )
    assert summary["broll"] == 0


@pytest.mark.parametrize(
    ("aspect", "size", "expected"),
    [
        ("9:16", (1920, 1080), (1080, 1920)),
        ("4:5", (1920, 1080), (1080, 1350)),
        ("1:1", (1920, 1080), (1080, 1080)),
        ("16:9", (1920, 1080), (1920, 1080)),
        ("original", (1280, 720), (1280, 720)),
        ("original", (641, 361), (640, 360)),
    ],
)
def test_output_size_per_aspect(aspect, size, expected):
    assert cp.output_size(aspect, *size) == expected


@pytest.mark.parametrize(
    ("aspect", "frame", "center", "expected"),
    [
        ("1:1", (1920, 1080), 0.5, (1080, 1080, 420, 0)),
        ("1:1", (1920, 1080), 0.0, (1080, 1080, 0, 0)),
        ("4:5", (1920, 1080), 1.0, (864, 1080, 1056, 0)),
        ("16:9", (1080, 1920), 0.5, (1080, 608, 0, 525)),
        ("16:9", (1920, 1080), 0.5, (1920, 1080, 0, 0)),
        ("original", (641, 361), 0.5, (640, 360, 0, 0)),
    ],
)
def test_crop_rect_for_other_aspects(aspect, frame, center, expected):
    w, h, x, y = cp.crop_rect(*frame, center, aspect=aspect)
    assert (w, h, x, y) == expected
    assert w % 2 == 0 and h % 2 == 0 and x + w <= frame[0] and y + h <= frame[1]


def test_aspect_option_is_validated_and_defaults_to_vertical():
    assert cp.CaptionOptions().aspect == "9:16"
    assert cp.CaptionOptions(aspect="1:1").aspect == "1:1"
    with pytest.raises(ValueError, match="aspect"):
        cp.CaptionOptions(aspect="2:1")


# --- SEC-2: every B-roll input is read as a local file with a forced demuxer -----------------------------------------


@needs_ffmpeg
def test_broll_inputs_whitelist_file_and_force_the_demuxer(tmp_path):
    mp4 = make_video(tmp_path / "a.mp4", 1.0, "160x120")
    webm = make_video(tmp_path / "b.webm", 1.0, "160x120", "webm")
    slots = [
        cp.broll.BrollSlot(0, 1000, "sea", "full", str(mp4)),
        cp.broll.BrollSlot(1000, 2000, "forest", "full", str(webm)),
    ]
    kept, args = cp.broll_inputs(slots)
    assert kept == slots
    assert args == [
        "-protocol_whitelist", "file", "-f", "mov", "-i", str(mp4),
        "-protocol_whitelist", "file", "-f", "matroska", "-i", str(webm),
    ]  # fmt: skip


def test_broll_inputs_use_the_library_sidecar_container(tmp_path):
    clip = tmp_path / "c.mp4"
    clip.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 32)
    (tmp_path / "c.json").write_text(json.dumps({"container": "matroska"}))
    _, args = cp.broll_inputs([cp.broll.BrollSlot(0, 1000, "q", "full", str(clip))])
    assert args == ["-protocol_whitelist", "file", "-f", "matroska", "-i", str(clip)]


def test_broll_inputs_drop_a_clip_that_is_not_video(tmp_path):
    good = tmp_path / "good.mp4"
    good.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 32)
    evil = tmp_path / "evil.mp4"
    evil.write_bytes(b"#EXTM3U\n#EXTINF:1,\nfile:///etc/passwd\n")
    slots = [
        cp.broll.BrollSlot(0, 1000, "q", "full", str(evil)),
        cp.broll.BrollSlot(1000, 2000, "q", "full", str(good)),
        cp.broll.BrollSlot(2000, 3000, "q", "full", str(tmp_path / "gone.mp4")),
    ]
    kept, args = cp.broll_inputs(slots)
    assert kept == [slots[1]]
    assert args == ["-protocol_whitelist", "file", "-f", "mov", "-i", str(good)]
    assert str(evil) not in args


def test_render_upload_passes_broll_through_the_guarded_inputs(tmp_path, monkeypatch):
    clip = tmp_path / "c.mp4"
    clip.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 32)
    evil = tmp_path / "evil.mp4"
    evil.write_bytes(b"ffconcat version 1.0\nfile '/etc/passwd'\n")
    seen = {}

    def fake_run(cmd, timeout_s, total_s, progress):
        seen["cmd"] = cmd
        (tmp_path / "out.partial.mp4").write_bytes(b"x")

    monkeypatch.setattr(cp, "_run_with_progress", fake_run)
    edl = eo.Edl(3000, (eo.Segment(0, 3000, 0),), ())
    slots = [
        cp.broll.BrollSlot(500, 1500, "sea", "full", str(evil)),
        cp.broll.BrollSlot(1500, 2500, "sea", "full", str(clip)),
    ]
    cp.render_upload(
        tmp_path / "src.mp4", "mov", edl, (202, 360, 220, 0), None, tmp_path / "cap.txt",
        tmp_path / "work", tmp_path / "out.mp4", 60, 3000, broll_slots=slots,
    )  # fmt: skip
    cmd = seen["cmd"]
    assert str(evil) not in cmd
    i = cmd.index(str(clip))
    assert cmd[i - 5 : i] == ["-protocol_whitelist", "file", "-f", "mov", "-i"]
    graph = (tmp_path / "work" / "upload_filters.txt").read_text()
    assert "[2:v]" in graph and "[3:v]" not in graph  # the graph was built for the one clip that was kept


def test_broll_inputs_drop_a_clip_whose_bytes_changed_after_the_check(tmp_path):
    clip = tmp_path / "c.mp4"
    clip.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 32)
    (tmp_path / "c.json").write_text(json.dumps({"container": "matroska"}))
    assert cp.broll_inputs([cp.broll.BrollSlot(0, 1000, "q", "full", str(clip))]) == ([], [])
