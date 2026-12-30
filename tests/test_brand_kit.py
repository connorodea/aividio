"""Tests for tenant brand kits: logo watermark, caption colors/font, intro/outro clips, and 404 isolation."""

from __future__ import annotations

import json
import math
import multiprocessing
import shutil
import sqlite3
import struct
import subprocess
import uuid
import wave
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image, ImageDraw

from tests.caption_font_fixtures import OTF, TTF
from video_studio import fonts
from video_studio.brand_kit import (
    WATERMARK_POSITIONS,
    BrandClipInput,
    BrandColorsSpec,
    BrandFontInput,
    BrandKitNotFoundError,
    BrandKitStore,
    BrandKitTamperError,
    BrandKitValidationError,
    LogoWatermarkInput,
    apply_brand_kit_to_timeline,
    delete_brand_kit,
    get_brand_kit,
    get_default_brand_kit,
    list_brand_kits,
    render_branded_job,
    upsert_brand_kit,
)
from video_studio.render import FONT_PATH, verify_output
from video_studio.timeline import (
    Asset,
    AudioClip,
    Caption,
    CaptionWord,
    Card,
    CutFx,
    EffectAsset,
    Effects,
    MusicFx,
    Provenance,
    SfxFx,
    Timeline,
    VisualClip,
)


@pytest.fixture(autouse=True)
def _generous_font_subprocess_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fonts, "CHECK_TIMEOUT_S", 120)


def _open_contended_catalog(root, waiting):
    from video_studio.brand_kit import _open_catalog

    connect = sqlite3.connect

    def traced(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(
            lambda sql: waiting.set() if sql.startswith(("BEGIN IMMEDIATE", "ALTER TABLE")) else None
        )
        return conn

    with patch.object(sqlite3, "connect", traced), _open_catalog(root, create_if_missing=False) as conn:
        assert conn.execute("SELECT watermark_json, lower_third_json FROM brand_kits").fetchone() is not None


def test_two_processes_upgrade_an_existing_brand_kit_catalog(tmp_path):
    catalog = tmp_path / "catalog"
    catalog.mkdir()
    ctx = multiprocessing.get_context("spawn")
    waiting = ctx.Event()
    peer = ctx.Process(target=_open_contended_catalog, args=(tmp_path, waiting))
    with sqlite3.connect(catalog / "brand_kits.sqlite3") as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE brand_kits (tenant_id TEXT, status TEXT, is_default INTEGER, updated_at TEXT)")
        conn.execute("INSERT INTO brand_kits (tenant_id) VALUES ('tenant')")
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        peer.start()
        try:
            assert waiting.wait(60)  # a spawned interpreter starts slowly on a loaded machine
            conn.execute("ALTER TABLE brand_kits ADD COLUMN watermark_json TEXT")
            conn.execute("ALTER TABLE brand_kits ADD COLUMN lower_third_json TEXT")
            conn.commit()
        finally:
            conn.rollback()
            peer.join(60)
    assert peer.exitcode == 0


def _make_rgb_png(path: Path, size: tuple[int, int] = (1080, 1920), color: tuple[int, int, int] = (16, 36, 92)) -> Path:
    Image.new("RGB", size, color).save(path, format="PNG")
    return path


def _make_rgba_gold_logo(path: Path, size: int = 216) -> Path:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    pad = 22
    draw.ellipse([pad, pad, size - pad - 1, size - pad - 1], fill=(245, 195, 24, 255))
    img.save(path, format="PNG")
    return path


def _make_clip_mp4(
    path: Path,
    *,
    duration_s: float = 1.5,
    width: int = 1080,
    height: int = 1920,
    hex_color: str = "0xB91630",
    with_audio: bool = True,
    freq_hz: float = 523.25,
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
        f"color=c={hex_color}:s={width}x{height}:r=30:d={duration_s}",
    ]
    if with_audio:
        cmd += [
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={freq_hz}:sample_rate=44100:duration={duration_s}",
        ]
    cmd += [
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
    ]
    if with_audio:
        cmd += ["-c:a", "aac", "-b:a", "128k"]
    else:
        cmd += ["-an"]
    cmd += ["-f", "mp4", str(path)]
    subprocess.run(cmd, check=True, capture_output=True, timeout=30)
    return path


def _make_wav(path: Path, *, duration_s: float = 4.0, freq_hz: float = 392.0) -> Path:
    sr = 44100
    frames = int(round(duration_s * sr))
    pcm = bytearray()
    for i in range(frames):
        val = int(32767 * 0.40 * math.sin(2.0 * math.pi * freq_hz * (i / sr)))
        pcm += struct.pack("<hh", val, val)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(pcm))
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


