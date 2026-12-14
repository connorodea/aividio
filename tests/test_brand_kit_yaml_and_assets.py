"""Tests for G85 (brand kit YAML, separate watermark, lower third) and G86 (typed channel assets)."""

from __future__ import annotations

import hashlib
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

from video_studio.brand_kit import (
    WATERMARK_POSITIONS,
    BrandKitStore,
    BrandKitValidationError,
    LogoWatermarkInput,
    LowerThirdOverlay,
    LowerThirdStyleSpec,
    apply_brand_kit_to_timeline,
    delete_brand_kit,
    get_brand_kit,
    render_lower_third_canvas,
    upsert_brand_kit,
)
from video_studio.brand_kit_yaml import (
    import_brand_kit_from_yaml,
    load_brand_kit_yaml_file,
    parse_brand_kit_yaml_dict,
    validate_brand_kit_yaml,
)
from video_studio.media_library import (
    CHANNEL_ASSET_CATEGORIES,
    MEDIA_CATEGORIES,
    MediaLibraryNotFoundError,
    RightsAttestation,
    find_media_by_name,
    get_media_item,
    list_media_items,
    resolve_intro,
    resolve_outro,
    resolve_overlay,
    resolve_sound_effect,
    resolve_transition,
    resolve_watermark,
    upload_library_media,
)
from video_studio.render import render, verify_output
from video_studio.timeline import Asset, AudioClip, Caption, Provenance, Timeline, VisualClip


def _make_rgb_png(path: Path, size: tuple[int, int] = (1080, 1920), color: tuple[int, int, int] = (18, 28, 56)) -> Path:
    Image.new("RGB", size, color).save(path, format="PNG")
    return path


def _make_rgba_badge(path: Path, color: tuple[int, int, int, int], size: int = 180) -> Path:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse([16, 16, size - 17, size - 17], fill=color)
    img.save(path, format="PNG")
    return path


def _make_wav(path: Path, *, duration_s: float = 2.0, freq_hz: float = 440.0) -> Path:
    sr = 44100
    n = int(sr * duration_s)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        frames = bytearray()
        for i in range(n):
            sample = int(12000 * math.sin(2 * math.pi * freq_hz * i / sr))
            frames.extend(struct.pack("<h", sample))
        wf.writeframes(bytes(frames))
    return path


def _make_mp4(path: Path, *, duration_s: float = 1.0, width: int = 1080, height: int = 1920) -> Path:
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
            f"color=c=0x224466:s={width}x{height}:r=30:d={duration_s}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=523.25:sample_rate=44100:duration={duration_s}",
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


def _attestation() -> RightsAttestation:
    return RightsAttestation(
        rights_attested=True,
        attested_by="Brand Ops",
        attested_at=datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
        license_basis="customer-owned",
    )


# ---------------------------------------------------------------------------
# G85: Brand kit separate watermark, lower third, YAML import & render
# ---------------------------------------------------------------------------


def test_watermark_positions_include_bottom_center_and_center() -> None:
    assert "bottom-center" in WATERMARK_POSITIONS
    assert "center" in WATERMARK_POSITIONS


def test_lower_third_canvas_renders_and_validates(tmp_path: Path) -> None:
    spec = LowerThirdStyleSpec(
        bg_color="#112233CC",
        text_color="#FFFFFF",
        font_name="Montserrat-Bold",
        font_size=36,
        position="bottom-left",
        padding=20,
        margin_bottom=80,
    )
    out = tmp_path / "lt.png"
    sha = render_lower_third_canvas(
        "Jane Doe",
        subtitle="Chief Economist",
        style=spec,
        canvas_width=1080,
        canvas_height=1920,
        out_png=out,
    )
    assert len(sha) == 64
    assert out.is_file()
    with Image.open(out) as img:
        assert img.size == (1080, 1920)
        assert img.mode == "RGBA"
        # Ensure non-transparent pixels exist in the lower third band
        band = img.crop((0, 1400, 1080, 1920))
        alpha_extrema = band.getchannel("A").getextrema()
        assert alpha_extrema[1] > 0

    with pytest.raises(BrandKitValidationError):
        LowerThirdStyleSpec(bg_color="not-a-hex").validate()


