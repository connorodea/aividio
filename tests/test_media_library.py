"""Tests for tenant media library uploads, ObjectStore sync, rights attestation, 404 isolation, and job reuse."""

from __future__ import annotations

import hashlib
import json
import math
import shutil
import struct
import subprocess
import uuid
import wave
from datetime import UTC, datetime
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from video_studio import quotas
from video_studio.media_library import (
    MEDIA_PLAN_LIMITS,
    LibrarySceneSpec,
    MediaLibraryNotFoundError,
    MediaLibraryQuotaError,
    MediaLibraryTamperError,
    MediaLibraryValidationError,
    MediaPlanLimit,
    MediaRightsAttestationError,
    RightsAttestation,
    TenantMediaLibrary,
    delete_media_item,
    get_media_item,
    list_media_items,
    media_object_key,
    media_object_prefix,
    render_job_with_library_media,
    stage_library_logo_overlay,
    stage_library_music_audio_clip,
    stage_library_music_bed,
    stage_library_scene_asset,
    upload_library_media,
)
from video_studio.render import verify_output
from video_studio.timeline import Caption


class FakeObjectStore:
    """In-memory ObjectStore protocol implementation recording every S3-style operation."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.put_calls: list[tuple[str, str]] = []
        self.get_calls: list[str] = []
        self.deleted_prefixes: list[str] = []

    def put_file(self, key: str, path: Path, content_type: str) -> None:
        self.objects[key] = (path.read_bytes(), content_type)
        self.put_calls.append((key, content_type))

    def presigned_get(self, key: str, ttl_s: int, filename: str) -> str:
        if ttl_s <= 0:
            raise ValueError("ttl_s must be positive")
        return f"https://storage.example.test/{key}?ttl={ttl_s}&filename={filename}"

    def exists(self, key: str) -> bool:
        return key in self.objects

    def get_file(self, key: str, path: Path) -> None:
        self.get_calls.append(key)
        if key not in self.objects:
            raise FileNotFoundError(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.objects[key][0])

    def delete_prefix(self, prefix: str) -> int:
        self.deleted_prefixes.append(prefix)
        matched = [k for k in self.objects if k.startswith(prefix)]
        for key in matched:
            del self.objects[key]
        return len(matched)


def _attestation(
    *,
    rights_attested: bool = True,
    attested_by: str = "Brand Producer",
    attested_at: datetime | None = None,
    license_basis: str = "customer-owned",
    attribution: str | None = None,
) -> RightsAttestation:
    ts = attested_at if attested_at is not None else datetime(2026, 11, 11, 7, 15, 0, tzinfo=UTC)
    return RightsAttestation(
        rights_attested=rights_attested,
        attested_by=attested_by,
        attested_at=ts,  # type: ignore[arg-type]
        license_basis=license_basis,  # type: ignore[arg-type]
        attribution=attribution,
    )


def _make_rgb_png(path: Path, size: tuple[int, int] = (640, 960), color: tuple[int, int, int] = (20, 60, 195)) -> Path:
    img = Image.new("RGB", size, color)
    img.save(path, format="PNG")
    return path


def _make_rgba_logo_png(path: Path, size: int = 240) -> Path:
    """Create a square RGBA PNG with transparent corners (alpha=0) and a solid Gold circular emblem."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    pad = 24
    draw.ellipse([pad, pad, size - pad - 1, size - pad - 1], fill=(255, 200, 20, 255))
    img.save(path, format="PNG")
    return path


def _make_mp4_clip(
    path: Path,
    *,
    duration_s: float = 3.2,
    width: int = 540,
    height: int = 960,
    hex_color: str = "0x14AF50",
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
            f"color=c={hex_color}:s={width}x{height}:r=30:d={duration_s}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=330:sample_rate=44100:duration={duration_s}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-f",
            "mp4",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return path


def _make_wav(
    path: Path,
    *,
    duration_s: float = 6.5,
    freq_hz: float = 220.0,
    amplitude: float = 0.35,
    active_windows_s: list[tuple[float, float]] | None = None,
) -> Path:
    sample_rate = 44100
    total_frames = int(round(duration_s * sample_rate))
    buf = bytearray()
    for idx in range(total_frames):
        t = idx / sample_rate
        audible = True
        if active_windows_s is not None:
            audible = any(lo <= t <= hi for lo, hi in active_windows_s)
        sample = int(32767 * amplitude * math.sin(2.0 * math.pi * freq_hz * t)) if audible else 0
        buf += struct.pack("<hh", sample, sample)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(buf))
    return path


