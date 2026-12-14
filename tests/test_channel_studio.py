"""Unit and end-to-end tests for Channel Studio (faceless channel factory).

Covers:
- End-to-end fixture episode rendered through a Channel with a deliberately drifting scene that gets
  automatically regenerated (asserts regeneration happened, budget ledger recorded it, self-review ran,
  final scenes pass the drift threshold, and a real playable 9:16 MP4 with audio & captions is verified).
- Thumbnail phone-size legibility scorer at 168x94 and 320x180 (positive and negative cases).
- Region-targeted mask/inpaint edit proving pixels outside the mask stay untouched (`outside_mask_max_diff == 0`).
- Channel art generation (800x800 profile picture + 2560x1440 banner).
- Multi-channel independence & batch inheritance of Channel Brain.
"""

from __future__ import annotations

import io
import uuid
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from video_studio import channel_studio as cs
from video_studio.db import create_tenant, session_scope


def _solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    img = Image.new("RGB", (width, height), rgb)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _high_contrast_thumb_png() -> bytes:
    return cs.render_stylized_frame(
        width=1280,
        height=720,
        palette=["#0b253a", "#144966", "#ff8fab", "#ffd166", "#ffffff"],
        badge_text="IT GREW!",
        seed_key="test-high-contrast-thumb",
        variant=1,
        highlight_subject=True,
    )


def _low_contrast_flat_thumb_png() -> bytes:
    img = Image.new("RGB", (1280, 720), (124, 126, 128))
    draw = ImageDraw.Draw(img)
    draw.rectangle([(480, 280), (800, 440)], fill=(130, 132, 134))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ---------- Pure unit tests (no DB required) ----------


def test_thumbnail_legibility_scorer_passes_high_contrast_and_fails_flat_wordy():
    good = cs.score_thumbnail_legibility(
        _high_contrast_thumb_png(),
        text_overlay="IT GREW!",
        text_height_ratio=0.16,
        min_score=60.0,
    )
    assert good["passed"] is True
    assert good["overall_score"] >= 60.0
    assert good["at_168x94"]["width"] == 168
    assert good["at_168x94"]["height"] == 94
    assert good["at_320x180"]["width"] == 320
    assert good["at_320x180"]["height"] == 180
    assert good["contrast_score"] >= 55.0
    assert good["issues"] == []

    bad = cs.score_thumbnail_legibility(
        _low_contrast_flat_thumb_png(),
        text_overlay="This is way too many tiny words to ever read on a mobile phone screen",
        text_height_ratio=0.05,
        min_score=60.0,
    )
    assert bad["passed"] is False
    assert bad["overall_score"] < 60.0
    assert "low_contrast_at_phone_size" in bad["issues"]
    assert "text_too_small_or_wordy_at_168x94" in bad["issues"]
    assert "subject_too_small_or_low_separation" in bad["issues"]


def test_region_targeted_edit_only_modifies_masked_pixels():
    thumb = _high_contrast_thumb_png()
    edited_bytes, meta = cs.apply_region_edit(
        thumb,
        region="bottom_right",
        instruction="brighten only the glowing leg",
        operation="brighten",
        strength=1.65,
    )
    assert meta["outside_untouched"] is True
    assert meta["outside_mask_max_diff"] == 0
    assert meta["inside_mask_max_diff"] > 0
    assert meta["provider"] == "local_mask"

    # Also verify custom inpaint provider callback preserves outside pixels strictly
    def fake_inpaint(src: bytes, mask: bytes, prompt: str) -> bytes:
        assert "glowing" in prompt
        assert len(mask) > 0
        return _solid_png(1280, 720, (255, 220, 80))

    inpainted_bytes, imeta = cs.apply_region_edit(
        thumb,
        region={"x": 0.6, "y": 0.55, "width": 0.25, "height": 0.30},
        instruction="make the glowing leg shine brighter",
        operation="inpaint",
        inpaint_fn=fake_inpaint,
    )
    assert imeta["provider"] == "inpaint_provider"
    assert imeta["outside_untouched"] is True
    assert imeta["outside_mask_max_diff"] == 0
    assert imeta["inside_mask_max_diff"] > 0
    assert len(inpainted_bytes) > 0


