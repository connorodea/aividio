from __future__ import annotations

import array
import ast
import math
import sqlite3
import wave
from contextlib import closing
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from video_studio.golden_render_regression import (
    CANONICAL_CONTAINER_SPECS,
    BaselineStalePreconditionError,
    GoldenBaselineNotFoundError,
    GoldenBaselineStore,
    GoldenRegressionValidationError,
    GoldenSigningKey,
    compare_golden_frame_sequence,
    compare_golden_pcm_audio,
    issue_golden_regression_receipt,
    verify_container_stream_contract,
    verify_golden_regression_receipt,
)


def _make_reference_frame(width: int = 160, height: int = 128) -> Image.Image:
    img = Image.new("RGB", (width, height))
    px = img.load()
    assert px is not None
    for y in range(height):
        for x in range(width):
            px[x, y] = ((x * 2) % 256, (y * 2) % 256, ((x + y) * 2) % 256)
    draw = ImageDraw.Draw(img)
    # Bright caption bar in bottom-right tile
    draw.rectangle([122, 98, 156, 122], fill=(250, 250, 245))
    return img


def _write_pcm16_wav(
    path: Path,
    samples: list[int],
    *,
    sample_rate_hz: int = 16_000,
    channels: int = 1,
) -> Path:
    pcm = array.array("h", [max(-32768, min(32767, s)) for s in samples])
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate_hz)
        wf.writeframes(pcm.tobytes())
    return path


def test_compare_golden_frame_sequence_subpixel_drift_localized_regression_and_bomb_guard() -> None:
    ref_frame = _make_reference_frame()

    # 1. Cross-platform +-1 LSB rounding -> EXACT_OR_SUBPIXEL_EQUIVALENT (ALLOW)
    subpixel_frame = ref_frame.copy()
    spx = subpixel_frame.load()
    assert spx is not None
    for y in range(0, 128, 2):
        for x in range(0, 160, 2):
            r, g, b = spx[x, y]
            spx[x, y] = (min(255, r + 1), g, max(0, b - 1))

    eq_report = compare_golden_frame_sequence([ref_frame], [subpixel_frame])
    assert eq_report.overall_classification == "EXACT_OR_SUBPIXEL_EQUIVALENT"
    assert eq_report.gate_action == "ALLOW"
    f0 = eq_report.frames[0]
    assert f0.psnr_db >= 48.0
    assert 0.995 <= f0.block_ssim <= 1.0
    assert f0.dhash_hamming <= 1
    assert f0.max_tile_mae <= 1.5

    # 2. Mild uniform codec quantization (+-2..3 LSB across frame) -> TOLERATED_CODEC_DRIFT (ALLOW)
    codec_frame = ref_frame.copy()
    cpx = codec_frame.load()
    assert cpx is not None
    for y in range(128):
        for x in range(160):
            r, g, b = cpx[x, y]
            delta = 3 if (x + y) % 2 == 0 else -3
            cpx[x, y] = (
                max(0, min(255, r + delta)),
                max(0, min(255, g - delta)),
                max(0, min(255, b + delta)),
            )

    drift_report = compare_golden_frame_sequence([ref_frame], [codec_frame])
    assert drift_report.overall_classification == "TOLERATED_CODEC_DRIFT"
    assert drift_report.gate_action == "ALLOW"

    # 3. Missing localized caption box in bottom-right tile (global PSNR stays fairly high,
    #    but 4x4 grid max_tile_mae spikes!) -> VISUAL_REGRESSION_DETECTED (BLOCK)
    missing_caption_frame = ref_frame.copy()
    draw = ImageDraw.Draw(missing_caption_frame)
    draw.rectangle([122, 98, 156, 122], fill=(15, 15, 15))

    reg_report = compare_golden_frame_sequence([ref_frame], [missing_caption_frame])
    assert reg_report.overall_classification == "VISUAL_REGRESSION_DETECTED"
    assert reg_report.gate_action == "BLOCK"
    assert reg_report.frames[0].max_tile_mae > 20.0

    # 4. > 36,000,000 pixel decompression bomb guard -> 422 GoldenRegressionValidationError
    huge_lazy = Image.new("RGB", (6100, 6100))  # 37.21M > 36M
    with pytest.raises(GoldenRegressionValidationError) as bomb_exc:
        compare_golden_frame_sequence([huge_lazy], [huge_lazy])
    assert bomb_exc.value.status_code == 422