def _extract_frame(mp4_path: Path, at_s: float, out_png: Path) -> Image.Image:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-y",
            "-ss",
            f"{at_s:.3f}",
            "-i",
            str(mp4_path),
            "-frames:v",
            "1",
            str(out_png),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return Image.open(out_png).convert("RGB")


def test_object_keys_uuid_only_and_sync_with_object_store(tmp_path: Path) -> None:
    storage_root = tmp_path / "library_store"
    src_dir = tmp_path / "raw"
    src_dir.mkdir()
    tenant_id = uuid.uuid4()
    fake_store = FakeObjectStore()
    lib = TenantMediaLibrary(storage_root, object_store=fake_store)

    img_file = _make_rgb_png(src_dir / "hero.png")
    logo_file = _make_rgba_logo_png(src_dir / "badge.png")
    clip_file = _make_mp4_clip(src_dir / "broll.mp4", duration_s=2.2)
    music_file = _make_wav(src_dir / "theme.wav", duration_s=3.5)

    img_item = lib.upload(
        tenant_id=tenant_id,
        category="image",
        filename="../../Dangerous Path/Hero Banner\x00.PNG",
        data=img_file,
        attestation=_attestation(),
        tags=["Hero", "Banner"],
    )
    logo_item = lib.upload(
        tenant_id=tenant_id,
        category="logo",
        filename="../Brand Badge.png",
        data=logo_file.read_bytes(),
        attestation=_attestation(attribution="Design Team"),
        tags=["brand"],
    )
    clip_item = lib.upload(
        tenant_id=tenant_id,
        category="clip",
        filename="intro_broll.mp4",
        data=clip_file,
        attestation=_attestation(license_basis="cleared-commercial-license"),
    )
    music_item = lib.upload(
        tenant_id=tenant_id,
        category="music",
        filename="ambient_bed.wav",
        data=music_file,
        attestation=_attestation(license_basis="public-domain"),
    )

    assert logo_item.has_alpha is True
    assert img_item.filename == "Hero Banner.PNG"
    assert "Hero" not in img_item.object_key
    assert "Dangerous" not in img_item.object_key
    for item in (img_item, logo_item, clip_item, music_item):
        expected_key = f"tenants/{tenant_id}/media/{item.media_id}/source"
        assert media_object_key(tenant_id, item.media_id) == expected_key
        assert media_object_prefix(tenant_id, item.media_id) == f"tenants/{tenant_id}/media/{item.media_id}/"
        assert item.object_key == expected_key
        assert fake_store.exists(expected_key)

    # Ensure no user-supplied filename ever appears on disk under storage_root.
    all_names = {p.name for p in storage_root.rglob("*")}
    assert "Hero Banner.PNG" not in all_names
    assert "Brand Badge.png" not in all_names

    url = lib.presigned_download_url(tenant_id, logo_item.media_id, ttl_s=600)
    assert logo_item.object_key in url

    # Simulate a cold worker disk cache: remove local cached source and stage via ObjectStore.get_file.
    cold_local = storage_root / "tenants" / str(tenant_id) / "media" / str(img_item.media_id) / "source"
    assert cold_local.is_file()
    cold_local.unlink()
    assert not cold_local.exists()

    job_dir = tmp_path / "cold_stage_job"
    staged_asset, staged_clip = stage_library_scene_asset(
        storage_root,
        tenant_id=tenant_id,
        media_id=img_item.media_id,
        job_dir=job_dir,
        start_ms=0,
        duration_ms=2500,
        object_store=fake_store,
    )
    assert img_item.object_key in fake_store.get_calls
    staged_file = job_dir / staged_asset.path
    assert staged_file.is_file()
    assert hashlib.sha256(staged_file.read_bytes()).hexdigest() == img_item.sha256
    assert staged_clip.duration_ms == 2500

    held_before = lib.held_bytes(tenant_id)
    assert held_before == sum(x.size_bytes for x in (img_item, logo_item, clip_item, music_item))

    delete_media_item(storage_root, tenant_id, music_item.media_id, object_store=fake_store)
    assert f"tenants/{tenant_id}/media/{music_item.media_id}/" in fake_store.deleted_prefixes
    assert not fake_store.exists(music_item.object_key)
    assert lib.held_bytes(tenant_id) == held_before - music_item.size_bytes
    assert len(list_media_items(storage_root, tenant_id)) == 3
    assert [i.media_id for i in list_media_items(storage_root, tenant_id, category="logo")] == [logo_item.media_id]