def test_brand_kit_separate_logo_watermark_and_lower_third_render(tmp_path: Path) -> None:
    storage = tmp_path / "storage"
    tenant_id = uuid.uuid4()
    logo_src = _make_rgba_badge(tmp_path / "logo.png", (245, 195, 24, 255))
    wm_src = _make_rgba_badge(tmp_path / "wm.png", (40, 210, 255, 255))

    kit = upsert_brand_kit(
        storage,
        tenant_id=tenant_id,
        name="Dual Brand",
        slug="dual-brand",
        is_default=True,
        logo=LogoWatermarkInput(
            data=logo_src, filename="logo.png", position="top-right", opacity=0.9, scale_width_ratio=0.14
        ),
        watermark=LogoWatermarkInput(
            data=wm_src,
            filename="wm.png",
            position="bottom-center",
            opacity=0.35,
            scale_width_ratio=0.12,
        ),
        lower_third=LowerThirdStyleSpec(position="bottom-left", bg_color="#0A0A0ACC", text_color="#FFE14D"),
    )

    loaded = get_brand_kit(storage, tenant_id=tenant_id, kit_id=kit.kit_id)
    assert loaded.logo is not None and loaded.logo.position == "top-right"
    assert loaded.watermark is not None and loaded.watermark.position == "bottom-center"
    assert loaded.lower_third is not None and loaded.lower_third.text_color == "#FFE14D"

    # Build a 2-second 9:16 timeline and apply kit with a lower-third overlay
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    bg = _make_rgb_png(job_dir / "bg.png")
    vo = _make_wav(job_dir / "vo.wav", duration_s=2.0)
    prov = Provenance(source="upload", license="customer-owned")
    tl = Timeline(
        width=1080,
        height=1920,
        fps=30,
        duration_ms=2000,
        assets=[
            Asset(
                id="bg",
                kind="image",
                path="bg.png",
                sha256=hashlib.sha256(bg.read_bytes()).hexdigest(),
                provenance=prov,
            ),
            Asset(
                id="vo",
                kind="audio",
                path="vo.wav",
                sha256=hashlib.sha256(vo.read_bytes()).hexdigest(),
                provenance=prov,
            ),
        ],
        items=[
            VisualClip(asset_id="bg", start_ms=0, duration_ms=2000, motion="none"),
            AudioClip(asset_id="vo", start_ms=0, duration_ms=2000, gain_db=0.0),
            Caption(text="Brand test", start_ms=200, duration_ms=1600),
        ],
    )
    branded = apply_brand_kit_to_timeline(
        storage,
        tenant_id=tenant_id,
        kit_id=loaded.kit_id,
        timeline=tl,
        job_dir=job_dir,
        lower_third_overlays=[
            LowerThirdOverlay(text="Host Name", subtitle="Episode 1", start_ms=200, duration_ms=1400),
        ],
    )
    assert branded.effects is not None
    # Expect 3 overlays: logo + watermark + lower third
    assert len(branded.effects.overlays) == 3

    mp4_path = tmp_path / "branded.mp4"
    work = tmp_path / "work"
    work.mkdir()
    render(branded, job_dir, work, mp4_path, timeout_s=120)
    meta = verify_output(mp4_path, branded, tolerance_ms=200)
    assert meta["width"] == 1080
    assert meta["height"] == 1920
    assert meta["video_codec"] == "h264"
    assert meta["audio_codec"] == "aac"
    assert meta["duration_ms"] >= 1800

    # Verify lower third appears ONLY during its requested [200ms, 1600ms] window
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None

    def _gold_lt_pixels(at_s: float) -> int:
        frame_png = tmp_path / f"lt_frame_{int(at_s * 1000)}.png"
        subprocess.run(
            [ffmpeg, "-hide_banner", "-y", "-ss", f"{at_s:.3f}", "-i", str(mp4_path), "-frames:v", "1", str(frame_png)],
            check=True,
            capture_output=True,
            timeout=30,
        )
        with Image.open(frame_png) as img:
            band = img.convert("RGB").crop((0, 1400, 1080, 1920))
            return sum(1 for r, g, b in band.getdata() if r > 200 and g > 170 and b < 120)

    assert _gold_lt_pixels(0.067) == 0, "lower third must not appear before start_ms"
    assert _gold_lt_pixels(0.800) > 300, "lower third must be visible during [start_ms, start_ms + duration_ms]"
    assert _gold_lt_pixels(1.900) == 0, "lower third must disappear after start_ms + duration_ms"

    # Delete removes both logo and watermark blobs
    delete_brand_kit(storage, tenant_id=tenant_id, kit_id=kit.kit_id)


