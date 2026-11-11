"""
Desktop Master Release Bundler (`piq_packaging_engine/desktop_release_bundler.py`)

Assembles the complete high-ROI episode release kit inside `~/Desktop/<Sanitized Winning Video Title>/`:
  ├── <Video Title> - Master 1080p.mp4
  ├── <Video Title> - YouTube CC.srt
  ├── thumbnails/
  │   ├── thumb_A_dollar_anomaly.jpg
  │   ├── thumb_B_named_contradiction.jpg
  │   ├── thumb_C_minimal_exhibit.jpg
  │   └── packaging_preview_sheet.jpg        (Upgrade 5: Burned UI Safe-Zone + Heatmap Mask)
  ├── subtitles/                             (ROI 5: 5-Region .srt & .vtt Localization Kit)
  ├── community_post/                        (ROI 7: 1:1 Redacted Card, Carousel, 4-Option Poll, 24h Teaser)
  ├── newsletter/investigative_dispatch.md   (ROI 10: ~800-Word Substack/Beehiiv/LinkedIn Brief)
  ├── multilang_audio/                       (ROI 2: Spanish es-ES & German de-DE Zero-Shot Cloned MLA)
  ├── metadata/                              (ROI 6/9: Information-Gap Titles, B2B Description, 00:00 Chapters)
  └── short/
      ├── <Video Title> - YouTube Short 9x16.mp4   (Clean uploadable 9:16 Short)
      └── short_master_1080x1920.mp4               (Upgrade 5: Burned Shorts UI Safe-Zone + Heatmap Mask)
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import re
import shutil
import threading
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Dict, List, Optional

import cv2
import numpy as np

try:
    from studio_core.cache_and_jobs import atomic_write_json
    from studio_core.schemas import sha256_file
except Exception:
    def sha256_file(path: Path) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1048576), b""):
                h.update(chunk)
        return h.hexdigest()

    def atomic_write_json(target: Path, payload: object) -> str:
        raw = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        return _atomic_write_bytes_local(target, raw)

from .community_post_generator import CommunityPostPackGenerator
from .metadata_and_chapters import HighCPMMetadataEngineer, format_youtube_timestamp
from .newsletter_generator import NewsletterDispatchGenerator
from .safe_zone_heatmap import SafeZoneHeatmapQA
from .schemas import PackagingBundleManifest, TitleThumbnailPair
from .subtitle_localizer import SubtitleLocalizationKit, SubtitleLocalizationManifest
from .thumbnail_compositor import AdaptiveThumbnailCompositor


def _atomic_write_bytes_local(target: Path, data: bytes) -> str:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:10]}"
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        digest = hashlib.sha256(data).hexdigest()
        os.replace(tmp, target)
        return digest
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _atomic_write_text(target: Path, content: str) -> str:
    return _atomic_write_bytes_local(target, content.encode("utf-8"))


def _atomic_copy_and_verify(src: Path, dst: Path) -> str:
    """Copies `src` to `dst` via an fsynced temp sibling and verifies exact SHA-256 parity."""
    expected_sha = sha256_file(src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:10]}"
    try:
        shutil.copy2(src, tmp)
        with open(tmp, "rb") as fh:
            os.fsync(fh.fileno())
        copied_sha = sha256_file(tmp)
        if copied_sha != expected_sha:
            raise RuntimeError(f"SHA-256 mismatch copying {src.name}: {copied_sha} != {expected_sha}")
        os.replace(tmp, dst)
        final_sha = sha256_file(dst)
        if final_sha != expected_sha:
            raise RuntimeError(f"Post-replace SHA-256 verification failed for {dst.name}")
        return final_sha
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def sanitize_desktop_folder_name(video_title: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " - ", video_title)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().strip(".")
    return cleaned[:92] or "Power in Question Feature"


class DesktopReleaseBundler:
    def __init__(
        self,
        build_dir: Path,
        desktop_root: Optional[Path] = None,
        enable_network: bool = True,
    ):
        self.build_dir = build_dir
        if desktop_root is not None:
            self.desktop_root = desktop_root
        else:
            try:
                from piq_engine.cli import get_release_root
                self.desktop_root = get_release_root()
            except Exception:
                self.desktop_root = Path.home() / "Desktop"
        self.enable_network = enable_network

    def generate_preview_sheet(
        self,
        pairs: List[TitleThumbnailPair],
        thumbs_bgr: List[np.ndarray],
        preview_sheet_path: Path,
        short_source_mp4: Optional[Path] = None,
        short_qa_out_mp4: Optional[Path] = None,
        duration_label: str = "18:42",
    ) -> dict:
        """
        Upgrade 5: Burns an alpha UI safe-zone mask (YouTube mobile channel avatar,
        like/subscribe buttons, seekbar, and 80% center viewport focal heatmap) directly onto
        `packaging_preview_sheet.jpg`, `mobile_thumbnail_preview_sheet.png`, AND `short_master_1080x1920.mp4`.
        """
        out_sheet = AdaptiveThumbnailCompositor.render_youtube_feed_preview_sheet(
            pairs=pairs,
            thumbs_bgr=thumbs_bgr,
            out_jpg=preview_sheet_path,
            duration_label=duration_label,
        )
        mob_sheet = AdaptiveThumbnailCompositor.render_mobile_thumbnail_preview_sheet(
            pairs=pairs,
            thumbs_bgr=thumbs_bgr,
            out_png=preview_sheet_path.parent / "mobile_thumbnail_preview_sheet.png",
            duration_label=duration_label,
        )

        short_burned = ""
        if short_source_mp4 and short_source_mp4.exists():
            dest_short = short_qa_out_mp4 or (short_source_mp4.parent / "short_master_1080x1920.mp4")
            SafeZoneHeatmapQA.burn_shorts_ui_safe_zone_video(
                src_mp4=short_source_mp4,
                out_mp4=dest_short,
                include_heatmap=True,
            )
            short_burned = str(dest_short)

        return {
            "packaging_preview_sheet": str(out_sheet),
            "mobile_thumbnail_preview_sheet": str(mob_sheet),
            "short_master_safezone_mp4": short_burned,
        }

    @staticmethod
    def verify_bundle_checksums(
        release_dir: Path, checksum_manifest_path: Optional[Path] = None
    ) -> Dict[str, object]:
        """Re-computes SHA-256 digests for every recorded deliverable in `release_dir` and asserts exact parity."""
        mf_path = checksum_manifest_path or (release_dir / "metadata" / "deliverable_checksums.json")
        if not mf_path.exists():
            raise RuntimeError(f"Missing deliverable checksum manifest: {mf_path}")
        payload = json.loads(mf_path.read_text(encoding="utf-8"))
        entries = payload.get("deliverables") or {}
        if not entries:
            raise RuntimeError("Deliverable checksum manifest contains zero verified deliverables.")
        for rel_key, meta in entries.items():
            target = release_dir / rel_key
            if not target.exists() or not target.is_file():
                raise RuntimeError(f"Missing bundled deliverable during SHA-256 audit: {rel_key}")
            size_b = target.stat().st_size
            if size_b <= 0 or size_b != int(meta["bytes"]):
                raise RuntimeError(
                    f"Byte-size mismatch for {rel_key}: actual={size_b} expected={meta['bytes']}"
                )
            actual_sha = sha256_file(target)
            if actual_sha != str(meta["sha256"]):
                raise RuntimeError(
                    f"SHA-256 verification failed for {rel_key}: {actual_sha} != {meta['sha256']}"
                )
        return payload

    def bundle_episode_to_desktop(
        self,
        episode_slug: str,
        master_mp4_override: Optional[Path] = None,
        prefer_playwright: bool = False,
        export_mla_audio: bool = True,
    ) -> PackagingBundleManifest:
        bp_path = self.build_dir / "director_blueprint.json"
        vault_path = self.build_dir / "research" / "evidence_vault.json"
        audio_mf_path = self.build_dir / "audio" / "audio_manifest.json"
        sponsor_spec_path = self.build_dir / "sponsor_slot_spec.json"

        bp = json.loads(bp_path.read_text(encoding="utf-8")) if bp_path.exists() else {}
        vault = json.loads(vault_path.read_text(encoding="utf-8")) if vault_path.exists() else {}
        audio_mf = json.loads(audio_mf_path.read_text(encoding="utf-8")) if audio_mf_path.exists() else []
        sponsor_slot = (
            json.loads(sponsor_spec_path.read_text(encoding="utf-8"))
            if sponsor_spec_path.exists()
            else bp.get("sponsor_slot")
        )

        titles, specs, topic_query = HighCPMMetadataEngineer.engineer_abc_titles_and_specs(
            slug=episode_slug, blueprint=bp, vault=vault
        )
        folder_name = sanitize_desktop_folder_name(titles[0])
        release_dir = self.desktop_root / folder_name
        thumbs_dir = release_dir / "thumbnails"
        meta_dir = release_dir / "metadata"
        short_dir = release_dir / "short"
        subs_dir = release_dir / "subtitles"
        comm_dir = release_dir / "community_post"
        news_dir = release_dir / "newsletter"
        mla_dir = release_dir / "multilang_audio"
        for d in (release_dir, thumbs_dir, meta_dir, short_dir, subs_dir, comm_dir, news_dir):
            d.mkdir(parents=True, exist_ok=True)

        # 1. Render A/B/C 1920x1080 (<2MB) thumbnails (80% viewport verified) + Safe-Zone & Mobile Preview Sheets
        total_ep_sec = sum(max(12.0, float(x.get("duration", 45.0))) for x in audio_mf) if audio_mf else 0.0
        duration_label = format_youtube_timestamp(total_ep_sec) if total_ep_sec > 0.0 else "18:42"
        compositor = AdaptiveThumbnailCompositor(self.build_dir, enable_network=self.enable_network)
        pairs, preview_sheet = compositor.render_abc_thumbnails(
            specs=specs,
            titles=titles,
            topic_query=topic_query,
            out_dir=thumbs_dir,
            prefer_playwright=prefer_playwright,
            duration_label=duration_label,
        )
        thumbs_bgr = [cv2.imread(str(thumbs_dir / p.thumbnail_filename)) for p in pairs]
        existing_clean_short = next(
            (p for p in sorted(short_dir.glob("*.mp4")) if p.name != "short_master_1080x1920.mp4"),
            None,
        )
        preview_receipt = self.generate_preview_sheet(
            pairs=pairs,
            thumbs_bgr=[im for im in thumbs_bgr if im is not None],
            preview_sheet_path=preview_sheet,
            short_source_mp4=existing_clean_short,
            short_qa_out_mp4=short_dir / "short_master_1080x1920.mp4",
            duration_label=duration_label,
        )
        mob_preview_png = Path(preview_receipt["mobile_thumbnail_preview_sheet"])
        if mob_preview_png.exists():
            _atomic_copy_and_verify(mob_preview_png, self.build_dir / "mobile_thumbnail_preview_sheet.png")

        # 2. Compute 00:00 Curiosity Chapters (+ Sponsor Chapter), B2B Description, Tags, Pinned Comment & 8:00+ Mid-Rolls
        chapters = HighCPMMetadataEngineer.compute_00_00_curiosity_chapters(audio_mf, blueprint=bp)
        thesis = bp.get("high_cpm_thesis") or vault.get("high_cpm_thesis_angle") or topic_query
        description, tags, pinned_comment = HighCPMMetadataEngineer.build_description_tags_and_pinned_comment(
            winning_title=titles[0],
            thesis=thesis,
            chapters=chapters,
            vault=vault,
            sponsor_slot=sponsor_slot if isinstance(sponsor_slot, dict) else None,
        )

        existing_midroll_json = self.build_dir / "youtube_studio_midroll_timecodes.json"
        if existing_midroll_json.exists():
            midroll_plan = json.loads(existing_midroll_json.read_text(encoding="utf-8"))
        else:
            midroll_plan = HighCPMMetadataEngineer.plan_midroll_studio_slots(
                audio_manifest=audio_mf,
                blueprint=bp,
                sponsor_slot=sponsor_slot if isinstance(sponsor_slot, dict) else None,
                episode_slug=episode_slug,
            )
        midroll_paste_txt = HighCPMMetadataEngineer.render_midroll_studio_paste_txt(
            midroll_plan, episode_slug=episode_slug
        )

        audit = HighCPMMetadataEngineer.audit_packaging_bundle(
            titles=titles,
            chapters=chapters,
            description=description,
            thumb_sizes=[p.thumbnail_bytes for p in pairs],
            focal_center_flags=[p.center_80pct_focal_passed for p in pairs],
        )

        # 3. Atomically Write Metadata, `MIDROLL_STUDIO_PASTE.txt`, & End-Screen Funnel Spec (ROI 4)
        atomic_write_json(
            meta_dir / "titles_abc.json",
            {"test_and_compare_pairs": [asdict(p) for p in pairs], "tags": tags},
        )
        _atomic_write_text(meta_dir / "youtube_description_and_chapters.txt", description)
        _atomic_write_text(meta_dir / "pinned_primary_sources_comment.txt", pinned_comment)
        atomic_write_json(meta_dir / "ad_safety_green_icon_audit.json", asdict(audit))
        atomic_write_json(meta_dir / "youtube_studio_midroll_timecodes.json", midroll_plan)
        _atomic_write_text(meta_dir / "MIDROLL_STUDIO_PASTE.txt", midroll_paste_txt)
        if not (self.build_dir / "MIDROLL_STUDIO_PASTE.txt").exists():
            _atomic_write_text(self.build_dir / "MIDROLL_STUDIO_PASTE.txt", midroll_paste_txt)
        atomic_write_json(
            meta_dir / "end_screen_funnel_spec.json",
            {
                "window_final_seconds": 20.0,
                "best_for_viewer_video_box_1080p": {"x": 140, "y": 336, "width": 832, "height": 468},
                "subscribe_avatar_circle_1080p": {"x": 1350, "y": 410, "diameter": 260},
            },
        )

        # 4. Atomically Copy & SHA-256 Verify Master 1080p MP4 & Standalone YouTube CC .srt if present
        master_candidates = [
            p for p in [
                master_mp4_override,
                Path.cwd() / f"{episode_slug}_Master_1080p.mp4",
                Path.cwd() / "exports" / f"{episode_slug}_Master_1080p.mp4",
                self.build_dir / f"{episode_slug}_Master_1080p.mp4",
            ]
            if p is not None and p.exists()
        ]
        chosen_master = master_candidates[0] if master_candidates else None
        if chosen_master:
            _atomic_copy_and_verify(chosen_master, release_dir / f"{folder_name} - Master 1080p.mp4")

        srt_p = self.build_dir / "PowerInQuestion_Full_Episode_YouTube_CC.srt"
        if srt_p.exists():
            _atomic_copy_and_verify(srt_p, release_dir / f"{folder_name} - YouTube CC.srt")

        # 5-8. Run 5-Region Subtitles (ROI 5), Community Pack (ROI 7), Newsletter (ROI 10) & MLA Dubbing (ROI 2) concurrently!
        sub_kit = SubtitleLocalizationKit()

        def _run_mla():
            if export_mla_audio and audio_mf:
                try:
                    from piq_audio_engine import MultiLanguageAudioExporter

                    mla_dir.mkdir(parents=True, exist_ok=True)
                    MultiLanguageAudioExporter().export_episode_mla_tracks(
                        build_dir=self.build_dir,
                        episode_slug=episode_slug,
                        out_dir=mla_dir,
                        master_video_mp4=chosen_master,
                    )
                except Exception:
                    pass

        with ThreadPoolExecutor(max_workers=4) as pkg_pool:
            sub_fut = pkg_pool.submit(
                sub_kit.generate_5region_subtitles,
                episode_slug=episode_slug,
                folder_title=folder_name,
                source_srt_path=srt_p if srt_p.exists() else None,
                fallback_chapters=chapters,
                out_subtitles_dir=subs_dir,
            )
            comm_fut = pkg_pool.submit(
                CommunityPostPackGenerator.generate_community_pack,
                winning_title=titles[0],
                vault=vault,
                out_dir=comm_dir,
            )
            news_fut = pkg_pool.submit(
                NewsletterDispatchGenerator.generate_investigative_dispatch,
                episode_slug=episode_slug,
                winning_title=titles[0],
                thesis=thesis,
                blueprint=bp,
                vault=vault,
                audio_manifest=audio_mf,
                thumbnails_dir=thumbs_dir,
                out_newsletter_dir=news_dir,
            )
            mla_fut = pkg_pool.submit(_run_mla)

            try:
                sub_mf = sub_fut.result()
            except RuntimeError:
                sub_mf = SubtitleLocalizationManifest(
                    episode_slug=episode_slug,
                    source_srt=str(srt_p) if srt_p.exists() else "blocked_unvalidated_localization",
                    tracks=[],
                )
            comm_fut.result()
            dispatch_md, _wc = news_fut.result()
            mla_fut.result()

        manifest = PackagingBundleManifest(
            episode_slug=episode_slug,
            winning_folder_title=folder_name,
            desktop_release_dir=str(release_dir),
            variants=pairs,
            chapter_count=len(chapters),
            preview_sheet_path=str(preview_sheet),
            audit=audit,
            localized_subtitle_locales=[t.locale for t in sub_mf.tracks],
            community_post_dir=str(comm_dir),
            newsletter_dispatch_md=str(dispatch_md),
        )
        manifest_dict = manifest.to_dict()
        build_mf_sha = atomic_write_json(self.build_dir / "desktop_release_manifest.json", manifest_dict)
        rel_mf_sha = atomic_write_json(release_dir / "metadata" / "desktop_release_manifest.json", manifest_dict)
        if sha256_file(self.build_dir / "desktop_release_manifest.json") != build_mf_sha:
            raise RuntimeError("Atomic manifest SHA-256 verification failed in build_dir.")
        if sha256_file(release_dir / "metadata" / "desktop_release_manifest.json") != rel_mf_sha:
            raise RuntimeError("Atomic manifest SHA-256 verification failed in release_dir.")

        checksum_map: Dict[str, Dict[str, object]] = {}
        checksum_file = meta_dir / "deliverable_checksums.json"
        for item_p in sorted(release_dir.rglob("*")):
            if not item_p.is_file() or item_p.name.startswith(".") or item_p == checksum_file:
                continue
            sz = item_p.stat().st_size
            if sz <= 0:
                raise RuntimeError(f"Zero-byte deliverable detected in release bundle: {item_p.name}")
            rel_key = item_p.relative_to(release_dir).as_posix()
            checksum_map[rel_key] = {
                "sha256": sha256_file(item_p),
                "bytes": sz,
            }

        checksum_payload = {
            "episode_slug": episode_slug,
            "release_dir": str(release_dir),
            "deliverable_count": len(checksum_map),
            "all_sha256_verified": True,
            "deliverables": checksum_map,
        }
        atomic_write_json(checksum_file, checksum_payload)
        atomic_write_json(self.build_dir / "deliverable_checksums.json", checksum_payload)
        self.verify_bundle_checksums(release_dir, checksum_manifest_path=checksum_file)

        try:
            desk_dir = Path.home() / "Desktop"
            if desk_dir.exists() and release_dir.parent.resolve() != desk_dir.resolve():
                desk_link = desk_dir / folder_name
                if desk_link.is_symlink() or not desk_link.exists():
                    desk_link.unlink(missing_ok=True)
                    desk_link.symlink_to(release_dir)
        except OSError:
            pass
        return manifest