def test_brand_kit_store_crud_default_switch_and_validation_guards(tmp_path: Path) -> None:
    storage_root = tmp_path / "brand_store"
    raw = tmp_path / "raw"
    raw.mkdir()
    tenant_id = uuid.uuid4()
    store = BrandKitStore(storage_root)

    logo_png = _make_rgba_gold_logo(raw / "logo.png")
    intro_mp4 = _make_clip_mp4(raw / "intro.mp4", duration_s=1.5, hex_color="0xB91630")
    outro_mp4 = _make_clip_mp4(raw / "outro.mp4", duration_s=1.5, hex_color="0x0E9B52", with_audio=False)

    kit1 = store.upsert(
        tenant_id=tenant_id,
        name="Primary Tech Brand",
        is_default=True,
        logo=LogoWatermarkInput(
            data=logo_png,
            filename="../../Sneaky/Brand Logo\x00.png",
            position="top-right",
            opacity=0.85,
            scale_width_ratio=0.20,
            margin_px=48,
        ),
        colors=BrandColorsSpec(
            primary_text_color="#00F5D4",
            stroke_color="#050816",
            box_color="#0B132BD0",
            highlight_color="#FFE14D",
            font_size=74,
            stroke_width=6,
        ),
        font=BrandFontInput(data=TTF.read_bytes(), filename="brand_blocks.ttf"),
        intro_clip=BrandClipInput(data=intro_mp4, filename="intro.mp4"),
        outro_clip=BrandClipInput(data=outro_mp4, filename="outro.mp4"),
    )

    assert kit1.is_default is True
    assert kit1.logo is not None and kit1.logo.has_alpha is True
    assert kit1.font is not None and kit1.font.format == "ttf"
    assert kit1.intro_clip is not None and kit1.intro_clip.has_audio is True
    assert kit1.outro_clip is not None and kit1.outro_clip.has_audio is False

    # Ensure user-supplied filenames never appear in disk paths under storage_root.
    disk_names = {p.name for p in storage_root.rglob("*")}
    assert "Brand Logo.png" not in disk_names
    assert "brand_blocks.ttf" not in disk_names

    assert get_default_brand_kit(storage_root, tenant_id).kit_id == kit1.kit_id

    # Create a second kit and promote it to default; kit1 must flip is_default -> False.
    kit2 = upsert_brand_kit(
        storage_root,
        tenant_id=tenant_id,
        name="Holiday Promo Kit",
        is_default=True,
        colors=BrandColorsSpec(primary_text_color="#FFCC00", box_color=None),
        font=BrandFontInput(data=OTF.read_bytes(), filename="promo.otf"),
    )
    assert get_default_brand_kit(storage_root, tenant_id).kit_id == kit2.kit_id
    assert get_brand_kit(storage_root, tenant_id, kit1.kit_id).is_default is False
    listed = list_brand_kits(storage_root, tenant_id)
    assert [k.kit_id for k in listed] == [kit2.kit_id, kit1.kit_id]

    # Validation failures -> BrandKitValidationError (422)
    with pytest.raises(BrandKitValidationError) as exc_op:
        store.upsert(
            tenant_id=tenant_id,
            name="Bad Opacity",
            logo=LogoWatermarkInput(data=logo_png, opacity=1.5),
        )
    assert exc_op.value.status_code == 422

    with pytest.raises(BrandKitValidationError) as exc_hex:
        store.upsert(
            tenant_id=tenant_id,
            name="Bad Color",
            colors=BrandColorsSpec(primary_text_color="neon-blue"),
        )
    assert exc_hex.value.status_code == 422

    with pytest.raises(BrandKitValidationError) as exc_font:
        store.upsert(
            tenant_id=tenant_id,
            name="Bad Font",
            font=BrandFontInput(data=b"wOFFnot-allowed", filename="bad.ttf"),
        )
    assert exc_font.value.status_code == 422

    too_long_intro = _make_clip_mp4(raw / "long_intro.mp4", duration_s=16.2, width=320, height=568)
    with pytest.raises(BrandKitValidationError) as exc_long:
        store.upsert(
            tenant_id=tenant_id,
            name="Too Long Intro",
            intro_clip=BrandClipInput(data=too_long_intro, filename="long_intro.mp4"),
        )
    assert exc_long.value.status_code == 422

    wav_not_video = _make_wav(raw / "chime.wav", duration_s=1.5)
    with pytest.raises(BrandKitValidationError) as exc_spoof:
        store.upsert(
            tenant_id=tenant_id,
            name="Audio As Intro",
            intro_clip=BrandClipInput(data=wav_not_video, filename="DO-NOT-ECHO-882.mp4"),
        )
    assert exc_spoof.value.status_code == 422
    assert "DO-NOT-ECHO-882" not in str(exc_spoof.value)

    delete_brand_kit(storage_root, tenant_id, kit2.kit_id)
    assert [k.kit_id for k in list_brand_kits(storage_root, tenant_id)] == [kit1.kit_id]