def test_wizard_research_style_frame_and_voice_samples(tmp_path: Path):
    tid = uuid.uuid4()
    research = cs.research_niches(["animal facts", "stoic philosophy", "science what ifs"])
    assert research["recommended_niche"] in {"animal facts", "stoic philosophy", "science what ifs"}
    assert len(research["candidates"]) == 3
    for c in research["candidates"]:
        assert c["outlier_multiplier"] > 1.0
        assert c["search_volume_estimate"] > 0
        assert len(c["episode_ideas"]) >= 3

    frame = cs.create_wizard_style_frame(
        tmp_path,
        tid,
        niche="animal facts",
        look_prompt="stylized 3D animated axolotl on smooth stone with warm underwater light",
        aspect="vertical",
    )
    assert frame["width"] == 1080
    assert frame["height"] == 1920
    assert len(frame["sha256"]) == 64
    assert frame["style_bible"]["look"]

    voice_res = cs.create_wizard_voice_samples(tmp_path, tid, niche="animal facts", styles=["calm", "playful"])
    assert len(voice_res["samples"]) == 2
    assert {s["style"] for s in voice_res["samples"]} == {"calm", "playful"}
    for sample in voice_res["samples"]:
        assert sample["duration_ms"] >= 2000
        p = cs.load_staging_file(tmp_path, tid, f"voice_{sample['sample_id']}.wav")
        assert p.is_file() and p.stat().st_size > 1000


# ---------- DB + real FFmpeg E2E tests ----------


@pytest.mark.db
def test_e2e_episode_regenerates_drifting_scene_and_renders_verified_mp4(database, data_dir: Path):
    with session_scope() as db:
        tenant, _ = create_tenant(db, f"cs-e2e-{uuid.uuid4().hex[:8]}", plan="pro")
        tid = tenant.id
        channel = cs.create_channel(
            db,
            data_dir,
            tid,
            slug=f"animal-facts-{uuid.uuid4().hex[:6]}",
            name="Animal Facts",
            niche="animal facts",
            audience="Curious viewers of all ages",
            look_prompt="stylized 3D family animated axolotl on smooth stone with warm underwater light",
            narrator_voice="af_bella",
            narrator_voice_style="playful",
            episode_length_s=12,
            aspect="vertical",
            drift_threshold=0.72,
            max_scene_retries=2,
            max_usd_per_episode=1.00,
        )
        palette = cs._palette_from_style_bible(channel.style_bible, channel.niche, channel.look_prompt)

        calls: list[tuple[int, int]] = []

        def drifting_scene_generator(beat: dict, scene_idx: int, attempt: int) -> cs.GeneratedScene:
            calls.append((scene_idx, attempt))
            # Deliberately inject a wildly drifting scene on Scene 2, attempt 1 (flat neon magenta/white)
            if scene_idx == 2 and attempt == 1:
                return cs.GeneratedScene(
                    image_bytes=_solid_png(1080, 1920, (255, 240, 245)),
                    provider="mock-drifting-gen",
                    cost_usd=0.03,
                )
            # All other attempts match the channel's exact style frame palette & framing
            png = cs.render_stylized_frame(
                width=1080,
                height=1920,
                palette=palette,
                title=beat["beat_label"],
                subtitle="The Axolotl",
                seed_key=f"axolotl:{scene_idx}:{attempt}",
                variant=scene_idx,
                highlight_subject=(attempt > 1),
            )
            return cs.GeneratedScene(
                image_bytes=png,
                provider="mock-matched-gen",
                cost_usd=0.03,
            )

        ep = cs.produce_episode(
            db,
            data_dir,
            tid,
            channel.id,
            topic="The axolotl can regrow its own legs and heart",
            duration_s=10,
            render_mp4=True,
            scene_generator=drifting_scene_generator,
        )

        # 1. Agent wrote its 9-stage task list and paused at human approval gate
        assert len(ep.task_list) == 9
        assert ep.approval_status == "pending"
        assert ep.publish_authorized is False
        assert ep.status == "awaiting_approval"

        # 2. Five-beat script template inherited from Channel Brain
        assert ep.script["template_beats"] == ["strange_hook", "the_fact", "how_it_works", "twist", "final_fact"]
        assert ep.brain_snapshot["style_frame_sha256"] == channel.style_frame_sha256
        assert ep.brain_snapshot["narrator_voice"] == "af_bella"

        # 3. Deliberately drifting scene (index 2) FAILED attempt 1 and WAS AUTOMATICALLY REGENERATED
        scene2 = ep.scenes[2]
        assert scene2["regenerated"] is True
        assert scene2["attempts"] >= 2
        assert scene2["attempt_history"][0]["passed"] is False
        assert scene2["qa"]["passed"] is True
        assert ep.qa_report["regenerated_scene_count"] >= 1
        assert ep.qa_report["all_scenes_passed"] is True
        assert ep.qa_report["min_final_similarity"] >= 0.72
        assert (2, 1) in calls and (2, 2) in calls

        # 4. Budget ledger recorded initial scenes + regeneration within episode cap
        assert ep.budget_ledger["spent_usd"] > 0
        assert ep.budget_ledger["spent_usd"] <= ep.budget_ledger["max_usd_per_episode"]
        assert any(e["kind"] == "drift_regeneration" and e["scene_index"] == 2 for e in ep.budget_ledger["entries"])

        # 5. Self-review pass inspected all 5 scenes
        assert ep.self_review["reviewed_scenes"] == 5

        # 6. Playable 9:16 MP4 with audio & captions was produced and verified
        assert ep.output_mp4_path is not None
        mp4 = Path(ep.output_mp4_path)
        assert mp4.is_file() and mp4.stat().st_size > 10_000
        assert ep.render_verify["width"] == 1080
        assert ep.render_verify["height"] == 1920
        assert ep.render_verify["fps"] == 30
        assert ep.render_verify["duration_ms"] >= 2000
        srt = cs.resolve_episode_file(data_dir, tid, ep.id, "captions.srt")
        vtt = cs.resolve_episode_file(data_dir, tid, ep.id, "captions.vtt")
        assert "axolotl" in srt.read_text(encoding="utf-8").lower()
        assert vtt.read_text(encoding="utf-8").startswith("WEBVTT")

        # 7. Human approval flips publish_authorized to True
        approved = cs.decide_episode_approval(db, tid, ep.id, decision="approve", notes="Looks consistent!")
        assert approved.publish_authorized is True
        assert approved.approval_status == "approved"