def test_plan_limits_spoofed_magic_bytes_and_category_validation(tmp_path: Path) -> None:
    for plan_key, quota_plan in quotas.PLANS.items():
        assert plan_key in MEDIA_PLAN_LIMITS
        limit = MEDIA_PLAN_LIMITS[plan_key]
        assert limit.max_clip_bytes == quota_plan.max_upload_bytes
        assert limit.max_clip_seconds == quota_plan.max_upload_seconds
        assert limit.max_library_bytes == quota_plan.max_upload_storage_bytes

    storage_root = tmp_path / "limits_store"
    raw = tmp_path / "raw"
    raw.mkdir()
    tenant_id = uuid.uuid4()
    png_path = _make_rgb_png(raw / "sample.png", size=(320, 320))
    png_bytes = png_path.read_bytes()

    # 1. Single-file byte cap -> 413
    tiny_file_limit = MediaPlanLimit(
        plan_name="free",
        max_image_bytes=len(png_bytes) - 1,
        max_logo_bytes=len(png_bytes) - 1,
        max_clip_bytes=1024 * 1024,
        max_music_bytes=1024 * 1024,
        max_clip_seconds=10,
        max_music_seconds=10,
        max_library_bytes=10 * 1024 * 1024,
        max_items=10,
    )
    with pytest.raises(MediaLibraryQuotaError) as exc_413:
        upload_library_media(
            storage_root,
            tenant_id=tenant_id,
            category="image",
            filename="too_big.png",
            data=png_bytes,
            attestation=_attestation(),
            plan_limit=tiny_file_limit,
        )
    assert exc_413.value.status_code == 413

    # 2. Total tenant storage byte cap & item count cap -> 429
    tight_storage_limit = MediaPlanLimit(
        plan_name="free",
        max_image_bytes=len(png_bytes) + 1024,
        max_logo_bytes=len(png_bytes) + 1024,
        max_clip_bytes=1024 * 1024,
        max_music_bytes=1024 * 1024,
        max_clip_seconds=2,
        max_music_seconds=2,
        max_library_bytes=int(len(png_bytes) * 1.5),
        max_items=5,
    )
    upload_library_media(
        storage_root,
        tenant_id=tenant_id,
        category="image",
        filename="first.png",
        data=png_bytes,
        attestation=_attestation(),
        plan_limit=tight_storage_limit,
    )
    with pytest.raises(MediaLibraryQuotaError) as exc_429_bytes:
        upload_library_media(
            storage_root,
            tenant_id=tenant_id,
            category="image",
            filename="second.png",
            data=png_bytes,
            attestation=_attestation(),
            plan_limit=tight_storage_limit,
        )
    assert exc_429_bytes.value.status_code == 429

    item_cap_limit = MediaPlanLimit(
        plan_name="free",
        max_image_bytes=1024 * 1024,
        max_logo_bytes=1024 * 1024,
        max_clip_bytes=5 * 1024 * 1024,
        max_music_bytes=5 * 1024 * 1024,
        max_clip_seconds=2,
        max_music_seconds=2,
        max_library_bytes=50 * 1024 * 1024,
        max_items=1,
    )
    with pytest.raises(MediaLibraryQuotaError) as exc_429_items:
        upload_library_media(
            storage_root,
            tenant_id=tenant_id,
            category="logo",
            filename="over_item_cap.png",
            data=png_bytes,
            attestation=_attestation(),
            plan_limit=item_cap_limit,
        )
    assert exc_429_items.value.status_code == 429

    # 3. Duration exceeding plan cap -> 429
    long_clip = _make_mp4_clip(raw / "long_clip.mp4", duration_s=4.0)
    short_dur_limit = MediaPlanLimit(
        plan_name="free",
        max_image_bytes=1024 * 1024,
        max_logo_bytes=1024 * 1024,
        max_clip_bytes=10 * 1024 * 1024,
        max_music_bytes=10 * 1024 * 1024,
        max_clip_seconds=2,
        max_music_seconds=2,
        max_library_bytes=50 * 1024 * 1024,
        max_items=10,
    )
    with pytest.raises(MediaLibraryQuotaError) as exc_dur:
        upload_library_media(
            storage_root,
            tenant_id=tenant_id,
            category="clip",
            filename="long_clip.mp4",
            data=long_clip,
            attestation=_attestation(),
            plan_limit=short_dur_limit,
        )
    assert exc_dur.value.status_code == 429

    # 4. Spoofed magic bytes, zero bytes, cross-category stream mismatch, oversize dimensions -> 422
    with pytest.raises(MediaLibraryValidationError) as exc_empty:
        upload_library_media(
            storage_root,
            tenant_id=tenant_id,
            category="image",
            filename="empty.png",
            data=b"",
            attestation=_attestation(),
        )
    assert exc_empty.value.status_code == 422

    with pytest.raises(MediaLibraryValidationError) as exc_spoof:
        upload_library_media(
            storage_root,
            tenant_id=tenant_id,
            category="logo",
            filename="DO-NOT-ECHO-MARKER-991.png",
            data=b"#!/bin/sh\necho not-an-image\n",
            attestation=_attestation(),
        )
    assert exc_spoof.value.status_code == 422
    assert "DO-NOT-ECHO-MARKER-991" not in str(exc_spoof.value)

    # Video MP4 uploaded as "music" (contains a video stream) -> rejected 422
    with pytest.raises(MediaLibraryValidationError) as exc_vid_as_music:
        upload_library_media(
            storage_root,
            tenant_id=tenant_id,
            category="music",
            filename="sneaky_video.m4a",
            data=long_clip,
            attestation=_attestation(),
        )
    assert exc_vid_as_music.value.status_code == 422

    # Audio WAV uploaded as "clip" -> rejected 422
    wav_file = _make_wav(raw / "only_audio.wav", duration_s=2.0)
    with pytest.raises(MediaLibraryValidationError) as exc_aud_as_clip:
        upload_library_media(
            storage_root,
            tenant_id=tenant_id,
            category="clip",
            filename="not_video.mp4",
            data=wav_file,
            attestation=_attestation(),
        )
    assert exc_aud_as_clip.value.status_code == 422

    # Oversize image (> 4096 px) -> rejected 422
    oversize_png = raw / "oversize.png"
    Image.new("RGB", (4100, 64), (10, 20, 30)).save(oversize_png, format="PNG")
    with pytest.raises(MediaLibraryValidationError) as exc_dim:
        upload_library_media(
            storage_root,
            tenant_id=tenant_id,
            category="image",
            filename="oversize.png",
            data=oversize_png,
            attestation=_attestation(),
        )
    assert exc_dim.value.status_code == 422


