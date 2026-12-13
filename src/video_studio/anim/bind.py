"""Bind stage of the character explainer pipeline (VS-14-005).

Produces ``episode.json`` from ``episode.timed.json``, ``timing.json``, ``voice/voice.json``,
``rigs/<character_id>/rig.json``, ``backgrounds/<location_id>/background.json``, and any human approval records under
``approvals/``.

Rules enforced in code:

- Every dialogue line is bound to its measured audio file (``audio_ref``) and measured viseme data (``viseme_ref``),
  and its ``(start_frame, duration_frames)`` must match ``timing.json`` exactly (no stale or model-written frames).
- Every rig and background asset gets its verified ``content_hash_sha256`` and ``rights`` record copied from disk.
- ``rights.human_checked`` is copied strictly from a matching approval record (``decision == "approved"`` and matching
  ``subject_sha256``), never fabricated or trusted from an unapproved draft.
- Every character in the episode has a distinct ``voice_profile_id``.
"""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import ValidationError

from video_studio.anim.contracts import (
    Approval,
    BackgroundManifest,
    Episode,
    Timing,
    TimingLine,
    VoiceManifest,
    episode_problems,
    problems_of,
)
from video_studio.anim.rig import RigManifest, check_rig, sha256_file
from video_studio.providers.base import ProviderError

BIND_CODE_VERSION = "anim-bind-1"


class BindError(ProviderError):
    """The bind stage could not bind all assets, approvals, or audio into episode.json."""

    def __init__(self, message: str) -> None:
        super().__init__(message, retryable=False)


def _read_approval(path: Path, valid_hashes: set[str]) -> bool:
    """True only when ``path`` is a valid Approval with ``decision == 'approved'`` and a matching subject hash."""
    if not path.is_file():
        return False
    try:
        approval = Approval.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, ValidationError):
        return False
    return approval.decision == "approved" and approval.subject_sha256 in valid_hashes


def _resolve_rig(job_dir: Path, character_id: str) -> tuple[str, str, dict]:
    rig_rel = f"rigs/{character_id}/rig.json"
    rig_path = job_dir / rig_rel
    if not rig_path.is_file():
        raise BindError(f"rig manifest {rig_rel} is missing for character {character_id!r}")
    try:
        manifest = RigManifest.model_validate(json.loads(rig_path.read_text(encoding="utf-8")))
    except (OSError, ValueError, ValidationError) as exc:
        detail = "; ".join(problems_of(exc)[:3]) if isinstance(exc, ValidationError) else str(exc)
        raise BindError(f"{rig_rel} is not a valid rig manifest ({detail})") from exc
    if manifest.character_id != character_id:
        raise BindError(f"{rig_rel} is for character {manifest.character_id!r}, expected {character_id!r}")
    svg_path = rig_path.parent / manifest.svg.path
    if not svg_path.is_file():
        raise BindError(f"rig SVG {svg_path} is missing for character {character_id!r}")
    svg_sha = sha256_file(svg_path)
    if svg_sha != manifest.svg.sha256:
        raise BindError(f"rig SVG {svg_path.name} hash mismatch for character {character_id!r}")
    svg_text = svg_path.read_text(encoding="utf-8")
    rig_problems = check_rig(manifest, svg_text)
    if rig_problems:
        raise BindError(f"rig {character_id!r} failed rig checks: " + "; ".join(rig_problems[:4]))
    rig_json_sha = sha256_file(rig_path)
    approved = _read_approval(job_dir / "approvals" / f"rig_{character_id}.json", {rig_json_sha, svg_sha})
    rights = {
        "basis": manifest.rights.basis,
        "record_id": manifest.rights.record_id,
        "human_checked": approved,
    }
    return rig_rel, svg_sha, rights