@pytest.mark.db
def test_multiple_channels_art_and_batch_inherit_channel_brain(database, data_dir: Path):
    with session_scope() as db:
        tenant, _ = create_tenant(db, f"cs-multi-{uuid.uuid4().hex[:8]}", plan="pro")
        tid = tenant.id

        ch_animals = cs.create_channel(
            db,
            data_dir,
            tid,
            slug=f"animals-{uuid.uuid4().hex[:6]}",
            name="Animal Facts",
            niche="animal facts",
            look_prompt="stylized 3D animated underwater world",
            narrator_voice="af_bella",
            narrator_voice_style="playful",
        )
        ch_stoic = cs.create_channel(
            db,
            data_dir,
            tid,
            slug=f"stoic-{uuid.uuid4().hex[:6]}",
            name="Stoic Philosophy",
            niche="stoic philosophy",
            look_prompt="ancient marble statues with dramatic moonlight",
            narrator_voice="am_adam",
            narrator_voice_style="calm",
        )
        assert ch_animals.style_frame_sha256 != ch_stoic.style_frame_sha256
        assert ch_animals.style_bible["palette"] != ch_stoic.style_bible["palette"]

        # Channel art: 800x800 pfp + 2560x1440 banner
        art = cs.generate_channel_art(
            db, data_dir, tid, ch_animals.id, cast_labels=["Axolotl", "Tardigrade", "Shrimp", "Frog"]
        )
        assert art["profile"]["width"] == 800 and art["profile"]["height"] == 800
        assert art["banner"]["width"] == 2560 and art["banner"]["height"] == 1440
        with Image.open(ch_animals.art_profile_path) as pfp:
            assert pfp.size == (800, 800)
        with Image.open(ch_animals.art_banner_path) as ban:
            assert ban.size == (2560, 1440)

        # Batch of 3 topics inherits ch_animals brain
        batch, eps = cs.create_batch(
            db,
            data_dir,
            tid,
            ch_animals.id,
            topics=["Tardigrade survives space", "Mantis shrimp 50mph punch", "Wood frog freezes solid"],
            render_mp4=False,
        )
        assert len(eps) == 3
        assert len(batch.episode_ids) == 3
        for e in eps:
            assert e.brain_snapshot["channel_id"] == str(ch_animals.id)
            assert e.brain_snapshot["style_frame_sha256"] == ch_animals.style_frame_sha256
            assert e.brain_snapshot["narrator_voice"] == "af_bella"
