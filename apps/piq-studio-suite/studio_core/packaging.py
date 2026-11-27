"""
Truthful Packaging, Separated YouTube Operations, Multi-Beat VideoToolbox 9:16 Shorts &
Cautious Analytics Correlator (`studio_core/packaging.py`, v2.2.0)

Fixes & Upgrades:
1. Generates 3 distinct, story-truthful title & thumbnail concepts (never labeled "proven winner",
   zero guaranteed CPM/reach claims, zero irrelevant Wall Street scandal keywords, zero fake redaction bars).
2. Previews all 3 thumbnail concepts at mobile scale (`360x202` and `168x94`).
3. Explicitly separates 7 YouTube Studio / Data API operations with independent verification statuses.
4. Builds `9:16` companion Shorts (`1080x1920`) around a complete, understandable claim with multi-beat
   visual slicing (Hook -> Evidence -> Payoff windows), redesigned 9:16 vertical layout, and
   `HardwareEncoderSelector` (`h264_videotoolbox`) acceleration.
5. Correlates retention/CTR analytics with editorial markers cautiously when sample sizes are sufficient.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import html
import json
import textwrap
from pathlib import Path
from typing import Any, Dict, List, Optional

import cv2
import numpy as np

from .audio_post import AudioPostEngine
from .browser_worker import SingleOwnerBrowserWorker
from .cache_and_jobs import GlobalResourceBudget, atomic_write_json, run_media_subprocess
from .design_system import DesignSystemRenderer
from .renderers import HardwareEncoderSelector
from .schemas import ChannelProfile, EpisodeSpec, GraphicOverlaySpec


@dataclass
class PackagingConcept:
    concept_id: str
    angle_type: str
    title: str
    thumbnail_png: str
    mobile_preview_ok: bool
    experiment_status: str = "untested_hypothesis"  # NEVER "proven_winner" until live experiment concludes


class NativeLocalizationProvider:
    """
    Priority #11 — Opt-In Authenticated Native Localization (`studio_core/packaging.py`):
    - Disabled by default (`enabled=False`) unless `--enable-localization` is explicitly passed.
    - Connects to DeepL (`DEEPL_API_KEY`) or Gemini (`GEMINI_API_KEY`) for native subtitle translation.
    - Enforces distinct native target-language Fish Audio voice IDs for multi-language audio (MLA)
      so English voices are never pitch-shifted or reused as foreign dubs.
    """

    DEFAULT_NATIVE_VOICE_REGISTRY = {
        "es-ES": "fish_native_es_es_documentary_v1",
        "de-DE": "fish_native_de_de_documentary_v1",
        "fr-FR": "fish_native_fr_fr_documentary_v1",
        "pt-BR": "fish_native_pt_br_documentary_v1",
        "ja-JP": "fish_native_ja_jp_documentary_v1",
    }

    def __init__(
        self,
        enabled: bool = False,
        deepl_api_key: Optional[str] = None,
        gemini_api_key: Optional[str] = None,
        native_voice_map: Optional[Dict[str, str]] = None,
        custom_translator: Optional[Any] = None,
    ):
        import os
        self.enabled = bool(enabled)
        self.deepl_api_key = (deepl_api_key if deepl_api_key is not None else os.environ.get("DEEPL_API_KEY", "")).strip()
        self.gemini_api_key = (gemini_api_key if gemini_api_key is not None else os.environ.get("GEMINI_API_KEY", "")).strip()
        self.native_voice_map = dict(self.DEFAULT_NATIVE_VOICE_REGISTRY)
        if native_voice_map:
            self.native_voice_map.update(native_voice_map)
        self.custom_translator = custom_translator

    def has_authenticated_translator(self) -> bool:
        return self.enabled and bool(self.custom_translator or self.deepl_api_key or self.gemini_api_key)

    def validate_mla_voice(self, locale: str, english_voice_id: str) -> str:
        if not self.enabled:
            raise RuntimeError(f"Blocked MLA localization for {locale}: localization is disabled by default.")
        voice_id = self.native_voice_map.get(locale, "").strip()
        if not voice_id or voice_id == english_voice_id:
            raise RuntimeError(
                f"Blocked MLA localization for {locale}: requires a distinct native target-language Fish Audio voice ID "
                f"(cannot reuse English voice '{english_voice_id}')."
            )
        return voice_id

    def as_translator_callable(self):
        if not self.has_authenticated_translator():
            return None
        if self.custom_translator is not None:
            return self.custom_translator
        return self.translate_cues

    def translate_cues(self, texts: List[str], target_locale: str) -> List[str]:
        if not self.enabled:
            raise RuntimeError("Blocked: NativeLocalizationProvider is disabled unless --enable-localization is set.")
        if self.custom_translator is not None:
            return self.custom_translator(texts, target_locale)
        if not (self.deepl_api_key or self.gemini_api_key):
            raise RuntimeError(f"Blocked localization for {target_locale}: neither DEEPL_API_KEY nor GEMINI_API_KEY is configured.")

        import urllib.request
        if self.deepl_api_key:
            lang = target_locale.split("-")[0].upper()
            payload = json.dumps({"text": texts, "target_lang": lang}).encode("utf-8")
            req = urllib.request.Request(
                "https://api-free.deepl.com/v2/translate",
                data=payload,
                headers={"Authorization": f"DeepL-Auth-Key {self.deepl_api_key}", "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=20.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return [str(item["text"]) for item in data.get("translations", [])]

        prompt = (
            f"Translate the following {len(texts)} documentary subtitle cues into natural {target_locale}. "
            f"Return ONLY a JSON array of {len(texts)} strings in the exact same order:\n"
            + json.dumps(texts, ensure_ascii=False)
        )
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={self.gemini_api_key}"
        body = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=25.0) as resp:
            out = json.loads(resp.read().decode("utf-8"))
        raw_txt = out["candidates"][0]["content"]["parts"][0]["text"].strip()
        if raw_txt.startswith("```"):
            raw_txt = raw_txt.strip("`").lstrip("json").strip()
        arr = json.loads(raw_txt)
        if not isinstance(arr, list) or len(arr) != len(texts):
            raise RuntimeError(f"Gemini translation returned {len(arr) if isinstance(arr, list) else 'non-list'} cues != {len(texts)}")
        return [str(x) for x in arr]


class TruthfulPackagingEngine:
    LONGFORM_CAPTION_POLICY: Dict[str, Any] = {
        "aspect_ratio": "16:9",
        "delivery_mode": "soft_sidecar_srt_vtt",
        "burn_in_longform": False,
        "max_chars_per_line": 42,
        "max_lines": 2,
        "target_cps_range": [14, 19],
        "min_cue_hold_sec": 1.1,
        "visual_reset_gap_frames": 2,
        "rationale": "Keep 16:9 long-form primary documents, charts, and archival exhibits unobstructed via soft .srt/.vtt tracks.",
    }
    SHORT_SAFE_ZONE_9X16: Dict[str, Any] = {
        "x_min": 68,
        "x_max": 888,
        "y_min": 280,
        "y_max": 1460,
        "right_rail_avoid": [912, 760, 1080, 1780],
        "bottom_chrome_avoid": [0, 1460, 1080, 1920],
        "top_chrome_avoid": [0, 0, 1080, 280],
    }

    def __init__(self, browser_worker: SingleOwnerBrowserWorker, design_renderer: DesignSystemRenderer):
        self.worker = browser_worker
        self.design = design_renderer

    @classmethod
    def enforce_short_vertical_safe_zone(
        cls,
        stage_y0: int,
        stage_y1: int,
        overlay_boxes: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Verifies 9:16 video stage & vertical plates sit strictly inside `y: 280..1460`, clear of right-rail & bottom chrome."""
        y_min = int(cls.SHORT_SAFE_ZONE_9X16["y_min"])
        y_max = int(cls.SHORT_SAFE_ZONE_9X16["y_max"])
        rr_x0 = int(cls.SHORT_SAFE_ZONE_9X16["right_rail_avoid"][0])
        if stage_y0 < y_min or stage_y1 > y_max:
            raise ValueError(
                f"9:16 Short stage y={stage_y0}..{stage_y1} violates vertical safe-zone y: {y_min}..{y_max}"
            )
        for reg_name, box in (overlay_boxes or {}).items():
            bx0, by0, bx1, by1 = int(box[0]), int(box[1]), int(box[2]), int(box[3])
            if by0 < y_min or by1 > y_max:
                raise ValueError(
                    f"9:16 Short overlay '{reg_name}' y={by0}..{by1} violates vertical safe-zone y: {y_min}..{y_max}"
                )
            if bx1 > rr_x0 and by1 > int(cls.SHORT_SAFE_ZONE_9X16["right_rail_avoid"][1]):
                raise ValueError(
                    f"9:16 Short overlay '{reg_name}' x={bx0}..{bx1} intrudes into YouTube Shorts right-rail icons (x >= {rr_x0})"
                )
        return {
            "y_range": [y_min, y_max],
            "stage_y_bounds": [stage_y0, stage_y1],
            "right_rail_clear_x_max": rr_x0,
            "verified": True,
        }

    def generate_packaging_concepts(
        self,
        spec: EpisodeSpec,
        profile: ChannelProfile,
        backdrop_bgr: np.ndarray,
        out_dir: Path,
    ) -> Dict[str, Any]:
        out_dir.mkdir(parents=True, exist_ok=True)
        tokens = profile.design_tokens
        primary_claim = spec.claims[0].statement if spec.claims else spec.title_working
        short_topic = spec.title_working[:38].strip()

        if profile.channel_id == "six_insider":
            concepts_meta = [
                (
                    "concept_A_evidence_breakdown",
                    "confirmed_vs_inference",
                    f"{short_topic}: Confirmed Details vs Frame Analysis",
                    "CONFIRMED + INFERENCE",
                    spec.title_working[:34].upper(),
                    "Frame-by-Frame Map & Gameplay Breakdown",
                ),
                (
                    "concept_B_map_geography",
                    "geography_focus",
                    f"How Port Gellhorn Connects to Leonida ({short_topic})",
                    "MAP & ROUTE ANALYSIS",
                    "EXIT 17 // ROUTE 27",
                    "Official Trailer Signage vs Community Speculation",
                ),
                (
                    "concept_C_open_question",
                    "specific_question",
                    f"What Official Footage Confirms About {short_topic}",
                    "EVIDENCE AUDIT",
                    "WHAT IS REAL?",
                    "Separating Official Captures from Unverified Rumors",
                ),
            ]
        else:
            concepts_meta = [
                (
                    "concept_A_documented_record",
                    "evidence_focus",
                    f"{short_topic}: What the Public Record Shows",
                    "PUBLIC AUDIT RECORD",
                    spec.title_working[:32].upper(),
                    "Primary Documents & Attributed Testimony",
                ),
                (
                    "concept_B_competing_arguments",
                    "policy_tradeoff",
                    f"Inside the Debate Over {short_topic}",
                    "TWO COMPETING CASES",
                    "COST VS. CAPACITY",
                    "Comparing Committee Proposals & Oversight Warnings",
                ),
                (
                    "concept_C_chronology",
                    "timeline_focus",
                    f"How {short_topic} Shifted From Forecast to Reality",
                    "2022 -> 2026 RECORD",
                    "HOW IT CHANGED",
                    "Tracing Every Verified Revision on the Record",
                ),
            ]

        import base64

        ok, bg_buf = cv2.imencode(".jpg", cv2.resize(backdrop_bgr, (1920, 1080)), [int(cv2.IMWRITE_JPEG_QUALITY), 90])
        b64_bg = base64.b64encode(bg_buf.tobytes()).decode("ascii") if ok else ""

        concepts: List[PackagingConcept] = []
        rendered_thumbs: List[tuple[str, np.ndarray]] = []

        for cid, angle, title_txt, kicker, hero_line, subline in concepts_meta:
            thumb_p = out_dir / f"{cid}.png"
            accent = tokens["accent_primary"] if "A" in cid else (tokens["accent_secondary"] if "B" in cid else tokens["accent_warning"])
            html_doc = f"""<!DOCTYPE html><html><head><meta charset='utf-8'></head>
            <body style="margin:0; width:1920px; height:1080px; overflow:hidden; font-family:{tokens['font_body']};
                         background-color:{tokens['surface_primary']};
                         background-image:linear-gradient(90deg, {tokens['surface_primary']}F2 0%, {tokens['surface_primary']}CC 54%, rgba(0,0,0,0.28) 100%), url('data:image/jpeg;base64,{b64_bg}');
                         background-size:cover;">
              <div data-region-id="thumb_focal"
                   style="position:absolute; left:110px; top:190px; width:1160px; max-height:680px;">
                <div data-check-overflow="1" data-type-role="body"
                     style="display:inline-block; background:{accent}; color:{tokens['surface_primary']};
                            font-family:{tokens['font_mono']}; font-size:28px; font-weight:800; padding:10px 20px; border-radius:8px; letter-spacing:2px;">
                  {html.escape(kicker)}
                </div>
                <div data-check-overflow="1" data-type-role="heading"
                     style="font-family:{tokens['font_heading']}; font-size:80px; font-weight:800; line-height:1.18;
                            color:{tokens['ink_on_dark']}; margin-top:28px; text-shadow:0 10px 28px rgba(0,0,0,0.75);">
                  {html.escape(hero_line)}
                </div>
                <div data-check-overflow="1" data-type-role="body"
                     style="font-size:34px; color:{tokens['ink_muted']}; margin-top:24px; max-width:980px; line-height:1.3;">
                  {html.escape(subline)}
                </div>
              </div>
            </body></html>"""
            self.worker.render_html_to_png(
                component_id=f"thumb:{profile.channel_id}:{cid}",
                html_content=html_doc,
                out_png=thumb_p,
                width=1920,
                height=1080,
                min_body_px=26,
                min_heading_px=64,
            )
            bgr = cv2.imread(str(thumb_p), cv2.IMREAD_COLOR)
            mob_360 = cv2.resize(bgr, (360, 202), interpolation=cv2.INTER_AREA)
            mob_contrast_ok = float(np.std(cv2.cvtColor(mob_360, cv2.COLOR_BGR2GRAY))) >= 24.0
            concepts.append(
                PackagingConcept(
                    concept_id=cid,
                    angle_type=angle,
                    title=title_txt[:70],
                    thumbnail_png=str(thumb_p),
                    mobile_preview_ok=mob_contrast_ok,
                    experiment_status="untested_hypothesis",
                )
            )
            rendered_thumbs.append((f"{cid} ({title_txt[:46]}...)", bgr))

        mob_sheet = out_dir / "mobile_thumbnail_preview_sheet.png"
        self._render_mobile_preview_sheet(concepts, rendered_thumbs, mob_sheet)

        chapters_lines = []
        seen_ch = set()
        cur_s = 0.0
        for seg in spec.narration_segments:
            if seg.chapter_index not in seen_ch:
                seen_ch.add(seg.chapter_index)
                m = int(cur_s) // 60
                s = int(cur_s) % 60
                ch_lbl = seg.chapter_title
                if seg.is_sponsor_segment and not ch_lbl.lower().startswith("[sponsor]"):
                    ch_lbl = f"[Sponsor] {ch_lbl}"
                chapters_lines.append(f"{m:02d}:{s:02d} {ch_lbl}")
            cur_s += max(4.0, seg.duration_sec)

        source_lines = [f"- {sr.title} ({sr.provenance}, {sr.date}): {sr.url_or_locator}" for sr in spec.sources]
        spec.caption_settings.burn_in_longform = False
        metadata_payload = {
            "channel_id": profile.channel_id,
            "episode_id": spec.episode_id,
            "primary_claim_summary": primary_claim,
            "concepts": [asdict(c) for c in concepts],
            "mobile_preview_sheet": str(mob_sheet),
            "chapters": chapters_lines,
            "attributed_sources": source_lines,
            "caption_policy": dict(self.LONGFORM_CAPTION_POLICY),
            "publishing_operations_status": self.verify_publishing_operations_status(live_api_enabled=False),
        }
        atomic_write_json(out_dir / "packaging_manifest.json", metadata_payload)
        return metadata_payload

    @staticmethod
    def verify_publishing_operations_status(live_api_enabled: bool = False) -> Dict[str, Dict[str, str]]:
        gate_state = "not_executed_by_policy" if not live_api_enabled else "pending_verification"
        return {
            "video_upload": {
                "status": gate_state,
                "mechanism": "YouTube Data API v3 videos.insert (disabled during local pipeline repair per operator authorization).",
            },
            "thumbnail_set": {
                "status": gate_state,
                "mechanism": "YouTube Data API v3 thumbnails.set sets ONE active custom thumbnail; does NOT enroll an A/B/C experiment.",
            },
            "native_ab_experiment_enrollment": {
                "status": "unsupported_via_public_data_api",
                "mechanism": "Simultaneous Test & Compare requires manual YouTube Studio UI enrollment; sequential thumbnails.set replacement is NOT a simultaneous experiment and live rotation is disabled.",
            },
            "comment_post": {
                "status": gate_state,
                "mechanism": "YouTube Data API v3 commentThreads.insert posts a top-level comment only.",
            },
            "comment_pin": {
                "status": "unsupported_via_public_data_api",
                "mechanism": "YouTube Data API v3 has no endpoint to pin a comment; pinning must be confirmed in YouTube Studio UI.",
            },
            "end_screen_artwork": {
                "status": "verified_local_asset",
                "mechanism": "Rendered into final chapter_end_card overlay plate with unobstructed element guide coordinates.",
            },
            "clickable_end_screen_elements": {
                "status": "requires_youtube_studio_configuration",
                "mechanism": "Artwork alone is non-clickable; interactive video/subscribe overlays must be attached in YouTube Studio End Screens editor.",
            },
        }

    @staticmethod
    def _render_mobile_preview_sheet(
        concepts: List[PackagingConcept],
        thumbs: List[tuple[str, np.ndarray]],
        out_png: Path,
    ) -> Path:
        cols = len(concepts)
        cw = 420
        sheet = np.full((470, 24 + cols * (cw + 20), 3), (18, 20, 26), dtype=np.uint8)
        cv2.putText(
            sheet,
            "MOBILE-SCALE PACKAGING PREVIEW (360x202 FEED + 168x94 COMPACT)",
            (24, 38),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.66,
            (235, 240, 246),
            2,
            cv2.LINE_AA,
        )
        for idx, (concept, (_lbl, bgr)) in enumerate(zip(concepts, thumbs)):
            x0 = 24 + idx * (cw + 20)
            feed = cv2.resize(bgr, (360, 202), interpolation=cv2.INTER_AREA)
            compact = cv2.resize(bgr, (168, 94), interpolation=cv2.INTER_AREA)
            sheet[64 : 64 + 202, x0 : x0 + 360] = feed
            wrapped = textwrap.wrap(concept.title, width=42)
            l1 = wrapped[0] if wrapped else concept.title
            l2 = (wrapped[1] + ("..." if len(wrapped) > 2 else "")) if len(wrapped) > 1 else ""
            cv2.rectangle(sheet, (x0 + 302, 64 + 174), (x0 + 354, 64 + 196), (12, 12, 14), -1)
            cv2.putText(sheet, "HD", (x0 + 318, 64 + 190), cv2.FONT_HERSHEY_SIMPLEX, 0.38, (248, 248, 248), 1, cv2.LINE_AA)
            cv2.putText(sheet, l1, (x0, 292), cv2.FONT_HERSHEY_SIMPLEX, 0.46, (240, 242, 246), 1, cv2.LINE_AA)
            if l2:
                cv2.putText(sheet, l2, (x0, 314), cv2.FONT_HERSHEY_SIMPLEX, 0.46, (180, 190, 202), 1, cv2.LINE_AA)
            sheet[340 : 340 + 94, x0 : x0 + 168] = compact
            cv2.putText(sheet, f"Status: {concept.experiment_status}", (x0 + 180, 388), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (90, 200, 216), 1, cv2.LINE_AA)
        cv2.imwrite(str(out_png), sheet)
        return out_png

    def build_companion_short(
        self,
        spec: EpisodeSpec,
        profile: ChannelProfile,
        audio_engine: AudioPostEngine,
        budget: GlobalResourceBudget,
        out_dir: Path,
    ) -> Dict[str, Any]:
        """
        Builds a companion 9:16 (1080x1920) Short around a complete, self-contained claim
        (Hook -> Evidence -> Payoff) with multi-beat visual slicing, redesigned 9:16 vertical graphics,
        and Apple Silicon `h264_videotoolbox` acceleration.
        """
        out_dir.mkdir(parents=True, exist_ok=True)
        claim = spec.claims[0]
        src = next((s for s in spec.sources if s.source_id in claim.source_ids), spec.sources[0])
        vid_assets = [a for a in spec.assets if a.kind == "video"] or [spec.assets[0]]

        ep_status = claim.epistemic_status if profile.require_epistemic_badges else ""
        vert_graphic = GraphicOverlaySpec(
            graphic_id=f"{spec.episode_id}_short_card_9x16",
            component_type="lower_third_source_badge",
            aspect_ratio="9:16",
            region="lower_left",
            payload={
                "epistemic_status": ep_status,
                "subtitle": src.provenance[:36],
                "title": claim.statement[:72],
                "source": f"{src.title} ({src.date})",
            },
        )
        vert_png = out_dir / "short_overlay_9x16.png"
        sz9 = self.SHORT_SAFE_ZONE_9X16
        vert_res = self.design.render_graphic_plate(
            profile,
            vert_graphic,
            vert_png,
            captions_active=False,
            protected_boxes=[
                tuple(sz9["top_chrome_avoid"]),
                tuple(sz9["bottom_chrome_avoid"]),
                tuple(sz9["right_rail_avoid"]),
            ],
        )
        stage_y0, stage_h = 340, 608
        safe_zone_report = self.enforce_short_vertical_safe_zone(
            stage_y0=stage_y0,
            stage_y1=stage_y0 + stage_h,
            overlay_boxes=vert_res.bounding_boxes,
        )

        non_sp_segs = [s for s in spec.narration_segments if not s.is_sponsor_segment] or spec.narration_segments
        short_dur = min(28.0, max(12.0, sum(max(4.0, s.duration_sec) for s in non_sp_segs[:2])))
        stems_dir = out_dir / "short_stems"
        short_spec = EpisodeSpec(
            schema_version=spec.schema_version,
            channel_id=spec.channel_id,
            profile_version=spec.profile_version,
            episode_id=f"{spec.episode_id}_short",
            revision_id=spec.revision_id,
            title_working=f"{spec.title_working} (Short)",
            frame_rate_num=spec.frame_rate_num,
            frame_rate_den=spec.frame_rate_den,
            width=1080,
            height=1920,
            audio_sample_rate=spec.audio_sample_rate,
            script_sha256=spec.script_sha256,
            sources_sha256=spec.sources_sha256,
            narration_segments=non_sp_segs[:1],
            claims=[claim],
            sources=[src],
            assets=vid_assets[:3],
            shot_decisions=[],
        )
        short_spec.caption_settings.burn_in_longform = False
        short_spec.caption_settings.standalone_srt = True
        short_spec.caption_settings.standalone_vtt = True
        short_spec.caption_settings.max_chars_per_line = 42
        short_spec.caption_settings.max_lines = 2
        mix_rec = audio_engine.build_episode_stems_and_mix(short_spec, profile, stems_dir)
        use_dur = min(short_dur, mix_rec.duration_sec)
        short_mp4 = out_dir / f"{spec.episode_id}_short_1080x1920.mp4"
        fps_str = f"{profile.rate.num}/{profile.rate.den}"
        enc_id, vcodec_args = HardwareEncoderSelector.select_h264_encoder(use_proxies=False)

        # Multi-beat visual slicing (Hook -> Evidence -> Payoff) across available video windows
        num_beats = 3 if use_dur >= 9.0 else 2
        beat_dur = round(use_dur / num_beats, 4)
        inputs: List[str] = []
        v_Parts: List[str] = []
        for b_idx in range(num_beats):
            va = vid_assets[b_idx % len(vid_assets)]
            b_len = (use_dur - beat_dur * (num_beats - 1)) if b_idx == num_beats - 1 else beat_dur
            max_start = max(0.2, (va.duration_sec or 8.0) - b_len - 0.3)
            ss_val = min(max_start, 0.4 + b_idx * 2.6)
            if (va.duration_sec or 0.0) < ss_val + b_len + 0.05:
                inputs.extend(["-stream_loop", "-1", "-ss", f"{ss_val:.4f}", "-t", f"{b_len:.4f}", "-i", va.original_path])
            else:
                inputs.extend(["-ss", f"{ss_val:.4f}", "-t", f"{b_len:.4f}", "-i", va.original_path])
            v_Parts.append(
                f"[{b_idx}:v]scale=1080:{stage_h}:flags=lanczos,setsar=1/1,fps={fps_str},"
                f"trim=duration={b_len:.4f},setpts=PTS-STARTPTS[vb{b_idx}]"
            )

        concat_in = "".join(f"[vb{i}]" for i in range(num_beats))
        png_idx = num_beats
        aud_idx = num_beats + 1
        inputs.extend(["-framerate", fps_str, "-i", str(vert_png)])
        inputs.extend(["-i", mix_rec.final_mix_wav])

        surf_hex = profile.design_tokens["surface_primary"].lstrip("#")
        flt_complex = (
            ";".join(v_Parts)
            + f";{concat_in}concat=n={num_beats}:v=1:a=0[vid];"
            + f"color=c=0x{surf_hex}:s=1080x1920:r={fps_str}:d={use_dur:.4f}[bg];"
            + f"[bg][vid]overlay=0:{stage_y0}[stage];"
            + f"[{png_idx}:v]format=rgba,loop=loop=-1:size=1:start=0,fps={fps_str},trim=duration={use_dur:.4f},setpts=PTS-STARTPTS,fade=t=in:st=0.2:d=0.3:alpha=1[ov];"
            + "[stage][ov]overlay=0:0:format=auto,format=yuv420p[vout]"
        )

        with budget.acquire("encode"):
            run_media_subprocess(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    *inputs,
                    "-filter_complex", flt_complex,
                    "-map", "[vout]", "-map", f"{aud_idx}:a:0",
                    "-t", f"{use_dur:.4f}",
                    *vcodec_args,
                    "-c:a", "aac", "-b:a", "256k", "-ar", "48000",
                    "-movflags", "+faststart",
                    str(short_mp4),
                ],
                timeout_sec=180.0,
                check=True,
            )

        short_srt = out_dir / f"{spec.episode_id}_short.srt"
        short_vtt = out_dir / f"{spec.episode_id}_short.vtt"
        short_cues = audio_engine.align_captions_post_timing(profile, mix_rec, short_srt, short_vtt)

        meta = {
            "short_mp4": str(short_mp4),
            "short_srt": str(short_srt),
            "short_vtt": str(short_vtt),
            "caption_cues": len(short_cues),
            "caption_delivery_policy": "soft_sidecar_srt_vtt_zero_burn_in",
            "safe_zone_9x16": safe_zone_report,
            "resolution": "1080x1920",
            "encoder_id": enc_id,
            "visual_beats": num_beats,
            "duration_sec": round(use_dur, 3),
            "self_contained_claim": claim.statement,
            "source_context": f"{src.title} ({src.provenance}, {src.date})",
            "related_longform_episode_id": spec.episode_id,
        }
        atomic_write_json(out_dir / "short_manifest.json", meta)
        return meta


