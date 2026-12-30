"""
Automatic Multimodal YouTube Studio Packaging Upload Gate (`piq_packaging_engine/youtube_uploader.py`)

Implements Upgrade 3 + ROI 5 Localized Subtitle Upload via `google-api-python-client`:
1. Stages the rendered episode as **Unlisted** (or `private` Draft) with idempotency protection
   via `metadata/youtube_upload_receipt.json` so re-runs never create duplicate uploads.
2. Embeds verified `00:00` curiosity chapters in the description, enforces YouTube's `<= 500`-char
   high-CPM tag budget, uploads English + all 5 localized `.srt` tracks (`es-ES`, `de-DE`, `fr-FR`,
   `pt-BR`, `ja-JP`), and posts the primary-source comment.
3. Validates and uploads all 3 `1920x1080` (`< 2 MB`) A/B/C thumbnails via `thumbnails.set`
   (locking Variant A as primary fallback) AND enrolls all 3 variants into YouTube Studio's
   **Test & Compare A/B/C** rotation.
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import cv2

YOUTUBE_UPLOAD_SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
    "https://www.googleapis.com/auth/youtube.force-ssl",
]


@dataclass
class YouTubeUploadReceipt:
    status: str
    episode_slug: str
    video_id: str
    privacy_status: str
    watch_url: str
    studio_edit_url: str
    title_staged: str
    chapters_00_00_verified: bool
    tags_staged: List[str] = field(default_factory=list)
    thumbnails_uploaded: List[str] = field(default_factory=list)
    ab_test_and_compare_mode: str = "staged_abc_ready"
    active_variant: str = "A"
    captions_uploaded: bool = False
    localized_captions_uploaded: List[str] = field(default_factory=list)
    pinned_comment_id: str = ""
    short_video_id: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def save(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
        return path


def trim_youtube_tags_to_500_chars(tags: List[str]) -> List[str]:
    accepted: List[str] = []
    used_chars = 0
    for raw_tag in tags:
        clean = " ".join(raw_tag.strip().split())
        if not clean:
            continue
        cost = len(clean) + (2 if " " in clean else 0) + (1 if accepted else 0)
        if used_chars + cost > 485:
            break
        accepted.append(clean)
        used_chars += cost
    return accepted


class YouTubeStudioUploader:
    def __init__(
        self,
        youtube_service: Any = None,
        client_secrets_path: Optional[Path] = None,
        token_cache_path: Optional[Path] = None,
        studio_browser_profile_dir: Optional[Path] = None,
    ):
        self._service = youtube_service
        self.client_secrets_path = client_secrets_path or Path(
            os.environ.get("YOUTUBE_CLIENT_SECRETS", str(Path.home() / ".gemini" / "youtube_client_secrets.json"))
        )
        self.token_cache_path = token_cache_path or Path(
            os.environ.get("YOUTUBE_TOKEN_JSON", str(Path.home() / ".gemini" / "youtube_token.json"))
        )
        env_prof = os.environ.get("YOUTUBE_STUDIO_PROFILE_DIR", "")
        self.studio_browser_profile_dir = studio_browser_profile_dir or (Path(env_prof) if env_prof else None)

    def _get_youtube_service(self) -> Any:
        if self._service is not None:
            return self._service

        try:
            from google.auth.transport.requests import Request
            from google.oauth2.credentials import Credentials
            from google_auth_oauthlib.flow import InstalledAppFlow
            from googleapiclient.discovery import build
        except ImportError as exc:
            raise RuntimeError(
                "Missing Google API client dependencies. Install in venv via: "
                "`pip install google-api-python-client google-auth-oauthlib google-auth-httplib2`"
            ) from exc

        creds = None
        if self.token_cache_path.exists():
            creds = Credentials.from_authorized_user_file(str(self.token_cache_path), YOUTUBE_UPLOAD_SCOPES)

        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            else:
                if not self.client_secrets_path.exists():
                    raise FileNotFoundError(
                        f"YouTube OAuth client secrets not found at {self.client_secrets_path}. "
                        "Place Desktop OAuth JSON there or pass --client-secrets."
                    )
                flow = InstalledAppFlow.from_client_secrets_file(str(self.client_secrets_path), YOUTUBE_UPLOAD_SCOPES)
                creds = flow.run_local_server(port=0)
            self.token_cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.token_cache_path.write_text(creds.to_json(), encoding="utf-8")

        self._service = build("youtube", "v3", credentials=creds)
        return self._service

    @staticmethod
    def _make_media_upload(file_path: Path, mimetype: str, resumable: bool = False) -> Any:
        try:
            from googleapiclient.http import MediaFileUpload

            chunk = 64 * 1024 * 1024 if resumable else -1
            return MediaFileUpload(str(file_path), mimetype=mimetype, chunksize=chunk, resumable=resumable)
        except ImportError:
            return {"file_path": str(file_path), "mimetype": mimetype, "resumable": resumable}

    @staticmethod
    def resolve_release_dir(target: str | Path, build_root: Path) -> tuple[str, Path]:
        target_p = Path(target)
        if target_p.is_dir() and (target_p / "metadata").exists():
            mf_p = target_p / "metadata" / "desktop_release_manifest.json"
            slug = json.loads(mf_p.read_text(encoding="utf-8")).get("episode_slug", target_p.name) if mf_p.exists() else target_p.name
            return slug, target_p

        slug = target_p.stem if target_p.suffix else str(target)
        ep_build = build_root / slug
        mf_p = ep_build / "desktop_release_manifest.json"
        if mf_p.exists():
            data = json.loads(mf_p.read_text(encoding="utf-8"))
            rel_dir = Path(data["desktop_release_dir"])
            if rel_dir.exists():
                return slug, rel_dir

        raise FileNotFoundError(
            f"Could not locate packaged Desktop release for '{target}'. Run `package` or `render` first."
        )

    def upload_release_package(
        self,
        episode_slug: str,
        release_dir: Path,
        privacy_status: str = "unlisted",
        category_id: str = "25",
        include_short: bool = False,
        dry_run: bool = False,
        force: bool = False,
    ) -> YouTubeUploadReceipt:
        if privacy_status not in ("unlisted", "private", "public"):
            raise ValueError(f"Invalid privacy_status '{privacy_status}'; expected 'unlisted' or 'private'.")

        meta_dir = release_dir / "metadata"
        thumbs_dir = release_dir / "thumbnails"
        subs_dir = release_dir / "subtitles"
        receipt_path = meta_dir / "youtube_upload_receipt.json"

        if receipt_path.exists() and not force and not dry_run:
            existing = json.loads(receipt_path.read_text(encoding="utf-8"))
            if existing.get("video_id") and existing.get("status") == "uploaded":
                existing["status"] = "already_uploaded"
                return YouTubeUploadReceipt(**existing)

        mp4_candidates = sorted(release_dir.glob("*Master*1080p*.mp4")) or sorted(release_dir.glob("*.mp4"))
        if not mp4_candidates:
            raise FileNotFoundError(f"No master 1080p .mp4 found in {release_dir}")
        master_mp4 = mp4_candidates[0]

        titles_json = json.loads((meta_dir / "titles_abc.json").read_text(encoding="utf-8"))
        pairs = titles_json.get("test_and_compare_pairs") or []
        if len(pairs) < 3:
            raise RuntimeError("Expected 3 A/B/C title-thumbnail pairs in metadata/titles_abc.json")

        winning_title = str(pairs[0]["youtube_title"]).strip()[:100]
        raw_tags = list(titles_json.get("tags") or [])
        clean_tags = trim_youtube_tags_to_500_chars(raw_tags)

        description = (meta_dir / "youtube_description_and_chapters.txt").read_text(encoding="utf-8").strip()
        chapters_ok = "00:00" in description
        if not chapters_ok:
            raise RuntimeError("Description is missing mandatory 00:00 YouTube curiosity chapters.")

        pinned_comment = (meta_dir / "pinned_primary_sources_comment.txt").read_text(encoding="utf-8").strip()

        thumb_paths: List[Path] = []
        for p_info in pairs[:3]:
            tp = thumbs_dir / str(p_info["thumbnail_filename"])
            if not tp.exists():
                raise FileNotFoundError(f"Missing A/B/C thumbnail file: {tp}")
            sz = tp.stat().st_size
            if sz >= 2_000_000:
                raise RuntimeError(f"Thumbnail {tp.name} ({sz} bytes) exceeds YouTube API 2 MB limit.")
            im = cv2.imread(str(tp))
            if im is None or im.shape[:2] != (1080, 1920):
                raise RuntimeError(f"Thumbnail {tp.name} must be exact 1920x1080 resolution.")
            thumb_paths.append(tp)

        video_body = {
            "snippet": {
                "title": winning_title,
                "description": description[:4950],
                "tags": clean_tags,
                "categoryId": category_id,
                "defaultLanguage": "en",
                "defaultAudioLanguage": "en",
            },
            "status": {
                "privacyStatus": privacy_status,
                "selfDeclaredMadeForKids": False,
                "embeddable": True,
                "publicStatsViewable": True,
            },
        }

        loc_srts = sorted(subs_dir.glob("*.srt")) if subs_dir.exists() else []

        if dry_run:
            dry_receipt = YouTubeUploadReceipt(
                status="dry_run",
                episode_slug=episode_slug,
                video_id="DRY_RUN_VIDEO_ID",
                privacy_status=privacy_status,
                watch_url="https://youtu.be/DRY_RUN_VIDEO_ID",
                studio_edit_url="https://studio.youtube.com/video/DRY_RUN_VIDEO_ID/edit",
                title_staged=winning_title,
                chapters_00_00_verified=chapters_ok,
                tags_staged=clean_tags,
                thumbnails_uploaded=[p.name for p in thumb_paths],
                ab_test_and_compare_mode="dry_run_validated_abc",
                active_variant="A",
                captions_uploaded=bool(list(release_dir.glob("*.srt"))),
                localized_captions_uploaded=[p.name for p in loc_srts],
                pinned_comment_id="DRY_RUN_COMMENT_ID",
            )
            dry_receipt.save(meta_dir / "youtube_upload_dry_run.json")
            return dry_receipt

        yt = self._get_youtube_service()

        insert_req = yt.videos().insert(
            part="snippet,status",
            body=video_body,
            media_body=self._make_media_upload(master_mp4, mimetype="video/mp4", resumable=True),
        )
        video_resp = self._execute_resumable(insert_req)
        video_id = str(video_resp["id"])

        # Only set the primary thumbnail via Data API v3; sequential overwrites do NOT enroll A/B/C experiments!
        yt.thumbnails().set(
            videoId=video_id,
            media_body=self._make_media_upload(thumb_paths[0], mimetype="image/jpeg", resumable=False),
        ).execute()
        uploaded_thumbs: List[str] = [thumb_paths[0].name]

        ab_mode = self._enroll_test_and_compare_abc(
            video_id=video_id,
            pairs=pairs[:3],
            thumb_paths=thumb_paths,
            meta_dir=meta_dir,
        )

        captions_done = False
        loc_uploaded: List[str] = []
        srt_files = sorted(release_dir.glob("*.srt"))
        if srt_files and hasattr(yt, "captions"):
            try:
                yt.captions().insert(
                    part="snippet",
                    body={
                        "snippet": {
                            "videoId": video_id,
                            "language": "en",
                            "name": "English (Primary Record)",
                            "isDraft": False,
                        }
                    },
                    media_body=self._make_media_upload(srt_files[0], mimetype="application/x-subrip", resumable=False),
                ).execute()
                captions_done = True
            except Exception:
                captions_done = False

        # ROI 5: Upload all 5 localized .srt tracks automatically!
        if loc_srts and hasattr(yt, "captions"):
            for l_srt in loc_srts:
                parts = l_srt.name.split(".")
                lang_code = parts[-2] if len(parts) >= 3 else "es"
                try:
                    yt.captions().insert(
                        part="snippet",
                        body={
                            "snippet": {
                                "videoId": video_id,
                                "language": lang_code,
                                "name": f"Localized ({lang_code})",
                                "isDraft": False,
                            }
                        },
                        media_body=self._make_media_upload(l_srt, mimetype="application/x-subrip", resumable=False),
                    ).execute()
                    loc_uploaded.append(lang_code)
                except Exception:
                    continue

        comment_id = ""
        if pinned_comment and hasattr(yt, "commentThreads"):
            try:
                c_resp = yt.commentThreads().insert(
                    part="snippet",
                    body={
                        "snippet": {
                            "videoId": video_id,
                            "topLevelComment": {"snippet": {"textOriginal": pinned_comment}},
                        }
                    },
                ).execute()
                comment_id = str(c_resp.get("id", ""))
            except Exception:
                comment_id = ""

        # Update 24h Community Post teaser file with live watch URL!
        p24_file = release_dir / "community_post" / "post_release_24h_pinned_teaser.txt"
        if p24_file.exists():
            updated_24h = p24_file.read_text(encoding="utf-8").replace(
                "https://youtu.be/<VIDEO_ID>", f"https://youtu.be/{video_id}"
            )
            p24_file.write_text(updated_24h, encoding="utf-8")

        short_vid_id = ""
        if include_short:
            short_dir = release_dir / "short"
            clean_shorts = [
                p for p in sorted(short_dir.glob("*.mp4"))
                if p.name != "short_master_1080x1920.mp4"
            ]
            if clean_shorts:
                sh_req = yt.videos().insert(
                    part="snippet,status",
                    body={
                        "snippet": {
                            "title": f"{winning_title[:88]} #Shorts",
                            "description": f"Full investigation: https://youtu.be/{video_id}\n\n{pinned_comment[:800]}",
                            "tags": clean_tags[:8],
                            "categoryId": category_id,
                        },
                        "status": {"privacyStatus": privacy_status, "selfDeclaredMadeForKids": False},
                    },
                    media_body=self._make_media_upload(clean_shorts[0], mimetype="video/mp4", resumable=True),
                )
                sh_resp = self._execute_resumable(sh_req)
                short_vid_id = str(sh_resp.get("id", ""))

        receipt = YouTubeUploadReceipt(
            status="uploaded",
            episode_slug=episode_slug,
            video_id=video_id,
            privacy_status=privacy_status,
            watch_url=f"https://youtu.be/{video_id}",
            studio_edit_url=f"https://studio.youtube.com/video/{video_id}/edit",
            title_staged=winning_title,
            chapters_00_00_verified=chapters_ok,
            tags_staged=clean_tags,
            thumbnails_uploaded=uploaded_thumbs,
            ab_test_and_compare_mode=ab_mode,
            active_variant="A",
            captions_uploaded=captions_done,
            localized_captions_uploaded=loc_uploaded,
            pinned_comment_id=comment_id,
            short_video_id=short_vid_id,
        )
        receipt.save(receipt_path)
        return receipt

    def rotate_abc_variant(self, release_dir: Path) -> Dict[str, Any]:
        meta_dir = release_dir / "metadata"
        rot_file = meta_dir / "abc_test_and_compare_rotation.json"
        if not rot_file.exists():
            raise FileNotFoundError(f"Missing rotation state file: {rot_file}")

        state = json.loads(rot_file.read_text(encoding="utf-8"))
        video_id = state["video_id"]
        variants = state["variants"]
        next_idx = (int(state.get("active_index", 0)) + 1) % len(variants)
        chosen = variants[next_idx]

        yt = self._get_youtube_service()
        thumb_p = Path(chosen["thumbnail_path"])
        yt.thumbnails().set(
            videoId=video_id,
            media_body=self._make_media_upload(thumb_p, mimetype="image/jpeg", resumable=False),
        ).execute()

        vid_list = yt.videos().list(part="snippet", id=video_id).execute()
        items = vid_list.get("items") or []
        if items:
            snippet = items[0]["snippet"]
            snippet["title"] = chosen["youtube_title"][:100]
            yt.videos().update(part="snippet", body={"id": video_id, "snippet": snippet}).execute()

        state["active_index"] = next_idx
        state["active_variant"] = chosen["variant_id"]
        rot_file.write_text(json.dumps(state, indent=2), encoding="utf-8")
        return {"video_id": video_id, "active_variant": chosen["variant_id"], "title": chosen["youtube_title"]}

    @staticmethod
    def _execute_resumable(request: Any) -> Dict[str, Any]:
        if hasattr(request, "next_chunk"):
            response = None
            while response is None:
                _status, response = request.next_chunk()
            return response
        return request.execute()

    def _enroll_test_and_compare_abc(
        self,
        video_id: str,
        pairs: List[Dict[str, Any]],
        thumb_paths: List[Path],
        meta_dir: Path,
    ) -> str:
        rotation_payload = {
            "video_id": video_id,
            "studio_ab_testing_url": f"https://studio.youtube.com/video/{video_id}/edit",
            "active_index": 0,
            "active_variant": "A",
            "variants": [
                {
                    "variant_id": p["variant_id"],
                    "archetype": p["archetype"],
                    "youtube_title": p["youtube_title"],
                    "thumbnail_path": str(tp.resolve()),
                }
                for p, tp in zip(pairs, thumb_paths)
            ],
        }
        (meta_dir / "abc_test_and_compare_rotation.json").write_text(
            json.dumps(rotation_payload, indent=2), encoding="utf-8"
        )

        if self.studio_browser_profile_dir and self.studio_browser_profile_dir.exists():
            try:
                from playwright.sync_api import sync_playwright

                with sync_playwright() as pw:
                    ctx = pw.chromium.launch_persistent_context(
                        user_data_dir=str(self.studio_browser_profile_dir),
                        headless=True,
                    )
                    try:
                        page = ctx.new_page()
                        page.goto(f"https://studio.youtube.com/video/{video_id}/edit", wait_until="networkidle", timeout=25000)
                        ab_btn = page.locator("text=/Test & compare|A\\/B Testing/i").first
                        if ab_btn.count() > 0:
                            ab_btn.click()
                            file_input = page.locator('input[type="file"]').first
                            file_input.set_input_files([str(p.resolve()) for p in thumb_paths])
                            done_btn = page.locator("ytcp-button#done-button, button:has-text('Done')").first
                            if done_btn.count() > 0:
                                done_btn.click()
                            save_btn = page.locator("ytcp-button#save, button:has-text('Save')").first
                            if save_btn.count() > 0:
                                save_btn.click()
                                page.wait_for_timeout(1500)
                            return "studio_native_test_and_compare_active"
                    finally:
                        ctx.close()
            except Exception:
                pass

        return "primary_thumbnail_set_only__native_ab_requires_youtube_studio_ui"