def test_brand_kit_yaml_parses_standalone_and_nested_channel_blocks(tmp_path: Path) -> None:
    # Nested `brand_kit:` block (Aividio default.yml style)
    parsed_default = parse_brand_kit_yaml_dict(
        {
            "name": "Default Channel",
            "brand_kit": {
                "logo_path": "logo.png",
                "logo_position": "top_left",
                "logo_opacity": 0.75,
                "watermark_path": "wm.png",
                "watermark_position": "bottom_center",
                "watermark_opacity": 0.25,
                "colors": {"text": "#FFFFFF", "secondary": "#111111", "accent": "#FFD700", "background": "#000000B0"},
                "lower_third_style": {"position": "bottom_right", "font_size": 40, "bg_color": "#000000DD"},
            },
        }
    )
    assert parsed_default.logo_position == "top-left"
    assert parsed_default.watermark_position == "bottom-center"
    assert parsed_default.lower_third.position == "bottom-right"
    assert parsed_default.lower_third.font_size == 40

    # Nested `brand:` block (Aividio spiritrising.yml style)
    parsed_spirit = parse_brand_kit_yaml_dict(
        {
            "name": "SpiritRising",
            "brand": {
                "logo": "assets/logo.png",
                "logo_position": "top_right",
                "watermark": "assets/logo.png",
                "watermark_opacity": 0.3,
                "colors": {"primary": "#E2B714", "secondary": "#1A1A2E", "accent": "#FFD700"},
            },
        }
    )
    assert parsed_spirit.logo_path == "assets/logo.png"
    assert parsed_spirit.watermark_path == "assets/logo.png"
    assert parsed_spirit.colors.highlight_color == "#FFD700"

    # Full file import + traversal & symlink rejection
    kit_dir = tmp_path / "kit"
    kit_dir.mkdir()
    _make_rgba_badge(kit_dir / "logo.png", (255, 200, 0, 255))
    _make_rgba_badge(kit_dir / "wm.png", (255, 255, 255, 180))
    yaml_file = kit_dir / "brand_kit.yaml"
    yaml_file.write_text(
        "\n".join(
            [
                "name: Studio Brand",
                "logo_path: logo.png",
                "logo_position: top-right",
                "watermark_path: wm.png",
                "watermark_position: bottom-right",
                "watermark_opacity: 0.35",
            ]
        ),
        encoding="utf-8",
    )
    loaded_yaml = load_brand_kit_yaml_file(yaml_file)
    assert validate_brand_kit_yaml(loaded_yaml, base_dir=kit_dir) == []

    storage = tmp_path / "store"
    tenant_id = uuid.uuid4()
    imported = import_brand_kit_from_yaml(
        storage,
        tenant_id=tenant_id,
        yaml_source=yaml_file,
        slug="studio-brand",
        strict_assets=True,
    )
    assert imported.logo is not None
    assert imported.watermark is not None
    assert imported.font is not None
    assert "montserrat" in imported.font.family.lower()
    assert BrandKitStore(storage).get(tenant_id=tenant_id, kit_id=imported.kit_id).slug == "studio-brand"

    # Path traversal rejected
    traversal = parse_brand_kit_yaml_dict({"logo_path": "../../etc/passwd"})
    issues = validate_brand_kit_yaml(traversal, base_dir=kit_dir)
    assert issues and "escapes base_dir" in issues[0]

    # Symlink rejected
    outside = _make_rgba_badge(tmp_path / "outside.png", (10, 20, 30, 255))
    link = kit_dir / "link.png"
    link.symlink_to(outside)
    symlink_parsed = parse_brand_kit_yaml_dict({"logo_path": "link.png"})
    sym_issues = validate_brand_kit_yaml(symlink_parsed, base_dir=kit_dir)
    assert sym_issues and "symlink" in sym_issues[0]


