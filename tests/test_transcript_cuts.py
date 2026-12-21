from __future__ import annotations

import importlib
import inspect
import json
import math
import shutil
import struct
import subprocess
import uuid
import wave
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from video_studio.db import Batch, ChannelProfile, Job, Tenant, Upload
from video_studio.edit_ops import Word
from video_studio.timeline import Timeline


def _tc() -> Any:
    return importlib.import_module("video_studio.transcript_cuts")


def _synthesize_three_part_source_mp4(out_mp4: Path, *, fps: int = 30, sample_rate: int = 48000) -> Path:
    """Create a 6.0s 1080x1920@30fps MP4:
    - [0.0s, 2.0s): Navy (#0F172A) + 440 Hz sine
    - [2.0s, 4.0s): Bright Red (#DC2626) + 1200 Hz sine (to be cut)
    - [4.0s, 6.0s): Emerald (#059669) + 660 Hz sine
    """
    ffmpeg_exe = shutil.which("ffmpeg")
    assert ffmpeg_exe is not None, "ffmpeg must be installed"
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    wav_tmp = out_mp4.with_suffix(".src_audio.wav")

    total_samples = 6 * sample_rate
    pcm = bytearray(total_samples * 2)
    for i in range(total_samples):
        t = i / sample_rate
        if i < 2 * sample_rate:
            freq = 440.0
        elif i < 4 * sample_rate:
            freq = 1200.0
        else:
            freq = 660.0
        val = int(round(0.35 * math.sin(2.0 * math.pi * freq * t) * 32767.0))
        struct.pack_into("<h", pcm, i * 2, val)

    with wave.open(str(wav_tmp), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(pcm))

    try:
        filter_complex = (
            f"color=c=0x0F172A:s=1080x1920:r={fps}:d=2.0[v0];"
            f"color=c=0xDC2626:s=1080x1920:r={fps}:d=2.0[v1];"
            f"color=c=0x059669:s=1080x1920:r={fps}:d=2.0[v2];"
            f"[v0][v1][v2]concat=n=3:v=1:a=0,format=yuv420p[v]"
        )
        subprocess.run(
            [
                ffmpeg_exe,
                "-nostdin",
                "-hide_banner",
                "-y",
                "-i",
                str(wav_tmp),
                "-filter_complex",
                filter_complex,
                "-map",
                "[v]",
                "-map",
                "0:a",
                "-threads",
                "2",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "18",
                "-g",
                str(fps),
                "-pix_fmt",
                "yuv420p",
                "-r",
                str(fps),
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                str(sample_rate),
                str(out_mp4),
            ],
            capture_output=True,
            check=True,
            timeout=90,
        )
    finally:
        wav_tmp.unlink(missing_ok=True)
    return out_mp4


