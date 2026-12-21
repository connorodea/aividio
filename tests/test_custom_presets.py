"""Tests for tenant-scoped saved job presets, custom templates with preview frames, and batch reuse."""

from __future__ import annotations

import copy
import json
import math
import os
import struct
import subprocess
import uuid
import wave
from pathlib import Path

import pytest
from PIL import Image, ImageStat

from video_studio.custom_presets import (
    CatalogTemplateEntry,
    CustomPresetNotFoundError,
    CustomPresetStore,
    CustomTemplateEntry,
    PresetRenderResult,
    PresetSceneInput,
    PresetValidationError,
    SavedJobPreset,
    apply_preset_to_batch_specs,
    apply_preset_to_job_spec,
    render_job_from_preset,
    render_template_preview_frame,
)
from video_studio.effects import EffectsSpec, OverlayLayer
from video_studio.render import verify_output
from video_studio.templates import TEMPLATES, Template
from video_studio.timeline import CaptionPreset, CaptionStyle, MusicFx


def _make_tone_wav(path: Path, *, duration_s: float = 6.5, freq_hz: float = 220.0, sr: int = 44100) -> Path:
    n_samples = int(sr * duration_s)
    buf = bytearray()
    for i in range(n_samples):
        t = i / sr
        sample = 0.25 * math.sin(2.0 * math.pi * freq_hz * t)
        val = max(-32767, min(32767, int(sample * 32767)))
        buf += struct.pack("<hh", val, val)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(buf))
    return path


def _extract_frame(video_path: Path, t_sec: float, out_png: Path) -> Image.Image:
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-ss",
            f"{t_sec:.3f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            str(out_png),
        ],
        check=True,
        capture_output=True,
    )
    return Image.open(out_png).convert("RGB")


def test_preset_crud_defaults_and_validation_guards(tmp_path: Path) -> None:
    store = CustomPresetStore(tmp_path / "preset_store")
    tenant_a = str(uuid.uuid4())
    tenant_b = str(uuid.uuid4())

    assert CustomTemplateEntry is CatalogTemplateEntry

    # Create preset inheriting defaults from built-in "karaoke" template.
    p1 = store.create_preset(
        tenant_a,
        name="High-Energy Shorts",
        description="Fast two-word yellow captions with bella voice",
        template_id="karaoke",
        caption_preset=CaptionPreset(style="hormozi", emoji=False),
        voice_speed=1.12,
        music=MusicFx(asset_id="music-dark-meditations", offset_ms=500, gain_db=-20.0, duck=True),
    )
    assert isinstance(p1, SavedJobPreset)
    assert p1.tenant_id == tenant_a
    assert p1.template_id == "karaoke"
    assert p1.voice == "af_bella"
    assert p1.voice_speed == pytest.approx(1.12)
    assert p1.transition == "pixelize"
    assert p1.caption_style.text_color == "#FFE600"
    assert p1.caption_preset is not None and p1.caption_preset.style == "hormozi"
    assert len(p1.sha256) == 64

    fetched = store.get_preset(tenant_a, p1.preset_id)
    assert fetched == p1
    listed = store.list_presets(tenant_a)
    assert [x.preset_id for x in listed] == [p1.preset_id]
    assert store.list_presets(tenant_b) == []

    # Validation guards (422): invalid voice format & unsupported Kokoro language prefix.
    for bad_voice in ("invalid-voice", "xm_unknownlang", "af_UPPERCASE"):
        with pytest.raises(PresetValidationError) as exc_v:
            store.create_preset(tenant_a, name="Bad Voice", voice=bad_voice)
        assert exc_v.value.status_code == 422

    # Validation guards (422): voice_speed out of bounds [0.7, 1.3].
    for bad_speed in (0.69, 1.31, 0.0, -1.0, float("nan")):
        with pytest.raises(PresetValidationError) as exc_s:
            store.create_preset(tenant_a, name="Bad Speed", voice_speed=bad_speed)
        assert exc_s.value.status_code == 422

    # Validation guards (422): unknown caption_preset style.
    with pytest.raises(PresetValidationError) as exc_cp:
        store.create_preset(
            tenant_a,
            name="Bad Caption Style",
            caption_preset=CaptionPreset(style="nonexistent-caption-style"),
        )
    assert exc_cp.value.status_code == 422

    # Validation guards (422): nonexistent template_id (neither built-in nor any custom template).
    with pytest.raises(PresetValidationError) as exc_tid:
        store.create_preset(tenant_a, name="Missing Template", template_id="no-such-template")
    assert exc_tid.value.status_code == 422

    # Referencing Tenant B's custom template from Tenant A's create_preset MUST return 404 (not 422/403)!
    store.create_custom_template(
        tenant_b,
        {
            "id": "b-secret-look",
            "name": "Secret Look",
            "description": "Private custom template owned by Tenant B",
            "caption_style": CaptionStyle().model_dump(),
            "motion_pattern": ["zoom_in"],
            "words_per_caption": 4,
            "tts_words_per_minute": 160,
            "tail_ms": 500,
            "transition": "fade",
        },
    )
    with pytest.raises(CustomPresetNotFoundError) as exc_cross_tpl:
        store.create_preset(tenant_a, name="Probe B Template", template_id="b-secret-look")
    assert exc_cross_tpl.value.status_code == 404

    store.delete_preset(tenant_a, p1.preset_id)
    assert store.list_presets(tenant_a) == []
    with pytest.raises(CustomPresetNotFoundError) as exc_gone:
        store.get_preset(tenant_a, p1.preset_id)
    assert exc_gone.value.status_code == 404


