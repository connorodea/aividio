"""
PIQ Master Showrunner Coordinator (`piq_showrunner`, v2.2.0)
Coordinates preflight enhancements, `studio_core` v2.2.0 `EpisodeSpec` bridging (`compile-docx` /
`compile-blueprint` + optional `inject-sponsor`), and full post-render Desktop delivery
(including Information-Gap A/B/C packaging, validated localized subtitles, 1:1 Community Post pack,
800-word newsletter dispatch, validated MLA audio tracks, 9:16 Short, and burned Safe-Zone QA masks).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional

import cv2


class PIQMasterShowrunner:
    @staticmethod
    def compile_v2_episode_spec(
        source_path: Path,
        media_dir: Path,
        out_spec_path: Path,
        channel_id: str = "power_in_question",
        sources_json: Optional[Path] = None,
        sponsor: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Bridges a `.docx` script or `DirectorBlueprint` JSON into a `studio_core` v2.2.0 `EpisodeSpec`."""
        from studio_core.cli import (
            compile_blueprint_to_episode_spec,
            compile_docx_to_episode_spec,
            inject_sponsor_slot_into_spec,
            load_profile,
        )

        repo_root = Path(__file__).resolve().parent.parent
        profile = load_profile(repo_root, channel_id)
        evidence_gaps = []
        if source_path.suffix.lower() == ".json":
            spec = compile_blueprint_to_episode_spec(source_path, media_dir, profile)
        else:
            spec, evidence_gaps = compile_docx_to_episode_spec(
                source_path, media_dir, profile, sources_json=sources_json
            )

        if sponsor:
            spec = inject_sponsor_slot_into_spec(
                spec=spec,
                profile=profile,
                sponsor_name=str(sponsor["sponsor_name"]),
                offer_headline=str(sponsor["offer_headline"]),
                cta_url=str(sponsor["cta_url"]),
                narration_text=str(sponsor["narration"]),
                promo_code=str(sponsor.get("promo_code", "PIQ")),
                after_chapter=int(sponsor.get("after_chapter", 1)),
            )

        out_spec_path.parent.mkdir(parents=True, exist_ok=True)
        spec.save(out_spec_path)
        return {
            "status": "compiled",
            "studio_core_version": "2.2.0",
            "episode_id": spec.episode_id,
            "channel_id": spec.channel_id,
            "out_spec": str(out_spec_path),
            "chapters": len(spec.narration_segments),
            "shots": len(spec.shot_decisions),
            "evidence_gaps": len(evidence_gaps),
        }

    @staticmethod
    def run_preflight_enhancements(
        script_docx: Path,
        build_dir: Path,
        offline: bool = False,
    ) -> Dict:
        from piq_audio_engine import BroadcastStemMixer
        from piq_broll_engine import SemanticStage2Populator
        from piq_story_engine import ArchivalSoundbiteSplicer, DirectorBlueprint

        slug = script_docx.stem
        spliced_count = 0
        bp_path = build_dir / "director_blueprint.json"
        sb_dir = build_dir / "research" / "video_scrub_work" / "tier2_audio"
        if bp_path.exists() and sb_dir.exists():
            bp = DirectorBlueprint.load(bp_path)
            spliced = ArchivalSoundbiteSplicer.splice_blueprint_into_build_dir(bp, build_dir, sb_dir)
            spliced_count = len(spliced)

        populator = SemanticStage2Populator(
            build_dir=build_dir,
            enable_network_harvest=not offline,
        )
        broll_plan, contact_sheet = populator.populate_stage2(
            episode_slug=slug,
            docx_path=script_docx if script_docx.exists() else None,
            blueprint_path=bp_path if bp_path.exists() else None,
        )

        audio_mix = BroadcastStemMixer.direct_episode_audio(build_dir=build_dir, episode_slug=slug)
        return {
            "episode_slug": slug,
            "spliced_soundbites": spliced_count,
            "broll_total_slots": broll_plan.total_slots,
            "archival_video_slots": broll_plan.archival_video_slots,
            "rostrum_exhibit_slots": broll_plan.rostrum_exhibit_slots,
            "contact_sheet": str(contact_sheet),
            "master_lufs": audio_mix.audit.integrated_lufs,
            "master_true_peak_dbtp": audio_mix.audit.true_peak_dbtp,
        }

    @staticmethod
    def run_post_render_delivery(
        episode_slug: str,
        build_dir: Path,
        master_mp4: Optional[Path] = None,
        desktop_root: Optional[Path] = None,
        offline: bool = False,
    ) -> Dict:
        from concurrent.futures import ThreadPoolExecutor
        from piq_packaging_engine import DesktopReleaseBundler
        from piq_shorts_engine import ShortsAssemblerAndAuditor

        if desktop_root is not None:
            desk = desktop_root
        else:
            try:
                from piq_engine.cli import get_release_root
                desk = get_release_root()
            except Exception:
                desk = Path.home() / "Desktop"
        bundler = DesktopReleaseBundler(
            build_dir=build_dir,
            desktop_root=desk,
            enable_network=not offline,
        )
        shorts_assembler = ShortsAssemblerAndAuditor(build_dir=build_dir, desktop_root=desk)

        with ThreadPoolExecutor(max_workers=2) as pool:
            pkg_fut = pool.submit(
                bundler.bundle_episode_to_desktop,
                episode_slug=episode_slug,
                master_mp4_override=master_mp4,
            )
            short_fut = pool.submit(
                shorts_assembler.build_and_publish_short,
                episode_slug=episode_slug,
            )
            pkg_manifest = pkg_fut.result()
            short_manifest = short_fut.result()

        rel_dir = Path(pkg_manifest.desktop_release_dir)
        short_qa_path = Path(short_manifest.desktop_short_dir) / "short_master_1080x1920.mp4"
        if not short_qa_path.exists():
            thumbs_dir = rel_dir / "thumbnails"
            thumbs_bgr = [cv2.imread(str(thumbs_dir / v.thumbnail_filename)) for v in pkg_manifest.variants]
            bundler.generate_preview_sheet(
                pairs=pkg_manifest.variants,
                thumbs_bgr=[im for im in thumbs_bgr if im is not None],
                preview_sheet_path=Path(pkg_manifest.preview_sheet_path),
                short_source_mp4=Path(short_manifest.short_mp4_path),
                short_qa_out_mp4=short_qa_path,
            )
        qa_sheet_res = {"short_master_safezone_mp4": str(short_qa_path)}

        summary = {
            "studio_core_version": "2.2.0",
            "episode_slug": episode_slug,
            "desktop_release_dir": pkg_manifest.desktop_release_dir,
            "release_dir": pkg_manifest.desktop_release_dir,
            "winning_folder_title": pkg_manifest.winning_folder_title,
            "abc_thumbnails": [v.thumbnail_filename for v in pkg_manifest.variants],
            "localized_subtitles": pkg_manifest.localized_subtitle_locales,
            "community_post_dir": pkg_manifest.community_post_dir,
            "newsletter_dispatch_md": pkg_manifest.newsletter_dispatch_md,
            "short_mp4_path": short_manifest.short_mp4_path,
            "short_safezone_qa_mp4": qa_sheet_res["short_master_safezone_mp4"],
            "short_duration_sec": short_manifest.audit.duration_sec,
            "short_resolution": f"{short_manifest.audit.width}x{short_manifest.audit.height}",
        }
        meta_out_dir = rel_dir / "metadata"
        meta_out_dir.mkdir(parents=True, exist_ok=True)
        (meta_out_dir / "full_showrunner_receipt.json").write_text(
            json.dumps(summary, indent=2), encoding="utf-8"
        )
        return summary
