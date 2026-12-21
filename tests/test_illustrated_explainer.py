"""Unit and integration tests for VS-15-002 illustrated-explainer template, beat planner,
cue words, plan checks, character lock & calibrated vision check, contact sheet, per-shot
cache/resume, non-destructive voice chapter cards, and real 1920x1080 H.264 ffprobed render.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from PIL import Image

from video_studio.align import Word
from video_studio.illustrate.build import compose_scene
from video_studio.illustrate.character import (
    CharacterSheet,
    OfflineSameCharacterScorer,
    StrokeWidth,
    check_fragment,
    default_sheet,
)
from video_studio.illustrate.explainer import (
    SHOT_KINDS,
    ChapterInput,
    CharacterConsistencyError,
    CueEvent,
    HistogramCharacterScorer,
    calibrate_character_threshold,
    derive_pace_targets,
    plan_beats,
    resolve_cues,
    validate_plan,
    verify_character_consistency,
)
from video_studio.illustrate.pipeline import (
    ffprobe_verify,
    render_episode,
    shot_cache_key,
    synthesize_tone_wav,
    wav_duration_ms,
)
from video_studio.illustrate.scenes import (
    build_beat_svg_fragment,
    render_beat_image,
    render_character_reference,
    render_contact_sheet,
)
from video_studio.illustrate.style_profile import (
    DEFAULT_STYLE_PROFILE,
    StyleProfile,
    default_style_profile,
    get_style_profile,
    list_style_profiles,
)
from video_studio.intel.profile import ReferenceProfile, ShotLengthDistribution


def _sample_profile(
    *,
    median_s: float = 3.13,
    p10_s: float = 1.6,
    p90_s: float = 6.2,
    wpm: float | None = 186.33,
    cuts_per_min: float = 14.55,
    fps: float = 24.0,
) -> ReferenceProfile:
    """ReferenceProfile shaped like the measured VS-15-001 Psycuro 1ps0SOVIX5M profile."""
    return ReferenceProfile(
        duration_s=804.0,
        width=1920,
        height=1080,
        fps=fps,
        word_count=2498 if wpm is not None else None,
        wpm=wpm,
        chapter_count=5,
        chapter_lengths_s=(120.0, 160.0, 180.0, 170.0, 174.0),
        cut_times_s=(3.1, 6.4, 9.5, 13.0),
        cuts_per_min=cuts_per_min,
        shot_lengths=ShotLengthDistribution(
            median=median_s,
            mean=round((median_s + p10_s + p90_s) / 3, 2),
            p10=p10_s,
            p90=p90_s,
            count=195,
        ),
    )


def _sample_chapters() -> list[ChapterInput]:
    return [
        ChapterInput(
            chapter_id="ch_origin",
            title="The 1970 Mirror Experiment",
            year_stamp="1970",
            lower_third="Gordon Gallup · Psychologist",
            sentences=(
                "In 1970 a researcher placed a mirror inside a quiet lab room.",
                "Over 80 percent of subjects noticed a red mark on their forehead!",
                "What does that tell us about self awareness?",
            ),
        ),
        ChapterInput(
            chapter_id="ch_map",
            title="Across Species and Studies",
            sentences=(
                "Scientists traveled across three continents to map how animals react.",
                "Compare instinct versus reflection in a side by side test.",
                "First, watch the study paper; second, track the chart growth over 40 years.",
            ),
        ),
        ChapterInput(
            chapter_id="ch_close",
            title="What Stays in Mind",
            sentences=(
                "Millions of people walk through cities without pausing to notice themselves.",
                "Remember this one snapshot the next time you pass a mirror.",
            ),
        ),
    ]


def test_style_profiles_are_fixed_reusable_and_topic_agnostic():
    styles = list_style_profiles()
    ids = {s["id"] for s in styles}
    assert {DEFAULT_STYLE_PROFILE, "warm-fieldnotes", "studio-pastel"} <= ids
    default = default_style_profile()
    assert default.canvas == (1920, 1080)
    assert set(default.camera_pattern) <= {"push_in", "pull_out", "parallax"}
    assert get_style_profile("warm-fieldnotes").id == "warm-fieldnotes"
    with pytest.raises(KeyError, match="unknown style profile"):
        get_style_profile("nonexistent-style")
    custom = StyleProfile(
        id="custom-topic",
        name="Custom Topic",
        description="Reusable custom profile for another topic.",
        background_palette=("#f4f1ea", "#a8dcc4", "#f4c19c"),
        accent_colors=("#7fa7e0", "#ffd95a", "#e0857a"),
    )
    assert custom.background_for(0) == "#f4f1ea"
    assert custom.floor_for("#f4f1ea") == custom.floor_color
    assert custom.floor_for("#a8dcc4") == custom.dark_floor_color


def test_beat_planner_follows_reference_profile_distribution():
    chapters = [
        ChapterInput(
            chapter_id="ch_pace",
            title="Pacing Study",
            sentences=tuple(
                f"Sentence number {i} explains how careful pacing keeps viewers curious." for i in range(1, 13)
            ),
        )
    ]
    fast_profile = _sample_profile(median_s=2.2, p10_s=1.5, p90_s=4.0, wpm=185.0, cuts_per_min=20.0)
    slow_profile = _sample_profile(median_s=8.0, p10_s=5.0, p90_s=11.0, wpm=140.0, cuts_per_min=5.0)

    fast_plan = plan_beats(chapters, fast_profile, title="Fast")
    slow_plan = plan_beats(chapters, slow_profile, title="Slow")

    # Fast reference profile produces strictly more beats (shorter median) than slow profile.
    assert len(fast_plan.beats) > len(slow_plan.beats)
    assert fast_plan.pace.target_wpm == 185.0
    assert slow_plan.pace.target_wpm == 140.0
    assert fast_plan.pace.rehook_interval_s == 60.0
    assert slow_plan.pace.rehook_interval_s == 90.0

    # Profile without captions uses fallback WPM and marks source explicitly.
    no_cap_profile = _sample_profile(wpm=None)
    pace = derive_pace_targets(no_cap_profile)
    assert pace.source == "reference_profile_no_captions"
    assert pace.target_wpm == 150.0


def test_pacing_rules_numbers_claims_closeups_and_rehooks():
    profile = _sample_profile(median_s=3.5, p10_s=1.8, p90_s=6.0, wpm=150.0, cuts_per_min=15.0)
    long_chapters = [
        ChapterInput(
            chapter_id="ch1",
            title="Hook and Numbers",
            sentences=(
                "In 1970 a groundbreaking study shocked everyone!",
                "Wait, why did that single result matter so much?",
                "Over 80 percent of participants changed their answer.",
                *tuple(
                    f"Extra narration beat {i} builds momentum with clear visual pacing across a full minute."
                    for i in range(25)
                ),
            ),
        )
    ]
    plan = plan_beats(long_chapters, profile, title="Long Pacing")
    report = validate_plan(plan, profile=profile)
    assert report.passed, report.errors
    # Every sentence covered exactly once
    assert report.covered_sentence_count == report.sentence_count == len(long_chapters[0].sentences)
    # Year stamp extracted on 1970 sentence
    assert any(b.year_stamp == "1970" for b in plan.beats)
    # Numeric sentence gets counter/chart or numeric cue
    assert any(b.counter_value is not None or any(c.kind == "counter_tick" for c in b.cues) for b in plan.beats)
    # Big claim followed by closeup
    assert any(b.shot_kind == "closeup" for b in plan.beats)
    # Re-hook beat fires on a >60s script
    assert any(b.rehook for b in plan.beats)
    # Camera pattern uses push_in / pull_out / parallax
    assert set(b.motion for b in plan.beats) <= {"push_in", "pull_out", "parallax"}


def test_cue_word_resolution_and_plan_checks():
    profile = _sample_profile(median_s=3.0, p10_s=1.5, p90_s=6.0, wpm=160.0)
    chapters = _sample_chapters()
    plan = plan_beats(chapters, profile, title="Mirror Test")

    # Build measured Word timings matching every word in the plan's spoken sentences.
    measured_words: list[Word] = []
    for beat in plan.beats:
        words = " ".join(beat.sentences).split()
        if not words:
            continue
        step = max(1, beat.duration_ms // len(words))
        for i, w in enumerate(words):
            s = beat.start_ms + i * step
            e = min(beat.start_ms + beat.duration_ms, s + step)
            measured_words.append(Word(text=w, start_ms=s, end_ms=max(s + 1, e)))

    resolved = resolve_cues(plan, measured_words)
    report = validate_plan(resolved, profile=profile, measured_words=measured_words)
    assert report.passed, report.errors
    assert report.cue_count > 0
    assert report.resolved_cue_count == report.cue_count
    for beat in resolved.beats:
        for cue in beat.cues:
            assert cue.at_ms is not None
            assert cue.at_frame is not None
            assert beat.start_ms <= cue.at_ms < beat.start_ms + beat.duration_ms

    # Negative 1: missing sentence fails plan check.
    bad_missing = plan.model_copy(update={"beats": plan.beats[:-1]})
    rep_missing = validate_plan(bad_missing)
    assert not rep_missing.passed
    assert any(e.code == "missing_sentences" for e in rep_missing.errors)

    # Negative 2: duplicate sentence fails plan check.
    dup_beat = plan.beats[0].model_copy(update={"beat_id": "b_dup", "start_ms": plan.total_duration_ms})
    bad_dup = plan.model_copy(update={"beats": (*plan.beats, dup_beat)})
    rep_dup = validate_plan(bad_dup)
    assert not rep_dup.passed
    assert any(e.code == "duplicate_sentences" for e in rep_dup.errors)

    # Negative 3: missing cue word fails plan check.
    bad_cue_beat = plan.beats[0].model_copy(update={"cues": (CueEvent(at="nonexistentword", kind="icon_pop"),)})
    bad_cue = plan.model_copy(update={"beats": (bad_cue_beat, *plan.beats[1:])})
    rep_cue = validate_plan(bad_cue)
    assert not rep_cue.passed
    assert any(e.code == "cue_word_not_found" for e in rep_cue.errors)

    # Negative 4: shot < 6 frames fails plan check.
    short_beat = plan.beats[0].model_copy(update={"frames": 4, "duration_ms": 150})
    bad_short = plan.model_copy(update={"beats": (short_beat, *plan.beats[1:])})
    rep_short = validate_plan(bad_short)
    assert not rep_short.passed
    assert any(e.code == "shot_below_min_frames" for e in rep_short.errors)

    # Warning: shot > max_shot_s or < min_shot_s flagged.
    long_beat = plan.beats[0].model_copy(update={"duration_ms": 15_000, "frames": 360})
    shifted_rest = []
    cur = 15_000
    for b in plan.beats[1:]:
        shifted_rest.append(b.model_copy(update={"start_ms": cur}))
        cur += b.duration_ms
    long_plan = plan.model_copy(update={"beats": (long_beat, *shifted_rest), "total_duration_ms": cur})
    rep_long = validate_plan(long_plan, max_shot_s=10.0)
    assert any(w.code == "shot_too_long_split" for w in rep_long.warnings)


def test_all_longform_shot_kinds_render_procedural_and_pass_svg_character_lock(tmp_path):
    style = default_style_profile()
    sheet = default_sheet()
    profile = _sample_profile()
    base_plan = plan_beats(_sample_chapters(), profile, style_profile=style, character_sheet=sheet)
    template_beat = base_plan.beats[0]

    for idx, kind in enumerate(SHOT_KINDS):
        beat = template_beat.model_copy(
            update={
                "beat_id": f"shot_{idx:02d}",
                "index": idx,
                "shot_kind": kind,
                "year_stamp": "1970" if idx % 2 == 0 else None,
                "lower_third": "Host · Explainer" if idx % 3 == 0 else None,
                "counter_value": "82%" if kind in {"counter", "chart"} else None,
                "list_items": ("Step one", "Step two", "Step three") if kind == "numbered_list" else (),
                "versus_left": "Instinct" if kind == "versus" else None,
                "versus_right": "Reflection" if kind == "versus" else None,
            }
        )
        # 1. Original procedural PNG at 1920x1080
        png_path = render_beat_image(beat, style, sheet, tmp_path / f"{kind}.png")
        with Image.open(png_path) as img:
            assert img.size == (1920, 1080)
            assert img.format == "PNG"

        # 2. Doodle SVG kit fragment passes both compose_scene and CharacterSheet lock
        frag = build_beat_svg_fragment(beat, style, sheet)
        svg = compose_scene(frag, canvas=(1920, 1080))
        assert "<svg " in svg
        assert check_fragment(frag, sheet).passed

        # 3. Every beat prompt reuses the episode character sheet reference
        assert sheet.character_id in beat.character_reference_id
        assert sheet.character_id in beat.image_prompt


def test_character_consistency_calibrated_vision_check_passes_and_fails_below_threshold(tmp_path):
    style = default_style_profile()
    sheet = CharacterSheet(
        character_id="professor_dot",
        display_name="Professor Dot",
        heads=("head-neutral", "head-curious", "head-happy"),
        bodies=("body-stand", "body-point", "body-present", "body-walk", "body-shrug", "body-think", "body-wave"),
        shirt_fills=("#e0857a", "#7fa7e0"),
        accent="#7fa7e0",
        stroke="#1d1d1d",
        stroke_width=StrokeWidth(min=6, max=8),
        glasses=True,
    )
    profile = _sample_profile()
    plan = plan_beats(_sample_chapters(), profile, style_profile=style, character_sheet=sheet)

    ref_png = render_character_reference(sheet, style, tmp_path / "ref.png")
    beat_imgs = {b.beat_id: render_beat_image(b, style, sheet, tmp_path / f"{b.beat_id}.png") for b in plan.beats[:3]}
    scorer = HistogramCharacterScorer()
    # Calibrate on reference frames
    threshold = calibrate_character_threshold([ref_png, next(iter(beat_imgs.values()))], scorer, margin=0.12)
    assert 0.35 <= threshold <= 0.99

    good = verify_character_consistency(ref_png, beat_imgs, scorer, threshold=threshold)
    assert good.passed
    assert not good.skipped
    assert len(good.scores) == 3

    # Corrupt one beat with an all-black off-character image -> fails below calibrated threshold
    corrupt_path = tmp_path / "corrupt.png"
    Image.new("RGB", (1920, 1080), (0, 0, 0)).save(corrupt_path, format="PNG")
    bad_imgs = {**beat_imgs, plan.beats[1].beat_id: corrupt_path}
    bad = verify_character_consistency(ref_png, bad_imgs, scorer, threshold=0.80)
    assert not bad.passed
    assert plan.beats[1].beat_id in bad.failed_beats

    # OfflineSameCharacterScorer explicitly skips vision scoring
    skipped = verify_character_consistency(ref_png, bad_imgs, OfflineSameCharacterScorer(), threshold=0.80)
    assert skipped.passed
    assert skipped.skipped


def test_real_1920x1080_render_ffprobe_chapters_cache_resume_and_untouched_voice(tmp_path):
    """End-to-end real FFmpeg 1920x1080 H.264 yuv420p render verified by ffprobe + cache resume."""
    profile = _sample_profile(median_s=1.5, p10_s=1.0, p90_s=3.0, wpm=170.0, fps=24.0)
    chapters = [
        ChapterInput(
            chapter_id="ch_one",
            title="Intro Card",
            year_stamp="1970",
            sentences=("In 1970 a mirror changed biology.",),
        ),
        ChapterInput(
            chapter_id="ch_two",
            title="Key Metric",
            sentences=("Over 80 percent spotted the mark!",),
        ),
        ChapterInput(
            chapter_id="ch_three",
            title="Closing Snapshot",
            sentences=("Remember this moment today.",),
        ),
    ]
    narration_ms = 4500
    narration_wav = synthesize_tone_wav(tmp_path / "voice.wav", narration_ms)
    voice_sha_initial = hashlib.sha256(narration_wav.read_bytes()).hexdigest()

    plan = plan_beats(
        chapters,
        profile,
        title="Real 1080p Render Test",
        fps=24,
        chapter_card_mode="overlay",
        total_narration_ms=narration_ms,
    )
    out_dir = tmp_path / "episode"

    # First render: all shots cache misses, generates contact sheet, metadata.json, and ffprobe-verified MP4.
    receipt1 = render_episode(plan, out_dir, narration_wav=narration_wav, concurrency=2)
    assert receipt1.cache_hits == 0
    assert receipt1.cache_misses == len(plan.beats)
    assert receipt1.voice_untouched is True
    assert receipt1.narration_sha256 == voice_sha_initial
    assert hashlib.sha256(narration_wav.read_bytes()).hexdigest() == voice_sha_initial

    # Contact sheet generated before render
    assert receipt1.contact_sheet_png and Path(receipt1.contact_sheet_png).is_file()
    assert receipt1.contact_sheet_json and Path(receipt1.contact_sheet_json).is_file()
    cs_manifest = json.loads(Path(receipt1.contact_sheet_json).read_text(encoding="utf-8"))
    assert cs_manifest["shot_count"] == len(plan.beats)

    # Independent ffprobe verification: 1920x1080 h264 yuv420p, duration within 150ms of narration
    probe = ffprobe_verify(Path(receipt1.output_mp4), narration_duration_ms=wav_duration_ms(narration_wav))
    assert probe.width == 1920
    assert probe.height == 1080
    assert probe.codec_name == "h264"
    assert probe.pix_fmt == "yuv420p"
    assert probe.audio_codec == "aac"
    assert probe.within_tolerance is True
    assert probe.duration_delta_ms <= 150

    # Chapters present in metadata.json
    meta = json.loads(Path(receipt1.metadata_json).read_text(encoding="utf-8"))
    assert len(meta["chapters"]) == 3
    assert [c["title"] for c in meta["chapters"]] == ["Intro Card", "Key Metric", "Closing Snapshot"]

    # Resume with zero changes -> 100% cache hits
    receipt2 = render_episode(plan, out_dir, narration_wav=narration_wav, concurrency=2)
    assert receipt2.cache_hits == len(plan.beats)
    assert receipt2.cache_misses == 0

    # Edit ONE shot (change motion on beat 1) -> ONLY that shot re-renders!
    mutated_beat = plan.beats[1].model_copy(
        update={"motion": "parallax" if plan.beats[1].motion != "parallax" else "push_in"}
    )
    mutated_plan = plan.model_copy(update={"beats": (plan.beats[0], mutated_beat, *plan.beats[2:])})
    receipt3 = render_episode(mutated_plan, out_dir, narration_wav=narration_wav, concurrency=2)
    assert receipt3.cache_misses == 1
    assert receipt3.cache_hits == len(plan.beats) - 1
    assert receipt3.shots[1].cache_hit is False
    assert receipt3.shots[0].cache_hit is True

    # Vision check failure aborts render before assembly
    class _FailingScorer:
        def score(self, reference_frame, scene_frames):
            return {bid: 0.10 for bid in scene_frames}

    with pytest.raises(CharacterConsistencyError):
        render_episode(plan, tmp_path / "fail_ep", narration_wav=narration_wav, scorer=_FailingScorer(), threshold=0.75)


def test_silent_chapter_card_shift_mode_shifts_picture_without_editing_voice(tmp_path):
    profile = _sample_profile(median_s=1.5, p10_s=1.0, p90_s=3.0, wpm=170.0, fps=24.0)
    chapters = [
        ChapterInput(
            chapter_id="ch_a",
            title="Silent Chapter Card",
            sentences=("This narration stays completely untouched.",),
        ),
    ]
    narration_ms = 2000
    narration_wav = synthesize_tone_wav(tmp_path / "untouched.wav", narration_ms)
    sha_before = hashlib.sha256(narration_wav.read_bytes()).hexdigest()

    plan = plan_beats(
        chapters,
        profile,
        title="Shift Mode Test",
        fps=24,
        chapter_card_mode="shift",
        chapter_card_s=1.0,
        total_narration_ms=narration_ms,
    )
    assert plan.beats[0].silent_card is True
    assert plan.beats[0].shot_kind == "title_card"
    assert plan.beats[1].start_ms == 1000
    assert plan.total_duration_ms == 3000

    receipt = render_episode(plan, tmp_path / "shift_ep", narration_wav=narration_wav, concurrency=2)
    assert receipt.voice_untouched is True
    assert hashlib.sha256(narration_wav.read_bytes()).hexdigest() == sha_before
    # Video holds 1.0s silent card + 2.0s spoken beat = ~3.0s while voice file itself was never edited.
    assert abs(receipt.ffprobe.video_duration_ms - 3000) <= 150
    assert receipt.ffprobe.width == 1920 and receipt.ffprobe.height == 1080


def test_contact_sheet_and_shot_cache_key_determinism(tmp_path):
    style = default_style_profile()
    sheet = default_sheet()
    plan = plan_beats(_sample_chapters(), _sample_profile(), style_profile=style, character_sheet=sheet)
    imgs = {b.beat_id: render_beat_image(b, style, sheet, tmp_path / f"{b.beat_id}.png") for b in plan.beats[:2]}
    manifest = render_contact_sheet(
        plan.beats[:2],
        imgs,
        tmp_path / "sheet.png",
        columns=2,
        manifest_path=tmp_path / "sheet.json",
    )
    assert manifest["shot_count"] == 2
    assert (tmp_path / "sheet.png").is_file()
    assert (tmp_path / "sheet.json").is_file()

    k1 = shot_cache_key(
        plan.beats[0],
        style_id=style.id,
        character_id=sheet.character_id,
        image_sha256="a" * 64,
        fps=24,
        canvas=(1920, 1080),
    )
    k2 = shot_cache_key(
        plan.beats[0],
        style_id=style.id,
        character_id=sheet.character_id,
        image_sha256="a" * 64,
        fps=24,
        canvas=(1920, 1080),
    )
    k3 = shot_cache_key(
        plan.beats[0],
        style_id=style.id,
        character_id=sheet.character_id,
        image_sha256="b" * 64,
        fps=24,
        canvas=(1920, 1080),
    )
    assert k1 == k2
    assert k1 != k3