def test_single_job_and_batch_reuse_with_immutability(tmp_path: Path) -> None:
    store = CustomPresetStore(tmp_path / "batch_store")
    tenant_id = str(uuid.uuid4())

    preset = store.create_preset(
        tenant_id,
        name="Editorial Reuse Preset",
        template_id="cinematic",
        caption_style=CaptionStyle(
            font_size=74,
            text_color="#FFD166",
            stroke_color="#000000",
            stroke_width=5,
            box_color="#1D1E4EE0",
            y_ratio=0.74,
        ),
        caption_preset=CaptionPreset(style="pop", emoji=True),
        voice="af_heart",
        voice_speed=1.08,
        music="music-dark-meditations",
        transition="wipeleft",
    )
    preset_before = preset.model_dump(mode="json")

    overrides = {
        "topic": "How lithium-sulfur batteries work",
        "caption_style": {"font_size": 88},
        "voice_speed": 0.95,
    }
    overrides_snapshot = copy.deepcopy(overrides)

    single_spec = apply_preset_to_job_spec(preset, overrides)
    assert single_spec["preset_id"] == preset.preset_id
    assert single_spec["template_id"] == "cinematic"
    assert single_spec["topic"] == "How lithium-sulfur batteries work"
    # Nested caption_style override merges without wiping sibling preset fields!
    assert single_spec["caption_style"]["font_size"] == 88
    assert single_spec["caption_style"]["text_color"] == "#FFD166"
    assert single_spec["caption_style"]["box_color"] == "#1D1E4EE0"
    assert single_spec["voice"] == "af_heart"
    assert single_spec["voice_speed"] == pytest.approx(0.95)
    assert single_spec["transition"] == "wipeleft"
    assert single_spec["caption_preset"] == {"style": "pop", "emoji": True}
    assert preset.model_dump(mode="json") == preset_before
    assert overrides == overrides_snapshot

    # Mutating returned spec never mutates preset or subsequent calls.
    single_spec["caption_style"]["text_color"] = "#000000"
    fresh_spec = store.apply_preset(tenant_id, preset.preset_id)
    assert fresh_spec["caption_style"]["text_color"] == "#FFD166"

    batch_inputs = [
        {"topic": "Episode 1: Grid-scale storage", "script": "Scene one text."},
        {"topic": "Episode 2: Solid-state anodes", "voice": "bm_george", "transition": "dissolve"},
        {
            "topic": "Episode 3: Thermal runaway",
            "caption_style": {"text_color": "#00F5D4"},
            "caption_preset": {"style": "boxed", "emoji": False},
        },
    ]
    batch_inputs_copy = copy.deepcopy(batch_inputs)
    batch_specs = store.apply_preset_to_batch(tenant_id, preset.preset_id, batch_inputs)
    assert len(batch_specs) == 3

    assert batch_specs[0]["voice"] == "af_heart"
    assert batch_specs[0]["transition"] == "wipeleft"
    assert batch_specs[0]["caption_style"]["text_color"] == "#FFD166"

    assert batch_specs[1]["voice"] == "bm_george"
    assert batch_specs[1]["transition"] == "dissolve"
    assert batch_specs[1]["caption_style"]["text_color"] == "#FFD166"

    assert batch_specs[2]["voice"] == "af_heart"
    assert batch_specs[2]["caption_style"]["text_color"] == "#00F5D4"
    assert batch_specs[2]["caption_style"]["box_color"] == "#1D1E4EE0"
    assert batch_specs[2]["caption_preset"] == {"style": "boxed", "emoji": False}
    assert batch_inputs == batch_inputs_copy

    with pytest.raises(PresetValidationError) as exc_empty:
        apply_preset_to_batch_specs(preset, [])
    assert exc_empty.value.status_code == 422