def _resolve_background(job_dir: Path, asset_id: str) -> tuple[str, str, dict]:
    candidates = []
    if asset_id.endswith("_bg") and len(asset_id) > 3:
        candidates.append(asset_id[:-3])
    candidates.append(asset_id)

    loc_id = None
    bg_rel = None
    bg_path = None
    for candidate in candidates:
        rel = f"backgrounds/{candidate}/background.json"
        path = job_dir / rel
        if path.is_file():
            loc_id, bg_rel, bg_path = candidate, rel, path
            break
    if bg_path is None or bg_rel is None or loc_id is None:
        expected = f"backgrounds/{candidates[0]}/background.json"
        raise BindError(f"background manifest {expected} is missing for asset {asset_id!r}")
    try:
        manifest = BackgroundManifest.model_validate(json.loads(bg_path.read_text(encoding="utf-8")))
    except (OSError, ValueError, ValidationError) as exc:
        detail = "; ".join(problems_of(exc)[:3]) if isinstance(exc, ValidationError) else str(exc)
        raise BindError(f"{bg_rel} is not a valid background manifest ({detail})") from exc
    if manifest.location_id != loc_id:
        raise BindError(f"{bg_rel} is for location {manifest.location_id!r}, expected {loc_id!r}")
    img_path = bg_path.parent / manifest.image.path
    if not img_path.is_file():
        raise BindError(f"background image {img_path} is missing for location {loc_id!r}")
    img_sha = sha256_file(img_path)
    if img_sha != manifest.image.sha256:
        raise BindError(f"background image {img_path.name} hash mismatch for location {loc_id!r}")
    bg_json_sha = sha256_file(bg_path)
    approved = _read_approval(job_dir / "approvals" / f"background_{loc_id}.json", {bg_json_sha, img_sha})
    rights = {
        "basis": manifest.rights.basis,
        "record_id": manifest.rights.record_id,
        "human_checked": approved,
    }
    return bg_rel, img_sha, rights


def _resolve_other_asset(job_dir: Path, asset: dict) -> tuple[str, str, dict]:
    ref = asset["storage_ref"]
    candidate = job_dir / ref
    if not candidate.is_file():
        raise BindError(f"asset {asset['id']!r} ({asset['kind']}) file {ref!r} is missing under {job_dir}")
    digest = sha256_file(candidate)
    if asset.get("content_hash_sha256") is not None and asset["content_hash_sha256"] != digest:
        raise BindError(f"asset {asset['id']!r} content_hash_sha256 does not match file {ref!r}")
    approved = _read_approval(
        job_dir / "approvals" / f"{asset['kind']}_{asset['id']}.json", {digest}
    ) or _read_approval(job_dir / "approvals" / f"{asset['id']}.json", {digest})
    rights = {
        "basis": asset["rights"]["basis"],
        "record_id": asset["rights"]["record_id"],
        "human_checked": approved,
    }
    return ref, digest, rights


def _resolve_wav_path(job_dir: Path, wav_rel: str) -> Path:
    direct = job_dir / wav_rel
    if direct.is_file():
        return direct
    in_voice = job_dir / "voice" / wav_rel
    if in_voice.is_file():
        return in_voice
    raise BindError(f"voice WAV {wav_rel!r} is missing under {job_dir}")