# ---------------------------------------------------------------------------
# G86: Typed channel assets & shared named lookup with tenant isolation
# ---------------------------------------------------------------------------


def test_typed_channel_assets_upload_resolve_and_tenant_isolation(tmp_path: Path) -> None:
    assert set(CHANNEL_ASSET_CATEGORIES) <= set(MEDIA_CATEGORIES)
    storage = tmp_path / "media_store"
    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()

    whoosh_wav = _make_wav(tmp_path / "whoosh.wav", duration_s=0.6, freq_hz=300.0)
    intro_mp4 = _make_mp4(tmp_path / "intro.mp4", duration_s=1.0)
    outro_mp4 = _make_mp4(tmp_path / "outro.mp4", duration_s=1.0)
    trans_mp4 = _make_mp4(tmp_path / "wipe.mp4", duration_s=0.8)
    overlay_png = _make_rgba_badge(tmp_path / "sparkle.png", (255, 240, 120, 220))
    overlay_mp4 = _make_mp4(tmp_path / "grain.mp4", duration_s=0.8)
    wm_png = _make_rgba_badge(tmp_path / "mark.png", (255, 255, 255, 160))

    sfx_item = upload_library_media(
        storage,
        tenant_id=tenant_a,
        category="sound_effect",
        data=whoosh_wav,
        filename="whoosh.wav",
        tags=["transition", "sfx"],
        attestation=_attestation(),
    )
    intro_item = upload_library_media(
        storage,
        tenant_id=tenant_a,
        category="intro",
        data=intro_mp4,
        filename="channel_intro.mp4",
        attestation=_attestation(),
    )
    outro_item = upload_library_media(
        storage,
        tenant_id=tenant_a,
        category="outro",
        data=outro_mp4,
        filename="channel_outro.mp4",
        attestation=_attestation(),
    )
    trans_item = upload_library_media(
        storage,
        tenant_id=tenant_a,
        category="transition",
        data=trans_mp4,
        filename="wipe_fast.mp4",
        attestation=_attestation(),
    )
    ov_img = upload_library_media(
        storage,
        tenant_id=tenant_a,
        category="overlay",
        data=overlay_png,
        filename="sparkle.png",
        attestation=_attestation(),
    )
    ov_vid = upload_library_media(
        storage,
        tenant_id=tenant_a,
        category="overlay",
        data=overlay_mp4,
        filename="film_grain.mp4",
        attestation=_attestation(),
    )
    wm_item = upload_library_media(
        storage,
        tenant_id=tenant_a,
        category="watermark",
        data=wm_png,
        filename="channel_mark.png",
        attestation=_attestation(),
    )

    res_sfx = resolve_sound_effect(storage, tenant_id=tenant_a, name="WHOOSH")
    assert res_sfx is not None and res_sfx[0].media_id == sfx_item.media_id and res_sfx[1].is_file()
    res_intro = resolve_intro(storage, tenant_id=tenant_a, name="channel_intro")
    assert res_intro is not None and res_intro[0].media_id == intro_item.media_id and res_intro[1].is_file()
    res_outro = resolve_outro(storage, tenant_id=tenant_a, name="channel_outro.mp4")
    assert res_outro is not None and res_outro[0].media_id == outro_item.media_id and res_outro[1].is_file()
    res_trans = resolve_transition(storage, tenant_id=tenant_a, name="wipe_fast")
    assert res_trans is not None and res_trans[0].media_id == trans_item.media_id and res_trans[1].is_file()
    res_ov_img = resolve_overlay(storage, tenant_id=tenant_a, name="sparkle")
    assert res_ov_img is not None and res_ov_img[0].media_id == ov_img.media_id and res_ov_img[1].is_file()
    res_ov_vid = resolve_overlay(storage, tenant_id=tenant_a, name="film_grain")
    assert res_ov_vid is not None and res_ov_vid[0].media_id == ov_vid.media_id and res_ov_vid[1].is_file()
    res_wm = resolve_watermark(storage, tenant_id=tenant_a, name="channel_mark")
    assert res_wm is not None and res_wm[0].media_id == wm_item.media_id and res_wm[1].is_file()

    # Category filter & tag listing
    assert len(list_media_items(storage, tenant_id=tenant_a, category="overlay")) == 2
    assert len(list_media_items(storage, tenant_id=tenant_a, tag="sfx")) == 1

    # Strict cross-tenant isolation (lookup returns None; direct get raises 404)
    assert find_media_by_name(storage, tenant_id=tenant_b, category="sound_effect", name="whoosh") is None
    assert resolve_watermark(storage, tenant_id=tenant_b, name="channel_mark") is None
    with pytest.raises(MediaLibraryNotFoundError):
        get_media_item(storage, tenant_b, sfx_item.media_id)


