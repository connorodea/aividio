"""Validate stage of the character explainer pipeline (VS-14-005).

Checks ``episode.json`` against the episode JSON Schema (via strict Pydantic ``Episode``), all cross-reference and
timeline rules (``contracts.episode_problems``), distinct character voices, rig and background files on disk
(``rig.check_rig`` + hashes), timing alignment, and what the headless rig runtime can actually draw
(``shot.build_shot_plan``), before any render time is spent.

Always writes ``validation.json`` matching ``$defs/validation_report`` in
``docs/animation-studio/pipeline/contracts.schema.json`` with every error found.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from video_studio.anim.contracts import (
    ACTION_PRIMITIVES,
    BackgroundManifest,
    Episode,
    Timing,
    ValidationReport,
    VoiceManifest,
    episode_problems,
    problems_of,
)
from video_studio.anim.rig import RigManifest, check_rig, sha256_file
from video_studio.anim.shot import (
    ALLOWED_PARAMS,
    LATER_PRIMITIVES,
    SUPPORTED_PRIMITIVES,
    ShotError,
    build_shot_plan,
    shot_frame_limit,
)
from video_studio.graphics.scene import MAX_FPS, MAX_HEIGHT, MAX_WIDTH
from video_studio.providers.base import ProviderError


class ValidateError(ProviderError):
    """The validate stage could not read ``episode.json`` to run validation."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


def _apply_state_overlay(raw: dict[str, Any], job_dir: Path) -> dict[str, Any]:
    """Stamp status/publication/creative_review from ``state.json`` in memory (never edits ``episode.json``)."""
    state_path = job_dir / "state.json"
    if not state_path.is_file():
        return raw
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return raw
    if not isinstance(state, dict):
        return raw
    merged = dict(raw)
    for key in ("status", "publication", "creative_review"):
        if key in state and state[key] is not None:
            merged[key] = state[key]
    return merged


def _check_raw_structural(raw: dict[str, Any], job_dir: Path) -> list[str]:
    """Best-effort checks for missing rigs, shot gaps, and unknown actions when schema validation already failed."""
    errors: list[str] = []
    assets_list = raw.get("assets") if isinstance(raw.get("assets"), list) else []
    assets = {a["id"]: a for a in assets_list if isinstance(a, dict) and isinstance(a.get("id"), str)}
    chars = raw.get("characters") if isinstance(raw.get("characters"), list) else []
    for char in chars:
        if not isinstance(char, dict):
            continue
        cid = char.get("id", "<unknown>")
        rig_id = char.get("rig_asset_id")
        if not isinstance(rig_id, str) or rig_id not in assets:
            errors.append(f"character {cid}: rig asset {rig_id!r} is missing")
        elif assets[rig_id].get("kind") != "rig":
            errors.append(f"character {cid}: asset {rig_id!r} is not a rig")
        else:
            rig_path = _rig_manifest_path(job_dir, cid, assets[rig_id].get("storage_ref"))
            if not rig_path.is_file():
                errors.append(f"character {cid}: rig manifest {rig_path.name} is missing on disk")

    shots = raw.get("shots") if isinstance(raw.get("shots"), list) else []
    sortable = [s for s in shots if isinstance(s, dict) and isinstance(s.get("start_frame"), int)]
    expected = 0
    for shot in sorted(sortable, key=lambda s: s["start_frame"]):
        sid = shot.get("shot_id", "<unknown>")
        start = shot["start_frame"]
        dur = shot.get("duration_frames")
        if start != expected:
            errors.append(f"{sid}: starts at frame {start}, but the shot before it ends at frame {expected}")
        if isinstance(dur, int) and dur > 0:
            expected = start + dur
        actions = shot.get("actions") if isinstance(shot.get("actions"), list) else []
        for idx, action in enumerate(actions, start=1):
            if not isinstance(action, dict):
                continue
            prim = action.get("primitive")
            if prim not in ACTION_PRIMITIVES:
                errors.append(
                    f"{sid}: action {idx} uses unknown primitive {prim!r}; allowed: {', '.join(ACTION_PRIMITIVES)}"
                )
            elif prim not in SUPPORTED_PRIMITIVES:
                errors.append(
                    f"{sid}: action {idx} uses primitive {prim!r}, which the rig runtime cannot draw yet "
                    f"(supported: {', '.join(SUPPORTED_PRIMITIVES)})"
                )
    return errors