def test_rights_attestation_enforcement_and_provenance_mapping(tmp_path: Path) -> None:
    storage_root = tmp_path / "rights_store"
    png_bytes = _make_rgb_png(tmp_path / "ok.png", size=(200, 200)).read_bytes()
    fake_store = FakeObjectStore()
    tenant_id = uuid.uuid4()

    invalid_cases = [
        None,
        _attestation(rights_attested=False),
        _attestation(attested_by="   "),
        RightsAttestation(
            rights_attested=True,
            attested_by="Alice",
            attested_at=datetime(2026, 11, 11, 7, 0, 0),  # timezone-naive
            license_basis="customer-owned",
        ),
        _attestation(license_basis="pirated-rip"),
    ]
    for bad in invalid_cases:
        with pytest.raises(MediaRightsAttestationError) as exc_info:
            upload_library_media(
                storage_root,
                tenant_id=tenant_id,
                category="image",
                filename="ok.png",
                data=png_bytes,
                attestation=bad,  # type: ignore[arg-type]
                object_store=fake_store,
            )
        assert exc_info.value.status_code == 422

    assert fake_store.put_calls == []
    assert list_media_items(storage_root, tenant_id) == []

    attested_ts = datetime(2026, 11, 11, 7, 25, 30, tzinfo=UTC)
    valid = RightsAttestation(
        rights_attested=True,
        attested_by="  Studio Legal  ",
        attested_at=attested_ts,
        license_basis="cleared-commercial-license",
        attribution="  Composer Jane  ",
    )
    item = upload_library_media(
        storage_root,
        tenant_id=tenant_id,
        category="image",
        filename="licensed_bg.png",
        data=png_bytes,
        attestation=valid,
        object_store=fake_store,
    )
    expected_license = f"cleared-commercial-license;attested_by=Studio Legal;attested_at={attested_ts.isoformat()}"
    prov = item.to_provenance()
    assert prov.source == "tenant-media-library"
    assert prov.license == expected_license
    assert prov.author == "Composer Jane"
    assert prov.upload_id == str(item.media_id)

    fetched = get_media_item(storage_root, tenant_id, item.media_id)
    assert fetched.to_provenance() == prov
    assert fetched.attestation.attested_by == "Studio Legal"
    assert fetched.attestation.license_basis == "cleared-commercial-license"


