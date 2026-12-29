from __future__ import annotations

import ast
import math
import os
import re
import secrets
import shutil
import sqlite3
import struct
import sys
import tempfile
import wave
from pathlib import Path

import pytest

from video_studio.dubbing_sync import (
    DubAudioSegmentInput,
    DubbingSyncNotFoundError,
    DubbingSyncStore,
    DubbingSyncValidationError,
    DubSourceCue,
    LocalizedTrackInput,
    assemble_synced_dub_track,
    build_atempo_filter_chain,
    build_multilang_track_manifest,
    compute_segment_tempo_plan,
    parse_bcp47_locale,
    plan_isochronous_dub_budget,
    verify_dub_manifest,
)


def _write_sine_wav(
    path: Path,
    *,
    duration_s: float,
    freq_hz: float = 220.0,
    sample_rate_hz: int = 24000,
) -> Path:
    num_frames = max(1, round(duration_s * sample_rate_hz))
    buf = bytearray(num_frames * 2)
    amp = 10_000
    two_pi_f = 2.0 * math.pi * freq_hz / sample_rate_hz
    for idx in range(num_frames):
        sample = int(amp * math.sin(two_pi_f * idx))
        struct.pack_into("<h", buf, idx * 2, sample)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate_hz)
        wf.writeframes(bytes(buf))
    return path


def test_bcp47_validation_rtl_detection_and_isochronous_budget_planner() -> None:
    # Valid locales including UN M.49 (es-419), regional tags, and RTL languages
    es_latam = parse_bcp47_locale("es-419")
    assert es_latam.bcp47_tag == "es-419"
    assert es_latam.language == "es"
    assert es_latam.region == "419"
    assert es_latam.is_rtl is False
    assert es_latam.expansion_factor >= 1.15

    ar_sa = parse_bcp47_locale("ar-SA")
    assert ar_sa.bcp47_tag == "ar-SA"
    assert ar_sa.is_rtl is True

    ja_jp = parse_bcp47_locale("ja-JP")
    assert ja_jp.bcp47_tag == "ja-JP"
    assert ja_jp.is_rtl is False

    # Reject malformed or unknown BCP-47 tags with 422
    for bad_tag in ("", "english_USA", "zz-ZZ", "en--US", "123-US", "es-99999"):
        with pytest.raises(DubbingSyncValidationError) as exc:
            parse_bcp47_locale(bad_tag)
        assert exc.value.status_code == 422

    # Isochronous dub budget flags cues whose verbose translation would exceed max_tempo_ratio (1.25x)
    cues = [
        DubSourceCue(
            cue_id="cue-1",
            start_s=0.0,
            end_s=1.8,
            source_text="Welcome back creators.",
            translated_text="Bienvenidos de nuevo creadores.",
        ),
        DubSourceCue(
            cue_id="cue-2",
            start_s=2.0,
            end_s=2.9,  # tight 0.9s window
            source_text="Ship fast now.",
            translated_text=(
                "Publica tus videos inmediatamente con sincronizacion automatica "
                "profesional en todos los canales globales ahora mismo."
            ),
        ),
    ]
    budget = plan_isochronous_dub_budget(cues, target_locale="es-419", max_tempo_ratio=1.25)
    assert budget.locale.bcp47_tag == "es-419"
    assert len(budget.cues) == 2
    assert budget.cues[0].exceeds_max_tempo is False
    assert budget.cues[1].exceeds_max_tempo is True
    assert budget.cues[1].needs_script_condensation is True
    assert budget.cues[1].recommended_char_trim > 0
    assert budget.condensation_required_count == 1


