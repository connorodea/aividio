"""Tests for G48 (media dependency report), G82 (post-production recipes), and G83 (audio spectrogram)."""

from __future__ import annotations

import json
import math
import shutil
import struct
import subprocess
import wave
from pathlib import Path

import pytest
from PIL import Image

from video_studio import audio_polish, cli, post_recipes
from video_studio.media_precheck import format_media_report, media_dependency_report
from video_studio.render import probe
from video_studio.render_filters import ClipFilterSpec, build_single_filter_expr
from video_studio.tools.registry import get_tool


def _make_clip(
    path: Path,
    *,
    duration_s: float = 1.5,
    width: int = 640,
    height: int = 360,
    color: str = "0x24486A",
    freq_hz: float = 440.0,
) -> Path:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s={width}x{height}:r=30:d={duration_s}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={freq_hz}:sample_rate=44100:duration={duration_s}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-f",
            "mp4",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return path


def _make_wav(path: Path, *, duration_s: float = 1.5, freq_hz: float = 523.25) -> Path:
    sr = 44100
    n = int(sr * duration_s)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        frames = bytearray()
        for i in range(n):
            sample = int(14000 * math.sin(2 * math.pi * freq_hz * i / sr))
            frames.extend(struct.pack("<h", sample))
        wf.writeframes(bytes(frames))
    return path


# ---------------------------------------------------------------------------
# G48: Media dependency & format report + `video-studio doctor --media`
# ---------------------------------------------------------------------------


def test_media_dependency_report_live_and_missing_tool_handling() -> None:
    report = media_dependency_report()
    assert report.ok is True
    assert report.tools["ffmpeg"].installed is True
    assert report.tools["ffprobe"].installed is True
    assert report.ffmpeg_encoders.get("libx264") is True
    assert report.ffmpeg_filters.get("showspectrumpic") is True
    assert report.ffmpeg_filters.get("xfade") is True

    text = format_media_report(report)
    assert "Media Dependency & Format Report" in text
    assert "FFmpeg" in text
    assert "FFprobe" in text

    as_dict = report.to_dict()
    assert as_dict["ok"] is True
    assert "tools" in as_dict and "missing_capabilities" in as_dict

    # Missing core tools mark ok=False and record missing capabilities without trying to install anything
    empty_report = media_dependency_report(which=lambda _name: None)
    assert empty_report.ok is False
    assert any("ffmpeg missing" in c for c in empty_report.missing_capabilities)
    assert any("ffprobe missing" in c for c in empty_report.missing_capabilities)


def test_imagemagick_format_parser_handles_digits_and_skips_help_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    from video_studio import media_precheck

    sample_output = """\
   Format  Module    Mode  Description
-------------------------------------------------------------------------------
      3FR  DNG       r--   Hasselblad CFV/H3D39II Raw Format
     BMP2* BMP       rw-   Microsoft Windows bitmap image (V2)
     CALS* CALS      rw-   Continuous Acquisition and Life-cycle Support Type 1
             Specified in MIL-R-28002 and MIL-PRF-28002
      PNG* PNG       rw-   Portable Network Graphics (libpng 1.6.58)
             See http://www.libpng.org/pub/png/ for details about the PNG format.
    PNG24* PNG       rw-   opaque or binary transparent 24-bit RGB
    PNG32* PNG       rw-   opaque or transparent 32-bit RGBA
     PNG8* PNG       rw-   8-bit indexed with optional binary transparency
     TIFF* TIFF      rw+   Tagged Image File Format (LIBTIFF, Version 4.7.2)
             Compression options: None, Fax/Group3, Group4, LZW, ZIP
     WEBP* WEBP      rw+   WebP Image Format

* native blob support
r read support
w write support
+ support for multiple images
"""
    monkeypatch.setattr(media_precheck, "_run_text", lambda _cmd, timeout_s=10: sample_output)
    fmts = media_precheck._probe_imagemagick_formats("/usr/bin/magick")
    for expected in ("3FR", "BMP2", "CALS", "PNG", "PNG8", "PNG24", "PNG32", "TIFF", "WEBP"):
        assert expected in fmts
    for bad in ("COMPRESSION", "SPECIFIED", "SEE", "FORMAT", "R", "W"):
        assert bad not in fmts


