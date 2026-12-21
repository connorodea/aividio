"""Unit and real-media tests for consistent characters and photo-to-effect clips (VS-10-008)."""

from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest
from PIL import Image, ImageChops, ImageDraw

from video_studio import characters as ch
from video_studio.anim.rig import RIGS_DIR

VALID_CONSENT = {
    "who": "Jane Creator",
    "when": "2026-12-13T10:00:00Z",
    "scope": "Consistent character training and short-form video effects for tenant campaigns",
    "confirmed": True,
    "attested_by": "account-owner",
}


def _make_sample_png(width: int = 640, height: int = 800, accent: tuple[int, int, int] = (40, 120, 220)) -> bytes:
    """Create a rich synthetic portrait-like PNG with clear visual landmarks for motion/frame diffs."""
    img = Image.new("RGB", (width, height), (24, 28, 44))
    draw = ImageDraw.Draw(img)
    # Diagonal grid + bright geometric portrait subject so motion & look transforms are measurable
    for i in range(0, width, 40):
        draw.line([(i, 0), (i, height)], fill=(38, 46, 68), width=2)
    for j in range(0, height, 40):
        draw.line([(0, j), (width, j)], fill=(38, 46, 68), width=2)
    draw.ellipse((width // 4, height // 6, 3 * width // 4, height // 2), fill=accent, outline=(255, 255, 255), width=6)
    draw.rounded_rectangle(
        (width // 5, height // 2 + 20, 4 * width // 5, 5 * height // 6),
        radius=40,
        fill=(245, 195, 45),
        outline=(255, 255, 255),
        width=6,
    )
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _ffprobe(path: Path) -> dict:
    ffprobe = shutil.which("ffprobe")
    assert ffprobe is not None, "ffprobe is required for media verification"
    proc = subprocess.run(
        [ffprobe, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def _mean_volume_db(path: Path) -> float:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True,
        text=True,
        check=True,
    )
    m = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", proc.stderr)
    assert m is not None, f"volumedetect produced no mean_volume: {proc.stderr}"
    return float(m.group(1))


def _extract_frame(path: Path, timestamp_s: float, out_png: Path) -> Image.Image:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            f"{timestamp_s:.3f}",
            "-i",
            str(path),
            "-frames:v",
            "1",
            str(out_png),
        ],
        check=True,
    )
    return Image.open(out_png).convert("RGB")


def test_available_rigs_reuse_vs14_shipped_rigs():
    rigs = ch.available_rigs()
    ids = {r["rig_id"] for r in rigs}
    assert {"bobbin", "stilt", "tuff"} <= ids
    for r in rigs:
        assert r["rights_basis"] == "original"
        assert len(r["pose_sheet_sha256"]) == 64


def test_rig_character_train_once_idempotent_and_stage_across_jobs(tmp_path: Path):
    tid = uuid.uuid4()
    char = ch.create_character(
        tmp_path,
        tid,
        name="Captain Bobbin",
        kind="rig",
        rig_id="bobbin",
        appearance_notes="Yellow jacket, upbeat explainer presenter",
        default_voice="en_US-lessac-medium",
    )
    assert char.training_status == "draft"
    assert char.training_version == 0
    assert char.jobs_used_count == 0

    trained, retrained = ch.train_character(tmp_path, tid, char.character_id)
    assert retrained is True
    assert trained.training_status == "ready"
    assert trained.training_version == 1
    assert trained.identity_hash is not None and len(trained.identity_hash) == 64
    assert trained.pose_sheet_sha256 is not None

    # Idempotent: calling train again with unchanged inputs reuses training without bumping version.
    again, retrained_again = ch.train_character(tmp_path, tid, char.character_id)
    assert retrained_again is False
    assert again.training_version == 1
    assert again.identity_hash == trained.identity_hash

    # Force re-compile increments version cleanly.
    forced, retrained_forced = ch.train_character(tmp_path, tid, char.character_id, force=True)
    assert retrained_forced is True
    assert forced.training_version == 2

    # Reuse across two separate jobs & verify dynamic usage count.
    job_1, job_2 = uuid.uuid4(), uuid.uuid4()
    ch.record_character_job_use(tmp_path, tid, char.character_id, job_1)
    ch.record_character_job_use(tmp_path, tid, char.character_id, job_2)
    ch.record_character_job_use(tmp_path, tid, char.character_id, job_1)  # idempotent per job
    refreshed = ch.get_character(tmp_path, tid, char.character_id)
    assert refreshed.jobs_used_count == 2
    assert set(refreshed.recent_job_ids) == {str(job_1), str(job_2)}

    # Stage consistent visuals for 4 scenes.
    staged = ch.stage_character_scenes(tmp_path, tid, char.character_id, tmp_path / "staged", 4)
    assert len(staged) == 4
    for item in staged:
        assert item.path.is_file()
        assert item.kind == "image"
        assert item.provenance.content_hash == forced.identity_hash


def test_doodle_and_photo_reference_characters_with_consent(tmp_path: Path):
    tid = uuid.uuid4()

    # Doodle character reuses VS-15 CharacterSheet validation
    doodle = ch.create_character(tmp_path, tid, name="Sketch Host", kind="doodle")
    trained_doodle, retrained = ch.train_character(tmp_path, tid, doodle.character_id)
    assert retrained is True
    assert trained_doodle.training_status == "ready"
    sheet_path = ch.get_character_pose_sheet_path(tmp_path, tid, doodle.character_id)
    with Image.open(sheet_path) as im:
        assert im.size == (1080, 1920)

    # Photo-reference character depicting a real person REQUIRES valid consent attestation
    with pytest.raises(ch.CharacterValidationError, match="consent_attestation"):
        ch.create_character(tmp_path, tid, name="No Consent", kind="photo_reference")

    # Naive timestamp in consent is rejected
    with pytest.raises(ch.CharacterValidationError, match="timezone"):
        ch.create_character(
            tmp_path,
            tid,
            name="Naive Time",
            kind="photo_reference",
            consent_attestation={**VALID_CONSENT, "when": "2026-12-13T10:00:00"},
        )

    # confirmed=False is rejected
    with pytest.raises(ch.CharacterValidationError, match="confirmed"):
        ch.create_character(
            tmp_path,
            tid,
            name="Unconfirmed",
            kind="photo_reference",
            consent_attestation={**VALID_CONSENT, "confirmed": False},
        )

    person = ch.create_character(
        tmp_path,
        tid,
        name="Jane Presenter",
        kind="photo_reference",
        consent_attestation=VALID_CONSENT,
    )
    # Training before uploading a reference fails cleanly with 422
    with pytest.raises(ch.CharacterValidationError, match="reference image"):
        ch.train_character(tmp_path, tid, person.character_id)

    person = ch.add_character_reference(
        tmp_path, tid, person.character_id, _make_sample_png(), filename="front.png", label="front"
    )
    assert len(person.references) == 1
    trained_person, retrained = ch.train_character(tmp_path, tid, person.character_id)
    assert retrained is True
    assert trained_person.training_status == "ready"
    assert trained_person.consent_attestation is not None
    assert trained_person.consent_attestation.who == "Jane Creator"


def test_custom_rig_upload_validates_with_vs14_check_rig(tmp_path: Path):
    tid = uuid.uuid4()
    char = ch.create_character(tmp_path, tid, name="Custom Bot", kind="rig", rig_id="custom")

    # Invalid SVG (DOCTYPE entity injection) refused by check_rig
    bad_manifest = json.loads((RIGS_DIR / "bobbin" / "rig.json").read_text(encoding="utf-8"))
    with pytest.raises(ch.CharacterValidationError, match="check_rig"):
        ch.upload_custom_rig(
            tmp_path,
            tid,
            char.character_id,
            svg_text='<!DOCTYPE svg [<!ENTITY x "y">]><svg viewBox="0 0 100 100"/>',
            manifest_data=bad_manifest,
        )

    # Valid VS-14 SVG rig + manifest accepted and trainable
    svg_text = (RIGS_DIR / "bobbin" / "character.svg").read_text(encoding="utf-8")
    updated = ch.upload_custom_rig(tmp_path, tid, char.character_id, svg_text=svg_text, manifest_data=bad_manifest)
    assert updated.rig_id == "custom"
    trained, retrained = ch.train_character(tmp_path, tid, char.character_id)
    assert retrained is True
    assert trained.training_status == "ready"


def test_tenant_isolation_tamper_and_traversal_return_404(tmp_path: Path):
    tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
    char = ch.create_character(tmp_path, tenant_a, name="Secret Mascot", kind="rig", rig_id="stilt")
    ch.train_character(tmp_path, tenant_a, char.character_id)

    # Tenant B gets 404 everywhere
    assert ch.list_characters(tmp_path, tenant_b) == []
    with pytest.raises(ch.CharacterNotFoundError):
        ch.get_character(tmp_path, tenant_b, char.character_id)
    with pytest.raises(ch.CharacterNotFoundError):
        ch.train_character(tmp_path, tenant_b, char.character_id)
    with pytest.raises(ch.CharacterNotFoundError):
        ch.delete_character(tmp_path, tenant_b, char.character_id)
    with pytest.raises(ch.CharacterNotFoundError):
        ch.get_character_pose_sheet_path(tmp_path, tenant_b, char.character_id)

    # Path traversal ID gets 404
    with pytest.raises(ch.CharacterNotFoundError):
        ch.get_character(tmp_path, tenant_a, "../etc/passwd")

    # Tampered pose sheet file gets 404 on read
    pose_path = ch.get_character_pose_sheet_path(tmp_path, tenant_a, char.character_id)
    pose_path.write_bytes(b"tampered")
    with pytest.raises(ch.CharacterNotFoundError):
        ch.get_character_pose_sheet_path(tmp_path, tenant_a, char.character_id)


def test_photo_effect_real_mp4_verified_with_ffprobe_and_frames(tmp_path: Path):
    tid = uuid.uuid4()
    photo_bytes = _make_sample_png(720, 960, accent=(220, 60, 90))

    # Negative: real person default without consent -> 422
    with pytest.raises(ch.CharacterValidationError, match="consent_attestation"):
        ch.create_photo_effect_clip(tmp_path, tid, image_bytes=photo_bytes, effect="cinematic_push", duration_s=3.0)

    # Negative: non-commercial model hint refused -> 422
    with pytest.raises(ch.CharacterValidationError, match="disallowed"):
        ch.create_photo_effect_clip(
            tmp_path,
            tid,
            image_bytes=photo_bytes,
            effect="cinematic_push",
            duration_s=3.0,
            depicts_real_person=False,
            model_hint="insightface-swapper",
        )

    # Positive: real playable 1080x1920 H.264 + AAC audible MP4 with caption + camera motion
    clip = ch.create_photo_effect_clip(
        tmp_path,
        tid,
        image_bytes=photo_bytes,
        filename="portrait.png",
        effect="ken_burns_zoom_in",
        duration_s=3.0,
        aspect="vertical",
        fps=30,
        caption_text="Consistent Motion Preview",
        depicts_real_person=True,
        consent_attestation=VALID_CONSENT,
    )
    assert clip.width == 1080 and clip.height == 1920 and clip.fps == 30
    assert clip.duration_ms == 3000
    assert clip.motion == "zoom_in"
    assert clip.consent_attestation is not None

    mp4_path = ch.get_photo_effect_file_path(tmp_path, tid, clip.clip_id, "output.mp4")
    info = _ffprobe(mp4_path)
    v_streams = [s for s in info["streams"] if s["codec_type"] == "video"]
    a_streams = [s for s in info["streams"] if s["codec_type"] == "audio"]
    assert len(v_streams) == 1 and v_streams[0]["codec_name"] == "h264"
    assert int(v_streams[0]["width"]) == 1080 and int(v_streams[0]["height"]) == 1920
    assert len(a_streams) == 1 and a_streams[0]["codec_name"] == "aac"
    actual_ms = float(info["format"]["duration"]) * 1000.0
    assert abs(actual_ms - 3000.0) <= 150.0
    # Audio stream is genuinely audible (not silent)
    assert _mean_volume_db(mp4_path) > -45.0

    # Sampled frames differ over time (proving Ken Burns zoom motion is visibly applied)
    f_start = _extract_frame(mp4_path, 0.2, tmp_path / "f0.png")
    f_end = _extract_frame(mp4_path, 2.6, tmp_path / "f1.png")
    diff_bbox = ImageChops.difference(f_start, f_end).getbbox()
    assert diff_bbox is not None, "start and end frames should differ under zoom_in motion"

    # Cross-tenant gets 404 for the clip and its files
    other = uuid.uuid4()
    with pytest.raises(ch.CharacterNotFoundError):
        ch.get_photo_effect_clip(tmp_path, other, clip.clip_id)
    with pytest.raises(ch.CharacterNotFoundError):
        ch.get_photo_effect_file_path(tmp_path, other, clip.clip_id, "output.mp4")