def test_compare_golden_pcm_audio_envelope_dropout_clipping_and_sync_drift(tmp_path: Path) -> None:
    sr = 16_000
    # 0.50s (8,000 samples) clean 440Hz sine at ~-6 dBFS (amplitude 16,000)
    ref_samples = [int(16_000 * math.sin(2.0 * math.pi * 440.0 * (i / sr))) for i in range(8_000)]
    ref_wav = _write_pcm16_wav(tmp_path / "ref.wav", ref_samples, sample_rate_hz=sr)

    # Slight 0.2 dB gain jitter (~2% amplitude) -> AUDIO_EQUIVALENT (ALLOW)
    ok_samples = [int(s * 1.02) for s in ref_samples]
    ok_wav = _write_pcm16_wav(tmp_path / "cand_ok.wav", ok_samples, sample_rate_hz=sr)
    ok_res = compare_golden_pcm_audio(ref_wav, ok_wav)
    assert ok_res.verdict == "AUDIO_EQUIVALENT"
    assert ok_res.gate_action == "ALLOW"
    assert ok_res.max_window_rms_delta_db <= 1.5

    # Newly introduced 100ms silence dropout in middle -> AUDIO_REGRESSION_DETECTED (BLOCK)
    dropout_samples = list(ref_samples)
    for idx in range(3_200, 4_800):
        dropout_samples[idx] = 0
    drop_wav = _write_pcm16_wav(tmp_path / "cand_dropout.wav", dropout_samples, sample_rate_hz=sr)
    drop_res = compare_golden_pcm_audio(ref_wav, drop_wav)
    assert drop_res.verdict == "AUDIO_REGRESSION_DETECTED"
    assert drop_res.gate_action == "BLOCK"
    assert drop_res.dropout_window_count >= 1

    # Newly introduced 0 dBFS hard digital clipping -> AUDIO_REGRESSION_DETECTED (BLOCK)
    clipped_samples = [max(-32767, min(32767, int(s * 3.0))) for s in ref_samples]
    clip_wav = _write_pcm16_wav(tmp_path / "cand_clip.wav", clipped_samples, sample_rate_hz=sr)
    clip_res = compare_golden_pcm_audio(ref_wav, clip_wav)
    assert clip_res.verdict == "AUDIO_REGRESSION_DETECTED"
    assert clip_res.gate_action == "BLOCK"
    assert clip_res.newly_clipped_samples > 0

    # Duration sync drift > 20ms (add 640 samples = 40ms at 16kHz) -> AUDIO_REGRESSION_DETECTED
    drift_samples = [*ref_samples, *ref_samples[:640]]
    drift_wav = _write_pcm16_wav(tmp_path / "cand_drift.wav", drift_samples, sample_rate_hz=sr)
    drift_res = compare_golden_pcm_audio(ref_wav, drift_wav)
    assert drift_res.verdict == "AUDIO_REGRESSION_DETECTED"
    assert drift_res.duration_drift_ms == pytest.approx(40.0)


def test_verify_container_stream_contract_shorts_and_safari_vfr_bitrate_failures() -> None:
    shorts_spec = CANONICAL_CONTAINER_SPECS["youtube_shorts_1080x1920"]
    valid_probe = {
        "format": {
            "format_name": "mov,mp4,m4a,3gp,3g2,mj2",
            "moov_at_front": True,
        },
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "h264",
                "width": 1080,
                "height": 1920,
                "sample_aspect_ratio": "1:1",
                "pix_fmt": "yuv420p",
                "color_space": "bt709",
                "r_frame_rate": "30/1",
                "avg_frame_rate": "30/1",
                "bit_rate": "8200000",
                "keyframe_interval_s": 2.0,
            },
            {
                "codec_type": "audio",
                "codec_name": "aac",
                "sample_rate": "48000",
                "channels": 2,
            },
        ],
    }
    clean_contract = verify_container_stream_contract(valid_probe, spec=shorts_spec)
    assert clean_contract.passed is True
    assert clean_contract.gate_action == "ALLOW"
    assert clean_contract.violations == ()

    # Broken render: yuv444p (breaks Safari/iOS), VFR drift (30/1 vs 24/1), +50% bitrate blowup, missing faststart
    broken_probe = {
        "format": {
            "format_name": "mov,mp4",
            "moov_at_front": False,
        },
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "h264",
                "width": 1080,
                "height": 1920,
                "sample_aspect_ratio": "1:1",
                "pix_fmt": "yuv444p",
                "color_space": "smpte170m",
                "r_frame_rate": "30/1",
                "avg_frame_rate": "24/1",
                "bit_rate": "13500000",
                "keyframe_interval_s": 5.0,
            },
            {
                "codec_type": "audio",
                "codec_name": "aac",
                "sample_rate": "44100",
                "channels": 2,
            },
        ],
    }
    bad_contract = verify_container_stream_contract(broken_probe, spec=shorts_spec)
    assert bad_contract.passed is False
    assert bad_contract.gate_action == "BLOCK"
    codes = {v.code for v in bad_contract.violations}
    assert "pixel_format_mismatch" in codes
    assert "variable_frame_rate_drift" in codes
    assert "video_bitrate_out_of_bounds" in codes
    assert "faststart_moov_missing" in codes