def test_atempo_chain_and_multi_scene_wav_sync_es419_and_jajp(tmp_path: Path) -> None:
    # Extreme tempo decomposition into [0.5, 2.0] ffmpeg atempo stages
    fast_chain = build_atempo_filter_chain(2.6)
    assert len(fast_chain) == 2
    fast_vals = [float(stage.split("=")[1]) for stage in fast_chain]
    assert all(0.5 <= v <= 2.0 for v in fast_vals)
    assert math.prod(fast_vals) == pytest.approx(2.6, rel=1e-5)

    slow_chain = build_atempo_filter_chain(0.4)
    assert len(slow_chain) == 2
    slow_vals = [float(stage.split("=")[1]) for stage in slow_chain]
    assert all(0.5 <= v <= 2.0 for v in slow_vals)
    assert math.prod(slow_vals) == pytest.approx(0.4, rel=1e-5)

    # Exceeding max_tempo (1.25x) raises 422 needs_text_condensation unless extreme chain explicitly allowed
    overlong_wav = _write_sine_wav(tmp_path / "overlong.wav", duration_s=2.40)
    with pytest.raises(DubbingSyncValidationError) as over_exc:
        compute_segment_tempo_plan(
            cue_id="over-1",
            wav_path=overlong_wav,
            target_start_s=0.0,
            target_end_s=1.0,
            max_tempo=1.25,
        )
    assert over_exc.value.status_code == 422
    assert "needs_text_condensation" in over_exc.value.detail

    extreme_plan = compute_segment_tempo_plan(
        cue_id="over-1",
        wav_path=overlong_wav,
        target_start_s=0.0,
        target_end_s=1.0,
        max_tempo=1.25,
        allow_extreme_chained_atempo=True,
    )
    assert len(extreme_plan.atempo_stages) == 2

    # Synthesize multi-scene TTS WAV segments for es-419 (slightly expanded ~1.18x) and ja-JP (~0.92x..1.10x)
    es_seg1 = _write_sine_wav(tmp_path / "es_s1.wav", duration_s=1.42, freq_hz=210.0)  # window 0.20..1.40 (1.20s)
    es_seg2 = _write_sine_wav(tmp_path / "es_s2.wav", duration_s=1.10, freq_hz=260.0)  # window 1.65..2.85 (1.20s)
    es_seg3 = _write_sine_wav(tmp_path / "es_s3.wav", duration_s=1.32, freq_hz=310.0)  # window 3.10..4.20 (1.10s)

    es_master = tmp_path / "master_es_419.wav"
    es_result = assemble_synced_dub_track(
        segments=[
            DubAudioSegmentInput(
                cue_id="sc-1",
                start_s=0.20,
                end_s=1.40,
                wav_path=es_seg1,
                translated_text="Primera escena lista para publicar.",
            ),
            DubAudioSegmentInput(
                cue_id="sc-2",
                start_s=1.65,
                end_s=2.85,
                wav_path=es_seg2,
                translated_text="Segunda escena con ritmo natural.",
            ),
            DubAudioSegmentInput(
                cue_id="sc-3",
                start_s=3.10,
                end_s=4.20,
                wav_path=es_seg3,
                translated_text="Final limpio sin desfase.",
            ),
        ],
        output_wav_path=es_master,
        total_duration_s=4.50,
        bcp47_locale="es-419",
        sample_rate_hz=24000,
    )

    assert es_master.is_file()
    assert es_result.max_drift_ms <= 40.0
    assert abs(es_result.duration_s - 4.50) <= 0.020
    if shutil.which("ffmpeg") is not None:
        assert all(rep.used_ffmpeg is True for rep in es_result.segments)
    for idx, seg_rep in enumerate(es_result.segments):
        assert abs(seg_rep.actual_start_s - seg_rep.target_start_s) <= 0.040
        assert abs(seg_rep.actual_window_end_s - seg_rep.target_end_s) <= 0.040
        if idx > 0:
            assert seg_rep.actual_start_s >= es_result.segments[idx - 1].actual_window_end_s - 1e-9

    # Also test ja-JP multi-scene assembly + pure-stdlib fallback (`prefer_ffmpeg=False`) for CI portability
    ja_seg1 = _write_sine_wav(tmp_path / "ja_s1.wav", duration_s=1.02, freq_hz=240.0)  # window 0.15..1.35 (1.20s)
    ja_seg2 = _write_sine_wav(tmp_path / "ja_s2.wav", duration_s=1.38, freq_hz=290.0)  # window 1.60..2.80 (1.20s)
    ja_master = tmp_path / "master_ja_jp.wav"
    ja_result = assemble_synced_dub_track(
        segments=[
            DubAudioSegmentInput(
                cue_id="ja-1",
                start_s=0.15,
                end_s=1.35,
                wav_path=ja_seg1,
                translated_text="最初のシーンを正確に同期します。",
            ),
            DubAudioSegmentInput(
                cue_id="ja-2",
                start_s=1.60,
                end_s=2.80,
                wav_path=ja_seg2,
                translated_text="次のカットもズレなく再生されます。",
            ),
        ],
        output_wav_path=ja_master,
        total_duration_s=3.20,
        bcp47_locale="ja-JP",
        sample_rate_hz=24000,
        prefer_ffmpeg=False,
    )
    assert ja_result.max_drift_ms <= 40.0
    assert abs(ja_result.duration_s - 3.20) <= 0.020
    with wave.open(str(ja_master), "rb") as wf:
        measured_dur = wf.getnframes() / float(wf.getframerate())
    assert abs(measured_dur - 3.20) <= 0.020