def _rig_manifest_path(job_dir: Path, character_id: str, storage_ref: str | None) -> Path:
    if isinstance(storage_ref, str) and not storage_ref.startswith("asset://"):
        candidate = job_dir / storage_ref
        if candidate.is_file():
            return candidate
    return job_dir / "rigs" / character_id / "rig.json"


def _bg_manifest_path(job_dir: Path, asset_id: str, storage_ref: str | None) -> Path:
    if isinstance(storage_ref, str) and not storage_ref.startswith("asset://"):
        candidate = job_dir / storage_ref
        if candidate.is_file():
            return candidate
    loc_id = asset_id[:-3] if asset_id.endswith("_bg") and len(asset_id) > 3 else asset_id
    return job_dir / "backgrounds" / loc_id / "background.json"


def _check_action_drawable(shot_id: str, idx: int, primitive: str, params: dict | None) -> list[str]:
    out: list[str] = []
    can = ", ".join(SUPPORTED_PRIMITIVES)
    if primitive in LATER_PRIMITIVES:
        out.append(
            f"shot {shot_id}: action {idx} ({primitive!r}) cannot be drawn by the rig runtime yet (draws: {can})"
        )
        return out
    if primitive not in SUPPORTED_PRIMITIVES:
        out.append(f"shot {shot_id}: action {idx} uses unknown action primitive {primitive!r} (draws: {can})")
        return out
    allowed = ALLOWED_PARAMS[primitive]
    for name in params or {}:
        if name not in allowed:
            out.append(f"shot {shot_id}: action {idx} ({primitive}) does not know params.{name}")
    return out