def test_tenant_isolation_404_tamper_and_symlink_guards(tmp_path: Path) -> None:
    storage_root = tmp_path / "iso_store"
    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()
    logo_bytes = _make_rgba_logo_png(tmp_path / "logo.png").read_bytes()

    item_a = upload_library_media(
        storage_root,
        tenant_id=tenant_a,
        category="logo",
        filename="tenant_a_logo.png",
        data=logo_bytes,
        attestation=_attestation(),
    )
    assert list_media_items(storage_root, tenant_b) == []

    # Cross-tenant get, delete, and stage MUST raise 404 (never 403).
    with pytest.raises(MediaLibraryNotFoundError) as exc_get:
        get_media_item(storage_root, tenant_b, item_a.media_id)
    assert exc_get.value.status_code == 404

    with pytest.raises(MediaLibraryNotFoundError) as exc_stage:
        stage_library_logo_overlay(
            storage_root,
            tenant_id=tenant_b,
            media_id=item_a.media_id,
            job_dir=tmp_path / "job_b",
        )
    assert exc_stage.value.status_code == 404

    with pytest.raises(MediaLibraryNotFoundError) as exc_del:
        delete_media_item(storage_root, tenant_b, item_a.media_id)
    assert exc_del.value.status_code == 404

    # Malformed UUIDs / traversal strings -> 404
    for bad_id in ("../etc/passwd", "not-a-uuid", f"{item_a.media_id}/../../other"):
        with pytest.raises(MediaLibraryNotFoundError) as exc_bad:
            get_media_item(storage_root, tenant_a, bad_id)
        assert exc_bad.value.status_code == 404

    # Local SHA-256 tamper detection on stage -> MediaLibraryTamperError (subclass of MediaLibraryNotFoundError, 404)
    source_on_disk = storage_root / "tenants" / str(tenant_a) / "media" / str(item_a.media_id) / "source"
    original_bytes = source_on_disk.read_bytes()
    source_on_disk.write_bytes(original_bytes[:-4] + b"\x00\x01\x02\x03")
    with pytest.raises(MediaLibraryTamperError) as exc_tamper:
        stage_library_scene_asset(
            storage_root,
            tenant_id=tenant_a,
            media_id=item_a.media_id,
            job_dir=tmp_path / "tamper_job",
            start_ms=0,
            duration_ms=2000,
        )
    assert isinstance(exc_tamper.value, MediaLibraryNotFoundError)
    assert exc_tamper.value.status_code == 404
    source_on_disk.write_bytes(original_bytes)

    # Symlink escape guard -> 404
    outside = tmp_path / "outside_secret"
    outside.write_bytes(original_bytes)
    source_on_disk.unlink()
    source_on_disk.symlink_to(outside)
    with pytest.raises(MediaLibraryNotFoundError) as exc_sym:
        stage_library_scene_asset(
            storage_root,
            tenant_id=tenant_a,
            media_id=item_a.media_id,
            job_dir=tmp_path / "sym_job",
            start_ms=0,
            duration_ms=2000,
        )
    assert exc_sym.value.status_code == 404
    source_on_disk.unlink()
    source_on_disk.write_bytes(original_bytes)

    # Delete once -> 200/None; second get or delete -> 404
    delete_media_item(storage_root, tenant_a, item_a.media_id)
    with pytest.raises(MediaLibraryNotFoundError) as exc_gone:
        get_media_item(storage_root, tenant_a, item_a.media_id)
    assert exc_gone.value.status_code == 404
    with pytest.raises(MediaLibraryNotFoundError) as exc_del2:
        delete_media_item(storage_root, tenant_a, item_a.media_id)
    assert exc_del2.value.status_code == 404