def test_multilang_manifest_rtl_captions_symlink_guards_and_hmac_tamper(tmp_path: Path) -> None:
    signing_secret = secrets.token_urlsafe(32)
    ar_seg = _write_sine_wav(tmp_path / "ar_s1.wav", duration_s=1.10, freq_hz=220.0)
    ar_wav = tmp_path / "dub_ar.wav"
    ar_sync = assemble_synced_dub_track(
        segments=[
            DubAudioSegmentInput(
                cue_id="ar-1",
                start_s=0.10,
                end_s=1.30,
                wav_path=ar_seg,
                translated_text="مرحبا بكم في الاستوديو!",
            )
        ],
        output_wav_path=ar_wav,
        total_duration_s=1.60,
        bcp47_locale="ar-SA",
    )

    pack_dir = tmp_path / "pack_out"
    manifest = build_multilang_track_manifest(
        tenant_id="tenant-alpha",
        project_id="proj-global-01",
        source_locale="en-US",
        tracks=[
            LocalizedTrackInput(
                synced_track=ar_sync,
                localized_title="جولة سريعة في الاستوديو",
                localized_description="وصف الحلقة باللغة العربية مع دبلجة متزامنة.",
            )
        ],
        output_dir=pack_dir,
        signing_secret=signing_secret,
    )
    assert len(manifest.tracks) == 1
    ar_entry = manifest.tracks[0]
    assert ar_entry.bcp47_locale == "ar-SA"
    assert ar_entry.is_rtl is True
    vtt_content = Path(ar_entry.vtt_path).read_text(encoding="utf-8")
    srt_content = Path(ar_entry.srt_path).read_text(encoding="utf-8")
    # RTL cues include direction:rtl in WebVTT and Unicode RLE/RLM bidi marks
    assert "direction:rtl" in vtt_content
    assert "\u202b" in vtt_content
    assert "\u200f" in srt_content
    assert verify_dub_manifest(manifest, signing_secret=signing_secret) is True

    # Tampered manifest must raise 422
    tampered = manifest.model_copy(update={"project_id": "proj-hijacked"})
    with pytest.raises(DubbingSyncValidationError) as tamp_exc:
        verify_dub_manifest(tampered, signing_secret=signing_secret)
    assert tamp_exc.value.status_code == 422

    # Overlong YouTube title (> 100 chars) rejected with 422
    with pytest.raises(DubbingSyncValidationError) as title_exc:
        build_multilang_track_manifest(
            tenant_id="tenant-alpha",
            project_id="proj-global-01",
            source_locale="en-US",
            tracks=[
                LocalizedTrackInput(
                    synced_track=ar_sync,
                    localized_title="T" * 101,
                    localized_description="Valid description",
                )
            ],
            output_dir=tmp_path / "bad_title_pack",
            signing_secret=signing_secret,
        )
    assert title_exc.value.status_code == 422

    # Symlink WAV input rejected with 422; standard OS TemporaryDirectory works cleanly
    sym_wav = tmp_path / "sym_input.wav"
    sym_wav.symlink_to(ar_seg)
    with pytest.raises(DubbingSyncValidationError) as sym_exc:
        compute_segment_tempo_plan(
            cue_id="sym-1",
            wav_path=sym_wav,
            target_start_s=0.0,
            target_end_s=1.2,
        )
    assert sym_exc.value.status_code == 422

    with tempfile.TemporaryDirectory() as std_tmp:
        tmp_out = Path(std_tmp) / "portable_dub.wav"
        res = assemble_synced_dub_track(
            segments=[
                DubAudioSegmentInput(
                    cue_id="p-1",
                    start_s=0.10,
                    end_s=1.30,
                    wav_path=ar_seg,
                    translated_text="اختبار",
                )
            ],
            output_wav_path=tmp_out,
            total_duration_s=1.50,
            bcp47_locale="ar-SA",
            prefer_ffmpeg=False,
        )
        assert res.max_drift_ms <= 40.0


