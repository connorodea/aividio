"""Tests for G80 (paired emoji + SFX detection & mixing) and G81 (one-command local enhance)."""

from __future__ import annotations

import errno
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from aividio.cli import main as aividio
from video_studio import cli, film_sfx
from video_studio.emoji_sfx import (
    detect_paired_cues,
    enhance_video_emoji_sfx,
    render_emoji_overlay_png,
)
from video_studio.local_enhance import LocalEnhanceOptions, run_local_enhance
from video_studio.render import probe


@pytest.fixture
def copy_render(monkeypatch):
    """Exercise the CLI and its real publisher with distinct, inexpensive render results."""

    def render(*, source, job_dir, **kwargs):
        (job_dir / "output.mp4").write_bytes(b"rendered:" + source.read_bytes())
        return {"width": 90, "height": 160, "duration_ms": 500}

    monkeypatch.setattr("video_studio.local_enhance.run_caption_pipeline", render)


def test_enhance_default_names_and_explicit_overwrite(tmp_path, capsys, copy_render):
    outputs = []
    for name in ("take.mov", "take.mp4"):
        src = tmp_path / name
        src.write_bytes(b"0000ftyp" + name.encode())
        assert aividio(["--json", "enhance", str(src)]) == 0
        outputs.append(Path(json.loads(capsys.readouterr().out)["output"]))
    assert outputs[0] != outputs[1]
    original = outputs[0].read_bytes()
    args = ["enhance", str(src), "--output", str(outputs[0])]
    assert aividio(args) != 0
    assert outputs[0].read_bytes() == original
    assert aividio([*args, "--overwrite"]) == 0
    assert outputs[0].read_bytes() == b"rendered:" + src.read_bytes()


@pytest.mark.parametrize("alias", ["same", "symlink", "hardlink"])
@pytest.mark.parametrize("overwrite", [False, True])
def test_enhance_never_replaces_input(tmp_path, copy_render, alias, overwrite):
    src = tmp_path / "take.mp4"
    original = b"0000ftyporiginal"
    src.write_bytes(original)
    dst = src if alias == "same" else tmp_path / "alias.mp4"
    if alias == "symlink":
        dst.symlink_to(src)
    elif alias == "hardlink":
        dst.hardlink_to(src)
    args = ["enhance", str(src), "-o", str(dst)]
    assert aividio(args + (["--overwrite"] if overwrite else [])) != 0
    assert dst.samefile(src) and src.read_bytes() == original


def test_emoji_sfx_publisher_requires_overwrite_and_protects_input(tmp_path, monkeypatch):
    src, dst = tmp_path / "in.mp4", tmp_path / "out.mp4"
    src.write_bytes(b"original")
    dst.write_bytes(b"saved")
    monkeypatch.setattr("video_studio.emoji_sfx._probe_video", lambda _: (90, 160, 500, True))
    with pytest.raises(FileExistsError):
        enhance_video_emoji_sfx(src, [], dst)
    assert dst.read_bytes() == b"saved"
    enhance_video_emoji_sfx(src, [], dst, overwrite=True)
    assert dst.read_bytes() == b"original"
    dst.unlink()
    dst.hardlink_to(src)
    with pytest.raises(ValueError, match="input"):
        enhance_video_emoji_sfx(src, [], dst, overwrite=True)
    assert dst.samefile(src)


def test_enhance_preserves_output_created_during_render(tmp_path, monkeypatch):
    src, dst = tmp_path / "take.mp4", tmp_path / "result.mp4"
    src.write_bytes(b"0000ftyporiginal")

    def render(*, job_dir, **kwargs):
        dst.write_bytes(b"other render")
        (job_dir / "output.mp4").write_bytes(b"this render")
        return {}

    monkeypatch.setattr("video_studio.local_enhance.run_caption_pipeline", render)
    with pytest.raises(FileExistsError):
        run_local_enhance(src, dst)
    assert dst.read_bytes() == b"other render"