def test_end_to_end_job_render_reusing_image_clip_rgba_logo_and_ducked_music(tmp_path: Path) -> None:
    storage_root = tmp_path / "render_library"
    raw = tmp_path / "raw_inputs"
    raw.mkdir()
    fake_store = FakeObjectStore()
    tenant_id = uuid.uuid4()

    # 1. Upload all 4 tenant media categories with rights attestations.
    sapphire_img = _make_rgb_png(raw / "scene1_sapphire.png", size=(1080, 1920), color=(20, 60, 195))
    emerald_clip = _make_mp4_clip(
        raw / "scene2_emerald.mp4", duration_s=3.5, width=1080, height=1920, hex_color="0x14AF50"
    )
    gold_logo = _make_rgba_logo_png(raw / "brand_emblem.png", size=240)
    music_wav = _make_wav(raw / "bed_music.wav", duration_s=7.0, freq_hz=196.0, amplitude=0.35)
    narration_wav = _make_wav(
        raw / "narration.wav",
        duration_s=6.0,
        freq_hz=440.0,
        amplitude=0.55,
        active_windows_s=[(0.2, 2.6), (3.2, 5.6)],
    )

    img_item = upload_library_media(
        storage_root,
        tenant_id=tenant_id,
        category="image",
        filename="scene1_sapphire.png",
        data=sapphire_img,
        attestation=_attestation(attested_by="Creative Lead", license_basis="customer-owned"),
        object_store=fake_store,
    )
    clip_item = upload_library_media(
        storage_root,
        tenant_id=tenant_id,
        category="clip",
        filename="scene2_emerald.mp4",
        data=emerald_clip,
        attestation=_attestation(attested_by="Video Editor", license_basis="cleared-commercial-license"),
        object_store=fake_store,
    )
    logo_item = upload_library_media(
        storage_root,
        tenant_id=tenant_id,
        category="logo",
        filename="brand_emblem.png",
        data=gold_logo,
        attestation=_attestation(attested_by="Brand Ops", license_basis="customer-owned"),
        object_store=fake_store,
    )
    music_item = upload_library_media(
        storage_root,
        tenant_id=tenant_id,
        category="music",
        filename="bed_music.wav",
        data=music_wav,
        attestation=_attestation(
            attested_by="Audio Producer",
            license_basis="cleared-commercial-license",
            attribution="Studio Soundworks",
        ),
        object_store=fake_store,
    )

    # Also verify direct music bed staging contract.
    music_probe_dir = tmp_path / "music_stage_check"
    fx_asset, music_fx = stage_library_music_bed(
        storage_root,
        tenant_id=tenant_id,
        media_id=music_item.media_id,
        job_dir=music_probe_dir,
        gain_db=-18.0,
        duck=True,
        object_store=fake_store,
    )
    assert fx_asset.kind == "music"
    assert music_fx.duck is True
    assert music_fx.gain_db == -18.0
    assert fx_asset.provenance == music_item.to_provenance()

    # 2. Render 6.0s cohesive 1080x1920@30fps H.264+AAC job combining all 4 media types.
    job_dir = tmp_path / "job_render"
    result = render_job_with_library_media(
        storage_root,
        tenant_id=tenant_id,
        job_dir=job_dir,
        scenes=[
            LibrarySceneSpec(media_id=img_item.media_id, duration_ms=3000, motion="none"),
            LibrarySceneSpec(media_id=clip_item.media_id, duration_ms=3000, motion="none"),
        ],
        narration_wav_path=narration_wav,
        captions=[
            Caption(text="Tenant image scene with brand logo", start_ms=200, duration_ms=2500),
            Caption(text="Tenant clip scene with ducked music", start_ms=3200, duration_ms=2500),
        ],
        logo_media_id=logo_item.media_id,
        logo_corner="top-right",
        logo_opacity=0.95,
        music_media_id=music_item.media_id,
        music_gain_db=-18.0,
        music_duck=True,
        object_store=fake_store,
    )

    assert result.output_path.is_file()
    assert result.timeline_path.is_file()
    assert result.verify_path.is_file()

    verified = verify_output(result.output_path, result.timeline, tolerance_ms=150)
    assert verified["width"] == 1080
    assert verified["height"] == 1920
    assert verified["video_codec"] == "h264"
    assert verified["audio_codec"] == "aac"
    assert abs(verified["duration_ms"] - 6000) <= 150

    # Verify timeline.json carries full rights-attestation provenance for all 4 library items.
    tl_json = json.loads(result.timeline_path.read_text())
    all_provs = [a["provenance"] for a in tl_json["assets"]] + [a["provenance"] for a in tl_json["effects"]["assets"]]
    upload_ids = {p.get("upload_id") for p in all_provs}
    for item in (img_item, clip_item, logo_item, music_item):
        assert str(item.media_id) in upload_ids
        matching = [p for p in all_provs if p.get("upload_id") == str(item.media_id)]
        assert matching and matching[0]["source"] == "tenant-media-library"
        assert "attested_by=" in matching[0]["license"]

    # 3. Pixel-verify Scene 1 (Sapphire image + Gold RGBA logo) and Scene 2 (Emerald clip + Gold RGBA logo).
    frame1 = _extract_frame(result.output_path, 1.0, tmp_path / "f1.png")
    frame2 = _extract_frame(result.output_path, 4.0, tmp_path / "f2.png")

    # Center of frame (540, 700): Sapphire in Scene 1, Emerald in Scene 2.
    r1_mid, g1_mid, b1_mid = frame1.getpixel((540, 700))
    assert b1_mid > 150 and r1_mid < 60
    r2_mid, g2_mid, b2_mid = frame2.getpixel((540, 700))
    assert g2_mid > 135 and r2_mid < 65 and b2_mid < 115

    # Center of top-right RGBA logo badge (margin=48, logo=238..240px -> center ~(913, 167)): Gold in BOTH scenes!
    r1_logo, g1_logo, b1_logo = frame1.getpixel((912, 168))
    r2_logo, g2_logo, b2_logo = frame2.getpixel((912, 168))
    assert r1_logo > 200 and g1_logo > 155 and b1_logo < 70
    assert r2_logo > 200 and g2_logo > 155 and b2_logo < 70

    # Transparent corner inside logo box (~(798, 54)): scene background shines through!
    r1_corner, g1_corner, b1_corner = frame1.getpixel((798, 54))
    r2_corner, g2_corner, b2_corner = frame2.getpixel((798, 54))
    assert b1_corner > 150 and r1_corner < 60
    assert g2_corner > 135 and r2_corner < 65


