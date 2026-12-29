from __future__ import annotations

import ast
import math
import os
import re
import secrets
import sqlite3
import sys
import tempfile
import wave
from array import array
from pathlib import Path

import pytest

from video_studio.music_ducking_mixer import (
    DuckingConfig,
    MusicDuckingNotFoundError,
    MusicDuckingStore,
    MusicDuckingValidationError,
    SfxCue,
    build_ffmpeg_sidechain_filtergraph,
    compute_ducking_envelope,
    extend_music_bed_seamlessly,
    mix_narration_music_and_sfx,
    verify_audio_mix_receipt,
)


def _write_synth_wav(
    path: Path,
    *,
    sample_rate: int = 16_000,
    channels: int = 1,
    segments: list[tuple[float, float, float]],
) -> None:
    """Synthesize a deterministic 16-bit PCM WAV from (duration_s, freq_hz, amplitude_norm) segments."""
    samples = array("h")
    phase = 0.0
    for duration_s, freq_hz, amp in segments:
        n_frames = round(duration_s * sample_rate)
        phase_inc = 2.0 * math.pi * freq_hz / sample_rate if freq_hz > 0.0 else 0.0
        for _ in range(n_frames):
            val = round(max(-1.0, min(1.0, amp * math.sin(phase))) * 32767) if freq_hz > 0.0 and amp > 0.0 else 0
            for _ch in range(channels):
                samples.append(val)
            phase += phase_inc
    if sys.byteorder != "little":
        samples.byteswap()
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(samples.tobytes())


def _read_wav_frames(path: Path) -> tuple[int, int, list[int]]:
    with wave.open(str(path), "rb") as wf:
        sr = wf.getframerate()
        ch = wf.getnchannels()
        raw = wf.readframes(wf.getnframes())
    arr = array("h")
    arr.frombytes(raw)
    if sys.byteorder != "little":
        arr.byteswap()
    return sr, ch, list(arr)


def test_lookahead_ducking_envelope_anticipates_plosives_and_swells_in_pauses(tmp_path: Path) -> None:
    narration_wav = tmp_path / "narration.wav"
    # 0.40s silence -> 0.60s voice (-9 dBFS peak) -> 0.80s pause -> 0.50s voice -> 0.30s tail silence
    _write_synth_wav(
        narration_wav,
        sample_rate=16_000,
        channels=1,
        segments=[
            (0.40, 0.0, 0.0),
            (0.60, 220.0, 0.45),
            (0.80, 0.0, 0.0),
            (0.50, 260.0, 0.45),
            (0.30, 0.0, 0.0),
        ],
    )

    cfg = DuckingConfig(
        frame_ms=20.0,
        speech_threshold_dbfs=-38.0,
        lookahead_ms=60.0,
        attack_ms=40.0,
        hold_ms=160.0,
        release_ms=280.0,
        duck_gain_db=-14.0,
        bed_gain_db=-5.0,
    )
    env = compute_ducking_envelope(narration_wav, config=cfg)
    assert env.sample_rate_hz == 16_000
    assert abs(env.duration_s - 2.60) < 0.02
    assert env.ducked_target_gain_db == pytest.approx(-19.0)

    # Frame 0..10 (0.00s..0.20s, well before lookahead window at 0.34s) stays at full bed_gain_db (-5.0 dB)
    assert env.frames[5].gain_db == pytest.approx(-5.0, abs=0.05)

    # Plosive speech starts at 0.40s (frame 20); lookahead_ms=60ms triggers ducking by 0.34s..0.38s (frames 17..19)!
    frame_just_before_speech = env.frames[19]
    assert frame_just_before_speech.is_speech is False
    assert frame_just_before_speech.lookahead_active is True
    assert frame_just_before_speech.gain_db < -11.0  # Already ducked > 6 dB before first speech sample hits!

    # Deep inside speech (0.70s -> frame 35), gain settles near -19.0 dB
    assert env.frames[35].is_speech is True
    assert env.frames[35].gain_db == pytest.approx(-19.0, abs=0.35)

    # End of pause at 1.70s (frame 85, after hold_ms=160ms + release_ms=280ms) swells back near bed_gain_db (-5.0 dB)
    assert env.frames[85].gain_db > -7.0

    # Smooth frame-to-frame transition bound (no abrupt step discontinuities)
    max_frame_step_db = max(
        abs(env.frames[idx].gain_db - env.frames[idx - 1].gain_db) for idx in range(1, len(env.frames))
    )
    assert max_frame_step_db < 6.0

    # Validation guards: zero-frame WAV, corrupted bytes, and invalid dB parameters -> 422
    empty_wav = tmp_path / "empty.wav"
    _write_synth_wav(empty_wav, segments=[])
    with pytest.raises(MusicDuckingValidationError) as empty_exc:
        compute_ducking_envelope(empty_wav)
    assert empty_exc.value.status_code == 422

    corrupt_wav = tmp_path / "corrupt.wav"
    corrupt_wav.write_bytes(b"NOT_A_RIFF_WAVE_HEADER")
    with pytest.raises(MusicDuckingValidationError) as corrupt_exc:
        compute_ducking_envelope(corrupt_wav)
    assert corrupt_exc.value.status_code == 422

    with pytest.raises(MusicDuckingValidationError):
        DuckingConfig(duck_gain_db=3.0)


