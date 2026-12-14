"""Integration tests: clip-sourcing, style-from-url, and channel-studio feed the ONE canonical Storyboard model."""

from __future__ import annotations

import uuid

from video_studio.channel_studio import episode_to_storyboard
from video_studio.clip_sourcing import build_storyboard_draft_from_clips, clip_draft_to_storyboard
from video_studio.clip_sourcing_guardrails import (
    GuardrailPolicy,
    SourcedClipInfo,
    validate_storyboard_clip_guardrails,
)
from video_studio.storyboard import Storyboard, validate_storyboard_payload
from video_studio.style_from_url import StoryboardSlot, skeleton_to_storyboard


def test_clip_sourcing_draft_converts_to_canonical_storyboard_and_passes_both_validators():
    clip_id = str(uuid.uuid4())
    media_id = str(uuid.uuid4())
    clip = SourcedClipInfo(
        clip_id=clip_id,
        media_id=media_id,
        upload_id=None,
        source_url="https://www.youtube.com/watch?v=abc123",
        domain="youtube.com",
        platform="youtube",
        channel_owner="Ocean Lab",
        title="Deep Sea Thermal Vents",
        license_detected="standard",
        use_mode="fair_use_excerpt",
        attribution_text="Credit: Ocean Lab (youtube)",
        duration_ms=5000,
        source_duration_ms=120_000,
        is_music_only=False,
        has_real_person=False,
        taken_down=False,
        sha256="a" * 64,
    )
    policy = GuardrailPolicy()
    draft = build_storyboard_draft_from_clips(
        topic="Deep Sea Vents Explained",
        brief="Transformative scientific commentary on deep-sea hydrothermal vents.",
        clips=[clip],
        policy=policy,
    )
    sb = clip_draft_to_storyboard(draft)
    assert isinstance(sb, Storyboard)
    assert any(str(sc.visual.asset_ref.sourced_clip_id) == clip_id for sc in sb.scenes)

    _, sb_check = validate_storyboard_payload(sb.model_dump(mode="json"))
    assert sb_check.valid, sb_check.errors

    guardrail_check = validate_storyboard_clip_guardrails(
        sb,
        policy=policy,
        clips_by_id={clip_id: clip},
    )
    assert guardrail_check.valid, guardrail_check.errors


def test_style_from_url_skeleton_converts_to_canonical_storyboard():
    slots = [
        StoryboardSlot(
            index=0,
            role="hook",
            label="Bold visual hook",
            start_s=0.0,
            duration_s=3.0,
            target_shots=2,
            motion="zoom_in",
            overlay_types=["banner"],
            audio_cues=["whoosh"],
            caption_guidance="Large centered bold captions",
            notes="Open with a surprising fact.",
        ),
        StoryboardSlot(
            index=1,
            role="section",
            label="Main explanation",
            start_s=3.0,
            duration_s=5.0,
            target_shots=3,
            motion="pan_left",
            overlay_types=["callout"],
            audio_cues=[],
            caption_guidance="Word-by-word highlight",
            notes="Explain the mechanism clearly.",
        ),
    ]
    sb = skeleton_to_storyboard("Ref Style Template", slots)
    assert isinstance(sb, Storyboard)
    assert sb.target_duration_ms == 8000
    assert len(sb.scenes) == 2
    _, res = validate_storyboard_payload(sb.model_dump(mode="json"))
    assert res.valid, res.errors


def test_channel_studio_episode_converts_to_canonical_storyboard():
    ep = {
        "title": "Why Axolotls Regrow Limbs",
        "topic": "axolotl regeneration",
        "brain_snapshot": {"aspect": "9:16", "narrator_voice": "af_bella"},
        "scenes": [
            {
                "beat": "hook",
                "duration_ms": 4000,
                "narration": "This smiling amphibian can regrow an entire limb in weeks.",
                "visual_prompt": "Glowing axolotl in dark slate aquatic studio frame",
            },
            {
                "beat": "payoff",
                "duration_ms": 6000,
                "narration": "Blastema cells rewind their clock to rebuild bone, muscle, and nerves.",
                "visual_prompt": "Editorial scientific diagram of cellular regeneration",
            },
        ],
    }
    sb = episode_to_storyboard(ep)
    assert isinstance(sb, Storyboard)
    assert sb.canvas == (1080, 1920)
    assert sb.target_duration_ms == 10_000
    assert len(sb.scenes) == 2
    _, res = validate_storyboard_payload(sb.model_dump(mode="json"))
    assert res.valid, res.errors


def test_agentic_director_scenes_convert_to_canonical_storyboard():
    from video_studio.agentic_director import StoryboardScene, director_scenes_to_storyboard

    scenes = [
        StoryboardScene(
            scene_id="S01",
            beat_id="B01",
            act_index=1,
            act_mood="curious",
            kind="code_graphics",
            title="The 435 Seat Freeze",
            narration_text="In 1929 Congress capped the House of Representatives at 435 seats.",
            target_duration_s=4.5,
            visual_prompt="Animated chart showing House seat count flatlining at 435",
        ),
        StoryboardScene(
            scene_id="S02",
            beat_id="B02",
            act_index=2,
            act_mood="analytical",
            kind="ai_illustration",
            title="Population Surge",
            narration_text="Since then the U.S. population nearly tripled while seats stood still.",
            target_duration_s=5.5,
            ai_generated=True,
            ai_badge_text="ILLUSTRATION · AI-GENERATED",
            visual_prompt="Editorial engraving of crowded capitol chamber",
        ),
    ]
    sb = director_scenes_to_storyboard(scenes, title="Why 435 Seats", format="16:9", narrator="Charon")
    assert isinstance(sb, Storyboard)
    assert sb.canvas == (1920, 1080)
    assert sb.target_duration_ms == 10_000
    assert len(sb.scenes) == 2
    assert sb.provenance.source == "agentic_director"
    _, res = validate_storyboard_payload(sb.model_dump(mode="json"))
    assert res.valid, res.errors