def test_custom_template_catalog_and_deterministic_preview_frames(tmp_path: Path) -> None:
    store = CustomPresetStore(tmp_path / "catalog_store")
    tenant_a = str(uuid.uuid4())
    tenant_b = str(uuid.uuid4())

    # Built-in ID collision must be rejected with PresetValidationError (422).
    for builtin_id in ("bold", "karaoke", "cinematic"):
        with pytest.raises(PresetValidationError) as exc_col:
            store.create_custom_template(
                tenant_a,
                {
                    "id": builtin_id,
                    "name": "Shadow Attempt",
                    "description": "Attempts to shadow built-in template",
                    "caption_style": CaptionStyle().model_dump(),
                    "motion_pattern": ["zoom_in"],
                    "words_per_caption": 4,
                    "tts_words_per_minute": 160,
                    "tail_ms": 500,
                },
            )
        assert exc_col.value.status_code == 422

    solaris = Template(
        id="solaris-editorial",
        name="Solaris Editorial",
        description="Gold captions on deep indigo pill with brisk wipeleft cuts.",
        caption_style=CaptionStyle(
            font_size=76,
            text_color="#FFD166",
            stroke_color="#0B0C1E",
            stroke_width=5,
            box_color="#1D1E4EE0",
            y_ratio=0.72,
        ),
        motion_pattern=["zoom_in", "zoom_out"],
        words_per_caption=4,
        tts_words_per_minute=165,
        tail_ms=500,
        effects=EffectsSpec(
            overlays=[OverlayLayer(choices=["overlay-16mm-film-grain"], opacity=0.2)],
            music=["music-dark-meditations"],
            music_gain_db=-19.0,
            duck=True,
        ),
        transition="wipeleft",
        voice="af_heart",
    )
    entry_a = store.create_custom_template(tenant_a, solaris)
    assert entry_a.origin == "tenant"
    assert entry_a.tenant_id == tenant_a
    assert entry_a.preview_dimensions == (540, 960)
    preview_a = Path(entry_a.preview_frame_path)
    assert preview_a.is_file()

    store.create_custom_template(
        tenant_b,
        Template(
            id="emerald-brief",
            name="Emerald Brief",
            description="Tenant B private news template.",
            caption_style=CaptionStyle(text_color="#2EE6B8", box_color="#07221BE0"),
            motion_pattern=["none"],
            words_per_caption=5,
            tts_words_per_minute=155,
            tail_ms=600,
            transition="slideup",
        ),
    )

    cat_a = store.list_template_catalog(tenant_a)
    cat_b = store.list_template_catalog(tenant_b)

    ids_a = {e.id for e in cat_a}
    ids_b = {e.id for e in cat_b}
    assert set(TEMPLATES.keys()).issubset(ids_a)
    assert "solaris-editorial" in ids_a
    assert "emerald-brief" not in ids_a

    assert set(TEMPLATES.keys()).issubset(ids_b)
    assert "emerald-brief" in ids_b
    assert "solaris-editorial" not in ids_b

    # Every catalog entry has a real PIL-decoded PNG matching preview_sha256, exact dimensions, and rich variance.
    import hashlib

    for entry in cat_a:
        p = Path(entry.preview_frame_path)
        assert p.is_file() and p.stat().st_size > 1000
        assert hashlib.sha256(p.read_bytes()).hexdigest() == entry.preview_sha256
        with Image.open(p) as im:
            assert im.format == "PNG"
            assert im.size == entry.preview_dimensions == (540, 960)
            rgb = im.convert("RGB")
            stat = ImageStat.Stat(rgb)
            assert max(stat.stddev) > 18.0

    # Deterministic render_template_preview_frame check.
    det_1, sha_1 = render_template_preview_frame(solaris, tmp_path / "det_1.png", width=540, height=960)
    det_2, sha_2 = render_template_preview_frame(solaris, tmp_path / "det_2.png", width=540, height=960)
    assert sha_1 == sha_2
    assert det_1.read_bytes() == det_2.read_bytes()

    # Update custom template regenerates preview frame & updates metadata.
    updated_a = store.update_custom_template(
        tenant_a,
        "solaris-editorial",
        {
            "name": "Solaris Editorial Pro",
            "caption_style": {"text_color": "#00F5D4", "box_color": "#101836E8"},
        },
    )
    assert updated_a.template.name == "Solaris Editorial Pro"
    assert updated_a.template.caption_style.text_color == "#00F5D4"
    assert updated_a.preview_sha256 != entry_a.preview_sha256

    # Delete custom template removes it from Tenant A's catalog and raises 404 thereafter.
    store.delete_custom_template(tenant_a, "solaris-editorial")
    assert "solaris-editorial" not in {e.id for e in store.list_template_catalog(tenant_a)}
    with pytest.raises(CustomPresetNotFoundError) as exc_del:
        store.get_catalog_template(tenant_a, "solaris-editorial")
    assert exc_del.value.status_code == 404


