"""Synthesize a VS-08-008 custom template draft, storyboard skeleton, style report, and previews.

Every field on the synthesized custom template cites the exact measurement that produced it.
Unmeasured fields are never invented: they stay at canonical `Template` / `CaptionStyle`
defaults and are explicitly flagged in `unmeasured_defaults` and `field_citations`.
Preview rendering produces a deterministic PNG frame plus a 10-15 s playable 9:16 MP4
built exclusively from synthetic placeholder cards and synthesized audio (never reference footage).
"""

from __future__ import annotations

import hashlib
import math
import re
import struct
import tempfile
import wave
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from uuid import UUID

from PIL import Image, ImageDraw, ImageFont

from video_studio.custom_presets import render_template_preview_frame
from video_studio.effects import EffectsSpec, OverlayLayer
from video_studio.render import FONT_PATH, render, verify_output
from video_studio.style_from_url import FieldCitation, StoryboardSlot, StyleReport
from video_studio.templates import TEMPLATES, Template
from video_studio.timeline import (
    Asset,
    AudioClip,
    Caption,
    CaptionStyle,
    CutFx,
    Motion,
    Provenance,
    Timeline,
    VisualClip,
    Xfade,
)

_DEFAULT_CAPTION_STYLE = CaptionStyle()
_DEFAULT_MOTION: list[Motion] = ["zoom_in"]
_DEFAULT_WORDS_PER_CAPTION = 4
_DEFAULT_WPM = 165
_DEFAULT_TAIL_MS = 500
_DEFAULT_TRANSITION: Xfade = "fade"
_VALID_MOTIONS: frozenset[str] = frozenset(
    {"none", "zoom_in", "zoom_out", "push_in", "pull_out", "pan_left", "pan_right", "parallax"}
)


def _slugify(raw: str, fallback_suffix: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (raw or "").lower()).strip("-")[:52].strip("-")
    if not slug:
        slug = f"style-{fallback_suffix}"
    if slug in TEMPLATES:
        slug = f"{slug}-custom"
    return slug


def _clamp_int(val: float, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(round(val))))


def _clamp_float(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, round(float(val), 3)))


def _hex_to_rgb(hex_color: str, fallback: tuple[int, int, int] = (22, 33, 62)) -> tuple[int, int, int]:
    cleaned = (hex_color or "").lstrip("#")
    if len(cleaned) >= 6:
        try:
            return int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16)
        except ValueError:
            pass
    return fallback


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _build_effects_spec(
    measured: Mapping[str, Any],
) -> tuple[EffectsSpec | None, FieldCitation]:
    color = measured.get("color") or {}
    audio = measured.get("audio") or {}
    transitions = measured.get("transitions") or {}

    luts: list[str] = []
    overlays: list[OverlayLayer] = []
    music: list[str] = []
    sfx: list[str] = []
    reasons: list[str] = []

    if color.get("measured") and color.get("grade_label"):
        grade = str(color["grade_label"])
        if grade == "warm_vintage":
            luts = ["lut-vintage-lut-01"]
            overlays = [OverlayLayer(choices=["overlay-16mm-film-grain"], opacity=0.25)]
            reasons.append(f"color.grade_label={grade}")
        elif grade in {"high_contrast_cool", "dark_moody", "vibrant_punchy"}:
            luts = ["lut-pgs-cinematic-tones-01"]
            reasons.append(f"color.grade_label={grade}")
        elif grade == "muted_pastel":
            luts = ["lut-pastel-color-grade-01"]
            reasons.append(f"color.grade_label={grade}")

    duck = True
    music_gain_db = -20.0
    if audio.get("measured") and not audio.get("silent"):
        energy = audio.get("music_energy_label")
        if energy in {"low", "medium", "high"}:
            music = ["music-dark-meditations"]
            music_gain_db = {"high": -14.0, "medium": -20.0, "low": -26.0}[energy]
            duck = bool(audio.get("ducking_detected", True))
            reasons.append(f"audio.music_energy_label={energy}, ducking={duck}")
        sfx_density = audio.get("sfx_density")
        if sfx_density in {"medium", "high"}:
            sfx = ["sfx-resized-60fps-transition-sfx"]
            reasons.append(f"audio.sfx_density={sfx_density}")

    pack_transitions: list[str] = []
    if transitions.get("measured") and (transitions.get("whip_count") or 0) > 0:
        pack_transitions = ["transition-resized-60fps-transition-sfx"]
        reasons.append(f"transitions.whip_count={transitions['whip_count']}")

    if not (luts or overlays or music or sfx or pack_transitions):
        return (
            None,
            FieldCitation(
                field="effects",
                value=None,
                source_metric=None,
                measured_value=None,
                rule="default_none",
                is_default=True,
                flagged_reason="No grade, music energy, or SFX density measurement triggered pack effects",
            ),
        )

    spec = EffectsSpec(
        transitions=pack_transitions,
        transition_sfx=sfx,
        overlays=overlays,
        luts=luts,
        lut_strength=0.45,
        music=music,
        music_gain_db=music_gain_db,
        duck=duck,
    )
    return (
        spec,
        FieldCitation(
            field="effects",
            value=spec.model_dump(mode="json"),
            source_metric="color.grade_label,audio.music_energy_label,audio.ducking_detected,audio.sfx_density",
            measured_value={
                "grade_label": color.get("grade_label"),
                "music_energy_label": audio.get("music_energy_label"),
                "ducking_detected": audio.get("ducking_detected"),
                "sfx_density": audio.get("sfx_density"),
            },
            rule="mapped measured grade/audio/SFX measurements to EffectsSpec: " + "; ".join(reasons),
            is_default=False,
        ),
    )