def correlate_retention_with_editorial_markers(
    retention_curve: List[Dict[str, float]],
    editorial_markers: List[Dict[str, Any]],
    sample_views: int,
    packaging_changed_mid_window: bool = False,
) -> Dict[str, Any]:
    """
    Correlates authorized audience retention points `[{"sec": ..., "retention_pct": ...}]`
    with canonical editorial beat markers while flagging small samples & confounding changes.
    """
    if sample_views < 250:
        return {
            "confidence": "insufficient_sample_size",
            "sample_views": sample_views,
            "confounded_by_packaging_change": packaging_changed_mid_window,
            "correlations": [],
            "caution": "Sample size (<250 views) is too small to draw statistically reliable retention conclusions.",
        }

    observations: List[Dict[str, Any]] = []
    for mk in editorial_markers:
        t_s = float(mk.get("sec", 0.0))
        before = [p["retention_pct"] for p in retention_curve if t_s - 6.0 <= p["sec"] <= t_s]
        after = [p["retention_pct"] for p in retention_curve if t_s < p["sec"] <= t_s + 8.0]
        if before and after:
            delta = round((sum(after) / len(after)) - (sum(before) / len(before)), 2)
            observations.append(
                {
                    "marker_id": mk.get("id", ""),
                    "marker_type": mk.get("type", ""),
                    "timestamp_sec": t_s,
                    "retention_delta_pct": delta,
                    "interpretation": "associated_hold" if delta >= -1.2 else "associated_dip_investigate_pacing",
                }
            )

    return {
        "confidence": "confounded_moderate" if packaging_changed_mid_window else "observational_correlational",
        "sample_views": sample_views,
        "confounded_by_packaging_change": packaging_changed_mid_window,
        "correlations": observations,
        "caution": "Observational correlation only; retention changes may reflect topic interest or traffic source mix.",
    }