def test_equal_power_seamless_music_bed_loop_for_shorts_and_longform_fadeout(tmp_path: Path) -> None:
    short_stem = tmp_path / "bed_loop.wav"
    # 1.2s stereo musical stem looped out to exact 4.0s
    _write_synth_wav(
        short_stem,
        sample_rate=16_000,
        channels=2,
        segments=[(1.20, 330.0, 0.35)],
    )

    looped_shorts = tmp_path / "bed_shorts_4s.wav"
    res_shorts = extend_music_bed_seamlessly(
        short_stem,
        looped_shorts,
        target_duration_s=4.0,
        crossfade_ms=250.0,
        loop_for_shorts=True,
    )
    sr, ch, samples = _read_wav_frames(looped_shorts)
    assert sr == 16_000
    assert ch == 2
    assert res_shorts.total_frames == 64_000
    assert len(samples) == 64_000 * 2
    assert res_shorts.loop_count >= 4
    # Infinite Shorts replay seam: wrap step from last sample back to sample 0 matches continuous tone step!
    assert res_shorts.loop_boundary_step_norm < 0.08

    # Longform mode (loop_for_shorts=False, fade_out_ms=600) fades smoothly to silence at the tail
    looped_long = tmp_path / "bed_long_3_5s.wav"
    res_long = extend_music_bed_seamlessly(
        short_stem,
        looped_long,
        target_duration_s=3.5,
        crossfade_ms=250.0,
        loop_for_shorts=False,
        fade_out_ms=600.0,
    )
    _, _, long_samples = _read_wav_frames(looped_long)
    assert res_long.total_frames == 56_000
    tail_peak = max(abs(x) for x in long_samples[-64:])
    assert tail_peak <= 15


def test_master_mix_snr_soft_ceiling_zero_clipping_and_safe_ffmpeg_filtergraph(tmp_path: Path) -> None:
    secret = secrets.token_urlsafe(32)
    narration_wav = tmp_path / "vo_short.wav"
    music_wav = tmp_path / "music_stem.wav"
    sfx_whoosh = tmp_path / "sfx_whoosh.wav"
    mixed_out = tmp_path / "mixed_master.wav"

    # Narration: 0.3s intro pause -> 1.2s energetic voice (amp 0.65) -> 0.9s b-roll pause -> 0.8s CTA voice (amp 0.65)
    _write_synth_wav(
        narration_wav,
        sample_rate=16_000,
        channels=1,
        segments=[
            (0.30, 0.0, 0.0),
            (1.20, 210.0, 0.65),
            (0.90, 0.0, 0.0),
            (0.80, 240.0, 0.65),
        ],
    )
    # Energetic music stem (amp 0.50 -> would drown voice without ducking & clip when summed with loud SFX!)
    _write_synth_wav(
        music_wav,
        sample_rate=16_000,
        channels=2,
        segments=[(1.10, 440.0, 0.50)],
    )
    # Loud transient whoosh SFX (amp 0.85) hitting right at scene transition t=1.55s
    _write_synth_wav(
        sfx_whoosh,
        sample_rate=16_000,
        channels=1,
        segments=[(0.25, 660.0, 0.85)],
    )

    cues = [
        SfxCue(
            sfx_id="scene1_whoosh",
            wav_path=sfx_whoosh,
            start_s=1.55,
            gain_db=0.0,
            duck_music_extra_db=-4.0,
        )
    ]

    receipt = mix_narration_music_and_sfx(
        tenant_id="tenant-alpha",
        job_id="job-short-83",
        narration_wav_path=narration_wav,
        music_wav_path=music_wav,
        output_wav_path=mixed_out,
        sfx_cues=cues,
        ceiling_dbfs=-1.0,
        loop_for_shorts=True,
        signing_secret=secret,
    )

    assert verify_audio_mix_receipt(receipt, signing_secret=secret) is True
    assert receipt.clipped_sample_count == 0
    assert receipt.peak_dbfs <= -0.99
    assert receipt.speech_to_bed_snr_db >= 12.0
    # Music swells higher during non-speech pause windows than during ducked speech windows!
    assert receipt.pause_music_rms_dbfs > receipt.ducked_music_during_speech_dbfs + 6.0

    sr, ch, master_samples = _read_wav_frames(mixed_out)
    assert sr == 16_000
    assert ch == 2
    ceiling_int16 = math.ceil(32767 * (10.0 ** (-1.0 / 20.0))) + 1
    assert max(abs(s) for s in master_samples) <= ceiling_int16

    # Deterministic, shell-injection-safe ffmpeg -filter_complex builder
    fg = build_ffmpeg_sidechain_filtergraph(
        ducking_config=DuckingConfig(),
        sfx_cues=cues,
        ceiling_dbfs=-1.0,
    )
    assert "sidechaincompress=" in fg
    assert "adelay=1550:all=1" in fg
    assert "amix=inputs=3" in fg
    assert "alimiter=" in fg

    # Unsafe stream label injection rejected with 422
    with pytest.raises(MusicDuckingValidationError) as fg_exc:
        build_ffmpeg_sidechain_filtergraph(
            ducking_config=DuckingConfig(),
            sfx_cues=cues,
            narration_label="0:a;system(id)",
        )
    assert fg_exc.value.status_code == 422