def _decode_pcm_mono_48k(media_path: Path) -> list[float]:
    ffmpeg_exe = shutil.which("ffmpeg")
    assert ffmpeg_exe is not None
    proc = subprocess.run(
        [
            ffmpeg_exe,
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
            "-i",
            str(media_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "48000",
            "-f",
            "s16le",
            "-",
        ],
        capture_output=True,
        check=True,
        timeout=60,
    )
    raw = proc.stdout
    count = len(raw) // 2
    ints = struct.unpack(f"<{count}h", raw[: count * 2])
    return [s / 32768.0 for s in ints]


def _goertzel_power(samples: list[float], target_hz: float, sample_rate: int = 48000) -> float:
    n = len(samples)
    if n == 0:
        return 0.0
    k = round(n * target_hz / sample_rate)
    omega = (2.0 * math.pi * k) / n
    coeff = 2.0 * math.cos(omega)
    s_prev = 0.0
    s_prev2 = 0.0
    for x in samples:
        s = x + coeff * s_prev - s_prev2
        s_prev2 = s_prev
        s_prev = s
    power = s_prev2 * s_prev2 + s_prev * s_prev - coeff * s_prev * s_prev2
    return power / (n * n)


def _ffprobe_json(media_path: Path) -> dict[str, Any]:
    exe = shutil.which("ffprobe")
    assert exe is not None
    proc = subprocess.run(
        [
            exe,
            "-hide_banner",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(media_path),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return json.loads(proc.stdout)


def _grab_frame_rgb(media_path: Path, timestamp_s: float, out_png: Path) -> Image.Image:
    ffmpeg_exe = shutil.which("ffmpeg")
    assert ffmpeg_exe is not None
    subprocess.run(
        [
            ffmpeg_exe,
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-ss",
            f"{timestamp_s:.4f}",
            "-i",
            str(media_path),
            "-frames:v",
            "1",
            str(out_png),
        ],
        capture_output=True,
        check=True,
        timeout=30,
    )
    with Image.open(out_png) as img:
        return img.convert("RGB")


def test_transcript_cuts_uses_run_bounded_and_no_preexec_fn() -> None:
    tc = _tc()
    src = inspect.getsource(tc)
    assert "preexec_fn" not in src
    assert "run_bounded(" in src


def test_default_fillers_catalog_and_unknown_language() -> None:
    tc = _tc()
    full = tc.default_fillers_catalog()
    assert set(full["languages"]) == {"de", "en", "es", "fr", "it", "ja", "pt"}
    assert "um" in full["fillers"]["en"]["words"]
    assert "o sea" in full["fillers"]["es"]["phrases"]

    es = tc.default_fillers_catalog("es-MX")
    assert es["language"] == "es"
    assert "este" in es["words"]
    assert "o sea" in es["phrases"]

    with pytest.raises(LookupError):
        tc.default_fillers_catalog("xx")


def test_per_language_fillers_phrases_custom_and_replace_defaults() -> None:
    tc = _tc()

    # English (with BCP-47 region tag) + multi-word phrase + gap guard
    en_words = [
        Word("Um,", 0, 200),
        Word("we", 250, 400),
        Word("you", 450, 600),
        Word("know,", 650, 850),  # gap 50ms <= 300ms -> matches ("you", "know")
        Word("ship", 900, 1200),
        Word("you", 1300, 1450),
        Word("know", 1900, 2100),  # gap 450ms > 300ms -> NOT a filler phrase!
    ]
    en_spans = tc.find_filler_spans(en_words, tc.FillerConfig(language="en-US", max_phrase_gap_ms=300))
    assert en_spans == [(0, 1), (2, 4)]

    # Spanish ("este", "o sea") while keeping normal accented words ("rápido")
    es_words = [
        Word("Este,", 0, 250),
        Word("vamos", 300, 600),
        Word("o", 650, 750),
        Word("sea", 780, 950),
        Word("rápido.", 1000, 1400),
    ]
    assert tc.find_filler_spans(es_words, tc.FillerConfig(language="es-MX")) == [(0, 1), (2, 4)]

    # French ("euh", "c'est à dire")
    fr_words = [
        Word("Euh", 0, 200),
        Word("oui", 250, 450),
        Word("c'est", 500, 650),
        Word("à", 680, 760),
        Word("dire", 790, 980),
        Word("voilà", 1050, 1350),
    ]
    assert tc.find_filler_spans(fr_words, tc.FillerConfig(language="fr")) == [(0, 1), (2, 5)]

    # Japanese ("えーと", "あのー")
    ja_words = [
        Word("えーと、", 0, 300),
        Word("今日は", 350, 700),
        Word("あのー", 750, 1050),
        Word("始めます。", 1100, 1600),
    ]
    assert tc.find_filler_spans(ja_words, tc.FillerConfig(language="ja")) == [(0, 1), (2, 3)]

    # Custom extra_fillers augmenting defaults vs replace_defaults=True overriding defaults
    custom_words = [
        Word("um", 0, 200),
        Word("basically", 250, 550),
        Word("at", 600, 700),
        Word("the", 720, 820),
        Word("end", 840, 1000),
        Word("done", 1050, 1300),
    ]
    aug_cfg = tc.FillerConfig(language="en", extra_fillers=("basically", "at the end"), replace_defaults=False)
    assert tc.find_filler_spans(custom_words, aug_cfg) == [(0, 1), (1, 2), (2, 5)]

    rep_cfg = tc.FillerConfig(language="en", extra_fillers=("basically", "at the end"), replace_defaults=True)
    # Built-in "um" at index 0 is preserved when replace_defaults=True!
    assert tc.find_filler_spans(custom_words, rep_cfg) == [(1, 2), (2, 5)]


def test_retake_and_word_deletion_edl_preserves_kept_speech_and_validates_indices() -> None:
    tc = _tc()
    words = [
        Word("Today", 100, 350),  # 0 (abandoned retake)
        Word("we", 370, 500),  # 1 (abandoned retake)
        Word("are", 520, 700),  # 2 (abandoned retake)
        Word("um", 750, 950),  # 3 (filler)
        Word("today", 1050, 1300),  # 4 (kept take start)
        Word("we", 1320, 1460),  # 5 (kept)
        Word("are", 1480, 1650),  # 6 (kept)
        Word("secretly", 1700, 2050),  # 7 (explicitly deleted by user)
        Word("very", 2080, 2300),  # 8 (explicitly deleted by user)
        Word("building", 2380, 2800),  # 9 (kept)
        Word("fast.", 2840, 3200),  # 10 (kept)
    ]

    req = tc.TranscriptCutRequest(
        language="en",
        remove_fillers=True,
        remove_retakes=True,
        remove_silences=False,
        deleted_word_indices=(7, 8),
        deleted_time_ranges_ms=((3400, 3900),),
        fps=30,
    )
    plan = tc.plan_transcript_cuts(words, 4000, request=req)

    kept_texts = [w.text for w in plan.kept_words_output]
    assert kept_texts == ["today", "we", "are", "building", "fast."]

    # Every surviving word must sit cleanly inside a kept source segment without clipping.
    surviving_src = [words[4], words[5], words[6], words[9], words[10]]
    for w in surviving_src:
        assert any(seg.src_start_ms <= w.start_ms and w.end_ms <= seg.src_end_ms for seg in plan.edl.segments)

    reasons = {r.reason for r in plan.edl.removals}
    assert "deleted_words" in reasons
    assert "deleted_span" in reasons
    assert ("retake" in reasons) or ("filler" in reasons)
    assert plan.max_boundary_drift_ms <= 34.0

    tl_model = tc.build_cut_timeline_model(plan, source_asset_path="output.mp4", source_sha256="a" * 64)
    roundtrip = Timeline.model_validate_json(tl_model.model_dump_json())
    assert roundtrip.before_duration_ms == 4000
    assert roundtrip.after_duration_ms == plan.after_duration_ms
    assert roundtrip.removed_duration_ms == plan.removed_duration_ms
    assert roundtrip.cut_list is not None and len(roundtrip.cut_list["segments"]) >= 1

    # Out-of-bounds and negative deleted_word_indices must raise ValueError loudly.
    with pytest.raises(ValueError):
        tc.plan_transcript_cuts(
            words,
            4000,
            request=tc.TranscriptCutRequest(deleted_word_indices=(-1,)),
        )
    with pytest.raises(ValueError):
        tc.plan_transcript_cuts(
            words,
            4000,
            request=tc.TranscriptCutRequest(deleted_word_indices=(len(words),)),
        )
    with pytest.raises(ValueError):
        tc.plan_transcript_cuts(
            words,
            4000,
            request=tc.TranscriptCutRequest(deleted_time_ranges_ms=((3000, 2500),)),
        )


def test_real_1080x1920_mp4_cut_and_single_frame_av_caption_sync_proof(tmp_path: Path) -> None:
    tc = _tc()
    src_mp4 = _synthesize_three_part_source_mp4(tmp_path / "source_6s.mp4", fps=30)
    out_mp4 = tmp_path / "cut_4s.mp4"
    timeline_json = tmp_path / "timeline.json"

    # [0..2000ms]: Seg A ("welcome back everyone")
    # [2000..4000ms]: Filler "um" + deleted words ("wrong take delete") -> cut completely!
    # [4000..6000ms]: Seg B ("here is the result")
    words = [
        Word("welcome", 150, 650),  # 0
        Word("back", 700, 1200),  # 1
        Word("everyone", 1250, 1850),  # 2
        Word("um", 2000, 2450),  # 3 (filler)
        Word("wrong", 2450, 2950),  # 4 (deleted)
        Word("take", 2950, 3450),  # 5 (deleted)
        Word("delete", 3450, 4000),  # 6 (deleted)
        Word("here", 4120, 4520),  # 7
        Word("is", 4560, 4850),  # 8
        Word("the", 4890, 5180),  # 9
        Word("result.", 5220, 5850),  # 10
    ]

    req = tc.TranscriptCutRequest(
        language="en",
        remove_fillers=True,
        remove_retakes=False,
        remove_silences=False,
        deleted_word_indices=(4, 5, 6),
        fps=30,
        max_caption_words=4,
    )
    plan = tc.plan_transcript_cuts(words, 6000, request=req)
    assert plan.before_duration_ms == 6000
    assert plan.after_duration_ms == 4000
    assert plan.removed_duration_ms == 2000
    assert [w.text for w in plan.kept_words_output] == [
        "welcome",
        "back",
        "everyone",
        "here",
        "is",
        "the",
        "result.",
    ]
    # First word of Seg B ("here" at 4120ms in source) must map to 2120ms in output!
    here_out = next(w for w in plan.kept_words_output if w.text == "here")
    assert abs(here_out.start_ms - 2120) <= 34
    seg_b_caption = next(c for c in plan.captions if "here" in c.text)
    assert abs(seg_b_caption.start_ms - here_out.start_ms) <= 34

    report = tc.render_transcript_cut_video(
        src_mp4,
        out_mp4,
        plan,
        timeline_json_path=timeline_json,
        burn_captions=True,
        width=1080,
        height=1920,
        fps=30,
    )
    assert report.output_mp4 == out_mp4
    assert report.width == 1080
    assert report.height == 1920
    assert report.fps == 30
    assert report.before_duration_ms == 6000
    assert report.after_duration_ms == 4000
    assert abs(report.output_duration_ms - 4000) <= 100
    assert report.av_sync_drift_ms <= 45

    probe = _ffprobe_json(out_mp4)
    streams = {s["codec_type"]: s for s in probe["streams"]}
    assert streams["video"]["codec_name"] == "h264"
    assert streams["video"]["width"] == 1080
    assert streams["video"]["height"] == 1920
    assert streams["video"]["pix_fmt"] == "yuv420p"
    assert streams["video"]["r_frame_rate"] == "30/1"
    assert streams["audio"]["codec_name"] == "aac"
    assert int(streams["audio"]["sample_rate"]) == 48000

    # Visual verification: ZERO Bright Red (#DC2626) frames anywhere; exact Navy -> Emerald cut at 2.00s (<=1 frame)!
    sampled: dict[float, tuple[int, int, int]] = {}
    for ts in (0.50, 1.50, 1.90, 2.05, 3.00):
        img = _grab_frame_rgb(out_mp4, ts, tmp_path / f"f_{ts:.2f}.png")
        px = img.getpixel((540, 280))
        sampled[ts] = px
        assert px[0] < 90, f"Red deleted frame leaked at t={ts}s: RGB={px}"

    # t=1.90s must still be Navy (#0F172A); t=2.05s (frame 61) must already be Emerald (#059669)!
    assert sampled[1.90][2] > sampled[1.90][0] and sampled[1.90][1] < 55
    assert sampled[2.05][1] > 110 and (sampled[2.05][1] - sampled[2.05][0]) > 75

    # Caption burn-in check: Seg A frame at t=0.50s and Seg B frame at t=2.50s must show bright white glyph pixels!
    img_cap_a = _grab_frame_rgb(out_mp4, 0.50, tmp_path / "cap_a.png")
    img_cap_b = _grab_frame_rgb(out_mp4, 2.50, tmp_path / "cap_b.png")
    for cap_img in (img_cap_a, img_cap_b):
        band_raw = cap_img.crop((100, 1260, 980, 1500)).tobytes()
        white_px = sum(
            1
            for i in range(0, len(band_raw), 3)
            if band_raw[i] > 215 and band_raw[i + 1] > 215 and band_raw[i + 2] > 215
        )
        assert white_px >= 150, f"expected burned white caption glyphs, got {white_px}"

    # Audio Goertzel verification: 1200 Hz deleted beep gone; 660 Hz Seg B onset lands at 2000ms within <= 1 frame!
    src_pcm = _decode_pcm_mono_48k(src_mp4)
    out_pcm = _decode_pcm_mono_48k(out_mp4)
    sr = 48000

    src_beep_1200 = _goertzel_power(src_pcm[int(2.1 * sr) : int(3.9 * sr)], 1200.0, sr)
    out_full_1200 = _goertzel_power(out_pcm, 1200.0, sr)
    assert out_full_1200 < src_beep_1200 * 0.02

    seg_a_slice = out_pcm[int(0.2 * sr) : int(1.8 * sr)]
    assert _goertzel_power(seg_a_slice, 440.0, sr) > 25.0 * _goertzel_power(seg_a_slice, 660.0, sr)

    # Locate exact 660 Hz onset with 20ms sliding window (2ms step) across [1.85s, 2.20s]
    win = int(0.020 * sr)
    step = int(0.002 * sr)
    ref_660 = _goertzel_power(out_pcm[int(2.4 * sr) : int(3.6 * sr)], 660.0, sr)
    onset_ms: float | None = None
    for center_ms_x10 in range(18500, 22000, 20):
        c_s = center_ms_x10 / 10000.0
        idx0 = int(c_s * sr) - win // 2
        p660 = _goertzel_power(out_pcm[idx0 : idx0 + win], 660.0, sr)
        if p660 >= 0.25 * ref_660:
            onset_ms = c_s * 1000.0
            break
    assert onset_ms is not None, "660 Hz Seg B tone onset not detected"
    assert abs(onset_ms - 2000.0) <= 34.0, f"audio cut onset {onset_ms:.1f}ms drifted > 1 frame from 2000ms"
    assert step > 0

    # Verify timeline.json manifest
    tl_data = json.loads(timeline_json.read_text(encoding="utf-8"))
    assert tl_data["before_duration_ms"] == 6000
    assert tl_data["after_duration_ms"] == 4000
    assert tl_data["removed_duration_ms"] == 2000
    assert len(tl_data["cut_list"]["segments"]) == 2
    assert len(tl_data["cut_list"]["removals"]) >= 1
    assert len(tl_data["captions"]) >= 2
    assert all(c["words"] for c in tl_data["captions"])


def test_silence_shortening_and_frame_snapping_invariants() -> None:
    tc = _tc()
    words = [
        Word("Hello", 700, 1100),
        Word("world", 2200, 2650),
    ]
    silences = [(0, 700), (1100, 2200), (2650, 3600)]
    plan = tc.plan_transcript_cuts(
        words,
        3600,
        silences=silences,
        request=tc.TranscriptCutRequest(
            remove_silences=True,
            min_silence_ms=400,
            keep_pad_ms=80,
            fps=30,
        ),
    )
    assert plan.after_duration_ms < 2000
    assert plan.before_duration_ms == 3600
    assert plan.removed_duration_ms == plan.before_duration_ms - plan.after_duration_ms
    reasons = {r.reason for r in plan.edl.removals}
    assert {"lead", "silence", "tail"}.issubset(reasons)
    assert plan.max_boundary_drift_ms <= 34.0


def test_tenant_isolation_subprocess_env_scrub_and_missing_input_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tc = _tc()
    assert issubclass(tc.TranscriptJobNotFoundError, LookupError)

    monkeypatch.setenv("DUMMY_SECRET_CANARY", "top-secret-456")
    env = tc._scrubbed_env()
    assert "DUMMY_SECRET_CANARY" not in env
    assert set(env).issubset({"PATH", "TMPDIR", "LANG", "LC_ALL", "HOME"})

    env_exe = shutil.which("env")
    assert env_exe is not None
    proc = tc._run_media_cmd([env_exe], timeout_s=10)
    child_keys = {line.partition("=")[0] for line in proc.stdout.splitlines() if "=" in line}
    assert "DUMMY_SECRET_CANARY" not in child_keys

    dummy_plan = tc.plan_transcript_cuts([Word("hi", 100, 500)], 1000)
    with pytest.raises(tc.TranscriptCutError):
        tc.render_transcript_cut_video(tmp_path / "missing.mp4", tmp_path / "out.mp4", dummy_plan)

    engine = create_engine("sqlite:///:memory:")
    for tbl in (
        Tenant.__table__,
        Batch.__table__,
        Upload.__table__,
        ChannelProfile.__table__,
        Job.__table__,
    ):
        tbl.create(engine)

    tenant_a_id = uuid.uuid4()
    tenant_b_id = uuid.uuid4()
    job_a_id = uuid.uuid4()
    job_b_id = uuid.uuid4()

    storage_root = tmp_path / "storage"
    (storage_root / str(tenant_a_id) / "cuts").mkdir(parents=True, exist_ok=True)
    secret_b = storage_root / str(tenant_b_id) / "secret.mp4"
    secret_b.parent.mkdir(parents=True, exist_ok=True)
    secret_b.write_bytes(b"mp4")

    escape_link = storage_root / str(tenant_a_id) / "cuts" / "escape.mp4"
    escape_link.symlink_to(secret_b)

    with Session(engine) as session:
        session.add_all(
            [
                Tenant(id=tenant_a_id, name="Tenant A", plan="pro"),
                Tenant(id=tenant_b_id, name="Tenant B", plan="pro"),
                Job(id=job_a_id, tenant_id=tenant_a_id, topic="Cut A"),
                Job(id=job_b_id, tenant_id=tenant_b_id, topic="Cut B"),
            ]
        )
        session.commit()

        job_row, out_target = tc.resolve_tenant_cut_target(
            storage_root,
            tenant_a_id,
            job_a_id,
            "cuts/cut.mp4",
            session=session,
        )
        assert job_row.id == job_a_id
        assert out_target == (storage_root / str(tenant_a_id) / "cuts" / "cut.mp4").resolve()

        # Cross-tenant job_id -> 404 TranscriptJobNotFoundError
        with pytest.raises(tc.TranscriptJobNotFoundError):
            tc.resolve_tenant_cut_target(storage_root, tenant_a_id, job_b_id, session=session)

        # Missing job_id -> 404 TranscriptJobNotFoundError
        with pytest.raises(tc.TranscriptJobNotFoundError):
            tc.resolve_tenant_cut_target(storage_root, tenant_a_id, uuid.uuid4(), session=session)

        # Traversal, NUL byte, absolute path, tenant root '.', symlink escape -> 404 TranscriptJobNotFoundError
        for bad_rel in (
            f"../{tenant_b_id}/secret.mp4",
            "../../outside.mp4",
            ".",
            "",
            "cuts/bad\x00.mp4",
            str(secret_b),
            "cuts/escape.mp4",
        ):
            with pytest.raises(tc.TranscriptJobNotFoundError):
                tc.resolve_tenant_cut_target(storage_root, tenant_a_id, job_a_id, bad_rel, session=session)


def test_german_portuguese_italian_fillers_and_config_validation() -> None:
    tc = _tc()
    de_words = [Word("Ähm,", 0, 200), Word("ich", 230, 350), Word("meine", 380, 560), Word("gut", 600, 900)]
    assert tc.find_filler_spans(de_words, tc.FillerConfig(language="de-DE")) == [(0, 1), (1, 3)]

    pt_words = [Word("Tipo,", 0, 200), Word("ou", 240, 340), Word("seja,", 360, 560), Word("sim", 600, 900)]
    assert tc.find_filler_spans(pt_words, tc.FillerConfig(language="pt-BR")) == [(0, 1), (1, 3)]

    it_words = [Word("Cioè,", 0, 220), Word("come", 260, 380), Word("dire,", 400, 580), Word("ciao", 620, 900)]
    assert tc.find_filler_spans(it_words, tc.FillerConfig(language="it")) == [(0, 1), (1, 3)]

    with pytest.raises(ValueError):
        tc.FillerConfig(max_phrase_gap_ms=-1)
    with pytest.raises(ValueError):
        tc.TranscriptCutRequest(fps=15)
    with pytest.raises(ValueError):
        tc.plan_transcript_cuts([], 0)


def test_single_segment_render_without_burned_captions(tmp_path: Path) -> None:
    tc = _tc()
    src_mp4 = _synthesize_three_part_source_mp4(tmp_path / "src_single.mp4", fps=30)
    plan = tc.plan_transcript_cuts(
        [Word("welcome", 200, 900), Word("everyone", 1000, 1800)],
        6000,
        request=tc.TranscriptCutRequest(
            remove_fillers=True,
            remove_silences=False,
            deleted_time_ranges_ms=((2000, 6000),),
            fps=30,
        ),
    )
    assert len(plan.edl.segments) == 1
    assert plan.after_duration_ms == 2000

    out_mp4 = tmp_path / "single_2s.mp4"
    rep = tc.render_transcript_cut_video(src_mp4, out_mp4, plan, burn_captions=False)
    assert abs(rep.output_duration_ms - 2000) <= 100
    assert rep.segments_kept == 1