def _build_storyboard_skeleton(
    measured: Mapping[str, Any],
    motion_pattern: Sequence[str],
) -> list[StoryboardSlot]:
    structure = measured.get("structure") or {}
    pacing = measured.get("pacing") or {}
    overlays = measured.get("overlays") or {}
    audio = measured.get("audio") or {}
    captions = measured.get("captions") or {}
    cta = measured.get("cta") or {}
    composition = measured.get("composition") or {}

    median_shot = float(((pacing.get("shot_lengths") or {}).get("median")) or 3.0)
    overlay_types = list(overlays.get("types_detected") or [])
    bpm = audio.get("bpm")
    sfx_density = audio.get("sfx_density") or "none"
    th_ratio = composition.get("talking_head_ratio")

    cap_guidance = (
        f"{captions.get('case', 'mixed')} captions at y={captions.get('position_y_ratio')}, "
        f"~{captions.get('words_per_line')} words/line ({captions.get('animation', 'static')})"
        if captions.get("measured")
        else "default captions (not measured from source)"
    )

    sections = structure.get("sections") or []
    if not sections:
        sections = [
            {"role": "intro", "label": "Hook & Intro", "start_s": 0.0, "duration_s": 3.0},
            {"role": "section", "label": "Core Value", "start_s": 3.0, "duration_s": 6.5},
            {"role": "outro", "label": "Closing & CTA", "start_s": 9.5, "duration_s": 2.5},
        ]

    slots: list[StoryboardSlot] = []
    for idx, sec in enumerate(sections[:8]):
        raw_role = str(sec.get("role") or "section")
        if idx == 0:
            role = "hook"
        elif raw_role == "outro" and cta.get("detected"):
            role = "cta"
        elif raw_role in {"intro", "section", "outro"}:
            role = raw_role
        elif th_ratio is not None and th_ratio >= 0.55:
            role = "talking_head"
        else:
            role = "broll"

        dur_s = max(0.5, float(sec.get("duration_s") or 3.0))
        start_s = max(0.0, float(sec.get("start_s") or 0.0))
        target_shots = max(1, int(round(dur_s / max(0.5, median_shot))))
        motion = motion_pattern[idx % len(motion_pattern)] if motion_pattern else "zoom_in"

        slot_overlays: list[str] = []
        if role == "hook" and ("banner" in overlay_types or "callout" in overlay_types):
            slot_overlays.extend([t for t in ("banner", "callout") if t in overlay_types])
        elif role == "cta" and ("cta" in overlay_types or cta.get("detected")):
            slot_overlays.append("cta")
        elif "stat" in overlay_types or "callout" in overlay_types:
            slot_overlays.extend([t for t in ("stat", "callout") if t in overlay_types])

        audio_cues: list[str] = []
        if bpm:
            audio_cues.append(f"music_bed_{int(round(float(bpm)))}bpm")
        if audio.get("ducking_detected"):
            audio_cues.append("duck_under_narration")
        if sfx_density in {"medium", "high"}:
            audio_cues.append("transition_whoosh_sfx" if idx > 0 else "hook_impact_sfx")

        notes = f"Target ~{median_shot:.2f}s/shot"
        if role == "cta" and cta.get("text"):
            notes += f"; CTA cue: {cta['text']}"
        elif th_ratio is not None:
            notes += f"; talking-head share {int(round(th_ratio * 100))}%"

        slots.append(
            StoryboardSlot(
                index=idx,
                role=role,  # type: ignore[arg-type]
                label=str(sec.get("label") or f"Slot {idx + 1}")[:80],
                start_s=round(start_s, 2),
                duration_s=round(dur_s, 2),
                target_shots=target_shots,
                motion=motion,
                overlay_types=slot_overlays,
                audio_cues=audio_cues,
                caption_guidance=cap_guidance,
                notes=notes,
            )
        )
    return slots