def test_tenant_isolation_404_traversal_symlink_and_tamper_guards(tmp_path: Path) -> None:
    storage_root = tmp_path / "isolated_store"
    store = CustomPresetStore(storage_root)
    tenant_a = str(uuid.uuid4())
    tenant_b = str(uuid.uuid4())

    tpl_a = store.create_custom_template(
        tenant_a,
        {
            "id": "aurora-pulse",
            "name": "Aurora Pulse",
            "description": "Tenant A custom look",
            "caption_style": CaptionStyle(text_color="#9BE7FF").model_dump(),
            "motion_pattern": ["zoom_in"],
            "words_per_caption": 3,
            "tts_words_per_minute": 170,
            "tail_ms": 450,
            "transition": "smoothleft",
        },
    )
    preset_a = store.create_preset(
        tenant_a,
        name="Aurora Preset",
        template_id="aurora-pulse",
        voice="af_sky",
        voice_speed=1.05,
    )

    # Cross-tenant preset & template operations all raise CustomPresetNotFoundError (404, NEVER 403).
    for fn in (
        lambda: store.get_preset(tenant_b, preset_a.preset_id),
        lambda: store.delete_preset(tenant_b, preset_a.preset_id),
        lambda: store.apply_preset(tenant_b, preset_a.preset_id),
        lambda: store.apply_preset_to_batch(tenant_b, preset_a.preset_id, [{"topic": "x"}]),
        lambda: store.get_catalog_template(tenant_b, "aurora-pulse"),
        lambda: store.get_template_preview_frame(tenant_b, "aurora-pulse"),
        lambda: store.update_custom_template(tenant_b, "aurora-pulse", {"name": "Hijack"}),
        lambda: store.delete_custom_template(tenant_b, "aurora-pulse"),
    ):
        with pytest.raises(CustomPresetNotFoundError) as exc_iso:
            fn()
        assert exc_iso.value.status_code == 404

    # Path traversal & null-byte probes raise 404.
    for bad_id in ("../escape", "../../etc/passwd", "bad/slash", "bad\\slash", "nul\x00id"):
        with pytest.raises(CustomPresetNotFoundError) as exc_trav:
            store.get_preset(tenant_a, bad_id)
        assert exc_trav.value.status_code == 404
        with pytest.raises(CustomPresetNotFoundError) as exc_trav_t:
            store.get_catalog_template(tenant_a, bad_id)
        assert exc_trav_t.value.status_code == 404

    # Cross-tenant save_preset_from_job raises 404!
    job_b_dir = storage_root / "tenants" / tenant_b / "jobs" / "job-b-001"
    job_b_dir.mkdir(parents=True)
    (job_b_dir / "job.json").write_text(
        json.dumps(
            {
                "job_id": "job-b-001",
                "tenant_id": tenant_b,
                "template_id": "bold",
                "voice": "af_sky",
                "voice_speed": 1.0,
            }
        )
    )
    with pytest.raises(CustomPresetNotFoundError) as exc_job_iso:
        store.save_preset_from_job(tenant_a, job_dir=job_b_dir, name="Steal Job B")
    assert exc_job_iso.value.status_code == 404

    # Symlink escape on preview PNG raises 404.
    outside_png = tmp_path / "outside.png"
    Image.new("RGB", (540, 960), (10, 20, 30)).save(outside_png, format="PNG")
    preview_disk = Path(tpl_a.preview_frame_path)
    orig_preview_bytes = preview_disk.read_bytes()
    preview_disk.unlink()
    os.symlink(outside_png, preview_disk)
    with pytest.raises(CustomPresetNotFoundError) as exc_sym:
        store.get_template_preview_frame(tenant_a, "aurora-pulse")
    assert exc_sym.value.status_code == 404

    # Restore non-symlink file with tampered bytes -> SHA-256 mismatch raises 404.
    preview_disk.unlink()
    preview_disk.write_bytes(outside_png.read_bytes())
    with pytest.raises(CustomPresetNotFoundError) as exc_tamper_png:
        store.get_template_preview_frame(tenant_a, "aurora-pulse")
    assert exc_tamper_png.value.status_code == 404
    preview_disk.write_bytes(orig_preview_bytes)

    # SHA-256 tamper on stored preset JSON raises 404.
    preset_json_path = storage_root / "tenants" / tenant_a / "presets" / f"{preset_a.preset_id}.json"
    orig_preset_json = preset_json_path.read_text()
    tampered_obj = json.loads(orig_preset_json)
    tampered_obj["voice_speed"] = 1.25
    preset_json_path.write_text(json.dumps(tampered_obj))
    with pytest.raises(CustomPresetNotFoundError) as exc_tamper_preset:
        store.get_preset(tenant_a, preset_a.preset_id)
    assert exc_tamper_preset.value.status_code == 404
    preset_json_path.write_text(orig_preset_json)