def test_receipt_store_tenant_isolation_tamper_symlink_and_ast_hygiene(tmp_path: Path) -> None:
    secret = secrets.token_urlsafe(32)
    db_path = tmp_path / "ducking_ledger.sqlite3"
    store = MusicDuckingStore(db_path=db_path, signing_secret=secret)
    assert store.inspect_pragmas() == {
        "journal_mode": "wal",
        "busy_timeout": 5000,
        "foreign_keys": 1,
    }
    assert secret not in repr(store)

    vo_wav = tmp_path / "vo_iso.wav"
    bed_wav = tmp_path / "bed_iso.wav"
    out_wav = tmp_path / "out_iso.wav"
    _write_synth_wav(vo_wav, segments=[(0.2, 0.0, 0.0), (0.6, 220.0, 0.55), (0.4, 0.0, 0.0)])
    _write_synth_wav(bed_wav, segments=[(0.8, 330.0, 0.35)])

    receipt = mix_narration_music_and_sfx(
        tenant_id="tenant-one",
        job_id="job-iso-1",
        narration_wav_path=vo_wav,
        music_wav_path=bed_wav,
        output_wav_path=out_wav,
        signing_secret=secret,
    )
    store.save_mix_receipt(receipt)
    loaded = store.get_mix_receipt("tenant-one", receipt.receipt_id)
    assert loaded.receipt_id == receipt.receipt_id
    assert len(store.list_mix_receipts("tenant-one", job_id="job-iso-1")) == 1

    # Cross-tenant lookup -> 404 MusicDuckingNotFoundError
    with pytest.raises(MusicDuckingNotFoundError) as nf_exc:
        store.get_mix_receipt("tenant-two", receipt.receipt_id)
    assert nf_exc.value.status_code == 404

    # Tampered receipt rejected with 422 both directly and on SQLite load
    tampered = receipt.model_copy(update={"speech_to_bed_snr_db": 99.0})
    with pytest.raises(MusicDuckingValidationError) as tamp_exc:
        verify_audio_mix_receipt(tampered, signing_secret=secret)
    assert tamp_exc.value.status_code == 422

    with sqlite3.connect(db_path) as raw_conn:
        raw_conn.execute(
            "UPDATE audio_mix_receipts SET speech_to_bed_snr_db = 99.0 WHERE receipt_id = ?",
            (receipt.receipt_id,),
        )
        raw_conn.commit()
    with pytest.raises(MusicDuckingValidationError):
        store.get_mix_receipt("tenant-one", receipt.receipt_id)

    # Symlink narration WAV & symlink DB rejected with 422; OS TemporaryDirectory remains portable
    sym_vo = tmp_path / "sym_vo.wav"
    sym_vo.symlink_to(vo_wav)
    with pytest.raises(MusicDuckingValidationError) as sym_exc:
        compute_ducking_envelope(sym_vo)
    assert sym_exc.value.status_code == 422

    sym_db = tmp_path / "sym_db.sqlite3"
    sym_db.symlink_to(db_path)
    with pytest.raises(MusicDuckingValidationError):
        MusicDuckingStore(db_path=sym_db, signing_secret=secret)

    with tempfile.TemporaryDirectory() as std_tmp:
        portable_store = MusicDuckingStore(db_path=Path(std_tmp) / "ok.sqlite3", signing_secret=secret)
        assert portable_store.inspect_pragmas()["journal_mode"] == "wal"

    # AST & token hygiene scan across module + test file
    repo_root = Path(__file__).resolve().parents[1]
    mod_path = repo_root / "src" / "video_studio" / "music_ducking_mixer.py"
    this_path = Path(__file__).resolve()
    allowed_external = {"pydantic", "pytest"}
    banned_roots = {
        "cv2",
        "scenedetect",
        "numpy",
        "scipy",
        "packaging",
        "yaml",
        "defusedxml",
        "sqlalchemy",
    }
    env_token_re = re.compile(r"\b" + "VS" + r"_[A-Z0-9_]+\b")

    for target in (mod_path, this_path):
        src_text = target.read_text(encoding="utf-8")
        assert env_token_re.search(src_text) is None
        tree = ast.parse(src_text, filename=str(target))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                roots = [node.module.split(".")[0]]
            else:
                continue
            for root in roots:
                assert root not in banned_roots
                if target == mod_path:
                    assert root in sys.stdlib_module_names or root in {"pydantic", "video_studio"}
                else:
                    assert root in sys.stdlib_module_names or root in allowed_external | {"video_studio"}
    assert os.path.exists(mod_path)
