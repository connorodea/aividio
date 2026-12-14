"""Unit, validation, compiler, table round-trip, and real MP4 render tests for Storyboard v1."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest

from video_studio.render import probe
from video_studio.render_spec import validate_spec_payload
from video_studio.render_spec_job import render_spec_sync
from video_studio.storyboard import (
    TABLE_COLUMNS,
    AssetRef,
    DialogueLine,
    MotionSpec,
    MusicBed,
    OverlaySpec,
    OverlayStyle,
    Scene,
    SceneAudio,
    SceneCaptions,
    SfxCue,
    SpeakerProfile,
    Storyboard,
    StoryboardProvenance,
    TransitionOut,
    VisualSpec,
    compile_storyboard_to_render_spec,
    draft_storyboard_from_brief,
    export_storyboard_csv,
    export_storyboard_markdown,
    import_storyboard_csv,
    import_storyboard_markdown,
    storyboard_json_schema,
    validate_storyboard_payload,
)


def _sample_storyboard() -> Storyboard:
    """Original fictional product launch storyboard (Solis Mini pocket solar lantern)."""
    return Storyboard(
        schema_version="1",
        title="Solis Mini Pocket Lantern Launch",
        canvas=(1080, 1920),
        fps=30,
        target_duration_ms=6000,
        music_beds=[
            MusicBed(
                id="bed_pulse",
                file="solis-pulse-118bpm.wav",
                bpm=118.0,
                gain_db=-24.0,
                tone_hz=110.0,
            )
        ],
        speakers=[
            SpeakerProfile(id="host", name="Maya", voice="en-us", real_person=False),
            SpeakerProfile(id="eng", name="Devon", voice="en-gb", real_person=False),
        ],
        scenes=[
            Scene(
                scene_id="SC-01",
                start_ms=0,
                end_ms=2000,
                dialogue=[
                    DialogueLine(
                        speaker="Maya", text="Meet Solis Mini, bright light for dark trails.", kind="voiceover"
                    )
                ],
                visual=VisualSpec(
                    asset_ref=AssetRef(solid_color="#10203A"),
                    layout="full",
                    motion=MotionSpec(type="push_in", from_scale=1.0, to_scale=1.12),
                ),
                overlays=[
                    OverlaySpec(type="banner", text="SOLIS MINI LAUNCH", position="top", start_ms=0, end_ms=1800),
                    OverlaySpec(type="accent_tag", text="NEW RELEASE", position="top_left", start_ms=200, end_ms=1600),
                ],
                captions=SceneCaptions(style="bounce", enabled=True),
                audio=SceneAudio(
                    music_bed_ref="bed_pulse",
                    duck_to_pct=25.0,
                    sfx=[SfxCue(name="shutter_click", at_ms=600, gain_db=-2.0, duration_ms=120)],
                ),
                transition_out=TransitionOut(type="whip_pan", duration_ms=300),
            ),
            Scene(
                scene_id="SC-02",
                start_ms=2000,
                end_ms=4000,
                dialogue=[
                    DialogueLine(speaker="Devon", text="Seventy two hours from one charge.", kind="dialogue"),
                ],
                visual=VisualSpec(
                    asset_ref=AssetRef(solid_color="#1D3557", secondary_solid_color="#2A4A7F"),
                    layout="split_left_right",
                    motion=MotionSpec(type="zoom_in", from_scale=1.0, to_scale=1.08),
                ),
                overlays=[
                    OverlaySpec(type="stat", text="72 HOURS RUNTIME", position="center"),
                    OverlaySpec(type="callout", text="IP67 Waterproof Shell", position="lower_third"),
                ],
                captions=SceneCaptions(style="bounce", enabled=True),
                audio=SceneAudio(
                    music_bed_ref="bed_pulse",
                    duck_to_pct=25.0,
                    sfx=[SfxCue(name="whoosh", at_ms=3000, gain_db=-2.0, duration_ms=180)],
                ),
                transition_out=TransitionOut(type="cross_fade", duration_ms=350),
            ),
            Scene(
                scene_id="SC-03",
                start_ms=4000,
                end_ms=6000,
                dialogue=[],
                visual=VisualSpec(
                    asset_ref=AssetRef(solid_color="#0D1B2A"),
                    layout="full",
                    motion=MotionSpec(type="pull_out", from_scale=1.1, to_scale=1.0),
                ),
                overlays=[
                    OverlaySpec(type="cta", text="PRE-ORDER AT SOLIS.EXAMPLE", position="bottom"),
                ],
                captions=SceneCaptions(style="bounce", enabled=True),
                audio=SceneAudio(
                    music_bed_ref="bed_pulse",
                    duck_to_pct=25.0,
                    sfx=[SfxCue(name="impact", at_ms=4800, gain_db=0.0, duration_ms=220)],
                ),
                transition_out=TransitionOut(type="fade_to_black", duration_ms=400),
            ),
        ],
        provenance=StoryboardProvenance(source="unit_test", license="original", rights_attested=True),
    )


def test_storyboard_json_schema_published():
    schema = storyboard_json_schema()
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["$id"] == "https://aividio.com/v1/schemas/storyboard/1"
    assert schema["schema_version"] == "1"
    assert "scenes" in schema["properties"]
    assert "music_beds" in schema["properties"]


def test_valid_storyboard_passes_validation():
    sb = _sample_storyboard()
    parsed, res = validate_storyboard_payload(sb.model_dump(mode="json"))
    assert parsed is not None
    assert res.valid is True
    assert res.errors == []
    assert res.summary is not None
    assert res.summary.scene_count == 3
    assert res.summary.sfx_count == 3
    assert res.summary.overlay_count == 5


def test_validation_catches_gaps_overlaps_and_duration_mismatch():
    raw = _sample_storyboard().model_dump(mode="json")
    raw["scenes"][1]["start_ms"] = 2500  # gap
    raw["scenes"][2]["start_ms"] = 3800  # overlap with SC-02 end 4000
    raw["target_duration_ms"] = 7000  # mismatch with final end 6000
    _, res = validate_storyboard_payload(raw)
    assert res.valid is False
    by_code = {e.code: e for e in res.errors}
    assert "scene_gap" in by_code
    assert by_code["scene_gap"].pointer == "/scenes/1/start_ms"
    assert "overlapping_scenes" in by_code
    assert by_code["overlapping_scenes"].pointer == "/scenes/2/start_ms"
    assert "duration_mismatch" in by_code
    assert by_code["duration_mismatch"].pointer == "/target_duration_ms"


def test_validation_catches_sfx_and_overlay_outside_scene():
    raw = _sample_storyboard().model_dump(mode="json")
    raw["scenes"][0]["audio"]["sfx"][0]["at_ms"] = 2500  # outside [0, 2000)
    raw["scenes"][0]["overlays"][0]["end_ms"] = 2200  # outside [0, 2000]
    _, res = validate_storyboard_payload(raw)
    assert res.valid is False
    ptrs = {e.pointer: e.code for e in res.errors}
    assert ptrs["/scenes/0/audio/sfx/0/at_ms"] == "sfx_out_of_scene"
    assert ptrs["/scenes/0/overlays/0/end_ms"] == "overlay_out_of_scene"


def test_validation_unsupported_transition_and_overlay_name_nearest_option():
    raw = _sample_storyboard().model_dump(mode="json")
    raw["scenes"][0]["transition_out"]["type"] = "whip_pan_super_spin"
    raw["scenes"][0]["overlays"][0]["type"] = "top_bannr"
    _, res = validate_storyboard_payload(raw)
    assert res.valid is False
    by_ptr = {e.pointer: e for e in res.errors}
    assert "/scenes/0/transition_out/type" in by_ptr
    assert "nearest supported option" in by_ptr["/scenes/0/transition_out/type"].message
    assert "whip_pan" in by_ptr["/scenes/0/transition_out/type"].message
    assert "/scenes/0/overlays/0/type" in by_ptr
    assert "nearest supported option" in by_ptr["/scenes/0/overlays/0/type"].message
    assert "banner" in by_ptr["/scenes/0/overlays/0/type"].message


def test_validation_speaker_consistency_and_real_person_consent():
    raw = _sample_storyboard().model_dump(mode="json")
    # Undeclared speaker
    raw["scenes"][0]["dialogue"][0]["speaker"] = "UnknownHost"
    # Real-person likeness without consent
    raw["scenes"][0]["visual"]["asset_ref"]["real_person_likeness"] = True
    # Real-person speaker without consent
    raw["speakers"][0]["real_person"] = True
    _, res = validate_storyboard_payload(raw)
    assert res.valid is False
    codes = {e.pointer: e.code for e in res.errors}
    assert codes["/scenes/0/dialogue/0/speaker"] == "undeclared_speaker"
    assert codes["/scenes/0/visual/asset_ref/consent_attestation"] == "missing_consent_attestation"
    assert codes["/speakers/0/consent_attestation"] == "missing_consent_attestation"

    # Providing valid ConsentAttestation satisfies consent check
    consent = {
        "attested": True,
        "speaker_name": "Maya Fictional",
        "rights_holder": "Solis Outdoor Labs",
        "statement": "Explicit signed talent release for this launch video.",
    }
    raw["scenes"][0]["dialogue"][0]["speaker"] = "Maya"
    raw["scenes"][0]["visual"]["asset_ref"]["consent_attestation"] = consent
    raw["speakers"][0]["consent_attestation"] = consent
    _, res_ok = validate_storyboard_payload(raw)
    assert res_ok.valid is True


def test_validation_text_safe_zone_fit():
    raw = _sample_storyboard().model_dump(mode="json")
    raw["scenes"][0]["overlays"][1]["text"] = "X" * 80  # accent_tag max is 36 chars
    _, res = validate_storyboard_payload(raw)
    assert res.valid is False
    assert any(e.pointer == "/scenes/0/overlays/1/text" and e.code == "text_exceeds_safe_zone" for e in res.errors)


def test_compiler_produces_valid_render_spec_v1_with_ducking_and_tracks():
    sb = _sample_storyboard()
    spec_a = compile_storyboard_to_render_spec(sb, seed=7, narration_mode="espeak")
    spec_b = compile_storyboard_to_render_spec(sb, seed=7, narration_mode="espeak")
    assert spec_a.model_dump(mode="json") == spec_b.model_dump(mode="json")  # deterministic

    validated, vr = validate_spec_payload(spec_a.model_dump(mode="json"))
    assert validated is not None
    assert vr.valid is True, vr.errors
    assert spec_a.schema_version == "1"
    assert spec_a.effective_duration_ms() == 6000
    assert spec_a.caption_preset is not None and spec_a.caption_preset.style == "bounce"

    tracks_by_id = {t.id: t for t in spec_a.tracks}
    assert {"visuals", "visuals_secondary", "overlays", "captions", "narration", "music_bed", "sfx"} <= set(
        tracks_by_id
    )

    # Music bed must be ducked on SC-01/SC-02 (speech active) and unducked on SC-03 (no dialogue)
    bed_clips = tracks_by_id["music_bed"].clips
    assert len(bed_clips) == 3
    assert bed_clips[0].gain_db < bed_clips[2].gain_db - 10.0  # 25% ducking ~= -12 dB
    assert bed_clips[1].gain_db < bed_clips[2].gain_db - 10.0
    assert bed_clips[2].gain_db == pytest.approx(-24.0, abs=0.01)

    # Transitions mapped to canonical Xfade names
    assert [(t.at_ms, t.name) for t in spec_a.transitions] == [(2000, "slideleft"), (4000, "fade")]


def test_compiler_supports_motion_overlay_track():
    sb = _sample_storyboard()
    sb.scenes[0].overlays[0] = OverlaySpec(
        type="banner",
        text="SOLIS MINI",
        position="top",
        style=OverlayStyle(use_motion=True, accent_color="#38BDF8"),
    )
    spec = compile_storyboard_to_render_spec(sb, narration_mode="silent")
    _, vr = validate_spec_payload(spec.model_dump(mode="json"))
    assert vr.valid is True, vr.errors
    assert any(t.kind == "motion" for t in spec.tracks)


def test_markdown_and_csv_round_trip():
    sb = _sample_storyboard()
    md = export_storyboard_markdown(sb)
    for col in TABLE_COLUMNS:
        assert col in md
    parsed_md = import_storyboard_markdown(md)
    assert parsed_md.title == sb.title
    assert parsed_md.canvas == sb.canvas
    assert parsed_md.target_duration_ms == sb.target_duration_ms
    assert len(parsed_md.scenes) == len(sb.scenes)
    assert parsed_md.scenes[0].scene_id == "SC-01"
    assert parsed_md.scenes[0].audio.duck_to_pct == pytest.approx(25.0)
    assert parsed_md.scenes[0].audio.sfx[0].at_ms == 600
    assert parsed_md.scenes[1].visual.layout == "split_left_right"
    assert parsed_md.scenes[1].transition_out.type == "cross_fade"

    csv_text = export_storyboard_csv(sb)
    parsed_csv = import_storyboard_csv(csv_text, title=sb.title, canvas=sb.canvas, fps=sb.fps)
    assert len(parsed_csv.scenes) == len(sb.scenes)
    assert parsed_csv.scenes[2].audio.sfx[0].at_ms == 4800
    _, vr = validate_storyboard_payload(parsed_csv.model_dump(mode="json"))
    assert vr.valid is True, vr.errors


def test_draft_storyboard_from_brief_and_script():
    sb_brief = draft_storyboard_from_brief(
        title="Solis Mini Field Test",
        brief=(
            "Meet the pocket lantern built for alpine ridges. "
            "Seventy two hours on one solar charge. Reserve yours today."
        ),
        target_duration_ms=9000,
    )
    _, vr1 = validate_storyboard_payload(sb_brief.model_dump(mode="json"))
    assert vr1.valid is True, vr1.errors
    assert sb_brief.target_duration_ms == 9000
    assert len(sb_brief.scenes) == 3

    script = (
        "[close up of matte lantern] Dark camp nights are over.\n\n"
        "[solar panel in sunlight] Charge all day and glow all night."
    )
    sb_script = draft_storyboard_from_brief(title="Solis Mini Script", script=script)
    _, vr2 = validate_storyboard_payload(sb_script.model_dump(mode="json"))
    assert vr2.valid is True, vr2.errors
    assert len(sb_script.scenes) == 2
    assert "matte lantern" in (sb_script.scenes[0].visual.asset_ref.generate_prompt or "")


def _decode_mono_audio(mp4_path: Path, sample_rate: int = 44100) -> np.ndarray:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg is required"
    proc = subprocess.run(
        [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(mp4_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(sample_rate),
            "-f",
            "f32le",
            "pipe:1",
        ],
        capture_output=True,
        check=True,
    )
    return np.frombuffer(proc.stdout, dtype="<f4")


def test_round_trip_compile_validate_and_render_real_mp4_with_sfx_timing(tmp_path: Path):
    """End-to-end round-trip: Storyboard -> RenderSpec v1 -> validate -> render real MP4 + verify SFX onset."""
    # Quiet ambient scenes with distinct loud SFX cues at exact absolute timestamps so onset detection is razor sharp.
    sb = Storyboard(
        schema_version="1",
        title="Solis Mini Roundtrip",
        canvas=(1080, 1920),
        fps=30,
        target_duration_ms=4000,
        music_beds=[
            MusicBed(id="bed_low", file="low-bed.wav", bpm=120.0, gain_db=-42.0, tone_hz=110.0),
        ],
        scenes=[
            Scene(
                scene_id="SC-01",
                start_ms=0,
                end_ms=2000,
                dialogue=[DialogueLine(speaker="Maya", text="Solis Mini lights the trail.", kind="voiceover")],
                visual=VisualSpec(
                    asset_ref=AssetRef(solid_color="#162447"),
                    layout="full",
                    motion=MotionSpec(type="push_in", from_scale=1.0, to_scale=1.10),
                ),
                overlays=[OverlaySpec(type="banner", text="SOLIS MINI", position="top")],
                captions=SceneCaptions(style="bounce", enabled=True),
                audio=SceneAudio(
                    music_bed_ref="bed_low",
                    duck_to_pct=25.0,
                    sfx=[SfxCue(name="shutter_click", at_ms=800, gain_db=0.0, duration_ms=140)],
                ),
                transition_out=TransitionOut(type="cross_fade", duration_ms=300),
            ),
            Scene(
                scene_id="SC-02",
                start_ms=2000,
                end_ms=4000,
                dialogue=[],
                visual=VisualSpec(
                    asset_ref=AssetRef(solid_color="#1F4068"),
                    layout="full",
                    motion=MotionSpec(type="none"),
                ),
                overlays=[OverlaySpec(type="cta", text="PRE-ORDER NOW", position="bottom")],
                captions=SceneCaptions(style="bounce", enabled=True),
                audio=SceneAudio(
                    music_bed_ref="bed_low",
                    duck_to_pct=25.0,
                    sfx=[SfxCue(name="impact", at_ms=2700, gain_db=0.0, duration_ms=180)],
                ),
                transition_out=TransitionOut(type="hard_cut", duration_ms=0),
            ),
        ],
        provenance=StoryboardProvenance(source="roundtrip_test", license="original", rights_attested=True),
    )

    spec = compile_storyboard_to_render_spec(sb, seed=42, narration_mode="silent")
    validated, vr = validate_spec_payload(spec.model_dump(mode="json"))
    assert validated is not None and vr.valid, vr.errors

    out_mp4 = tmp_path / "storyboard_roundtrip.mp4"
    result = render_spec_sync(validated, out_mp4, tmp_path / "work")
    assert out_mp4.is_file() and out_mp4.stat().st_size > 0

    info = probe(out_mp4)
    v_streams = [s for s in info["streams"] if s["codec_type"] == "video"]
    a_streams = [s for s in info["streams"] if s["codec_type"] == "audio"]
    assert len(v_streams) == 1
    assert len(a_streams) == 1
    assert v_streams[0]["width"] == 1080
    assert v_streams[0]["height"] == 1920
    assert v_streams[0]["codec_name"] == "h264"
    assert a_streams[0]["codec_name"] == "aac"

    dur_ms = round(float(info["format"]["duration"]) * 1000)
    assert abs(dur_ms - sb.target_duration_ms) <= 100, f"expected ~{sb.target_duration_ms}ms, got {dur_ms}ms"
    assert result["width"] == 1080 and result["height"] == 1920

    # Verify SFX cue onsets at 800 ms and 2700 ms are present within one frame (33.3 ms @ 30fps).
    sr = 44100
    samples = _decode_mono_audio(out_mp4, sample_rate=sr)
    frame_ms = 1000.0 / sb.fps
    win = int(sr * 0.010)  # 10 ms RMS windows
    rms = np.sqrt(np.mean(samples[: (len(samples) // win) * win].reshape(-1, win) ** 2, axis=1))
    noise_floor = float(np.median(rms))

    for expected_ms in (800, 2700):
        # Look in a +/- 150ms search neighborhood around expected_ms for the onset threshold crossing.
        lo_w = max(0, (expected_ms - 150) // 10)
        hi_w = min(len(rms), (expected_ms + 250) // 10)
        seg = rms[lo_w:hi_w]
        peak = float(np.max(seg))
        assert peak > noise_floor * 5.0 + 0.05, (
            f"expected audible SFX burst near {expected_ms}ms (peak={peak}, floor={noise_floor})"
        )
        thresh = max(noise_floor * 3.0, peak * 0.35)
        onset_idx = int(np.argmax(seg >= thresh))
        onset_ms = (lo_w + onset_idx) * 10
        assert abs(onset_ms - expected_ms) <= frame_ms, (
            f"SFX onset at {onset_ms}ms drifted more than 1 frame ({frame_ms:.1f}ms) from expected {expected_ms}ms"
        )