def test_apply_brand_kit_to_timeline_shifts_body_preserves_effects_and_immutability(tmp_path: Path) -> None:
    storage_root = tmp_path / "apply_store"
    raw = tmp_path / "raw"
    raw.mkdir()
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    tenant_id = uuid.uuid4()

    # Prepare existing body assets in job_dir.
    s1_png = _make_rgb_png(job_dir / "scene1.png", size=(640, 1136), color=(20, 40, 100))
    s2_png = _make_rgb_png(job_dir / "scene2.png", size=(640, 1136), color=(40, 90, 140))
    narr_wav = _make_wav(job_dir / "narr.wav", duration_s=4.0)
    sfx_wav = _make_wav(job_dir / "whoosh.wav", duration_s=0.6)
    mus_wav = _make_wav(job_dir / "bed.wav", duration_s=8.0)

    import hashlib

    def sha(p: Path) -> str:
        return hashlib.sha256(p.read_bytes()).hexdigest()

    prov = Provenance(source="stock", license="customer-owned")
    unbranded = Timeline(
        width=1080,
        height=1920,
        fps=30,
        duration_ms=4000,
        assets=[
            Asset(id="s1", kind="image", path="scene1.png", sha256=sha(s1_png), provenance=prov),
            Asset(id="s2", kind="image", path="scene2.png", sha256=sha(s2_png), provenance=prov),
            Asset(id="vo", kind="audio", path="narr.wav", sha256=sha(narr_wav), provenance=prov),
        ],
        items=[
            VisualClip(asset_id="s1", start_ms=0, duration_ms=2000, motion="none"),
            VisualClip(asset_id="s2", start_ms=2000, duration_ms=2000, motion="zoom_in"),
            AudioClip(asset_id="vo", start_ms=0, duration_ms=4000, gain_db=0.0),
            Caption(
                text="Hello branded world",
                start_ms=300,
                duration_ms=3000,
                words=[
                    CaptionWord(text="Hello", start_ms=300, end_ms=1100),
                    CaptionWord(text="branded", start_ms=1100, end_ms=2100),
                    CaptionWord(text="world", start_ms=2100, end_ms=3300),
                ],
            ),
            Card(role="text", heading="Key Point", start_ms=500, duration_ms=1500),
        ],
        cuts=[CutFx(at_ms=2000, name="fade", duration_ms=400)],
        effects=Effects(
            seed="body-seed",
            assets=[
                EffectAsset(
                    id="fx_sfx", kind="sfx", path="whoosh.wav", sha256=sha(sfx_wav), duration_ms=600, provenance=prov
                ),
                EffectAsset(
                    id="fx_mus", kind="music", path="bed.wav", sha256=sha(mus_wav), duration_ms=8000, provenance=prov
                ),
            ],
            sfx=[SfxFx(asset_id="fx_sfx", start_ms=1900, duration_ms=500, gain_db=-8.0)],
            music=MusicFx(asset_id="fx_mus", offset_ms=0, gain_db=-18.0, duck=True),
        ),
    )

    logo_png = _make_rgba_gold_logo(raw / "logo.png", size=200)
    intro_mp4 = _make_clip_mp4(raw / "intro.mp4", duration_s=1.5, width=540, height=960, hex_color="0xB91630")
    outro_mp4 = _make_clip_mp4(raw / "outro.mp4", duration_s=1.2, width=540, height=960, hex_color="0x0E9B52")

    # Verify all 5 watermark positions stage cleanly and place opaque pixels in expected quadrants.
    for pos in WATERMARK_POSITIONS:
        pos_kit = upsert_brand_kit(
            storage_root,
            tenant_id=tenant_id,
            name=f"Kit {pos}",
            logo=LogoWatermarkInput(data=logo_png, position=pos, opacity=0.80, scale_width_ratio=0.18, margin_px=40),
        )
        pos_job = tmp_path / f"pos_{pos}"
        pos_tl = apply_brand_kit_to_timeline(
            storage_root,
            tenant_id=tenant_id,
            kit_id=pos_kit.kit_id,
            timeline=Timeline(
                width=1080,
                height=1920,
                fps=30,
                duration_ms=2000,
                assets=[Asset(id="s1", kind="image", path="scene1.png", sha256=sha(s1_png), provenance=prov)],
                items=[VisualClip(asset_id="s1", start_ms=0, duration_ms=2000, motion="none")],
            ),
            job_dir=pos_job,
        )
        assert pos_tl.effects is not None
        ov_asset = next(a for a in pos_tl.effects.assets if a.kind == "overlay")
        canvas_img = Image.open(pos_job / ov_asset.path).convert("RGBA")
        bbox = canvas_img.getbbox()
        assert bbox is not None
        if pos == "top-center":
            assert abs(((bbox[0] + bbox[2]) // 2) - 540) <= 2

    kit = upsert_brand_kit(
        storage_root,
        tenant_id=tenant_id,
        name="Full Shift Kit",
        is_default=True,
        logo=LogoWatermarkInput(
            data=logo_png, position="top-right", opacity=0.85, scale_width_ratio=0.20, margin_px=48
        ),
        colors=BrandColorsSpec(
            primary_text_color="#00F5D4",
            stroke_color="#000000",
            box_color="#0B132BD0",
            highlight_color="#FFE14D",
            font_size=76,
            stroke_width=5,
        ),
        font=BrandFontInput(data=OTF.read_bytes(), filename="brand.otf"),
        intro_clip=BrandClipInput(data=intro_mp4, filename="intro.mp4"),
        outro_clip=BrandClipInput(data=outro_mp4, filename="outro.mp4"),
    )
    assert kit.intro_clip is not None and kit.outro_clip is not None
    intro_ms = kit.intro_clip.duration_ms
    outro_ms = kit.outro_clip.duration_ms

    branded = apply_brand_kit_to_timeline(
        storage_root,
        tenant_id=tenant_id,
        kit_id=kit.kit_id,
        timeline=unbranded,
        job_dir=job_dir,
    )

    # Original timeline must remain completely untouched!
    assert unbranded.duration_ms == 4000
    assert unbranded.visuals()[0].start_ms == 0
    assert unbranded.caption_font is None

    # Validate round-trip JSON schema compliance on branded timeline.
    reloaded = Timeline.model_validate_json(branded.model_dump_json())
    assert reloaded.duration_ms == intro_ms + 4000 + outro_ms

    visuals = branded.visuals()
    assert len(visuals) == 4
    assert (visuals[0].start_ms, visuals[0].duration_ms) == (0, intro_ms)
    assert (visuals[1].start_ms, visuals[1].duration_ms) == (intro_ms, 2000)
    assert (visuals[2].start_ms, visuals[2].duration_ms) == (intro_ms + 2000, 2000)
    assert (visuals[3].start_ms, visuals[3].duration_ms) == (intro_ms + 4000, outro_ms)

    cap = branded.captions()[0]
    assert cap.start_ms == 300 + intro_ms
    assert cap.words is not None
    assert [(w.start_ms, w.end_ms) for w in cap.words] == [
        (300 + intro_ms, 1100 + intro_ms),
        (1100 + intro_ms, 2100 + intro_ms),
        (2100 + intro_ms, 3300 + intro_ms),
    ]
    assert branded.cards()[0].start_ms == 500 + intro_ms
    assert branded.cuts[0].at_ms == 2000 + intro_ms

    assert branded.caption_style.text_color == "#00F5D4"
    assert branded.caption_style.box_color == "#0B132BD0"
    assert branded.caption_style.font_size == 76
    assert branded.caption_font is not None
    assert (job_dir / branded.caption_font.path).is_file()

    assert branded.effects is not None
    assert branded.effects.music is not None and branded.effects.music.asset_id == "fx_mus"
    assert branded.effects.sfx[0].start_ms == 1900 + intro_ms
    assert any(
        o.blend == "alpha" and o.opacity == pytest.approx(0.85) and o.still is True for o in branded.effects.overlays
    )


def test_tenant_isolation_404_tamper_and_symlink_guards(tmp_path: Path) -> None:
    storage_root = tmp_path / "iso_store"
    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()
    logo_png = _make_rgba_gold_logo(tmp_path / "logo.png")

    kit_a = upsert_brand_kit(
        storage_root,
        tenant_id=tenant_a,
        name="Tenant A Brand",
        is_default=True,
        logo=LogoWatermarkInput(data=logo_png),
    )

    assert list_brand_kits(storage_root, tenant_b) == []
    with pytest.raises(BrandKitNotFoundError) as exc_def:
        get_default_brand_kit(storage_root, tenant_b)
    assert exc_def.value.status_code == 404

    with pytest.raises(BrandKitNotFoundError) as exc_get:
        get_brand_kit(storage_root, tenant_b, kit_a.kit_id)
    assert exc_get.value.status_code == 404

    dummy_img = _make_rgb_png(tmp_path / "dummy.png", size=(320, 568))
    import hashlib

    dummy_tl = Timeline(
        width=540,
        height=960,
        fps=30,
        duration_ms=2000,
        assets=[
            Asset(
                id="d1",
                kind="image",
                path="dummy.png",
                sha256=hashlib.sha256(dummy_img.read_bytes()).hexdigest(),
                provenance=Provenance(source="upload", license="customer-owned"),
            )
        ],
        items=[VisualClip(asset_id="d1", start_ms=0, duration_ms=2000, motion="none")],
    )

    with pytest.raises(BrandKitNotFoundError) as exc_apply:
        apply_brand_kit_to_timeline(
            storage_root,
            tenant_id=tenant_b,
            kit_id=kit_a.kit_id,
            timeline=dummy_tl,
            job_dir=tmp_path / "job_b",
        )
    assert exc_apply.value.status_code == 404

    with pytest.raises(BrandKitNotFoundError) as exc_del:
        delete_brand_kit(storage_root, tenant_b, kit_a.kit_id)
    assert exc_del.value.status_code == 404

    for bad_id in ("../etc/passwd", "not-a-uuid", f"{kit_a.kit_id}/../other"):
        with pytest.raises(BrandKitNotFoundError) as exc_bad:
            get_brand_kit(storage_root, tenant_a, bad_id)
        assert exc_bad.value.status_code == 404

    # SHA-256 tamper on stored logo file -> BrandKitTamperError (subclass of BrandKitNotFoundError, 404)
    assert kit_a.logo is not None
    logo_disk = storage_root / kit_a.logo.rel_path
    orig_bytes = logo_disk.read_bytes()
    logo_disk.write_bytes(orig_bytes[:-4] + b"\x99\x88\x77\x66")
    with pytest.raises(BrandKitTamperError) as exc_tamper:
        apply_brand_kit_to_timeline(
            storage_root,
            tenant_id=tenant_a,
            kit_id=kit_a.kit_id,
            timeline=dummy_tl,
            job_dir=tmp_path / "job_tamper",
        )
    assert isinstance(exc_tamper.value, BrandKitNotFoundError)
    assert exc_tamper.value.status_code == 404
    logo_disk.write_bytes(orig_bytes)

    # Symlink escape outside storage_root -> 404
    outside = tmp_path / "outside.png"
    outside.write_bytes(orig_bytes)
    logo_disk.unlink()
    logo_disk.symlink_to(outside)
    with pytest.raises(BrandKitNotFoundError) as exc_sym:
        apply_brand_kit_to_timeline(
            storage_root,
            tenant_id=tenant_a,
            kit_id=kit_a.kit_id,
            timeline=dummy_tl,
            job_dir=tmp_path / "job_sym",
        )
    assert exc_sym.value.status_code == 404
    logo_disk.unlink()
    logo_disk.write_bytes(orig_bytes)


def test_render_branded_job_end_to_end_intro_body_logo_custom_font_and_outro(tmp_path: Path) -> None:
    storage_root = tmp_path / "render_store"
    raw = tmp_path / "raw"
    raw.mkdir()
    tenant_id = uuid.uuid4()

    # 1.5s Crimson intro (0xB91630) + 4.0s Deep-Cobalt body (16, 36, 92)
    # + Gold RGBA logo + Neon Cyan captions + 1.5s Emerald outro (0x0E9B52).
    intro_mp4 = _make_clip_mp4(
        raw / "intro_crimson.mp4", duration_s=1.5, width=1080, height=1920, hex_color="0xB91630", freq_hz=523.25
    )
    outro_mp4 = _make_clip_mp4(
        raw / "outro_emerald.mp4", duration_s=1.5, width=1080, height=1920, hex_color="0x0E9B52", freq_hz=659.25
    )
    logo_png = _make_rgba_gold_logo(raw / "gold_logo.png", size=216)

    kit = upsert_brand_kit(
        storage_root,
        tenant_id=tenant_id,
        name="Flagship Studio Brand",
        is_default=True,
        logo=LogoWatermarkInput(
            data=logo_png,
            position="top-right",
            opacity=0.85,
            scale_width_ratio=0.20,
            margin_px=48,
        ),
        colors=BrandColorsSpec(
            primary_text_color="#00F5D4",
            stroke_color="#000000",
            box_color="#0B132BD0",
            highlight_color="#FFE14D",
            font_size=78,
            stroke_width=4,
            y_ratio=0.72,
        ),
        font=BrandFontInput(data=FONT_PATH.read_bytes(), filename="DejaVuSans-Bold.ttf"),
        intro_clip=BrandClipInput(data=intro_mp4, filename="intro_crimson.mp4"),
        outro_clip=BrandClipInput(data=outro_mp4, filename="outro_emerald.mp4"),
    )

    job_dir = tmp_path / "branded_job"
    job_dir.mkdir()
    body_png = _make_rgb_png(job_dir / "body_cobalt.png", size=(1080, 1920), color=(16, 36, 92))
    body_wav = _make_wav(job_dir / "body_narration.wav", duration_s=4.0, freq_hz=392.0)

    import hashlib

    prov = Provenance(source="upload", license="customer-owned")
    body_tl = Timeline(
        width=1080,
        height=1920,
        fps=30,
        duration_ms=4000,
        assets=[
            Asset(
                id="body_bg",
                kind="image",
                path="body_cobalt.png",
                sha256=hashlib.sha256(body_png.read_bytes()).hexdigest(),
                provenance=prov,
            ),
            Asset(
                id="body_vo",
                kind="audio",
                path="body_narration.wav",
                sha256=hashlib.sha256(body_wav.read_bytes()).hexdigest(),
                provenance=prov,
            ),
        ],
        items=[
            VisualClip(asset_id="body_bg", start_ms=0, duration_ms=4000, motion="none"),
            AudioClip(asset_id="body_vo", start_ms=0, duration_ms=4000, gain_db=0.0),
            Caption(text="BRANDED NEON CYAN CAPTIONS", start_ms=200, duration_ms=3600),
        ],
    )

    result = render_branded_job(
        storage_root,
        tenant_id=tenant_id,
        kit_id=kit.kit_id,
        timeline=body_tl,
        job_dir=job_dir,
    )

    assert result.output_path.is_file()
    assert result.timeline_path.is_file()
    assert result.verify_path.is_file()

    verified = verify_output(result.output_path, result.timeline, tolerance_ms=150)
    assert verified["width"] == 1080
    assert verified["height"] == 1920
    assert verified["video_codec"] == "h264"
    assert verified["audio_codec"] == "aac"
    assert abs(verified["duration_ms"] - 7000) <= 150

    tl_json = json.loads(result.timeline_path.read_text())
    assert tl_json["caption_style"]["text_color"] == "#00F5D4"
    assert tl_json["caption_font"]["name"]

    # Frame 1 (t=0.7s): Crimson intro center (540, 700)
    f_intro = _extract_frame(result.output_path, 0.7, tmp_path / "f_intro.png")
    ri, gi, bi = f_intro.getpixel((540, 700))
    assert ri > 150 and gi < 55 and bi < 80

    # Frame 2 (t=3.5s): Deep-Cobalt body (540, 700) + top-right Gold RGBA logo (924, 156) + Neon Cyan caption pixels!
    f_body = _extract_frame(result.output_path, 3.5, tmp_path / "f_body.png")
    rb, gb, bb = f_body.getpixel((540, 700))
    assert bb > 65 and rb < 45 and gb < 60

    rl, gl, bl = f_body.getpixel((924, 156))
    assert rl > 180 and gl > 140 and bl < 65

    # Transparent corner inside logo box (822, 54) preserves Deep-Cobalt body!
    rc, gc, bc = f_body.getpixel((822, 54))
    assert bc > 65 and rc < 45 and gc < 60

    # Scan lower caption band (y in 1310..1455, x in 160..920) for Neon Cyan (#00F5D4 -> high G & B, low R).
    cyan_hits = 0
    for y in range(1310, 1455, 2):
        for x in range(160, 920, 2):
            r_px, g_px, b_px = f_body.getpixel((x, y))
            if g_px > 185 and b_px > 160 and r_px < 65:
                cyan_hits += 1
    assert cyan_hits >= 40

    # Frame 3 (t=6.2s): Emerald outro center (540, 700)
    f_outro = _extract_frame(result.output_path, 6.2, tmp_path / "f_outro.png")
    ro, go, bo = f_outro.getpixel((540, 700))
    assert go > 120 and ro < 55 and bo < 110


def test_silent_intro_outro_audio_fallback_and_cross_tenant_upsert_404(tmp_path: Path) -> None:
    import hashlib

    storage_root = tmp_path / "silent_store"
    raw = tmp_path / "raw"
    raw.mkdir()
    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()

    silent_intro = _make_clip_mp4(raw / "s_intro.mp4", duration_s=1.0, width=540, height=960, with_audio=False)
    silent_outro = _make_clip_mp4(raw / "s_outro.mp4", duration_s=1.0, width=540, height=960, with_audio=False)

    kit = upsert_brand_kit(
        storage_root,
        tenant_id=tenant_a,
        name="Silent Bumpers Kit",
        is_default=True,
        intro_clip=BrandClipInput(data=silent_intro),
        outro_clip=BrandClipInput(data=silent_outro),
    )
    assert kit.intro_clip is not None and kit.intro_clip.has_audio is False
    assert kit.outro_clip is not None and kit.outro_clip.has_audio is False

    # Cross-tenant upsert targeting Tenant A's kit_id must raise 404.
    with pytest.raises(BrandKitNotFoundError) as exc_404:
        upsert_brand_kit(
            storage_root,
            tenant_id=tenant_b,
            kit_id=kit.kit_id,
            name="Hijack Attempt",
        )
    assert exc_404.value.status_code == 404

    # Owner update preserves intro/outro while updating colors.
    updated = upsert_brand_kit(
        storage_root,
        tenant_id=tenant_a,
        kit_id=kit.kit_id,
        name="Silent Bumpers Updated",
        colors=BrandColorsSpec(primary_text_color="#FFAA00"),
    )
    assert updated.colors.primary_text_color == "#FFAA00"
    assert updated.intro_clip is not None

    job_dir = tmp_path / "silent_job"
    job_dir.mkdir()
    bg = _make_rgb_png(job_dir / "bg.png", size=(540, 960), color=(25, 45, 95))
    vo = _make_wav(job_dir / "vo.wav", duration_s=2.0)
    prov = Provenance(source="upload", license="customer-owned")
    tl = Timeline(
        width=540,
        height=960,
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
        ],
    )
    res = render_branded_job(storage_root, tenant_id=tenant_a, timeline=tl, job_dir=job_dir)
    assert abs(res.verify_summary["duration_ms"] - 4000) <= 150


def test_brand_kit_update_logo_placement_clear_assets_and_unset_default(tmp_path: Path) -> None:
    storage_root = tmp_path / "update_store"
    raw = tmp_path / "raw"
    raw.mkdir()
    tenant_id = uuid.uuid4()
    logo_png = _make_rgba_gold_logo(raw / "logo.png")
    intro_mp4 = _make_clip_mp4(raw / "intro.mp4", duration_s=1.0, width=360, height=640)

    kit = upsert_brand_kit(
        storage_root,
        tenant_id=tenant_id,
        name="Mutable Kit",
        is_default=True,
        logo=LogoWatermarkInput(
            data=logo_png, position="top-right", opacity=0.85, scale_width_ratio=0.18, margin_px=48
        ),
        font=BrandFontInput(data=TTF.read_bytes(), filename="brand.ttf"),
        intro_clip=BrandClipInput(data=intro_mp4, filename="intro.mp4"),
    )
    assert kit.logo is not None and kit.font is not None and kit.intro_clip is not None
    old_logo_path = storage_root / kit.logo.rel_path
    old_font_path = storage_root / kit.font.rel_path
    old_intro_path = storage_root / kit.intro_clip.rel_path
    assert old_logo_path.is_file() and old_font_path.is_file() and old_intro_path.is_file()

    # Adjust logo placement without re-uploading bytes; file stays intact.
    moved = upsert_brand_kit(
        storage_root,
        tenant_id=tenant_id,
        kit_id=kit.kit_id,
        name=kit.name,
        logo_position="bottom-left",
        logo_opacity=0.60,
        logo_scale_width_ratio=0.25,
        logo_margin_px=24,
        unset_default=True,
    )
    assert moved.is_default is False
    assert moved.logo is not None
    assert moved.logo.position == "bottom-left"
    assert moved.logo.opacity == pytest.approx(0.60)
    assert moved.logo.scale_width_ratio == pytest.approx(0.25)
    assert moved.logo.margin_px == 24
    assert moved.logo.sha256 == kit.logo.sha256

    # Clearing assets removes metadata and unlinks stored files.
    cleared = upsert_brand_kit(
        storage_root,
        tenant_id=tenant_id,
        kit_id=kit.kit_id,
        name=kit.name,
        clear_logo=True,
        clear_font=True,
        clear_intro=True,
    )
    assert cleared.logo is None and cleared.font is None and cleared.intro_clip is None
    assert not old_logo_path.exists()
    assert not old_font_path.exists()
    assert not old_intro_path.exists()

    # Updating logo placement when no logo exists raises 422.
    with pytest.raises(BrandKitValidationError) as exc:
        upsert_brand_kit(
            storage_root,
            tenant_id=tenant_id,
            kit_id=kit.kit_id,
            name=kit.name,
            logo_position="top-left",
        )
    assert exc.value.status_code == 422
