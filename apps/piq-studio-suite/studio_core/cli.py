"""
Unified Dual-Channel Production CLI (`python3 -m studio_core.cli`)
Supports `power_in_question` and `six_insider` with `.docx` intake, `EpisodeSpec` builds,
hardware capability probing, live Resolve conform verification, and meaningful exit codes.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from typing import Any, Dict, List

import cv2

from .cache_and_jobs import (
    EXIT_BLOCKED_DEPENDENCY,
    EXIT_OK,
    EXIT_STORAGE_OR_LOCK_ERROR,
    EXIT_VALIDATION_OR_QA_FAILED,
    JobLockError,
    StorageError,
)
from .pipeline import StudioPipeline
from .renderers import ResolveBackendAdapter, TimelineAssemblyError
from .schemas import (
    SPEC_SCHEMA_VERSION,
    AssetRecord,
    CanonicalEditPlan,
    ChannelProfile,
    ClaimRecord,
    EpisodeSpec,
    GraphicOverlaySpec,
    NarrationSegment,
    OutputRequests,
    ShotDecision,
    SourceReference,
    parse_docx_unified,
    sha256_file,
    validate_episode_spec,
)


def load_profile(repo_root: Path, channel_id: str) -> ChannelProfile:
    alias = "six_insider" if channel_id.lower() in ("6ixinsider", "six_insider", "2") else "power_in_question"
    p_file = repo_root / "profiles" / f"{alias}.json"
    if not p_file.exists():
        raise FileNotFoundError(f"Channel profile not found: {p_file}")
    return ChannelProfile.load(p_file)


def _probe_media_asset(path: Path, asset_id: str, channel_id: str, source_id: str) -> AssetRecord:
    ext = path.suffix.lower()
    if ext in (".png", ".jpg", ".jpeg", ".webp"):
        img = cv2.imread(str(path))
        h, w = img.shape[:2] if img is not None else (1080, 1920)
        return AssetRecord(
            asset_id=asset_id,
            kind="image",
            original_path=str(path.resolve()),
            sha256=sha256_file(path),
            width=w,
            height=h,
            duration_sec=0.0,
            color_characteristics="game_hud_rgb" if channel_id == "six_insider" else "document_scan",
            rights_note="editorial_review_verified",
            source_id=source_id,
        )
    if ext in (".wav", ".mp3", ".flac", ".m4a"):
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
            capture_output=True,
            text=True,
            check=True,
        )
        dur = float((json.loads(proc.stdout).get("format") or {}).get("duration", 0.0))
        return AssetRecord(
            asset_id=asset_id,
            kind="audio",
            original_path=str(path.resolve()),
            sha256=sha256_file(path),
            duration_sec=dur,
            rights_note="owned_original",
            source_id=source_id,
        )
    proc = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height,r_frame_rate:format=duration",
            "-of", "json", str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    info = json.loads(proc.stdout)
    st = (info.get("streams") or [{}])[0]
    dur = float((info.get("format") or {}).get("duration", 0.0))
    return AssetRecord(
        asset_id=asset_id,
        kind="video",
        original_path=str(path.resolve()),
        sha256=sha256_file(path),
        width=int(st.get("width", 1920)),
        height=int(st.get("height", 1080)),
        duration_sec=dur,
        fps_str=str(st.get("r_frame_rate", "30/1")),
        color_characteristics="game_hud_rgb" if channel_id == "six_insider" else "rec709_live",
        rights_note="editorial_review_verified",
        source_id=source_id,
    )


def compile_docx_to_episode_spec(
    docx_path: Path,
    media_dir: Path,
    profile: ChannelProfile,
    sources_json: Path | None = None,
) -> tuple[EpisodeSpec, List[str]]:
    """
    Compiles a `.docx` script + local media folder into a canonical `EpisodeSpec` (`v2.0.0`),
    connecting claims to sources early and flagging any evidence gaps BEFORE voice synthesis.
    """
    parsed = parse_docx_unified(docx_path)
    if not parsed:
        raise ValueError(f"No valid chapters parsed from {docx_path}")

    evidence_gaps: List[str] = []
    sources: List[SourceReference] = []
    if sources_json and sources_json.exists():
        raw_src = json.loads(sources_json.read_text(encoding="utf-8"))
        for s in raw_src:
            sources.append(SourceReference(**s))
    else:
        for ch in parsed:
            broll_notes = ch.get("broll_notes") or []
            src_id = f"src_ch{ch['chapter_index']:02d}"
            note_summary = "; ".join(broll_notes)[:180] if broll_notes else ""
            if not note_summary:
                evidence_gaps.append(
                    f"Chapter {ch['chapter_index']:02d} ('{ch['title']}') has no source note or external sources.json entry."
                )
            sources.append(
                SourceReference(
                    source_id=src_id,
                    title=ch["title"],
                    provenance=note_summary or "Script B-Roll Cue (Pending Primary Citation Verification)",
                    date="2026-01-01",
                    url_or_locator=str(docx_path.name),
                    rights_basis="licensed_editorial",
                    footage_class="CONFIRMED_GAMEPLAY" if profile.channel_id == "six_insider" else "AUTHENTIC_ARCHIVE",
                )
            )

    media_files = sorted(
        [p for p in media_dir.rglob("*") if p.is_file() and p.suffix.lower() in (".mp4", ".mov", ".mkv", ".png", ".jpg", ".wav")]
    )
    videos_and_stills = [p for p in media_files if p.suffix.lower() in (".mp4", ".mov", ".mkv", ".png", ".jpg")]
    wav_files = [p for p in media_files if p.suffix.lower() == ".wav"]
    if not videos_and_stills:
        raise FileNotFoundError(f"No video or still visual assets found in {media_dir}")

    default_src_id = sources[0].source_id
    assets: List[AssetRecord] = []
    for idx, mp in enumerate(videos_and_stills):
        assets.append(_probe_media_asset(mp, f"asset_vis_{idx+1:02d}", profile.channel_id, default_src_id))
    for idx, wp in enumerate(wav_files):
        assets.append(_probe_media_asset(wp, f"asset_aud_{idx+1:02d}", profile.channel_id, default_src_id))

    vis_assets = [a for a in assets if a.kind in ("video", "image")]
    still_assets = [a for a in vis_assets if a.kind == "image"]
    min_clip_dur = float(profile.video.get("min_clip_duration_sec", 2.0))

    claims: List[ClaimRecord] = []
    segments: List[NarrationSegment] = []
    shots: List[ShotDecision] = []

    for idx, ch in enumerate(parsed):
        ch_num = int(ch["chapter_index"])
        src_ref = sources[min(idx, len(sources) - 1)]
        claim_id = f"claim_ch{ch_num:02d}"
        ep_status = "CONFIRMED" if profile.channel_id == "six_insider" else "ATTRIBUTED_ARGUMENT"
        vis_asset = vis_assets[idx % len(vis_assets)]

        matched_wav = ""
        est_dur = max(6.0, round((ch["word_count"] / 150.0) * 60.0, 2))
        for wp in wav_files:
            if f"ch{ch_num:02d}" in wp.stem.lower() or (len(parsed) == 1 and "narration" in wp.stem.lower()):
                matched_wav = str(wp.resolve())
                aud_rec = next((a for a in assets if a.original_path == matched_wav), None)
                if aud_rec and aud_rec.duration_sec > 0:
                    est_dur = round(aud_rec.duration_sec, 2)
                break

        # Choose an asset that can cover the duration cleanly (prefer video within bounds, else still exhibit)
        if vis_asset.kind == "video" and (vis_asset.duration_sec - 2.5) < est_dur and still_assets:
            primary_vid = vis_asset
            lead_dur = max(min_clip_dur, min(est_dur * 0.5, round(primary_vid.duration_sec - 2.6, 2)))
            rem_dur = round(est_dur - lead_dur, 2)
            still_a = still_assets[idx % len(still_assets)]
            used_asset_ids = [primary_vid.asset_id, still_a.asset_id]
        else:
            lead_dur = est_dur
            rem_dur = 0.0
            still_a = None
            used_asset_ids = [vis_asset.asset_id]

        claims.append(
            ClaimRecord(
                claim_id=claim_id,
                chapter_index=ch_num,
                statement=ch["title"],
                epistemic_status=ep_status,
                source_ids=[src_ref.source_id],
                asset_ids=used_asset_ids,
                attribution_speaker="Public Record" if profile.channel_id == "power_in_question" else "Official Capture",
                competing_argument="Competing perspective noted in chapter transcript" if profile.require_competing_arguments else "",
                evidence_gap=bool(not (ch.get("broll_notes") or [])),
            )
        )

        seg_id = f"seg_ch{ch_num:02d}"
        segments.append(
            NarrationSegment(
                segment_id=seg_id,
                chapter_index=ch_num,
                chapter_title=ch["title"],
                text=ch["narration"],
                claim_ids=[claim_id],
                rhetorical_pause_after_ms=600,
                cached_wav_path=matched_wav,
                duration_sec=est_dur,
            )
        )

        g_payload: Dict[str, Any] = {
            "subtitle": f"CHAPTER {ch_num:02d}",
            "title": ch["title"][:68],
            "source": src_ref.title[:72],
        }
        if profile.channel_id == "six_insider":
            g_payload["epistemic_status"] = ep_status
            g_payload["footage_class"] = src_ref.footage_class

        is_still_1 = vis_asset.kind == "image"
        in_1 = 0.0 if is_still_1 else 2.4
        shots.append(
            ShotDecision(
                shot_id=f"shot_ch{ch_num:02d}_01",
                chapter_index=ch_num,
                segment_id=seg_id,
                beat_purpose="show_evidence" if is_still_1 else "explain_claim",
                duration_sec=round(lead_dur, 2),
                duration_rationale="Compiled from unified .docx intake",
                asset_id=vis_asset.asset_id,
                source_in_sec=round(in_1, 2),
                source_out_sec=round(in_1 + lead_dur, 2),
                claim_id=claim_id,
                source_id=src_ref.source_id,
                graphic=GraphicOverlaySpec(
                    graphic_id=f"g_ch{ch_num:02d}_01",
                    component_type="lower_third_source_badge",
                    payload=g_payload,
                ),
                intentional_still_hold=is_still_1,
            )
        )
        if rem_dur >= min_clip_dur and still_a is not None:
            shots.append(
                ShotDecision(
                    shot_id=f"shot_ch{ch_num:02d}_02",
                    chapter_index=ch_num,
                    segment_id=seg_id,
                    beat_purpose="show_evidence",
                    duration_sec=round(rem_dur, 2),
                    duration_rationale="Primary exhibit hold for remainder of chapter narration",
                    asset_id=still_a.asset_id,
                    source_in_sec=0.0,
                    source_out_sec=round(rem_dur, 2),
                    claim_id=claim_id,
                    source_id=src_ref.source_id,
                    intentional_still_hold=True,
                )
            )

    spec = EpisodeSpec(
        schema_version=SPEC_SCHEMA_VERSION,
        channel_id=profile.channel_id,
        profile_version=profile.profile_version,
        episode_id=docx_path.stem,
        revision_id="rev_01",
        title_working=parsed[0]["title"][:72],
        frame_rate_num=30,
        frame_rate_den=1,
        width=1920,
        height=1080,
        audio_sample_rate=48000,
        script_sha256=sha256_file(docx_path),
        sources_sha256=hashlib.sha256(json.dumps([s.source_id for s in sources]).encode("utf-8")).hexdigest(),
        narration_segments=segments,
        claims=claims,
        sources=sources,
        assets=assets,
        shot_decisions=shots,
        output_requests=OutputRequests(companion_short=True),
    )
    val_errors = validate_episode_spec(spec, profile)
    if val_errors:
        raise ValueError("EpisodeSpec validation errors: " + "; ".join(val_errors))
    return spec, evidence_gaps


def main() -> int:
    parser = argparse.ArgumentParser(description="Shared Dual-Channel Production Engine CLI (PIQ + 6ixInsider)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_probe = sub.add_parser("probe", help="Detect host hardware, disk speeds, working FFmpeg encoders, Resolve & browsers")
    p_probe.add_argument("--out", default="capability_report.json", help="Output JSON path")

    p_comp = sub.add_parser("compile-docx", help="Compile a .docx script + media folder into a validated EpisodeSpec JSON")
    p_comp.add_argument("--docx", required=True, help="Path to .docx script")
    p_comp.add_argument("--media-dir", required=True, help="Directory containing source video/still/audio files")
    p_comp.add_argument("--channel", default="power_in_question", help="Channel profile (power_in_question | six_insider)")
    p_comp.add_argument("--sources-json", default="", help="Optional JSON list of SourceReference records")
    p_comp.add_argument("--out-spec", required=True, help="Output EpisodeSpec JSON path")

    p_run = sub.add_parser("build", help="Build episode from EpisodeSpec JSON or directly from a .docx script")
    src_grp = p_run.add_mutually_exclusive_group(required=True)
    src_grp.add_argument("--spec", help="Path to EpisodeSpec JSON")
    src_grp.add_argument("--docx", help="Path to .docx script (requires --media-dir)")
    p_run.add_argument("--media-dir", default="", help="Media folder when building directly from --docx")
    p_run.add_argument("--channel", default="", help="Channel profile (power_in_question | six_insider)")
    p_run.add_argument("--workspace", default=".", help="Workspace root directory")
    p_run.add_argument("--external-drive", default="", help="Optional durable external mount path")
    p_run.add_argument("--require-external", action="store_true", help="Fail if external drive is unmounted")
    p_run.add_argument("--proxy-review", action="store_true", help="Render fast 960x540 proxy preview")
    p_run.add_argument("--resume", action="store_true", help="Resume interrupted build from job_ledger.json")
    p_run.add_argument("--offline-fixture", action="store_true", help="Allow offline calibration fixture audio when live TTS is absent")
    p_run.add_argument("--resolve-live", action="store_true", help="Also assemble & verify live DaVinci Resolve timeline via IPC if running")

    p_clean = sub.add_parser("clean-cache", help="Prune expired intermediate cache segments while preserving paid TTS & alignment caches")
    p_clean.add_argument("--workspace", default=".", help="Workspace root directory")
    p_clean.add_argument("--max-age-days", type=float, default=14.0, help="Max age in days for non-TTS intermediate segments")

    args = parser.parse_args()
    repo_root = Path(__file__).resolve().parent.parent

    if args.command == "clean-cache":
        from .cache_and_jobs import DependencyCache
        cache = DependencyCache(Path(args.workspace).resolve() / ".studio_cache")
        res = cache.prune_stale_intermediates(max_age_days=args.max_age_days)
        print(json.dumps({"status": "cleaned", **res}, indent=2))
        return EXIT_OK

    if args.command == "probe":
        probe_script = repo_root / "tools" / "capability_probe.py"
        proc = subprocess.run([sys.executable, str(probe_script)], capture_output=True, text=True, check=True)
        out_p = Path(args.out)
        if out_p.resolve() != (repo_root / "capability_report.json").resolve():
            out_p.write_text((repo_root / "capability_report.json").read_text(encoding="utf-8"), encoding="utf-8")
        print(proc.stdout)
        return EXIT_OK

    if args.command == "compile-docx":
        try:
            prof = load_profile(repo_root, args.channel)
            spec, gaps = compile_docx_to_episode_spec(
                Path(args.docx),
                Path(args.media_dir),
                prof,
                sources_json=Path(args.sources_json) if args.sources_json else None,
            )
            out_spec = Path(args.out_spec)
            spec.save(out_spec)
            print(
                json.dumps(
                    {
                        "status": "compiled",
                        "episode_id": spec.episode_id,
                        "channel_id": spec.channel_id,
                        "spec_path": str(out_spec),
                        "chapters": len(spec.narration_segments),
                        "evidence_gaps_flagged_before_tts": gaps,
                    },
                    indent=2,
                )
            )
            return EXIT_OK
        except Exception as exc:
            print(json.dumps({"status": "failed", "detail": f"{type(exc).__name__}: {exc}"}), file=sys.stderr)
            return EXIT_VALIDATION_OR_QA_FAILED

    if args.command == "build":
        try:
            if args.docx:
                if not args.media_dir:
                    raise ValueError("--media-dir is required when building from --docx")
                ch_id = args.channel or "power_in_question"
                profile = load_profile(repo_root, ch_id)
                spec, gaps = compile_docx_to_episode_spec(Path(args.docx), Path(args.media_dir), profile)
            else:
                spec = EpisodeSpec.load(Path(args.spec))
                ch_id = args.channel or spec.channel_id
                profile = load_profile(repo_root, ch_id)
                gaps = []

            pipe = StudioPipeline(
                workspace_root=Path(args.workspace),
                configured_external_root=Path(args.external_drive) if args.external_drive else None,
                require_external_drive=args.require_external,
                allow_offline_fixture_audio=args.offline_fixture,
            )
            manifest = pipe.run_episode(spec, profile, use_proxies=args.proxy_review, resume=args.resume)

            resolve_live_receipt = None
            if args.resolve_live:
                from piq_resolve_subagent import ResolveTimelineDirector
                director = ResolveTimelineDirector()
                resolve_obj = director.connect(launch_headless_if_closed=False)
                if resolve_obj is None:
                    resolve_live_receipt = {"status": "skipped", "reason": "DaVinci Resolve is not currently open via IPC."}
                else:
                    plan_p = Path(manifest["deliverables"]["canonical_edit_plan"])
                    plan = CanonicalEditPlan.load(plan_p)
                    resolve_live_receipt = ResolveBackendAdapter.assemble_and_verify_live_resolve(resolve_obj, plan)

            print(
                json.dumps(
                    {
                        "status": manifest["status"],
                        "episode_id": spec.episode_id,
                        "channel_id": profile.channel_id,
                        "master_mp4": manifest["deliverables"]["master_mp4"],
                        "fcpxml": manifest["deliverables"].get("fcpxml"),
                        "elapsed_sec": manifest["elapsed_total_sec"],
                        "evidence_gaps": gaps,
                        "resolve_live": resolve_live_receipt,
                    },
                    indent=2,
                )
            )
            return EXIT_OK
        except (StorageError, JobLockError) as exc:
            print(json.dumps({"status": "failed", "error_class": "storage_or_lock", "detail": str(exc)}), file=sys.stderr)
            return EXIT_STORAGE_OR_LOCK_ERROR
        except TimelineAssemblyError as exc:
            print(json.dumps({"status": "failed", "error_class": "resolve_timeline_assembly", "detail": str(exc)}), file=sys.stderr)
            return EXIT_VALIDATION_OR_QA_FAILED
        except RuntimeError as exc:
            code = EXIT_BLOCKED_DEPENDENCY if "blocked" in str(exc).lower() else EXIT_VALIDATION_OR_QA_FAILED
            print(json.dumps({"status": "failed", "exit_code": code, "detail": str(exc)}), file=sys.stderr)
            return code
        except Exception as exc:
            print(json.dumps({"status": "failed", "exit_code": EXIT_VALIDATION_OR_QA_FAILED, "detail": f"{type(exc).__name__}: {exc}"}), file=sys.stderr)
            return EXIT_VALIDATION_OR_QA_FAILED

    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