def test_end_to_end_render_from_custom_preset_and_save_preset_from_job_roundtrip(tmp_path: Path) -> None:
    storage_root = tmp_path / "e2e_store"
    store = CustomPresetStore(storage_root)
    tenant_a = str(uuid.uuid4())
    tenant_b = str(uuid.uuid4())

    solaris = Template(
        id="solaris-editorial",
        name="Solaris Editorial",
        description="Gold editorial captions over deep indigo pill with wipeleft transition.",
        caption_style=CaptionStyle(
            font_size=76,
            text_color="#FFD166",
            stroke_color="#000000",
            stroke_width=4,
            box_color="#1D1E4EE0",
            y_ratio=0.72,
        ),
        motion_pattern=["zoom_in", "zoom_out"],
        words_per_caption=4,
        tts_words_per_minute=165,
        tail_ms=500,
        transition="wipeleft",
        voice="af_heart",
    )
    store.create_custom_template(tenant_a, solaris)

    preset = store.create_preset(
        tenant_a,
        name="Solaris Flagship Preset",
        description="2-scene Solaris Editorial preset with ducked music bed",
        template_id="solaris-editorial",
        voice="af_heart",
        voice_speed=1.05,
        music=MusicFx(asset_id="preset-bed", offset_ms=0, gain_db=-18.0, duck=True),
        transition="wipeleft",
    )

    music_wav = _make_tone_wav(tmp_path / "bed.wav", duration_s=7.0, freq_hz=196.0)
    job_dir = storage_root / "tenants" / tenant_a / "jobs" / "job-solaris-001"

    scenes = [
        PresetSceneInput(
            narration_text="SOLARIS EDITORIAL SCENE ONE",
            duration_ms=3000,
            backdrop_color="#9E1B32",
            accent_color="#FFD166",
            headline="SCENE ONE",
        ),
        PresetSceneInput(
            narration_text="GOLD INDIGO PRESET REUSE",
            duration_ms=3000,
            backdrop_color="#0F4C81",
            accent_color="#FFD166",
            headline="SCENE TWO",
        ),
    ]

    result = render_job_from_preset(
        store,
        tenant_id=tenant_a,
        preset_id=preset.preset_id,
        scenes=scenes,
        job_dir=job_dir,
        music_wav_path=music_wav,
        width=1080,
        height=1920,
        fps=30,
        timeout_s=300,
    )
    assert isinstance(result, PresetRenderResult)
    assert result.output_path.is_file()
    assert result.timeline_path.is_file()
    assert result.verify_path.is_file()

    verified = verify_output(result.output_path, result.timeline, tolerance_ms=150)
    assert verified["width"] == 1080
    assert verified["height"] == 1920
    assert verified["video_codec"] == "h264"
    assert verified["audio_codec"] == "aac"
    assert abs(verified["duration_ms"] - 6000) <= 150

    # Verify Scene 1 (Crimson), wipeleft midpoint (t=3.0s), and Scene 2 Gold-on-Indigo captions.
    f_s1 = _extract_frame(result.output_path, 1.2, tmp_path / "f_s1.png")
    r1, g1, b1 = f_s1.getpixel((540, 500))
    assert r1 > 110 and b1 < 90

    f_mid = _extract_frame(result.output_path, 3.0, tmp_path / "f_mid.png")
    left_px = f_mid.getpixel((200, 500))
    right_px = f_mid.getpixel((880, 500))
    assert abs(left_px[0] - right_px[0]) > 40 or abs(left_px[2] - right_px[2]) > 40

    f_s2 = _extract_frame(result.output_path, 4.5, tmp_path / "f_s2.png")
    r2, g2, b2 = f_s2.getpixel((540, 500))
    assert b2 > 90 and r2 < 60

    gold_hits = 0
    for y in range(1310, 1455, 2):
        for x in range(150, 930, 2):
            rp, gp, bp = f_s2.getpixel((x, y))
            if rp > 200 and gp > 165 and bp < 135:
                gold_hits += 1
    assert gold_hits >= 35

    # Round-trip save_preset_from_job from the finished job directory!
    saved_from_job = store.save_preset_from_job(
        tenant_a,
        job_dir=job_dir,
        name="Cloned From Solaris Job",
        description="Extracted directly from rendered timeline and job metadata",
    )
    assert saved_from_job.source_job_id == "job-solaris-001"
    assert saved_from_job.template_id == "solaris-editorial"
    assert saved_from_job.caption_style.text_color == "#FFD166"
    assert saved_from_job.caption_style.box_color == "#1D1E4EE0"
    assert saved_from_job.transition == "wipeleft"
    assert saved_from_job.voice == "af_heart"
    assert saved_from_job.voice_speed == pytest.approx(1.05)
    assert isinstance(saved_from_job.music, MusicFx)
    assert saved_from_job.music.duck is True

    # Cross-tenant render_job_from_preset raises 404.
    with pytest.raises(CustomPresetNotFoundError) as exc_cross_render:
        render_job_from_preset(
            store,
            tenant_id=tenant_b,
            preset_id=preset.preset_id,
            scenes=scenes,
            job_dir=tmp_path / "hijack_job",
        )
    assert exc_cross_render.value.status_code == 404