def bind_episode(
    episode_timed: Episode,
    timing: Timing,
    voice: VoiceManifest,
    job_dir: Path,
) -> Episode:
    """Bind verified rigs, backgrounds, approvals, audio refs and viseme refs into the final ``Episode``."""
    if timing.fps != episode_timed.fps:
        raise BindError(
            f"timing.json fps ({timing.fps}) disagrees with episode.timed.json fps ({episode_timed.fps}); "
            "run `video-studio anim timing` again"
        )

    timing_by_line = {line.line_id: line for line in timing.lines}
    disk_timing_by_line: dict[str, TimingLine] | None = None
    timing_disk_path = job_dir / "timing.json"
    if timing_disk_path.is_file():
        try:
            disk_timing = Timing.model_validate(json.loads(timing_disk_path.read_text(encoding="utf-8")))
            disk_timing_by_line = {line.line_id: line for line in disk_timing.lines}
        except (OSError, ValueError, ValidationError) as exc:
            detail = "; ".join(problems_of(exc)[:3]) if isinstance(exc, ValidationError) else str(exc)
            raise BindError(f"timing.json on disk is invalid ({detail}); run `video-studio anim timing` again") from exc
    voice_by_line = {line.line_id: line for line in voice.lines}
    speaker_voices: dict[str, str] = {}
    for vline in voice.lines:
        prev = speaker_voices.get(vline.speaker_id)
        if prev is not None and prev != vline.voice_profile_id:
            raise BindError(f"speaker {vline.speaker_id!r} has inconsistent voice_profile_id in voice/voice.json")
        speaker_voices[vline.speaker_id] = vline.voice_profile_id

    doc = episode_timed.to_contract()

    # Map rig_asset_id -> character_id so each rig asset binds to its character's rig.json.
    rig_owner = {c["rig_asset_id"]: c["id"] for c in doc["characters"]}

    bound_assets: list[dict] = []
    for asset in doc["assets"]:
        kind = asset["kind"]
        if kind == "rig":
            char_id = rig_owner.get(asset["id"])
            if char_id is None:
                char_id = asset["id"][:-4] if asset["id"].endswith("_rig") and len(asset["id"]) > 4 else asset["id"]
            storage_ref, digest, rights = _resolve_rig(job_dir, char_id)
        elif kind == "background":
            storage_ref, digest, rights = _resolve_background(job_dir, asset["id"])
        else:
            storage_ref, digest, rights = _resolve_other_asset(job_dir, asset)
        bound_assets.append(
            {
                "id": asset["id"],
                "kind": kind,
                "storage_ref": storage_ref,
                "content_hash_sha256": digest,
                "rights": rights,
            }
        )

    # Update characters' voice_profile_id and enforce distinctness across the entire cast.
    bound_characters: list[dict] = []
    seen_voices: dict[str, str] = {}
    for char in doc["characters"]:
        vid = speaker_voices.get(char["id"], char["voice_profile_id"])
        key = vid.strip().casefold()
        if key in seen_voices:
            raise BindError(
                f"characters {seen_voices[key]} and {char['id']} share voice_profile_id {vid!r}; "
                "every character in an episode must have a distinct voice"
            )
        seen_voices[key] = char["id"]
        bound_characters.append({**char, "voice_profile_id": vid})

    # Bind dialogue lines to verified audio WAVs and timing.json visemes; verify measured frame parity.
    bound_shots: list[dict] = []
    for shot in doc["shots"]:
        bound_dialogue: list[dict] = []
        for dline in shot["dialogue"]:
            lid = dline["line_id"]
            tline = timing_by_line.get(lid)
            if tline is None:
                raise BindError(f"dialogue line {lid!r} is missing from timing.json; run `video-studio anim timing`")
            if (tline.start_frame, tline.duration_frames) != (dline["start_frame"], dline["duration_frames"]):
                raise BindError(
                    f"dialogue line {lid!r} frames ({dline['start_frame']}, {dline['duration_frames']}) disagree with "
                    f"timing.json ({tline.start_frame}, {tline.duration_frames}); run `video-studio anim timing` again"
                )
            if not tline.visemes:
                raise BindError(
                    f"dialogue line {lid!r} has no viseme cues in timing.json; run `video-studio anim timing` again"
                )
            if disk_timing_by_line is not None:
                disk_tline = disk_timing_by_line.get(lid)
                if disk_tline is None or not disk_tline.visemes:
                    raise BindError(
                        f"viseme anchor timing.json#{lid} is missing or has no visemes on disk; "
                        "run `video-studio anim timing` again"
                    )
            vline = voice_by_line.get(lid)
            if vline is None:
                raise BindError(f"dialogue line {lid!r} is missing from voice/voice.json")
            wav_path = _resolve_wav_path(job_dir, vline.wav.path)
            if sha256_file(wav_path) != vline.wav.sha256:
                raise BindError(f"voice WAV {vline.wav.path} hash mismatch for line {lid!r}")
            bound_dialogue.append(
                {
                    **dline,
                    "audio_ref": vline.wav.path,
                    "viseme_ref": f"timing.json#{lid}",
                }
            )
        bound_shots.append({**shot, "dialogue": bound_dialogue})

    bound_doc = {
        **doc,
        "assets": bound_assets,
        "characters": bound_characters,
        "shots": bound_shots,
    }
    episode = Episode.model_validate(bound_doc)
    problems = episode_problems(episode)
    if problems:
        raise BindError("bound episode failed reference checks: " + "; ".join(problems))
    return episode