@pytest.mark.db
def test_yaml_brand_kit_import_to_video_with_timed_lower_third(client, make_tenant, tmp_path: Path) -> None:
    _, headers = make_tenant("yaml-to-video")
    yaml_text = "\n".join(
        [
            "name: Studio YAML Kit",
            "colors:",
            "  text: '#FFFFFF'",
            "  secondary: '#000000'",
            "  accent: '#FFE14D'",
            "  background: '#0A0A0AC0'",
            "fonts:",
            "  caption: Montserrat-Bold",
            "lower_third_style:",
            "  bg_color: '#0A0A0ACC'",
            "  text_color: '#FFE14D'",
            "  font: Montserrat-Bold",
            "  font_size: 40",
            "  position: bottom_left",
            "  padding: 20",
            "  margin_bottom: 80",
        ]
    )

    # HTTP YAML import rejects local filesystem asset paths (SSRF/traversal safety)
    r_bad = client.post(
        "/v1/brand-kits/import-yaml",
        headers=headers,
        json={"yaml": "name: Bad\nlogo_path: /etc/passwd\n"},
    )
    assert r_bad.status_code == 422

    r_imp = client.post(
        "/v1/brand-kits/import-yaml",
        headers=headers,
        json={"yaml": yaml_text, "slug": "studio-yaml-kit", "is_default": True},
    )
    assert r_imp.status_code == 201, r_imp.text
    kit_out = r_imp.json()
    kit_id = kit_out["id"]
    assert kit_out["font"] is not None
    assert "montserrat" in kit_out["font"]["family"].lower()

    # Submit a job referencing the YAML-imported kit + timed lower-third text
    r_job = client.post(
        "/v1/jobs",
        headers=headers,
        json={
            "topic": "YAML brand kit lower third test",
            "script": "Welcome to our studio demo today. Every frame looks crisp.",
            "template": "bold",
            "brand_kit_id": kit_id,
            "lower_thirds": [
                {"text": "Guest Speaker", "subtitle": "Founder", "start_ms": 500, "duration_ms": 1200},
            ],
        },
    )
    assert r_job.status_code == 202, r_job.text
    job_id = r_job.json()["id"]
    done = client.get(f"/v1/jobs/{job_id}", headers=headers).json()
    assert done["status"] == "succeeded", done

    files_resp = client.get(f"/v1/jobs/{job_id}/files", headers=headers).json()["files"]
    tl = client.get(files_resp["timeline.json"].removeprefix("http://testserver")).json()
    assert tl["caption_font"] is not None
    assert "montserrat" in tl["caption_font"]["name"].lower()
    lt_overlays = [ov for ov in (tl.get("effects") or {}).get("overlays", []) if ov.get("start_ms") is not None]
    assert len(lt_overlays) == 1
    assert lt_overlays[0]["start_ms"] == 500
    assert lt_overlays[0]["duration_ms"] == 1200

    mp4_path = tmp_path / "yaml_run.mp4"
    mp4_path.write_bytes(client.get(files_resp["output.mp4"].removeprefix("http://testserver")).content)
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None

    def _gold_pixels(at_s: float) -> int:
        frame = tmp_path / f"yaml_f_{int(at_s * 1000)}.png"
        subprocess.run(
            [ffmpeg, "-hide_banner", "-y", "-ss", f"{at_s:.3f}", "-i", str(mp4_path), "-frames:v", "1", str(frame)],
            check=True,
            capture_output=True,
            timeout=30,
        )
        with Image.open(frame) as img:
            band = img.convert("RGB").crop((0, 1400, 1080, 1920))
            return sum(1 for r, g, b in band.getdata() if r > 200 and g > 170 and b < 120)

    assert _gold_pixels(0.100) == 0
    assert _gold_pixels(1.000) > 200
    assert _gold_pixels(2.100) == 0