def test_sqlite_wal_store_tenant_isolation_and_repo_invariants(tmp_path: Path) -> None:
    db_path = tmp_path / "dubbing_sync.sqlite3"
    signing_secret = secrets.token_urlsafe(32)
    store = DubbingSyncStore(db_path=db_path, signing_secret=signing_secret)
    assert store.inspect_pragmas() == {
        "journal_mode": "wal",
        "busy_timeout": 5000,
        "foreign_keys": 1,
    }
    assert signing_secret not in repr(store)

    seg_wav = _write_sine_wav(tmp_path / "store_seg.wav", duration_s=0.95)
    synced = assemble_synced_dub_track(
        segments=[
            DubAudioSegmentInput(
                cue_id="s-1",
                start_s=0.10,
                end_s=1.10,
                wav_path=seg_wav,
                translated_text="Best Buy audio dubbing check.",
            )
        ],
        output_wav_path=tmp_path / "store_master.wav",
        total_duration_s=1.30,
        bcp47_locale="fr-FR",
        prefer_ffmpeg=False,
    )
    manifest = build_multilang_track_manifest(
        tenant_id="tenant-one",
        project_id="proj-dub-99",
        source_locale="en-US",
        tracks=[
            LocalizedTrackInput(
                synced_track=synced,
                localized_title="Verification audio",
                localized_description="Description VF",
            )
        ],
        output_dir=tmp_path / "store_pack",
        signing_secret=signing_secret,
    )
    store.save_manifest(manifest)

    fetched = store.get_manifest("tenant-one", manifest.manifest_id)
    assert fetched.manifest_id == manifest.manifest_id
    assert len(store.list_manifests("tenant-one")) == 1

    # Cross-tenant isolation -> 404 DubbingSyncNotFoundError
    with pytest.raises(DubbingSyncNotFoundError) as nf_exc:
        store.get_manifest("tenant-two", manifest.manifest_id)
    assert nf_exc.value.status_code == 404

    # SQLite row tamper -> 422 DubbingSyncValidationError
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE dubbing_sync_manifests SET source_locale = 'de-DE' WHERE manifest_id = ?",
            (manifest.manifest_id,),
        )
        conn.commit()
    with pytest.raises(DubbingSyncValidationError) as db_tamp_exc:
        store.get_manifest("tenant-one", manifest.manifest_id)
    assert db_tamp_exc.value.status_code == 422

    # AST & hygiene checks on both files
    repo_root = Path(__file__).resolve().parents[1]
    mod_path = repo_root / "src" / "video_studio" / "dubbing_sync.py"
    test_path = Path(__file__).resolve()

    mod_tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))
    allowed_roots = set(sys.stdlib_module_names) | {"pydantic"}
    for node in ast.walk(mod_tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert root in allowed_roots, f"Disallowed import in dubbing_sync.py: {root}"
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            root = node.module.split(".")[0]
            assert root in allowed_roots, f"Disallowed from-import in dubbing_sync.py: {root}"

    env_pat = re.compile("V" + "S_[A-Z0-9_]+")
    banned_tokens = [
        "quick" + "lotz",
        "quick" + "bidz",
        "buy" + "lotz",
        "upscaled" + "inc",
        "cpodea" + "5",
        "tech" + "liquidators",
    ]
    secret_prefixes = [
        "sk" + "_live_",
        "sk" + "_test_",
        "wh" + "sec_",
        "gh" + "p_",
        "AK" + "IA",
    ]
    for path in (mod_path, test_path):
        txt = path.read_text(encoding="utf-8")
        assert env_pat.search(txt) is None, f"Forbidden env token in {path.name}"
        low = txt.lower()
        for tok in banned_tokens:
            assert tok not in low, f"Forbidden token in {path.name}"
        for pref in secret_prefixes:
            assert pref not in txt, f"Forbidden static secret prefix in {path.name}"

    evidence_dir = Path("/Volumes/GDriveODEA/lanes/ff-agy-24h/evidence")
    if evidence_dir.is_dir():
        assert os.access(evidence_dir, os.R_OK)