def test_overlay_publication_rechecks_original_input(tmp_path, monkeypatch):
    src, dst = tmp_path / "take.mp4", tmp_path / "result.mp4"
    src.write_bytes(b"0000ftyporiginal")

    def render(*, job_dir, **kwargs):
        (job_dir / "output.mp4").write_bytes(b"captioned")
        (job_dir / "captions.json").write_text(
            json.dumps({"pages": [{"words": [{"text": "plain", "start_ms": 100, "end_ms": 400}]}]})
        )
        return {}

    def probe(_):
        dst.hardlink_to(src)
        return 90, 160, 500, True

    monkeypatch.setattr("video_studio.local_enhance.run_caption_pipeline", render)
    monkeypatch.setattr("video_studio.emoji_sfx._probe_video", probe)
    with pytest.raises(ValueError, match="input"):
        run_local_enhance(src, dst, overwrite=True)
    assert dst.samefile(src)


def test_enhance_refuses_reused_work_directory(tmp_path):
    work = tmp_path / "work"
    opts = LocalEnhanceOptions(remove_silences=False, remove_fillers=False, zoom=False, emojis=False, sfx=False)
    source = _make_sample_mp4(tmp_path / "first.mp4", duration_s=1.5, width=288, height=512, timeout_s=120)
    words = [{"word": "test", "start": 0.2, "end": 0.7}]
    first = run_local_enhance(source, tmp_path / "one.mp4", work_dir=work, options=opts, timestamps=words)
    original = first.output_path.read_bytes()
    assert original != source.read_bytes()
    streams = probe(first.output_path)["streams"]
    video = next(stream for stream in streams if stream["codec_type"] == "video")
    assert (video["codec_name"], video["width"], video["height"]) == ("h264", 288, 512)
    assert any(stream["codec_name"] == "aac" for stream in streams)
    assert 1400 <= first.duration_ms <= 1600
    captions = json.loads((work / "captions.json").read_text())
    assert [word["text"] for page in captions["pages"] for word in page["words"]] == ["test"]
    with pytest.raises(ValueError, match="empty"):
        run_local_enhance(first.output_path, tmp_path / "two.mp4", work_dir=work, options=opts, timestamps=words)
    assert first.output_path.read_bytes() == original
    assert not (tmp_path / "two.mp4").exists()


def _make_sample_mp4(
    path: Path,
    *,
    duration_s: float = 3.0,
    width: int = 1080,
    height: int = 1920,
    with_audio: bool = True,
    timeout_s: int = 30,
) -> Path:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c=0x162447:s={width}x{height}:r=30:d={duration_s}",
    ]
    if with_audio:
        cmd += [
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=44100:duration={duration_s}",
        ]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    if with_audio:
        cmd += ["-c:a", "aac", "-b:a", "128k"]
    else:
        cmd += ["-an"]
    cmd += ["-f", "mp4", str(path)]
    subprocess.run(cmd, check=True, capture_output=True, timeout=timeout_s)
    return path


def test_aividio_sfx_aliases_and_synthesis() -> None:
    assert film_sfx.normalize_sfx_name("emphasis") == "ding"
    assert film_sfx.normalize_sfx_name("transition") == "whoosh"
    assert film_sfx.normalize_sfx_name("reveal") == "riser"
    assert film_sfx.normalize_sfx_name("typing") == "typewriter"
    assert film_sfx.normalize_sfx_name("cash_register") == "cash"
    for cue in ("ding", "success", "fail", "cash"):
        samples = film_sfx.synthesize_sfx(cue)
        assert len(samples) > 1000
        assert float(abs(samples).max()) > 0.25