def validate_episode(job_dir: Path, *, episode_path: Path | None = None) -> ValidationReport:
    """Validate ``episode.json`` (plus rigs, backgrounds, timing, renderer rules) and return ``ValidationReport``."""
    ep_path = episode_path if episode_path is not None else job_dir / "episode.json"
    if not ep_path.is_file():
        raise ValidateError(f"{ep_path} is missing; run `video-studio anim bind --job-dir {job_dir}` first.")
    digest = sha256_file(ep_path)
    try:
        raw = json.loads(ep_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValidateError(f"{ep_path} is not readable JSON: {exc}") from exc
    if not isinstance(raw, dict):
        return ValidationReport(ok=False, episode_sha256=digest, errors=["episode.json must be a JSON object"])

    raw = _apply_state_overlay(raw, job_dir)
    errors: list[str] = []

    try:
        episode = Episode.model_validate(raw)
    except ValidationError as exc:
        errors.extend(problems_of(exc))
        for extra in _check_raw_structural(raw, job_dir):
            if extra not in errors:
                errors.append(extra)
        return ValidationReport(ok=False, episode_sha256=digest, errors=errors)

    # 1. Cross-reference & timeline checks (same rules as verify_kit.py).
    errors.extend(episode_problems(episode))

    # 2. Distinct voice_profile_id per character.
    seen_voices: dict[str, str] = {}
    for char in episode.characters:
        key = char.voice_profile_id.strip().casefold()
        if key in seen_voices:
            errors.append(
                f"characters {seen_voices[key]} and {char.id} share voice_profile_id {char.voice_profile_id!r}"
            )
        seen_voices[key] = char.id

    # 3. Renderer canvas & fps bounds.
    w, h = episode.canvas.width, episode.canvas.height
    if not (2 <= w <= MAX_WIDTH and 2 <= h <= MAX_HEIGHT) or w % 2 or h % 2:
        errors.append(f"canvas {w}x{h} must be even numbers up to {MAX_WIDTH}x{MAX_HEIGHT}")
    if not 1 <= episode.fps <= MAX_FPS:
        errors.append(f"fps {episode.fps} is outside renderer bounds (1 to {MAX_FPS})")

    assets = {a.id: a for a in episode.assets}

    # 4. Check rigs on disk & run rig.check_rig.
    loaded_rigs: dict[str, tuple[RigManifest, str]] = {}
    for char in episode.characters:
        rig_asset = assets.get(char.rig_asset_id)
        if rig_asset is None or rig_asset.kind != "rig":
            continue  # already reported by episode_problems
        rig_path = _rig_manifest_path(job_dir, char.id, rig_asset.storage_ref)
        if not rig_path.is_file():
            errors.append(f"character {char.id}: rig manifest {rig_path} is missing on disk")
            continue
        try:
            manifest = RigManifest.model_validate(json.loads(rig_path.read_text(encoding="utf-8")))
        except (OSError, ValueError, ValidationError) as exc:
            detail = "; ".join(problems_of(exc)[:3]) if isinstance(exc, ValidationError) else str(exc)
            errors.append(f"character {char.id}: invalid rig manifest ({detail})")
            continue
        if manifest.character_id != char.id:
            errors.append(f"character {char.id}: rig manifest is for {manifest.character_id!r}")
            continue
        svg_path = rig_path.parent / manifest.svg.path
        if not svg_path.is_file():
            errors.append(f"character {char.id}: rig SVG {svg_path} is missing on disk")
            continue
        svg_sha = sha256_file(svg_path)
        if svg_sha != manifest.svg.sha256:
            errors.append(f"character {char.id}: rig SVG sha256 does not match rig.json")
        if rig_asset.content_hash_sha256 is not None and rig_asset.content_hash_sha256 != svg_sha:
            errors.append(f"character {char.id}: rig asset content_hash_sha256 disagrees with SVG on disk")
        svg_text = svg_path.read_text(encoding="utf-8")
        rig_issues = check_rig(manifest, svg_text)
        if rig_issues:
            errors.extend(f"character {char.id}: rig check failed: {issue}" for issue in rig_issues)
            continue
        loaded_rigs[char.id] = (manifest, svg_text)

    # 5. Check backgrounds on disk.
    referenced_bgs = {shot.background_asset_id for shot in episode.shots}
    for bg_id in sorted(referenced_bgs):
        bg_asset = assets.get(bg_id)
        if bg_asset is None or bg_asset.kind != "background":
            continue  # already reported by episode_problems
        bg_path = _bg_manifest_path(job_dir, bg_id, bg_asset.storage_ref)
        if not bg_path.is_file():
            errors.append(f"background {bg_id}: manifest {bg_path} is missing on disk")
            continue
        try:
            bg_manifest = BackgroundManifest.model_validate(json.loads(bg_path.read_text(encoding="utf-8")))
        except (OSError, ValueError, ValidationError) as exc:
            detail = "; ".join(problems_of(exc)[:3]) if isinstance(exc, ValidationError) else str(exc)
            errors.append(f"background {bg_id}: invalid background manifest ({detail})")
            continue
        img_path = bg_path.parent / bg_manifest.image.path
        if not img_path.is_file():
            errors.append(f"background {bg_id}: image {img_path} is missing on disk")
            continue
        img_sha = sha256_file(img_path)
        if img_sha != bg_manifest.image.sha256:
            errors.append(f"background {bg_id}: image sha256 does not match background.json")
        if bg_asset.content_hash_sha256 is not None and bg_asset.content_hash_sha256 != img_sha:
            errors.append(f"background {bg_id}: asset content_hash_sha256 disagrees with image on disk")

    # 6. Check timing.json (required whenever dialogue exists) and voice/voice.json on disk.
    has_dialogue = any(shot.dialogue for shot in episode.shots)
    has_audio_refs = any(dline.audio_ref is not None for shot in episode.shots for dline in shot.dialogue)
    timing_doc: dict[str, Any] | None = None
    timing_path = job_dir / "timing.json"
    if timing_path.is_file():
        try:
            parsed_timing = Timing.model_validate(json.loads(timing_path.read_text(encoding="utf-8")))
            timing_doc = parsed_timing.to_contract()
            if parsed_timing.fps != episode.fps:
                errors.append(f"timing.json fps ({parsed_timing.fps}) disagrees with episode fps ({episode.fps})")
        except (OSError, ValueError, ValidationError) as exc:
            detail = "; ".join(problems_of(exc)[:3]) if isinstance(exc, ValidationError) else str(exc)
            errors.append(f"timing.json is invalid ({detail})")
    elif has_dialogue:
        errors.append(
            f"timing.json is missing for episode with dialogue; run `video-studio anim timing --job-dir {job_dir}`"
        )

    timing_by_line = {line["line_id"]: line for line in timing_doc["lines"]} if timing_doc else {}

    voice_by_line: dict[str, Any] | None = None
    voice_path = job_dir / "voice" / "voice.json"
    if voice_path.is_file():
        try:
            parsed_voice = VoiceManifest.model_validate(json.loads(voice_path.read_text(encoding="utf-8")))
            voice_by_line = {vline.line_id: vline for vline in parsed_voice.lines}
        except (OSError, ValueError, ValidationError) as exc:
            detail = "; ".join(problems_of(exc)[:3]) if isinstance(exc, ValidationError) else str(exc)
            errors.append(f"voice/voice.json is invalid ({detail})")
    elif has_audio_refs:
        errors.append(
            "voice/voice.json is missing; cannot verify audio_ref sha256 hashes "
            f"(run `video-studio anim voice --job-dir {job_dir}`)"
        )

    # 7. Per-shot checks: audio refs, drawable actions, frame limits, and build_shot_plan dry run.
    ep_dict = episode.to_contract()
    frame_limit = shot_frame_limit(episode.fps)
    for shot, shot_dict in zip(episode.shots, ep_dict["shots"], strict=True):
        if shot.duration_frames > frame_limit:
            errors.append(
                f"shot {shot.shot_id}: {shot.duration_frames} frames exceeds renderer limit of {frame_limit} frames"
            )
        for dline in shot.dialogue:
            if dline.audio_ref is not None:
                audio_path = job_dir / dline.audio_ref
                if not audio_path.is_file():
                    errors.append(f"shot {shot.shot_id}: line {dline.line_id} audio_ref {dline.audio_ref!r} is missing")
                elif voice_by_line is not None:
                    vline = voice_by_line.get(dline.line_id)
                    if vline is None:
                        errors.append(f"shot {shot.shot_id}: line {dline.line_id} is missing from voice/voice.json")
                    elif sha256_file(audio_path) != vline.wav.sha256:
                        errors.append(
                            f"shot {shot.shot_id}: line {dline.line_id} audio_ref {dline.audio_ref!r} "
                            "sha256 disagrees with voice/voice.json"
                        )
            if timing_doc is not None:
                tline = timing_by_line.get(dline.line_id)
                if tline is None:
                    errors.append(f"shot {shot.shot_id}: line {dline.line_id} is missing from timing.json")
                else:
                    if (tline["start_frame"], tline["duration_frames"]) != (dline.start_frame, dline.duration_frames):
                        errors.append(f"shot {shot.shot_id}: line {dline.line_id} frames disagree with timing.json")
                    if dline.viseme_ref is not None:
                        ref_file, sep, anchor = dline.viseme_ref.partition("#")
                        if sep != "#" or ref_file != "timing.json" or anchor not in timing_by_line:
                            errors.append(
                                f"shot {shot.shot_id}: line {dline.line_id} viseme_ref {dline.viseme_ref!r} "
                                "does not resolve to a line in timing.json"
                            )
                        elif not timing_by_line[anchor].get("visemes"):
                            errors.append(
                                f"shot {shot.shot_id}: line {dline.line_id} viseme_ref {dline.viseme_ref!r} "
                                "has no visemes in timing.json"
                            )

        action_errors: list[str] = []
        for idx, action in enumerate(shot.actions, start=1):
            action_errors.extend(_check_action_drawable(shot.shot_id, idx, action.primitive, action.params))
        errors.extend(action_errors)

        if not action_errors and shot.characters_present and all(c in loaded_rigs for c in shot.characters_present):
            shot_rigs = {c: loaded_rigs[c] for c in shot.characters_present}
            try:
                build_shot_plan(shot_dict, shot_rigs, timing_doc, (w, h), episode.fps)
            except ShotError as exc:
                errors.append(str(exc))

    return ValidationReport(ok=not errors, episode_sha256=digest, errors=errors)