def test_audited_baseline_ratchet_cas_409_wal_store_receipt_and_symlinks(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "golden_store" / "baselines.sqlite3"
    store = GoldenBaselineStore(db_path)
    assert store.inspect_connection_pragmas() == {
        "journal_mode": "wal",
        "busy_timeout": 5000,
        "foreign_keys": 1,
    }
    with closing(sqlite3.connect(db_path)) as raw_conn:
        assert str(raw_conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"

    v1 = store.ratify_golden_baseline(
        tenant_id="tenant_studio_main",
        suite_id="shorts_typography_v1",
        case_id="case_ken_burns_title",
        new_baseline_sha256="a" * 64,
        previous_baseline_sha256=None,
        operator_id="user_connor",
        pr_or_ticket_ref="PR-312",
        reason="Initial canonical Shorts 1080x1920 golden baseline.",
        ratified_at_epoch_s=1_762_600_000,
    )
    assert v1.version == 1
    assert v1.baseline_sha256 == "a" * 64

    # Stale / mismatched previous_baseline_sha256 MUST fail with 409 BaselineStalePreconditionError
    with pytest.raises(BaselineStalePreconditionError) as cas_exc:
        store.ratify_golden_baseline(
            tenant_id="tenant_studio_main",
            suite_id="shorts_typography_v1",
            case_id="case_ken_burns_title",
            new_baseline_sha256="b" * 64,
            previous_baseline_sha256="f" * 64,
            operator_id="user_connor",
            pr_or_ticket_ref="PR-312",
            reason="Attempted overwrite with stale CAS digest.",
            ratified_at_epoch_s=1_762_600_100,
        )
    assert cas_exc.value.status_code == 409

    # Valid CAS ratchet increments version to 2 and appends immutable audit trail
    v2 = store.ratify_golden_baseline(
        tenant_id="tenant_studio_main",
        suite_id="shorts_typography_v1",
        case_id="case_ken_burns_title",
        new_baseline_sha256="b" * 64,
        previous_baseline_sha256="a" * 64,
        operator_id="user_connor",
        pr_or_ticket_ref="PR-312",
        reason="Updated kerning table for Inter Display headline.",
        ratified_at_epoch_s=1_762_600_200,
    )
    assert v2.version == 2
    assert len(store.list_ratification_audit_log("tenant_studio_main", "shorts_typography_v1")) == 2

    # Cross-tenant / cross-suite lookup raises 404 GoldenBaselineNotFoundError
    with pytest.raises(GoldenBaselineNotFoundError) as nf_exc:
        store.get_golden_baseline(
            tenant_id="tenant_other",
            suite_id="shorts_typography_v1",
            case_id="case_ken_burns_title",
        )
    assert nf_exc.value.status_code == 404

    # Issue and verify HMAC-SHA256 GoldenRegressionReceipt + tamper check (422)
    signing_key = GoldenSigningKey.from_raw_bytes(
        key_id="golden-hmac-v1",
        raw_key=b"golden-render-regression-hmac32!",
    )
    assert "REDACTED" in repr(signing_key)
    assert "REDACTED" in str(signing_key)
    assert "hmac32" not in repr(signing_key)

    ref_img = _make_reference_frame(64, 64)
    vis_rep = compare_golden_frame_sequence([ref_img], [ref_img])
    receipt = issue_golden_regression_receipt(
        tenant_id="tenant_studio_main",
        suite_id="shorts_typography_v1",
        case_id="case_ken_burns_title",
        baseline_sha256=v2.baseline_sha256,
        visual_report=vis_rep,
        audio_report=None,
        container_report=None,
        issued_at_epoch_s=1_762_600_300,
        signing_key=signing_key,
    )
    assert verify_golden_regression_receipt(receipt, signing_key=signing_key) is True

    tampered = receipt.model_copy(update={"gate_action": "BLOCK"})
    with pytest.raises(GoldenRegressionValidationError) as tamper_exc:
        verify_golden_regression_receipt(tampered, signing_key=signing_key)
    assert tamper_exc.value.status_code == 422

    # Symlink db_path rejected with 422
    sym_db = tmp_path / "symlink_golden.sqlite3"
    sym_db.symlink_to(db_path)
    with pytest.raises(GoldenRegressionValidationError) as sym_exc:
        GoldenBaselineStore(sym_db)
    assert sym_exc.value.status_code == 422


def test_module_ast_stdlib_pydantic_and_pil_only() -> None:
    mod_path = Path(__file__).resolve().parents[1] / "src" / "video_studio" / "golden_render_regression.py"
    source = mod_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(mod_path))

    allowed_roots = {
        "__future__",
        "array",
        "contextlib",
        "dataclasses",
        "datetime",
        "enum",
        "hashlib",
        "hmac",
        "io",
        "json",
        "math",
        "os",
        "pathlib",
        "re",
        "sqlite3",
        "stat",
        "struct",
        "sys",
        "time",
        "typing",
        "uuid",
        "wave",
        "PIL",
        "pydantic",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root in allowed_roots, f"Disallowed import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            root = node.module.split(".")[0]
            assert root in allowed_roots, f"Disallowed from-import: {node.module}"