@pytest.mark.db
def test_lower_thirds_idempotency_conflict_and_admission_validation(
    client, make_tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Findings 10 & 12: lower_thirds changes return 409 on reused idempotency key; ignored combos return 422."""
    monkeypatch.setattr("video_studio.worker.enqueue", lambda _job_id: None)
    _, headers = make_tenant("lt-idemp-admit")

    # Finding 12: lower_thirds without a brand kit is rejected with 422
    r_no_kit = client.post(
        "/v1/jobs",
        headers=headers,
        json={
            "topic": "No brand kit lower third",
            "lower_thirds": [{"text": "Anna", "start_ms": 0, "duration_ms": 3000}],
        },
    )
    assert r_no_kit.status_code == 422, r_no_kit.text

    # Finding 12: lower_thirds on a social-post source job is rejected with 422
    r_kit = client.post("/v1/brand-kits", headers=headers, json={"name": "Idemp Kit"})
    assert r_kit.status_code == 201, r_kit.text
    kit_id = r_kit.json()["id"]

    r_source = client.post(
        "/v1/jobs",
        headers=headers,
        json={
            "source": {"kind": "social_post", "text": "Hello world from social post"},
            "brand_kit_id": kit_id,
            "lower_thirds": [{"text": "Anna", "start_ms": 0, "duration_ms": 3000}],
        },
    )
    assert r_source.status_code == 422, r_source.text

    # Finding 10: idempotency key returns same job on identical lower_thirds, 409 on text/timing/order changes
    idem_headers = {**headers, "Idempotency-Key": "lt-key-001"}
    base_payload = {
        "topic": "Idempotent nameplate test",
        "brand_kit_id": kit_id,
        "lower_thirds": [
            {"text": "Anna", "subtitle": "Host", "start_ms": 0, "duration_ms": 3000},
            {"text": "Chris", "subtitle": "Guest", "start_ms": 3500, "duration_ms": 2000},
        ],
    }
    r1 = client.post("/v1/jobs", headers=idem_headers, json=base_payload)
    assert r1.status_code == 202, r1.text
    r_same = client.post("/v1/jobs", headers=idem_headers, json=base_payload)
    assert r_same.status_code == 202
    assert r_same.json()["id"] == r1.json()["id"]

    # Changed name -> 409
    r_name = client.post(
        "/v1/jobs",
        headers=idem_headers,
        json={
            **base_payload,
            "lower_thirds": [
                {"text": "Bella", "subtitle": "Host", "start_ms": 0, "duration_ms": 3000},
                {"text": "Chris", "subtitle": "Guest", "start_ms": 3500, "duration_ms": 2000},
            ],
        },
    )
    assert r_name.status_code == 409, r_name.text

    # Changed timing -> 409
    r_time = client.post(
        "/v1/jobs",
        headers=idem_headers,
        json={
            **base_payload,
            "lower_thirds": [
                {"text": "Anna", "subtitle": "Host", "start_ms": 250, "duration_ms": 3000},
                {"text": "Chris", "subtitle": "Guest", "start_ms": 3500, "duration_ms": 2000},
            ],
        },
    )
    assert r_time.status_code == 409, r_time.text

    # Swapped order -> 409
    r_order = client.post(
        "/v1/jobs",
        headers=idem_headers,
        json={
            **base_payload,
            "lower_thirds": list(reversed(base_payload["lower_thirds"])),
        },
    )
    assert r_order.status_code == 409, r_order.text