def test_detect_paired_cues_independent_switches_and_cooldowns() -> None:
    words = [
        {"word": "Meet", "start": 0.1, "end": 0.3},
        {"word": "is", "start": 0.3, "end": 0.5},
        {"word": "the", "start": 0.5, "end": 0.7},
        {"word": "money", "start": 0.8, "end": 1.2},  # paired: icon=money + sfx=cash
        {"word": "money", "start": 1.5, "end": 1.8},  # within cooldown -> skipped for both
        {"word": "secret", "start": 2.0, "end": 2.4},  # paired: icon=question + sfx=reveal
        {"word": "however", "start": 2.6, "end": 3.0},  # sfx-only: transition
        {"word": "fire!", "start": 3.2, "end": 3.6},  # emoji-only: flame
        {"word": "money", "start": 5.2, "end": 5.6},  # past both cooldowns -> fires again
    ]

    both = detect_paired_cues(words, emojis=True, sfx=True)
    assert len(both.emoji_cues) == 4
    assert len(both.sfx_cues) == 4
    assert both.paired_count >= 3
    assert [c.position for c in both.emoji_cues[:3]] == ["top-right", "top-left", "center"]

    emoji_only = detect_paired_cues(words, emojis=True, sfx=False)
    assert len(emoji_only.emoji_cues) == 4
    assert len(emoji_only.sfx_cues) == 0

    sfx_only = detect_paired_cues(words, emojis=False, sfx=True)
    assert len(sfx_only.emoji_cues) == 0
    assert len(sfx_only.sfx_cues) == 4

    neither = detect_paired_cues(words, emojis=False, sfx=False)
    assert len(neither.emoji_cues) == 0 and len(neither.sfx_cues) == 0

    capped = detect_paired_cues(words, emojis=True, sfx=True, max_emojis=1, max_sfx=2)
    assert len(capped.emoji_cues) == 1
    assert len(capped.sfx_cues) == 2


def test_enhance_video_emoji_sfx_renders_verified_9x16_mp4(tmp_path: Path) -> None:
    src = _make_sample_mp4(tmp_path / "source_9x16.mp4", duration_s=3.0, width=1080, height=1920)
    words = [
        {"word": "Make", "start": 0.2, "end": 0.5},
        {"word": "money", "start": 0.6, "end": 1.0},
        {"word": "fast", "start": 1.4, "end": 1.8},
        {"word": "win", "start": 2.0, "end": 2.4},
    ]

    # Single badge PNG check
    plan = detect_paired_cues(words)
    badge_png = render_emoji_overlay_png(plan.emoji_cues[0], 1080, 1920, tmp_path / "badge.png")
    assert badge_png.is_file()

    # Full paired emojis + SFX render
    out_both = tmp_path / "out_both.mp4"
    res = enhance_video_emoji_sfx(src, words, out_both, emojis=True, sfx=True)
    assert out_both.is_file()
    assert res.width == 1080
    assert res.height == 1920
    assert res.has_audio is True
    assert res.applied_emojis >= 2
    assert res.applied_sfx >= 2
    assert res.duration_ms >= 2600

    # Verify via ffprobe directly
    info = probe(out_both)
    vstream = next(s for s in info["streams"] if s["codec_type"] == "video")
    astream = next(s for s in info["streams"] if s["codec_type"] == "audio")
    assert int(vstream["width"]) == 1080
    assert int(vstream["height"]) == 1920
    assert astream["codec_name"] == "aac"

    # SFX-only switch works independently (stream-copies video, mixes audio)
    out_sfx = tmp_path / "out_sfx_only.mp4"
    res_sfx = enhance_video_emoji_sfx(src, words, out_sfx, emojis=False, sfx=True)
    assert out_sfx.is_file()
    assert res_sfx.applied_emojis == 0
    assert res_sfx.applied_sfx >= 2