def test_s3_object_store_integration_webp_m4a_and_audio_clip_staging(tmp_path: Path) -> None:
    import boto3
    from botocore.config import Config
    from moto import mock_aws

    from video_studio.objectstore import S3ObjectStore

    raw = tmp_path / "raw"
    raw.mkdir()
    storage_root = tmp_path / "s3_backed_library"
    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()

    webp_logo = raw / "logo.webp"
    logo_img = Image.new("RGBA", (180, 180), (0, 0, 0, 0))
    ImageDraw.Draw(logo_img).rectangle([20, 20, 160, 160], fill=(240, 80, 40, 255))
    logo_img.save(webp_logo, format="WEBP", lossless=True)

    m4a_music = raw / "track.m4a"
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
            "sine=frequency=261.63:sample_rate=44100:duration=2.4",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            str(m4a_music),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )

    with mock_aws():
        s3_client = boto3.client(
            "s3",
            region_name="us-east-1",
            config=Config(signature_version="s3v4"),
            aws_access_key_id="testing",
            aws_secret_access_key="testing",
        )
        s3_store = S3ObjectStore(bucket="studio-media-test-bucket", client=s3_client)
        s3_store.ensure_bucket()

        lib = TenantMediaLibrary(storage_root, object_store=s3_store)
        item_logo = lib.upload(
            tenant_id=tenant_a,
            category="logo",
            filename="brand.webp",
            data=webp_logo,
            attestation=_attestation(license_basis="customer-owned"),
        )
        item_music = lib.upload(
            tenant_id=tenant_a,
            category="music",
            filename="intro_bed.m4a",
            data=m4a_music,
            attestation=_attestation(license_basis="public-domain"),
        )
        item_other_tenant = lib.upload(
            tenant_id=tenant_b,
            category="logo",
            filename="other.webp",
            data=webp_logo,
            attestation=_attestation(),
        )

        assert item_logo.has_alpha is True
        assert item_logo.content_type == "image/webp"
        assert item_music.content_type == "audio/mp4"
        assert s3_store.exists(item_logo.object_key)
        assert s3_store.exists(item_music.object_key)

        presigned = lib.presigned_download_url(tenant_a, item_logo.media_id, ttl_s=300)
        assert item_logo.object_key in presigned

        (storage_root / "tenants" / str(tenant_a) / "media" / str(item_logo.media_id) / "source").unlink()
        (storage_root / "tenants" / str(tenant_a) / "media" / str(item_music.media_id) / "source").unlink()

        scene_asset, _ = lib.stage_scene_asset(
            tenant_id=tenant_a,
            media_id=item_logo.media_id,
            job_dir=tmp_path / "job_s3",
            start_ms=0,
            duration_ms=2000,
        )
        assert scene_asset.kind == "image"
        assert (tmp_path / "job_s3" / scene_asset.path).is_file()

        music_asset, audio_clip = stage_library_music_audio_clip(
            storage_root,
            tenant_id=tenant_a,
            media_id=item_music.media_id,
            job_dir=tmp_path / "job_s3",
            duration_ms=2000,
            gain_db=-16.0,
            object_store=s3_store,
        )
        assert music_asset.kind == "audio"
        assert audio_clip.gain_db == -16.0

        with pytest.raises(MediaLibraryNotFoundError) as exc_404:
            stage_library_music_bed(
                storage_root,
                tenant_id=tenant_b,
                media_id=item_music.media_id,
                job_dir=tmp_path / "job_cross",
                object_store=s3_store,
            )
        assert exc_404.value.status_code == 404

        lib.delete(tenant_a, item_music.media_id)
        assert not s3_store.exists(item_music.object_key)
        assert s3_store.exists(item_logo.object_key)
        assert s3_store.exists(item_other_tenant.object_key)