def test_doctor_media_flag_json_output(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from video_studio.menu.logic import Check

    monkeypatch.setattr("video_studio.menu.logic.run_doctor", lambda _c: [Check("api", True, "ok")])
    rc = cli.main(["--json", "doctor", "--media"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert "media" in payload
    assert payload["media"]["tools"]["ffmpeg"]["installed"] is True


# ---------------------------------------------------------------------------
# G82: Saved post-production recipes, render_filters presets & inspection
# ---------------------------------------------------------------------------


def test_render_filters_new_presets() -> None:
    for name in ("cinematic", "vintage", "dark_moody", "film_grain", "letterbox"):
        expr = build_single_filter_expr(ClipFilterSpec(name=name))  # type: ignore[arg-type]
        assert expr
    lb = build_single_filter_expr(ClipFilterSpec(name="letterbox", aspect_ratio=2.39))
    assert "iw/2.3900" in lb
    assert "1920" not in lb  # dynamic expression, never hardcoded to 1080p


def test_post_recipes_grades_grain_letterbox_vignette_and_inspect(tmp_path: Path) -> None:
    src = _make_clip(tmp_path / "src.mp4", duration_s=1.5, width=640, height=360)

    cin = post_recipes.apply_grade_recipe(src, tmp_path / "cin.mp4", preset="cinematic")
    vin = post_recipes.apply_grade_recipe(src, tmp_path / "vin.mp4", preset="vintage")
    mood = post_recipes.apply_grade_recipe(src, tmp_path / "mood.mp4", preset="dark_moody")
    grain = post_recipes.add_film_grain(src, tmp_path / "grain.mp4", intensity=0.35)
    lb = post_recipes.add_letterbox(src, tmp_path / "letterbox.mp4", ratio="2.35:1")
    vig = post_recipes.add_vignette(src, tmp_path / "vig.mp4", strength=0.6)

    for out in (cin, vin, mood, grain, lb, vig):
        assert out.is_file()
        q = post_recipes.inspect_video_quality(out)
        assert q.video["width"] == 640
        assert q.video["height"] == 360
        assert q.audio is not None
        assert q.duration_s >= 1.2
        assert len(q.sha256) == 64

    kf = post_recipes.extract_keyframe_report(cin, tmp_path / "kf", count=3)
    assert len(kf.frames) == 3
    for entry in kf.frames:
        assert Path(entry.path).is_file()
        assert entry.width == 640 and entry.height == 360
        assert len(entry.sha256) == 64


def test_post_recipes_transitions_split_cards_and_soundscapes(tmp_path: Path) -> None:
    a = _make_clip(tmp_path / "a.mp4", duration_s=1.4, width=640, height=360, color="0x112244", freq_hz=440.0)
    b = _make_clip(tmp_path / "b.mp4", duration_s=1.4, width=640, height=360, color="0x662222", freq_hz=587.33)

    for kind in ("glitch", "zoom", "whip_pan"):
        out = post_recipes.create_transition_recipe(
            a,
            b,
            tmp_path / f"trans_{kind}.mp4",
            kind=kind,
            duration_s=0.4,  # type: ignore[arg-type]
        )
        assert out.is_file()
        q = post_recipes.inspect_video_quality(out)
        assert q.video["width"] == 640 and q.audio is not None and q.duration_s >= 2.0

    split = post_recipes.create_split_screen(a, b, tmp_path / "split.mp4", style="vertical")
    assert split.is_file()
    sq = post_recipes.inspect_video_quality(split)
    assert sq.video["width"] == 640 and sq.video["height"] == 360

    card = post_recipes.create_title_card_recipe(
        "Chapter One",
        tmp_path / "card_9x16.mp4",
        subtitle="Opening",
        duration_s=1.2,
        style="cinematic",
        width=1080,
        height=1920,
    )
    assert card.is_file()
    cq = post_recipes.inspect_video_quality(card)
    assert cq.video["width"] == 1080 and cq.video["height"] == 1920

    lt = post_recipes.create_lower_third_recipe(
        "Host Name",
        tmp_path / "lt.mp4",
        subtitle="Guest Title",
        duration_s=1.2,
        style="modern",
        width=640,
        height=360,
    )
    assert lt.is_file()
    assert probe(lt)["streams"][0]["width"] == 640

    for mood in ("ambient", "dark", "upbeat"):
        wav_path = post_recipes.create_soundscape_recipe(
            tmp_path / f"soundscape_{mood}.wav",
            duration_s=1.5,
            mood=mood,  # type: ignore[arg-type]
        )
        assert wav_path.is_file()
        with wave.open(str(wav_path), "rb") as wf:
            assert wf.getnchannels() == 2
            assert wf.getnframes() >= 44100


# ---------------------------------------------------------------------------
# G83: Audio spectrogram export, CLI & registered named tools
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("alias", ["same", "symlink", "hardlink"])
def test_spectrogram_refuses_input_alias_before_encoding(tmp_path, alias, monkeypatch):
    src = _make_wav(tmp_path / "audio.png")
    dst = src if alias == "same" else tmp_path / "alias.png"
    if alias == "symlink":
        dst.symlink_to(src)
    elif alias == "hardlink":
        dst.hardlink_to(src)
    original = src.read_bytes()
    monkeypatch.setattr(audio_polish, "_probe_json", lambda *a, **kw: pytest.fail("probed an invalid target"))
    with pytest.raises(ValueError, match="input"):
        audio_polish.generate_spectrogram(src, dst)
    assert dst.samefile(src) and src.read_bytes() == original


def test_spectrogram_requires_png_output(tmp_path):
    src = _make_wav(tmp_path / "audio.wav")
    with pytest.raises(ValueError, match=r"\.png"):
        audio_polish.generate_spectrogram(src, tmp_path / "plot.jpg")


@pytest.mark.parametrize("image_type", ["truncated", "jpeg"])
def test_spectrogram_validates_staged_png_before_replacing_target(tmp_path, monkeypatch, image_type):
    src = _make_wav(tmp_path / "audio.wav")
    dst = tmp_path / "plot.png"
    dst.write_bytes(b"previous output")

    def encode(cmd, **kwargs):
        path = Path(cmd[-1])
        Image.new("RGB", (250, 250)).save(path, format="JPEG" if image_type == "jpeg" else "PNG")
        if image_type == "truncated":
            path.write_bytes(path.read_bytes()[:45])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(audio_polish, "_probe_json", lambda *a, **kw: {"streams": [{"codec_type": "audio"}]})
    monkeypatch.setattr(audio_polish, "_run_media_cmd", encode)
    with pytest.raises(audio_polish.AudioPolishError, match="PNG"):
        audio_polish.generate_spectrogram(src, dst)
    assert dst.read_bytes() == b"previous output"
    assert not list(tmp_path.glob(".plot.*"))


def test_audio_spectrogram_cli_and_registered_tools(tmp_path: Path) -> None:
    wav = _make_wav(tmp_path / "tone.wav", duration_s=1.5, freq_hz=660.0)
    out_png = tmp_path / "spec.png"

    res = audio_polish.generate_spectrogram(wav, out_png, width=800, height=300, color="intensity", scale="log")
    assert out_png.is_file()
    assert res.bytes_written > 0
    assert len(res.sha256) == 64
    with Image.open(out_png) as img:
        # With legend=True FFmpeg adds axis borders around the plot area, so final dims >= requested
        assert img.width >= 800
        assert img.height >= 300

    # CLI subcommand `video-studio audio spectrogram`
    cli_png = tmp_path / "cli_spec.png"
    rc = cli.main(
        ["audio", "spectrogram", str(wav), "-o", str(cli_png), "--width", "640", "--height", "240", "--no-legend"]
    )
    assert rc == 0
    assert cli_png.is_file()
    with Image.open(cli_png) as img:
        assert img.size == (640, 240)

    # Named tools registered in video_studio.tools.registry
    spec_tool = get_tool("audio-spectrogram")
    spec_out = spec_tool.run({"audio": wav}, {"width": 640, "height": 240, "legend": False}, tmp_path / "tool_spec")
    assert len(spec_out.files) == 1 and spec_out.files[0].is_file()
    assert spec_out.data["width"] == 640

    vid = _make_clip(tmp_path / "tool_vid.mp4", duration_s=1.0, width=640, height=360)
    recipe_tool = get_tool("post-recipe")
    insp_out = recipe_tool.run({"video": vid}, {"recipe": "inspect"}, tmp_path / "tool_insp")
    assert insp_out.data["video"]["width"] == 640
    kf_out = recipe_tool.run({"video": vid}, {"recipe": "keyframes", "count": 2}, tmp_path / "tool_kf")
    assert len(kf_out.files) == 2
    # Keyframes must be written in out_dir root so HTTP tool file downloads resolve them
    for kf_path in kf_out.files:
        assert kf_path.parent == tmp_path / "tool_kf"


def test_letterbox_filter_preserves_picture_at_equal_narrow_and_wide_ratios(tmp_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    white_src = tmp_path / "white_640x360.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=white:s=640x360:r=15:d=0.5",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(white_src),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )

    # Finding 6: test both sides of the 1-pixel bar boundary on 640x360 through BOTH filter and recipe paths.
    # For 640x360: floor((360 - 640/r)/2) is 0 for r in (16/9, 1.5, 1.783, 1.785, 1.786, 1.787) and >=1 for 1.788, 2.35.
    cases = (
        (16 / 9, False),
        (1.5, False),
        (1.783, False),
        (1.785, False),
        (1.786, False),
        (1.787, False),
        (1.788, True),
        (2.35, True),
    )
    for ratio, expect_bars in cases:
        expr = build_single_filter_expr(ClipFilterSpec(name="letterbox", aspect_ratio=ratio))
        out_png = tmp_path / f"lb_{ratio:.4f}.png"
        subprocess.run(
            [ffmpeg, "-hide_banner", "-y", "-i", str(white_src), "-vf", expr, "-frames:v", "1", str(out_png)],
            check=True,
            capture_output=True,
            timeout=30,
        )
        with Image.open(out_png) as img:
            rgb = img.convert("RGB")
            center = rgb.getpixel((320, 180))
            top_px = rgb.getpixel((320, 0))
            assert all(c > 220 for c in center), f"filter ratio={ratio} erased center picture: {center}"
            if expect_bars:
                assert all(c < 25 for c in top_px), f"filter ratio={ratio} missing top black bar: {top_px}"
            else:
                assert all(c > 220 for c in top_px), f"filter ratio={ratio} unexpectedly painted top bar: {top_px}"

        # Also exercise post_recipes.add_letterbox on the exact same ratios
        rec_mp4 = post_recipes.add_letterbox(white_src, tmp_path / f"rec_{ratio:.4f}.mp4", ratio=ratio)
        rec_png = tmp_path / f"rec_{ratio:.4f}.png"
        subprocess.run(
            [ffmpeg, "-hide_banner", "-y", "-i", str(rec_mp4), "-frames:v", "1", str(rec_png)],
            check=True,
            capture_output=True,
            timeout=30,
        )
        with Image.open(rec_png) as img:
            rgb = img.convert("RGB")
            center = rgb.getpixel((320, 180))
            top_px = rgb.getpixel((320, 0))
            assert all(c > 220 for c in center), f"recipe ratio={ratio} erased center picture: {center}"
            if expect_bars:
                assert all(c < 25 for c in top_px), f"recipe ratio={ratio} missing top black bar: {top_px}"
            else:
                assert all(c > 220 for c in top_px), f"recipe ratio={ratio} unexpectedly painted top bar: {top_px}"


def test_transition_recipe_preserves_audio_when_one_clip_is_silent(tmp_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    with_sound = _make_clip(tmp_path / "sound.mp4", duration_s=1.2, width=320, height=180, freq_hz=440.0)
    silent = tmp_path / "silent.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=0x442266:s=320x180:r=30:d=1.2",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-an",
            str(silent),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )

    for label, first, second in (("sound_then_silent", with_sound, silent), ("silent_then_sound", silent, with_sound)):
        out = post_recipes.create_transition_recipe(
            first, second, tmp_path / f"trans_{label}.mp4", kind="zoom", duration_s=0.3
        )
        info = probe(out)
        audio_streams = [s for s in info["streams"] if s.get("codec_type") == "audio"]
        assert audio_streams, f"{label} dropped audio track"
        vol = subprocess.run(
            [ffmpeg, "-hide_banner", "-i", str(out), "-af", "volumedetect", "-f", "null", "-"],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        assert "mean_volume:" in vol.stderr
        assert "-91.0 dB" not in vol.stderr


def test_grade_strength_scales_and_all_post_tools_registered(tmp_path: Path) -> None:
    for grade in ("cinematic", "vintage", "dark_moody"):
        low = build_single_filter_expr(ClipFilterSpec(name=grade, strength=0.05))  # type: ignore[arg-type]
        high = build_single_filter_expr(ClipFilterSpec(name=grade, strength=1.0))  # type: ignore[arg-type]
        assert low != high, f"{grade} ignored strength parameter"

    a = _make_clip(tmp_path / "ta.mp4", duration_s=1.2, width=320, height=180)
    b = _make_clip(tmp_path / "tb.mp4", duration_s=1.2, width=320, height=180, color="0x662222", freq_hz=587.33)

    trans_out = get_tool("post-transition").run(
        {"video_a": a, "video_b": b}, {"kind": "glitch", "duration_s": 0.3}, tmp_path / "t_trans"
    )
    assert len(trans_out.files) == 1 and trans_out.files[0].is_file()

    split_out = get_tool("post-split-screen").run({"left": a, "right": b}, {"style": "vertical"}, tmp_path / "t_split")
    assert len(split_out.files) == 1 and split_out.files[0].is_file()

    card_out = get_tool("post-title-card").run(
        {}, {"title": "Intro", "subtitle": "Sub", "duration_s": 0.8, "width": 320, "height": 180}, tmp_path / "t_card"
    )
    assert len(card_out.files) == 1 and card_out.files[0].is_file()

    lt_out = get_tool("post-lower-third").run(
        {}, {"name": "Host", "subtitle": "Guest", "duration_s": 0.8, "width": 320, "height": 180}, tmp_path / "t_lt"
    )
    assert len(lt_out.files) == 1 and lt_out.files[0].is_file()

    snd_out = get_tool("post-soundscape").run({}, {"mood": "ambient", "duration_s": 1.0}, tmp_path / "t_snd")
    assert len(snd_out.files) == 1 and snd_out.files[0].is_file()


def test_title_card_wraps_and_fits_long_text_without_clipping_last_word(tmp_path: Path) -> None:
    """Round-3 Finding 3: title & subtitle wrap to fit canvas so the last word is never clipped."""
    import hashlib

    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None

    def _frame_hash(mp4: Path) -> str:
        raw = subprocess.check_output(
            [ffmpeg, "-v", "error", "-i", str(mp4), "-pix_fmt", "rgb24", "-f", "rawvideo", "-"]
        )
        return hashlib.sha256(raw).hexdigest()

    # Exact verifier repro: 360x640 modern card with 2025 vs 2026 at end of title
    card_2025 = post_recipes.create_title_card_recipe(
        "The annual guide to coastal bird migration in 2025",
        tmp_path / "card_2025.mp4",
        duration_s=1.0,
        style="modern",
        width=360,
        height=640,
    )
    card_2026 = post_recipes.create_title_card_recipe(
        "The annual guide to coastal bird migration in 2026",
        tmp_path / "card_2026.mp4",
        duration_s=1.0,
        style="modern",
        width=360,
        height=640,
    )
    assert _frame_hash(card_2025) != _frame_hash(card_2026), "title card clipped the last word of the title"

    # Max-length subtitle test on 360x640: last word of subtitle must also appear on canvas
    sub_base = "Detailed regional field notes covering Pacific flyway stopovers, estuary counts, and tide windows "
    sub_a = (sub_base + "recorded during autumn survey alpha")[:200]
    sub_b = (sub_base + "recorded during autumn survey omega")[:200]
    card_sub_a = post_recipes.create_title_card_recipe(
        "Coastal Bird Migration Guide",
        tmp_path / "card_sub_a.mp4",
        subtitle=sub_a,
        duration_s=0.8,
        style="cinematic",
        width=360,
        height=640,
    )
    card_sub_b = post_recipes.create_title_card_recipe(
        "Coastal Bird Migration Guide",
        tmp_path / "card_sub_b.mp4",
        subtitle=sub_b,
        duration_s=0.8,
        style="cinematic",
        width=360,
        height=640,
    )
    assert _frame_hash(card_sub_a) != _frame_hash(card_sub_b), "title card clipped the last word of the subtitle"

    # Overflowing tiny 160x160 canvas with 160-char title + 200-char subtitle must reject cleanly
    with pytest.raises(ValueError, match="fit"):
        post_recipes.create_title_card_recipe(
            "W" * 160,
            tmp_path / "card_tiny.mp4",
            subtitle="S" * 200,
            duration_s=0.8,
            style="modern",
            width=160,
            height=160,
        )