def test_local_enhance_pipeline_and_cli(tmp_path: Path) -> None:
    src = _make_sample_mp4(tmp_path / "talk_9x16.mp4", duration_s=3.0, width=1080, height=1920)
    ts_file = tmp_path / "words.json"
    ts_file.write_text(
        json.dumps(
            {
                "words": [
                    {"word": "Um", "start": 0.1, "end": 0.35},
                    {"word": "this", "start": 0.4, "end": 0.7},
                    {"word": "money", "start": 0.8, "end": 1.3},
                    {"word": "secret", "start": 1.4, "end": 1.9},
                    {"word": "works", "start": 2.0, "end": 2.6},
                ]
            }
        ),
        encoding="utf-8",
    )

    out_direct = tmp_path / "enhanced_direct.mp4"
    res = run_local_enhance(
        src,
        out_direct,
        options=LocalEnhanceOptions(
            silence_pace="normal",
            remove_silences=False,
            remove_fillers=True,
            zoom=True,
            zoom_style="smooth",
            style="tiktok",
            aspect="9:16",
            emojis=True,
            sfx=True,
        ),
        timestamps=ts_file,
    )
    assert out_direct.is_file()
    assert res.width == 1080
    assert res.height == 1920
    assert res.has_audio is True
    assert res.duration_ms >= 1500
    assert res.emoji_sfx_result is not None
    assert res.emoji_sfx_result.applied_emojis >= 1
    assert res.emoji_sfx_result.applied_sfx >= 1

    # Exercise CLI entrypoint `video-studio enhance`
    out_cli = tmp_path / "enhanced_cli.mp4"
    rc = cli.main(
        [
            "enhance",
            str(src),
            "-o",
            str(out_cli),
            "-t",
            str(ts_file),
            "--no-silences",
            "--aspect",
            "9:16",
            "--style",
            "bold_centered",
        ]
    )
    assert rc == 0
    assert out_cli.is_file()


def test_enhance_default_style_and_json_validation_error(tmp_path: Path, capsys) -> None:
    src = _make_sample_mp4(tmp_path / "default_style.mp4", duration_s=2.0, width=540, height=960)
    ts_file = tmp_path / "words.json"
    ts_file.write_text(
        json.dumps([{"word": "Make", "start": 0.1, "end": 0.4}, {"word": "money", "start": 0.5, "end": 1.0}]),
        encoding="utf-8",
    )

    # Default LocalEnhanceOptions() and CLI enhance without --style must both succeed
    out_default = tmp_path / "default_out.mp4"
    rc = cli.main(["enhance", str(src), "-o", str(out_default), "-t", str(ts_file), "--no-silences"])
    assert rc == 0
    assert out_default.is_file()

    # Invalid option under --json must emit structured JSON error, not traceback
    capsys.readouterr()
    rc_err = cli.main(["--json", "enhance", str(src), "--max-emojis", "-1"])
    assert rc_err != 0
    err_out = capsys.readouterr().err.strip()
    payload = json.loads(err_out)
    assert "error" in payload or "code" in payload


def test_emoji_missing_aividio_triggers_shared_lookup_and_out_of_bounds_cues(tmp_path: Path) -> None:
    from video_studio import caption_styles as cs

    # All 7 previously dropped Aividio triggers + shared Studio keywords must resolve
    missing_words = ["coffee", "pizza", "food", "eat", "this", "here", "no"]
    words = [{"word": w, "start": i * 3.5, "end": i * 3.5 + 0.4} for i, w in enumerate(missing_words)]
    plan = detect_paired_cues(words, emojis=True, sfx=False, emoji_cooldown_ms=0)
    detected = [c.word for c in plan.emoji_cues]
    for w in missing_words:
        assert w in detected, f"missing Aividio emoji trigger: {w}"
    # Shared Studio icon lookup works for food/coffee/pizza as well as existing Studio words
    for w in ("coffee", "pizza", "food", "dollars", "planet"):
        assert cs.icon_for(w) is not None
    # Shared Studio words also trigger cues in emoji_sfx
    studio_plan = detect_paired_cues(
        [{"word": "dollars", "start": 0.2, "end": 0.6}, {"word": "planet", "start": 4.0, "end": 4.5}],
        emojis=True,
        sfx=False,
    )
    assert [c.word for c in studio_plan.emoji_cues] == ["dollars", "planet"]

    # Cues placed after the end of the clip must NOT be counted as applied
    src = _make_sample_mp4(tmp_path / "short_3s.mp4", duration_s=3.0, width=540, height=960)
    late_words = [{"word": "money", "start": 6.0, "end": 6.5}]
    out_late = tmp_path / "out_late.mp4"
    res = enhance_video_emoji_sfx(src, late_words, out_late, emojis=True, sfx=True)
    assert out_late.is_file()
    assert res.applied_emojis == 0
    assert res.applied_sfx == 0