def synthesize_template_and_report(
    measured: Mapping[str, Any],
    *,
    requested_name: str | None = None,
    style_job_id: UUID | str | None = None,
) -> tuple[dict[str, Any], StyleReport]:
    """Stage `synthesize`: deterministically map measured profile -> VS-08-008 template draft + StyleReport."""
    completeness = "partial" if measured.get("completeness") == "partial" else "full"
    fallback_reason = measured.get("fallback_reason")
    source = measured.get("source") or {}
    geometry = measured.get("geometry") or {}
    pacing = measured.get("pacing") or {}
    hook = measured.get("hook") or {}
    narration = measured.get("narration") or {}
    captions = measured.get("captions") or {}
    overlays = measured.get("overlays") or {}
    color = measured.get("color") or {}
    motion = measured.get("motion") or {}
    transitions = measured.get("transitions") or {}
    audio = measured.get("audio") or {}
    composition = measured.get("composition") or {}
    cta = measured.get("cta") or {}

    short_suffix = str(style_job_id or "draft").replace("-", "")[:8]
    raw_name = (requested_name or source.get("title") or f"Style {short_suffix}").strip()[:64]
    tpl_id = _slugify(requested_name or source.get("title") or "", short_suffix)

    citations: list[FieldCitation] = []
    unmeasured_defaults: list[str] = []

    def _cite(
        field: str,
        value: Any,
        source_metric: str | None,
        measured_value: Any,
        rule: str,
        *,
        is_default: bool = False,
        flagged_reason: str | None = None,
    ) -> None:
        if is_default:
            unmeasured_defaults.append(field)
        citations.append(
            FieldCitation(
                field=field,
                value=value,
                source_metric=source_metric,
                measured_value=measured_value,
                rule=rule,
                is_default=is_default,
                flagged_reason=flagged_reason,
            )
        )

    # 1. CaptionStyle fields
    cap_measured = bool(captions.get("measured"))
    if cap_measured and captions.get("font_size_px") is not None:
        font_size = _clamp_int(float(captions["font_size_px"]), 24, 160)
        _cite(
            "caption_style.font_size",
            font_size,
            "captions.font_size_px",
            captions["font_size_px"],
            "clamped OCR font height scaled to 1920px frame",
        )
    else:
        font_size = _DEFAULT_CAPTION_STYLE.font_size
        _cite(
            "caption_style.font_size",
            font_size,
            None,
            None,
            "canonical_default",
            is_default=True,
            flagged_reason="No OCR captions detected in sampled frames",
        )

    if cap_measured and captions.get("text_color"):
        text_color = str(captions["text_color"])
        _cite(
            "caption_style.text_color",
            text_color,
            "captions.text_color",
            text_color,
            "measured median foreground hex inside OCR caption bounding boxes",
        )
    else:
        text_color = _DEFAULT_CAPTION_STYLE.text_color
        _cite(
            "caption_style.text_color",
            text_color,
            None,
            None,
            "canonical_default",
            is_default=True,
            flagged_reason="Caption foreground color unmeasured",
        )

    if cap_measured and captions.get("stroke_color"):
        stroke_color = str(captions["stroke_color"])
        stroke_width = _clamp_int(float(captions.get("stroke_width") or 6), 0, 20)
        _cite(
            "caption_style.stroke_color",
            stroke_color,
            "captions.stroke_color",
            stroke_color,
            "measured edge-contrast color around OCR glyphs",
        )
        _cite(
            "caption_style.stroke_width",
            stroke_width,
            "captions.stroke_width",
            captions.get("stroke_width"),
            "inferred outline thickness from glyph border contrast",
        )
    else:
        stroke_color = _DEFAULT_CAPTION_STYLE.stroke_color
        stroke_width = _DEFAULT_CAPTION_STYLE.stroke_width
        _cite(
            "caption_style.stroke_color",
            stroke_color,
            None,
            None,
            "canonical_default",
            is_default=True,
            flagged_reason="Caption stroke color unmeasured",
        )
        _cite(
            "caption_style.stroke_width",
            stroke_width,
            None,
            None,
            "canonical_default",
            is_default=True,
            flagged_reason="Caption stroke width unmeasured",
        )

    if cap_measured:
        box_color = captions.get("box_color")
        _cite(
            "caption_style.box_color",
            box_color,
            "captions.box_color",
            box_color,
            "measured uniform pill/box color behind OCR text (None when transparent)",
        )
    else:
        box_color = _DEFAULT_CAPTION_STYLE.box_color
        _cite(
            "caption_style.box_color",
            box_color,
            None,
            None,
            "canonical_default",
            is_default=True,
            flagged_reason="Caption background box unmeasured",
        )

    if cap_measured and captions.get("position_y_ratio") is not None:
        y_ratio = _clamp_float(float(captions["position_y_ratio"]), 0.15, 0.92)
        _cite(
            "caption_style.y_ratio",
            y_ratio,
            "captions.position_y_ratio",
            captions["position_y_ratio"],
            "median vertical center of OCR caption lines",
        )
    else:
        y_ratio = _DEFAULT_CAPTION_STYLE.y_ratio
        _cite(
            "caption_style.y_ratio",
            y_ratio,
            None,
            None,
            "canonical_default",
            is_default=True,
            flagged_reason="Caption vertical position unmeasured",
        )

    caption_style = CaptionStyle(
        font_size=font_size,
        text_color=text_color,
        stroke_color=stroke_color,
        stroke_width=stroke_width,
        box_color=box_color,
        y_ratio=y_ratio,
    )

    # 2. words_per_caption
    if cap_measured and captions.get("words_per_line") is not None:
        words_per_caption = _clamp_int(float(captions["words_per_line"]), 2, 6)
        _cite(
            "words_per_caption",
            words_per_caption,
            "captions.words_per_line",
            captions["words_per_line"],
            "clamped mean OCR words per caption line into [2, 6]",
        )
    else:
        words_per_caption = _DEFAULT_WORDS_PER_CAPTION
        _cite(
            "words_per_caption",
            words_per_caption,
            None,
            None,
            "canonical_default",
            is_default=True,
            flagged_reason="Words per caption unmeasured",
        )

    # 3. tts_words_per_minute
    if narration.get("measured") and narration.get("wpm") is not None:
        tts_wpm = _clamp_int(float(narration["wpm"]), 130, 200)
        _cite(
            "tts_words_per_minute",
            tts_wpm,
            "narration.wpm",
            narration["wpm"],
            "clamped measured narration WPM into template range [130, 200]",
        )
    else:
        tts_wpm = _DEFAULT_WPM
        _cite(
            "tts_words_per_minute",
            tts_wpm,
            None,
            None,
            "canonical_default",
            is_default=True,
            flagged_reason="Narration WPM unmeasured (no captions or ASR)",
        )

    # 4. tail_ms (from median shot length / pacing)
    median_shot = (pacing.get("shot_lengths") or {}).get("median")
    if pacing.get("measured") and median_shot is not None:
        # Faster cuts -> tighter caption tail hold; slower shots -> longer hold
        tail_ms = _clamp_int(250.0 + float(median_shot) * 140.0, 300, 1500)
        _cite(
            "tail_ms",
            tail_ms,
            "pacing.shot_lengths.median",
            median_shot,
            "scaled caption hold time from measured median shot length (250 + 140*median_s, clamped 300..1500)",
        )
    else:
        tail_ms = _DEFAULT_TAIL_MS
        _cite(
            "tail_ms",
            tail_ms,
            None,
            None,
            "canonical_default",
            is_default=True,
            flagged_reason="Shot pacing unmeasured",
        )

    # 5. motion_pattern
    raw_pattern = [m for m in (motion.get("dominant_pattern") or []) if m in _VALID_MOTIONS][:4]
    if motion.get("measured") and raw_pattern:
        motion_pattern: list[Motion] = raw_pattern  # type: ignore[assignment]
        _cite(
            "motion_pattern",
            motion_pattern,
            "motion.dominant_pattern",
            motion.get("type_counts"),
            "top intra-shot camera motions measured across shot pairs",
        )
    else:
        motion_pattern = list(_DEFAULT_MOTION)
        _cite(
            "motion_pattern",
            motion_pattern,
            None,
            None,
            "canonical_default",
            is_default=True,
            flagged_reason="Camera motion unmeasured",
        )

    # 6. transition
    if transitions.get("measured"):
        dom_tr = str(transitions.get("dominant_transition") or "cut")
        tr_map: dict[str, Xfade] = {"cut": "fade", "fade": "fadeblack", "whip": "smoothleft"}
        transition: Xfade = tr_map.get(dom_tr, _DEFAULT_TRANSITION)
        _cite(
            "transition",
            transition,
            "transitions.dominant_transition",
            {
                "cut_count": transitions.get("cut_count"),
                "whip_count": transitions.get("whip_count"),
                "fade_count": transitions.get("fade_count"),
            },
            f"mapped dominant measured transition '{dom_tr}' -> '{transition}'",
        )
    else:
        transition = _DEFAULT_TRANSITION
        _cite(
            "transition",
            transition,
            None,
            None,
            "canonical_default",
            is_default=True,
            flagged_reason="Transitions unmeasured",
        )

    # 7. voice (never invented — left at None default and flagged)
    voice: str | None = None
    _cite(
        "voice",
        voice,
        None,
        None,
        "canonical_default",
        is_default=True,
        flagged_reason="Voice timbre is not cloned; user selects preferred TTS voice or server default",
    )

    # 8. effects
    effects_spec, fx_citation = _build_effects_spec(measured)
    if fx_citation.is_default:
        unmeasured_defaults.append("effects")
    citations.append(fx_citation)

    # Build concise factual description from measured stats
    desc_parts = [f"Extracted from {source.get('platform', 'reference')} URL ({completeness} profile)."]
    if pacing.get("measured"):
        desc_parts.append(f"{pacing.get('cuts_per_min')} cuts/min, median shot {median_shot}s.")
    if narration.get("measured"):
        desc_parts.append(f"{narration.get('wpm')} WPM.")
    if audio.get("measured") and audio.get("bpm"):
        desc_parts.append(f"{audio['bpm']} BPM audio.")
    if color.get("measured") and color.get("grade_label"):
        desc_parts.append(f"{color['grade_label'].replace('_', ' ')} grade.")
    description = " ".join(desc_parts)[:280]

    # Validate draft strictly against VS-08-008 Template model
    validated_tpl = Template(
        id=tpl_id,
        name=raw_name,
        description=description,
        caption_style=caption_style,
        motion_pattern=motion_pattern,
        words_per_caption=words_per_caption,
        tts_words_per_minute=tts_wpm,
        tail_ms=tail_ms,
        transition=transition,
        voice=voice,
        effects=effects_spec,
    )
    template_draft = validated_tpl.model_dump(mode="json")

    storyboard_skeleton = _build_storyboard_skeleton(measured, motion_pattern)

    # Human-readable Markdown report citing every measured number
    shots_info = pacing.get("shot_lengths") or {}
    prov = source.get("provenance", "reference-analysis-only")
    geom_line = (
        f"- **Geometry**: {geometry.get('width')}x{geometry.get('height')} "
        f"({geometry.get('aspect_ratio')}, {geometry.get('fps')} fps, {geometry.get('duration_s')}s)"
        if geometry.get("measured")
        else f"- **Geometry**: unmeasured (duration hint: {geometry.get('duration_s')})"
    )
    pacing_line = (
        f"- **Pacing**: {pacing.get('cuts_per_min')} cuts/min ({pacing.get('cut_count')} cuts, "
        f"median shot {median_shot}s, p10={shots_info.get('p10')}s, p90={shots_info.get('p90')}s)"
        if pacing.get("measured")
        else "- **Pacing**: unmeasured"
    )
    hook_line = (
        f"- **Hook (0-3s / 0-10s)**: pattern=`{hook.get('hook_pattern')}`, "
        f"first 3s cuts={hook.get('first_3s_cuts')}, first 10s cuts={hook.get('first_10s_cuts')}, "
        f"text_in_3s={hook.get('first_3s_has_text')}"
    )
    narr_line = (
        f"- **Narration**: {narration.get('wpm')} WPM "
        f"({narration.get('word_count')} words via `{narration.get('method')}`)"
        if narration.get("measured")
        else "- **Narration**: unmeasured"
    )
    cap_line = (
        f"- **Captions (OCR)**: y_ratio={captions.get('position_y_ratio')}, "
        f"font={captions.get('font_size_px')}px, case=`{captions.get('case')}`, "
        f"color=`{captions.get('text_color')}`, box=`{captions.get('box_color')}`, "
        f"animation=`{captions.get('animation')}`, words/line={captions.get('words_per_line')}"
        if captions.get("measured")
        else "- **Captions (OCR)**: unmeasured"
    )
    color_line = (
        f"- **Color & Grade**: grade=`{color.get('grade_label')}`, palette={color.get('palette_hexes')}, "
        f"luma={color.get('avg_luma')}, contrast={color.get('contrast')}, sat={color.get('saturation')}"
        if color.get("measured")
        else "- **Color & Grade**: unmeasured"
    )
    motion_line = (
        f"- **Motion**: pattern={motion.get('dominant_pattern')}, zoom_freq={motion.get('zoom_frequency')}, "
        f"pan_freq={motion.get('pan_frequency')}, push_in_freq={motion.get('push_in_frequency')}"
        if motion.get("measured")
        else "- **Motion**: unmeasured"
    )
    trans_line = (
        f"- **Transitions**: cut={transitions.get('cut_count')}, whip={transitions.get('whip_count')}, "
        f"fade={transitions.get('fade_count')} (dominant=`{transitions.get('dominant_transition')}`)"
        if transitions.get("measured")
        else "- **Transitions**: unmeasured"
    )
    audio_line = (
        f"- **Audio / Music / SFX**: BPM={audio.get('bpm')}, energy={audio.get('music_energy_dbfs')} dBFS "
        f"(`{audio.get('music_energy_label')}`), ducking={audio.get('ducking_detected')} "
        f"({audio.get('ducking_depth_db')} dB), SFX={audio.get('sfx_events_per_min')}/min "
        f"(`{audio.get('sfx_density')}`)"
        if audio.get("measured")
        else "- **Audio / Music / SFX**: unmeasured"
    )
    comp_line = (
        f"- **Composition**: talking_head={composition.get('talking_head_ratio')}, "
        f"b_roll={composition.get('broll_ratio')}"
        if composition.get("measured")
        else "- **Composition**: unmeasured"
    )
    cta_line = (
        f"- **CTA**: detected={cta.get('detected')}, placement=`{cta.get('placement')}`, "
        f"at={cta.get('timestamp_s')}s, text={cta.get('text')!r}"
    )

    md_lines = [
        f"# Style Report: {raw_name}",
        "",
        f"- **Source**: {source.get('url', 'n/a')} (`{source.get('platform', 'unknown')}`)",
        f"- **Completeness**: `{completeness}`" + (f" (fallback: {fallback_reason})" if fallback_reason else ""),
        f"- **Provenance**: `{prov}` (analysis only; never rendered as footage)",
        "",
        "## Measured Video Profile",
        "",
        geom_line,
        pacing_line,
        hook_line,
        narr_line,
        cap_line,
        f"- **Overlays**: counts={overlays.get('counts')}"
        if overlays.get("measured")
        else "- **Overlays**: unmeasured",
        color_line,
        motion_line,
        trans_line,
        audio_line,
        comp_line,
        cta_line,
        "",
        "## Template Field Citations",
        "",
        "| Field | Value | Source Metric | Default? | Rule / Note |",
        "|---|---|---|---|---|",
    ]
    for c in citations:
        note = c.flagged_reason if c.is_default and c.flagged_reason else c.rule
        is_def = "yes" if c.is_default else "no"
        metric = c.source_metric or "none"
        md_lines.append(f"| `{c.field}` | `{c.value}` | `{metric}` | {is_def} | {note} |")
    if unmeasured_defaults:
        md_lines.extend(
            [
                "",
                "## Flagged Unmeasured Defaults",
                "",
                "The following fields had no direct measurement and were kept at canonical defaults: "
                + ", ".join(f"`{f}`" for f in unmeasured_defaults),
            ]
        )

    md_lines.extend(
        [
            "",
            "## Storyboard Skeleton",
            "",
            "| # | Role | Label | Start | Duration | Shots | Motion | Overlays | Audio Cues |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
    )
    for sl in storyboard_skeleton:
        ov_str = ", ".join(sl.overlay_types) or "-"
        cue_str = ", ".join(sl.audio_cues) or "-"
        md_lines.append(
            f"| {sl.index + 1} | `{sl.role}` | {sl.label} | {sl.start_s}s | "
            f"{sl.duration_s}s | {sl.target_shots} | `{sl.motion}` | {ov_str} | {cue_str} |"
        )

    report = StyleReport(
        completeness=completeness,
        fallback_reason=str(fallback_reason) if fallback_reason else None,
        summary=description,
        unmeasured_defaults=unmeasured_defaults,
        field_citations=citations,
        storyboard_skeleton=storyboard_skeleton,
        measured_profile=dict(measured),
        format_profile=measured.get("format_profile"),
        report_markdown="\n".join(md_lines) + "\n",
    )
    return template_draft, report


# --- Stage `preview`: Deterministic PNG Preview + 10-15s Playable Sample MP4 ---------------------------------


def _write_placeholder_card(
    out_path: Path,
    *,
    width: int,
    height: int,
    bg_hex: str,
    accent_hex: str,
    role: str,
    label: str,
    slot_index: int,
    template_name: str,
) -> Path:
    """Draw an original placeholder storyboard card (zero reference footage)."""
    bg = _hex_to_rgb(bg_hex, (20, 28, 48))
    acc = _hex_to_rgb(accent_hex, (255, 209, 102))
    img = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(img)

    # Subtle vertical gradient bands
    for y in range(0, height, 8):
        t = y / max(1, height)
        col = (
            max(0, min(255, int(bg[0] * (1.0 - 0.35 * t) + acc[0] * 0.12 * t))),
            max(0, min(255, int(bg[1] * (1.0 - 0.35 * t) + acc[1] * 0.12 * t))),
            max(0, min(255, int(bg[2] * (1.0 - 0.35 * t) + acc[2] * 0.12 * t))),
        )
        draw.rectangle([0, y, width, min(height, y + 8)], fill=col)

    # Geometric framing accents
    margin = int(width * 0.08)
    draw.rounded_rectangle(
        [margin, int(height * 0.14), width - margin, int(height * 0.44)],
        radius=28,
        outline=acc,
        width=6,
    )
    font_small = ImageFont.truetype(str(FONT_PATH), max(24, int(width * 0.036)))
    font_big = ImageFont.truetype(str(FONT_PATH), max(36, int(width * 0.056)))
    draw.text((margin + 36, int(height * 0.18)), f"SCENE {slot_index + 1} · {role.upper()}", font=font_small, fill=acc)
    draw.text((margin + 36, int(height * 0.25)), label[:28], font=font_big, fill=(248, 250, 252))
    draw.text(
        (margin + 36, int(height * 0.35)), f"Template: {template_name[:32]}", font=font_small, fill=(203, 213, 225)
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, format="PNG")
    return out_path


def _write_placeholder_audio_wav(
    out_path: Path, duration_s: float, *, bpm: float | None = None, sample_rate: int = 22050
) -> Path:
    """Synthesize a clean, audible placeholder narration-cadence + soft beat WAV track."""
    n_samples = max(1, int(round(duration_s * sample_rate)))
    beat_period_s = 60.0 / max(60.0, min(200.0, float(bpm or 110.0)))
    frames = bytearray()
    for i in range(n_samples):
        t = i / sample_rate
        # Gentle harmonic pad + subtle beat pulse so audio is cleanly audible and non-silent
        pad = 0.16 * math.sin(2.0 * math.pi * 220.0 * t) + 0.09 * math.sin(2.0 * math.pi * 330.0 * t)
        phase = t % beat_period_s
        pulse = 0.22 * math.exp(-phase * 28.0) * math.sin(2.0 * math.pi * 110.0 * t)
        val = max(-0.92, min(0.92, pad + pulse))
        frames.extend(struct.pack("<h", int(val * 32767)))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return out_path


def render_style_preview(
    template_draft: Mapping[str, Any],
    measured: Mapping[str, Any],
    storyboard_skeleton: Sequence[StoryboardSlot | Mapping[str, Any]],
    out_dir: Path,
    *,
    sample_duration_s: float = 12.0,
    width: int = 1080,
    height: int = 1920,
    fps: int = 30,
    render_sample_video: bool = True,
) -> dict[str, Any]:
    """Stage `preview`: render deterministic PNG preview frame + 10-15s playable sample MP4."""
    tpl = Template.model_validate(dict(template_draft))
    out_dir.mkdir(parents=True, exist_ok=True)
    preview_png = out_dir / "preview.png"
    _, png_sha = render_template_preview_frame(tpl, preview_png)

    result: dict[str, Any] = {
        "preview_png_path": str(preview_png),
        "preview_png_sha256": png_sha,
        "sample_mp4_path": None,
        "sample_mp4_sha256": None,
        "sample_verified": None,
    }
    if not render_sample_video:
        return result

    clamped_dur_s = max(10.0, min(15.0, float(sample_duration_s)))
    total_ms = int(round(clamped_dur_s * 1000))
    palette = list((measured.get("color") or {}).get("palette_hexes") or [])
    if not palette:
        palette = ["#16213E", "#0F3460", "#1A1A2E", "#E94560"]
    accent = tpl.caption_style.text_color[:7] if tpl.caption_style.text_color else "#FFD166"
    bpm = (measured.get("audio") or {}).get("bpm")

    slots = [s.model_dump() if isinstance(s, StoryboardSlot) else dict(s) for s in (storyboard_skeleton or [])]
    if not slots:
        slots = [
            {"index": 0, "role": "hook", "label": "Opening Hook", "motion": tpl.motion_for(0)},
            {"index": 1, "role": "section", "label": "Core Point", "motion": tpl.motion_for(1)},
            {"index": 2, "role": "cta", "label": "Closing CTA", "motion": tpl.motion_for(2)},
        ]
    # Use 3-4 slots across the 12s sample
    chosen = slots[:4] if len(slots) >= 3 else slots
    per_slot_ms = total_ms // len(chosen)

    with tempfile.TemporaryDirectory(prefix="style-sample-") as tmp:
        stage_dir = Path(tmp)
        assets_dir = stage_dir / "assets"
        work_dir = stage_dir / "work"
        assets_dir.mkdir(parents=True, exist_ok=True)
        work_dir.mkdir(parents=True, exist_ok=True)

        tl_assets: list[Asset] = []
        tl_items: list[VisualClip | AudioClip | Caption] = []
        tl_cuts: list[CutFx] = []

        sample_captions = [
            f"{tpl.name}: Hook in 3 seconds",
            "Placeholder scene matching your pacing",
            "Measured captions and motion pattern",
            "Save and customize this template",
        ]
        cursor = 0
        for idx, slot in enumerate(chosen):
            dur_ms = (total_ms - cursor) if idx == len(chosen) - 1 else per_slot_ms
            card_rel = f"assets/slot_{idx}.png"
            card_path = _write_placeholder_card(
                stage_dir / card_rel,
                width=width,
                height=height,
                bg_hex=palette[idx % len(palette)],
                accent_hex=accent,
                role=str(slot.get("role") or "section"),
                label=str(slot.get("label") or f"Scene {idx + 1}"),
                slot_index=idx,
                template_name=tpl.name,
            )
            asset_id = f"slot-{idx}"
            tl_assets.append(
                Asset(
                    id=asset_id,
                    kind="image",
                    path=card_rel,
                    sha256=_file_sha256(card_path),
                    provenance=Provenance(source="procedural", license="first-party-placeholder"),
                )
            )
            motion_val = str(slot.get("motion") or tpl.motion_for(idx))
            if motion_val not in _VALID_MOTIONS:
                motion_val = tpl.motion_for(idx)
            tl_items.append(
                VisualClip(
                    asset_id=asset_id,
                    start_ms=cursor,
                    duration_ms=dur_ms,
                    motion=motion_val,  # type: ignore[arg-type]
                )
            )
            if idx > 0:
                tl_cuts.append(CutFx(at_ms=cursor, name=tpl.transition))
            cap_text = sample_captions[idx % len(sample_captions)]
            tl_items.append(
                Caption(
                    text=cap_text,
                    start_ms=cursor + 150,
                    duration_ms=max(800, dur_ms - 300),
                )
            )
            cursor += dur_ms

        wav_rel = "assets/sample_audio.wav"
        wav_path = _write_placeholder_audio_wav(stage_dir / wav_rel, clamped_dur_s, bpm=bpm)
        tl_assets.append(
            Asset(
                id="sample-audio",
                kind="audio",
                path=wav_rel,
                sha256=_file_sha256(wav_path),
                provenance=Provenance(source="procedural", license="first-party-placeholder"),
            )
        )
        tl_items.append(AudioClip(asset_id="sample-audio", start_ms=0, duration_ms=total_ms, gain_db=0.0))

        tl = Timeline(
            width=width,
            height=height,
            fps=fps,
            duration_ms=total_ms,
            assets=tl_assets,
            items=tl_items,
            caption_style=tpl.caption_style,
            cuts=tl_cuts,
        )
        sample_mp4 = out_dir / "sample.mp4"
        render(tl, asset_root=stage_dir, work_dir=work_dir, out_path=sample_mp4, timeout_s=120)
        verified = verify_output(sample_mp4, tl, tolerance_ms=150)

    result["sample_mp4_path"] = str(sample_mp4)
    result["sample_mp4_sha256"] = _file_sha256(sample_mp4)
    result["sample_verified"] = verified
    return result