def _make_sample_webm(path: Path, duration_s: float = 3.0, width: int = 360, height: int = 640) -> Path:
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
            f"color=c=0x162238:s={width}x{height}:d={duration_s}:r=30",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:duration={duration_s}:sample_rate=48000",
            "-c:v",
            "libvpx",
            "-deadline",
            "realtime",
            "-cpu-used",
            "8",
            "-threads",
            "2",
            "-b:v",
            "400k",
            "-c:a",
            "libopus",
            "-shortest",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )
    return path


def _extract_frame_rgb(video_path: Path, at_s: float) -> Image.Image:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    png_bytes = subprocess.check_output(
        [
            ffmpeg,
            "-v",
            "error",
            "-ss",
            f"{at_s:.3f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-f",
            "image2pipe",
            "-vcodec",
            "png",
            "-",
        ]
    )
    from io import BytesIO

    return Image.open(BytesIO(png_bytes)).convert("RGB")


def test_enhance_webm_defaults_to_mp4_validates_container_and_publishes_atomically(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """Round-3 Finding 4: WebM defaults to _enhanced.mp4; bad containers & failed encodes leave no file."""
    src_webm = _make_sample_webm(tmp_path / "clip.webm", duration_s=3.0)
    ts_file = tmp_path / "money_works.json"
    ts_file.write_text(
        json.dumps([{"word": "money", "start": 0.2, "end": 0.8}, {"word": "works", "start": 0.9, "end": 1.6}]),
        encoding="utf-8",
    )

    # 1. Preserve the input filename and publish an MP4.
    capsys.readouterr()
    rc = cli.main(["--json", "enhance", str(src_webm), "-t", str(ts_file), "--no-silences", "--no-zoom"])
    out_text = capsys.readouterr().out
    assert rc == 0, out_text
    payload = json.loads(out_text)
    expected_mp4 = tmp_path / "clip.webm_enhanced.mp4"
    assert Path(payload["output"]) == expected_mp4
    assert expected_mp4.is_file() and expected_mp4.stat().st_size > 1000
    assert not (tmp_path / "clip_enhanced.webm").exists()

    # 2. Explicit unsupported container (.webm) must fail cleanly and leave NO output file behind
    bad_out = tmp_path / "bad_explicit.webm"
    capsys.readouterr()
    rc_bad = cli.main(
        ["--json", "enhance", str(src_webm), "-o", str(bad_out), "-t", str(ts_file), "--no-silences", "--no-zoom"]
    )
    assert rc_bad != 0
    assert not bad_out.exists(), "invalid container left a partial file on disk"

    # 3. Failed FFmpeg encode must never publish a partial/corrupt file at output_path
    src_mp4 = _make_sample_mp4(tmp_path / "ok.mp4", duration_s=2.0, width=360, height=640)
    failed_out = tmp_path / "failed_atomic.mp4"

    def _fail_ffmpeg(cmd: list[str], **_kwargs):
        # Simulate ffmpeg creating a partial 262-byte file at the target path before failing
        Path(cmd[-1]).write_bytes(b"\x00" * 262)
        return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"simulated mux failure")

    monkeypatch.setattr("video_studio.emoji_sfx.run_bounded", _fail_ffmpeg)
    with pytest.raises(Exception, match="emoji/sfx render failed"):
        enhance_video_emoji_sfx(
            src_mp4,
            [{"word": "money", "start": 0.2, "end": 0.8}],
            failed_out,
            emojis=True,
            sfx=False,
        )
    assert not failed_out.exists(), "failed encode published a partial output file"


def test_enhance_no_emojis_and_max_emojis_apply_to_both_caption_and_overlay_passes(tmp_path: Path, capsys) -> None:
    """Round-3 Finding 5: --no-emojis and --max-emojis suppress/cap icons in caption pass AND overlay pass."""
    src = _make_sample_mp4(tmp_path / "fire_src.mp4", duration_s=3.0, width=360, height=640)
    ts_file = tmp_path / "money_works.json"
    ts_file.write_text(
        json.dumps([{"word": "money", "start": 0.2, "end": 0.9}, {"word": "works", "start": 1.0, "end": 1.8}]),
        encoding="utf-8",
    )

    out_disabled = tmp_path / "fire_disabled.mp4"
    out_enabled = tmp_path / "fire_enabled.mp4"
    out_zero = tmp_path / "fire_max_zero.mp4"

    capsys.readouterr()
    rc_dis = cli.main(
        [
            "--json",
            "enhance",
            str(src),
            "-o",
            str(out_disabled),
            "-t",
            str(ts_file),
            "--style",
            "fire",
            "--no-emojis",
            "--no-sfx",
            "--no-silences",
            "--no-zoom",
        ]
    )
    dis_payload = json.loads(capsys.readouterr().out)
    assert rc_dis == 0
    assert dis_payload["applied_emojis"] == 0

    rc_en = cli.main(
        [
            "--json",
            "enhance",
            str(src),
            "-o",
            str(out_enabled),
            "-t",
            str(ts_file),
            "--style",
            "fire",
            "--no-sfx",
            "--no-silences",
            "--no-zoom",
        ]
    )
    en_payload = json.loads(capsys.readouterr().out)
    assert rc_en == 0
    assert en_payload["applied_emojis"] >= 1

    rc_zero = cli.main(
        [
            "--json",
            "enhance",
            str(src),
            "-o",
            str(out_zero),
            "-t",
            str(ts_file),
            "--style",
            "fire",
            "--max-emojis",
            "0",
            "--no-sfx",
            "--no-silences",
            "--no-zoom",
        ]
    )
    zero_payload = json.loads(capsys.readouterr().out)
    assert rc_zero == 0
    assert zero_payload["applied_emojis"] == 0

    # At t=0.5s, the fire caption sits around y=0.68*640=435; the green dollar icon sits above it (y ~ 310..410).
    # In the disabled & max-emojis=0 videos, there must be NO green icon pixels above the caption, whereas the
    # enabled video draws the icon.
    frame_dis = _extract_frame_rgb(out_disabled, 0.5)
    frame_en = _extract_frame_rgb(out_enabled, 0.5)
    frame_zero = _extract_frame_rgb(out_zero, 0.5)

    def _green_icon_pixels(img: Image.Image) -> int:
        import numpy as np

        arr = np.asarray(img.crop((90, 260, 270, 410)), dtype=np.int16)
        r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
        return int(np.sum((g > 140) & ((g - r) > 40) & ((g - b) > 40)))

    assert _green_icon_pixels(frame_en) > 50, "sanity check: enabled fire style should render green money icon"
    assert _green_icon_pixels(frame_dis) == 0, "fire --no-emojis still burned green dollar icon into caption pass"
    assert _green_icon_pixels(frame_zero) == 0, "fire --max-emojis 0 still burned green dollar icon into caption pass"

    # Also verify --max-emojis 1 caps total icons across both passes (fire style with 2 icon words)
    out_cap1 = tmp_path / "fire_cap1.mp4"
    capsys.readouterr()
    rc_cap1 = cli.main(
        [
            "--json",
            "enhance",
            str(src),
            "-o",
            str(out_cap1),
            "-t",
            str(ts_file),
            "--style",
            "fire",
            "--max-emojis",
            "1",
            "--no-sfx",
            "--no-silences",
            "--no-zoom",
        ]
    )
    cap1_payload = json.loads(capsys.readouterr().out)
    assert rc_cap1 == 0
    assert cap1_payload["applied_emojis"] <= 1


def test_output_publishes_without_hard_links_and_still_refuses_an_existing_file(tmp_path, monkeypatch):
    from video_studio import emoji_sfx

    def no_links(*_args, **_kwargs):
        raise OSError(errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr(emoji_sfx.os, "link", no_links)
    src, staged, dst = tmp_path / "in.mp4", tmp_path / "staged.mp4", tmp_path / "out.mp4"
    src.write_bytes(b"source")
    staged.write_bytes(b"result")
    emoji_sfx._atomic_publish(staged, dst, src=src, overwrite=False)
    assert dst.read_bytes() == b"result"
    staged.write_bytes(b"second")
    with pytest.raises(FileExistsError):
        emoji_sfx._atomic_publish(staged, dst, src=src, overwrite=False)
    assert dst.read_bytes() == b"result"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["in.mp4", "out.mp4", "staged.mp4"]
